import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import app
from conftest import (HOME_ID, MODULE_ID, ROOM_ID, STATION_ID, FakeHttp, FakeSsm,
                      load, make_config)

ROME = ZoneInfo("Europe/Rome")


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def rome(*args):
    return datetime(*args, tzinfo=ROME).astimezone(timezone.utc)


@pytest.fixture
def home():
    return app.find_home(load("homesdata"), HOME_ID)


# --------------------------------------------------------------------------- #
# Scheduled setpoint
# --------------------------------------------------------------------------- #
class TestScheduledSetpoint:
    def test_normal_slot(self, home):
        # Monday 10:00 -> comfort slot (from 07:00)
        assert app.scheduled_setpoint(home, ROOM_ID, rome(2026, 11, 16, 10, 0)) == 20.0
        # Monday 23:30 -> night slot (from 23:00)
        assert app.scheduled_setpoint(home, ROOM_ID, rome(2026, 11, 16, 23, 30)) == 17.0

    def test_exact_slot_boundary(self, home):
        assert app.scheduled_setpoint(home, ROOM_ID, rome(2026, 11, 16, 7, 0)) == 20.0
        assert app.scheduled_setpoint(home, ROOM_ID, rome(2026, 11, 16, 6, 59)) == 17.0

    def test_week_start(self, home):
        # Monday 00:00 exactly -> slot with m_offset 0
        assert app.scheduled_setpoint(home, ROOM_ID, rome(2026, 11, 16, 0, 0)) == 17.0

    def test_sunday_to_monday_wrap(self, home):
        sched = app.selected_schedule(home)
        # Remove the m_offset 0 entry: early Monday must still use Sunday's last slot.
        sched["timetable"] = [s for s in sched["timetable"] if s["m_offset"] != 0]
        sched["timetable"][-1]["zone_id"] = 4  # Sunday 23:00 -> Eco (18.5)
        assert app.scheduled_setpoint(home, ROOM_ID, rome(2026, 11, 16, 3, 0)) == 18.5
        # Late Sunday falls in the same slot
        assert app.scheduled_setpoint(home, ROOM_ID, rome(2026, 11, 22, 23, 45)) == 18.5

    def test_ignores_unselected_and_cooling_schedules(self, home):
        assert app.selected_schedule(home)["id"] == "therm1"

    def test_dst_spring_forward_europe_rome(self, home):
        # 2026-03-29 (Sunday): 07:30Z = 09:30 CEST -> comfort (Sunday from 09:00).
        # A fixed UTC+1 offset would give 08:30 -> night.
        assert app.scheduled_setpoint(home, ROOM_ID, utc(2026, 3, 29, 7, 30)) == 20.0

    def test_dst_fall_back_europe_rome(self, home):
        # 2026-10-25 (Sunday): 07:30Z = 08:30 CET -> still night.
        # A fixed UTC+2 offset would give 09:30 -> comfort.
        assert app.scheduled_setpoint(home, ROOM_ID, utc(2026, 10, 25, 7, 30)) == 17.0
        assert app.scheduled_setpoint(home, ROOM_ID, utc(2026, 10, 25, 8, 0)) == 20.0

    def test_unknown_room(self, home):
        assert app.scheduled_setpoint(home, "nope", rome(2026, 11, 16, 10, 0)) is None


# --------------------------------------------------------------------------- #
# Offset / rounding
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("value,expected", [
    (20.0, 20.0), (20.24, 20.0), (20.25, 20.5), (20.74, 20.5), (20.75, 21.0), (21.3, 21.5),
])
def test_round_half(value, expected):
    assert app.round_half(value) == expected


@pytest.mark.parametrize("raw,expected", [(-1.0, 0.0), (1.7, 1.7), (5.2, 3.0)])
def test_clamp_offset(raw, expected):
    assert app.clamp(raw, 0.0, 3.0) == expected


# --------------------------------------------------------------------------- #
# decide()
# --------------------------------------------------------------------------- #
NOW = int(rome(2026, 11, 16, 10, 0).timestamp())


def room(**kw):
    r = {"id": ROOM_ID, "reachable": True, "therm_measured_temperature": 22.0,
         "therm_setpoint_temperature": 20.0, "therm_setpoint_mode": "schedule",
         "therm_setpoint_end_time": 0}
    r.update(kw)
    return r


def run_decide(cfg=None, *, home_mode="schedule", room_status=None, state=None, target=20.0,
               t_module=20.5, module_time=NOW - 120, upcoming=None):
    log = {}
    d = app.decide(cfg or make_config(), home_mode=home_mode, room=room_status or room(),
                   state=state or {}, target=target, t_module=t_module,
                   module_time=module_time, now_ts=NOW, log=log, upcoming=upcoming)
    return d, log


