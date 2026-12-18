"""
Self-contained tests for core/scheduler.py (the timer) and modules/scheduler/module.py
(the AI's tools): schedule maths in the user's timezone (including a DST change),
parsing the AI's arguments, missed-run handling (repeating jobs skip, one-offs run
late), per-user storage, one job at a time per user but users in parallel,
reminders vs tasks vs module handlers, pause/resume/run-now, and where results go.
Also the calendar module's event reminders, which are scheduler jobs.

Uses a fake `core` and fake channels, so no app bootstrap and no AI calls.

Run:  venv\\Scripts\\python tests\\test_scheduler.py
"""
import asyncio
import contextvars
import datetime
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import types
import unittest
import urllib.parse
import zoneinfo
from xml.sax.saxutils import escape as xml_escape

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # modules import channels.webui.api for their WebUI routes
UTC = datetime.timezone.utc

DATA_DIR = {"path": None}
CONFIG = {}
LOGS = []

# ---- fake core ----------------------------------------------------------------
core = types.ModuleType("core")
core.current_user = contextvars.ContextVar("current_user", default=None)
core.current_execution = contextvars.ContextVar("current_execution", default=None)
core.log = lambda category, msg: LOGS.append((category, msg))
core.detail_error = lambda e: f"{type(e).__name__}: {e}"


def _get_data_path(subpath=None, user=None):
    user = core.current_user.get() if user is None else user
    base = os.path.join(DATA_DIR["path"], user) if user else DATA_DIR["path"]
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, subpath) if subpath else base


core.get_data_path = _get_data_path


