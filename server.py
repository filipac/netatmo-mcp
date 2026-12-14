"""Netatmo heating MCP server: rooms, modes, schedules and timed actions, behind GitHub login.

Configuration comes from the environment (see .env.example). Run: python server.py
"""
import asyncio
import contextlib
import json
import os
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

import jobs as jobs_mod
import netatmo as nt
from netatmo import Netatmo, NetatmoError

DATA = Path(os.environ.get("DATA_DIR", "./data"))
TZ = ZoneInfo(os.environ.get("HOME_TZ", "UTC"))
GROUPS = json.loads(os.environ.get("ROOM_GROUPS", "{}"))          # {"Upstairs": ["Bedroom", "Kids", "Gym"]}
NTFY_URL = os.environ.get("NTFY_URL", "")
ALLOWED_LOGINS = {x.strip().lower() for x in os.environ.get("ALLOWED_GITHUB_LOGINS", "").split(",") if x.strip()}
ACTIONS = ("switch_schedule", "set_home_mode", "set_room_temperature", "rooms_back_to_schedule")


def owner_only_verifier(allowed_logins):
    """A GitHub token check that accepts only the listed GitHub logins.
    Anyone can complete the GitHub sign-in, but every request from another account is refused."""
    from fastmcp.server.auth.providers.github import GitHubTokenVerifier

    class OwnerOnly(GitHubTokenVerifier):
        async def verify_token(self, token):
            access = await super().verify_token(token)
            login = ((access.claims or {}).get("login") or "").lower() if access else ""
            return access if login in allowed_logins else None

    return OwnerOnly(required_scopes=["read:user"])


def build_auth():
    """GitHub login through FastMCP's OAuth proxy; only ALLOWED_GITHUB_LOGINS get in."""
    if os.environ.get("AUTH_DISABLED") == "1":       # local tests only; refuses a public base URL
        if os.environ.get("PUBLIC_URL", "").startswith("https://"):
            raise SystemExit("AUTH_DISABLED=1 is not allowed together with a public PUBLIC_URL")
        return None
    need = ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "PUBLIC_URL", "JWT_SIGNING_KEY")
    missing = [k for k in need if not os.environ.get(k)]
    if missing or not ALLOWED_LOGINS:
        raise SystemExit(f"missing configuration: {', '.join(missing + ([] if ALLOWED_LOGINS else ['ALLOWED_GITHUB_LOGINS']))}")
    from fastmcp.server.auth.oauth_proxy import OAuthProxy

    return OAuthProxy(
        upstream_authorization_endpoint="https://github.com/login/oauth/authorize",
        upstream_token_endpoint="https://github.com/login/oauth/access_token",
        upstream_client_id=os.environ["GITHUB_CLIENT_ID"],
        upstream_client_secret=os.environ["GITHUB_CLIENT_SECRET"],
        token_verifier=owner_only_verifier(ALLOWED_LOGINS),
        base_url=os.environ["PUBLIC_URL"],
        jwt_signing_key=os.environ["JWT_SIGNING_KEY"],
    )


client = Netatmo(os.environ.get("NETATMO_CLIENT_ID", ""), os.environ.get("NETATMO_CLIENT_SECRET", ""),
                 os.environ.get("NETATMO_REFRESH_TOKEN", ""), DATA / "netatmo-tokens.json",
                 os.environ.get("NETATMO_HOME_ID") or None)
store = jobs_mod.JobStore(DATA / "jobs.json")


# --- helpers ------------------------------------------------------------------