class TestDecide:
    def test_write_from_schedule(self):
        d, log = run_decide()  # offset 1.5 -> 21.5
        assert d.action == "write"
        assert d.new_sp == 21.5
        assert d.endtime == NOW + 40 * 60
        assert log["offset"] == 1.5

    def test_offset_clamped_to_max_and_setpoint_range(self):
        d, _ = run_decide(room_status=room(therm_measured_temperature=30.0), target=28.5)
        assert d.new_sp == 30.0  # 28.5 + 3.0 clamped to 30

    def test_negative_offset_clamped_to_zero(self):
        d, log = run_decide(room_status=room(therm_measured_temperature=19.0))
        assert log["offset"] == 0.0
        assert d.label == "skip:offset_negligible"

    @pytest.mark.parametrize("mode", ["away", "hg", "off"])
    def test_home_mode_not_schedule(self, mode):
        d, _ = run_decide(home_mode=mode)
        assert d.label == f"skip:home_mode_{mode}"

    def test_module_stale(self):
        d, log = run_decide(module_time=NOW - 31 * 60)
        assert d.label == "skip:module_stale"
        assert log["module_age_min"] == 31.0

    def test_module_fresh_at_limit(self):
        d, _ = run_decide(module_time=NOW - 30 * 60)
        assert d.action == "write"

    def test_module_missing(self):
        d, _ = run_decide(t_module=None, module_time=None)
        assert d.label == "skip:module_missing"

    def test_user_override_respected(self):
        # Manual set from the app: does not match our last write.
        state = {"last_setpoint": 21.5, "last_endtime": NOW + 1800}
        r = room(therm_setpoint_mode="manual", therm_setpoint_temperature=23.0,
                 therm_setpoint_end_time=NOW + 3 * 3600)
        d, log = run_decide(room_status=r, state=state)
        assert d.label == "skip:user_override"
        assert log["ours"] is False

    def test_user_override_without_state(self):
        r = room(therm_setpoint_mode="manual", therm_setpoint_temperature=21.5,
                 therm_setpoint_end_time=NOW + 1800)
        assert run_decide(room_status=r, state={})[0].label == "skip:user_override"

    def test_user_changed_only_endtime(self):
        state = {"last_setpoint": 21.5, "last_endtime": NOW + 1800}
        r = room(therm_setpoint_mode="manual", therm_setpoint_temperature=21.5,
                 therm_setpoint_end_time=NOW + 7200)
        assert run_decide(room_status=r, state=state)[0].label == "skip:user_override"

    def test_boost_respected(self):
        assert run_decide(room_status=room(therm_setpoint_mode="max"))[0].label == "skip:room_mode_max"

    def _ours(self, sp=21.5, remaining_min=30, **kw):
        end = NOW + remaining_min * 60
        state = {"last_setpoint": sp, "last_endtime": end}
        r = room(therm_setpoint_mode="manual", therm_setpoint_temperature=sp,
                 therm_setpoint_end_time=end, **kw)
        return r, state

    def test_our_manual_within_hysteresis_skips(self):
        r, state = self._ours(sp=21.5)  # new_sp = 21.5
        d, log = run_decide(room_status=r, state=state)
        assert log["ours"] is True
        assert d.label == "skip:within_hysteresis"

    def test_our_manual_hysteresis_exceeded_writes(self):
        r, state = self._ours(sp=21.0)  # new_sp 21.5, diff 0.5 >= 0.5
        d, _ = run_decide(room_status=r, state=state)
        assert d.action == "write" and d.new_sp == 21.5

    def test_hysteresis_larger_than_change_skips(self):
        r, state = self._ours(sp=21.0)
        d, _ = run_decide(make_config(hysteresis=1.0), room_status=r, state=state)
        assert d.label == "skip:within_hysteresis"

    def test_endtime_renewal(self):
        r, state = self._ours(sp=21.5, remaining_min=14)
        d, _ = run_decide(room_status=r, state=state)
        assert d.action == "write"
        assert d.endtime == NOW + 40 * 60

    def test_endtime_not_yet_due(self):
        r, state = self._ours(sp=21.5, remaining_min=16)
        assert run_decide(room_status=r, state=state)[0].label == "skip:within_hysteresis"

    def test_release_when_offset_vanishes(self):
        r, state = self._ours(sp=21.5, therm_measured_temperature=20.6)
        d, _ = run_decide(room_status=r, state=state, t_module=20.5)  # offset 0.1
        assert d.action == "release"

    def test_valve_unreachable(self):
        d, _ = run_decide(room_status=room(reachable=False))
        assert d.label == "skip:valve_unreachable"


class TestOpenWindow:
    def test_open_window_skips(self):
        d, log = run_decide(room_status=room(open_window=True))
        assert d.label == "skip:open_window"
        assert log["open_window"] is True

    def test_our_manual_is_not_renewed_or_released(self):
        end = NOW + 5 * 60
        state = {"last_setpoint": 21.5, "last_endtime": end}
        for t_valve in (22.0, 20.6):  # would renew / would release
            r = room(therm_setpoint_mode="manual", therm_setpoint_temperature=21.5,
                     therm_setpoint_end_time=end, therm_measured_temperature=t_valve,
                     open_window=True)
            assert run_decide(room_status=r, state=state)[0].label == "skip:open_window"

    def test_user_override_still_reported(self):
        r = room(therm_setpoint_mode="manual", therm_setpoint_temperature=23.0,
                 therm_setpoint_end_time=NOW + 7200, open_window=True)
        assert run_decide(room_status=r)[0].label == "skip:user_override"

    def test_pause_after_closing(self):
        d, log = run_decide(state={"window_open_ts": NOW - 59 * 60})
        assert d.label == "skip:window_settling"
        assert log["window_pause_remaining_min"] == 1.0
        assert run_decide(state={"window_open_ts": NOW - 60 * 60})[0].action == "write"

    def test_zero_pause_only_skips_while_open(self):
        cfg = make_config(window_pause_minutes=0)
        assert run_decide(cfg, state={"window_open_ts": NOW})[0].action == "write"
        assert run_decide(cfg, room_status=room(open_window=True))[0].label == "skip:open_window"

    @pytest.mark.parametrize("seen", [None, "junk", True, NOW + 600])
    def test_invalid_timestamp_is_ignored(self, seen):
        assert run_decide(state={"window_open_ts": seen})[0].action == "write"

    @pytest.mark.parametrize("value", [None, False])
    def test_missing_or_closed_window_changes_nothing(self, value):
        assert run_decide(room_status=room(open_window=value))[0].action == "write"

    def test_config_from_env(self):
        env = {"HOME_ID": "h", "ROOM_ID": "r", "STATION_DEVICE_ID": "s"}
        assert app.Config.from_env(env).window_pause_minutes == 60
        assert app.Config.from_env({**env, "WINDOW_PAUSE_MINUTES": "30"}).window_pause_minutes == 30


