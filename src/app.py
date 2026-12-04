"""Netatmo TRV compensator.

Every run reads the valve (NRV) temperature and the reference temperature of a
Netatmo weather-station module in the same room, then sets a compensated manual
setpoint on the valve with a short ``endtime``. If this function stops running,
the manual setpoint expires by itself and the room goes back to the Netatmo
schedule (dead-man switch).

Only stdlib + boto3 (bundled with the Lambda runtime).
"""

from __future__ import annotations

import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

API_BASE = "https://api.netatmo.com"
HTTP_TIMEOUT_S = 10
RETRY_BACKOFF_S = 1.0

SP_MIN = 7.0
SP_MAX = 30.0
RELEASE_OFFSET_THRESHOLD = 0.25
# Tolerances used to recognise a manual setpoint written by this function.
SP_MATCH_TOLERANCE = 0.05
ENDTIME_MATCH_TOLERANCE_S = 90

MINUTES_PER_WEEK = 7 * 24 * 60
RUN_INTERVAL_S = 600  # EventBridge schedule: one run every 10 minutes
OUTLIER_C = 1.0  # offsets further than this from the median of recent runs are ignored
PLAUSIBLE_MIN_C = 5.0  # room readings outside this range are treated as glitches
PLAUSIBLE_MAX_C = 35.0
FLOW_ADVICE_HOUR = 7  # local hour after which the night is over and the advice is evaluated
OUTDOOR_NIGHTS_KEPT = 7
OUTDOOR_MAX_AGE_S = 3600


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Config:
    home_id: str
    room_id: str
    station_device_id: str
    indoor_module_id: str = ""
    max_offset: float = 3.0
    min_offset: float = 0.0
    hysteresis: float = 0.5
    manual_duration_minutes: int = 40
    renew_before_minutes: int = 15
    max_sensor_age_minutes: int = 30
    anticipation_minutes: int = 60
    window_pause_minutes: int = 60
    offset_smoothing_runs: int = 3
    outdoor_probe: bool = False  # boiler has its own outdoor probe: no flow temperature advice
    flow_cold_night_c: float = 0.0
    flow_mild_night_c: float = 3.0
    flow_advice_nights: int = 2
    flow_temp_high: float = 60.0
    flow_temp_low: float = 55.0
    dry_run: bool = True
    parameter_prefix: str = "/netatmo-trv"

    @classmethod
    def from_env(cls, env: Optional[dict] = None) -> "Config":
        e = os.environ if env is None else env
        return cls(
            home_id=e["HOME_ID"],
            room_id=e["ROOM_ID"],
            station_device_id=e["STATION_DEVICE_ID"],
            indoor_module_id=e.get("INDOOR_MODULE_ID", "").strip(),
            max_offset=float(e.get("MAX_OFFSET", "3.0")),
            min_offset=float(e.get("MIN_OFFSET", "0.0")),
            hysteresis=float(e.get("HYSTERESIS", "0.5")),
            manual_duration_minutes=int(e.get("MANUAL_DURATION_MINUTES", "40")),
            renew_before_minutes=int(e.get("RENEW_BEFORE_MINUTES", "15")),
            max_sensor_age_minutes=int(e.get("MAX_SENSOR_AGE_MINUTES", "30")),
            anticipation_minutes=int(e.get("ANTICIPATION_MINUTES", "60")),
            window_pause_minutes=int(e.get("WINDOW_PAUSE_MINUTES", "60")),
            offset_smoothing_runs=max(1, int(e.get("OFFSET_SMOOTHING_RUNS", "3"))),
            outdoor_probe=e.get("OUTDOOR_PROBE", "false").strip().lower() == "true",
            flow_cold_night_c=float(e.get("FLOW_ADVICE_COLD_NIGHT", "0")),
            flow_mild_night_c=float(e.get("FLOW_ADVICE_MILD_NIGHT", "3")),
            flow_advice_nights=max(1, int(e.get("FLOW_ADVICE_NIGHTS", "2"))),
            flow_temp_high=float(e.get("FLOW_TEMP_HIGH", "60")),
            flow_temp_low=float(e.get("FLOW_TEMP_LOW", "55")),
            # Anything other than an explicit "false" keeps dry run on.
            dry_run=e.get("DRY_RUN", "true").strip().lower() != "false",
            parameter_prefix=e.get("PARAMETER_PREFIX", "/netatmo-trv").rstrip("/"),
        )

    def param(self, name: str) -> str:
        return f"{self.parameter_prefix}/{name}"


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class NetatmoError(Exception):
    """Any failure talking to the Netatmo API."""


class InvalidGrantError(NetatmoError):
    """The refresh token was rejected: it must be regenerated (see README)."""


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
HttpFn = Callable[[str, str, Optional[dict], dict], tuple]


def urllib_http(method: str, url: str, form: Optional[dict], headers: dict) -> tuple:
    """Perform one HTTP request. Returns (status, body_text).

    HTTP error statuses are returned, not raised; network errors raise URLError.
    """
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=dict(headers))
    if data is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded;charset=UTF-8")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def _error_message(body: str) -> str:
    """Extract a short error description from a Netatmo error body (never contains secrets)."""
    try:
        parsed = json.loads(body)
    except ValueError:
        return body[:200]
    err = parsed.get("error")
    if isinstance(err, dict):
        return f"{err.get('code')}: {err.get('message')}"
    if isinstance(err, str):
        return err
    return body[:200]