class FakeStorageDict(dict):
    def __init__(self, name, type, path=None):
        super().__init__()
        self.path = os.path.join(path, f"{name}.json")
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.update(json.load(f))

    def save(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(dict(self), f)


class FakeStorageList(list):
    def __init__(self, name, type, path=None):
        super().__init__()
        self.path = os.path.join(path, f"{name}.json")
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.extend(json.load(f))

    def save(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(list(self), f)


core.storage = types.SimpleNamespace(StorageDict=FakeStorageDict, StorageList=FakeStorageList)
core.channel = types.SimpleNamespace(get_available_channels=lambda: ["webui", "telegram"])


def _config_get(*path, default=None):
    node = CONFIG
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


core.config = types.SimpleNamespace(get=_config_get)


class FakeModuleBase:
    settings = {}

    def __init__(self):
        self.config = types.SimpleNamespace(get=lambda key, default=None: self._settings.get(key, default))
        self._settings = {}
        self.channel = None
        self.manager = None

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}

    def log(self, category, message):
        LOGS.append((category, message))


def _command(name, **kwargs):
    return lambda fn: fn


def _tool(func=None, bypass_timeout=False, approval=False, reason=""):
    """stand-in for core.module.tool (@core.module.tool marks AI tools)"""
    def decorator(f):
        f._is_tool = True
        f._bypass_timeout = bypass_timeout
        return f
    return decorator(func) if func is not None else decorator


core.module = types.SimpleNamespace(Module=FakeModuleBase, command=_command, tool=_tool)
sys.modules["core"] = core


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sched = _load("ol_core_scheduler_under_test", os.path.join(ROOT, "core", "scheduler.py"))
core.scheduler = sched
sched_module = _load("ol_scheduler_module_under_test", os.path.join(ROOT, "modules", "scheduler", "module.py"))
calendar_module = _load("ol_calendar_module_under_test", os.path.join(ROOT, "modules", "calendar", "module.py"))


def run(coro):
    return asyncio.run(coro)


def at(text):
    return datetime.datetime.fromisoformat(text).replace(tzinfo=UTC)


LONDON = zoneinfo.ZoneInfo("Europe/London")
NEW_YORK = zoneinfo.ZoneInfo("America/New_York")


# ---- schedule maths -----------------------------------------------------------
class ScheduleMathTests(unittest.TestCase):
    def test_daily_on_weekdays_skips_to_the_next_weekday(self):
        when = {"type": "daily", "time": "07:30", "days": sched.WEEKDAYS}
        # friday 08:00 London -> monday 07:30
        nxt = sched.next_run(when, at("2026-12-04T08:00:00"), LONDON)
        self.assertEqual(nxt, at("2026-12-07T07:30:00"))
        # thursday 06:00 -> the same day
        self.assertEqual(sched.next_run(when, at("2026-12-03T06:00:00"), LONDON), at("2026-12-03T07:30:00"))

    def test_daily_follows_the_local_clock_across_dst(self):
        when = {"type": "daily", "time": "07:30", "days": sched.EVERY_DAY}
        # new york: 07:30 EST is 12:30 utc; after the 8 march 2026 change, 07:30 EDT is 11:30 utc
        self.assertEqual(sched.next_run(when, at("2026-03-07T00:00:00"), NEW_YORK), at("2026-03-07T12:30:00"))
        self.assertEqual(sched.next_run(when, at("2026-03-07T13:00:00"), NEW_YORK), at("2026-03-08T11:30:00"))

    def test_every_keeps_its_cadence(self):
        when = {"type": "every", "seconds": 3600, "start": "2026-12-03T10:00:00+00:00"}
        self.assertEqual(sched.next_run(when, at("2026-12-03T09:00:00"), UTC), at("2026-12-03T10:00:00"))
        self.assertEqual(sched.next_run(when, at("2026-12-03T10:00:00"), UTC), at("2026-12-03T11:00:00"))
        self.assertEqual(sched.next_run(when, at("2026-12-03T13:20:00"), UTC), at("2026-12-03T14:00:00"))

    def test_every_with_active_hours(self):
        """fork: every 2 hours from 07:00 to 21:00 (London, winter = utc): 07, 09 ... 21, then
        quiet until 07:00 the next day it's on"""
        when = {"type": "every", "seconds": 7200, "start": "x", "window": {"from": "07:00", "to": "21:00"},
                "days": sched.EVERY_DAY}
        nxt = lambda after: sched.next_run(when, at(after), LONDON)  # noqa: E731
        self.assertEqual(nxt("2026-12-03T03:00:00"), at("2026-12-03T07:00:00"))
        self.assertEqual(nxt("2026-12-03T07:00:00"), at("2026-12-03T09:00:00"))
        self.assertEqual(nxt("2026-12-03T14:00:00"), at("2026-12-03T15:00:00"))
        self.assertEqual(nxt("2026-12-03T20:30:00"), at("2026-12-03T21:00:00"), "the end is included")
        self.assertEqual(nxt("2026-12-03T21:00:00"), at("2026-12-04T07:00:00"))
        # weekdays only: Friday night -> Monday morning
        when["days"] = sched.WEEKDAYS
        self.assertEqual(nxt("2026-12-04T21:30:00"), at("2026-12-07T07:00:00"))
        # an interval that doesn't land on the end stops before it: 07:00, 10:00 ... 19:00
        when.update(seconds=3 * 3600, days=sched.EVERY_DAY)
        self.assertEqual(nxt("2026-12-03T19:00:00"), at("2026-12-04T07:00:00"))

    def test_active_hours_across_midnight(self):
        when = {"type": "every", "seconds": 4 * 3600, "start": "x", "window": {"from": "22:00", "to": "06:00"},
                "days": [3]}  # opens Thursday night only
        nxt = lambda after: sched.next_run(when, at(after), LONDON)  # noqa: E731
        self.assertEqual(nxt("2026-12-03T12:00:00"), at("2026-12-03T22:00:00"))
        self.assertEqual(nxt("2026-12-03T23:00:00"), at("2026-12-04T02:00:00"), "still Thursday's window")
        self.assertEqual(nxt("2026-12-04T05:00:00"), at("2026-12-04T06:00:00"))
        self.assertEqual(nxt("2026-12-04T06:00:00"), at("2026-12-10T22:00:00"), "next Thursday")

    def test_active_hours_follow_the_local_clock_across_dst(self):
        # new york, 8 march 2026: 21:00 EST on the 7th is 02:00 utc, 07:00 EDT on the 8th 11:00 utc
        when = {"type": "every", "seconds": 7200, "start": "x", "window": {"from": "07:00", "to": "21:00"},
                "days": sched.EVERY_DAY}
        self.assertEqual(sched.next_run(when, at("2026-03-08T00:30:00"), NEW_YORK), at("2026-03-08T02:00:00"))
        self.assertEqual(sched.next_run(when, at("2026-03-08T02:00:00"), NEW_YORK), at("2026-03-08T11:00:00"))

    def test_window_times(self):
        when = {"type": "every", "seconds": 7200, "window": {"from": "07:00", "to": "21:00"}}
        self.assertEqual(sched.window_times(when),
                         ["07:00", "09:00", "11:00", "13:00", "15:00", "17:00", "19:00", "21:00"])
        when = {"type": "every", "seconds": 4 * 3600, "window": {"from": "22:00", "to": "06:00"}}
        self.assertEqual(sched.window_times(when), ["22:00", "02:00", "06:00"])
        self.assertEqual(sched.window_times({"type": "every", "seconds": 60, "start": "x"}), [])

    def test_once_in_the_past_never_runs(self):
        when = {"type": "once", "at": "2026-12-03T10:00:00+00:00"}
        self.assertIsNone(sched.next_run(when, at("2026-12-03T11:00:00"), UTC))

    def test_describe(self):
        self.assertEqual(sched.describe({"type": "daily", "time": "07:30", "days": sched.WEEKDAYS}, UTC),
                         "weekdays at 07:30")
        self.assertEqual(sched.describe({"type": "daily", "time": "18:00", "days": [0, 2]}, UTC),
                         "Mon, Wed at 18:00")
        self.assertEqual(sched.describe({"type": "every", "seconds": 7200, "start": "x"}, UTC), "every 2 hours")
        window = {"from": "07:00", "to": "21:00"}
        self.assertEqual(sched.describe({"type": "every", "seconds": 7200, "window": window,
                                         "days": sched.EVERY_DAY}, UTC), "every 2 hours from 07:00 to 21:00")
        self.assertEqual(sched.describe({"type": "every", "seconds": 1800, "window": window,
                                         "days": sched.WEEKDAYS}, UTC),
                         "every 30 minutes from 07:00 to 21:00, weekdays")
        self.assertEqual(sched.describe({"type": "once", "at": "2026-12-04T15:00:00+00:00"}, LONDON),
                         "once, Fri 04 Dec at 15:00")


class BuildWhenTests(unittest.TestCase):
    NOW = at("2026-12-03T14:00:00")  # thursday 14:00 in London

    def test_in_duration_once_and_repeating(self):
        self.assertEqual(sched.build_when(self.NOW, LONDON, in_duration="2h 30m"),
                         {"type": "once", "at": at("2026-12-03T16:30:00").isoformat()})
        when = sched.build_when(self.NOW, LONDON, in_duration="1h", repeat=True)
        self.assertEqual((when["type"], when["seconds"]), ("every", 3600))

    def test_repeating_interval_with_active_hours(self):
        when = sched.build_when(self.NOW, LONDON, in_duration="2h", repeat=True, from_time="7:00",
                                until_time="21:00", days="weekdays")
        self.assertEqual((when["type"], when["seconds"], when["window"], when["days"]),
                         ("every", 7200, {"from": "07:00", "to": "21:00"}, sched.WEEKDAYS))
        # no days: every day
        when = sched.build_when(self.NOW, LONDON, in_duration="2h", repeat=True, from_time="07:00",
                                until_time="21:00")
        self.assertEqual(when["days"], sched.EVERY_DAY)

    def test_active_hours_are_explained_when_they_cant_be_used(self):
        cases = [
            (dict(in_duration="2h", repeat=True, from_time="07:00"), "both ends"),
            (dict(in_duration="2h", from_time="07:00", until_time="21:00"), "repeats every"),
            (dict(at_time="07:00", repeat=True, from_time="07:00", until_time="21:00"), "repeats every"),
            (dict(in_duration="2h", repeat=True, from_time="07:00", until_time="07:00"), "same time"),
            (dict(in_duration="1d", repeat=True, from_time="07:00", until_time="21:00"), "once a day"),
            (dict(in_duration="2h", repeat=True, from_time="7am", until_time="21:00"), "HH:MM"),
            (dict(in_duration="2h", repeat=True, days="weekdays"), "hours too"),
        ]
        for kwargs, words in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(sched.ScheduleError) as caught:
                    sched.build_when(self.NOW, LONDON, **kwargs)
                self.assertIn(words, str(caught.exception))
        # 'daily' is no restriction, so an interval still takes it
        self.assertEqual(sched.build_when(self.NOW, LONDON, in_duration="2h", repeat=True, days="daily")["type"],
                         "every")

    def test_at_time_is_the_next_time_the_clock_shows_it(self):
        when = sched.build_when(self.NOW, LONDON, at_time="09:00")
        self.assertEqual(when["at"], at("2026-12-04T09:00:00").isoformat())
        when = sched.build_when(self.NOW, LONDON, at_time="15:00")
        self.assertEqual(when["at"], at("2026-12-03T15:00:00").isoformat())

    def test_at_time_on_a_date_in_the_users_zone(self):
        when = sched.build_when(self.NOW, NEW_YORK, at_time="09:00", on_date="2026-12-10")
        self.assertEqual(when["at"], at("2026-12-10T14:00:00").isoformat())

    def test_repeating_days(self):
        when = sched.build_when(self.NOW, LONDON, at_time="7:30", days="mon, wed, fri", repeat=True)
        self.assertEqual(when, {"type": "daily", "time": "07:30", "days": [0, 2, 4]})
        self.assertEqual(sched.build_when(self.NOW, LONDON, at_time="07:30", days="weekdays", repeat=True)["days"],
                         sched.WEEKDAYS)

    def test_bad_arguments(self):
        for kwargs in ({}, {"in_duration": "1h", "at_time": "10:00"}, {"in_duration": "soon"},
                       {"at_time": "25:00"}, {"at_time": "9am"}, {"at_time": "10:00", "on_date": "2026-12-01"},
                       {"at_time": "10:00", "days": "someday", "repeat": True},
                       {"in_duration": "30s", "repeat": True}):
            with self.assertRaises(sched.ScheduleError, msg=str(kwargs)):
                sched.build_when(self.NOW, LONDON, **kwargs)


# ---- the engine ---------------------------------------------------------------
class FakeChannel:
    def __init__(self, name):
        self.name = name
        self.messages = []   # (owner, title, text)
        self.tasks = []      # (owner, message, blocked)
        self.gate = None     # an asyncio.Event a task waits on, to hold it running
        self.run_ids = []
        self.policies = []   # each task's core.scheduler.RunPolicy
        self.outcome = "done"  # what a task returns (a status, or {"status", "result"})
        self.delivered = []  # (run_id, status) of each scheduled_message

    async def scheduled_message(self, job, text, run_id=None, status="done"):
        self.messages.append((job.get("owner"), job.get("title"), text))
        self.delivered.append((run_id, status))

    async def scheduled_task(self, job, message, blocked, run_id=None, approvals=None, before=None):
        self.tasks.append((job.get("owner"), message, blocked))
        self.run_ids.append(run_id)
        self.policies.append(approvals)
        if before is not None:
            await before(self)
        if self.gate is not None:
            await self.gate.wait()
        return self.outcome


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += datetime.timedelta(**delta)


class EngineTests(unittest.TestCase):
    def setUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_sched_test_")
        CONFIG.clear()
        CONFIG["modules"] = {"settings": {"time": {"timezone": "Europe/London"}}}
        LOGS.clear()
        self.clock = Clock(at("2026-12-03T14:00:00"))
        self.webui = FakeChannel("webui")
        self.telegram = FakeChannel("telegram")
        self.manager = types.SimpleNamespace(channels={"webui": self.webui, "telegram": self.telegram})
        self.engine = sched.Scheduler(self.manager, clock=self.clock)

    def tearDown(self):
        core.current_user.set(None)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    async def _tick(self):
        """one pass of the timer, then let the jobs it started finish"""
        self.engine.check_due()
        while self.engine._tasks:
            await asyncio.gather(*list(self.engine._tasks))

    def _once(self, owner, minutes=10, kind="reminder", text="Call Sam", **kwargs):
        when = {"type": "once", "at": (self.clock.now + datetime.timedelta(minutes=minutes)).isoformat()}
        return self.engine.add(owner, kind, text, when, **kwargs)

    def test_a_reminder_is_delivered_once_then_removed(self):
        async def go():
            job = self._once("alice")
            await self._tick()
            self.assertEqual(self.webui.messages, [])
            self.clock.advance(minutes=10)
            await self._tick()
            self.assertEqual(self.webui.messages, [("alice", "Call Sam", "Reminder: Call Sam")])
            self.assertIsNone(self.engine.get("alice", job["id"]))
            await self._tick()
            self.assertEqual(len(self.webui.messages), 1)
        run(go())

    def test_jobs_are_stored_per_user(self):
        self._once("alice")
        self.assertTrue(os.path.exists(os.path.join(DATA_DIR["path"], "alice", "scheduled_jobs.json")))
        self.assertEqual(self.engine.jobs("bob"), [])
        # a fresh engine (a restart) finds alice's job on disk
        engine = sched.Scheduler(self.manager, clock=self.clock)
        self.assertIn("alice", engine._owners())
        self.assertEqual(len(engine.jobs("alice")), 1)

    def test_a_repeating_job_missed_for_too_long_is_skipped(self):
        async def go():
            when = {"type": "daily", "time": "07:30", "days": sched.EVERY_DAY}
            job = self.engine.add("alice", "task", "Check my inbox", when)
            self.assertEqual(job["next_run"], at("2026-12-04T07:30:00").isoformat())
            # the server was down from before 07:30 until 11:00
            self.clock.now = at("2026-12-04T11:00:00")
            await self._tick()
            self.assertEqual(self.webui.tasks, [])
            stored = self.engine.get("alice", job["id"])
            self.assertTrue(stored["last_status"].startswith("skipped"))
            self.assertEqual(stored["next_run"], at("2026-12-05T07:30:00").isoformat())
        run(go())

    def test_a_skipped_run_is_announced_to_the_modules(self):
        async def go():
            heard = []

            class Push:
                name = "webpush"

                async def on_scheduled_result(self, owner, result):
                    heard.append((owner, result))

            class Broken:
                name = "broken"

                async def on_scheduled_result(self, owner, result):
                    raise RuntimeError("down")

            self.manager.modules = {"broken": Broken(), "webpush": Push(), "plain": object()}
            when = {"type": "daily", "time": "07:30", "days": sched.EVERY_DAY}
            job = self.engine.add("alice", "task", "Check my inbox", when, title="Inbox")
            self.clock.now = at("2026-12-04T11:00:00")
            await self._tick()
            (owner, result), = heard
            self.assertEqual(owner, "alice")
            self.assertEqual((result["job_id"], result["title"], result["status"]), (job["id"], "Inbox", "skipped"))
            self.assertEqual(result["run_id"], self.engine.runs("alice")[0]["id"])
            self.assertEqual(set(result), {"run_id", "job_id", "title", "status", "chat_id", "approval_id"})
            # one module failing doesn't stop the others, and is logged
            self.assertTrue(any("on_scheduled_result failed" in msg for _, msg in LOGS))
        run(go())

    def test_a_repeating_job_within_the_grace_period_still_runs(self):
        async def go():
            when = {"type": "daily", "time": "07:30", "days": sched.EVERY_DAY}
            job = self.engine.add("alice", "task", "Check my inbox", when)
            self.clock.now = at("2026-12-04T08:15:00")
            await self._tick()
            self.assertEqual(len(self.webui.tasks), 1)
            stored = self.engine.get("alice", job["id"])
            self.assertEqual((stored["last_status"], stored["runs"]), ("done", 1))
            self.assertEqual(stored["next_run"], at("2026-12-05T07:30:00").isoformat())
        run(go())

    def test_grace_period_comes_from_the_module_setting(self):
        async def go():
            CONFIG["modules"]["settings"]["scheduler"] = {"missed_run_grace_minutes": 0}
            when = {"type": "daily", "time": "07:30", "days": sched.EVERY_DAY}
            self.engine.add("alice", "task", "Check my inbox", when)
            self.clock.now = at("2026-12-04T07:35:00")
            await self._tick()
            self.assertEqual(self.webui.tasks, [])
        run(go())

    def test_a_late_one_off_reminder_still_arrives_and_says_so(self):
        async def go():
            self._once("alice", minutes=60)
            self.clock.advance(hours=6)
            await self._tick()
            (owner, title, text), = self.webui.messages
            self.assertIn("Call Sam", text)
            self.assertIn("This was due at 15:00", text)
        run(go())

    def test_a_task_runs_as_a_marked_message_without_blocked_tools(self):
        async def go():
            CONFIG["modules"]["settings"]["scheduler"] = {
                "approval_policy": {"host_shell": "block", "http": "block", "shell": "ask"}}
            job = self._once("alice", kind="task", text="Check my inbox", title="Inbox check")
            self.clock.advance(minutes=10)
            await self._tick()
            (owner, message, blocked), = self.webui.tasks
            self.assertEqual(owner, "alice")
            self.assertEqual(message["role"], "user")
            self.assertIn("Check my inbox", message["content"])
            self.assertIn("isn't watching", message["content"])
            self.assertEqual(message["_metadata"]["scheduled"], {"job_id": job["id"], "title": "Inbox check"})
            # the admin's block leaves the module out; ask doesn't
            self.assertEqual(blocked, ["host_shell", "http"])
            policy, = self.webui.policies
            self.assertEqual((policy.owner, policy.job["id"], policy.run_id),
                             ("alice", job["id"], self.webui.run_ids[0]))
        run(go())

    def test_the_default_policy_asks_for_the_risky_modules(self):
        self.assertEqual(sched.approval_policy(), {name: "ask" for name in (
            "host_shell", "shell", "file_manager", "http", "scheduler")})

    def test_module_handlers(self):
        async def go():
            seen = []

            async def brief(job):
                seen.append((core.current_user.get(), job["data"]))
                return "nothing new"

            self.engine.register("check_ins.brief", brief)
            job = self._once("alice", kind="handler", text="", handler="check_ins.brief", data={"x": 1})
            missing = self._once("alice", kind="handler", text="", handler="nobody.home")
            self.clock.advance(minutes=10)
            for item in (job, missing):
                self.engine.run_now("alice", item["id"])
            while self.engine._tasks:
                await asyncio.gather(*list(self.engine._tasks))
            self.assertEqual(seen, [("alice", {"x": 1})])
            self.assertEqual(self.engine.get("alice", job["id"])["last_status"], "nothing new")
            self.assertIn("nothing handles", self.engine.get("alice", missing["id"])["last_status"])
        run(go())

    def test_one_users_slow_job_does_not_hold_up_another(self):
        async def go():
            self.webui.gate = asyncio.Event()
            self._once("alice", kind="task", text="Slow research")
            self._once("alice", text="Alice's second job")
            self._once("bob", text="Bob's reminder")
            self.clock.advance(minutes=10)
            self.engine.check_due()
            for _ in range(20):
                await asyncio.sleep(0)
            # bob's reminder arrived while alice's task is still running;
            # alice's second job waits its turn behind her first
            owners = [m[0] for m in self.webui.messages]
            self.assertEqual(owners, ["bob"])
            self.assertEqual(len(self.webui.tasks), 1)
            self.webui.gate.set()
            while self.engine._tasks:
                await asyncio.gather(*list(self.engine._tasks))
            self.assertEqual(sorted(m[0] for m in self.webui.messages), ["alice", "bob"])
        run(go())

    def test_jobs_run_as_their_owner(self):
        async def go():
            seen = []

            async def who(job):
                seen.append(core.current_user.get())
                return "done"

            self.engine.register("who", who)
            for owner in ("alice", None):
                self._once(owner, kind="handler", text="", handler="who")
            self.clock.advance(minutes=10)
            await self._tick()
            self.assertEqual(sorted(seen, key=str), sorted(["alice", None], key=str))
            self.assertIsNone(core.current_user.get())
        run(go())

    def test_pause_resume_and_run_now(self):
        async def go():
            start = (self.clock.now + datetime.timedelta(hours=1)).isoformat()
            when = {"type": "every", "seconds": 3600, "start": start}
            job = self.engine.add("alice", "reminder", "Stretch", when)
            self.engine.pause("alice", job["id"])
            self.clock.advance(hours=5)
            await self._tick()
            self.assertEqual(self.webui.messages, [])
            # resuming picks up from now, with no burst for the missed hours
            resumed = self.engine.pause("alice", job["id"], False)
            self.assertEqual(resumed["next_run"], at("2026-12-03T20:00:00").isoformat())
            # run now delivers without moving the schedule
            self.engine.run_now("alice", job["id"])
            while self.engine._tasks:
                await asyncio.gather(*list(self.engine._tasks))
            self.assertEqual(len(self.webui.messages), 1)
            self.assertEqual(self.engine.get("alice", job["id"])["next_run"], resumed["next_run"])
        run(go())

    def test_active_hours_keep_a_job_quiet_overnight(self):
        async def go():
            when = {"type": "every", "seconds": 7200, "start": "x", "window": {"from": "07:00", "to": "21:00"},
                    "days": sched.EVERY_DAY}
            job = self.engine.add("alice", "reminder", "Stretch", when)
            self.assertEqual(job["next_run"], at("2026-12-03T15:00:00").isoformat())
            for hour in (15, 17, 19, 21):
                self.clock.now = at(f"2026-12-03T{hour}:00:00")
                await self._tick()
            self.assertEqual(len(self.webui.messages), 4)
            self.assertEqual(self.engine.get("alice", job["id"])["next_run"], at("2026-12-04T07:00:00").isoformat())
            self.clock.now = at("2026-12-04T03:00:00")
            await self._tick()
            self.assertEqual(len(self.webui.messages), 4, "nothing in the quiet hours")
        run(go())

    def test_resuming_a_one_off_whose_time_passed_removes_it(self):
        job = self._once("alice")
        self.engine.pause("alice", job["id"])
        self.clock.advance(hours=1)
        with self.assertRaises(sched.ScheduleError):
            self.engine.pause("alice", job["id"], False)
        self.assertIsNone(self.engine.get("alice", job["id"]))

    def test_where_results_go(self):
        self.assertIs(self.engine.channel_for("alice", {"channel": "telegram"}), self.webui)
        self.assertIs(self.engine.channel_for(None, {"channel": "telegram"}), self.telegram)
        self.assertIs(self.engine.channel_for(None, {"channel": "gone"}), self.webui)

    def test_limits_and_validation(self):
        when = {"type": "once", "at": (self.clock.now + datetime.timedelta(hours=1)).isoformat()}
        self.engine.add("alice", "reminder", "one", when, max_jobs=1)
        with self.assertRaises(sched.ScheduleError):
            self.engine.add("alice", "reminder", "two", when, max_jobs=1)
        with self.assertRaises(sched.ScheduleError):
            self.engine.add("alice", "reminder", "  ", when)
        with self.assertRaises(sched.ScheduleError):
            self.engine.add("alice", "carrier pigeon", "x", when)
        past = {"type": "once", "at": (self.clock.now - datetime.timedelta(hours=1)).isoformat()}
        with self.assertRaises(sched.ScheduleError):
            self.engine.add("bob", "reminder", "x", past)

    def test_listeners_and_forgetting_a_deleted_user(self):
        changed = []
        self.engine.listeners.append(changed.append)
        job = self._once("alice")
        self.assertEqual(changed, ["alice"])
        self.engine.set_chat("alice", job["id"], "chat1")
        self.assertEqual(self.engine.get("alice", job["id"])["chat_id"], "chat1")
        shutil.rmtree(os.path.join(DATA_DIR["path"], "alice"))
        self.engine.forget_owner("alice")
        self.assertEqual(self.engine.jobs("alice"), [])

    def test_user_timezone(self):
        CONFIG["modules"]["settings"]["time"]["timezone"] = "local"
        with open(os.path.join(_get_data_path(user="alice"), "detected_timezone"), "w") as f:
            f.write("America/New_York")
        self.assertEqual(str(sched.user_timezone("alice")), "America/New_York")
        # an explicit server-wide timezone wins
        CONFIG["modules"]["settings"]["time"]["timezone"] = "Asia/Tokyo"
        self.assertEqual(str(sched.user_timezone("alice")), "Asia/Tokyo")

    def test_a_job_shows_running_while_it_runs(self):
        async def go():
            self.webui.gate = asyncio.Event()
            job = self._once("alice", kind="task", text="Slow research")
            self.clock.advance(minutes=10)
            self.engine.check_due()
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual(self.engine.get("alice", job["id"])["last_status"], "running")
            self.webui.gate.set()
            while self.engine._tasks:
                await asyncio.gather(*list(self.engine._tasks))
        run(go())

    def test_a_result_and_its_excerpt_are_kept(self):
        async def go():
            when = {"type": "daily", "time": "15:00", "days": sched.EVERY_DAY}
            job = self.engine.add("alice", "task", "Check my inbox", when)
            self.webui.outcome = {"status": "done", "result": "Two urgent:\n  the Acme invoice " + "x" * 300}
            self.engine.run_now("alice", job["id"])
            while self.engine._tasks:
                await asyncio.gather(*list(self.engine._tasks))
            stored = self.engine.get("alice", job["id"])
            self.assertEqual(stored["last_status"], "done")
            self.assertTrue(stored["last_result"].startswith("Two urgent: the Acme invoice"))
            self.assertLessEqual(len(stored["last_result"]), sched.EXCERPT_CHARS)
            self.assertTrue(stored["last_result"].endswith("…"))
            self.assertEqual(sched.job_view(stored, LONDON)["last_result"], stored["last_result"])
        run(go())

    def test_a_long_task_lands_its_result_after_the_scheduler_stops_waiting(self):
        async def go():
            when = {"type": "daily", "time": "15:00", "days": sched.EVERY_DAY}
            job = self.engine.add("alice", "task", "Deep research", when)
            self.webui.outcome = sched.STILL_RUNNING
            self.clock.advance(hours=1)
            await self._tick()
            stored = self.engine.get("alice", job["id"])
            self.assertEqual((stored["last_status"], stored["runs"]), ("still running", 1))
            run_id = self.webui.run_ids[-1]
            self.assertEqual(stored["last_run_id"], run_id)
            # the run ends later: the channel reports it
            self.assertTrue(self.engine.finish_run("alice", run_id, "done", result="Found three papers."))
            stored = self.engine.get("alice", job["id"])
            self.assertEqual((stored["last_status"], stored["last_result"]), ("done", "Found three papers."))
            # the first final status wins
            self.assertFalse(self.engine.finish_run("alice", run_id, "error: late"))
            self.assertEqual(self.engine.get("alice", job["id"])["last_status"], "done")
            # an unknown run changes nothing
            self.assertFalse(self.engine.finish_run("alice", "nope", "done"))
        run(go())

    def test_a_result_that_lands_before_the_wait_ends_is_not_overwritten(self):
        async def go():
            when = {"type": "daily", "time": "15:00", "days": sched.EVERY_DAY}
            job = self.engine.add("alice", "task", "Research", when)

            async def finishes_then_times_out(job_, message, blocked, run_id=None, **kwargs):
                self.engine.finish_run("alice", run_id, "done", result="All done.")
                return sched.STILL_RUNNING

            self.webui.scheduled_task = finishes_then_times_out
            self.engine.run_now("alice", job["id"])
            while self.engine._tasks:
                await asyncio.gather(*list(self.engine._tasks))
            stored = self.engine.get("alice", job["id"])
            self.assertEqual((stored["last_status"], stored["last_result"]), ("done", "All done."))
        run(go())

    def test_runs_are_logged_per_user_and_one_offs_stay_after_their_job_goes(self):
        async def go():
            job = self._once("alice", text="Call Sam", title="Dentist")
            self.engine.set_chat("alice", job["id"], "chat-a")
            self.clock.advance(minutes=10)
            await self._tick()
            self.assertIsNone(self.engine.get("alice", job["id"]))
            (entry,) = self.engine.runs("alice")
            self.assertEqual((entry["job_id"], entry["title"], entry["status"], entry["result"], entry["chat_id"]),
                             (job["id"], "Dentist", "done", "Call Sam", "chat-a"))
            self.assertFalse(entry["repeats"])
            self.assertEqual(len(entry["id"]), 26)  # a ULID of its own
            self.assertTrue(os.path.exists(os.path.join(DATA_DIR["path"], "alice", "scheduled_runs.json")))
            self.assertEqual(self.engine.runs("bob"), [])
            # a restart reads it back
            engine = sched.Scheduler(self.manager, clock=self.clock)
            self.assertEqual(engine.runs("alice")[0]["id"], entry["id"])
        run(go())

    def test_the_run_log_keeps_the_last_30_newest_first(self):
        async def go():
            start = (self.clock.now + datetime.timedelta(hours=1)).isoformat()
            job = self.engine.add("alice", "reminder", "Stretch", {"type": "every", "seconds": 3600, "start": start})
            for _ in range(sched.MAX_RUNS + 5):
                self.engine.run_now("alice", job["id"])
                while self.engine._tasks:
                    await asyncio.gather(*list(self.engine._tasks))
                self.clock.advance(minutes=1)
            runs = self.engine.runs("alice")
            self.assertEqual(len(runs), sched.MAX_RUNS)
            self.assertGreater(runs[0]["time"], runs[-1]["time"])
        run(go())

    def test_a_skipped_run_is_logged(self):
        async def go():
            when = {"type": "daily", "time": "07:30", "days": sched.EVERY_DAY}
            self.engine.add("alice", "task", "Check my inbox", when, title="Inbox")
            self.clock.now = at("2026-12-04T11:00:00")
            await self._tick()
            (entry,) = self.engine.runs("alice")
            self.assertTrue(entry["status"].startswith("skipped: missed at"))
            self.assertEqual(entry["title"], "Inbox")
        run(go())

    def test_a_late_result_updates_the_run_log_after_a_one_off_is_gone(self):
        async def go():
            job = self._once("alice", kind="task", text="Research once")
            self.webui.outcome = sched.STILL_RUNNING
            self.clock.advance(minutes=10)
            await self._tick()
            self.assertIsNone(self.engine.get("alice", job["id"]))
            (entry,) = self.engine.runs("alice")
            self.assertEqual(entry["status"], "still running")
            self.assertTrue(self.engine.finish_run("alice", entry["id"], "done", result="Three papers.",
                                                   chat_id="chat-r"))
            (entry,) = self.engine.runs("alice")
            self.assertEqual((entry["status"], entry["result"], entry["chat_id"]), ("done", "Three papers.", "chat-r"))
            self.assertIsNotNone(entry["finished"])
        run(go())

    def test_quiet_replies_and_the_instruction_that_asks_for_them(self):
        for reply in ("NOTHING_NEW", " nothing_new. ", "**NOTHING_NEW**", "`NOTHING_NEW`"):
            self.assertTrue(sched.is_quiet(reply), reply)
        for reply in ("NOTHING_NEW, but the backup was slow", "Nothing new", None, ["NOTHING_NEW"]):
            self.assertFalse(sched.is_quiet(reply), reply)

        async def go():
            self._once("alice", kind="task", text="Check the backup log")
            self.clock.advance(minutes=10)
            await self._tick()
            (owner, message, blocked), = self.webui.tasks
            self.assertIn("reply with exactly NOTHING_NEW", message["content"])
        run(go())

    def test_run_view_times_are_the_owners(self):
        entry = {"id": "r", "time": "2026-12-03T13:00:00+00:00", "status": "quiet", "title": "Backup"}
        now = at("2026-12-03T14:00:00")
        self.assertEqual(sched.run_view(entry, NEW_YORK, now)["time_text"], "08:00")
        self.assertEqual(sched.run_view(entry, LONDON, now + datetime.timedelta(days=2))["time_text"], "Thu 13:00")
        self.assertEqual(sched.run_view(entry, LONDON, now + datetime.timedelta(days=10))["time_text"], "03 Dec")

    def test_job_view_uses_the_owners_clock(self):
        when = {"type": "daily", "time": "07:30", "days": sched.WEEKDAYS}
        job = self.engine.add("alice", "task", "Check my inbox", when, title="Inbox")
        view = sched.job_view(job, LONDON)
        self.assertEqual(view["schedule"], "weekdays at 07:30")
        self.assertEqual(view["next_run_text"], "Fri 04 Dec, 07:30")
        self.assertTrue(view["repeats"])


# ---- the AI's tools -----------------------------------------------------------
# ---- approvals (scheduled runs only) -----------------------------------------
class ParkingChannel(FakeChannel):
    """a task that makes one tool call, decided by the run's policy like core/toolcalls.py
    does: an `ask` parks the call and ends the run (the real channels check
    parked_for_run the same way). A follow-up run (approval_followup) makes no new call"""

    def __init__(self, name, engine_ref):
        super().__init__(name)
        self.engine_ref = engine_ref
        self.call = ("http_get", "http", {"url": "https://example.com/feed"}, {})
        self.decisions = []
        self.ran = []          # calls run_approved ran (inside the follow-up)
        self.followups = []    # follow-up messages
        self.started = []      # whether the request was marked started while its call ran
        self.closed = []       # (tool_call_id, text) of calls a restart cut off
        self.tc_manager = types.SimpleNamespace(run_approved=self._run_approved,
                                                close_interrupted_call=self._close_interrupted_call)

    async def _run_approved(self, record):
        self.started.append(self.engine_ref().approval(record["owner"], record["id"]).get("call_started"))
        self.ran.append((record["tool"], json.loads(record["call"]["function"]["arguments"])))

    async def _close_interrupted_call(self, tool_call_id, text):
        self.closed.append((tool_call_id, text))

    async def scheduled_task(self, job, message, blocked, run_id=None, approvals=None, before=None):
        self.tasks.append((job.get("owner"), message, blocked))
        self.run_ids.append(run_id)
        self.policies.append(approvals)
        if before is not None:
            await before(self)
        if message["_metadata"].get("approval_followup"):
            self.followups.append(message)
            return self.outcome
        if self.call:
            tool, module, args, entry = self.call
            decision, why = approvals.decide(tool, {"module": module, **entry}, args)
            self.decisions.append(decision)
            if decision == "ask":
                approvals.park({"id": "call_1", "function": {"name": tool, "arguments": json.dumps(args)}},
                               tool, module, args, why, "chat-1")
        parked = self.engine_ref().parked_for_run(job.get("owner"), run_id)
        if parked:
            return {"status": sched.NEEDS_APPROVAL, "result": sched.approval_summary(parked)}
        return self.outcome


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_sched_approval_test_")
        CONFIG.clear()
        CONFIG["modules"] = {"settings": {"time": {"timezone": "Europe/London"}}}
        LOGS.clear()
        self.clock = Clock(at("2026-12-03T14:00:00"))
        self.webui = ParkingChannel("webui", lambda: self.engine)
        self.manager = types.SimpleNamespace(channels={"webui": self.webui})
        self.engine = sched.Scheduler(self.manager, clock=self.clock)

    def tearDown(self):
        core.current_user.set(None)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    async def _settle(self):
        while self.engine._tasks:
            await asyncio.gather(*list(self.engine._tasks))

    async def _tick(self):
        self.engine.check_due()
        await self._settle()

    def _daily(self, owner="alice", text="Check the feed"):
        return self.engine.add(owner, "task", text, {"type": "daily", "time": "15:00", "days": sched.EVERY_DAY})

    def _once(self, owner="alice", minutes=10, text="Check the feed"):
        when = {"type": "once", "at": (self.clock.now + datetime.timedelta(minutes=minutes)).isoformat()}
        return self.engine.add(owner, "task", text, when)

    async def _parked(self, job, owner="alice"):
        """runs the job until its call waits; returns the request"""
        before = {r["id"] for r in self.engine.pending_approvals(owner)}
        self.engine.run_now(owner, job["id"])
        await self._settle()
        new = [r for r in self.engine.pending_approvals(owner) if r["id"] not in before]
        self.assertEqual(len(new), 1)
        return new[0]

    # -- the policy
    def test_the_policy_defaults_and_odd_values(self):
        self.assertEqual(sched.approval_policy()["http"], "ask")
        CONFIG["modules"]["settings"]["scheduler"] = {"approval_policy": {
            "HTTP": "allow", "shell": "Block", "notes": "yes", "mail": None, "calendar": "block"}}
        # only exact values count; anything else asks
        self.assertEqual(sched.approval_policy(),
                         {"http": "allow", "shell": "ask", "notes": "ask", "mail": "ask", "calendar": "block"})
        # a setting that isn't a map makes every module ask
        CONFIG["modules"]["settings"]["scheduler"] = {"approval_policy": ["http"]}
        self.assertIsNone(sched.approval_policy())
        policy = sched.RunPolicy(self.engine, "alice", {"id": "j"}, "r")
        self.assertEqual(policy.decide("notes_add", {"module": "notes"}, {})[0], "ask")
        self.assertEqual(policy.blocked_modules, [])

    def test_allow_ask_block_and_flagged_tools(self):
        CONFIG["modules"]["settings"]["scheduler"] = {"approval_policy": {
            "http": "ask", "host_shell": "block", "notes": "allow"}}
        policy = sched.RunPolicy(self.engine, "alice", {"id": "j"}, "r")
        self.assertEqual(policy.blocked_modules, ["host_shell"])
        self.assertEqual(policy.decide("host_shell_run", {"module": "host_shell"}, {})[0], "block")
        decision, reason = policy.decide("http_get", {"module": "http"}, {"url": "https://a.example"})
        self.assertEqual((decision, reason), ("ask", "send a web request"))
        # a module that isn't listed: its flagged tools ask, the rest run
        self.assertEqual(policy.decide("lists_delete", {"module": "lists", "approval": True,
                                                        "reason": "delete a list"}, {}),
                         ("ask", "delete a list"))
        self.assertEqual(policy.decide("lists_read", {"module": "lists"}, {}), ("allow", ""))
        # the admin's allow covers a module's flagged tools too
        self.assertEqual(policy.decide("notes_delete", {"module": "notes", "approval": True}, {}), ("allow", ""))

    # -- parking
    def test_a_parked_run_waits_without_counting_and_releases_the_lock(self):
        async def go():
            job = self._once()
            self.clock.advance(minutes=10)
            await self._tick()
            request, = self.engine.pending_approvals("alice")
            self.assertEqual((request["tool"], request["module"], request["job_id"]), ("http_get", "http", job["id"]))
            self.assertEqual(request["args"], {"url": "https://example.com/feed"})
            self.assertEqual(request["run_id"], self.webui.run_ids[0])
            # the one-off stays (not counted) while it waits
            stored = self.engine.get("alice", job["id"])
            self.assertEqual((stored["runs"], stored["last_status"]), (0, sched.NEEDS_APPROVAL))
            self.assertIn("Wants to send a web request: http_get https://example.com/feed", stored["last_result"])
            self.assertEqual(self.engine.runs("alice")[0]["status"], sched.NEEDS_APPROVAL)
            # the owner's lock is free: another job runs meanwhile
            self.assertFalse(self.engine._locks["alice"].locked())
            other = self._once(minutes=1, text="Other")
            self.webui.call = None
            self.clock.advance(minutes=1)
            await self._tick()
            self.assertIsNone(self.engine.get("alice", other["id"]))
            self.assertEqual(len(self.engine.pending_approvals("alice")), 1)
        run(go())

    def test_allow_runs_the_call_in_a_follow_up_then_the_one_off_goes(self):
        async def go():
            job = self._once()
            self.clock.advance(minutes=10)
            await self._tick()
            request, = self.engine.pending_approvals("alice")
            decided = self.engine.decide_approval("alice", request["id"], True)
            self.assertEqual(decided["status"], sched.APPROVED)
            # nothing runs inside the decision itself
            self.assertEqual(self.webui.ran, [])
            await self._settle()
            self.assertEqual(self.webui.ran, [("http_get", {"url": "https://example.com/feed"})])
            followup, = self.webui.followups
            self.assertTrue(followup["_metadata"]["approval_followup"])
            self.assertIn("The user allowed http_get", followup["content"])
            # the follow-up ran under the same job, in the chat the request was made in
            self.assertEqual(self.webui.run_ids[-1], decided["followup_run_id"])
            stored = self.engine.approval("alice", request["id"])
            self.assertTrue(stored["done"] and stored["call_done"])
            self.assertIsNone(self.engine.get("alice", job["id"]))
            statuses = {entry["id"]: entry["status"] for entry in self.engine.runs("alice")}
            self.assertEqual(statuses[request["run_id"]], sched.APPROVED)
            self.assertEqual(statuses[decided["followup_run_id"]], "done")
            # single use
            with self.assertRaises(sched.ScheduleError):
                self.engine.decide_approval("alice", request["id"], True)
        run(go())

    def test_deny_carries_on_without_the_call(self):
        async def go():
            request = await self._parked(self._daily())
            self.engine.decide_approval("alice", request["id"], False)
            await self._settle()
            self.assertEqual(self.webui.ran, [])
            followup, = self.webui.followups
            self.assertIn("The user declined http_get", followup["content"])
            self.assertEqual(self.engine.approval("alice", request["id"])["status"], sched.DENIED)
            statuses = {entry["id"]: entry["status"] for entry in self.engine.runs("alice")}
            self.assertEqual(statuses[request["run_id"]], sched.DENIED)
        run(go())

    def test_another_user_cannot_answer(self):
        async def go():
            request = await self._parked(self._daily())
            with self.assertRaises(sched.ScheduleError):
                self.engine.decide_approval("bob", request["id"], True)
            with self.assertRaises(sched.ScheduleError):
                self.engine.decide_approval(None, request["id"], True)
            self.assertEqual(self.engine.approval("alice", request["id"])["status"], sched.PENDING)
            self.assertTrue(os.path.exists(os.path.join(DATA_DIR["path"], "alice", "scheduled_approvals.json")))
            self.assertEqual(self.engine.approvals("bob"), [])
        run(go())

    def test_a_request_expires_at_the_next_run_or_after_a_day(self):
        async def go():
            # a repeating job: its next run (15:00) comes before a day is up
            job = self._daily()
            request = await self._parked(job)
            self.assertEqual(sched._parse_time(request["expires"]),
                             sched._parse_time(self.engine.get("alice", job["id"])["next_run"]))
            # a one-off: a day
            once = self._once(minutes=5, text="Once")
            self.clock.advance(minutes=5)
            await self._tick()
            one_off = next(r for r in self.engine.pending_approvals("alice") if r["job_id"] == once["id"])
            self.assertEqual(sched._parse_time(one_off["expires"]) - self.clock.now, datetime.timedelta(hours=24))
        run(go())

    def test_expiry_posts_a_message_and_finishes_a_one_off(self):
        async def go():
            job = self._once()
            self.clock.advance(minutes=10)
            await self._tick()
            request, = self.engine.pending_approvals("alice")
            self.clock.advance(hours=24, minutes=1)
            await self._tick()
            self.assertEqual(self.engine.approval("alice", request["id"])["status"], sched.EXPIRED)
            (owner, title, text), = self.webui.messages
            self.assertIn("expired without an answer", text)
            self.assertIsNone(self.engine.get("alice", job["id"]))
            self.assertEqual(self.engine.runs("alice")[0]["status"], sched.EXPIRED)
            with self.assertRaises(sched.ScheduleError):
                self.engine.decide_approval("alice", request["id"], True)
            self.assertEqual(self.webui.ran, [])
        run(go())

    def test_pausing_or_deleting_the_job_cancels_its_request(self):
        async def go():
            job = self._daily()
            request = await self._parked(job)
            self.engine.pause("alice", job["id"], True)
            self.assertEqual(self.engine.approval("alice", request["id"])["status"], sched.CANCELLED)
            self.assertEqual(self.engine.runs("alice")[0]["status"], sched.CANCELLED)
            self.engine.pause("alice", job["id"], False)
            request = await self._parked(job)
            self.engine.remove("alice", job["id"])
            self.assertEqual(self.engine.approval("alice", request["id"])["status"], sched.CANCELLED)
            with self.assertRaises(sched.ScheduleError):
                self.engine.decide_approval("alice", request["id"], True)
        run(go())

    # -- standing approvals
    def test_always_allow_covers_this_job_and_this_scope_only(self):
        async def go():
            job = self._daily()
            other = self._daily(text="Another feed")
            request = await self._parked(job)
            self.assertTrue(self.engine.standing_allowed("alice", request))
            self.engine.decide_approval("alice", request["id"], True, always=True)
            await self._settle()
            self.assertEqual(self.engine.get("alice", job["id"])["standing"][0]["label"], "http_get (GET example.com)")
            self.assertEqual(sched.job_view(self.engine.get("alice", job["id"]), LONDON)["standing"],
                             ["http_get (GET example.com)"])
            # the same call in this job runs without asking, and the run log says why
            self.engine.run_now("alice", job["id"])
            await self._settle()
            self.assertEqual(self.webui.decisions[-1], "allow")
            self.assertEqual(self.engine.runs("alice")[0]["standing"], ["http_get (GET example.com)"])
            # the same call in another job asks
            await self._parked(other)
            self.assertEqual(self.webui.decisions[-1], "ask")
            # and another host in this job
            self.webui.call = ("http_get", "http", {"url": "https://other.example/x"}, {})
            await self._parked(job)
            self.assertEqual(self.webui.decisions[-1], "ask")
        run(go())

    def test_no_standing_approval_for_shells_files_or_one_offs(self):
        async def go():
            self.webui.call = ("shell_run", "shell", {"command": "ls"}, {})
            request = await self._parked(self._daily())
            self.assertFalse(self.engine.standing_allowed("alice", request))
            self.engine.decide_approval("alice", request["id"], True, always=True)
            await self._settle()
            self.assertNotIn("standing", self.engine.get("alice", request["job_id"]))
            self.webui.call = ("http_get", "http", {"url": "https://example.com"}, {})
            once = self._once(minutes=5)
            self.clock.advance(minutes=5)
            await self._tick()
            one_off = next(r for r in self.engine.pending_approvals("alice") if r["job_id"] == once["id"])
            self.assertFalse(self.engine.standing_allowed("alice", one_off))
        run(go())

    def test_revoking_and_changing_the_instruction_remove_standing_approvals(self):
        async def go():
            job = self._daily()
            request = await self._parked(job)
            self.engine.decide_approval("alice", request["id"], True, always=True)
            await self._settle()
            label = "http_get (GET example.com)"
            # the title and schedule don't touch it
            self.engine.update("alice", job["id"], title="Feed")
            self.engine.update("alice", job["id"], when={"type": "daily", "time": "16:00", "days": sched.EVERY_DAY})
            self.assertEqual(len(self.engine.get("alice", job["id"])["standing"]), 1)
            self.engine.revoke_standing("alice", job["id"], label)
            self.assertNotIn("standing", self.engine.get("alice", job["id"]))
            with self.assertRaises(sched.ScheduleError):
                self.engine.revoke_standing("alice", job["id"], label)
            # given again, then the instruction changes
            request = await self._parked(job)
            self.engine.decide_approval("alice", request["id"], True, always=True)
            await self._settle()
            self.engine.update("alice", job["id"], text="Check a different feed")
            self.assertNotIn("standing", self.engine.get("alice", job["id"]))
        run(go())

    # -- restarts
    def test_after_a_restart_a_waiting_request_still_waits_and_an_answered_one_resumes_once(self):
        async def go():
            job = self._daily()
            waiting = await self._parked(job)
            answered = await self._parked(self._daily(text="Second"))
            store = self.engine._approval_store("alice")
            # answered, but the server stopped before its follow-up ran
            store[answered["id"]].update(status=sched.APPROVED, attempt=1, followup_run_id="old")
            store.save()
            engine = sched.Scheduler(self.manager, clock=self.clock)
            self.engine = engine
            engine._recover_approvals()
            while engine._tasks:
                await asyncio.gather(*list(engine._tasks))
            self.assertEqual(engine.approval("alice", waiting["id"])["status"], sched.PENDING)
            resumed = engine.approval("alice", answered["id"])
            self.assertEqual((resumed["attempt"], resumed["done"]), (2, True))
            self.assertEqual(self.webui.ran, [("http_get", {"url": "https://example.com/feed"})])
            # a request whose second try also died gives up instead of looping
            store = engine._approval_store("alice")
            store[waiting["id"]].update(status=sched.APPROVED, attempt=2, followup_run_id="old")
            store.save()
            engine._recover_approvals()
            gave_up = engine.approval("alice", waiting["id"])
            self.assertTrue(gave_up["done"])
            self.assertEqual(len(self.webui.ran), 1)
        run(go())

    def test_a_call_that_already_ran_is_not_run_again(self):
        async def go():
            request = await self._parked(self._daily())
            store = self.engine._approval_store("alice")
            store[request["id"]].update(status=sched.APPROVED, attempt=1, followup_run_id="old", call_done=True)
            store.save()
            self.engine._recover_approvals()
            await self._settle()
            self.assertEqual(self.webui.ran, [])
            self.assertEqual(len(self.webui.followups), 1)
        run(go())

    def test_a_call_cut_off_by_a_restart_never_runs_again(self):
        async def go():
            request = await self._parked(self._daily())
            self.assertTrue(request["approved_call_id"].startswith("call_"))
            store = self.engine._approval_store("alice")
            # the server died while the allowed call ran: it may have run
            store[request["id"]].update(status=sched.APPROVED, attempt=1, followup_run_id="old", call_started=True)
            store.save()
            self.engine._recover_approvals()
            await self._settle()
            self.assertEqual(self.webui.ran, [])
            # its tool call gets a result, and the AI is told not to run it again
            (call_id, text), = self.webui.closed
            self.assertEqual(call_id, request["approved_call_id"])
            self.assertIn("may or may not have run", text)
            followup, = self.webui.followups
            self.assertIn("Don't run it again", followup["content"])
            self.assertTrue(self.engine.approval("alice", request["id"])["done"])
        run(go())

    def test_a_call_is_marked_started_before_it_runs(self):
        async def go():
            request = await self._parked(self._daily())
            self.engine.decide_approval("alice", request["id"], True)
            await self._settle()
            self.assertEqual(self.webui.started, [True])
            stored = self.engine.approval("alice", request["id"])
            self.assertTrue(stored["call_started"] and stored["call_done"])
        run(go())

    def test_an_allowed_call_does_not_run_after_its_time_ran_out(self):
        async def go():
            request = await self._parked(self._daily())
            store = self.engine._approval_store("alice")
            store[request["id"]].update(status=sched.APPROVED, attempt=1, followup_run_id="old")
            store.save()
            # the server was down until after the request's time ran out
            self.clock.now = sched._parse_time(request["expires"]) + datetime.timedelta(hours=2)
            self.engine._recover_approvals()
            await self._settle()
            self.assertEqual(self.webui.ran, [])
            followup, = self.webui.followups
            self.assertIn("didn't run", followup["content"])
        run(go())

    def test_where_nobody_can_answer_the_old_rules_apply(self):
        async def go():
            # a Telegram job, or one with no user while login is on: no Allow / Deny anywhere
            self.webui.can_ask_approval = lambda owner: False
            job = self._daily()
            self.engine.run_now("alice", job["id"])
            await self._settle()
            policy = self.webui.policies[-1]
            self.assertFalse(policy.can_ask)
            # a module set to ask is turned off, as blocked_modules did ...
            self.assertIn("http", policy.blocked_modules)
            self.assertEqual(self.webui.decisions, ["block"])
            self.assertEqual(self.engine.pending_approvals("alice"), [])
            # ... and flagged tools run, as they always did
            self.assertEqual(policy.decide("lists_delete", {"module": "lists", "approval": True,
                                                            "reason": "delete a list"}, {}), ("allow", ""))
            # an admin's block stays a block
            CONFIG["modules"]["settings"]["scheduler"] = {"approval_policy": {"notes": "block"}}
            policy = sched.RunPolicy(self.engine, "alice", {"id": "j"}, "r", can_ask=False)
            self.assertEqual(policy.decide("notes_add", {"module": "notes"}, {})[0], "block")
            # a broken policy turns everything off rather than letting it through
            CONFIG["modules"]["settings"]["scheduler"] = {"approval_policy": ["http"]}
            policy = sched.RunPolicy(self.engine, "alice", {"id": "j"}, "r", can_ask=False)
            self.assertEqual(policy.decide("notes_add", {"module": "notes"}, {})[0], "block")
        run(go())

    def test_a_long_run_that_asks_later_is_counted_once(self):
        async def go():
            for kind in ("daily", "once"):
                job = self._daily() if kind == "daily" else self._once(minutes=5)
                # the scheduler stops waiting first: the run counts (a one-off goes) ...
                self.webui.call, self.webui.outcome = None, sched.STILL_RUNNING
                if kind == "daily":
                    self.engine.run_now("alice", job["id"])
                else:
                    self.clock.advance(minutes=5)
                    self.engine.check_due()
                await self._settle()
                run_id = self.webui.run_ids[-1]
                # ... then it asks, and ends waiting
                request = self.webui.policies[-1].park(
                    {"id": "c", "function": {"name": "http_get", "arguments": "{}"}},
                    "http_get", "http", {}, "send a web request", "chat-1")
                self.assertTrue(request["counted"])
                self.engine.finish_run("alice", run_id, sched.NEEDS_APPROVAL)
                self.webui.outcome = "done"
                self.engine.decide_approval("alice", request["id"], True)
                await self._settle()
                stored = self.engine.get("alice", job["id"])
                if kind == "daily":
                    self.assertEqual(stored["runs"], 1)
                else:
                    self.assertIsNone(stored)
                # the follow-up ran, and the request is done
                self.assertTrue(self.engine.approval("alice", request["id"])["done"])
        run(go())

    def test_an_expired_request_is_not_announced_as_a_result(self):
        async def go():
            request = await self._parked(self._daily())
            self.clock.advance(hours=25)
            self.engine._expire_approvals("alice", self.clock.now)
            await self._settle()
            # on the run that asked, so its notification replaces the "Needs your OK" one
            self.assertEqual(self.webui.delivered, [(request["run_id"], sched.EXPIRED)])
            # and it counts once
            self.assertEqual(self.engine.get("alice", request["job_id"])["runs"], 1)
        run(go())

    def test_a_run_updates_the_tabs_once_when_it_starts_and_once_when_it_ends(self):
        async def go():
            job = self._daily()
            self.webui.call = None
            changes = []
            self.engine.listeners.append(changes.append)
            self.engine.run_now("alice", job["id"])
            await self._settle()
            self.assertEqual(changes, ["alice", "alice"])
        run(go())

    def test_the_view_has_the_whole_call(self):
        async def go():
            long_text = "x" * 5000
            self.webui.call = ("mail_create_draft", "mail", {"to": "sam@example.com", "body": long_text},
                               {"approval": True, "reason": "write an email draft"})
            request = await self._parked(self._daily())
            view = self.engine.approval_view("alice", self.engine.approval("alice", request["id"]), LONDON)
            self.assertEqual(view["args"]["body"], long_text)
            self.assertEqual((view["status"], view["reason"]), ("pending", "write an email draft"))
            # the card's line names what the call touches, like the run log
            self.assertEqual(view["summary"], "Wants to write an email draft: mail_create_draft sam@example.com")
            self.assertTrue(view["standing_allowed"])
            self.assertEqual(view["standing_label"], "mail_create_draft")
            self.assertTrue(view["expires_text"])
        run(go())


class ModuleTests(unittest.TestCase):
    def setUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_sched_test_")
        CONFIG.clear()
        CONFIG["modules"] = {"settings": {"time": {"timezone": "Europe/London"}}}
        self.webui = FakeChannel("webui")
        self.manager = types.SimpleNamespace(channels={"webui": self.webui})
        self.manager.scheduler = sched.Scheduler(self.manager)
        self.module = sched_module.Scheduler()
        self.module.manager = self.manager
        self.module.channel = self.webui
        core.current_user.set("alice")
        # the tool call comes from a run in chat "c1"
        execution = types.SimpleNamespace(active=True, channel=self.webui, chat_id="c1")
        self._exec = core.current_execution.set(execution)

    def tearDown(self):
        core.current_execution.reset(self._exec)
        core.current_user.set(None)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def test_one_off_jobs_answer_in_the_chat_they_were_asked_in(self):
        result = run(self.module.add_job("Call Sam", kind="reminder", in_duration="20m"))
        self.assertEqual(result["status"], "success")
        (job,) = self.manager.scheduler.jobs("alice")
        self.assertEqual((job["kind"], job["chat_id"], job["channel"]), ("reminder", "c1", "webui"))

    def test_repeating_jobs_get_their_own_chat(self):
        result = run(self.module.add_job("Check my inbox and list what's urgent", title="Morning inbox",
                                         at_time="07:30", days="weekdays", repeat=True))
        self.assertEqual(result["content"]["scheduled"]["schedule"], "weekdays at 07:30")
        (job,) = self.manager.scheduler.jobs("alice")
        self.assertIsNone(job["chat_id"])
        self.assertEqual(job["title"], "Morning inbox")

    def test_bad_requests_are_explained(self):
        self.assertEqual(run(self.module.add_job("x", kind="email"))["status"], "error")
        self.assertIn("either", run(self.module.add_job("x"))["content"])
        self.module._settings["allow_recurring_jobs"] = False
        result = run(self.module.add_job("x", in_duration="1h", repeat=True))
        self.assertIn("turned off", result["content"])

    def test_list_pause_resume_remove_and_system_prompt(self):
        run(self.module.add_job("Stretch", kind="reminder", in_duration="1h", repeat=True))
        (job,) = run(self.module.list_jobs())["content"]
        prompt = run(self.module.on_system_prompt())
        self.assertIn(job["id"], prompt)
        # never the next run time: it moves after every run, which would change the prompt
        self.assertNotIn(job["next_run_text"], prompt)
        self.assertTrue(run(self.module.pause_job(job["id"]))["content"]["paused"]["paused"])
        self.assertIn(", paused) id", run(self.module.on_system_prompt()))
        self.assertFalse(run(self.module.resume_job(job["id"]))["content"]["resumed"]["paused"])
        self.assertEqual(run(self.module.remove_job(job["id"]))["status"], "success")
        self.assertEqual(run(self.module.remove_job(job["id"]))["status"], "error")
        self.assertEqual(run(self.module.list_jobs())["content"], "No scheduled jobs.")
        self.assertIsNone(run(self.module.on_system_prompt()))

    def test_the_ai_can_give_a_job_active_hours(self):
        result = run(self.module.add_job("Check my inbox", title="Inbox", in_duration="2h", repeat=True,
                                         from_time="07:00", until_time="21:00", days="weekdays"))
        self.assertEqual(result["content"]["scheduled"]["schedule"], "every 2 hours from 07:00 to 21:00, weekdays")
        (job,) = self.manager.scheduler.jobs("alice")
        self.assertIsNone(job["chat_id"])
        # a new interval keeps the hours and days; a new end keeps the start
        run(self.module.update_job(job["id"], in_duration="3h"))
        run(self.module.update_job(job["id"], until_time="20:00"))
        stored = self.manager.scheduler.get("alice", job["id"])["when"]
        self.assertEqual((stored["seconds"], stored["window"], stored["days"]),
                         (3 * 3600, {"from": "07:00", "to": "20:00"}, sched.WEEKDAYS))
        # only the days
        run(self.module.update_job(job["id"], days="daily"))
        self.assertEqual(self.manager.scheduler.get("alice", job["id"])["when"]["days"], sched.EVERY_DAY)
        # 'off' runs it around the clock again
        result = run(self.module.update_job(job["id"], from_time="off"))
        self.assertEqual(result["content"]["updated"]["schedule"], "every 3 hours")
        self.assertNotIn("window", self.manager.scheduler.get("alice", job["id"])["when"])
        # and hours can be added to an interval job later
        result = run(self.module.update_job(job["id"], from_time="08:00", until_time="18:00"))
        self.assertEqual(result["content"]["updated"]["schedule"], "every 3 hours from 08:00 to 18:00")
        # not to a job at a time of day
        run(self.module.add_job("Brief", at_time="07:30", repeat=True))
        daily = [j for j in self.manager.scheduler.jobs("alice") if j["when"]["type"] == "daily"][0]
        refused = run(self.module.update_job(daily["id"], from_time="07:00", until_time="21:00"))
        self.assertEqual(refused["status"], "error")
        self.assertIn("in_duration", refused["content"])

    def test_the_ai_can_change_a_job(self):
        run(self.module.add_job("Check my inbox", title="Inbox", at_time="07:30", days="weekdays", repeat=True))
        (job,) = self.manager.scheduler.jobs("alice")
        # a new time keeps a weekday job on weekdays, and its own chat
        result = run(self.module.update_job(job["id"], at_time="08:00"))
        self.assertEqual(result["content"]["updated"]["schedule"], "weekdays at 08:00")
        stored = self.manager.scheduler.get("alice", job["id"])
        self.assertIsNone(stored["chat_id"])
        # only the days, or only the text and title
        run(self.module.update_job(job["id"], days="mon,wed"))
        stored = self.manager.scheduler.get("alice", job["id"])
        self.assertEqual((stored["when"]["time"], stored["when"]["days"]), ("08:00", [0, 2]))
        run(self.module.update_job(job["id"], action="Check my inbox and calendar", title="Morning"))
        stored = self.manager.scheduler.get("alice", job["id"])
        self.assertEqual((stored["text"], stored["title"], stored["when"]["time"]),
                         ("Check my inbox and calendar", "Morning", "08:00"))
        # nothing to change, or no such job
        self.assertEqual(run(self.module.update_job(job["id"]))["status"], "error")
        self.assertEqual(run(self.module.update_job("nope", title="x"))["status"], "error")
        # another user's job is no such job
        core.current_user.set("bob")
        self.assertEqual(run(self.module.update_job(job["id"], title="mine"))["status"], "error")
        core.current_user.set("alice")
        self.assertEqual(self.manager.scheduler.get("alice", job["id"])["title"], "Morning")

    def test_the_ai_can_make_a_one_off_repeat_unless_the_server_says_no(self):
        run(self.module.add_job("Stretch", kind="reminder", in_duration="20m"))
        (job,) = self.manager.scheduler.jobs("alice")
        self.assertEqual(job["chat_id"], "c1")
        self.module._settings["allow_recurring_jobs"] = False
        self.assertIn("turned off", run(self.module.update_job(job["id"], repeat=True, at_time="09:00"))["content"])
        self.module._settings["allow_recurring_jobs"] = True
        result = run(self.module.update_job(job["id"], repeat=True, at_time="09:00", days="weekdays"))
        self.assertEqual(result["content"]["updated"]["schedule"], "weekdays at 09:00")
        # it leaves the chat it was asked in for one of its own
        self.assertIsNone(self.manager.scheduler.get("alice", job["id"])["chat_id"])
        # and an interval job keeps its interval when only repeat changes
        run(self.module.add_job("Water", kind="reminder", in_duration="2h", repeat=True))
        water = next(j for j in self.manager.scheduler.jobs("alice") if j["text"] == "Water")
        run(self.module.update_job(water["id"], repeat=False))
        stored = self.manager.scheduler.get("alice", water["id"])
        self.assertEqual(stored["when"]["type"], "once")

    def test_a_modules_own_job_is_changed_in_its_module(self):
        job = self.manager.scheduler.add("alice", "handler", "", {"type": "once", "at": "2099-01-01T09:00:00+00:00"},
                                         handler="calendar")
        self.assertIn("calendar", run(self.module.update_job(job["id"], at_time="10:00"))["content"])

    def test_pause_all_pauses_repeating_jobs_and_resumes_only_those(self):
        engine = self.manager.scheduler
        daily = engine.add("alice", "task", "Inbox", {"type": "daily", "time": "07:30", "days": sched.EVERY_DAY})
        mine = engine.add("alice", "task", "News", {"type": "daily", "time": "09:00", "days": sched.EVERY_DAY})
        engine.pause("alice", mine["id"], True)
        once = engine.add("alice", "reminder", "Dentist", {"type": "once", "at": "2099-01-01T09:00:00+00:00"})
        theirs = engine.add("bob", "task", "Bob's", {"type": "daily", "time": "07:30", "days": sched.EVERY_DAY})
        self.assertEqual(run(self.module._route_paused_all()), {"paused_all": False})
        self.assertEqual(run(self.module._route_pause_all(body={"paused": True})), {"paused_all": True})
        self.assertTrue(engine.get("alice", daily["id"])["paused"])
        # one-off reminders still run; another user's jobs are theirs
        self.assertFalse(engine.get("alice", once["id"])["paused"])
        self.assertFalse(engine.get("bob", theirs["id"])["paused"])
        self.assertFalse(engine.paused_all("bob"))
        self.assertEqual(run(self.module._route_paused_all()), {"paused_all": True})
        # off: what it paused resumes; what the user had paused stays paused
        self.assertEqual(run(self.module._route_pause_all(body={"paused": False})), {"paused_all": False})
        self.assertFalse(engine.get("alice", daily["id"])["paused"])
        self.assertTrue(engine.get("alice", mine["id"])["paused"])
        self.assertFalse(engine.paused_all("alice"))

    def test_users_only_see_their_own_jobs(self):
        run(self.module.add_job("Call Sam", kind="reminder", in_duration="20m"))
        core.current_user.set("bob")
        self.assertEqual(run(self.module.list_jobs())["content"], "No scheduled jobs.")
        (job,) = self.manager.scheduler.jobs("alice")
        self.assertEqual(run(self.module.remove_job(job["id"]))["status"], "error")

    def test_welcome_text_follows_the_modules_that_are_on(self):
        self.manager.modules = {"scheduler": self.module}
        text = self.module._welcome_text()
        self.assertNotIn("check my email", text)
        self.assertNotIn("Keep your calendar", text)
        self.assertIn("Every weekday at 9:00", text)

        CONFIG["modules"]["settings"]["calendar"] = {"notification_window": 15}
        self.manager.modules.update({"mail": object(), "calendar": object()})
        text = self.module._welcome_text()
        self.assertIn("Every morning at 7:30, go through my email and today's calendar", text)
        self.assertIn("Every 3 hours from 8:00 to 20:00, check my email for anything new", text)
        self.assertIn("remind you 15 minutes before", text)
        self.assertIn("Connect your iCloud or Outlook calendar in the sidebar's Calendar tab", text)

        # once the user has connected iCloud, it says so instead of telling them how
        calendar = type("Calendar", (), {"_connected": lambda self: {"calendar_url": "x"}})()
        self.manager.modules["calendar"] = calendar
        text = self.module._welcome_text()
        self.assertIn("Your iCloud calendar is connected", text)
        self.assertNotIn("Calendar tab", text)

        # with repeating jobs off, it only offers one-offs
        self.module._settings["allow_recurring_jobs"] = False
        text = self.module._welcome_text()
        self.assertIn("Tomorrow at 7:30, go through my email", text)
        self.assertNotIn("Every", text)

    def test_welcome_text_points_to_one_check_ins_panel(self):
        """the welcome points to one Check-ins panel"""
        self.manager.modules = {"scheduler": self.module}
        text = self.module._welcome_text().lower()

        with self.subTest(phrase="everything ... on (my|its) own ... Check-ins"):
            self.assertRegex(text, r"(?s)everything.{0,100}on (my|its) own.{0,100}check-ins")
        for phrase in ("check-ins panel", "lists", "schedules", "welcome switch", "at the bottom"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)
        for stale in ("check-ins tab", "jobs tab"):
            with self.subTest(stale=stale):
                self.assertNotIn(stale, text)


# ---- the sidebar's Check-ins panel (/api/ext/scheduler/<path>) --------------------
class SchedulerPanelTests(unittest.TestCase):
    """the panel's routes go through the fork's engine for the logged-in user. An AI run is
    open in chat c1, to show the panel never sends a job's results to an open chat"""

    def setUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_sched_test_")
        CONFIG.clear()
        CONFIG["modules"] = {"settings": {"time": {"timezone": "Europe/London"}}}
        self.clock = Clock(at("2026-12-03T14:00:00"))  # a Thursday
        self.webui = FakeChannel("webui")
        self.manager = types.SimpleNamespace(channels={"webui": self.webui})
        self.engine = self.manager.scheduler = sched.Scheduler(self.manager, clock=self.clock)
        self.module = sched_module.Scheduler()
        self.module.manager = self.manager
        self.module.channel = self.webui
        core.current_user.set("alice")
        execution = types.SimpleNamespace(active=True, channel=self.webui, chat_id="c1")
        self._exec = core.current_execution.set(execution)

    def tearDown(self):
        core.current_execution.reset(self._exec)
        core.current_user.set(None)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _create(self, **body):
        return run(self.module._route_create(body=body))

    def _update(self, job, **changes):
        body = dict(job["form"], id=job["id"], title=job["title"], text=job["text"])
        body.update(changes)
        return run(self.module._route_update(body=body))

    def test_an_always_allow_is_shown_and_can_be_taken_back(self):
        job = self._create(kind="task", text="Check the feed", mode="clock", time="09:00", recurring=True,
                           days="")
        store = self.engine._store("alice")
        store[job["id"]]["standing"] = [{"tool": "http_get", "scope": "GET example.com",
                                         "label": "http_get (GET example.com)"}]
        store.save()
        listed, = run(self.module._route_list())
        self.assertEqual(listed["standing"], ["http_get (GET example.com)"])
        revoked = run(self.module._route_revoke_standing(body={"id": job["id"], "label": "http_get (GET example.com)"}))
        self.assertEqual(revoked["standing"], [])
        again = run(self.module._route_revoke_standing(body={"id": job["id"], "label": "http_get (GET example.com)"}))
        self.assertEqual(again["status"], "error")
        # another user's job: not found
        core.current_user.set("bob")
        other = run(self.module._route_revoke_standing(body={"id": job["id"], "label": "x"}))
        self.assertEqual(other["status"], "error")

    def test_one_off_at_a_date_and_time_gets_its_own_check_ins_chat(self):
        view = self._create(kind="reminder", text=" Call the dentist ", mode="clock", date="2026-12-04",
                            time="09:30")
        self.assertEqual((view["kind"], view["title"], view["text"]),
                         ("reminder", "Call the dentist", "Call the dentist"))
        self.assertEqual(view["form"], {"mode": "clock", "recurring": False, "duration": "", "time": "09:30",
                                        "date": "2026-12-04", "days": "", "window": False, "from": "",
                                        "until": ""})
        self.assertTrue(view["editable"])
        (job,) = self.engine.jobs("alice")
        self.assertIsNone(job["chat_id"])  # not c1
        self.assertEqual(job["channel"], "webui")
        self.assertEqual(job["next_run"], at("2026-12-04T09:30:00").isoformat())

    def test_one_off_at_a_time_without_a_date_is_the_next_time_the_clock_shows_it(self):
        view = self._create(kind="reminder", text="Stretch", mode="clock", time="09:00")
        self.assertEqual(view["next_run"], at("2026-12-04T09:00:00").isoformat())
        self.assertEqual(view["form"]["date"], "2026-12-04")

    def test_a_job_can_be_made_at_any_time_of_day(self):
        """it's 14:00: the panel's new-job form (the next whole hour, no date) and an
        earlier clock time both work; a date with a time already past is explained"""
        for time_text, expected in (("15:00", "2026-12-03T15:00:00"), ("09:00", "2026-12-04T09:00:00")):
            view = self._create(kind="reminder", text="Stretch", mode="clock", time=time_text, date="")
            self.assertNotEqual(view.get("status"), "error", view)
            self.assertEqual(view["next_run"], at(expected).isoformat())
        refused = self._create(kind="reminder", text="Stretch", mode="clock", time="09:00", date="2026-12-03")
        self.assertEqual(refused["status"], "error")
        self.assertIn("already passed", refused["content"])

    def _preview(self, **query):
        return run(self.module._route_preview(query={k: str(v) for k, v in query.items()}))

    def test_preview_shows_the_next_run_and_timezone_without_saving(self):
        # Thursday 14:00 in London: Mon+Wed+Fri at 07:30 next runs on Friday
        view = self._preview(mode="clock", recurring="true", time="07:30", days="mon,wed,fri")
        self.assertEqual(view, {"schedule": "Mon, Wed, Fri at 07:30", "next_run_text": "Fri 04 Dec, 07:30",
                                "timezone": "Europe/London"})
        self.assertEqual(self._preview(mode="relative", duration="2h")["next_run_text"], "Thu 03 Dec, 16:00")
        self.assertEqual(self._preview(mode="clock", time="15:00")["next_run_text"], "Thu 03 Dec, 15:00")
        self.assertEqual(self.engine.jobs("alice"), [], "a preview saves nothing")

    def test_preview_explains_a_schedule_it_cant_use(self):
        refused = self._preview(mode="clock", time="09:00", date="2026-12-03")
        self.assertEqual(refused["status"], "error")
        self.assertIn("already passed", refused["content"])
        self.assertEqual(self._preview(mode="clock", time="9.30")["status"], "error")
        self.assertEqual(self._preview(mode="clock", recurring="true", time="09:00", days="funday")["status"],
                         "error")
        self.module._settings["allow_recurring_jobs"] = False
        self.assertIn("turned off", self._preview(mode="clock", recurring="true", time="09:00")["content"])

    def test_preview_of_an_unchanged_schedule_shows_the_jobs_own_timing(self):
        # an hourly job made at 14:00, previewed at 14:40: it keeps its 15:00 run
        job = self._create(kind="reminder", text="Stretch", mode="relative", duration="1h", recurring=True)
        self.clock.now = at("2026-12-03T14:40:00")
        same = self._preview(id=job["id"], mode="relative", duration="1h", recurring="true")
        self.assertEqual(same["next_run_text"], "Thu 03 Dec, 15:00")
        changed = self._preview(id=job["id"], mode="relative", duration="2h", recurring="true")
        self.assertEqual(changed["next_run_text"], "Thu 03 Dec, 16:40")

    def test_a_job_with_active_hours(self):
        """fork: one job for 'every 2 hours from 07:00 to 21:00', quiet the rest of the day"""
        # Thursday 14:00 in London
        preview = self._preview(mode="relative", recurring="true", duration="2h", window="true", **{"from": "07:00"},
                                until="21:00", days="weekdays")
        self.assertEqual(preview["schedule"], "every 2 hours from 07:00 to 21:00, weekdays")
        self.assertEqual(preview["next_run_text"], "Thu 03 Dec, 15:00")
        self.assertEqual(preview["times"], ["07:00", "09:00", "11:00", "13:00", "15:00", "17:00", "19:00", "21:00"])
        self.assertNotIn("times", self._preview(mode="relative", recurring="true", duration="2h"))
        missing = self._preview(mode="relative", recurring="true", duration="2h", window="true", until="21:00")
        self.assertIn("hours it runs between", missing["content"])

        job = self._create(kind="task", text="Check my inbox", mode="relative", recurring=True, duration="2h",
                           window=True, until="21:00", days="weekdays", **{"from": "07:00"})
        self.assertEqual(job["form"], {"mode": "relative", "recurring": True, "duration": "2h", "time": "",
                                       "date": "", "days": "weekdays", "window": True, "from": "07:00",
                                       "until": "21:00"})
        self.assertEqual(job["next_run"], at("2026-12-03T15:00:00").isoformat())
        # saving the same form keeps the job's timing; new hours change it
        self.clock.now = at("2026-12-03T15:30:00")
        same = self._update(job, title="Inbox")
        self.assertEqual(same["next_run"], at("2026-12-03T15:00:00").isoformat())
        later = self._update(job, until="16:00")
        self.assertEqual(later["schedule"], "every 2 hours from 07:00 to 16:00, weekdays")
        self.assertEqual(later["next_run"], at("2026-12-04T07:00:00").isoformat())
        # switched off: around the clock again (a one-off ignores the switch)
        plain = self._update(later, window=False)
        self.assertEqual(plain["schedule"], "every 2 hours")
        once = self._create(kind="reminder", text="x", mode="relative", duration="2h", window=True,
                            **{"from": "07:00", "until": "21:00"})
        self.assertEqual(once["schedule"][:5], "once,")

    def test_starters_follow_the_modules_that_are_on(self):
        self.manager.modules = {"scheduler": self.module}
        answer = run(self.module._route_starters())
        self.assertTrue(answer["recurring_allowed"])
        labels = [s["label"] for s in answer["starters"]]
        self.assertEqual(labels, ["Call the dentist", "Stand-up", "Plan next week"])
        plan = answer["starters"][-1]
        self.assertEqual((plan["kind"], plan["recurring"], plan["time"], plan["days"], plan["text"]),
                         ("task", True, "17:00", "fri", "Help me plan next week."))

        self.manager.modules.update({"mail": object(), "calendar": object(), "web_search": object()})
        labels = [s["label"] for s in run(self.module._route_starters())["starters"]]
        self.assertEqual(labels, ["Call the dentist", "Stand-up", "Morning brief", "Inbox watch", "Weekly news"])
        by_label = {s["label"]: s for s in run(self.module._route_starters())["starters"]}
        brief, watch = by_label["Morning brief"], by_label["Inbox watch"]
        self.assertEqual((brief["time"], brief["days"], brief["recurring"]), ("07:30", "", True))
        self.assertEqual(brief["text"], "Go through my email and today's calendar, and tell me what needs me today.")
        # every 3 hours in the day, quiet unless something needs the user
        self.assertEqual((watch["mode"], watch["duration"], watch["recurring"]), ("relative", "3h", True))
        self.assertEqual((watch["window"], watch["from"], watch["until"]), (True, "08:00", "20:00"))
        self.assertIn("only tell me if something does", watch["text"])
        # a brief from what this server can read
        self.manager.modules.pop("mail")
        by_label = {s["label"]: s for s in run(self.module._route_starters())["starters"]}
        self.assertEqual(by_label["Morning brief"]["text"], "Tell me what my day looks like and what needs me today.")
        self.assertNotIn("Inbox watch", by_label)
        self.manager.modules["mail"] = object()
        # every starter is a form the create route takes
        for starter in run(self.module._route_starters())["starters"]:
            view = self._create(**starter)
            self.assertNotEqual(view.get("status"), "error", (starter, view))

    def test_one_off_starters_get_the_day_their_words_mean(self):
        # repeating jobs off: "Tomorrow at 7:30", "On Monday at 9" (it's Thursday 3 Dec)
        self.manager.modules = {"scheduler": self.module, "mail": object(), "web_search": object()}
        self.module._settings["allow_recurring_jobs"] = False
        answer = run(self.module._route_starters())
        self.assertFalse(answer["recurring_allowed"])
        by_label = {s["label"]: s for s in answer["starters"]}
        self.assertNotIn("Stand-up", by_label)
        self.assertFalse(any(s["recurring"] for s in answer["starters"]))
        self.assertEqual(by_label["Morning brief"]["date"], "2026-12-04")
        # an inbox watch only makes sense repeating
        self.assertNotIn("Inbox watch", by_label)
        self.assertEqual(by_label["Weekly news"]["date"], "2026-12-07")
        self.assertEqual(by_label["Call the dentist"]["date"], "")

    def test_recent_lists_the_users_runs_and_which_chats_are_gone(self):
        class Chats:
            def _find_index(self, chat_id):
                return 0 if chat_id == "chat-kept" else None

        async def user_context(owner):
            self.assertEqual(owner, "alice")
            return types.SimpleNamespace(chat=Chats())

        self.webui._get_user_context = user_context

        async def run_each():
            for chat_id in ("chat-kept", "chat-gone", None):
                job = self.engine.add("alice", "reminder", f"For {chat_id}",
                                      {"type": "once", "at": at("2026-12-03T15:00:00").isoformat()}, chat_id=chat_id)
                self.engine.run_now("alice", job["id"])
                await self._drain()
        run(run_each())
        runs = run(self.module._route_runs())
        self.assertEqual([(r["title"], r["chat_exists"]) for r in runs],
                         [("For None", False), ("For chat-gone", False), ("For chat-kept", True)])
        self.assertEqual(runs[0]["time_text"], "14:00")
        # bob sees none of them
        core.current_user.set("bob")
        self.assertEqual(run(self.module._route_runs()), [])

    async def _drain(self):
        while self.engine._tasks:
            await asyncio.gather(*list(self.engine._tasks))

    def test_a_new_job_has_no_chat_until_it_runs(self):
        view = self._create(kind="task", text="Check my inbox", mode="clock", time="15:00", recurring=True)
        self.assertIsNone(view["chat_id"])
        self.assertIsNone(view["last_status"])
        self.assertEqual(self.webui.tasks, [])

    def test_one_off_in_a_while(self):
        view = self._create(kind="task", text="Summarise the news", mode="relative", duration="1h 30m")
        self.assertEqual(view["next_run"], at("2026-12-03T15:30:00").isoformat())
        # a one-off edits as a date and time (the duration is gone once it's set)
        self.assertEqual(view["form"], {"mode": "clock", "recurring": False, "duration": "", "time": "15:30",
                                        "date": "2026-12-03", "days": "", "window": False, "from": "",
                                        "until": ""})

    def test_repeating_jobs(self):
        daily = self._create(kind="task", title="Inbox", text="Check my inbox", mode="clock", time="07:30",
                             days="weekdays", recurring=True)
        self.assertEqual((daily["title"], daily["schedule"]), ("Inbox", "weekdays at 07:30"))
        self.assertEqual(daily["form"], {"mode": "clock", "recurring": True, "duration": "", "time": "07:30",
                                         "date": "", "days": "weekdays", "window": False, "from": "",
                                         "until": ""})
        some = self._create(kind="reminder", text="Bins", mode="clock", time="19:00", days="mon,thu",
                            recurring=True)
        self.assertEqual(some["form"]["days"], "mon,thu")
        every = self._create(kind="reminder", text="Drink water", mode="relative", duration="2h 30m",
                             recurring=True)
        self.assertEqual((every["schedule"], every["form"]["duration"]), ("every 150 minutes", "2h 30m"))
        self.assertEqual(every["form"]["mode"], "relative")
        self.assertTrue(all(job["chat_id"] is None for job in self.engine.jobs("alice")))

    def test_create_explains_what_is_wrong(self):
        bad = [
            {"kind": "reminder", "text": "  ", "mode": "relative", "duration": "1h"},
            {"kind": "email", "text": "x", "mode": "relative", "duration": "1h"},
            {"kind": "reminder", "text": "x", "mode": "relative", "duration": ""},
            {"kind": "reminder", "text": "x", "mode": "clock", "time": ""},
            {"kind": "reminder", "text": "x", "mode": "clock", "time": "25:00"},
            {"kind": "reminder", "text": "x", "mode": "clock", "time": "09:00", "date": "2026-12-01"},
            {"kind": "reminder", "text": "x", "mode": "clock", "time": "09:00", "date": "soon"},
            {"kind": "reminder", "text": "x", "mode": "clock", "time": "09:00", "days": "someday",
             "recurring": True},
            {"kind": "reminder", "text": "x", "mode": "sometime"},
        ]
        for body in bad:
            reply = self._create(**body)
            self.assertTrue(_failed(reply), body)
            self.assertIsInstance(reply["content"], str)
        self.assertEqual(self.engine.jobs("alice"), [])

    def test_create_respects_the_admin_settings(self):
        self.module._settings["allow_recurring_jobs"] = False
        reply = self._create(kind="reminder", text="x", mode="relative", duration="1h", recurring=True)
        self.assertIn("turned off", reply["content"])
        self.module._settings["max_jobs_per_user"] = 1
        self.assertFalse(_failed(self._create(kind="reminder", text="x", mode="relative", duration="1h")))
        self.assertIn("most allowed", self._create(kind="reminder", text="y", mode="relative",
                                                   duration="1h")["content"])

    def test_list_is_the_users_own_jobs_with_calendar_reminders_not_editable(self):
        self._create(kind="reminder", text="Mine", mode="relative", duration="1h")
        self.engine.add("alice", "handler", "", {"type": "once", "at": at("2026-12-05T10:00:00").isoformat()},
                        title="Calendar: Dentist", handler="calendar")
        listed = run(self.module._route_list())
        self.assertEqual([(j["title"], j["editable"]) for j in listed], [("Mine", True), ("Calendar: Dentist",
                                                                                          False)])
        core.current_user.set("bob")
        self.assertEqual(run(self.module._route_list()), [])

    def test_editing_the_text_keeps_the_schedule(self):
        every = self._create(kind="reminder", text="Drink water", mode="relative", duration="1h", recurring=True)
        before = self.engine.get("alice", every["id"])
        self.clock.advance(minutes=20)
        view = self._update(every, text="Drink a glass of water", title="Water")
        after = self.engine.get("alice", every["id"])
        self.assertEqual((view["text"], view["title"]), ("Drink a glass of water", "Water"))
        # an "every hour" job made again from the form would restart its hour from now
        self.assertEqual((after["when"], after["next_run"]), (before["when"], before["next_run"]))

    def test_an_empty_title_falls_back_to_the_text(self):
        job = self._create(kind="reminder", text="Call Sam", mode="relative", duration="1h")
        self.assertEqual(self._update(job, title=" ", text="Call Sam back")["title"], "Call Sam back")

    def test_editing_the_time(self):
        job = self._create(kind="reminder", text="Call Sam", mode="clock", date="2026-12-04", time="09:30")
        view = self._update(job, time="11:00", date="2026-12-05")
        self.assertEqual(view["next_run"], at("2026-12-05T11:00:00").isoformat())
        daily = self._create(kind="task", text="News", mode="clock", time="07:30", recurring=True)
        view = self._update(daily, days="weekends")
        self.assertEqual(view["schedule"], "weekends at 07:30")
        self.assertEqual(view["next_run"], at("2026-12-05T07:30:00").isoformat())

    def test_a_one_off_made_repeating_moves_to_its_own_check_ins_chat(self):
        # asked for in chat c1 through the AI's tool: the one-off answers there
        run(self.module.add_job("Water the plants", kind="reminder", at_time="18:00"))
        (job,) = run(self.module._route_list())
        self.assertEqual(job["chat_id"], "c1")
        view = self._update(job, recurring=True, days="")
        self.assertEqual(view["schedule"], "every day at 18:00")
        self.assertIsNone(view["chat_id"])

        # and back: the repeating job's own chat stays its chat
        self.engine.set_chat("alice", job["id"], "checkins-chat")
        (job,) = run(self.module._route_list())
        view = self._update(job, recurring=False, date="2026-12-04")
        self.assertEqual(view["chat_id"], "checkins-chat")

    def test_repeating_is_refused_when_turned_off_unless_the_job_already_repeats(self):
        once = self._create(kind="reminder", text="Once", mode="relative", duration="1h")
        again = self._create(kind="reminder", text="Again", mode="relative", duration="1h", recurring=True)
        self.module._settings["allow_recurring_jobs"] = False
        self.assertIn("turned off", self._update(once, recurring=True, mode="clock", time="09:00")["content"])
        self.assertFalse(_failed(self._update(again, text="Again and again")))

    def test_an_unchanged_one_off_whose_time_passed_while_paused_can_still_be_renamed(self):
        job = self._create(kind="reminder", text="Call Sam", mode="clock", date="2026-12-03", time="15:00")
        run(self.module._route_pause(body={"id": job["id"], "paused": True}))
        self.clock.advance(hours=3)
        self.assertFalse(_failed(self._update(job, title="Sam")))

    def test_update_refuses_calendar_reminders_and_other_peoples_jobs(self):
        handler = self.engine.add("alice", "handler", "", {"type": "once",
                                                           "at": at("2026-12-05T10:00:00").isoformat()},
                                  title="Calendar: Dentist", handler="calendar")
        (view,) = run(self.module._route_list())
        reply = self._update(view, text="changed", mode="clock", time="10:00", date="2026-12-05")
        self.assertIn("Calendar", reply["content"])
        self.assertEqual(self.engine.get("alice", handler["id"])["text"], "")

        mine = self._create(kind="reminder", text="Mine", mode="relative", duration="1h")
        core.current_user.set("bob")
        self.assertTrue(_failed(self._update(mine, text="Bob's now")))
        self.assertTrue(_failed(run(self.module._route_update(body={"text": "x"}))))
        core.current_user.set("alice")
        self.assertEqual(self.engine.get("alice", mine["id"])["text"], "Mine")

    def test_pause_resume_run_and_delete(self):
        async def go():
            job = await self.module._route_create(body={"kind": "reminder", "text": "Stretch", "mode": "relative",
                                                        "duration": "1h", "recurring": True})
            paused = await self.module._route_pause(body={"id": job["id"], "paused": True})
            self.assertTrue(paused["paused"])
            self.assertFalse((await self.module._route_pause(body={"id": job["id"], "paused": False}))["paused"])
            self.assertFalse(_failed(await self.module._route_run(body={"id": job["id"]})))
            while self.engine._tasks:
                await asyncio.gather(*list(self.engine._tasks))
            self.assertEqual(self.webui.messages, [("alice", "Stretch", "Reminder: Stretch")])

            core.current_user.set("bob")
            for route in (self.module._route_pause, self.module._route_run, self.module._route_delete):
                self.assertTrue(_failed(await route(body={"id": job["id"]})), route.__name__)
            core.current_user.set("alice")
            self.assertFalse(_failed(await self.module._route_delete(body={"id": job["id"]})))
            self.assertEqual(self.engine.jobs("alice"), [])
            self.assertTrue(_failed(await self.module._route_delete(body={"id": job["id"]})))
        run(go())

    def test_calendar_reminders_can_be_paused_and_deleted(self):
        handler = self.engine.add("alice", "handler", "", {"type": "once",
                                                           "at": at("2026-12-05T10:00:00").isoformat()},
                                  title="Calendar: Dentist", handler="calendar")
        self.assertTrue(run(self.module._route_pause(body={"id": handler["id"], "paused": True}))["paused"])
        self.assertFalse(_failed(run(self.module._route_delete(body={"id": handler["id"]}))))

    def test_routes_are_open_to_every_user_and_not_tools(self):
        expected = {"_route_list": ("list", "GET"), "_route_create": ("create", "POST"),
                    "_route_update": ("update", "POST"), "_route_delete": ("delete", "POST"),
                    "_route_pause": ("pause", "POST"), "_route_run": ("run", "POST")}
        for name, (path, method) in expected.items():
            fn = getattr(sched_module.Scheduler, name)
            self.assertEqual(fn._ui_route, {"path": path, "method": method, "admin_only": False})
            self.assertFalse(getattr(fn, "_is_tool", False))


# ---- calendar reminders ---------------------------------------------------------
class CalendarReminderTests(unittest.TestCase):
    """calendar events remind through one-off 'calendar' handler jobs"""

    def setUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_sched_test_")
        CONFIG.clear()
        # new york, so the event's wall-clock time and utc differ
        CONFIG["modules"] = {"settings": {"time": {"timezone": "America/New_York"}}}
        LOGS.clear()
        self.clock = Clock(at("2026-12-03T14:00:00"))  # 09:00 in new york
        self._utcnow = sched.utcnow
        sched.utcnow = self.clock
        self.webui = FakeChannel("webui")
        self.manager = types.SimpleNamespace(channels={"webui": self.webui})
        self.manager.scheduler = sched.Scheduler(self.manager, clock=self.clock)
        core.current_user.set("alice")
        self.calendar = self._calendar()
        run(self.calendar.on_ready())
        execution = types.SimpleNamespace(active=True, channel=self.webui, chat_id="c1")
        self._exec = core.current_execution.set(execution)

    def tearDown(self):
        sched.utcnow = self._utcnow
        core.current_execution.reset(self._exec)
        core.current_user.set(None)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _calendar(self):
        calendar = calendar_module.Calendar()
        calendar.manager = self.manager
        calendar.channel = self.webui
        calendar._settings = {"notifications": True, "notification_window": 30,
                              "notification_channel": "webui"}
        return calendar

    async def _tick(self):
        engine = self.manager.scheduler
        engine.check_due()
        while engine._tasks:
            await asyncio.gather(*list(engine._tasks))

    def _jobs(self):
        return self.manager.scheduler.jobs("alice")

    def test_an_event_reminds_its_window_before_in_the_chat_it_was_made_in(self):
        async def go():
            await self.calendar.add_event("Dentist", 2026, 12, 3, 15, 0)
            (job,) = self._jobs()
            # 15:00 new york is 20:00 utc; 30 minutes before
            self.assertEqual(job["next_run"], at("2026-12-03T19:30:00").isoformat())
            self.assertEqual((job["kind"], job["handler"], job["chat_id"]), ("handler", "calendar", "c1"))
            self.assertEqual(self.calendar.events[0]["reminder_job"], job["id"])

            self.clock.advance(hours=5, minutes=30)
            await self._tick()
            self.assertEqual(len(self.webui.messages), 1)
            self.assertIn("Dentist is starting in 30 minutes", self.webui.messages[0][2])
            self.assertFalse(self.calendar.events[0]["notify"])
            self.assertEqual(self._jobs(), [])
        run(go())

    def test_editing_an_event_moves_its_reminder_instead_of_adding_one(self):
        async def go():
            await self.calendar.add_event("Dentist", 2026, 12, 3, 15, 0)
            event_id = self.calendar.events[0]["id"]
            await self.calendar.edit_event(event_id, hour=0, day=4)
            (job,) = self._jobs()
            # midnight is a real hour: 00:00 on the 4th new york = 05:00 utc
            self.assertEqual(job["next_run"], at("2026-12-04T04:30:00").isoformat())
            self.assertEqual(job["chat_id"], "c1")
            await self.calendar.edit_event(event_id, should_notify=False)
            self.assertEqual(self._jobs(), [])
            self.assertNotIn("reminder_job", self.calendar.events[0])
        run(go())

    def test_deleting_an_event_removes_its_reminder(self):
        async def go():
            await self.calendar.add_event("Dentist", 2026, 12, 3, 15, 0)
            await self.calendar.delete_event(self.calendar.events[0]["id"])
            self.assertEqual(self._jobs(), [])
        run(go())

    def test_an_event_added_inside_its_window_reminds_straight_away(self):
        async def go():
            await self.calendar.add_event("Standup", 2026, 12, 3, 9, 10)
            self.clock.advance(seconds=1)
            await self._tick()
            self.assertIn("Standup is starting in 9 minutes", self.webui.messages[0][2])
        run(go())

    def test_a_reminder_for_an_event_already_over_stays_quiet(self):
        async def go():
            await self.calendar.add_event("Dentist", 2026, 12, 3, 15, 0)
            # the server was off from before the reminder until well after the event
            self.clock.advance(hours=8)
            await self._tick()
            self.assertEqual(self.webui.messages, [])
            self.assertFalse(self.calendar.events[0]["notify"])
            self.assertTrue(self.manager.scheduler.jobs("alice") == [])
        run(go())

    def test_startup_gives_old_events_reminders_but_not_past_or_deleted_ones(self):
        path = os.path.join(DATA_DIR["path"], "alice")
        os.makedirs(path, exist_ok=True)
        events = [
            {"id": "old", "user": "alice", "title": "Lunch", "date": "2026-12-03T12:00:00", "notify": True},
            {"id": "past", "user": "alice", "title": "Gone", "date": "2026-12-01T12:00:00", "notify": True},
            {"id": "deleted", "user": "alice", "title": "Muted", "date": "2026-12-03T13:00:00", "notify": True,
             "reminder_job": "removed-in-settings"},
        ]
        with open(os.path.join(path, "calendar.json"), "w", encoding="utf-8") as f:
            json.dump(events, f)
        calendar = self._calendar()
        run(calendar.on_ready())
        (job,) = self._jobs()
        self.assertEqual(job["data"], {"event_id": "old"})
        by_id = {e["id"]: e for e in calendar._owner_storage("alice")}
        self.assertFalse(by_id["past"]["notify"])
        self.assertFalse(by_id["deleted"]["notify"])
        # a second start doesn't add another
        run(self._calendar().on_ready())
        self.assertEqual(len(self._jobs()), 1)

    def test_calendar_jobs_stay_out_of_the_schedulers_prompt(self):
        async def go():
            await self.calendar.add_event("Dentist", 2026, 12, 3, 15, 0)
            module = sched_module.Scheduler()
            module.manager = self.manager
            module._settings = {}
            self.assertIsNone(await module.on_system_prompt())
        run(go())


# ---- reminders in the user's iCloud calendar ------------------------------------
PROPFIND_REPLY = """<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:response><d:href>{href}</d:href><d:propstat><d:prop>{props}</d:prop>
<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>"""

HOME_REPLY = """<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:response><d:href>/1234/calendars/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype>
</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
<d:response><d:href>/1234/calendars/home/</d:href><d:propstat><d:prop><d:displayname>Home</d:displayname>
<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>
<c:supported-calendar-component-set><c:comp name="VEVENT"/></c:supported-calendar-component-set>
</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
<d:response><d:href>/1234/calendars/tasks/</d:href><d:propstat><d:prop><d:displayname>Tasks</d:displayname>
<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>
<c:supported-calendar-component-set><c:comp name="VTODO"/></c:supported-calendar-component-set>
</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
<d:response><d:href>/1234/calendars/work/</d:href><d:propstat><d:prop><d:displayname>Work</d:displayname>
<d:resourcetype><d:collection/><c:calendar/></d:resourcetype></d:prop>
<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>"""


class FakeICloud:
    """iCloud's CalDAV server, as CalDavClient's `send`: redirects the principal to a
    numbered server the way iCloud does, and keeps the events it's sent"""
    SHARD = "https://p42-caldav.icloud.com"

    def __init__(self):
        self.requests = []   # (method, url, body)
        self.events = {}     # url -> ics
        self.reject = False
        self.redirect_to = None
        self.unreadable = set()  # calendar urls whose events can't be listed

    def report(self, url):
        """a calendar-query REPORT: every event in the calendar (the time range is ignored, and
        repeating events are sent as their rule, like a server that doesn't expand them)"""
        if url in self.unreadable:
            return 500, {}, b""
        responses = "".join(
            f"<d:response><d:href>{urllib.parse.urlsplit(event).path}</d:href><d:propstat><d:prop>"
            f"<d:getetag>\"1\"</d:getetag><c:calendar-data>{xml_escape(ics)}</c:calendar-data>"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
            for event, ics in self.events.items() if event.startswith(url))
        return 207, {}, ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
                         f'xmlns:c="urn:ietf:params:xml:ns:caldav">{responses}</d:multistatus>').encode()

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, body))
        if self.reject:
            return 401, {}, b""
        if self.redirect_to:
            return 302, {"Location": self.redirect_to}, b""
        if method == "PROPFIND" and url == "https://caldav.icloud.com/":
            props = "<d:current-user-principal><d:href>/1234/principal/</d:href></d:current-user-principal>"
            return 207, {}, PROPFIND_REPLY.format(href="/", props=props).encode()
        if method == "PROPFIND" and url == "https://caldav.icloud.com/1234/principal/":
            return 301, {"Location": self.SHARD + "/1234/principal/"}, b""
        if method == "PROPFIND" and url == self.SHARD + "/1234/principal/":
            props = (f"<c:calendar-home-set><d:href>{self.SHARD}:443/1234/calendars/</d:href>"
                     "</c:calendar-home-set>")
            return 207, {}, PROPFIND_REPLY.format(href="/1234/principal/", props=props).encode()
        if method == "PROPFIND" and url == self.SHARD + ":443/1234/calendars/":
            return 207, {}, HOME_REPLY.encode()
        if method == "PUT":
            created = url not in self.events
            self.events[url] = body.decode()
            return (201 if created else 204), {}, b""
        if method == "DELETE":
            return (204 if self.events.pop(url, None) else 404), {}, b""
        if method == "REPORT":
            return self.report(url)
        return 404, {}, b""

    def calls(self, method):
        return [r for r in self.requests if r[0] == method]