class TestOffsetSmoothing:
    def test_average_of_recent_runs(self):
        samples = [[NOW - 1200, -0.3], [NOW - 600, -0.8]]
        avg, kept = app.smooth_offset(samples, NOW, -0.7, 3)
        assert avg == pytest.approx(-0.6)
        assert kept == [[NOW - 1200, -0.3], [NOW - 600, -0.8], [NOW, -0.7]]

    def test_old_junk_and_extra_samples_are_dropped(self):
        samples = [[NOW - 1801, 5.0], "junk", [NOW - 1500, -1.0], [NOW - 1200, -0.5],
                   [NOW - 600, 0.0], [True, 1.0], [NOW + 60, 9.0], [NOW - 300, "x"]]
        avg, kept = app.smooth_offset(samples, NOW, -0.5, 3)
        assert kept == [[NOW - 1200, -0.5], [NOW - 600, 0.0], [NOW, -0.5]]
        assert avg == pytest.approx(-1 / 3)

    def test_gap_falls_back_to_raw(self):
        assert app.smooth_offset([[NOW - 3600, 2.0]], NOW, -0.4, 3) == (-0.4, [[NOW, -0.4]])
        assert app.smooth_offset(None, NOW, 1.2, 3) == (1.2, [[NOW, 1.2]])

    def test_decide_uses_the_average(self):
        state = {"offset_samples": [[NOW - 1200, -0.3], [NOW - 600, -0.8]]}
        d, log = run_decide(make_config(min_offset=-2.5), target=19.0, t_module=18.7,
                            room_status=room(therm_measured_temperature=18.0,
                                               therm_setpoint_temperature=19.0), state=state)
        assert log["raw_offset"] == -0.7 and log["offset"] == -0.6 and log["offset_runs"] == 3
        assert d.new_sp == 18.5  # 19 - 0.6 = 18.4
        assert d.offset_samples[-1] == [NOW, -0.7]

    def test_bogus_reading_is_ignored(self):
        # A 5 °C glitch among normal offsets around -0.5 does not move the setpoint.
        avg, _ = app.smooth_offset([[NOW - 1200, -0.5], [NOW - 600, 4.5]], NOW, -0.7, 3)
        assert avg == pytest.approx(-0.6)
        avg, _ = app.smooth_offset([[NOW - 1200, -0.5], [NOW - 600, -0.7]], NOW, 4.6, 3)
        assert avg == pytest.approx(-0.6)

    def test_two_disagreeing_readings_skip(self):
        state = {"offset_samples": [[NOW - 600, -0.5]]}
        d, log = run_decide(state=state, t_module=17.0)  # raw 22.0 - 17.0 = 5.0
        assert d.label == "skip:offset_unstable"
        assert d.offset_samples == [[NOW - 600, -0.5], [NOW, 5.0]]
        # next run: the third reading settles it, the glitch is outvoted
        state = {"offset_samples": d.offset_samples}
        d, log = run_decide(make_config(min_offset=-2.5), state=state, t_module=22.4)
        assert d.label != "skip:offset_unstable"
        assert log["offset"] == pytest.approx(-0.45)

    def test_real_step_is_followed_after_two_runs(self):
        avg, kept = app.smooth_offset([[NOW - 1200, 1.3], [NOW - 600, 1.3]], NOW, -0.2, 3)
        assert avg == pytest.approx(1.3)  # one new reading is not enough
        avg, _ = app.smooth_offset(kept[1:], NOW + 600, -0.1, 3)
        assert avg == pytest.approx(-0.15)  # two agree: the step is accepted

    @pytest.mark.parametrize("t_valve,t_module", [(5.0 - 0.1, 18.0), (19.0, 4.0), (40.0, 19.0), (19.0, 36.0)])
    def test_implausible_readings_skip(self, t_valve, t_module):
        d, _ = run_decide(room_status=room(therm_measured_temperature=t_valve), t_module=t_module)
        assert d.label == "skip:implausible_reading"

    def test_single_run_disables_smoothing(self):
        state = {"offset_samples": [[NOW - 600, 3.0]]}
        d, log = run_decide(make_config(offset_smoothing_runs=1), state=state)
        assert log["offset"] == 1.5 and "raw_offset" not in log
        assert d.offset_samples is None

    def test_valve_steps_no_longer_flip_the_setpoint(self):
        """Valve alternating 18.0 / 18.5 with the room steady at 18.7 (seen on 4/12)."""
        cfg = make_config(min_offset=-2.5)
        state, sp, labels, sps = {}, 19.0, [], []
        for i, t_valve in enumerate([18.0, 18.5, 18.0, 18.5, 18.0, 18.5, 18.0]):
            now = NOW + i * 600
            end = state.get("last_endtime", now + 1800)
            mode = "manual" if "last_setpoint" in state else "schedule"
            r = room(therm_measured_temperature=t_valve, therm_setpoint_mode=mode,
                     therm_setpoint_temperature=sp, therm_setpoint_end_time=end)
            log = {}
            d = app.decide(cfg, home_mode="schedule", room=r, state=state, target=19.0,
                           t_module=18.7, module_time=now - 60, now_ts=now, log=log)
            labels.append(d.label)
            if d.action == "write":
                sp = d.new_sp
                sps.append(sp)
                state = {**state, "last_setpoint": sp, "last_endtime": d.endtime}
            state["offset_samples"] = d.offset_samples
        assert labels[0] == "write" and "release" not in labels
        assert set(sps) == {18.5}  # writes are only endtime renewals, never a new value