class NetatmoClient:
    def __init__(
        self,
        http: HttpFn = urllib_http,
        sleep: Callable[[float], None] = time.sleep,
        base_url: str = API_BASE,
    ):
        self._http = http
        self._sleep = sleep
        self._base = base_url
        self._access_token: Optional[str] = None

    # -- low level -------------------------------------------------------- #
    def _request(self, method: str, path: str, form: Optional[dict] = None,
                 query: Optional[dict] = None, auth: bool = True) -> dict:
        url = self._base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Accept": "application/json"}
        if auth:
            if not self._access_token:
                raise NetatmoError("access token not available")
            headers["Authorization"] = f"Bearer {self._access_token}"

        last_exc: Optional[Exception] = None
        for attempt in range(2):  # one retry on 5xx / network errors
            if attempt:
                self._sleep(RETRY_BACKOFF_S)
            try:
                status, body = self._http(method, url, form, headers)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = NetatmoError(f"{method} {path}: network error: {exc}")
                continue
            if status >= 500:
                last_exc = NetatmoError(f"{method} {path}: HTTP {status}: {_error_message(body)}")
                continue
            if status >= 400:
                msg = _error_message(body)
                if path == "/oauth2/token" and "invalid_grant" in msg:
                    raise InvalidGrantError(
                        "refresh token rejected (invalid_grant): regenerate it and "
                        "rerun scripts/bootstrap_tokens.sh"
                    )
                raise NetatmoError(f"{method} {path}: HTTP {status}: {msg}")
            try:
                return json.loads(body)
            except ValueError as exc:
                raise NetatmoError(f"{method} {path}: invalid JSON response") from exc
        assert last_exc is not None
        raise last_exc

    # -- API -------------------------------------------------------------- #
    def refresh(self, client_id: str, client_secret: str, refresh_token: str) -> dict:
        data = self._request(
            "POST", "/oauth2/token", auth=False,
            form={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
        if not data.get("access_token") or not data.get("refresh_token"):
            raise NetatmoError("token response without access_token/refresh_token")
        self._access_token = data["access_token"]
        return data

    def homesdata(self, home_id: str) -> dict:
        return self._request("GET", "/api/homesdata", query={"home_id": home_id})

    def homestatus(self, home_id: str) -> dict:
        return self._request("GET", "/api/homestatus", query={"home_id": home_id})

    def getstationsdata(self, device_id: str) -> dict:
        return self._request("GET", "/api/getstationsdata", query={"device_id": device_id})

    def set_room_manual(self, home_id: str, room_id: str, temp: float, endtime: int) -> dict:
        return self._check_ok(self._request(
            "POST", "/api/setroomthermpoint",
            form={"home_id": home_id, "room_id": room_id, "mode": "manual",
                  "temp": f"{temp:.1f}", "endtime": str(int(endtime))},
        ))

    def release_room(self, home_id: str, room_id: str) -> dict:
        return self._check_ok(self._request(
            "POST", "/api/setroomthermpoint",
            form={"home_id": home_id, "room_id": room_id, "mode": "home"},
        ))

    @staticmethod
    def _check_ok(resp: dict) -> dict:
        if resp.get("status") != "ok":
            raise NetatmoError(f"setroomthermpoint: unexpected response status {resp.get('status')!r}")
        return resp


# --------------------------------------------------------------------------- #
# SSM
# --------------------------------------------------------------------------- #
class SsmStore:
    def __init__(self, client: Any, config: Config):
        self._ssm = client
        self._cfg = config

    def get(self, name: str, decrypt: bool = False) -> str:
        resp = self._ssm.get_parameter(Name=self._cfg.param(name), WithDecryption=decrypt)
        return resp["Parameter"]["Value"]

    def put_refresh_token(self, token: str) -> None:
        # Any exception propagates: we must not proceed if the rotated token is lost.
        self._ssm.put_parameter(
            Name=self._cfg.param("refresh_token"), Value=token,
            Type="SecureString", Overwrite=True,
        )

    def get_state(self) -> dict:
        try:
            raw = self.get("state")
        except Exception as exc:  # ParameterNotFound on first run
            if type(exc).__name__ == "ParameterNotFound" or "ParameterNotFound" in str(exc):
                return {}
            raise
        try:
            state = json.loads(raw)
        except ValueError:
            return {}
        return state if isinstance(state, dict) else {}

    def put_state(self, state: dict) -> None:
        self._ssm.put_parameter(
            Name=self._cfg.param("state"), Value=json.dumps(state, sort_keys=True),
            Type="String", Overwrite=True,
        )


# --------------------------------------------------------------------------- #
# Pure logic
# --------------------------------------------------------------------------- #
def clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def round_half(value: float) -> float:
    """Round to the nearest 0.5 (halves rounded up, no banker's rounding)."""
    return math.floor(value * 2 + 0.5) / 2


def minutes_since_monday(now_utc: datetime, tz_name: str) -> int:
    local = now_utc.astimezone(ZoneInfo(tz_name))
    return local.weekday() * 1440 + local.hour * 60 + local.minute


def find_home(homesdata: dict, home_id: str) -> dict:
    for home in homesdata.get("body", {}).get("homes", []):
        if home.get("id") == home_id:
            return home
    raise NetatmoError(f"home {home_id} not found in homesdata")


def selected_schedule(home: dict) -> Optional[dict]:
    for sched in home.get("schedules") or []:
        # Netatmo occasionally returns malformed entries: ignore anything that is not an object.
        if not isinstance(sched, dict):
            continue
        # Homes can have several schedule types (therm, cooling, event...).
        if sched.get("selected") and sched.get("type", "therm") == "therm":
            return sched
    return None


def _timetable(sched: dict) -> list:
    """Valid timetable entries, sorted by m_offset."""
    slots = [t for t in sched.get("timetable") or []
             if isinstance(t, dict) and isinstance(t.get("m_offset"), (int, float))]
    return sorted(slots, key=lambda t: t["m_offset"])


def _zone_room_temp(sched: dict, zone_id, room_id: str) -> Optional[float]:
    zone = next((z for z in sched.get("zones") or [] if isinstance(z, dict) and z.get("id") == zone_id),
                None)
    if zone is None:
        return None
    for room in zone.get("rooms") or []:
        if isinstance(room, dict) and str(room.get("id")) == room_id and room.get("therm_setpoint_temperature") is not None:
            return float(room["therm_setpoint_temperature"])
    # Older schedules expose per-room temperatures as rooms_temp[].
    for room in zone.get("rooms_temp") or []:
        if isinstance(room, dict) and str(room.get("room_id")) == room_id and room.get("temp") is not None:
            return float(room["temp"])
    return None


def scheduled_setpoint(home: dict, room_id: str, now_utc: datetime) -> Optional[float]:
    """Setpoint of the active schedule slot for ``room_id`` at ``now_utc``.

    The active slot is the timetable entry with the largest ``m_offset`` <= the
    minutes elapsed since Monday 00:00 in the home's timezone. If no entry
    qualifies (first entry after Monday 00:00), the last slot of the week -
    Sunday's - is still active.
    """
    sched = selected_schedule(home)
    slots = _timetable(sched) if sched else []
    if not slots:
        return None
    now_min = minutes_since_monday(now_utc, home["timezone"])
    active = None
    for slot in slots:
        if slot["m_offset"] <= now_min:
            active = slot
        else:
            break
    if active is None:
        active = slots[-1]  # wrap Sunday -> Monday
    return _zone_room_temp(sched, active["zone_id"], room_id)


def upcoming_setpoint(home: dict, room_id: str, now_utc: datetime, minutes: int) -> Optional[float]:
    """Highest setpoint for ``room_id`` among the slots starting within the next
    ``minutes`` (wrapping Sunday -> Monday). None if no slot starts in that window."""
    if minutes <= 0:
        return None
    sched = selected_schedule(home)
    slots = _timetable(sched) if sched else []
    if not slots:
        return None
    now_min = minutes_since_monday(now_utc, home["timezone"])
    temps = []
    for slot in slots:
        delta = (slot["m_offset"] - now_min) % MINUTES_PER_WEEK
        if 0 < delta <= minutes:
            t = _zone_room_temp(sched, slot["zone_id"], room_id)
            if t is not None:
                temps.append(t)
    return max(temps) if temps else None


def find_room_status(homestatus: dict, room_id: str) -> dict:
    for room in homestatus.get("body", {}).get("home", {}).get("rooms", []):
        if str(room.get("id")) == room_id:
            return room
    raise NetatmoError(f"room {room_id} not found in homestatus")


def heating_overview(home: dict, homestatus: dict) -> dict:
    """Diagnostics: heat request of every room (by name) and boiler status of the thermostat(s)."""
    names = {str(r.get("id")): r.get("name") or str(r.get("id")) for r in home.get("rooms", [])}
    body = homestatus.get("body", {}).get("home", {})
    requests = {names.get(str(r.get("id")), str(r.get("id"))): r.get("heating_power_request")
                for r in body.get("rooms", []) if r.get("heating_power_request") is not None}
    boiler = [m.get("boiler_status") for m in body.get("modules", []) if "boiler_status" in m]
    return {"rooms_power_request": requests,
            "boiler_status": boiler[0] if len(boiler) == 1 else (boiler or None)}


HEATING_DEVICE_TYPES = ("NRV", "NATherm1", "OTM")  # valves and thermostats


def room_devices(home: dict, homestatus: dict) -> dict:
    """room_id -> [valve/thermostat status]. The API only exposes battery,
    signal and reachability per device; temperature and setpoint are per room."""
    meta = {m.get("id"): m for m in home.get("modules", [])}
    status = {m.get("id"): m for m in homestatus.get("body", {}).get("home", {}).get("modules", [])}
    out: dict = {}
    for room in home.get("rooms", []):
        devices = []
        for mid in room.get("module_ids", []):
            m = {**meta.get(mid, {}), **status.get(mid, {})}
            if m.get("type") not in HEATING_DEVICE_TYPES:
                continue
            devices.append({
                "id": mid,
                "type": m.get("type"),
                "name": meta.get(mid, {}).get("name") or None,
                "reachable": m.get("reachable"),
                "battery_state": m.get("battery_state"),
                "battery_level": m.get("battery_level"),
                "rf_strength": m.get("rf_strength"),
            })
        if devices:
            out[str(room.get("id"))] = devices
    return out


def rooms_overview(home: dict, homestatus: dict, own_room_id: str) -> list:
    """Diagnostics: temperature, setpoint and mode of every heated room, plus its devices."""
    names = {str(r.get("id")): r.get("name") for r in home.get("rooms", [])}
    devices = room_devices(home, homestatus)
    rooms = []
    for r in homestatus.get("body", {}).get("home", {}).get("rooms", []):
        rid = str(r.get("id"))
        if r.get("therm_measured_temperature") is None and r.get("therm_setpoint_temperature") is None:
            continue  # e.g. a room holding only the outdoor module
        rooms.append({
            "id": rid,
            "name": names.get(rid) or rid,
            "t": r.get("therm_measured_temperature"),
            "sp": r.get("therm_setpoint_temperature"),
            "mode": r.get("therm_setpoint_mode"),
            "end_time": r.get("therm_setpoint_end_time"),
            "power": r.get("heating_power_request"),
            "reachable": r.get("reachable"),
            "open_window": r.get("open_window"),
            "anticipating": r.get("anticipating"),
            "compensated": rid == own_room_id,
            "devices": devices.get(rid, []),
        })
    return rooms


def schedule_summary(home: dict) -> Optional[dict]:
    """The active heating schedule in a dashboard-friendly shape (room names instead of ids)."""
    sched = selected_schedule(home)
    if not sched:
        return None
    names = {str(r.get("id")): r.get("name") or str(r.get("id")) for r in home.get("rooms", [])}
    zones = []
    for z in sched.get("zones") or []:
        if not isinstance(z, dict):
            continue
        temps = {}
        for r in z.get("rooms") or []:
            if isinstance(r, dict) and r.get("therm_setpoint_temperature") is not None:
                temps[names.get(str(r.get("id")), str(r.get("id")))] = r["therm_setpoint_temperature"]
        for r in z.get("rooms_temp") or []:
            if isinstance(r, dict) and r.get("temp") is not None:
                temps.setdefault(names.get(str(r.get("room_id")), str(r.get("room_id"))), r["temp"])
        zones.append({"id": z.get("id"), "name": z.get("name"), "type": z.get("type"), "rooms": temps})
    return {
        "id": sched.get("id"),
        "name": sched.get("name"),
        "timezone": home.get("timezone"),
        "hg_temp": sched.get("hg_temp"),
        "away_temp": sched.get("away_temp"),
        "zones": zones,
        "timetable": [{"zone_id": t.get("zone_id"), "m_offset": t["m_offset"]} for t in _timetable(sched)],
    }


def reference_reading(stations: dict, device_id: str, module_id: str) -> tuple:
    """Return (temperature, time_utc) for the station or the indoor module, or (None, None)."""
    for dev in stations.get("body", {}).get("devices", []):
        if dev.get("_id") != device_id:
            continue
        source = dev
        if module_id:
            source = next((m for m in dev.get("modules", []) if m.get("_id") == module_id), None)
            if source is None:
                return None, None
        dash = source.get("dashboard_data") or {}
        return dash.get("Temperature"), dash.get("time_utc")
    return None, None


def outdoor_reading(stations: dict, device_id: str) -> Optional[dict]:
    """Latest data of the station's outdoor module (NAModule1), or None."""
    for dev in stations.get("body", {}).get("devices", []):
        if dev.get("_id") != device_id:
            continue
        for mod in dev.get("modules", []):
            if mod.get("type") == "NAModule1":
                dash = mod.get("dashboard_data") or {}
                return {"t": dash.get("Temperature"), "min": dash.get("min_temp"),
                        "date_min": dash.get("date_min_temp"), "time_utc": dash.get("time_utc")}
    return None


def _num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def flow_advice(cfg: Config, state: dict, outdoor: Optional[dict], now_utc: datetime,
                tz_name: str, log: dict) -> tuple:
    """Advice on the boiler's heating flow temperature from the night minimum outdoors.

    Night (00:00-07:00 local): track the lowest outdoor reading in the state.
    First run after 07:00: store that night's minimum (also using Netatmo's own
    min_temp of the day when available) and compare the last
    ``flow_advice_nights`` consecutive nights with the thresholds. A message is
    returned only when the advice changes, so the person gets one email per
    change, not one per day. Returns (state updates, (subject, body) or None).
    """
    if cfg.outdoor_probe:
        return {}, None
    local = now_utc.astimezone(ZoneInfo(tz_name))
    today = local.date()
    key = today.isoformat()
    now_ts = int(now_utc.timestamp())
    fresh = (outdoor is not None and _num(outdoor.get("t")) and _num(outdoor.get("time_utc"))
             and 0 <= now_ts - outdoor["time_utc"] <= OUTDOOR_MAX_AGE_S
             and -40 <= outdoor["t"] <= 45)
    if fresh:
        log["outdoor_t"] = outdoor["t"]
    acc = state.get("outdoor_night") if isinstance(state.get("outdoor_night"), dict) else {}
    acc_min = acc.get("min") if acc.get("date") == key and _num(acc.get("min")) else None
    updates: dict = {}

    if local.hour < FLOW_ADVICE_HOUR:
        if fresh and (acc_min is None or outdoor["t"] < acc_min):
            updates["outdoor_night"] = {"date": key, "min": round(float(outdoor["t"]), 1)}
        return updates, None

    nights = state.get("outdoor_nights") if isinstance(state.get("outdoor_nights"), dict) else {}
    if key in nights:
        return {}, None
    candidates = [acc_min] if acc_min is not None else []
    if fresh and _num(outdoor.get("min")) and _num(outdoor.get("date_min")):
        midnight = datetime(today.year, today.month, today.day, tzinfo=local.tzinfo)
        if outdoor["date_min"] >= midnight.timestamp() and -40 <= outdoor["min"] <= 45:
            candidates.append(float(outdoor["min"]))
    if not candidates:
        return {}, None  # no usable reading: try again on the next run
    night_min = round(min(candidates), 1)
    log["outdoor_night_min"] = night_min
    nights = {k: v for k, v in nights.items() if _num(v)}
    nights[key] = night_min
    nights = dict(sorted(nights.items())[-OUTDOOR_NIGHTS_KEPT:])
    updates.update(outdoor_nights=nights, outdoor_night=None)

    n = cfg.flow_advice_nights
    days = [(today - timedelta(days=i)).isoformat() for i in range(n)][::-1]
    want = None
    if all(d in nights for d in days):
        values = [nights[d] for d in days]
        if all(v < cfg.flow_cold_night_c for v in values):
            want = "high"
        elif all(v > cfg.flow_mild_night_c for v in values):
            want = "low"
    current = state.get("flow_advice")
    log["flow_advice"] = want or current
    if want is None or want == current:
        return updates, None
    updates["flow_advice"] = want
    listed = ", ".join(f"{d[8:10]}/{d[5:7]} {nights[d]:+.1f} °C" for d in days)
    if want == "high":
        subject = f"Caldaia: alza la mandata a {cfg.flow_temp_high:g} °C"
        body = (f"Minime notturne all'esterno delle ultime {n} notti: {listed} "
                f"(tutte sotto {cfg.flow_cold_night_c:g} °C).\n\n"
                f"Consiglio: porta la mandata del riscaldamento a {cfg.flow_temp_high:g} °C, "
                "se non l'hai già fatto.")
    else:
        subject = f"Caldaia: puoi riportare la mandata a {cfg.flow_temp_low:g} °C"
        body = (f"Minime notturne all'esterno delle ultime {n} notti: {listed} "
                f"(tutte sopra {cfg.flow_mild_night_c:g} °C).\n\n"
                f"Consiglio: riporta la mandata del riscaldamento a {cfg.flow_temp_low:g} °C, "
                "se non l'hai già fatto.")
    body += ("\n\nRiceverai un nuovo avviso solo quando cambia il consiglio. "
             "Se monti la sonda esterna sulla caldaia, imposta OutdoorProbe=true.")
    return updates, (subject, body)


def is_our_manual(room: dict, state: dict) -> bool:
    if room.get("therm_setpoint_mode") != "manual":
        return False
    last_sp = state.get("last_setpoint")
    last_end = state.get("last_endtime")
    if last_sp is None or last_end is None:
        return False
    sp = room.get("therm_setpoint_temperature")
    end = room.get("therm_setpoint_end_time")
    if sp is None or end is None:
        return False
    return (abs(float(sp) - float(last_sp)) <= SP_MATCH_TOLERANCE
            and abs(int(end) - int(last_end)) <= ENDTIME_MATCH_TOLERANCE_S)


def minutes_since_window(state: dict, now_ts: int) -> Optional[float]:
    """Minutes since a run last saw the window open, None if never (or invalid)."""
    seen = state.get("window_open_ts")
    if not isinstance(seen, (int, float)) or isinstance(seen, bool) or seen > now_ts:
        return None
    return (now_ts - seen) / 60.0


def robust_mean(values: list) -> Optional[float]:
    """Mean of the values within OUTLIER_C of their median; None if none qualifies.

    A plain median would follow the valve's 0.5 °C steps (18.0, 18.5, 18.0 ->
    median flips), a plain mean would be dragged by a single bogus reading.
    With two values that disagree there is no way to tell which one is wrong.
    """
    ordered = sorted(values)
    n = len(ordered)
    median = ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2
    kept = [v for v in values if abs(v - median) <= OUTLIER_C]
    return sum(kept) / len(kept) if kept else None


def smooth_offset(samples, now_ts: int, raw: float, runs: int) -> tuple:
    """Combine ``raw`` with the offsets of the previous ``runs - 1`` runs.

    The valve reports its temperature in 0.5 °C steps, so the raw offset jumps
    back and forth between two values; averaging a few runs keeps the setpoint
    still, and the robust mean ignores a single bogus reading. Only samples from
    the last ``runs - 1`` run intervals (plus a 5-minute margin) count, so after
    a gap the raw offset is used again.
    Returns (offset or None if the readings disagree, samples to keep incl. the current one).
    """
    max_age = (runs - 1) * RUN_INTERVAL_S + RUN_INTERVAL_S // 2
    valid = []
    for item in samples if isinstance(samples, list) else []:
        if (isinstance(item, (list, tuple)) and len(item) == 2
                and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in item)
                and 0 < now_ts - item[0] <= max_age):
            valid.append([int(item[0]), float(item[1])])
    valid.sort()
    kept = valid[-(runs - 1):] if runs > 1 else []
    kept.append([now_ts, round(float(raw), 2)])
    return robust_mean([v for _, v in kept]), kept


@dataclass
class Decision:
    action: str  # "write" | "release" | "skip"
    reason: str = ""
    new_sp: Optional[float] = None
    endtime: Optional[int] = None
    offset_samples: Optional[list] = None  # to persist in the state, None = unchanged

    @property
    def label(self) -> str:
        return f"skip:{self.reason}" if self.action == "skip" else self.action


def compensation_base(*, target: float, room_mode: Optional[str], ours: bool,
                      current_sp: Optional[float], upcoming: Optional[float]) -> tuple:
    """Temperature to compensate on top of, and why.

    - Room following the schedule: Netatmo may already be anticipating the next
      slot (therm_setpoint_temperature above the slot's target). Keep that.
    - Room in our manual: Netatmo no longer anticipates, so look ahead at the
      slots starting soon and use the highest one.
    """
    if not ours and room_mode in ("schedule", "home") and current_sp is not None \
            and float(current_sp) > target:
        return float(current_sp), "netatmo_anticipation"
    if ours and upcoming is not None and upcoming > target:
        return upcoming, "lookahead"
    return target, "schedule"


def decide(cfg: Config, *, home_mode: Optional[str], room: dict, state: dict,
           target: Optional[float], t_module: Optional[float], module_time: Optional[int],
           now_ts: int, log: dict, upcoming: Optional[float] = None) -> Decision:
    """Pure decision function. Fills ``log`` with the computed values.

    ``target`` is the setpoint of the current schedule slot, ``upcoming`` the
    highest setpoint of the slots starting within ``anticipation_minutes``.
    """
    t_valve = room.get("therm_measured_temperature")
    room_mode = room.get("therm_setpoint_mode")
    current_sp = room.get("therm_setpoint_temperature")
    log.update(t_valve=t_valve, t_module=t_module, room_mode=room_mode,
               current_sp=current_sp, target=target, home_mode=home_mode,
               anticipating=room.get("anticipating"), upcoming_target=upcoming,
               open_window=room.get("open_window"))

    if home_mode != "schedule":
        return Decision("skip", f"home_mode_{home_mode}")

    if t_module is None or module_time is None:
        return Decision("skip", "module_missing")
    age_min = (now_ts - int(module_time)) / 60.0
    log["module_age_min"] = round(age_min, 1)
    if age_min > cfg.max_sensor_age_minutes:
        return Decision("skip", "module_stale")

    if t_valve is None or room.get("reachable") is False:
        return Decision("skip", "valve_unreachable")
    if not all(PLAUSIBLE_MIN_C <= float(t) <= PLAUSIBLE_MAX_C for t in (t_valve, t_module)):
        # A glitch in the cloud data: send nothing, a manual of ours simply expires.
        return Decision("skip", "implausible_reading")

    ours = is_our_manual(room, state)
    log["ours"] = ours
    if room_mode == "manual" and not ours:
        return Decision("skip", "user_override")
    if room_mode not in ("manual", "schedule", "home"):
        # max (boost), off, hg, away at room level: someone else's choice.
        return Decision("skip", f"room_mode_{room_mode}")

    # Airing the room cools the valve and the station at different speeds, so the
    # offset is meaningless until they settle. Send nothing: Netatmo pauses the
    # heating by itself, and a manual of ours simply expires.
    if room.get("open_window") is True:
        return Decision("skip", "open_window")
    since_window = minutes_since_window(state, now_ts)
    if since_window is not None and since_window < cfg.window_pause_minutes:
        log["window_pause_remaining_min"] = round(cfg.window_pause_minutes - since_window, 1)
        return Decision("skip", "window_settling")

    if target is None:
        return Decision("skip", "no_scheduled_setpoint")

    base, base_reason = compensation_base(target=target, room_mode=room_mode, ours=ours,
                                          current_sp=current_sp, upcoming=upcoming)
    log.update(base=base, base_reason=base_reason)

    raw = float(t_valve) - float(t_module)
    samples = None
    if cfg.offset_smoothing_runs > 1:
        raw_avg, samples = smooth_offset(state.get("offset_samples"), now_ts, raw,
                                         cfg.offset_smoothing_runs)
        log.update(raw_offset=round(raw, 2), offset_runs=len(samples))
        if raw_avg is None:
            # Two very different readings in a row: wait for a third one.
            return Decision("skip", "offset_unstable", offset_samples=samples)
    else:
        raw_avg = raw
    offset = clamp(raw_avg, cfg.min_offset, cfg.max_offset)
    log["offset"] = round(offset, 2)
    new_sp = clamp(round_half(base + offset), SP_MIN, SP_MAX)
    log["new_sp"] = new_sp

    def done(decision: Decision) -> Decision:
        decision.offset_samples = samples
        return decision

    if abs(offset) < RELEASE_OFFSET_THRESHOLD:
        if ours:
            return done(Decision("release", new_sp=None))
        # Room already follows the schedule: a manual at target+0 would be pointless.
        return done(Decision("skip", "offset_negligible", new_sp=new_sp))

    endtime = now_ts + cfg.manual_duration_minutes * 60
    if not ours:
        return done(Decision("write", new_sp=new_sp, endtime=endtime))
    if current_sp is None or abs(new_sp - float(current_sp)) >= cfg.hysteresis:
        return done(Decision("write", new_sp=new_sp, endtime=endtime))
    remaining_s = int(room.get("therm_setpoint_end_time") or 0) - now_ts
    log["endtime_remaining_min"] = round(remaining_s / 60.0, 1)
    if remaining_s < cfg.renew_before_minutes * 60:
        return done(Decision("write", new_sp=new_sp, endtime=endtime))
    return done(Decision("skip", "within_hysteresis", new_sp=new_sp))


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def run(cfg: Config, store: SsmStore, api: NetatmoClient, now: Optional[datetime] = None,
        notify: Optional[Callable[[str, str], None]] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    now_ts = int(now.timestamp())
    log: dict = {"dry_run": cfg.dry_run, "home_id": cfg.home_id, "room_id": cfg.room_id,
                 "ts": now_ts, "time_utc": now.isoformat()}

    # 1. Token refresh, then persist the rotated refresh token before anything else.
    client_id = store.get("client_id")
    client_secret = store.get("client_secret", decrypt=True)
    refresh_token = store.get("refresh_token", decrypt=True)
    tokens = api.refresh(client_id, client_secret, refresh_token)
    if tokens["refresh_token"] != refresh_token:
        store.put_refresh_token(tokens["refresh_token"])

    # 2. Reads.
    home = find_home(api.homesdata(cfg.home_id), cfg.home_id)
    status = api.homestatus(cfg.home_id)
    stations = api.getstationsdata(cfg.station_device_id)

    room = find_room_status(status, cfg.room_id)
    # Diagnostics for the log/dashboard: never allowed to break the compensation.
    try:
        log.update(heating_overview(home, status))
        log["rooms"] = rooms_overview(home, status, cfg.room_id)
        log["schedule"] = schedule_summary(home)  # popped before logging, saved to S3 separately
    except Exception as exc:
        log["diagnostics_error"] = f"{type(exc).__name__}: {exc}"
    log["heating_power_request"] = room.get("heating_power_request")
    home_mode = home.get("therm_mode") or status.get("body", {}).get("home", {}).get("therm_mode")
    target = scheduled_setpoint(home, cfg.room_id, now)
    upcoming = upcoming_setpoint(home, cfg.room_id, now, cfg.anticipation_minutes)
    t_module, module_time = reference_reading(stations, cfg.station_device_id, cfg.indoor_module_id)
    state = store.get_state()

    # Flow temperature advice: diagnostics only, never allowed to break the compensation.
    advice_dirty = False
    try:
        updates, message = flow_advice(cfg, state, outdoor_reading(stations, cfg.station_device_id),
                                       now, home.get("timezone") or "Europe/Rome", log)
        if message:
            if cfg.dry_run or notify is None:
                log["flow_advice_message"] = message[0]  # dry run / no topic: log only
            else:
                try:
                    notify(*message)
                    log["flow_advice_sent"] = message[0]
                except Exception as exc:
                    updates.pop("flow_advice", None)  # not sent: try again on the next run
                    log["flow_advice_error"] = f"{type(exc).__name__}: {exc}"
        if updates:
            state = {k: v for k, v in {**state, **updates}.items() if v is not None}
            advice_dirty = True
    except Exception as exc:
        log["flow_advice_error"] = f"{type(exc).__name__}: {exc}"

    decision = decide(cfg, home_mode=home_mode, room=room, state=state, target=target,
                      t_module=t_module, module_time=module_time, now_ts=now_ts, log=log,
                      upcoming=upcoming)
    log["decision"] = decision.label
    log.setdefault("new_sp", decision.new_sp)

    # 3. Writes (skipped in dry run).
    if not cfg.dry_run:
        # The state is always merged, never replaced: last_setpoint/last_endtime
        # identify our manual, offset_samples feed the smoothing.
        new_state = None
        if decision.action == "write":
            api.set_room_manual(cfg.home_id, cfg.room_id, decision.new_sp, decision.endtime)
            new_state = {**state, "last_setpoint": decision.new_sp,
                         "last_endtime": decision.endtime, "last_write_utc": now.isoformat()}
            new_state.pop("last_action", None)
        elif decision.action == "release":
            api.release_room(cfg.home_id, cfg.room_id)
            new_state = {**state, "last_setpoint": None, "last_endtime": None,
                         "last_write_utc": now.isoformat(), "last_action": "release"}
        if new_state is not None:
            # Writes only happen once a window pause is over.
            new_state.pop("window_open_ts", None)
        elif room.get("open_window") is True:
            # Airing makes the collected offsets meaningless: start again afterwards.
            new_state = {k: v for k, v in state.items() if k != "offset_samples"}
            new_state["window_open_ts"] = now_ts
        if new_state is not None:
            if decision.offset_samples is not None:
                new_state["offset_samples"] = decision.offset_samples
            store.put_state(new_state)
        elif decision.offset_samples is not None:
            # Only the smoothing samples changed: losing them is harmless.
            try:
                store.put_state({**state, "offset_samples": decision.offset_samples})
            except Exception as exc:
                log["state_warning"] = f"{type(exc).__name__}: {exc}"
        elif advice_dirty:
            try:
                store.put_state(state)
            except Exception as exc:
                log["state_warning"] = f"{type(exc).__name__}: {exc}"
    if decision.endtime:
        log["endtime"] = decision.endtime
    return log


def _emit(record: dict) -> None:
    print(json.dumps(record, sort_keys=True, default=str))


# --------------------------------------------------------------------------- #
# Dashboard status (S3) - diagnostics only, never affects the valve logic
# --------------------------------------------------------------------------- #
HISTORY_KEEP_S = 24 * 3600
HISTORY_FIELDS = ("ts", "trigger", "decision", "t_valve", "t_module", "target", "base", "offset",
                  "new_sp", "current_sp", "room_mode", "heating_power_request", "boiler_status")


class StatusStore:
    """Writes data/status.json (last run), data/history.json (last 24 h) and
    data/schedule.json (active heating schedule) to S3."""

    def __init__(self, s3: Any, bucket: str):
        self._s3 = s3
        self._bucket = bucket

    def _get_json(self, key: str, default):
        try:
            obj = self._s3.get_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            if "NoSuchKey" in type(exc).__name__ or "NoSuchKey" in str(exc):
                return default
            raise
        try:
            return json.loads(obj["Body"].read())
        except ValueError:
            return default

    def _put_json(self, key: str, data) -> None:
        self._s3.put_object(Bucket=self._bucket, Key=key, ContentType="application/json",
                            CacheControl="no-store",
                            Body=json.dumps(data, sort_keys=True, default=str).encode())

    def save(self, record: dict, schedule: Optional[dict] = None) -> None:
        self._put_json("data/status.json", record)
        if schedule:
            self._put_json("data/schedule.json", dict(schedule, updated_ts=record.get("ts")))
        history = self._get_json("data/history.json", [])
        if not isinstance(history, list):
            history = []
        history.append({k: record.get(k) for k in HISTORY_FIELDS})
        cutoff = int(record.get("ts") or time.time()) - HISTORY_KEEP_S
        history = [h for h in history if isinstance(h, dict) and (h.get("ts") or 0) >= cutoff]
        self._put_json("data/history.json", history)


def _execute(trigger: str) -> tuple:
    """Run once. Returns (record, exception or None). Never raises."""
    import boto3  # imported lazily so unit tests do not need boto3

    cfg = Config.from_env()
    store = SsmStore(boto3.client("ssm"), cfg)
    error: Optional[Exception] = None
    try:
        topic = os.environ.get("ALERT_TOPIC_ARN", "")
        notify = None
        if topic:
            sns = boto3.client("sns")

            def notify(subject: str, body: str) -> None:
                sns.publish(TopicArn=topic, Subject=subject[:100], Message=body)
        record = run(cfg, store, NetatmoClient(), notify=notify)
    except Exception as exc:
        # No write happened past the failing call; the manual setpoint (if any)
        # expires by itself.
        error = exc
        now = datetime.now(timezone.utc)
        record = {"decision": "error", "error_type": type(exc).__name__, "error": str(exc),
                  "dry_run": cfg.dry_run, "ts": int(now.timestamp()), "time_utc": now.isoformat()}
    record["trigger"] = trigger
    schedule = record.pop("schedule", None)
    _emit(record)

    bucket = os.environ.get("DASHBOARD_BUCKET", "")
    if bucket:
        try:
            StatusStore(boto3.client("s3"), bucket).save(record, schedule)
        except Exception as exc:  # the dashboard must never break the compensator
            _emit({"warning": "status_write_failed", "error_type": type(exc).__name__,
                   "error": str(exc)})
    return record, error


def _http_response(status: int, body: dict) -> dict:
    return {"statusCode": status,
            "headers": {"content-type": "application/json", "cache-control": "no-store"},
            "body": json.dumps(body, sort_keys=True, default=str)}


def lambda_handler(event, context):
    # Function URL invocation (dashboard button, via CloudFront).
    if isinstance(event, dict) and "http" in (event.get("requestContext") or {}):
        method = event["requestContext"]["http"].get("method")
        path = event.get("rawPath", "")
        if path != "/api/run":
            return _http_response(404, {"error": "not found"})
        if method != "POST":
            return _http_response(405, {"error": "method not allowed"})
        record, error = _execute("manual")
        return _http_response(502 if error else 200, record)

    # Scheduled invocation: re-raise errors so the Errors metric / alarm fires.
    record, error = _execute("schedule")
    if error:
        raise error
    return record