class CalendarICloudTests(unittest.TestCase):
    """reminders the AI makes go in the user's connected iCloud calendar, with an alert there
    and no reminder from the server"""

    def setUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_icloud_test_")
        CONFIG.clear()
        CONFIG["modules"] = {"settings": {"time": {"timezone": "America/New_York"}}}
        self.clock = Clock(at("2026-12-03T13:00:00"))  # 08:00 in new york
        self._utcnow = sched.utcnow
        sched.utcnow = self.clock
        self.webui = FakeChannel("webui")
        self.manager = types.SimpleNamespace(channels={"webui": self.webui})
        self.manager.scheduler = sched.Scheduler(self.manager, clock=self.clock)
        core.current_user.set("alice")
        self.icloud = FakeICloud()
        self.calendar = calendar_module.Calendar()
        self.calendar.manager = self.manager
        self.calendar.channel = self.webui
        self.calendar._settings = {"notifications": True, "notification_window": 30, "notification_channel": "webui"}
        run(self.calendar.on_ready())
        self.calendar._caldav_send = self.icloud

    def tearDown(self):
        sched.utcnow = self._utcnow
        core.current_user.set(None)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _connect(self):
        return run(self.calendar._panel_connect(" alice@icloud.com ", "abcd-efgh-ijkl-mnop"))

    def _ok(self, reply):
        self.assertEqual(reply["status"], "success", reply["content"])
        return reply["content"]

    def _put(self):
        puts = self.icloud.calls("PUT")
        self.assertEqual(len(puts), 1)
        return puts[0][1], puts[0][2].decode()

    def test_connecting_lists_the_event_calendars_and_keeps_the_password_out_of_the_view(self):
        view = self._connect()["account"]
        self.assertEqual([c["name"] for c in view["calendars"]], ["Home", "Work"])  # not the tasks-only one
        self.assertEqual(view["calendar_name"], "Home")
        self.assertEqual(view["calendar_id"], FakeICloud.SHARD + ":443/1234/calendars/home/")
        self.assertNotIn("password", json.dumps(view))
        with open(os.path.join(DATA_DIR["path"], "alice", "calendar_accounts.json"), encoding="utf-8") as f:
            stored = json.load(f)["icloud"]
        self.assertEqual((stored["username"], stored["password"]), ("alice@icloud.com", "abcd-efgh-ijkl-mnop"))

        view = run(self.calendar._panel_choose_calendar(FakeICloud.SHARD + ":443/1234/calendars/work/"))["account"]
        self.assertEqual(view["calendar_name"], "Work")
        with self.assertRaises(calendar_module.CalendarError):
            run(self.calendar._panel_choose_calendar("https://p42-caldav.icloud.com/someone-else/"))
        self.assertIsNone(run(self.calendar._panel_disconnect())["account"])

    def test_a_wrong_password_saves_nothing(self):
        self.icloud.reject = True
        with self.assertRaises(calendar_module.CalendarError) as caught:
            self._connect()
        self.assertIn("didn't accept", str(caught.exception))
        self.assertIsNone(run(self.calendar._panel_account())["account"])

    def test_the_password_never_leaves_icloud(self):
        self.icloud.redirect_to = "https://evil.example.com/"
        with self.assertRaises(calendar_module.CalendarError):
            self._connect()
        self.assertTrue(all(calendar_module._icloud_url(url) for _, url, _ in self.icloud.requests))
        self.assertFalse(calendar_module._icloud_url("http://caldav.icloud.com/"))
        self.assertFalse(calendar_module._icloud_url("https://icloud.com.evil.example/"))

    def test_a_reminder_for_a_day_is_all_day_with_a_9am_alert(self):
        self._connect()
        self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))
        url, ics = self._put()
        self.assertTrue(url.startswith(FakeICloud.SHARD + ":443/1234/calendars/home/") and url.endswith(".ics"))
        self.assertIn("DTSTART;VALUE=DATE:20261205\r\n", ics)
        self.assertIn("DTEND;VALUE=DATE:20261206\r\n", ics)
        self.assertIn("TRIGGER:PT9H\r\n", ics)
        self.assertIn("SUMMARY:Renew passport\r\n", ics)
        event = self.calendar.events[0]
        self.assertEqual((event["date"], event["all_day"], event["notify"]), ("2026-12-05T00:00:00", True, False))
        self.assertEqual(event["remote"]["url"], url)
        # the phone reminds them: no reminder from the server as well
        self.assertEqual(self.manager.scheduler.jobs("alice"), [])

    def test_no_date_means_today_before_9am_and_tomorrow_after(self):
        self._connect()
        self._ok(run(self.calendar.add_reminder("Call the bank")))
        self.assertIn("DTSTART;VALUE=DATE:20261203\r\n", self._put()[1])
        self.clock.advance(hours=2)  # 10:00 in new york
        self.icloud.requests.clear()
        self._ok(run(self.calendar.add_reminder("Call the bank")))
        self.assertIn("DTSTART;VALUE=DATE:20261204\r\n", self._put()[1])

    def test_a_reminder_with_a_time_is_a_timed_event_alerting_as_it_starts(self):
        self._connect()
        self._ok(run(self.calendar.add_reminder("Call mom", date="2026-12-03", time="15:00")))
        ics = self._put()[1]
        # 15:00 in new york
        self.assertIn("DTSTART:20261203T200000Z\r\n", ics)
        self.assertIn("DTEND:20261203T203000Z\r\n", ics)
        self.assertIn("TRIGGER:PT0S\r\n", ics)
        self.assertFalse(self.calendar.events[0]["all_day"])
        self.assertEqual(self.manager.scheduler.jobs("alice"), [])

    def test_an_event_goes_in_the_connected_calendar_not_the_local_one(self):
        # the AI picked calendar_add_event for "add an event" and the event never reached iCloud
        self._connect()
        content = self._ok(run(self.calendar.add_event("Dinner with Sam", 2026, 12, 3, 19, 30)))
        self.assertIn("iCloud calendar \"Home\"", content)
        ics = self._put()[1]
        # 19:30 in new york
        self.assertIn("DTSTART:20261204T003000Z\r\n", ics)
        self.assertIn("TRIGGER:PT0S\r\n", ics)
        self.assertIn("SUMMARY:Dinner with Sam\r\n", ics)
        event = self.calendar.events[0]
        self.assertEqual((event["all_day"], event["notify"]), (False, False))
        self.assertEqual(event["remote"]["provider"], "icloud")
        # the phone alerts: no server reminder as well
        self.assertEqual(self.manager.scheduler.jobs("alice"), [])
        self.assertIn("Events you add go in that calendar", run(self.calendar.on_system_prompt()))

    def test_an_event_in_the_past_or_on_no_real_day_is_refused(self):
        self._connect()
        for args in ((2026, 12, 3, 7, 0), (2026, 2, 30, 10, 0)):
            reply = run(self.calendar.add_event("Too late", *args))
            self.assertEqual(reply["status"], "error", args)
        self.assertEqual(self.icloud.calls("PUT"), [])
        self.assertEqual(list(self.calendar.events), [])

    def test_bad_or_past_times_are_refused(self):
        self._connect()
        for date, time in (("2026-12-03", "07:00"), ("2026-12-02", ""), ("", "25:00"), ("12/05/2026", "")):
            reply = run(self.calendar.add_reminder("Too late", date=date, time=time))
            self.assertEqual(reply["status"], "error", (date, time))
        # today without a time, once its 9:00 alert has passed
        self.clock.advance(hours=2)
        reply = run(self.calendar.add_reminder("Too late", date="2026-12-03"))
        self.assertEqual(reply["status"], "error")
        self.assertIn("already passed today", reply["content"])
        self.assertEqual(self.icloud.calls("PUT"), [])

    def test_without_a_connected_calendar_the_ai_is_told_to_use_a_scheduled_reminder(self):
        reply = run(self.calendar.add_reminder("Renew passport", date="2026-12-05"))
        self.assertEqual(reply["status"], "error")
        self.assertIn("Calendar tab", reply["content"])
        self.assertIn("scheduled reminder", reply["content"])
        self.assertEqual(self.icloud.requests, [])
        self.assertIsNone(run(self.calendar.on_system_prompt()))

    def test_the_system_prompt_points_reminders_at_the_calendar(self):
        self._connect()
        self.assertIn("calendar_add_reminder", run(self.calendar.on_system_prompt()))
        self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))
        self.assertIn("2026-12-05 (all day): Renew passport [in their iCloud calendar \"Home\"]",
                      run(self.calendar.on_system_prompt()))

    def test_editing_and_deleting_change_the_icloud_event(self):
        self._connect()
        self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))
        url, _ = self._put()
        event_id = self.calendar.events[0]["id"]

        # giving it a time makes it a timed reminder, at the same address in iCloud
        self._ok(run(self.calendar.edit_event(event_id, day=6, hour=10, minute=30, should_notify=True)))
        self.assertIn("DTSTART:20261206T153000Z\r\n", self.icloud.events[url])
        self.assertFalse(self.calendar.events[0]["all_day"])
        self.assertFalse(self.calendar.events[0]["notify"])
        self.assertEqual(self.manager.scheduler.jobs("alice"), [])

        self._ok(run(self.calendar.delete_event(event_id)))
        self.assertEqual(self.icloud.calls("DELETE")[0][1], url)
        self.assertEqual((self.icloud.events, list(self.calendar.events)), ({}, []))

    def test_titles_are_escaped_and_long_lines_folded(self):
        title = "Buy milk, eggs; and bread\\ " + "é" * 60
        ics = calendar_module.reminder_ics("UID1", title, datetime.date(2026, 12, 5), now=at("2026-12-03T13:00:00"))
        self.assertIn("SUMMARY:Buy milk\\, eggs\\; and bread\\\\ ", ics)
        for line in ics.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75)
        unfolded = ics.replace("\r\n ", "")
        self.assertIn("é" * 60, unfolded)