class TestFlowAdvice:
    TZ = "Europe/Rome"

    def adv(self, state, t=None, at=None, cfg=None, minimum=None, date_min=None, age=60):
        at = at or rome(2026, 12, 5, 7, 10)
        ts = int(at.timestamp())
        outdoor = None if t is None else {"t": t, "min": minimum, "date_min": date_min,
                                          "time_utc": ts - age}
        log = {}
        updates, msg = app.flow_advice(cfg or make_config(), state, outdoor, at, self.TZ, log)
        return updates, msg, log

    def test_night_minimum_is_tracked(self):
        u, msg, _ = self.adv({}, t=-1.0, at=rome(2026, 12, 5, 3, 0))
        assert u == {"outdoor_night": {"date": "2026-12-05", "min": -1.0}} and msg is None
        state = u
        assert self.adv(state, t=-0.5, at=rome(2026, 12, 5, 4, 0))[0] == {}
        u, _, _ = self.adv(state, t=-2.0, at=rome(2026, 12, 5, 5, 0))
        assert u["outdoor_night"]["min"] == -2.0

    def test_stale_or_missing_reading_is_ignored(self):
        assert self.adv({}, t=-5.0, at=rome(2026, 12, 5, 3, 0), age=7200)[0] == {}
        assert self.adv({}, t=None, at=rome(2026, 12, 5, 3, 0))[0] == {}
        assert self.adv({}, t=None) == ({}, None, {})

    def test_morning_records_the_night(self):
        state = {"outdoor_night": {"date": "2026-12-05", "min": -2.0}}
        five_am = int(rome(2026, 12, 5, 5, 0).timestamp())
        u, msg, log = self.adv(state, t=1.0, minimum=-2.4, date_min=five_am)
        assert u["outdoor_nights"] == {"2026-12-05": -2.4}
        assert u["outdoor_night"] is None and msg is None  # one night is not enough
        assert log["outdoor_night_min"] == -2.4

    def test_yesterdays_netatmo_minimum_is_ignored(self):
        yesterday = int(rome(2026, 12, 4, 23, 0).timestamp())
        u, _, _ = self.adv({}, t=1.0, minimum=-9.0, date_min=yesterday)
        assert u == {}  # no usable value for last night: retry later

    def test_cold_nights_advise_raising_once(self):
        state = {"outdoor_nights": {"2026-12-04": -1.5},
                 "outdoor_night": {"date": "2026-12-05", "min": -3.1}}
        u, msg, _ = self.adv(state, t=0.0)
        assert u["flow_advice"] == "high"
        subject, body = msg
        assert "60" in subject and "04/12 -1.5" in body and "05/12 -3.1" in body
        # next morning, still cold: same advice, no new email
        state = {"outdoor_nights": u["outdoor_nights"], "flow_advice": "high",
                 "outdoor_night": {"date": "2026-12-06", "min": -2.0}}
        u, msg, log = self.adv(state, t=0.0, at=rome(2026, 12, 6, 7, 10))
        assert msg is None and "flow_advice" not in u and log["flow_advice"] == "high"

    def test_mild_nights_advise_lowering(self):
        state = {"flow_advice": "high", "outdoor_nights": {"2026-12-04": 4.0},
                 "outdoor_night": {"date": "2026-12-05", "min": 3.5}}
        u, msg, _ = self.adv(state, t=6.0)
        assert u["flow_advice"] == "low" and "55" in msg[0]

    def test_mixed_or_missing_nights_change_nothing(self):
        mixed = {"outdoor_nights": {"2026-12-04": -1.0}, "outdoor_night": {"date": "2026-12-05", "min": 1.5}}
        u, msg, _ = self.adv(mixed, t=2.0)
        assert msg is None and "flow_advice" not in u
        gap = {"outdoor_nights": {"2026-12-03": -4.0}, "outdoor_night": {"date": "2026-12-05", "min": -4.0}}
        assert self.adv(gap, t=-1.0)[1] is None

    def test_already_recorded_today(self):
        assert self.adv({"outdoor_nights": {"2026-12-05": -3.0}}, t=-1.0) == ({}, None, {"outdoor_t": -1.0})

    def test_disabled_with_outdoor_probe(self):
        state = {"outdoor_nights": {"2026-12-04": -1.5},
                 "outdoor_night": {"date": "2026-12-05", "min": -3.1}}
        assert self.adv(state, t=0.0, cfg=make_config(outdoor_probe=True)) == ({}, None, {})

    def test_config_from_env(self):
        env = {"HOME_ID": "h", "ROOM_ID": "r", "STATION_DEVICE_ID": "s"}
        cfg = app.Config.from_env(env)
        assert (cfg.outdoor_probe, cfg.flow_cold_night_c, cfg.flow_mild_night_c, cfg.flow_advice_nights) == (False, 0.0, 3.0, 2)
        cfg = app.Config.from_env({**env, "OUTDOOR_PROBE": "true", "FLOW_ADVICE_NIGHTS": "3"})
        assert cfg.outdoor_probe is True and cfg.flow_advice_nights == 3