def local(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%a %Y-%m-%d %H:%M %Z")


def parse_when(text):
    """'2026-12-29 18:00' (home time zone) or an ISO time with an offset -> unix seconds."""
    try:
        when = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        raise NetatmoError(f"'{text}' is not a date and time like 2026-12-29 18:00")
    if when.tzinfo is None:
        when = when.replace(tzinfo=TZ)
    return when.timestamp()


async def notify(title, text):
    if not NTFY_URL:
        return
    def post():
        req = urllib.request.Request(NTFY_URL, data=text.encode(), method="POST",
                                     headers={"Title": title, "User-Agent": nt.USER_AGENT})
        urllib.request.urlopen(req, timeout=15).read()
    with contextlib.suppress(Exception):
        await asyncio.to_thread(post)


def job_view(job):
    view = {k: job[k] for k in ("id", "action", "args", "note", "status", "attempts", "result")}
    view["run_at"] = local(job["run_at"])
    return view


async def do_switch_schedule(name):
    home = await client.home(fresh=True)
    schedule = nt.find_one(nt.therm_schedules(home), name, "schedule")
    if schedule.get("selected"):
        return f"'{schedule['name']}' was already the active schedule"
    await client.switch_schedule(schedule["id"])
    return f"active schedule is now '{schedule['name']}'"


async def do_set_home_mode(mode, until=None):
    if mode not in nt.HOME_MODES:
        raise NetatmoError(f"mode must be one of: {', '.join(nt.HOME_MODES)}")
    end = parse_when(until) if until else None
    await client.set_home_mode(mode, end)
    extra = " (this also ended every room's manual temperature)" if mode == "schedule" else ""
    return f"home mode is now '{mode}'" + (f" until {local(end)}" if end else "") + extra


async def do_set_rooms(rooms, temperature, hours=None, until=None):
    temp = nt.check_temp(temperature)
    end = parse_when(until) if until else time.time() + float(hours or 3) * 3600
    if end <= time.time():
        raise NetatmoError("the end time is in the past")
    targets = nt.resolve_rooms(await client.home(), rooms, GROUPS)
    await asyncio.gather(*(client.set_room(r["id"], temp, end) for r in targets))
    return f"{', '.join(r['name'] for r in targets)}: {temp:g}° until {local(end)}"


async def do_rooms_to_schedule(rooms):
    targets = nt.resolve_rooms(await client.home(), rooms, GROUPS)
    await asyncio.gather(*(client.set_room(r["id"]) for r in targets))
    return f"{', '.join(r['name'] for r in targets)}: back to the schedule"


async def execute(job):
    a = job["args"]
    if job["action"] == "switch_schedule":
        return await do_switch_schedule(a["name"])
    if job["action"] == "set_home_mode":
        return await do_set_home_mode(a["mode"], a.get("until"))
    if job["action"] == "set_room_temperature":
        return await do_set_rooms(a["rooms"], a["temperature"], a.get("hours"), a.get("until"))
    if job["action"] == "rooms_back_to_schedule":
        return await do_rooms_to_schedule(a["rooms"])
    raise NetatmoError(f"unknown action {job['action']}")


@contextlib.asynccontextmanager
async def lifespan(server):
    task = asyncio.create_task(jobs_mod.run_forever(store, execute, notify))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


mcp = FastMCP(
    name="Netatmo heating",
    instructions=(
        "Controls the owner's Netatmo home heating: room temperatures, whole-home mode, weekly schedules, "
        f"and actions timed for later. Times are in the home's time zone ({TZ.key}) unless they carry an offset. "
        "Read the current state before changing it, and say what changed afterwards. "
        "Room names accept 'all' and these groups: " + (", ".join(GROUPS) or "none") + "."
    ),
    auth=build_auth(),
    lifespan=lifespan,
)

READ = {"readOnlyHint": True, "openWorldHint": True}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True}


