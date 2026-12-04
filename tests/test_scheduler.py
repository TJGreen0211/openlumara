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

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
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


def _tool(func=None, bypass_timeout=False):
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

    def test_once_in_the_past_never_runs(self):
        when = {"type": "once", "at": "2026-12-03T10:00:00+00:00"}
        self.assertIsNone(sched.next_run(when, at("2026-12-03T11:00:00"), UTC))

    def test_describe(self):
        self.assertEqual(sched.describe({"type": "daily", "time": "07:30", "days": sched.WEEKDAYS}, UTC),
                         "weekdays at 07:30")
        self.assertEqual(sched.describe({"type": "daily", "time": "18:00", "days": [0, 2]}, UTC),
                         "Mon, Wed at 18:00")
        self.assertEqual(sched.describe({"type": "every", "seconds": 7200, "start": "x"}, UTC), "every 2 hours")
        self.assertEqual(sched.describe({"type": "once", "at": "2026-12-04T15:00:00+00:00"}, LONDON),
                         "once, Fri 04 Dec at 15:00")


class BuildWhenTests(unittest.TestCase):
    NOW = at("2026-12-03T14:00:00")  # thursday 14:00 in London

    def test_in_duration_once_and_repeating(self):
        self.assertEqual(sched.build_when(self.NOW, LONDON, in_duration="2h 30m"),
                         {"type": "once", "at": at("2026-12-03T16:30:00").isoformat()})
        when = sched.build_when(self.NOW, LONDON, in_duration="1h", repeat=True)
        self.assertEqual((when["type"], when["seconds"]), ("every", 3600))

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

    async def scheduled_message(self, job, text):
        self.messages.append((job.get("owner"), job.get("title"), text))

    async def scheduled_task(self, job, message, blocked):
        self.tasks.append((job.get("owner"), message, blocked))
        if self.gate is not None:
            await self.gate.wait()
        return "done"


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
            CONFIG["modules"]["settings"]["scheduler"] = {"blocked_modules": ["unsafe_shell", "http"]}
            job = self._once("alice", kind="task", text="Check my inbox", title="Inbox check")
            self.clock.advance(minutes=10)
            await self._tick()
            (owner, message, blocked), = self.webui.tasks
            self.assertEqual(owner, "alice")
            self.assertEqual(message["role"], "user")
            self.assertIn("Check my inbox", message["content"])
            self.assertIn("isn't watching", message["content"])
            self.assertEqual(message["_metadata"]["scheduled"], {"job_id": job["id"], "title": "Inbox check"})
            self.assertEqual(blocked, ["unsafe_shell", "http"])
        run(go())

    def test_default_blocked_modules(self):
        self.assertIn("unsafe_shell", self.engine.blocked_modules())
        self.assertIn("file_manager", self.engine.blocked_modules())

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

    def test_job_view_uses_the_owners_clock(self):
        when = {"type": "daily", "time": "07:30", "days": sched.WEEKDAYS}
        job = self.engine.add("alice", "task", "Check my inbox", when, title="Inbox")
        view = sched.job_view(job, LONDON)
        self.assertEqual(view["schedule"], "weekdays at 07:30")
        self.assertEqual(view["next_run_text"], "Fri 04 Dec, 07:30")
        self.assertTrue(view["repeats"])


# ---- the AI's tools -----------------------------------------------------------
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
        self.assertIn(job["id"], run(self.module.on_system_prompt()))
        self.assertTrue(run(self.module.pause_job(job["id"]))["content"]["paused"]["paused"])
        self.assertFalse(run(self.module.resume_job(job["id"]))["content"]["resumed"]["paused"])
        self.assertEqual(run(self.module.remove_job(job["id"]))["status"], "success")
        self.assertEqual(run(self.module.remove_job(job["id"]))["status"], "error")
        self.assertEqual(run(self.module.list_jobs())["content"], "No scheduled jobs.")
        self.assertIsNone(run(self.module.on_system_prompt()))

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
        self.assertIn("Every weekday at 7:30, check my email", text)
        self.assertIn("remind you 15 minutes before", text)
        self.assertIn("Connect your iCloud or Outlook calendar in Settings > Calendar", text)

        # once the user has connected iCloud, it says so instead of telling them how
        calendar = type("Calendar", (), {"_connected": lambda self: {"calendar_url": "x"}})()
        self.manager.modules["calendar"] = calendar
        text = self.module._welcome_text()
        self.assertIn("Your iCloud calendar is connected", text)
        self.assertNotIn("Settings > Calendar", text)

        # with repeating jobs off, it only offers one-offs
        self.module._settings["allow_recurring_jobs"] = False
        text = self.module._welcome_text()
        self.assertIn("Tomorrow at 7:30, check my email", text)
        self.assertNotIn("Every", text)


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
        self.assertIn("Settings > Calendar", reply["content"])
        self.assertIn("scheduled reminder", reply["content"])
        self.assertEqual(self.icloud.requests, [])
        self.assertIsNone(run(self.calendar.on_system_prompt()))

    def test_the_system_prompt_points_reminders_at_the_calendar(self):
        self._connect()
        self.assertIn("calendar_add_reminder", run(self.calendar.on_system_prompt()))
        self._ok(run(self.calendar.add_reminder("Renew passport", date="2026-12-05")))
        self.assertIn("2026-12-05 (all day): Renew passport [in their iCloud calendar]",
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

    def _microsoft_ready(self):
        return True

    def _microsoft_accounts(self):
        return [dict(a) for a in self.accounts]

    async def _microsoft_api(self, account_id, method, path, params=None, body=None):
        self.calls.append((account_id, method, path, body))
        if path == "/me/calendars":
            return {"value": self.calendars}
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
        self.assertIn("2026-12-05 (all day): Renew passport [in their Outlook calendar]",
                      run(self.calendar.on_system_prompt()))
        self.assertIn("Outlook calendar \"Calendar\"", run(self.calendar.on_system_prompt()))

    def test_a_reminder_with_a_time_alerts_at_that_time(self):
        self._connect()
        self._ok(run(self.calendar.add_reminder("Call mom", date="2026-12-03", time="15:00")))
        body = self._posted()[3]
        self.assertEqual(body["start"]["dateTime"], "2026-12-03T20:00:00")
        self.assertFalse(self.calendar.events[0]["all_day"])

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
        # and Settings > Calendar says why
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


if __name__ == "__main__":
    unittest.main()