# --------------------------------------------------------------------------- #
# Reference reading
# --------------------------------------------------------------------------- #
def test_reference_reading_module_and_main():
    st = load("getstationsdata")
    assert app.reference_reading(st, STATION_ID, MODULE_ID) == (20.1, 1763380450)
    assert app.reference_reading(st, STATION_ID, "") == (21.0, 1763380500)
    assert app.reference_reading(st, STATION_ID, "03:00:00:00:00:00") == (None, None)
    assert app.reference_reading(st, "70:ee:50:00:00:00", "") == (None, None)


# --------------------------------------------------------------------------- #
# End-to-end run() with mocked SSM and HTTP
# --------------------------------------------------------------------------- #
def make_run(fixtures, *, cfg=None, state=None, fail_put=False, now=None):
    events = []
    cfg = cfg or make_config()
    ssm = FakeSsm(events, state=state, fail_put=fail_put)
    http = FakeHttp(events, fixtures)
    api = app.NetatmoClient(http=http, sleep=lambda s: None)
    now = now or datetime.fromtimestamp(fixtures["getstationsdata"]["time_server"], timezone.utc)
    return events, ssm, http, (lambda: app.run(cfg, app.SsmStore(ssm, cfg), api, now=now))


@pytest.fixture
def monday_10(fixtures):
    """Fixtures aligned on Monday 2026-11-16 10:00 Rome, fresh module data."""
    now = rome(2026, 11, 16, 10, 0)
    fixtures["getstationsdata"]["time_server"] = int(now.timestamp())
    for m in fixtures["getstationsdata"]["body"]["devices"][0]["modules"]:
        m["dashboard_data"]["time_utc"] = int(now.timestamp()) - 300
    return fixtures