def tool(annotations):
    """Register a tool; Netatmo problems become readable tool errors."""
    def wrap(fn):
        import functools

        @functools.wraps(fn)
        async def inner(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except NetatmoError as e:
                raise ToolError(str(e))
        return mcp.tool(annotations=annotations)(inner)
    return wrap


# --- read tools ---------------------------------------------------------------

@tool(READ)
async def get_status() -> dict:
    """Current heating state: every room's measured temperature, target and mode, the boiler,
    the whole-home mode, the active schedule and the schedule block running now."""
    home, status = await client.home(), await client.status()
    live = {r["id"]: r for r in status.get("rooms", [])}
    active = next((s for s in nt.therm_schedules(home) if s.get("selected")), None)
    rooms = []
    for r in home["rooms"]:
        s = live.get(r["id"], {})
        room = {"room": r["name"], "temperature": s.get("therm_measured_temperature"),
                "target": s.get("therm_setpoint_temperature"), "mode": s.get("therm_setpoint_mode"),
                "valve_open_percent": s.get("heating_power_request"), "reachable": s.get("reachable"),
                "window_open": s.get("open_window")}
        if s.get("therm_setpoint_mode") == "manual" and s.get("therm_setpoint_end_time"):
            room["manual_until"] = local(s["therm_setpoint_end_time"])
        rooms.append(room)
    boiler = [m.get("boiler_status") for m in status.get("modules", []) if m.get("type") == "NATherm1"]
    out = {"time": local(time.time()), "home_mode": home.get("therm_mode"),
           "active_schedule": active["name"] if active else None,
           "boiler_on": bool(boiler and boiler[0]), "rooms": rooms, "room_groups": GROUPS,
           "note": "valve_open_percent is always 0 for the room with the wall thermostat; "
                   "valve rooms report temperature in 0.5° steps"}
    if active and home.get("therm_mode") == "schedule":
        now = datetime.now(TZ)
        day = nt.DAYS[now.weekday()]
        blocks = [b for b in nt.schedule_view(active, home)["week"][day] if b["time"] <= now.strftime("%H:%M")]
        if blocks:
            out["schedule_block_now"] = {"zone": blocks[-1]["zone"], "since": blocks[-1]["time"],
                                         "temperatures": nt.schedule_view(active, home)["zones"][blocks[-1]["zone"]]}
    return out


@tool(READ)
async def list_schedules() -> list[dict]:
    """All heating schedules with their zones' temperatures and which one is active."""
    home = await client.home(fresh=True)
    return [{k: v for k, v in nt.schedule_view(s, home).items() if k != "week"} for s in nt.therm_schedules(home)]


@tool(READ)
async def get_schedule(name: str) -> dict:
    """One schedule in full: each zone's temperature per room, and the weekly timetable
    (per day, the times at which a zone starts)."""
    home = await client.home(fresh=True)
    return nt.schedule_view(nt.find_one(nt.therm_schedules(home), name, "schedule"), home)


@tool(READ)
async def get_room_history(room: str, hours: float = 24) -> dict:
    """Measured temperature and target of one room over the last hours (up to 720).
    Use it to judge how fast a room warms up."""
    hours = min(max(float(hours), 1), 720)
    home = await client.home()
    target = nt.find_one(home["rooms"], room, "room")
    points = await client.room_history(target["id"], hours)
    step = max(1, len(points) // 150)
    return {"room": target["name"], "points": [{"time": local(t), "temperature": v[0], "target": v[1]}
                                               for t, v in points[::step]],
            "note": "Netatmo's history runs 10 to 40 minutes behind the live reading"}


# --- write tools --------------------------------------------------------------

@tool(WRITE)
async def set_room_temperature(rooms: list[str], temperature: float, hours: float | None = None,
                               until: str | None = None) -> str:
    """Set a manual temperature in one or more rooms (room names, a group, or 'all') for a
    number of hours (default 3) or until a date and time. The rooms return to the schedule afterwards."""
    return await do_set_rooms(rooms, temperature, hours, until)


@tool(WRITE)
async def rooms_back_to_schedule(rooms: list[str]) -> str:
    """End the manual temperature of one or more rooms (names, a group, or 'all')."""
    return await do_rooms_to_schedule(rooms)


@tool(WRITE)
async def set_home_mode(mode: str, until: str | None = None) -> str:
    """Whole-home mode: 'schedule' (follow the active schedule; this also ends all manual room
    temperatures), 'away' or 'frost_guard'. With `until`, away and frost_guard end by themselves."""
    return await do_set_home_mode(mode, until)


@tool(WRITE)
async def switch_schedule(name: str) -> str:
    """Make another schedule the active one, now. To do it later, use schedule_action."""
    return await do_switch_schedule(name)


@tool(WRITE)
async def create_schedule(name: str, copy_from: str | None = None,
                          zone_temperatures: dict[str, dict[str, float]] | None = None,
                          week: dict[str, list[dict[str, str]]] | None = None,
                          away_temperature: float | None = None) -> dict:
    """Create a new schedule as a copy of an existing one (default: the active one), then apply changes.
    It is NOT activated. zone_temperatures: {zone name or "all": {room, group or "all": temperature}}.
    week: {"mon".."sun", "every_day", "weekdays" or "weekend": [{"time": "07:00", "zone": "Comfort"}]};
    a day that is given replaces that day entirely. Only the zones of the copied schedule can be used."""
    home = await client.home(fresh=True)
    schedules = nt.therm_schedules(home)
    if any(s["name"].lower() == name.strip().lower() for s in schedules):
        raise NetatmoError(f"a schedule called '{name}' already exists")
    source = (nt.find_one(schedules, copy_from, "schedule") if copy_from
              else next(s for s in schedules if s.get("selected")))
    payload = nt.schedule_payload(source)
    payload["name"] = name.strip()
    nt.apply_zone_temperatures(payload, zone_temperatures, home, GROUPS)
    nt.apply_week(payload, week)
    if away_temperature is not None:
        payload["away_temp"] = nt.check_temp(away_temperature)
    await client.save_schedule(payload)
    home = await client.home(fresh=True)
    return nt.schedule_view(nt.find_one(nt.therm_schedules(home), name, "schedule"), home)


@tool(WRITE)
async def update_schedule(name: str, new_name: str | None = None,
                          zone_temperatures: dict[str, dict[str, float]] | None = None,
                          week: dict[str, list[dict[str, str]]] | None = None,
                          away_temperature: float | None = None) -> dict:
    """Change an existing schedule; what is not given stays as it is. Same formats as create_schedule.
    Changing the active schedule takes effect at once. Returns the schedule as saved."""
    home = await client.home(fresh=True)
    schedule = nt.find_one(nt.therm_schedules(home), name, "schedule")
    final_name = schedule["name"]
    if zone_temperatures or week or away_temperature is not None:
        payload = nt.schedule_payload(schedule)
        nt.apply_zone_temperatures(payload, zone_temperatures, home, GROUPS)
        nt.apply_week(payload, week)
        if away_temperature is not None:
            payload["away_temp"] = nt.check_temp(away_temperature)
        (DATA / "schedule-backups").mkdir(parents=True, exist_ok=True)
        backup = DATA / "schedule-backups" / f"{schedule['id']}-{int(time.time())}.json"
        backup.write_text(json.dumps(schedule))
        await client.save_schedule(payload, schedule["id"])
    if new_name and new_name.strip() != schedule["name"]:
        await client.rename_schedule(schedule["id"], new_name.strip())
        final_name = new_name.strip()
    home = await client.home(fresh=True)
    return nt.schedule_view(next(s for s in nt.therm_schedules(home) if s["id"] == schedule["id"]), home) | {"name": final_name}


@tool(DESTRUCTIVE)
async def delete_schedule(name: str) -> str:
    """Delete a schedule for good. The active schedule cannot be deleted. The name must match exactly."""
    home = await client.home(fresh=True)
    hits = [s for s in nt.therm_schedules(home) if s["name"].lower() == name.strip().lower()]
    if len(hits) != 1:
        raise NetatmoError(f"no schedule is called exactly '{name}'")
    if hits[0].get("selected"):
        raise NetatmoError("that is the active schedule; switch to another one first")
    pending = [j for j in store.jobs if j["status"] == "pending" and j["action"] == "switch_schedule"
               and j["args"].get("name", "").lower() == hits[0]["name"].lower()]
    if pending:
        raise NetatmoError(f"a timed switch to '{hits[0]['name']}' is still pending (id {pending[0]['id']}); cancel it first")
    (DATA / "schedule-backups").mkdir(parents=True, exist_ok=True)
    (DATA / "schedule-backups" / f"{hits[0]['id']}-deleted-{int(time.time())}.json").write_text(json.dumps(hits[0]))
    await client.delete_schedule(hits[0]["id"])
    return f"deleted schedule '{hits[0]['name']}' (a copy is kept on the server)"


# --- timed actions ------------------------------------------------------------

@tool(WRITE)
async def schedule_action(run_at: str, action: str, arguments: dict, note: str = "") -> dict:
    """Run a heating action later, once, without anyone having to be there.
    run_at: date and time like "2026-12-29 18:00" in the home's time zone.
    action and arguments: switch_schedule {"name"}; set_home_mode {"mode", "until"?};
    set_room_temperature {"rooms", "temperature", "hours"? or "until"?}; rooms_back_to_schedule {"rooms"}.
    The arguments are checked now. The owner gets a phone notification when it has run or failed."""
    if action not in ACTIONS:
        raise NetatmoError(f"action must be one of: {', '.join(ACTIONS)}")
    when = parse_when(run_at)
    if when <= time.time() + 30:
        raise NetatmoError(f"{local(when)} is not in the future")
    home = await client.home(fresh=True)
    if action == "switch_schedule":
        arguments = {"name": nt.find_one(nt.therm_schedules(home), arguments["name"], "schedule")["name"]}
    elif action == "set_home_mode":
        if arguments.get("mode") not in nt.HOME_MODES:
            raise NetatmoError(f"mode must be one of: {', '.join(nt.HOME_MODES)}")
        if arguments.get("until"):
            parse_when(arguments["until"])
    else:
        arguments = dict(arguments, rooms=[r["name"] for r in nt.resolve_rooms(home, arguments["rooms"], GROUPS)])
        if action == "set_room_temperature":
            arguments["temperature"] = nt.check_temp(arguments["temperature"])
            if arguments.get("until") and parse_when(arguments["until"]) <= when:
                raise NetatmoError("'until' must be after run_at")
    return job_view(store.add(when, action, arguments, note))


@tool(READ)
async def list_scheduled_actions(include_finished: bool = False) -> list[dict]:
    """Timed actions that are waiting to run; with include_finished also the done, failed and cancelled ones."""
    shown = [j for j in store.jobs if include_finished or j["status"] == "pending"]
    return [job_view(j) for j in sorted(shown, key=lambda j: j["run_at"])]


@tool(WRITE)
async def cancel_scheduled_action(id: str) -> dict:
    """Cancel a timed action that has not run yet."""
    job = store.cancel(id)
    if not job:
        raise NetatmoError(f"no timed action with id '{id}'")
    return job_view(job)


if __name__ == "__main__":
    mcp.run(transport="http", host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8000")))