# ---- reminders in the user's Outlook calendar -----------------------------------
class GraphError(Exception):
    """stands in for modules/mail/module.py's GraphError"""

    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


class FakeOutlookMail:
    """the mail module's side of an Outlook calendar: the user's Outlook sign-ins and the
    Graph calls made with them"""

    def __init__(self):
        self.accounts = [{"id": "alice@contoso.com", "email": "Alice@Contoso.com", "calendar": True,
                          "needs_signin": False}]
        self.calendars = [
            {"id": "cal-work", "name": "Work", "canEdit": True, "isDefaultCalendar": False},
            {"id": "AAMk/cal=", "name": "Calendar", "canEdit": True, "isDefaultCalendar": True},
            {"id": "cal-holidays", "name": "Holidays", "canEdit": False, "isDefaultCalendar": False},
        ]
        self.calls = []     # (account id, method, path, body)
        self.events = {}    # graph event id -> body (+ its calendar)
        self.views = []     # (calendar id, params) of each calendarView read
        self.unreadable = set()  # calendar ids whose events can't be listed

    def _microsoft_ready(self):
        return True

    def _microsoft_accounts(self):
        return [dict(a) for a in self.accounts]

    async def _microsoft_api(self, account_id, method, path, params=None, body=None):
        self.calls.append((account_id, method, path, body))
        if path == "/me/calendars":
            return {"value": self.calendars}
        match = re.fullmatch(r"/me/calendars/([^/]+)/calendarView", path)
        if match and method == "GET":
            calendar = urllib.parse.unquote(match[1])
            self.views.append((calendar, dict(params or {})))
            if calendar in self.unreadable:
                raise GraphError("Outlook is having trouble.", 503)
            # graph expands repeating events itself, and answers in UTC
            return {"value": [{"id": event_id, "subject": body.get("subject"), "start": body["start"],
                               "end": body["end"], "isAllDay": body.get("isAllDay", False),
                               "isCancelled": body.get("isCancelled", False), "location": body.get("location")}
                              for event_id, body in self.events.items() if body.get("calendar") == calendar]}
        match = re.fullmatch(r"/me/calendars/([^/]+)/events", path)
        if match and method == "POST":
            event_id = f"AAMk/ev{len(self.events) + 1}="
            self.events[event_id] = dict(body, calendar=urllib.parse.unquote(match[1]))
            return {"id": event_id, **body}
        match = re.fullmatch(r"/me/events/([^/]+)", path)
        event_id = urllib.parse.unquote(match[1]) if match else None
        if event_id not in self.events:
            raise GraphError("Outlook couldn't find that.", 404)
        if method == "PATCH":
            self.events[event_id].update(body)
            return dict(self.events[event_id], id=event_id)
        if method == "DELETE":
            del self.events[event_id]
            return {}
        raise GraphError("unexpected call", 400)