class TestRun:
    def test_refresh_token_saved_before_other_calls(self, monday_10):
        events, ssm, http, go = make_run(monday_10)
        go()
        put_idx = events.index(("ssm.put", "/netatmo-trv/refresh_token", "SecureString"))
        token_idx = events.index(("http", "POST", "/oauth2/token"))
        homes_idx = events.index(("http", "GET", "/api/homesdata"))
        assert token_idx < put_idx < homes_idx
        assert ssm.params["/netatmo-trv/refresh_token"] == "RT-new-xxxx"

    def test_refresh_token_save_failure_aborts(self, monday_10):
        events, _, http, go = make_run(monday_10, fail_put=True)
        with pytest.raises(RuntimeError):
            go()
        assert not any(e[0] == "http" and e[2] != "/oauth2/token" for e in events)

    def test_write_and_state_update(self, monday_10):
        events, ssm, http, go = make_run(monday_10)
        log = go()
        # valve 22.4, module 20.1 -> offset 2.3, target 20 -> 22.5
        assert log["decision"] == "write"
        assert log["new_sp"] == 22.5
        assert http.posts == [{"home_id": HOME_ID, "room_id": ROOM_ID, "mode": "manual",
                               "temp": "22.5", "endtime": str(log["endtime"])}]
        state = json.loads(ssm.params["/netatmo-trv/state"])
        assert state["last_setpoint"] == 22.5
        assert state["last_endtime"] == log["endtime"]
        assert "last_write_utc" in state

    def test_dry_run_writes_nothing_but_token(self, monday_10):
        events, ssm, http, go = make_run(monday_10, cfg=make_config(dry_run=True))
        log = go()
        assert log["decision"] == "write" and log["dry_run"] is True
        assert http.posts == []
        assert "/netatmo-trv/state" not in ssm.params
        assert ssm.params["/netatmo-trv/refresh_token"] == "RT-new-xxxx"

    def test_home_away_skips(self, monday_10):
        monday_10["homesdata"]["body"]["homes"][0]["therm_mode"] = "away"
        _, ssm, http, go = make_run(monday_10)
        assert go()["decision"] == "skip:home_mode_away"
        assert http.posts == [] and "/netatmo-trv/state" not in ssm.params

    def test_stale_module_skips(self, monday_10):
        mods = monday_10["getstationsdata"]["body"]["devices"][0]["modules"]
        mods[1]["dashboard_data"]["time_utc"] -= 3600
        _, _, http, go = make_run(monday_10)
        assert go()["decision"] == "skip:module_stale"
        assert http.posts == []

    def test_release(self, monday_10):
        now = rome(2026, 11, 16, 10, 0)
        end = int(now.timestamp()) + 1200
        r = monday_10["homestatus"]["body"]["home"]["rooms"][0]
        r.update(therm_setpoint_mode="manual", therm_setpoint_temperature=21.0,
                 therm_setpoint_end_time=end, therm_measured_temperature=20.2)
        _, ssm, http, go = make_run(monday_10, state={"last_setpoint": 21.0, "last_endtime": end})
        assert go()["decision"] == "release"
        assert http.posts == [{"home_id": HOME_ID, "room_id": ROOM_ID, "mode": "home"}]
        assert json.loads(ssm.params["/netatmo-trv/state"])["last_setpoint"] is None

    def test_open_window_then_pause_then_write(self, monday_10):
        start = rome(2026, 11, 16, 10, 0)
        r = monday_10["homestatus"]["body"]["home"]["rooms"][0]
        mods = monday_10["getstationsdata"]["body"]["devices"][0]["modules"]
        old = {"last_setpoint": 21.0, "last_endtime": 123}

        def step(minutes, is_open, state):
            now = start + timedelta(minutes=minutes)
            r["open_window"] = is_open
            for m in mods:
                m["dashboard_data"]["time_utc"] = int(now.timestamp()) - 60
            _, ssm, http, go = make_run(monday_10, state=state, now=now)
            return go()["decision"], http.posts, json.loads(ssm.params["/netatmo-trv/state"])

        decision, posts, state = step(0, True, old)
        assert (decision, posts) == ("skip:open_window", [])
        assert state == {**old, "window_open_ts": int(start.timestamp())}
        decision, posts, state = step(10, False, state)
        assert (decision, posts) == ("skip:window_settling", [])
        decision, posts, state = step(60, False, state)
        assert decision == "write" and len(posts) == 1
        assert "window_open_ts" not in state

    def test_samples_saved_on_every_live_run(self, monday_10):
        now = rome(2026, 11, 16, 10, 0)
        end = int(now.timestamp()) + 1800
        r = monday_10["homestatus"]["body"]["home"]["rooms"][0]
        r.update(therm_setpoint_mode="manual", therm_setpoint_temperature=22.5,
                 therm_setpoint_end_time=end)
        _, ssm, http, go = make_run(monday_10, state={"last_setpoint": 22.5, "last_endtime": end})
        assert go()["decision"] == "skip:within_hysteresis"
        state = json.loads(ssm.params["/netatmo-trv/state"])
        assert state["last_setpoint"] == 22.5 and state["last_endtime"] == end
        assert state["offset_samples"] == [[int(now.timestamp()), 2.3]]
        assert http.posts == []

    def test_sample_save_failure_is_only_a_warning(self, monday_10, monkeypatch):
        now = rome(2026, 11, 16, 10, 0)
        end = int(now.timestamp()) + 1800
        r = monday_10["homestatus"]["body"]["home"]["rooms"][0]
        r.update(therm_setpoint_mode="manual", therm_setpoint_temperature=22.5,
                 therm_setpoint_end_time=end)
        _, _, _, go = make_run(monday_10, state={"last_setpoint": 22.5, "last_endtime": end})

        def boom(self, state):
            raise RuntimeError("throttled")
        monkeypatch.setattr(app.SsmStore, "put_state", boom)
        log = go()
        assert log["decision"] == "skip:within_hysteresis"
        assert "throttled" in log["state_warning"]

    def test_open_window_clears_samples(self, monday_10):
        monday_10["homestatus"]["body"]["home"]["rooms"][0]["open_window"] = True
        now = int(rome(2026, 11, 16, 10, 0).timestamp())
        _, ssm, _, go = make_run(monday_10, state={"offset_samples": [[now - 600, 1.0]]})
        assert go()["decision"] == "skip:open_window"
        assert json.loads(ssm.params["/netatmo-trv/state"]) == {"window_open_ts": now}

    COLD = {"outdoor_nights": {"2026-11-15": -2.0},
            "outdoor_night": {"date": "2026-11-16", "min": -1.5}}

    def test_flow_advice_email_sent_once(self, monday_10):
        sent = []
        _, ssm, _, go = make_run(monday_10, state=dict(self.COLD))
        cfg = make_config()
        api_run = lambda st: app.run(cfg, app.SsmStore(ssm, cfg), app.NetatmoClient(
            http=FakeHttp([], monday_10), sleep=lambda s: None),
            now=rome(2026, 11, 16, 10, 0), notify=lambda s, b: sent.append(s))
        log = api_run(None)
        assert len(sent) == 1 and log["flow_advice_sent"] == sent[0]
        state = json.loads(ssm.params["/netatmo-trv/state"])
        assert state["flow_advice"] == "high" and "outdoor_night" not in state
        assert state["last_setpoint"] == 22.5  # the compensation still ran and saved its state
        api_run(None)
        assert len(sent) == 1  # no second email

    def test_flow_advice_dry_run_only_logs(self, monday_10):
        _, ssm, _, _ = make_run(monday_10)
        cfg = make_config(dry_run=True)
        sent = []
        ssm.params["/netatmo-trv/state"] = json.dumps(self.COLD)
        log = app.run(cfg, app.SsmStore(ssm, cfg), app.NetatmoClient(
            http=FakeHttp([], monday_10), sleep=lambda s: None),
            now=rome(2026, 11, 16, 10, 0), notify=lambda s, b: sent.append(s))
        assert sent == [] and "60" in log["flow_advice_message"]
        assert json.loads(ssm.params["/netatmo-trv/state"]) == self.COLD

    def test_flow_advice_failed_email_is_retried(self, monday_10):
        _, ssm, _, _ = make_run(monday_10, state=dict(self.COLD))
        cfg = make_config()

        def boom(subject, body):
            raise RuntimeError("sns down")
        log = app.run(cfg, app.SsmStore(ssm, cfg), app.NetatmoClient(
            http=FakeHttp([], monday_10), sleep=lambda s: None),
            now=rome(2026, 11, 16, 10, 0), notify=boom)
        assert "sns down" in log["flow_advice_error"] and log["decision"] == "write"
        assert "flow_advice" not in json.loads(ssm.params["/netatmo-trv/state"])

    def test_flow_advice_crash_does_not_stop_the_run(self, monday_10, monkeypatch):
        monkeypatch.setattr(app, "flow_advice", lambda *a, **k: 1 / 0)
        _, _, http, go = make_run(monday_10)
        log = go()
        assert "ZeroDivisionError" in log["flow_advice_error"] and log["decision"] == "write"

    def test_flow_advice_state_saved_on_skip_runs(self, monday_10):
        monday_10["homesdata"]["body"]["homes"][0]["therm_mode"] = "away"
        _, ssm, _, go = make_run(monday_10, state=dict(self.COLD))
        assert go()["decision"] == "skip:home_mode_away"
        assert json.loads(ssm.params["/netatmo-trv/state"])["outdoor_nights"]["2026-11-16"] == -1.5

    def test_open_window_dry_run_saves_no_state(self, monday_10):
        monday_10["homestatus"]["body"]["home"]["rooms"][0]["open_window"] = True
        _, ssm, http, go = make_run(monday_10, cfg=make_config(dry_run=True))
        assert go()["decision"] == "skip:open_window"
        assert http.posts == [] and "/netatmo-trv/state" not in ssm.params

    def test_retry_once_on_5xx(self, monday_10):
        _, _, http, go = make_run(monday_10)
        http.overrides["/api/homestatus"] = [(503, "busy")]
        assert go()["decision"] == "write"

    def test_api_error_raises_without_writing(self, monday_10):
        _, ssm, http, go = make_run(monday_10)
        http.overrides["/api/homestatus"] = [(503, "busy"), (502, "bad")]
        with pytest.raises(app.NetatmoError):
            go()
        assert http.posts == [] and "/netatmo-trv/state" not in ssm.params

    def test_invalid_grant(self, monday_10):
        _, _, http, go = make_run(monday_10)
        http.overrides["/oauth2/token"] = [(400, json.dumps({"error": "invalid_grant"}))]
        with pytest.raises(app.InvalidGrantError):
            go()

    def test_log_never_contains_secrets(self, monday_10, capsys, monkeypatch):
        _, _, _, go = make_run(monday_10)
        app._emit(go())
        out = capsys.readouterr().out
        for secret in ("RT-new", "RT-old", "AT-new", "csecret"):
            assert secret not in out
        rec = json.loads(out)
        for key in ("t_valve", "t_module", "module_age_min", "target", "offset", "current_sp",
                    "room_mode", "decision", "new_sp", "dry_run"):
            assert key in rec


