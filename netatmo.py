"""Netatmo Energy API client for the MCP server: token renewal, home data, schedules.

The server has its own Netatmo app (client id, secret, refresh token). Two clients
on one Netatmo app invalidate each other's access tokens, so do not reuse the
Mac's or the Shelly's app here.
"""
import asyncio
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.netatmo.com"
USER_AGENT = "netatmo-mcp/1.0"
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
HOME_MODES = {"schedule": "schedule", "away": "away", "frost_guard": "hg"}
MIN_TEMP, MAX_TEMP = 7.0, 30.0


class NetatmoError(Exception):
    pass


def _http(method, url, headers=None, form=None, json_body=None, timeout=20):
    """Blocking HTTP call; returns (status, parsed JSON or text)."""
    data = None
    headers = dict(headers or {}, **{"User-Agent": USER_AGENT})
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except OSError as e:
        raise NetatmoError(f"no connection to Netatmo ({getattr(e, 'reason', e)})")
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw.decode("utf-8", "replace")[:300]


class Netatmo:
    def __init__(self, client_id, client_secret, refresh_token, tokens_file, home_id=None):
        self.client_id, self.client_secret = client_id, client_secret
        self.tokens_file = Path(tokens_file)
        self.home_id = home_id
        self._lock = asyncio.Lock()
        self._home, self._home_at = None, 0.0
        self.tokens = {"access_token": None, "refresh_token": refresh_token, "expires_at": 0}
        if self.tokens_file.exists():
            saved = json.loads(self.tokens_file.read_text())
            # A refresh token given in the environment after the file was written wins only if the file has none.
            self.tokens.update({k: v for k, v in saved.items() if v})

    # --- tokens ---

    def _save_tokens(self):
        self.tokens_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.tokens_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.tokens))
        tmp.chmod(0o600)
        tmp.replace(self.tokens_file)

    async def _refresh(self):
        status, body = await asyncio.to_thread(_http, "POST", f"{API}/oauth2/token", None, {
            "grant_type": "refresh_token", "refresh_token": self.tokens["refresh_token"],
            "client_id": self.client_id, "client_secret": self.client_secret})
        if status != 200 or not isinstance(body, dict) or "access_token" not in body:
            raise NetatmoError(f"Netatmo login failed (HTTP {status}): {str(body)[:200]}")
        self.tokens = {"access_token": body["access_token"],
                       "refresh_token": body.get("refresh_token") or self.tokens["refresh_token"],
                       "expires_at": time.time() + int(body.get("expires_in", 10800)) - 300}
        self._save_tokens()

    async def _token(self, force=False):
        async with self._lock:
            if force or not self.tokens["access_token"] or time.time() >= self.tokens["expires_at"]:
                await self._refresh()
            return self.tokens["access_token"]

    # --- requests ---

    async def call(self, endpoint, params=None, method="GET", json_body=None):
        """One API call. Netatmo reports some errors as HTTP 200 with an error in the body."""
        for attempt in (1, 2):
            token = await self._token(force=attempt == 2)
            url = f"{API}/api/{endpoint}"
            form = None
            if params and method == "GET":
                url += "?" + urllib.parse.urlencode(params)
            elif params:
                form = params
            status, body = await asyncio.to_thread(
                _http, method, url, {"Authorization": f"Bearer {token}"}, form, json_body)
            if status in (401, 403) and attempt == 1:
                continue
            break
        error = None
        if isinstance(body, dict):
            error = body.get("error") or (body["body"].get("error") if isinstance(body.get("body"), dict) else None)
        if status != 200 or error or not isinstance(body, dict):
            message = error.get("message") if isinstance(error, dict) else (error or body)
            raise NetatmoError(f"Netatmo refused {endpoint}: {str(message)[:200]} (HTTP {status})")
        return body.get("body")

    async def home(self, fresh=False):
        """Rooms, schedules and mode. Cached for 30 seconds; writes drop the cache."""
        if fresh or self._home is None or time.time() - self._home_at > 30:
            params = {"home_id": self.home_id} if self.home_id else None
            homes = (await self.call("homesdata", params))["homes"]
            if not homes:
                raise NetatmoError("this Netatmo account has no home")
            self._home, self._home_at = homes[0], time.time()
            self.home_id = self._home["id"]
        return self._home

    def forget_home(self):
        self._home = None

    async def status(self):
        home = await self.home()
        return (await self.call("homestatus", {"home_id": home["id"]}))["home"]

    async def room_history(self, room_id, hours):
        home = await self.home()
        body = await self.call("getroommeasure", {
            "home_id": home["id"], "room_id": room_id, "scale": "max" if hours <= 160 else "1hour",
            "type": "temperature,sp_temperature", "date_begin": int(time.time() - hours * 3600),
            "optimize": "false", "real_time": "true"})
        return sorted((int(t), v) for t, v in body.items()) if isinstance(body, dict) else []

    # --- writes ---

    async def set_room(self, room_id, temp=None, end_time=None):
        home = await self.home()
        params = {"home_id": home["id"], "room_id": room_id, "mode": "home" if temp is None else "manual"}
        if temp is not None:
            params.update(temp=temp, endtime=int(end_time))
        await self.call("setroomthermpoint", params, "POST")

    async def set_home_mode(self, mode, end_time=None):
        home = await self.home()
        params = {"home_id": home["id"], "mode": HOME_MODES[mode]}
        if end_time:
            params["endtime"] = int(end_time)
        await self.call("setthermmode", params, "POST")
        self.forget_home()

    async def switch_schedule(self, schedule_id):
        home = await self.home()
        await self.call("switchhomeschedule", {"home_id": home["id"], "schedule_id": schedule_id}, "POST")
        self.forget_home()

    async def save_schedule(self, payload, schedule_id=None):
        """Create (no schedule_id) or replace a schedule. Returns its id."""
        home = await self.home()
        body = dict(payload, home_id=home["id"])
        if schedule_id:
            body["schedule_id"] = schedule_id
            await self.call("synchomeschedule", method="POST", json_body=body)
        else:
            schedule_id = (await self.call("createnewhomeschedule", method="POST", json_body=body))["schedule_id"]
        self.forget_home()
        return schedule_id

    async def rename_schedule(self, schedule_id, name):
        home = await self.home()
        await self.call("renamehomeschedule", {"home_id": home["id"], "schedule_id": schedule_id, "name": name}, "POST")
        self.forget_home()

    async def delete_schedule(self, schedule_id):
        home = await self.home()
        await self.call("deletehomeschedule", {"home_id": home["id"], "schedule_id": schedule_id}, "POST")
        self.forget_home()