class CalendarOutlookTests(unittest.TestCase):
    """the same reminders in an Outlook calendar, through an Outlook account connected in
    Settings > Email"""

    def setUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_outlook_cal_test_")
        CONFIG.clear()
        CONFIG["modules"] = {"settings": {"time": {"timezone": "America/New_York"}}}
        self.clock = Clock(at("2026-12-03T13:00:00"))  # 08:00 in new york
        self._utcnow = sched.utcnow
        sched.utcnow = self.clock
        self.webui = FakeChannel("webui")
        self.mail = FakeOutlookMail()
        self.manager = types.SimpleNamespace(channels={"webui": self.webui}, modules={"mail": self.mail})
        self.manager.scheduler = sched.Scheduler(self.manager, clock=self.clock)
        core.current_user.set("alice")
        self.icloud = FakeICloud()
        self.calendar = calendar_module.Calendar()
        self.calendar.manager = self.manager
        self.calendar.channel = self.webui
        self.calendar._settings = {"notifications": True, "notification_window": 30, "notification_channel": "webui"}
        run(self.calendar.on_ready())
        self.calendar._caldav_send = self.icloud

    def tearDown(self):
        sched.utcnow = self._utcnow
        core.current_user.set(None)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _ok(self, reply):
        self.assertEqual(reply["status"], "success", reply["content"])
        return reply["content"]

    def _connect(self):
        return run(self.calendar._panel_connect_outlook("Alice@Contoso.com"))["account"]

    def _posted(self):
        posts = [c for c in self.mail.calls if c[1] == "POST"]
        self.assertEqual(len(posts), 1)
        return posts[0]

    def test_connecting_outlook_offers_its_editable_calendars_and_replaces_icloud(self):
        run(self.calendar._panel_connect("alice@icloud.com", "abcd-efgh-ijkl-mnop"))
        view = run(self.calendar._panel_account())
        self.assertEqual(view["outlook"]["accounts"][0]["email"], "Alice@Contoso.com")

        account = self._connect()
        self.assertEqual(account["provider"], "outlook")
        self.assertEqual([c["name"] for c in account["calendars"]], ["Calendar", "Work"])  # main one first
        self.assertEqual((account["calendar_id"], account["username"]), ("AAMk/cal=", "Alice@Contoso.com"))
        with open(os.path.join(DATA_DIR["path"], "alice", "calendar_accounts.json"), encoding="utf-8") as f:
            stored = json.load(f)
        # one calendar at a time: the iCloud password is gone
        self.assertEqual(list(stored), ["outlook"])

        self.assertEqual(run(self.calendar._panel_choose_calendar("cal-work"))["account"]["calendar_name"], "Work")
        with self.assertRaises(calendar_module.CalendarError):
            run(self.calendar._panel_choose_calendar("cal-holidays"))
        self.assertEqual(run(self.calendar._panel_test())["account"]["calendar_name"], "Work")
        self.assertIsNone(run(self.calendar._panel_disconnect())["account"])

    def test_an_account_without_calendar_access_is_refused(self):
        self.mail.accounts[0]["calendar"] = False
        with self.assertRaises(calendar_module.CalendarError) as caught:
            self._connect()
        self.assertIn("Sign in with Microsoft again", str(caught.exception))
        with self.assertRaises(calendar_module.CalendarError):
            run(self.calendar._panel_connect_outlook("someone@else.com"))
        self.assertEqual(self.mail.calls, [])

    def test_a_reminder_for_a_day_is_a_free_9am_event_alerting_then(self):
        self._connect()
        reply = self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))
        self.assertIn("Outlook calendar", reply)
        account_id, _, path, body = self._posted()
        self.assertEqual((account_id, path), ("alice@contoso.com", "/me/calendars/AAMk%2Fcal%3D/events"))
        # 9:00 in new york
        self.assertEqual(body["start"], {"dateTime": "2026-12-05T14:00:00", "timeZone": "UTC"})
        self.assertEqual(body["end"], {"dateTime": "2026-12-05T14:30:00", "timeZone": "UTC"})
        self.assertEqual((body["subject"], body["isReminderOn"], body["reminderMinutesBeforeStart"], body["showAs"]),
                         ("Renew passport", True, 0, "free"))
        event = self.calendar.events[0]
        self.assertEqual((event["all_day"], event["notify"]), (True, False))
        self.assertEqual(event["remote"], {"provider": "outlook", "account": "alice@contoso.com",
                                           "id": "AAMk/ev1=", "calendar": "Calendar"})
        self.assertEqual(self.manager.scheduler.jobs("alice"), [])
        self.assertIn("2026-12-05 (all day): Renew passport [in their Outlook calendar \"Calendar\"]",
                      run(self.calendar.on_system_prompt()))
        self.assertIn("Outlook calendar \"Calendar\"", run(self.calendar.on_system_prompt()))

    def test_a_reminder_with_a_time_alerts_at_that_time(self):
        self._connect()
        self._ok(run(self.calendar.add_reminder("Call mom", date="2026-12-03", time="15:00")))
        body = self._posted()[3]
        self.assertEqual(body["start"]["dateTime"], "2026-12-03T20:00:00")
        self.assertFalse(self.calendar.events[0]["all_day"])

    def test_an_event_goes_in_outlook_not_the_local_calendar(self):
        self._connect()
        self.assertIn("Outlook calendar", self._ok(run(self.calendar.add_event("Dinner", 2026, 12, 3, 19, 30))))
        body = self._posted()[3]
        self.assertEqual(body["start"]["dateTime"], "2026-12-04T00:30:00")
        self.assertEqual(self.calendar.events[0]["remote"]["provider"], "outlook")
        self.assertEqual(self.manager.scheduler.jobs("alice"), [])

    def test_an_event_isnt_kept_locally_while_outlook_cant_be_reached(self):
        self._connect()
        self.mail.accounts.clear()
        reply = run(self.calendar.add_event("Dinner", 2026, 12, 3, 19, 30))
        self.assertEqual(reply["status"], "error")
        self.assertIn("Outlook calendar can't take events", reply["content"])
        self.assertEqual(list(self.calendar.events), [])

    def test_editing_and_deleting_change_the_outlook_event(self):
        self._connect()
        self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))
        event_id = self.calendar.events[0]["id"]
        self._ok(run(self.calendar.edit_event(event_id, day=6, hour=10, minute=30)))
        patch = [c for c in self.mail.calls if c[1] == "PATCH"][0]
        self.assertEqual(patch[2], "/me/events/AAMk%2Fev1%3D")
        self.assertEqual(self.mail.events["AAMk/ev1="]["start"]["dateTime"], "2026-12-06T15:30:00")
        self.assertFalse(self.calendar.events[0]["all_day"])

        self._ok(run(self.calendar.delete_event(event_id)))
        self.assertEqual((self.mail.events, list(self.calendar.events)), ({}, []))

        # already deleted in Outlook: still deleted here
        self._ok(run(self.calendar.add_reminder("Pay rent", date="2026-12-05")))
        self.mail.events.clear()
        self._ok(run(self.calendar.delete_event(self.calendar.events[0]["id"])))
        self.assertEqual(list(self.calendar.events), [])

    def test_when_the_outlook_account_or_mail_module_is_gone(self):
        self._connect()
        self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))
        event_id = self.calendar.events[0]["id"]

        # the account was disconnected in Settings > Email: the event is left in Outlook
        self.mail.accounts.clear()
        content = self._ok(run(self.calendar.delete_event(event_id)))
        self.assertIn("isn't connected any more", content)
        self.assertNotIn(("alice@contoso.com", "DELETE"), [(c[0], c[1]) for c in self.mail.calls])

        # the mail module is off
        del self.manager.modules["mail"]
        reply = run(self.calendar.add_reminder("Pay rent", date="2026-12-05"))
        self.assertEqual(reply["status"], "error")
        self.assertIn("email module is off", reply["content"])

    def test_a_removed_outlook_account_is_no_longer_a_connected_calendar(self):
        self._connect()
        self.assertIn("calendar_add_reminder", run(self.calendar.on_system_prompt()) or "")

        # removed in Settings > Email (or the mail module is off): the AI isn't sent to it,
        # and the Calendar tab says why
        self.mail.accounts.clear()
        self.assertIsNone(self.calendar._connected())
        self.assertNotIn("calendar_add_reminder", run(self.calendar.on_system_prompt()) or "")
        reply = run(self.calendar.add_reminder("Pay rent", date="2026-12-05"))
        self.assertEqual(reply["status"], "error")
        self.assertIn("removed from Settings > Email", reply["content"])
        self.assertIn("scheduled reminder", reply["content"])
        self.assertIn("removed", run(self.calendar._panel_account())["account"]["problem"])

        # signed in without calendar access
        self.mail.accounts.append({"id": "alice@contoso.com", "email": "Alice@Contoso.com", "calendar": False,
                                   "needs_signin": False})
        self.assertIsNone(self.calendar._connected())
        self.mail.accounts[0]["calendar"] = True
        self.assertIsNotNone(self.calendar._connected())
        self.assertIsNone(run(self.calendar._panel_account())["account"]["problem"])

        # the mail module forgetting the account takes the calendar with it
        self.calendar._forget_outlook_account("someone@else.com")
        self.assertIsNotNone(run(self.calendar._panel_account())["account"])
        self.calendar._forget_outlook_account("Alice@Contoso.com")
        self.assertIsNone(run(self.calendar._panel_account())["account"])

    def test_a_reminder_for_today_without_a_time_after_9am_is_refused(self):
        self._connect()
        self.clock.advance(hours=2)  # 10:00 in new york: today's 9:00 event would be in the past
        reply = run(self.calendar.add_reminder("Call Sam", date="2026-12-03"))
        self.assertEqual(reply["status"], "error")
        self.assertIn("already passed today", reply["content"])
        self.assertEqual([c for c in self.mail.calls if c[1] == "POST"], [])
        # with a time later today, or no date (tomorrow), it's fine
        self._ok(run(self.calendar.add_reminder("Call Sam", date="2026-12-03", time="15:00")))
        self._ok(run(self.calendar.add_reminder("Call Sam")))
        self.assertEqual(self.calendar.events[-1]["date"], "2026-12-04T00:00:00")