def test_heating_overview_logged(monday_10):
    _, _, _, go = make_run(monday_10)
    log = go()
    assert log["rooms_power_request"] == {"Studio": 0, "Soggiorno": 75}
    assert log["boiler_status"] is True
    assert log["heating_power_request"] == 0


def test_rooms_overview_logged(monday_10):
    _, _, _, go = make_run(monday_10)
    rooms = {r["name"]: r for r in go()["rooms"]}
    assert set(rooms) == {"Studio", "Soggiorno"}
    assert rooms["Studio"]["compensated"] is True and rooms["Soggiorno"]["compensated"] is False
    assert rooms["Studio"]["t"] == 22.4 and rooms["Studio"]["sp"] == 20
    assert rooms["Soggiorno"]["power"] == 75 and rooms["Soggiorno"]["mode"] == "schedule"


def test_schedule_summary(home):
    s = app.schedule_summary(home)
    assert s["name"] == "Inverno" and s["timezone"] == "Europe/Rome"
    zones = {z["id"]: z for z in s["zones"]}
    assert zones[0]["rooms"] == {"Studio": 20, "Soggiorno": 21}
    assert zones[4]["rooms"] == {"Studio": 18.5}
    offs = [t["m_offset"] for t in s["timetable"]]
    assert offs == sorted(offs) and offs[0] == 0


def test_schedule_not_in_log(monday_10, capsys, monkeypatch):
    _, _, _, go = make_run(monday_10)
    rec = go()
    assert rec["schedule"]["name"] == "Inverno"  # returned by run(), popped by _execute()


def test_room_devices(monday_10):
    _, _, _, go = make_run(monday_10)
    rooms = {r["name"]: r for r in go()["rooms"]}
    studio = rooms["Studio"]["devices"]
    assert studio == [{"id": "09:00:00:aa:bb:cc", "type": "NRV", "name": "Valvola Studio",
                       "reachable": True, "battery_state": "full", "battery_level": 3020,
                       "rf_strength": 62}]
    salone = rooms["Soggiorno"]["devices"]
    assert [d["id"] for d in salone] == ["09:00:00:aa:bb:01", "09:00:00:aa:bb:02"]
    assert salone[0]["battery_state"] == "low" and salone[0]["rf_strength"] == 82
    assert salone[1]["name"] is None and salone[1]["reachable"] is False
    assert salone[1]["battery_state"] is None