# --- pure helpers on Netatmo's data shapes ------------------------------------

def therm_schedules(home):
    return [s for s in home.get("schedules", []) if s.get("type", "therm") == "therm"]


def find_one(items, wanted, what):
    """Match by name: exact (ignoring case), else unique prefix, else unique substring."""
    want = wanted.strip().lower()
    names = [i["name"] for i in items]
    for test in (lambda n: n.lower() == want, lambda n: n.lower().startswith(want), lambda n: want in n.lower()):
        hits = [i for i in items if test(i["name"])]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise NetatmoError(f"'{wanted}' matches several {what}s: {', '.join(i['name'] for i in hits)}")
    raise NetatmoError(f"no {what} called '{wanted}'. Available: {', '.join(names)}")


def resolve_rooms(home, wanted, groups):
    """Room names, group names or 'all' -> room dicts, in the home's order, no duplicates."""
    rooms = home["rooms"]
    if isinstance(wanted, str):
        wanted = [wanted]
    picked = []
    for w in wanted:
        key = w.strip().lower()
        group = next((members for name, members in groups.items() if name.lower() == key), None)
        if key in ("all", "all rooms", "everything", "*"):
            hits = rooms
        elif group is not None:
            hits = [find_one(rooms, m, "room") for m in group]
        else:
            hits = [find_one(rooms, w, "room")]
        picked += [r for r in hits if r not in picked]
    return [r for r in rooms if r in picked]


def check_temp(temp):
    temp = float(temp)
    if not MIN_TEMP <= temp <= MAX_TEMP:
        raise NetatmoError(f"{temp:g}° is outside the allowed range of {MIN_TEMP:g}° to {MAX_TEMP:g}°")
    return round(temp * 2) / 2


def clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def schedule_view(schedule, home):
    """A schedule as plain names, temperatures and clock times."""
    rooms = {r["id"]: r["name"] for r in home["rooms"]}
    zones = {z["id"]: z for z in schedule["zones"]}
    used = {e["zone_id"] for e in schedule["timetable"]}
    week = {d: [] for d in DAYS}
    entries = sorted((e["m_offset"], e["zone_id"]) for e in schedule["timetable"])
    for offset, zone_id in entries:
        week[DAYS[offset // 1440]].append({"time": clock(offset % 1440), "zone": zones[zone_id]["name"]})
    # A day without an entry at 00:00 starts in whatever zone was running at the end of the day before.
    running = zones[entries[-1][1]]["name"] if entries else None
    for d in DAYS:
        if running and (not week[d] or week[d][0]["time"] != "00:00"):
            week[d].insert(0, {"time": "00:00", "zone": running, "continues_from_previous_day": True})
        if week[d]:
            running = week[d][-1]["zone"]
    return {"name": schedule["name"], "active": bool(schedule.get("selected")),
            "away_temperature": schedule.get("away_temp"), "frost_guard_temperature": schedule.get("hg_temp"),
            "zones": {z["name"]: {rooms.get(r["id"], r["id"]): r["therm_setpoint_temperature"] for r in z["rooms"]}
                      for z in schedule["zones"]},
            "zones_used_in_week": sorted(zones[i]["name"] for i in used if i in zones),
            "week": week}


def schedule_payload(schedule):
    """Netatmo's write format from a schedule as read. Only rooms_temp: Netatmo rejects a mix with rooms."""
    return {"name": schedule["name"],
            "zones": [{"id": z["id"], "name": z["name"], "type": z["type"],
                       "rooms_temp": [{"room_id": r["id"], "temp": r["therm_setpoint_temperature"]} for r in z["rooms"]]}
                      for z in schedule["zones"]],
            "timetable": [{"zone_id": e["zone_id"], "m_offset": e["m_offset"]}
                          for e in sorted(schedule["timetable"], key=lambda e: e["m_offset"])],
            "away_temp": schedule.get("away_temp"), "hg_temp": schedule.get("hg_temp")}


def apply_zone_temperatures(payload, changes, home, groups):
    """changes: {zone name or 'all': {room, group or 'all': temperature}}."""
    for zone_name, room_temps in (changes or {}).items():
        if zone_name.strip().lower() in ("all", "all zones", "*"):
            zones = payload["zones"]
        else:
            zones = [find_one(payload["zones"], zone_name, "zone")]
        for target, temp in room_temps.items():
            temp = check_temp(temp)
            ids = {r["id"] for r in resolve_rooms(home, target, groups)}
            for zone in zones:
                known = {rt["room_id"] for rt in zone["rooms_temp"]}
                for rt in zone["rooms_temp"]:
                    if rt["room_id"] in ids:
                        rt["temp"] = temp
                zone["rooms_temp"] += [{"room_id": i, "temp": temp} for i in ids - known]


def _parse_clock(text):
    try:
        hh, mm = (int(x) for x in str(text).strip().split(":"))
        assert 0 <= hh < 24 and 0 <= mm < 60
    except (ValueError, AssertionError):
        raise NetatmoError(f"'{text}' is not a time like 07:30")
    return hh * 60 + mm


def apply_week(payload, week):
    """week: {day or 'every_day'/'weekdays'/'weekend': [{'time': 'HH:MM', 'zone': name}]}.
    A day that is given replaces that day's entries; other days stay as they are."""
    if not week:
        return
    aliases = {"every_day": DAYS, "everyday": DAYS, "daily": DAYS, "all": DAYS,
               "weekdays": DAYS[:5], "weekend": DAYS[5:], "weekends": DAYS[5:]}
    per_day = {}
    for key, entries in week.items():
        k = key.strip().lower().replace(" ", "_")
        days = aliases.get(k) or [next((d for d in DAYS if k.startswith(d)), None)]
        if days == [None]:
            raise NetatmoError(f"'{key}' is not a day. Use mon..sun, every_day, weekdays or weekend")
        for d in days:
            per_day[d] = entries
    # Specific days win over the group keys, whatever order they came in.
    for key, entries in week.items():
        k = key.strip().lower()
        if k[:3] in DAYS and k.replace(" ", "_") not in aliases:
            per_day[k[:3]] = entries
    table = [e for e in payload["timetable"] if DAYS[e["m_offset"] // 1440] not in per_day]
    for d, entries in per_day.items():
        if not entries:
            raise NetatmoError(f"{d}: give at least one entry, or leave the day out to keep it")
        for e in entries:
            zone = find_one(payload["zones"], e["zone"], "zone")
            table.append({"zone_id": zone["id"], "m_offset": DAYS.index(d) * 1440 + _parse_clock(e["time"])})
    table.sort(key=lambda e: e["m_offset"])
    seen = set()
    table = [e for e in table if not (e["m_offset"] in seen or seen.add(e["m_offset"]))]
    if table[0]["m_offset"] != 0:   # Netatmo needs an entry at Monday 00:00: the week wraps around
        table.insert(0, {"zone_id": table[-1]["zone_id"], "m_offset": 0})
    payload["timetable"] = table