def _failed(reply):
    return isinstance(reply, dict) and reply.get("status") == "error"


class CalendarPanelLocalTests(unittest.TestCase):
    """the sidebar Calendar tab's routes (/api/ext/calendar/<path>) without a connected
    calendar: local events whose reminder is a one-off job. The fixture has an AI run open in
    chat c1, so the tests also show the panel never sends a reminder to an open chat"""
    setUp = CalendarReminderTests.setUp
    tearDown = CalendarReminderTests.tearDown
    _calendar = CalendarReminderTests._calendar
    _jobs = CalendarReminderTests._jobs

    def test_create_makes_a_local_event_reminding_in_its_own_check_ins_chat(self):
        view = run(self.calendar._route_create(body={"title": " Dentist ", "date": "2026-12-03", "time": "15:00"}))
        self.assertEqual({k: view[k] for k in ("title", "date", "all_day", "notify", "provider")},
                         {"title": "Dentist", "date": "2026-12-03T15:00:00", "all_day": False, "notify": True,
                          "provider": None})
        (job,) = self._jobs()
        self.assertIsNone(job["chat_id"])  # not c1: the job makes its own Check-ins chat when it runs
        self.assertEqual(job["next_run"], at("2026-12-03T19:30:00").isoformat())  # the owner's timezone

        view = run(self.calendar._route_create(body={"title": "Quiet", "date": "2026-12-04", "time": "10:00",
                                                     "notify": False}))
        self.assertFalse(view["notify"])
        self.assertEqual(len(self._jobs()), 1)

    def test_create_needs_a_title_a_date_and_without_a_calendar_a_time(self):
        for body in ({"date": "2026-12-03", "time": "15:00"}, {"title": "x", "time": "15:00"},
                     {"title": "x", "date": "2026-12-03"}, {"title": "x", "date": "03/12/2026", "time": "15:00"},
                     {"title": "x", "date": "2026-12-03", "time": "25:00"}):
            self.assertTrue(_failed(run(self.calendar._route_create(body=body))), body)
        self.assertEqual(self.calendar.events, [])

    def test_upcoming_is_today_and_the_days_ahead_in_the_users_timezone(self):
        for title, date in (("later", "2026-12-16T09:00:00"), ("too far", "2026-12-20T09:00:00"),
                            ("yesterday", "2026-12-02T09:00:00"), ("this morning", "2026-12-03T07:00:00")):
            self.calendar.events.append({"id": title, "title": title, "date": date})
        # 03:00 utc on the 4th is still the 3rd (22:00) in new york
        self.clock.now = at("2026-12-04T03:00:00")
        found = run(self.calendar._route_upcoming(query={"days": "14"}))
        self.assertEqual([e["title"] for e in found["events"]], ["this morning", "later"])
        self.assertEqual(found["errors"], [])

    def test_update_moves_the_reminder_and_can_turn_it_off(self):
        view = run(self.calendar._route_create(body={"title": "Dentist", "date": "2026-12-03", "time": "15:00"}))
        up = run(self.calendar._route_update(body={"id": view["id"], "title": "Dentist (moved)", "date": "2026-12-04",
                                                   "time": "00:00", "notify": True}))
        self.assertEqual((up["title"], up["date"], up["notify"]), ("Dentist (moved)", "2026-12-04T00:00:00", True))
        (job,) = self._jobs()  # moved, not added
        self.assertEqual(job["next_run"], at("2026-12-04T04:30:00").isoformat())
        self.assertIsNone(job["chat_id"])

        off = run(self.calendar._route_update(body={"id": view["id"], "date": "2026-12-04", "time": "09:00",
                                                    "notify": False}))
        self.assertFalse(off["notify"])
        self.assertEqual(self._jobs(), [])
        self.assertEqual(off["title"], "Dentist (moved)")  # an empty title keeps the old one

    def test_update_keeps_the_chat_an_ai_made_reminder_goes_to(self):
        run(self.calendar.add_event("Dentist", 2026, 12, 3, 15, 0))
        event_id = self.calendar.events[0]["id"]
        run(self.calendar._route_update(body={"id": event_id, "date": "2026-12-03", "time": "16:00"}))
        (job,) = self._jobs()
        self.assertEqual(job["chat_id"], "c1")

    def test_update_needs_a_time_and_an_existing_event(self):
        view = run(self.calendar._route_create(body={"title": "Dentist", "date": "2026-12-03", "time": "15:00"}))
        self.assertTrue(_failed(run(self.calendar._route_update(body={"id": view["id"], "date": "2026-12-04"}))))
        self.assertTrue(_failed(run(self.calendar._route_update(body={"id": "nope", "date": "2026-12-04",
                                                                      "time": "10:00"}))))
        self.assertEqual(self.calendar.events[0]["date"], "2026-12-03T15:00:00")

    def test_delete_removes_the_event_and_its_reminder(self):
        view = run(self.calendar._route_create(body={"title": "Dentist", "date": "2026-12-03", "time": "15:00"}))
        self.assertEqual(run(self.calendar._route_delete(body={"id": view["id"]}))["status"], "success")
        self.assertEqual((self.calendar.events, self._jobs()), ([], []))
        self.assertTrue(_failed(run(self.calendar._route_delete(body={}))))

    def test_the_bell_shows_only_while_the_reminder_job_exists(self):
        view = run(self.calendar._route_create(body={"title": "Dentist", "date": "2026-12-03", "time": "15:00"}))
        self.manager.scheduler.remove("alice", self._jobs()[0]["id"])  # deleted in the jobs list
        (listed,) = run(self.calendar._route_upcoming(query={}))["events"]
        self.assertEqual(listed["id"], view["id"])
        self.assertFalse(listed["notify"])

    def test_events_are_per_user(self):
        run(self.calendar._route_create(body={"title": "Dentist", "date": "2026-12-03", "time": "15:00"}))
        alices = self.calendar.events[0]["id"]
        core.current_user.set("bob")
        self.assertEqual(run(self.calendar._route_upcoming(query={}))["events"], [])
        self.assertTrue(_failed(run(self.calendar._route_delete(body={"id": alices}))))
        core.current_user.set("alice")
        self.assertEqual(len(run(self.calendar._route_upcoming(query={}))["events"]), 1)

    def test_routes_are_for_every_user_and_not_tools(self):
        for name in ("upcoming", "create", "update", "delete", "account", "account_icloud", "account_outlook",
                     "account_calendar", "account_test", "account_disconnect"):
            method = getattr(calendar_module.Calendar, "_route_" + name)
            self.assertFalse(method._ui_route["admin_only"], name)
            self.assertFalse(getattr(method, "_is_tool", False), name)
        self.assertFalse(hasattr(calendar_module.Calendar, "_route_channels"))  # no "notify via" choice


