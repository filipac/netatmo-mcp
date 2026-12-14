"""End-to-end tests of the MCP tools against an in-memory fake of Netatmo's API.
Run: .venv/bin/python tests/test_server.py   (no network, no real credentials)"""
import asyncio
import copy
import json
import os
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

TMP = tempfile.mkdtemp(prefix="netatmo-mcp-test-")
os.environ.update(AUTH_DISABLED="1", DATA_DIR=TMP, HOME_TZ="Europe/Helsinki", NTFY_URL="",
                  ROOM_GROUPS='{"Upstairs": ["Bedroom", "Kids", "Gym"]}',
                  NETATMO_CLIENT_ID="id", NETATMO_CLIENT_SECRET="secret", NETATMO_REFRESH_TOKEN="refresh-0")
os.environ.pop("PUBLIC_URL", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import netatmo as nt  # noqa: E402

ROOMS = [("r1", "Living room"), ("r2", "Bedroom"), ("r3", "Bathroom"), ("r4", "Kids"), ("r5", "Gym")]
ZONES = [(0, "Comfort", 0, 21), (3, "Comfort +", 8, 22.5), (4, "Eco", 5, 19), (1, "Night", 1, 19)]


def make_schedule(sid, name, selected=False):
    zones = [{"id": i, "name": n, "type": t,
              "rooms": [{"id": r, "therm_setpoint_temperature": 22 if r == "r1" else temp} for r, _ in ROOMS]}
             for i, n, t, temp in ZONES]
    table = [{"zone_id": 1, "m_offset": 0}]
    for d in range(7):
        table += [{"zone_id": z, "m_offset": d * 1440 + m} for m, z in ((420, 0), (540, 4), (1230, 3), (1350, 1))]
    s = {"id": sid, "name": name, "type": "therm", "zones": zones, "timetable": table, "away_temp": 16, "hg_temp": 7}
    if selected:
        s["selected"] = True
    return s


class FakeNetatmo:
    def __init__(self):
        self.schedules = [make_schedule("s1", "Home", True), make_schedule("s2", "Old")]
        self.mode = "schedule"
        self.rooms = {r: {"id": r, "reachable": True, "therm_measured_temperature": 21.0,
                          "therm_setpoint_temperature": 19, "therm_setpoint_mode": "schedule",
                          "heating_power_request": 0, "open_window": False} for r, _ in ROOMS}
        self.calls, self.fail, self.tokens = [], False, 0

    def http(self, method, url, headers=None, form=None, json_body=None, timeout=20):
        u = urllib.parse.urlparse(url)
        endpoint = u.path.rsplit("/", 1)[-1]
        p = dict(urllib.parse.parse_qsl(u.query), **(form or {}), **(json_body or {}))
        if endpoint == "token":
            self.tokens += 1
            return 200, {"access_token": f"access-{self.tokens}", "refresh_token": f"refresh-{self.tokens}", "expires_in": 10800}
        if (headers or {}).get("Authorization") != f"Bearer access-{self.tokens}":
            return 403, {"error": {"code": 3, "message": "Access token expired"}}
        if self.fail:
            return 500, {"error": {"code": 99, "message": "boom"}}
        if method == "POST":
            self.calls.append((endpoint, {k: v for k, v in p.items() if k != "home_id"}))
        ok = lambda body=None: (200, {"status": "ok", "body": body if body is not None else []})
        find = lambda sid: next((s for s in self.schedules if s["id"] == sid), None)
        if endpoint == "homesdata":
            return ok({"homes": [{"id": "h1", "therm_mode": self.mode, "schedules": copy.deepcopy(self.schedules),
                                  "rooms": [{"id": r, "name": n} for r, n in ROOMS]}]})
        if endpoint == "homestatus":
            return ok({"home": {"rooms": list(self.rooms.values()), "modules": [{"type": "NATherm1", "boiler_status": True}]}})
        if endpoint == "getroommeasure":
            now = int(time.time())
            return ok({str(now - i * 600): [20 + i * 0.1, 21] for i in range(6)})
        if endpoint == "setroomthermpoint":
            room = self.rooms[p["room_id"]]
            if p["mode"] == "manual":
                room.update(therm_setpoint_mode="manual", therm_setpoint_temperature=float(p["temp"]),
                            therm_setpoint_end_time=int(p["endtime"]))
            else:
                room.update(therm_setpoint_mode="schedule", therm_setpoint_temperature=19)
            return ok()
        if endpoint == "setthermmode":
            self.mode = {"hg": "hg"}.get(p["mode"], p["mode"])
            return ok()
        if endpoint == "switchhomeschedule":
            if not find(p["schedule_id"]):
                return 200, {"status": "ok", "body": {"error": {"code": 21, "message": "no such schedule"}}}
            for s in self.schedules:
                s.pop("selected", None)
            find(p["schedule_id"])["selected"] = True
            return ok()
        if endpoint in ("synchomeschedule", "createnewhomeschedule"):
            if any("rooms" in z for z in p["zones"]):
                return 200, {"status": "ok", "body": {"error": {"code": 21, "message": "Cannot mix rooms and rooms_temp in zones"}}}
            zones = [{"id": z["id"], "name": z["name"], "type": z["type"],
                      "rooms": [{"id": r["room_id"], "therm_setpoint_temperature": r["temp"]} for r in z["rooms_temp"]]}
                     for z in p["zones"]]
            if endpoint == "createnewhomeschedule":
                sid = f"s{len(self.schedules) + 10}"
                self.schedules.append({"id": sid, "name": p["name"], "type": "therm", "zones": zones,
                                       "timetable": p["timetable"], "away_temp": p["away_temp"], "hg_temp": p["hg_temp"]})
                return ok({"schedule_id": sid})
            find(p["schedule_id"]).update(zones=zones, timetable=p["timetable"], away_temp=p["away_temp"])
            return ok()
        if endpoint == "renamehomeschedule":
            find(p["schedule_id"])["name"] = p["name"]
            return ok()
        if endpoint == "deletehomeschedule":
            self.schedules = [s for s in self.schedules if s["id"] != p["schedule_id"]]
            return ok()
        return 404, {"error": {"message": f"fake: unknown endpoint {endpoint}"}}


fake = FakeNetatmo()
nt._http = fake.http

import server  # noqa: E402
from fastmcp import Client  # noqa: E402
from fastmcp.exceptions import ToolError  # noqa: E402

passed = 0


def check(cond, what, detail=""):
    global passed
    if not cond:
        raise AssertionError(f"{what}\n{detail}")
    passed += 1
    print(f"  ok  {what}")


async def main():
    async with Client(server.mcp) as c:
        async def call(_tool, /, **args):
            r = await c.call_tool(_tool, args)
            if r.structured_content is not None:
                sc = r.structured_content
                return sc["result"] if set(sc) == {"result"} else sc
            return r.content[0].text if r.content else None

        async def fails(_tool, /, **args):
            try:
                await c.call_tool(_tool, args)
            except ToolError as e:
                return str(e)
            return None

        tools = {t.name: t for t in await c.list_tools()}
        check(len(tools) == 14 and tools["get_status"].annotations.readOnlyHint is True
              and tools["delete_schedule"].annotations.destructiveHint is True,
              f"14 tools listed, with read-only and destructive hints ({', '.join(sorted(tools))})")

        s = await call("get_status")
        check(s["active_schedule"] == "Home" and len(s["rooms"]) == 5 and s["boiler_on"] is True
              and s["schedule_block_now"]["zone"] in ("Comfort", "Comfort +", "Eco", "Night"),
              "get_status: rooms, boiler, active schedule and the block running now", s)
        check(fake.tokens == 1, "the Netatmo token was renewed once and reused")

        r = await call("set_room_temperature", rooms=["upstairs"], temperature=21.3, hours=2)
        manual = [n for rid, n in ROOMS if fake.rooms[rid]["therm_setpoint_mode"] == "manual"]
        check(manual == ["Bedroom", "Kids", "Gym"] and fake.rooms["r2"]["therm_setpoint_temperature"] == 21.5
              and abs(fake.rooms["r2"]["therm_setpoint_end_time"] - time.time() - 7200) < 5,
              f"set_room_temperature on the group: three rooms, rounded to 0.5°, 2 hours ({r})")
        r = await call("set_room_temperature", rooms=["bath"], temperature=22, until="2030-01-05 08:00")
        check("2030-01-05 08:00 EET" in r, f"'until' is read in the home's time zone ({r})")
        check("outside the allowed range" in (await fails("set_room_temperature", rooms=["Kids"], temperature=35)),
              "a temperature above 30° is refused")
        check("no room called" in (await fails("set_room_temperature", rooms=["Garage"], temperature=20)),
              "an unknown room is refused, with the list of rooms")
        await call("rooms_back_to_schedule", rooms=["all"])
        check(all(r["therm_setpoint_mode"] == "schedule" for r in fake.rooms.values()), "rooms_back_to_schedule for all rooms")

        await call("set_home_mode", mode="away")
        check(fake.mode == "away", "set_home_mode away")
        r = await call("set_home_mode", mode="schedule")
        check(fake.mode == "schedule" and "ended every room's manual temperature" in r, "set_home_mode schedule warns about manual temperatures")
        check("mode must be one of" in (await fails("set_home_mode", mode="party")), "an unknown mode is refused")

        trip = await call("create_schedule", name="Trip", zone_temperatures={"all": {"all": 18}},
                          week={"every_day": [{"time": "00:00", "zone": "Night"}]})
        temps = {t for z in trip["zones"].values() for t in z.values()}
        check(temps == {18} and trip["active"] is False and trip["zones_used_in_week"] == ["Night"]
              and next(s for s in fake.schedules if s["name"] == "Home").get("selected") is True,
              "create_schedule: copy of the active one, all rooms 18°, one block, NOT activated", trip)
        check("already exists" in (await fails("create_schedule", name="trip")), "a duplicate schedule name is refused")

        before = copy.deepcopy(next(s for s in fake.schedules if s["name"] == "Home"))
        home = await call("update_schedule", name="Home", zone_temperatures={"Comfort +": {"Upstairs": 22.5, "Bedroom": 22}},
                          week={"weekend": [{"time": "08:00", "zone": "Comfort"}, {"time": "13:00", "zone": "Eco"},
                                            {"time": "20:30", "zone": "Comfort +"}, {"time": "22:30", "zone": "Night"}]})
        check(home["zones"]["Comfort +"] == {"Living room": 22, "Bedroom": 22, "Bathroom": 22.5, "Kids": 22.5, "Gym": 22.5},
              "update_schedule: a group value, then a single room's own value (Bathroom is not in the group)", home["zones"])
        check(home["zones"]["Comfort"] == {"Living room": 22, "Bedroom": 21, "Bathroom": 21, "Kids": 21, "Gym": 21},
              "the other zones are untouched")
        check([b["time"] for b in home["week"]["sat"]] == ["00:00", "08:00", "13:00", "20:30", "22:30"]
              and home["week"]["sat"][0].get("continues_from_previous_day") is True
              and [b["time"] for b in home["week"]["tue"]] == ["00:00", "07:00", "09:00", "20:30", "22:30"],
              "update_schedule replaces the weekend days and keeps the weekdays", home["week"])
        after = next(s for s in fake.schedules if s["name"] == "Home")
        check(after["timetable"][0] == {"zone_id": 1, "m_offset": 0} and after["id"] == before["id"]
              and len(list(Path(TMP, "schedule-backups").glob("s1-*.json"))) == 1,
              "the saved timetable still starts at Monday 00:00, and a backup of the old schedule was kept")
        check("no zone called" in (await fails("update_schedule", name="Home", week={"mon": [{"time": "07:00", "zone": "Sauna"}]})),
              "an unknown zone is refused")
        check("not a time" in (await fails("update_schedule", name="Home", week={"mon": [{"time": "25:00", "zone": "Eco"}]})),
              "a bad clock time is refused")
        renamed = await call("update_schedule", name="Old", new_name="Spare")
        check(renamed["name"] == "Spare" and any(s["name"] == "Spare" for s in fake.schedules), "update_schedule renames")

        check("active schedule" in (await fails("delete_schedule", name="Home")), "the active schedule cannot be deleted")
        check("exactly" in (await fails("delete_schedule", name="Spa")), "delete needs the exact name")

        r = await call("switch_schedule", name="trip")
        check("now 'Trip'" in r and next(s for s in fake.schedules if s["name"] == "Trip").get("selected"), f"switch_schedule ({r})")

        check("not in the future" in (await fails("schedule_action", run_at="2020-01-01 10:00", action="switch_schedule",
                                                 arguments={"name": "Home"})), "a timed action in the past is refused")
        check("no schedule called" in (await fails("schedule_action", run_at="2031-01-01 10:00", action="switch_schedule",
                                                  arguments={"name": "Nope"})), "a timed switch to an unknown schedule is refused at once")
        job = await call("schedule_action", run_at="2031-12-29 18:00", action="switch_schedule",
                         arguments={"name": "home"}, note="back from the trip")
        check(job["status"] == "pending" and job["args"] == {"name": "Home"} and "2031-12-29 18:00 EET" in job["run_at"],
              "schedule_action stores a pending job with the resolved schedule name and local time", job)
        await call("switch_schedule", name="Trip")
        check("still pending" in (await fails("delete_schedule", name="Home")),
              "a schedule with a pending timed switch to it cannot be deleted")
        listed = await call("list_scheduled_actions")
        check(len(listed) == 1 and listed[0]["id"] == job["id"], "list_scheduled_actions shows it")

        # make it due and let the runner execute it (with one failed attempt first)
        notes = []
        async def notify(title, text):
            notes.append((title, text))
        stored = server.store.get(job["id"])
        stored["run_at"] = int(time.time()) - 5
        fake.fail = True
        runner = asyncio.create_task(server.jobs_mod.run_forever(server.store, server.execute, notify, every=0.05))
        await asyncio.sleep(0.3)
        check(stored["status"] == "pending" and stored["attempts"] == 1 and "failed" in stored["result"] and not notes,
              "a failed attempt keeps the job pending for a retry, without a notification")
        fake.fail = False
        stored["next_try"] = int(time.time()) - 1
        await asyncio.sleep(0.3)
        runner.cancel()
        check(stored["status"] == "done" and next(s for s in fake.schedules if s["name"] == "Home").get("selected")
              and notes == [("Heating: timed action done", "back from the trip: active schedule is now 'Home'")],
              "the retry runs the switch, marks the job done and notifies once", (stored, notes))
        saved = json.loads(Path(TMP, "jobs.json").read_text())
        check(saved[0]["status"] == "done", "the job file on disk has the result")

        job2 = await call("schedule_action", run_at="2031-12-30 06:00", action="set_room_temperature",
                          arguments={"rooms": ["upstairs"], "temperature": 21}, note="warm upstairs")
        cancelled = await call("cancel_scheduled_action", id=job2["id"])
        check(cancelled["status"] == "cancelled" and not (await call("list_scheduled_actions")), "cancel_scheduled_action")
        check(len(await call("list_scheduled_actions", include_finished=True)) == 2, "finished and cancelled jobs stay listed on request")

        r = await call("delete_schedule", name="Spare")
        check("deleted" in r and not any(s["name"] == "Spare" for s in fake.schedules), f"delete_schedule ({r})")
        h = await call("get_room_history", room="kids", hours=1)
        check(h["room"] == "Kids" and len(h["points"]) == 6, "get_room_history")
        sched = await call("list_schedules")
        check([s["name"] for s in sched] == ["Home", "Trip"] and "week" not in sched[0], "list_schedules")

    # the token file survives a restart
    again = nt.Netatmo("id", "secret", "refresh-0", Path(TMP, "netatmo-tokens.json"))
    check(again.tokens["refresh_token"] == f"refresh-{fake.tokens}", "the rotated refresh token is stored on disk and reused")
    print(f"\nall {passed} checks passed")


asyncio.run(main())