# --------------------------------------------------------------------------- #
# Anticipation: Netatmo pre-heat and look-ahead
# --------------------------------------------------------------------------- #
class TestAnticipation:
    def test_upcoming_setpoint_window(self, home):
        # Monday 06:30: comfort (20) starts at 07:00
        assert app.upcoming_setpoint(home, ROOM_ID, rome(2026, 11, 16, 6, 30), 60) == 20.0
        assert app.upcoming_setpoint(home, ROOM_ID, rome(2026, 11, 16, 6, 30), 20) is None
        assert app.upcoming_setpoint(home, ROOM_ID, rome(2026, 11, 16, 5, 0), 60) is None
        assert app.upcoming_setpoint(home, ROOM_ID, rome(2026, 11, 16, 6, 30), 0) is None

    def test_upcoming_setpoint_wraps_sunday_to_monday(self, home):
        sched = app.selected_schedule(home)
        sched["timetable"] = [s for s in sched["timetable"] if s["m_offset"] != 0]
        # Sunday 23:30 -> Monday 07:00 comfort is 450 minutes ahead
        assert app.upcoming_setpoint(home, ROOM_ID, rome(2026, 11, 22, 23, 30), 450) == 20.0
        assert app.upcoming_setpoint(home, ROOM_ID, rome(2026, 11, 22, 23, 30), 449) is None

    def test_netatmo_anticipation_is_kept(self):
        # Real case: slot target 19, Netatmo already pre-heating to 20, valve 20.0, station 19.3
        r = room(therm_measured_temperature=20.0, therm_setpoint_temperature=20.0, anticipating=True)
        d, log = run_decide(room_status=r, target=19.0, t_module=19.3)
        assert log["base"] == 20.0 and log["base_reason"] == "netatmo_anticipation"
        assert d.action == "write" and d.new_sp == 20.5  # 20 + 0.7 -> 20.5, not 19.5

    def test_lookahead_when_in_our_manual(self):
        end = NOW + 30 * 60
        state = {"last_setpoint": 19.5, "last_endtime": end}
        r = room(therm_setpoint_mode="manual", therm_setpoint_temperature=19.5,
                 therm_setpoint_end_time=end, therm_measured_temperature=20.0)
        d, log = run_decide(room_status=r, state=state, target=19.0, t_module=19.3, upcoming=20.0)
        assert log["base_reason"] == "lookahead"
        assert d.action == "write" and d.new_sp == 20.5

    def test_lookahead_ignored_when_lower_or_absent(self):
        end = NOW + 30 * 60
        state = {"last_setpoint": 21.5, "last_endtime": end}
        r = room(therm_setpoint_mode="manual", therm_setpoint_temperature=21.5,
                 therm_setpoint_end_time=end)
        for upcoming in (None, 17.0):
            d, log = run_decide(room_status=r, state=state, upcoming=upcoming)
            assert log["base"] == 20.0 and log["base_reason"] == "schedule"

    def test_lookahead_not_used_while_netatmo_follows_schedule(self):
        # Not our manual and no Netatmo anticipation yet: we don't pre-heat earlier than Netatmo.
        d, log = run_decide(upcoming=22.0)
        assert log["base"] == 20.0 and log["base_reason"] == "schedule"

    def test_schedule_mode_lower_current_sp_uses_target(self):
        d, log = run_decide(room_status=room(therm_setpoint_temperature=18.0))
        assert log["base"] == 20.0 and log["base_reason"] == "schedule"

    def test_run_logs_anticipation_fields(self, monday_10):
        _, _, _, go = make_run(monday_10)
        log = go()
        assert log["base_reason"] == "schedule"
        assert "upcoming_target" in log and "anticipating" in log
        assert all("anticipating" in r for r in log["rooms"])


# --------------------------------------------------------------------------- #
# Robustness against malformed Netatmo responses (seen in production 2026-11-18)
# --------------------------------------------------------------------------- #
class TestMalformedSchedules:
    def test_string_entries_in_schedules_are_ignored(self, home):
        home["schedules"].insert(0, "garbage")
        assert app.selected_schedule(home)["id"] == "therm1"
        assert app.scheduled_setpoint(home, ROOM_ID, rome(2026, 11, 16, 10, 0)) == 20.0
        assert app.schedule_summary(home)["name"] == "Inverno"

    def test_junk_in_timetable_and_zones(self, home):
        sched = app.selected_schedule(home)
        sched["timetable"].append("x")
        sched["timetable"].append({"zone_id": 0})  # no m_offset
        sched["zones"].append("y")
        sched["zones"][0]["rooms"].append("z")
        assert app.scheduled_setpoint(home, ROOM_ID, rome(2026, 11, 16, 10, 0)) == 20.0
        assert app.upcoming_setpoint(home, ROOM_ID, rome(2026, 11, 16, 6, 30), 60) == 20.0
        assert len(app.schedule_summary(home)["timetable"]) == 15

    def test_diagnostics_failure_does_not_stop_the_run(self, monday_10, monkeypatch):
        def boom(*a, **k):
            raise ValueError("bad diag")
        monkeypatch.setattr(app, "rooms_overview", boom)
        _, _, http, go = make_run(monday_10)
        log = go()
        assert log["decision"] == "write" and http.posts
        assert log["diagnostics_error"] == "ValueError: bad diag"


def test_negative_offset_release_and_negligible():
    cfg = make_config(min_offset=-2.0)
    # valve 0.1 below the station: |offset| < 0.25 -> negligible, not a write
    d, log = run_decide(cfg, room_status=room(therm_measured_temperature=20.4), t_module=20.5)
    assert d.label == "skip:offset_negligible"
    # valve 1.0 below the station: correct downwards
    d, log = run_decide(cfg, room_status=room(therm_measured_temperature=19.5), t_module=20.5)
    assert d.action == "write" and d.new_sp == 19.0