class CalendarPanelICloudTests(unittest.TestCase):
    """with iCloud connected, the Calendar tab's events go there (as the AI's reminders do)"""
    setUp = CalendarICloudTests.setUp
    tearDown = CalendarICloudTests.tearDown
    _connect = CalendarICloudTests._connect

    def test_create_goes_to_icloud_with_no_server_reminder(self):
        self._connect()
        view = run(self.calendar._route_create(body={"title": "Renew passport", "date": "2026-12-05", "time": ""}))
        self.assertEqual(view["status"], "success", view)
        (event,) = self.calendar.events
        self.assertTrue(event["all_day"])
        self.assertEqual(event["remote"]["provider"], "icloud")
        self.assertEqual(self.manager.scheduler.jobs("alice"), [])
        (listed,) = run(self.calendar._route_upcoming(query={}))["events"]
        self.assertEqual((listed["all_day"], listed["notify"], listed["provider"]), (True, False, "iCloud"))
        self.assertEqual((listed["id"], listed["editable"], listed["calendar"]), (event["id"], True, "Home"))

    def test_an_all_day_reminder_stays_all_day_until_given_a_time(self):
        self._connect()
        run(self.calendar._route_create(body={"title": "Renew passport", "date": "2026-12-05"}))
        event_id = self.calendar.events[0]["id"]
        up = run(self.calendar._route_update(body={"id": event_id, "title": "Renew passport!", "date": "2026-12-06",
                                                   "time": "", "notify": True}))
        self.assertEqual((up["all_day"], up["date"], up["title"], up["notify"]),
                         (True, "2026-12-06T00:00:00", "Renew passport!", False))
        ics = list(self.icloud.events.values())[0]
        self.assertIn("DTSTART;VALUE=DATE:20261206", ics)
        self.assertIn("Renew passport!", ics)
        self.assertEqual(self.manager.scheduler.jobs("alice"), [])  # notify is ignored for iCloud events

        timed = run(self.calendar._route_update(body={"id": event_id, "date": "2026-12-06", "time": "15:00"}))
        self.assertFalse(timed["all_day"])
        # a timed one can't go back to all-day by clearing the time
        self.assertTrue(_failed(run(self.calendar._route_update(body={"id": event_id, "date": "2026-12-06",
                                                                      "time": ""}))))

    def test_delete_removes_the_icloud_copy(self):
        self._connect()
        run(self.calendar._route_create(body={"title": "Renew passport", "date": "2026-12-05", "time": "15:00"}))
        self.assertEqual(len(self.icloud.events), 1)
        run(self.calendar._route_delete(body={"id": self.calendar.events[0]["id"]}))
        self.assertEqual((self.icloud.events, self.calendar.events), ({}, []))

    def test_account_routes_never_return_the_password(self):
        view = run(self.calendar._route_account_icloud(body={"username": "alice@icloud.com",
                                                             "password": "abcd-efgh-ijkl-mnop"}))
        self.assertEqual(view["account"]["calendar_name"], "Home")
        for reply in (view, run(self.calendar._route_account(query={})),
                      run(self.calendar._route_account_calendar(body={"id": view["account"]["calendars"][1]["id"]})),
                      run(self.calendar._route_account_test(body={}))):
            self.assertNotIn("abcd-efgh", json.dumps(reply))
            self.assertNotIn("password", json.dumps(reply))
        self.assertEqual(run(self.calendar._route_account(query={}))["account"]["calendar_name"], "Work")
        self.assertIsNone(run(self.calendar._route_account_disconnect(body={}))["account"])
        with self.assertRaises(calendar_module.CalendarError):
            run(self.calendar._route_account_icloud(body={"username": "not an email", "password": "x"}))


# ---- reading the connected calendar ------------------------------------------------
ICS_FEED = "\r\n".join([
    "BEGIN:VCALENDAR",
    "VERSION:2.0",
    # a weekly meeting: one week skipped, one moved
    "BEGIN:VEVENT",
    "UID:standup",
    "DTSTART;TZID=America/New_York:20261116T093000",
    "DTEND;TZID=America/New_York:20261116T094500",
    "RRULE:FREQ=WEEKLY;BYDAY=MO,WE",
    "EXDATE;TZID=America/New_York:20261207T093000",
    "SUMMARY:Standup",
    "LOCATION:Room 4\\, Floor 2",
    "BEGIN:VALARM",
    "TRIGGER:-PT5M",
    "SUMMARY:not the event's title",
    "END:VALARM",
    "END:VEVENT",
    "BEGIN:VEVENT",
    "UID:standup",
    "RECURRENCE-ID;TZID=America/New_York:20261209T093000",
    "DTSTART;TZID=America/New_York:20261209T110000",
    "DTEND;TZID=America/New_York:20261209T111500",
    "SUMMARY:Standup (moved)",
    "END:VEVENT",
    # the second Tuesday of the month, three times, at a floating time (the user's clock)
    "BEGIN:VEVENT",
    "UID:book-club",
    "DTSTART:20261110T180000",
    "DURATION:PT2H",
    "RRULE:FREQ=MONTHLY;BYDAY=2TU;COUNT=3",
    "SUMMARY:Book club",
    "END:VEVENT",
    # all day for three days, from the day before the range
    "BEGIN:VEVENT",
    "UID:trip",
    "DTSTART;VALUE=DATE:20261202",
    "DTEND;VALUE=DATE:20261205",
    "SUMMARY:Trip to Boston and a summary long enough that the server has to fold i",
    " t over two lines",
    "END:VEVENT",
    "BEGIN:VEVENT",
    "UID:birthday",
    "DTSTART;VALUE=DATE:19901211",
    "RRULE:FREQ=YEARLY",
    "SUMMARY:Sam's birthday",
    "END:VEVENT",
    # daily until 07:59:59Z on the 4th: London's 8:00 is UTC's in December
    "BEGIN:VEVENT",
    "UID:course",
    "DTSTART;TZID=Europe/London:20261201T080000",
    "DTEND;TZID=Europe/London:20261201T083000",
    "RRULE:FREQ=DAILY;UNTIL=20261204T075959Z",
    "SUMMARY:Course",
    "END:VEVENT",
    "BEGIN:VEVENT",
    "UID:called-off",
    "DTSTART:20261210T150000Z",
    "STATUS:CANCELLED",
    "SUMMARY:Called off",
    "END:VEVENT",
    # an occurrence the server expanded itself (no rule, a RECURRENCE-ID, UTC)
    "BEGIN:VEVENT",
    "UID:expanded",
    "RECURRENCE-ID:20261210T150000Z",
    "DTSTART:20261210T150000Z",
    "DTEND:20261210T160000Z",
    "SUMMARY:Expanded by the server",
    "END:VEVENT",
    # a rule this doesn't follow: at least its first time is shown
    "BEGIN:VEVENT",
    "UID:hourly",
    "DTSTART:20261204T150000Z",
    "RRULE:FREQ=HOURLY;COUNT=3",
    "SUMMARY:Hourly",
    "END:VEVENT",
    "BEGIN:VEVENT",
    "UID:too-late",
    "DTSTART:20261215T050000Z",
    "SUMMARY:After the range",
    "END:VEVENT",
    "END:VCALENDAR",
]) + "\r\n"


def phone_event(uid, title, start, end, all_day=False):
    """an event made on the user's phone, as iCloud keeps it"""
    kind = ";VALUE=DATE" if all_day else ""
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VEVENT", f"UID:{uid}",
                        f"DTSTART{kind}:{start}", f"DTEND{kind}:{end}", f"SUMMARY:{title}",
                        "END:VEVENT", "END:VCALENDAR"]) + "\r\n"


class IcsReadingTests(unittest.TestCase):
    """the iCalendar text iCloud sends, read into the events in a range (repeating ones expanded)"""

    def test_events_in_the_range_with_repeats_followed(self):
        start = datetime.datetime(2026, 12, 3, tzinfo=NEW_YORK)
        end = datetime.datetime(2026, 12, 15, tzinfo=NEW_YORK)
        found = calendar_module.ics_occurrences(ICS_FEED, start, end, NEW_YORK)

        def when(value):
            if isinstance(value, datetime.datetime):
                return value.astimezone(NEW_YORK).strftime("%Y-%m-%d %H:%M")
            return value.isoformat()

        got = sorted((when(f["start"]), when(f["end"]), f["title"]) for f in found)
        self.assertEqual(got, [
            ("2026-12-02", "2026-12-05", "Trip to Boston and a summary long enough that the server has to fold it "
                                         "over two lines"),
            ("2026-12-03 03:00", "2026-12-03 03:30", "Course"),
            ("2026-12-04 10:00", "2026-12-04 10:00", "Hourly"),
            ("2026-12-08 18:00", "2026-12-08 20:00", "Book club"),
            ("2026-12-09 11:00", "2026-12-09 11:15", "Standup (moved)"),
            ("2026-12-10 10:00", "2026-12-10 11:00", "Expanded by the server"),
            ("2026-12-11", "2026-12-12", "Sam's birthday"),
            ("2026-12-14 09:30", "2026-12-14 09:45", "Standup"),
        ])
        standup = next(f for f in found if f["title"] == "Standup")
        self.assertEqual((standup["uid"], standup["location"], standup["all_day"]),
                         ("standup", "Room 4, Floor 2", False))
        self.assertTrue(next(f for f in found if f["uid"] == "trip")["all_day"])

    def test_a_count_that_ends_before_the_range_and_a_weekly_rule_across_dst(self):
        start = datetime.datetime(2026, 12, 3, tzinfo=NEW_YORK)
        end = datetime.datetime(2026, 12, 15, tzinfo=NEW_YORK)
        ended = ICS_FEED.replace("COUNT=3", "COUNT=1")
        titles = [f["title"] for f in calendar_module.ics_occurrences(ended, start, end, NEW_YORK)]
        self.assertNotIn("Book club", titles)
        # a 9:00 meeting stays at 9:00 on the wall clock after the clocks change
        weekly = phone_event("w", "Weekly", "20261019T090000", "20261019T100000").replace(
            "DTSTART:20261019T090000", "DTSTART;TZID=America/New_York:20261019T090000\r\nRRULE:FREQ=WEEKLY").replace(
            "DTEND:20261019T100000", "DTEND;TZID=America/New_York:20261019T100000")
        (found,) = calendar_module.ics_occurrences(weekly, datetime.datetime(2026, 11, 9, tzinfo=NEW_YORK),
                                                   datetime.datetime(2026, 11, 10, tzinfo=NEW_YORK), NEW_YORK)
        self.assertEqual(found["start"].astimezone(NEW_YORK).hour, 9)
        self.assertEqual(found["start"].astimezone(UTC).hour, 14)  # 13:00 UTC before the change

    def test_rules_it_follows(self):
        self.assertIsNone(calendar_module.parse_rrule("FREQ=WEEKLY;BYSETPOS=1"))
        self.assertIsNone(calendar_module.parse_rrule("FREQ=WEEKLY;BYDAY=2TU"))
        rule = calendar_module.parse_rrule("FREQ=YEARLY;BYMONTH=11;BYDAY=4TH")
        starts = list(calendar_module.rrule_starts(datetime.datetime(2020, 11, 26, 12), rule,
                                                   datetime.datetime(2027, 1, 1)))
        self.assertEqual(starts[-1], datetime.datetime(2026, 11, 26, 12))  # thanksgiving
        rule = calendar_module.parse_rrule("FREQ=MONTHLY;BYMONTHDAY=-1;INTERVAL=2")
        self.assertEqual(list(calendar_module.rrule_starts(datetime.date(2026, 1, 31), rule,
                                                           datetime.date(2026, 7, 1))),
                         [datetime.date(2026, 1, 31), datetime.date(2026, 3, 31), datetime.date(2026, 5, 31)])
        # the 31st only in months that have one
        rule = calendar_module.parse_rrule("FREQ=MONTHLY")
        self.assertEqual(len(list(calendar_module.rrule_starts(datetime.date(2026, 1, 31), rule,
                                                               datetime.date(2026, 12, 31)))), 7)


class CalendarReadICloudTests(unittest.TestCase):
    """the connected iCloud calendar's own events show in the Calendar tab and the AI's prompt"""
    setUp = CalendarICloudTests.setUp
    tearDown = CalendarICloudTests.tearDown
    _connect = CalendarICloudTests._connect
    _ok = CalendarICloudTests._ok
    HOME = FakeICloud.SHARD + ":443/1234/calendars/home/"
    WORK = FakeICloud.SHARD + ":443/1234/calendars/work/"

    def _upcoming(self, **query):
        return run(self.calendar._route_upcoming(query=query))

    def _phone(self):
        """events the user made on their phone, in two of their calendars"""
        self.icloud.events[self.HOME + "dentist.ics"] = phone_event(
            "dentist", "Dentist", "20261204T150000Z", "20261204T160000Z")
        self.icloud.events[self.WORK + "standup.ics"] = ICS_FEED
        self.icloud.events[self.WORK + "conference.ics"] = phone_event(
            "conference", "Conference", "20261201", "20261205", all_day=True)

    def test_the_tab_lists_every_calendars_events_read_only(self):
        self._connect()
        self._phone()
        data = self._upcoming()
        self.assertEqual(data["errors"], [])
        events = {e["title"]: e for e in data["events"]}
        dentist = events["Dentist"]
        self.assertEqual({k: dentist[k] for k in ("date", "end", "all_day", "provider", "calendar", "editable",
                                                  "notify", "day")},
                         {"date": "2026-12-04T10:00:00", "end": "2026-12-04T11:00:00", "all_day": False,
                          "provider": "iCloud", "calendar": "Home", "editable": False, "notify": False,
                          "day": "2026-12-04"})
        self.assertEqual(events["Standup"]["location"], "Room 4, Floor 2")
        self.assertEqual(events["Standup"]["calendar"], "Work")
        # began before today and still going: listed under today
        self.assertEqual((events["Conference"]["date"], events["Conference"]["day"]),
                         ("2026-12-01T00:00:00", "2026-12-03"))
        self.assertNotIn("Called off", events)
        self.assertEqual([e["date"] for e in data["events"]], sorted(e["date"] for e in data["events"]))
        # each occurrence of a repeating event has its own id
        ids = [e["id"] for e in data["events"]]
        self.assertEqual(len(ids), len(set(ids)))

        reports = self.icloud.calls("REPORT")
        self.assertEqual(sorted(url for _, url, _ in reports), sorted([self.HOME, self.WORK]))
        body = reports[0][2].decode()
        # today in new york to 15 days ahead, asked of iCloud in UTC
        self.assertIn('<c:time-range start="20261203T050000Z" end="20261218T050000Z"/>', body)
        self.assertIn("<c:expand ", body)

    def test_a_reminder_made_here_is_shown_as_the_calendar_has_it(self):
        self._connect()
        self._ok(run(self.calendar.add_reminder("Call mom", date="2026-12-05", time="15:00")))
        event = self.calendar.events[0]
        (listed,) = self._upcoming()["events"]
        self.assertEqual((listed["id"], listed["editable"], listed["date"], listed["calendar"]),
                         (event["id"], True, "2026-12-05T15:00:00", "Home"))

        # moved and renamed on the phone: shown that way, still the same event here
        url = event["remote"]["url"]
        self.icloud.events[url] = self.icloud.events[url].replace("20261205T200000Z", "20261206T170000Z").replace(
            "20261205T203000Z", "20261206T173000Z").replace("SUMMARY:Call mom", "SUMMARY:Call mom and dad")
        self.assertEqual(len(self._upcoming()["events"]), 1)  # the copy read a moment ago
        (listed,) = self._upcoming(fresh="1")["events"]
        self.assertEqual((listed["id"], listed["title"], listed["date"]),
                         (event["id"], "Call mom and dad", "2026-12-06T12:00:00"))

        # deleted on the phone: gone from the tab
        del self.icloud.events[url]
        self.assertEqual(self._upcoming(fresh="1")["events"], [])

        # while iCloud can't be read, the copy kept here is shown, and why the rest may be missing
        self.icloud.unreadable.add(self.HOME)
        data = self._upcoming(fresh="1")
        self.assertEqual([e["id"] for e in data["events"]], [event["id"]])
        self.assertEqual(data["errors"], ["Couldn't read your iCloud calendar \"Home\": iCloud didn't send the "
                                          "events (it answered 500)."])

    def test_the_copy_is_kept_until_something_changes(self):
        self._connect()
        self._phone()
        self._upcoming()
        self._upcoming()
        self.assertEqual(len(self.icloud.calls("REPORT")), 2)  # one read of each calendar
        self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))
        self.assertIn("Renew passport", [e["title"] for e in self._upcoming()["events"]])
        self.assertEqual(len(self.icloud.calls("REPORT")), 4)
        run(self.calendar._panel_disconnect())
        data = self._upcoming()
        self.assertNotIn("Dentist", [e["title"] for e in data["events"]])
        # the reminder made here is still listed, as before connecting
        self.assertEqual([e["title"] for e in data["events"]], ["Renew passport"])

    def test_a_wrong_password_is_said_once(self):
        self._connect()
        self.icloud.reject = True
        data = self._upcoming()
        self.assertEqual(data["events"], [])
        self.assertEqual(data["errors"], ["Couldn't read your iCloud calendar \"Home, Work\": iCloud didn't accept "
                                          "that Apple ID and app-specific password."])

    def test_the_ai_sees_the_calendars_events(self):
        self._connect()
        self._phone()
        self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))
        prompt = run(self.calendar.on_system_prompt())
        self.assertIn("on 2026-12-04T10:00:00 to 11:00: Dentist [in their iCloud calendar \"Home\"]", prompt)
        self.assertIn("on 2026-12-01 to 2026-12-04 (all day): Conference [in their iCloud calendar \"Work\"]",
                      prompt)
        self.assertIn(f"{self.calendar.events[0]['id']}: on 2026-12-05 (all day): Renew passport", prompt)
        self.assertIn("the ones without an id were made in their own calendar", prompt)

        content = self._ok(run(self.calendar.read_calendar_range("2026-12-14", "2026-12-14")))
        self.assertIn("on 2026-12-14T09:30:00 to 09:45: Standup at Room 4, Floor 2", content)
        self.assertNotIn("Dentist", content)
        self.assertIn("can't be changed", content)

        self.calendar._settings["insert_system_prompt"] = False
        self.assertNotIn("Dentist", run(self.calendar.on_system_prompt()))

    def test_the_prompt_says_when_the_calendar_couldnt_be_read(self):
        self._connect()
        self.icloud.unreadable.update({self.HOME, self.WORK})
        prompt = run(self.calendar.on_system_prompt())
        self.assertIn("couldn't be read just now", prompt)

    def test_a_failed_read_gives_the_prompt_the_last_good_one(self):
        # a chat keeps its system prompt for the day: a passing failure mustn't stay in it
        self._connect()
        self._phone()
        self.assertIn("Dentist", run(self.calendar.on_system_prompt()))
        self.icloud.unreadable.update({self.HOME, self.WORK})
        self.calendar._remote_cache.clear()  # the cached read has expired
        prompt = run(self.calendar.on_system_prompt())
        self.assertIn("Dentist", prompt)
        # an event that began before the range and is still going on stays too
        self.assertIn("on 2026-12-01 to 2026-12-04 (all day): Conference", prompt)
        self.assertNotIn("couldn't be read", prompt)
        # the tab (and the AI's calendar tools) still say it couldn't be read
        self.assertTrue(self._upcoming()["errors"])
        # another calendar connected: nothing old is shown for it
        self.calendar._forget_remote()
        self.assertIn("couldn't be read just now", run(self.calendar.on_system_prompt()))


class CalendarReadOutlookTests(unittest.TestCase):
    """the connected Outlook calendar's events, read through the mail module's Graph calls"""
    setUp = CalendarOutlookTests.setUp
    tearDown = CalendarOutlookTests.tearDown
    _connect = CalendarOutlookTests._connect
    _ok = CalendarOutlookTests._ok

    def test_the_tab_lists_the_accounts_calendars(self):
        self._connect()
        self.mail.events["AAMk/team="] = {
            "calendar": "cal-work", "subject": "Team sync",
            "start": {"dateTime": "2026-12-04T15:00:00.0000000", "timeZone": "UTC"},
            "end": {"dateTime": "2026-12-04T15:30:00.0000000", "timeZone": "UTC"},
            "location": {"displayName": "Teams"}}
        self.mail.events["AAMk/off="] = {
            "calendar": "AAMk/cal=", "subject": "Day off", "isAllDay": True,
            "start": {"dateTime": "2026-12-07T00:00:00.0000000", "timeZone": "UTC"},
            "end": {"dateTime": "2026-12-08T00:00:00.0000000", "timeZone": "UTC"}}
        self.mail.events["AAMk/gone="] = {
            "calendar": "cal-work", "subject": "Cancelled", "isCancelled": True,
            "start": {"dateTime": "2026-12-04T15:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2026-12-04T16:00:00", "timeZone": "UTC"}}
        self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))

        data = run(self.calendar._route_upcoming(query={}))
        self.assertEqual(data["errors"], [])
        events = {e["title"]: e for e in data["events"]}
        self.assertEqual(sorted(events), ["Day off", "Renew passport", "Team sync"])
        self.assertEqual({k: events["Team sync"][k] for k in ("date", "end", "location", "calendar", "editable")},
                         {"date": "2026-12-04T10:00:00", "end": "2026-12-04T10:30:00", "location": "Teams",
                          "calendar": "Work", "editable": False})
        self.assertEqual((events["Day off"]["date"], events["Day off"]["all_day"]), ("2026-12-07T00:00:00", True))
        # made here: a 9:00 event in Outlook, still an all-day reminder here
        passport = events["Renew passport"]
        self.assertEqual((passport["id"], passport["all_day"], passport["date"], passport["editable"]),
                         (self.calendar.events[0]["id"], True, "2026-12-05T00:00:00", True))

        (view, params) = self.mail.views[0]
        self.assertEqual(sorted(c for c, _ in self.mail.views), ["AAMk/cal=", "cal-work"])
        self.assertEqual((params["startDateTime"], params["endDateTime"]),
                         ("2026-12-03T05:00:00Z", "2026-12-18T05:00:00Z"))
        self.assertIn(("alice@contoso.com", "GET", "/me/calendars/AAMk%2Fcal%3D/calendarView", None),
                      self.mail.calls)

        # deleted in Outlook: gone from the tab
        passport_id = self.calendar.events[0]["remote"]["id"]
        del self.mail.events[passport_id]
        self.assertNotIn("Renew passport",
                         [e["title"] for e in run(self.calendar._route_upcoming(query={"fresh": "1"}))["events"]])

    def test_a_calendar_that_cant_be_read_or_a_removed_account_is_said(self):
        self._connect()
        self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))
        self.mail.unreadable.add("cal-work")
        data = run(self.calendar._route_upcoming(query={"fresh": "1"}))
        self.assertEqual(data["errors"], ["Couldn't read your Outlook calendar \"Work\": Outlook is having trouble."])
        self.assertEqual([e["title"] for e in data["events"]], ["Renew passport"])

        self.mail.accounts.clear()
        data = run(self.calendar._route_upcoming(query={"fresh": "1"}))
        self.assertIn("removed from Settings > Email", data["errors"][0])
        # the copy kept here is still shown
        self.assertEqual([e["title"] for e in data["events"]], ["Renew passport"])


if __name__ == "__main__":
    unittest.main()
