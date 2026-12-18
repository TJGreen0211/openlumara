"""
the scheduler: one timer for the whole server.

jobs belong to an owner (a WebUI username, or None for the shared data that
single-user mode and the non-WebUI channels use) and live in
data/{owner}/scheduled_jobs.json. there are three kinds:

- reminder: a fixed message delivered at the time. no AI call
- task: an instruction the AI carries out in a chat, like a message the user typed
- handler: calls a function a module registered with register() (eg. check-ins)

clock times are in the owner's own timezone. every due job runs in its own task,
one at a time per owner, so one user's slow job never holds up anyone else's.
repeating jobs that were missed by more than the grace period (the server was
down) are skipped to their next time; one-off jobs always run, late if need be.

where results end up is the channel's business (Channel.scheduled_message /
Channel.scheduled_task): the WebUI puts them in chats, other channels push them.
"""
import core
import asyncio
import datetime
import os
import json
import re
import urllib.parse
import zoneinfo

import ulid

JOBS_FILE = "scheduled_jobs"
# what each run did (the Check-ins panel's Recent list): data/{owner}/scheduled_runs.json
RUNS_FILE = "scheduled_runs"
MAX_RUNS = 30
KINDS = ("reminder", "task", "handler")
DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAYS = [0, 1, 2, 3, 4]
EVERY_DAY = [0, 1, 2, 3, 4, 5, 6]

# a repeating job this late (the server was down) skips to its next time
DEFAULT_GRACE_MINUTES = 120
# shortest repeat interval, so a typo can't make a job run every second
MIN_INTERVAL_SECONDS = 60
# where the assistant's own work goes in the WebUI: repeating jobs' chats, the welcome
# chat that explains it all, and (later) check-in briefs. a category exists while it
# has chats, so a new repeating job brings it back after the user cleared it
CHECKINS_CATEGORY = "Check-ins"
WELCOME_FILE = "checkins"
# the old blocked_modules setting's default (core.config migrates a saved list to the
# approval policy below)
DEFAULT_BLOCKED_MODULES = ["host_shell", "shell", "file_manager", "http", "scheduler"]
# fork: what a scheduled run, which nobody is watching, may do (the scheduler module's
# approval_policy setting): module -> "allow", "ask" (the run waits for the user's OK) or
# "block" (an admin limit nothing overrides). An email or web page the AI reads could
# otherwise talk it into running commands or changing things. A module that isn't listed
# is allowed, except its tools marked @core.module.tool(approval=True), which ask
POLICY_VALUES = ("allow", "ask", "block")
DEFAULT_APPROVAL_POLICY = {name: "ask" for name in DEFAULT_BLOCKED_MODULES}
# what a module's call does, for the approval request ("Wants to send a web request")
MODULE_REASONS = {
    "host_shell": "run a command on the server",
    "shell": "run a command in the shell",
    "file_manager": "read or change files on the server",
    "http": "send a web request",
    "scheduler": "change your scheduled jobs",
}
# never allowed for good, even for one job: a command or a path can do anything
NO_STANDING_MODULES = ("shell", "host_shell", "file_manager")
# approvals: data/{owner}/scheduled_approvals.json
APPROVALS_FILE = "scheduled_approvals"
APPROVAL_TTL_SECONDS = 24 * 3600
# answered requests kept for the chat's approval card
MAX_RESOLVED_APPROVALS = 30
# a run that stopped at a call waiting for the user's OK, and how that request ended
NEEDS_APPROVAL = "needs approval"
PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"
EXPIRED = "expired"
CANCELLED = "cancelled"
# how long the scheduler waits on one AI task before moving on (the run continues)
RUN_WAIT_SECONDS = 1800
# a job's last_status while it runs, and once the scheduler stopped waiting for it
RUNNING = "running"
STILL_RUNNING = "still running"
# how much of a result a card shows
EXCERPT_CHARS = 140
# a task with nothing worth the user's attention answers this: the run stays in its chat
# and the run log, but sets no unread dot and sends no notification
QUIET_REPLY = "NOTHING_NEW"
QUIET = "quiet"
# statuses a run log entry can still change from
_OPEN_STATUSES = (RUNNING, STILL_RUNNING)
# the loop re-checks at least this often, to pick up clock changes and new owners
MAX_SLEEP_SECONDS = 3600


class ScheduleError(Exception):
    """a problem with a job's settings, worded for the user / AI"""


def approval_policy():
    """module -> allow / ask / block, from the scheduler module's approval_policy. Any
    value but exactly one of those three asks, and a setting that isn't a map makes every
    module ask (None): a mistake never lets a call through"""
    value = module_setting("approval_policy", None)
    if value is None:
        return dict(DEFAULT_APPROVAL_POLICY)
    if not isinstance(value, dict):
        return None
    return {str(name).strip().lower(): (rule if isinstance(rule, str) and rule in POLICY_VALUES else "ask")
            for name, rule in value.items()}


def standing_scope(module, tool, args) -> str:
    """what a standing approval covers besides the tool: for http, the method and host
    ("GET example.com"), so allowing one site's GET allows nothing else"""
    if module != "http":
        return ""
    method = tool[len("http_"):].upper() if tool.startswith("http_") else ""
    host = urllib.parse.urlsplit(str((args or {}).get("url") or "")).hostname or ""
    return f"{method} {host}".strip()


def _standing_label(tool, scope):
    return f"{tool} ({scope})" if scope else tool


class RunPolicy:
    """a scheduled run's approval policy (ExecutionContext.approvals): the admin's
    approval_policy for one run of one job, the job's standing approvals, and where a call
    that waits for the user's OK is saved. Only scheduled runs have one, so only they ask.

    can_ask is whether anyone can answer a request where this run is delivered (only the
    WebUI has Allow / Deny, and only for a user who can log in). Where nobody can, the old
    rules apply: a module set to `ask` is turned off, as blocked_modules did, and flagged
    tools run as they always did"""

    def __init__(self, scheduler, owner, job, run_id, manual=False, can_ask=True):
        self.scheduler = scheduler
        self.owner = owner or None
        self.job = dict(job or {})
        self.run_id = run_id
        self.manual = bool(manual)
        self.can_ask = bool(can_ask)
        self.policy = approval_policy()

    @property
    def blocked_modules(self) -> list:
        """the admin's `block` (and `ask` where nobody can answer): these modules' tools
        aren't even offered"""
        off = ("block",) if self.can_ask else ("block", "ask")
        return sorted(name for name, rule in (self.policy or {}).items() if rule in off)

    def rule(self, module):
        return "ask" if self.policy is None else self.policy.get(str(module or "").lower())

    def decide(self, name, entry, args):
        module = str((entry or {}).get("module") or "").lower()
        rule = self.rule(module)
        if not self.can_ask:
            # nobody could answer: never park a request that can only expire
            if rule is None:
                return "allow", ""
            if rule == "ask":
                rule = "block"
        if rule == "block":
            return "block", (f"The {module} module is turned off for scheduled runs. Do what you can "
                             "without it, and tell the user what you couldn't do.")
        if rule == "allow" or (rule is None and not (entry or {}).get("approval")):
            return "allow", ""
        reason = (entry or {}).get("reason") or MODULE_REASONS.get(module) or f"use the {module} module"
        label = self.scheduler.standing_match(self.owner, self.job.get("id"), module, name, args)
        if label:
            self.scheduler.note_standing(self.owner, self.run_id, label)
            return "allow", ""
        return "ask", reason

    def park(self, call, tool, module, args, reason, chat_id):
        return self.scheduler.park(self.owner, self.job, self.run_id, chat_id, call, tool, module, args,
                                   reason, manual=self.manual)


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _parse_time(value) -> datetime.datetime:
    moment = datetime.datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    # always utc: jobs are ordered by their next_run text
    return moment.astimezone(datetime.timezone.utc)


def module_setting(key, default=None):
    """a scheduler module setting. the engine runs even when that module is off"""
    return core.config.get("modules", "settings", "scheduler", key, default=default)


def asked_from(default_channel=None):
    """(channel name, chat id) of the conversation the current tool call came from, so a
    one-off job's result can go back there"""
    execution = core.current_execution.get()
    if execution is not None and execution.active:
        channel = execution.channel or default_channel
        return (channel.name if channel else None), execution.chat_id
    chat_id = None
    if default_channel is not None:
        try:
            chat_id = default_channel.context.chat.get("id")
        except Exception:
            chat_id = None
    return (default_channel.name if default_channel else None), chat_id


def user_timezone(owner):
    """the owner's timezone: the time module's explicit setting, else the zone their
    browser reported (data/{owner}/detected_timezone), else the server's own"""
    setting = core.config.get("modules", "settings", "time", "timezone", default="local")
    if setting and setting != "local":
        try:
            return zoneinfo.ZoneInfo(setting)
        except Exception:
            pass
    try:
        # user="" is the global data folder (single-user mode / other channels)
        path = core.get_data_path("detected_timezone", user=owner or "")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                detected = f.read().strip()
            if detected:
                return zoneinfo.ZoneInfo(detected)
    except Exception:
        pass
    return datetime.datetime.now().astimezone().tzinfo


# ---------------------------------------------------------------------------
# schedules ("when")
#   {"type": "once", "at": <iso utc>}
#   {"type": "daily", "time": "HH:MM", "days": [0..6]}   (0 = monday)
#   {"type": "every", "seconds": n, "start": <iso utc>}
#   fork: an "every" schedule may also have active hours, quiet the rest of the day:
#   {"type": "every", "seconds": n, "start": ..., "window": {"from": "HH:MM", "to": "HH:MM"},
#    "days": [0..6]}. It runs at `from` on each of `days` and every n seconds after it,
#   up to and including `to` (to <= from: the window ends the next day). `start` is unused
# ---------------------------------------------------------------------------
def _clock_minutes(text: str) -> int:
    hour, minute = (int(part) for part in text.split(":"))
    return hour * 60 + minute


def _window_bounds(when: dict, day: datetime.date, tz):
    """the window that opens on `day`, in utc: (start, end)"""
    window = when["window"]
    start_min, end_min = _clock_minutes(window["from"]), _clock_minutes(window["to"])
    start = datetime.datetime(day.year, day.month, day.day, start_min // 60, start_min % 60, tzinfo=tz)
    end_day = day + datetime.timedelta(days=1) if end_min <= start_min else day
    end = datetime.datetime(end_day.year, end_day.month, end_day.day, end_min // 60, end_min % 60, tzinfo=tz)
    return start.astimezone(datetime.timezone.utc), end.astimezone(datetime.timezone.utc)


def _next_in_window(when: dict, after: datetime.datetime, tz):
    seconds = int(when["seconds"])
    days = when.get("days") or EVERY_DAY
    local_day = after.astimezone(tz).date()
    # from yesterday: a window across midnight may still be open
    for offset in range(-1, 8):
        day = local_day + datetime.timedelta(days=offset)
        if day.weekday() not in days:
            continue
        start, end = _window_bounds(when, day, tz)
        if after < start:
            return start
        steps = int((after - start).total_seconds() // seconds) + 1
        candidate = start + datetime.timedelta(seconds=steps * seconds)
        if candidate <= end:
            return candidate
    return None


def window_times(when: dict, limit: int = 48) -> list:
    """fork: the clock times a windowed "every" schedule runs at in one window, eg.
    ['07:00', '09:00', ..., '21:00'] ([] for any other schedule)"""
    window = when.get("window") if when.get("type") == "every" else None
    if not window:
        return []
    start, end = _clock_minutes(window["from"]), _clock_minutes(window["to"])
    if end <= start:
        end += 24 * 60
    step = max(1, int(when["seconds"]) // 60)
    times = []
    minute = start
    while minute <= end and len(times) < limit:
        times.append(f"{(minute // 60) % 24:02d}:{minute % 60:02d}")
        minute += step
    return times


def next_run(when: dict, after: datetime.datetime, tz):
    """the first time strictly after `after` the schedule fires (aware, utc), or None"""
    kind = when.get("type")
    if kind == "once":
        at = _parse_time(when["at"])
        return at if at > after else None

    if kind == "every" and when.get("window"):
        return _next_in_window(when, after, tz)

    if kind == "every":
        start = _parse_time(when["start"])
        seconds = int(when["seconds"])
        if after < start:
            return start
        steps = int((after - start).total_seconds() // seconds) + 1
        return start + datetime.timedelta(seconds=steps * seconds)

    if kind == "daily":
        hour, minute = (int(part) for part in when["time"].split(":"))
        days = when.get("days") or EVERY_DAY
        local_day = after.astimezone(tz).date()
        for offset in range(8):
            day = local_day + datetime.timedelta(days=offset)
            if day.weekday() not in days:
                continue
            candidate = datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
            if candidate > after:
                return candidate.astimezone(datetime.timezone.utc)
        return None

    raise ScheduleError(f"Unknown schedule type '{kind}'.")


def describe(when: dict, tz) -> str:
    """the schedule in words, eg. 'weekdays at 07:30'"""
    kind = when.get("type")
    if kind == "once":
        local = _parse_time(when["at"]).astimezone(tz)
        return "once, " + local.strftime("%a %d %b at %H:%M")
    if kind == "every":
        seconds = int(when["seconds"])
        label = f"every {seconds} seconds"
        for unit, size in (("week", 604800), ("day", 86400), ("hour", 3600), ("minute", 60)):
            if seconds % size == 0:
                count = seconds // size
                label = f"every {unit}" if count == 1 else f"every {count} {unit}s"
                break
        window = when.get("window")
        if not window:
            return label
        label += f" from {window['from']} to {window['to']}"
        days = _days_label(when.get("days"))
        return label if days == "every day" else f"{label}, {days}"
    if kind == "daily":
        return f"{_days_label(when.get('days'))} at {when['time']}"
    return "unknown schedule"


def _days_label(days) -> str:
    days = sorted(days or EVERY_DAY)
    if days == EVERY_DAY:
        return "every day"
    if days == WEEKDAYS:
        return "weekdays"
    if days == [5, 6]:
        return "weekends"
    return ", ".join(DAY_NAMES[d].capitalize() for d in days)


def parse_duration(text: str) -> int:
    """'2h 30m' / '1d' / '45m' -> seconds"""
    total = 0
    units = {"w": 604800, "d": 86400, "h": 3600, "m": 60, "s": 1}
    found = re.findall(r"(\d+)\s*([wdhms])", (text or "").lower())
    if not found:
        raise ScheduleError("Give the duration like '45m', '2h 30m' or '1d'.")
    for value, unit in found:
        total += int(value) * units[unit]
    if total <= 0:
        raise ScheduleError("The duration must be more than zero.")
    return total


def parse_days(text: str) -> list:
    """'daily' / 'weekdays' / 'weekends' / 'mon,wed,fri' -> [0..6]"""
    text = (text or "").strip().lower()
    if not text or text in ("daily", "every day", "everyday", "all"):
        return list(EVERY_DAY)
    if text in ("weekdays", "weekday"):
        return list(WEEKDAYS)
    if text in ("weekends", "weekend"):
        return [5, 6]
    days = set()
    for part in re.split(r"[\s,]+", text):
        if not part:
            continue
        if part[:3] not in DAY_NAMES:
            raise ScheduleError(f"Unknown day '{part}'. Use mon, tue, wed, thu, fri, sat, sun, weekdays or daily.")
        days.add(DAY_NAMES.index(part[:3]))
    return sorted(days)


def parse_clock(text: str):
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text or "")
    if not match:
        raise ScheduleError("Give the time as HH:MM, eg. 07:30 or 15:00.")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise ScheduleError("That isn't a valid time of day.")
    return hour, minute


def build_when(now: datetime.datetime, tz, in_duration: str = "", at_time: str = "", on_date: str = "",
               days: str = "", repeat: bool = False, from_time: str = "", until_time: str = "") -> dict:
    """turns the AI tool's arguments into a schedule. exactly one of in_duration / at_time.
    fork: from_time and until_time give a repeating interval active hours (and then `days`)"""
    if bool(in_duration) == bool(at_time):
        raise ScheduleError("Give either in_duration (eg. '2h') or at_time (eg. '07:30'), not both.")
    windowed = bool((from_time or "").strip() or (until_time or "").strip())
    if windowed and not (in_duration and repeat):
        raise ScheduleError("Active hours (from_time, until_time) are for a job that repeats every in_duration.")

    if in_duration:
        seconds = parse_duration(in_duration)
        if repeat:
            if seconds < MIN_INTERVAL_SECONDS:
                raise ScheduleError("A repeating job can run at most once a minute.")
            start = now + datetime.timedelta(seconds=seconds)
            when = {"type": "every", "seconds": seconds, "start": start.isoformat()}
            if not windowed:
                if days and parse_days(days) != EVERY_DAY:
                    raise ScheduleError("To repeat on some days only, give the hours too (from_time and "
                                        "until_time), eg. 07:00 to 21:00.")
                return when
            if not (from_time or "").strip() or not (until_time or "").strip():
                raise ScheduleError("Give both ends of the active hours, eg. from 07:00 until 21:00.")
            if seconds >= 86400:
                raise ScheduleError("With active hours, repeat more often than once a day (or use a time of day).")
            start_h, start_m = parse_clock(from_time)
            end_h, end_m = parse_clock(until_time)
            if (start_h, start_m) == (end_h, end_m):
                raise ScheduleError("The active hours start and end at the same time.")
            when["window"] = {"from": f"{start_h:02d}:{start_m:02d}", "to": f"{end_h:02d}:{end_m:02d}"}
            when["days"] = parse_days(days)
            return when
        return {"type": "once", "at": (now + datetime.timedelta(seconds=seconds)).isoformat()}

    hour, minute = parse_clock(at_time)
    time_text = f"{hour:02d}:{minute:02d}"
    if repeat:
        if on_date:
            raise ScheduleError("A repeating job uses days, not a date.")
        return {"type": "daily", "time": time_text, "days": parse_days(days)}

    if on_date:
        try:
            day = datetime.date.fromisoformat(on_date.strip())
        except ValueError:
            raise ScheduleError("Give the date as YYYY-MM-DD.")
        at = datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)
        if at <= now:
            raise ScheduleError("That time has already passed.")
        return {"type": "once", "at": at.astimezone(datetime.timezone.utc).isoformat()}

    # the next time the clock shows at_time (on one of `days`, if given)
    first = next_run({"type": "daily", "time": time_text, "days": parse_days(days)}, now, tz)
    return {"type": "once", "at": first.isoformat()}


# ---------------------------------------------------------------------------
# the engine
# ---------------------------------------------------------------------------
class Scheduler:
    def __init__(self, manager, clock=utcnow):
        self.manager = manager
        self._clock = clock
        self._stores = {}       # owner -> StorageDict of {job id: job}
        self._run_logs = {}     # owner -> StorageList of runs, oldest first
        self._welcome = {}      # owner -> StorageDict: their Check-ins welcome chat state
        self._approvals = {}    # owner -> StorageDict of {approval id: request}
        self._handlers = {}     # handler name -> async fn(job) -> status text
        self._locks = {}        # owner -> asyncio.Lock: one job at a time per owner
        self._tasks = set()     # running job tasks
        self._loop_task = None
        self._wake = asyncio.Event()
        # called with (owner) after that owner's jobs change, eg. to refresh a UI
        self.listeners = []

    # -- lifecycle --
    def start(self):
        if self._loop_task is None:
            self._recovered = False
            self._loop_task = asyncio.create_task(self._loop())

    async def stop(self):
        tasks = [t for t in [self._loop_task, *self._tasks] if t is not None]
        self._loop_task = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def register(self, name: str, fn):
        """lets a module run its own jobs: kind 'handler' jobs with handler=name call
        `await fn(job)`, which returns a short status ('done', 'nothing new'...)"""
        self._handlers[name] = fn

    # -- storage --
    def _store(self, owner):
        owner = owner or None
        if owner not in self._stores:
            path = core.get_data_path(user=owner or "")
            self._stores[owner] = core.storage.StorageDict(JOBS_FILE, "json", path=path)
        return self._stores[owner]

    def welcome_state(self, owner):
        """the owner's Check-ins welcome chat: {"chat_id": ..., "dismissed": bool}.
        dismissed once they delete that chat or turn it off"""
        owner = owner or None
        if owner not in self._welcome:
            path = core.get_data_path(user=owner or "")
            self._welcome[owner] = core.storage.StorageDict(WELCOME_FILE, "json", path=path)
        return self._welcome[owner]

    def _owners(self):
        """None (shared) plus every user with a jobs or approvals file, plus anyone already
        loaded (a user whose last job is gone can still have a request waiting)"""
        owners = {None, *self._stores.keys(), *self._approvals.keys()}
        try:
            base = core.get_data_path(user="")
            for entry in os.listdir(base):
                files = (os.path.join(base, entry, f"{name}.json") for name in (JOBS_FILE, APPROVALS_FILE))
                if any(os.path.isfile(path) for path in files):
                    owners.add(entry)
        except OSError:
            pass
        return owners

    def run_log(self, owner):
        """the owner's last MAX_RUNS runs, oldest first. An explicit path like the jobs
        file (data/{owner}/scheduled_runs.json); nothing is written under --tmp"""
        owner = owner or None
        if owner not in self._run_logs:
            path = core.get_data_path(user=owner or "")
            self._run_logs[owner] = core.storage.StorageList(RUNS_FILE, "json", path=path)
        return self._run_logs[owner]

    def runs(self, owner) -> list:
        """the owner's runs, newest first"""
        return [dict(entry) for entry in reversed(self.run_log(owner)) if isinstance(entry, dict)]

    def _log_run(self, owner, entry):
        log = self.run_log(owner)
        log.append(entry)
        del log[:-MAX_RUNS]
        log.save()

    def forget_owner(self, owner):
        """a deleted user: drop their cached jobs (their data folder is gone)"""
        self._stores.pop(owner or None, None)
        self._run_logs.pop(owner or None, None)
        self._welcome.pop(owner or None, None)
        self._approvals.pop(owner or None, None)
        self._locks.pop(owner or None, None)
        self._wake.set()

    def _changed(self, owner):
        self._wake.set()
        for listener in list(self.listeners):
            try:
                result = listener(owner or None)
                if asyncio.iscoroutine(result):
                    task = asyncio.ensure_future(result)
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
            except Exception as e:
                core.log("scheduler", f"listener failed: {core.detail_error(e)}")

    def announce(self, owner, result):
        """fork: tells the modules one of the owner's jobs has something for them
        (Module.on_scheduled_result, eg. Web Push): run_id, job_id, title, status, chat_id,
        approval_id. Never the result's text: what modules send may show on a lock screen"""
        shown = {"run_id": result.get("run_id"), "job_id": result.get("job_id"),
                 "title": result.get("title") or "Check-in", "status": result.get("status"),
                 "chat_id": result.get("chat_id"), "approval_id": result.get("approval_id")}
        for module in list((getattr(self.manager, "modules", None) or {}).values()):
            hook = getattr(module, "on_scheduled_result", None)
            if hook is None:
                continue
            task = asyncio.ensure_future(self._announce_to(module, hook, owner or None, dict(shown)))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _announce_to(module, hook, owner, result):
        try:
            await hook(owner, result)
        except Exception as e:
            core.log("scheduler", f"{getattr(module, 'name', module)}: on_scheduled_result failed: "
                                  f"{core.detail_error(e)}")

    def now(self) -> datetime.datetime:
        """the engine's clock (tests replace it), for building a schedule it will check"""
        return self._clock()

    # -- jobs --
    def jobs(self, owner) -> list:
        """the owner's jobs, soonest first (paused ones last)"""
        def order(job):
            return (bool(job.get("paused")), job.get("next_run") or "9999")
        return sorted((dict(j) for j in self._store(owner).values()), key=order)

    def get(self, owner, job_id):
        job = self._store(owner).get(job_id)
        return dict(job) if job else None

    def add(self, owner, kind: str, text: str, when: dict, *, title: str = "", channel: str = None,
            chat_id: str = None, category: str = None, new_chat: bool = False, handler: str = None,
            data: dict = None, max_jobs: int = None) -> dict:
        if kind not in KINDS:
            raise ScheduleError(f"Unknown job kind '{kind}'.")
        if kind == "handler" and not handler:
            raise ScheduleError("A handler job needs a handler name.")
        if kind != "handler" and not (text or "").strip():
            raise ScheduleError("Say what the reminder or task is.")
        store = self._store(owner)
        if max_jobs and len(store) >= max_jobs:
            raise ScheduleError(f"You already have {len(store)} scheduled jobs, the most allowed. Remove some first.")

        tz = user_timezone(owner)
        now = self._clock()
        first = next_run(when, now, tz)
        if first is None:
            raise ScheduleError("That time has already passed.")
        job = {
            "id": str(ulid.ULID()),
            "owner": owner or None,
            "kind": kind,
            "title": (title or "").strip() or _default_title(kind, text),
            "text": (text or "").strip(),
            "when": when,
            "channel": channel,
            "chat_id": chat_id,
            "category": category,
            "new_chat": bool(new_chat),
            "handler": handler,
            "data": data or {},
            "paused": False,
            "next_run": first.isoformat(),
            "created": now.isoformat(),
            "last_run": None,
            "last_status": None,
            "runs": 0,
        }
        store[job["id"]] = job
        store.save()
        self._changed(owner)
        return dict(job)

    def update(self, owner, job_id, **fields) -> dict:
        """changes a job's title, text, when, chat_id or data (and works out its next run)"""
        store = self._store(owner)
        job = store.get(job_id)
        if job is None:
            raise ScheduleError("There's no scheduled job with that id.")
        allowed = {"title", "text", "when", "chat_id", "data", "category"}
        for key in fields:
            if key not in allowed:
                raise ScheduleError(f"Can't change '{key}'.")
        # standing approvals were given for the old instruction (a new title or time keeps them)
        if "text" in fields and str(fields["text"] or "").strip() != str(job.get("text") or "").strip():
            job.pop("standing", None)
        for key, value in fields.items():
            job[key] = value
        if "when" in fields and not job.get("paused"):
            first = next_run(job["when"], self._clock(), user_timezone(owner))
            if first is None:
                raise ScheduleError("That time has already passed.")
            job["next_run"] = first.isoformat()
        store.save()
        self._changed(owner)
        return dict(job)

    def pause(self, owner, job_id, paused: bool = True) -> dict:
        store = self._store(owner)
        job = store.get(job_id)
        if job is None:
            raise ScheduleError("There's no scheduled job with that id.")
        job["paused"] = bool(paused)
        if paused:
            self._cancel_approvals(owner, job_id)
        if not paused:
            # resume from now on: no burst of the runs it missed while paused
            first = next_run(job["when"], self._clock(), user_timezone(owner))
            if first is None:
                del store[job_id]
                store.save()
                self._changed(owner)
                raise ScheduleError("That one-off job's time passed while it was paused, so it was removed.")
            job["next_run"] = first.isoformat()
        store.save()
        self._changed(owner)
        return dict(job)

    def paused_all(self, owner) -> bool:
        """fork: whether the owner turned on "Pause repeating check-ins" (pause_all())"""
        return self.welcome_state(owner).get("paused_all") is not None

    def pause_all(self, owner, paused: bool = True) -> bool:
        """fork: the Check-ins panel's "Pause repeating check-ins", for a holiday: pauses each
        repeating job (one-off reminders still run, and a module's own jobs are left alone)
        and remembers which, so turning it off resumes only those, not the ones the user had
        paused themselves. Kept beside the welcome state (checkins.json). Returns the state"""
        owner = owner or None
        state = self.welcome_state(owner)
        if paused:
            ids = list(state.get("paused_all") or [])
            for job in self.jobs(owner):
                if job["kind"] != "handler" and job["when"].get("type") != "once" and not job.get("paused"):
                    self.pause(owner, job["id"], True)
                    ids.append(job["id"])
            state["paused_all"] = ids
        else:
            for job_id in state.get("paused_all") or []:
                job = self.get(owner, job_id)
                if job is not None and job.get("paused"):
                    self.pause(owner, job_id, False)
            state["paused_all"] = None
        state.save()
        self._changed(owner)
        return paused

    def remove(self, owner, job_id) -> bool:
        store = self._store(owner)
        if job_id not in store:
            return False
        self._cancel_approvals(owner, job_id)
        del store[job_id]
        store.save()
        self._changed(owner)
        return True

    def run_now(self, owner, job_id):
        """runs a job straight away, without moving its schedule"""
        if self.get(owner, job_id) is None:
            raise ScheduleError("There's no scheduled job with that id.")
        return self._spawn(owner, job_id, late=False, manual=True)

    # -- the timer --
    def _grace_seconds(self) -> float:
        try:
            return max(0.0, float(module_setting("missed_run_grace_minutes", DEFAULT_GRACE_MINUTES))) * 60
        except (TypeError, ValueError):
            return DEFAULT_GRACE_MINUTES * 60

    def check_due(self) -> float:
        """starts every due job and moves it to its next time. returns seconds until the
        next job is due (None: nothing scheduled)"""
        now = self._clock()
        soonest = None
        for owner in self._owners():
            # a request nobody answered ends before the job's next run starts
            wait = self._expire_approvals(owner, now)
            if wait is not None:
                soonest = wait if soonest is None else min(soonest, wait)
            store = self._store(owner)
            tz = None
            changed = False
            for job_id, job in list(store.items()):
                if job.get("paused") or not job.get("next_run"):
                    continue
                try:
                    due = _parse_time(job["next_run"])
                except (TypeError, ValueError):
                    continue
                if due > now:
                    wait = (due - now).total_seconds()
                    soonest = wait if soonest is None else min(soonest, wait)
                    continue

                late = (now - due).total_seconds()
                once = job["when"].get("type") == "once"
                if once:
                    # removed after it runs; cleared now so it can't start twice
                    job["next_run"] = None
                else:
                    tz = tz or user_timezone(owner)
                    following = next_run(job["when"], now, tz)
                    job["next_run"] = following.isoformat() if following else None
                    if following is not None:
                        wait = (following - now).total_seconds()
                        soonest = wait if soonest is None else min(soonest, wait)
                changed = True

                if not once and late > self._grace_seconds():
                    job["last_status"] = f"skipped: missed at {due.astimezone(tz).strftime('%a %H:%M')}"
                    job["last_result"] = ""
                    skipped_run = str(ulid.ULID())
                    self._log_run(owner, _run_entry(job, skipped_run, now, job["last_status"]))
                    core.log("scheduler", f"skipped job {job_id} ({late / 60:.0f} minutes late)")
                    self.announce(owner, {"run_id": skipped_run, "job_id": job_id, "title": job.get("title"),
                                          "status": "skipped", "chat_id": job.get("chat_id")})
                    continue
                self._spawn(owner, job_id, late=late > 60)
            if changed:
                store.save()
                self._changed(owner)
        return soonest

    async def _loop(self):
        while True:
            try:
                self._wake.clear()
                if not getattr(self, "_recovered", True):
                    self._recovered = True
                    self._recover_approvals()
                soonest = self.check_due()
                timeout = MAX_SLEEP_SECONDS if soonest is None else min(max(soonest, 0.05), MAX_SLEEP_SECONDS)
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as e:
                core.log("scheduler", f"error in the scheduler loop: {core.detail_error(e)}")
                await asyncio.sleep(5)

    def _spawn(self, owner, job_id, late=False, manual=False):
        task = asyncio.ensure_future(self._run(owner, job_id, late=late, manual=manual))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _run(self, owner, job_id, late=False, manual=False):
        owner = owner or None
        lock = self._locks.setdefault(owner, asyncio.Lock())
        async with lock:
            token = core.current_user.set(owner)
            try:
                job = self.get(owner, job_id)
                if job is None:
                    return None
                # the store a job lives in is its owner (delivery and set_chat key off job["owner"])
                job["owner"] = owner
                started = self._clock()
                run_id = str(ulid.ULID())
                self._start_run(owner, job_id, run_id, started)
                try:
                    outcome = await self._execute(owner, job, late, run_id, manual=manual)
                except ScheduleError as e:
                    outcome = f"error: {e}"
                except Exception as e:
                    core.log("scheduler", f"job {job_id} failed: {core.detail_error(e)}")
                    outcome = f"error: {type(e).__name__}"
                status, result = _outcome(outcome)

                if status == STILL_RUNNING:
                    # the run goes on; the channel calls finish_run() when it ends. It counts
                    # now, so a request it makes later mustn't count it again (park())
                    self._mark_still_running(owner, job_id, run_id, counted=True, notify=False)
                else:
                    self.finish_run(owner, run_id, status, result=result, job_id=job_id, notify=False)

                # a run waiting for the user's OK isn't over: it counts, and a one-off is
                # removed, once the request is answered and the run carried on (or it expired)
                if status != NEEDS_APPROVAL:
                    self._count_run(owner, job_id, manual, notify=False)
                # one update for the tabs, after the count (a one-off may be gone)
                self._changed(owner)
                return status
            finally:
                core.current_user.reset(token)

    def _count_run(self, owner, job_id, manual=False, notify=True):
        """a run of the job is over: count it, and remove a one-off (unless run by hand)"""
        store = self._store(owner)
        stored = store.get(job_id)
        if stored is None:
            return
        stored["runs"] = int(stored.get("runs") or 0) + 1
        if stored["when"].get("type") == "once" and not manual:
            del store[job_id]
        store.save()
        if notify:
            self._changed(owner)

    def _start_run(self, owner, job_id, run_id, started):
        """the job shows it's running from the moment it starts, and the run is logged"""
        store = self._store(owner)
        stored = store.get(job_id)
        if stored is None:
            return
        stored.update(last_run=started.isoformat(), last_run_id=run_id, last_status=RUNNING)
        store.save()
        self._log_run(owner, _run_entry(stored, run_id, started, RUNNING))
        self._changed(owner)

    def _log_entry(self, owner, run_id):
        return next((e for e in self.run_log(owner) if isinstance(e, dict) and e.get("id") == run_id), None)

    def _mark_still_running(self, owner, job_id, run_id, counted=False, notify=True):
        # a run that finished meanwhile keeps its result
        entry = self._log_entry(owner, run_id)
        if entry is not None and (entry.get("status") == RUNNING or counted):
            if entry.get("status") == RUNNING:
                entry["status"] = STILL_RUNNING
            if counted:
                entry["counted"] = True
            self.run_log(owner).save()
        store = self._store(owner)
        stored = store.get(job_id)
        if stored is not None and stored.get("last_run_id") == run_id and stored.get("last_status") == RUNNING:
            stored["last_status"] = STILL_RUNNING
            store.save()
        if notify:
            self._changed(owner)

    def finish_run(self, owner, run_id, status, result=None, job_id=None, chat_id=None, notify=True):
        """records how a run ended, in the run log and on its job. A task can end after
        the scheduler stopped waiting for it (and after a one-off job was removed), so the
        channel calls this from the run's own end as well; the first final status wins and
        later calls change nothing"""
        owner = owner or None
        status = str(status or "done")
        text = excerpt(result)
        store = self._store(owner)
        stored = store.get(job_id) if job_id else None
        if stored is None or stored.get("last_run_id") != run_id:
            stored = next((j for j in store.values() if j.get("last_run_id") == run_id), None)

        changed = False
        entry = self._log_entry(owner, run_id)
        if entry is not None and entry.get("status") in _OPEN_STATUSES:
            entry.update(status=status, result=text, finished=self._clock().isoformat())
            chat = chat_id or (stored or {}).get("chat_id")
            if chat:
                entry["chat_id"] = chat
            self.run_log(owner).save()
            changed = True
        if stored is not None and stored.get("last_status") in _OPEN_STATUSES:
            stored["last_status"] = status
            stored["last_result"] = text
            store.save()
            changed = True
        # a follow-up run after the user answered a request: that request is done
        changed = self._settle_followup(owner, run_id, status) or changed
        if changed and notify:
            self._changed(owner)
        return changed

    # -- running a job --
    async def _execute(self, owner, job, late, run_id=None, manual=False):
        if job["kind"] == "handler":
            fn = self._handlers.get(job.get("handler"))
            if fn is None:
                return f"error: nothing handles '{job.get('handler')}' (is its module turned on?)"
            return await fn(job)

        if job["kind"] == "reminder":
            text = job["text"]
            if late:
                due = _parse_time(job["when"]["at"]) if job["when"].get("type") == "once" else None
                if due is not None:
                    text += f"\n\n(This was due at {due.astimezone(user_timezone(owner)).strftime('%H:%M')}.)"
            await self.deliver(owner, job, f"Reminder: {text}", run_id=run_id)
            return {"status": "done", "result": job["text"]}

        return await self.run_task(owner, job, run_id=run_id, manual=manual)

    def channel_for(self, owner, job=None):
        """the channel a job's results go to. WebUI users only exist in the WebUI; shared
        jobs go back to the channel they were made in"""
        channels = self.manager.channels
        name = (job or {}).get("channel")
        if not owner and name and name in channels:
            return channels[name]
        if "webui" in channels:
            return channels["webui"]
        if name and name in channels:
            return channels[name]
        return next(iter(channels.values()), None)

    async def deliver(self, owner, job, text: str, run_id: str = None, status: str = "done"):
        """puts a message in front of the user (a reminder, or a module's own note).
        run_id is the run it belongs to, if any (a notification about it carries it), and
        status what its notification says (done, or expired for a request nobody answered)"""
        channel = self.channel_for(owner, job)
        if channel is None:
            raise ScheduleError("No channel is running to deliver it to.")
        if status == "done":
            await channel.scheduled_message(job, text, run_id=run_id)
        else:
            await channel.scheduled_message(job, text, run_id=run_id, status=status)

    async def run_task(self, owner, job, instruction: str = None, run_id: str = None, manual=False,
                       message=None, before=None):
        """has the AI carry out an instruction like a message the user typed, in the
        job's chat, under the approval policy (RunPolicy: the admin's `block` modules are
        left out, and an `ask` call waits for the user's OK). Returns a status, or
        {"status", "result"} with the start of the reply. message and before are a
        follow-up run's (after the user answered a request)"""
        channel = self.channel_for(owner, job)
        if channel is None:
            raise ScheduleError("No channel is running to do it in.")
        if message is None:
            text = instruction if instruction is not None else job["text"]
            message = {
                "role": "user",
                "content": (f"[Scheduled task: {job['title']}. This runs automatically; the user isn't watching, "
                            f"so don't ask them questions, just do it and report back. If you find nothing worth "
                            f"the user's attention this time, reply with exactly {QUIET_REPLY} and nothing else: "
                            f"the run is kept, but the user isn't notified.]\n\n{text}"),
                "_metadata": {"scheduled": {"job_id": job["id"], "title": job["title"]}},
            }
        can_ask = getattr(channel, "can_ask_approval", None)
        policy = RunPolicy(self, owner, job, run_id, manual=manual,
                           can_ask=can_ask(owner) if callable(can_ask) else True)
        kwargs = {"run_id": run_id, "approvals": policy}
        if before is not None:
            kwargs["before"] = before
        return await channel.scheduled_task(job, message, policy.blocked_modules, **kwargs)

    # -- approvals: a scheduled run's call that waits for the user's OK --
    # the run parks (its call's result says it's waiting, and the run ends), the request
    # is saved here, and the user's Allow or Deny starts a follow-up run in the job's chat.
    # Only scheduled runs ever ask: normal chats have no RunPolicy
    def _approval_store(self, owner):
        owner = owner or None
        if owner not in self._approvals:
            path = core.get_data_path(user=owner or "")
            self._approvals[owner] = core.storage.StorageDict(APPROVALS_FILE, "json", path=path)
        return self._approvals[owner]

    def approval(self, owner, approval_id):
        record = self._approval_store(owner).get(approval_id)
        return dict(record) if record else None

    def approvals(self, owner) -> list:
        """the owner's requests, newest first: waiting ones, and the last answered ones"""
        records = [dict(r) for r in self._approval_store(owner).values() if isinstance(r, dict)]
        return sorted(records, key=lambda r: r.get("created") or "", reverse=True)

    def pending_approvals(self, owner) -> list:
        return [r for r in self.approvals(owner) if r.get("status") == PENDING]

    def parked_for_run(self, owner, run_id):
        """the request a run stopped at, while it waits"""
        if not run_id:
            return None
        return next((r for r in self.pending_approvals(owner) if r.get("run_id") == run_id), None)

    def park(self, owner, job, run_id, chat_id, call, tool, module, args, reason, manual=False):
        """saves a call that waits for the user's OK. It expires after a day, or when the
        job next runs if that's sooner"""
        owner = owner or None
        now = self._clock()
        expires = now + datetime.timedelta(seconds=APPROVAL_TTL_SECONDS)
        live = self._store(owner).get((job or {}).get("id"))
        if live and live["when"].get("type") != "once" and live.get("next_run") and not live.get("paused"):
            following = _parse_time(live["next_run"])
            if following > now:
                expires = min(expires, following)
        snapshot = {k: v for k, v in dict(live or job or {}).items() if k != "standing"}
        function = (call or {}).get("function") or {}
        store = self._approval_store(owner)
        # a run that went on past RUN_WAIT_SECONDS was counted then (and a one-off removed):
        # its request, and any request after it in the same chain, mustn't count it again
        parent = next((r for r in store.values() if r.get("followup_run_id") == run_id), None)
        counted = bool((self._log_entry(owner, run_id) or {}).get("counted") or (parent or {}).get("counted"))
        record = {
            "id": str(ulid.ULID()),
            "owner": owner,
            "job_id": (job or {}).get("id"),
            "job": snapshot,
            "chat_id": chat_id,
            "run_id": run_id,
            "module": module,
            "tool": tool,
            # the call as the AI made it (maybe through tools_call), for the follow-up
            "call": {"function": {"name": function.get("name") or tool,
                                  "arguments": function.get("arguments") or json.dumps(args or {})}},
            "tool_call_id": (call or {}).get("id"),
            # the id the allowed call gets in the history, known before it runs: a restart
            # while it runs leaves it without a result, which the follow-up then adds
            "approved_call_id": "call_" + str(ulid.ULID()).lower(),
            "args": dict(args or {}),
            "reason": reason,
            "status": PENDING,
            "created": now.isoformat(),
            "expires": expires.isoformat(),
            "attempt": 0,
            "followup_run_id": None,
            "manual": bool(manual),
            "counted": counted,
            "done": False,
        }
        store[record["id"]] = record
        store.save()
        self._changed(owner)
        core.log("scheduler", f"a scheduled run waits for {owner or 'the user'}'s OK to run {tool}")
        return dict(record)

    def standing_allowed(self, owner, record) -> bool:
        """whether "Always allow for this job" is offered: a repeating job that still exists,
        and not a module where one call can do anything"""
        if not record or record.get("module") in NO_STANDING_MODULES:
            return False
        job = self._store(owner).get(record.get("job_id"))
        return job is not None and job["when"].get("type") != "once"

    def standing_match(self, owner, job_id, module, tool, args):
        """the label of the job's standing approval that covers this call, or None"""
        if module in NO_STANDING_MODULES or not job_id:
            return None
        job = self._store(owner).get(job_id)
        scope = standing_scope(module, tool, args)
        for item in (job or {}).get("standing") or []:
            if item.get("tool") == tool and (item.get("scope") or "") == scope:
                return item.get("label") or _standing_label(tool, scope)
        return None

    def note_standing(self, owner, run_id, label):
        """a standing approval let a call through in this run: the run log says so"""
        entry = self._log_entry(owner, run_id)
        if entry is None:
            return
        used = entry.setdefault("standing", [])
        if label not in used:
            used.append(label)
            self.run_log(owner).save()

    def revoke_standing(self, owner, job_id, label) -> dict:
        store = self._store(owner)
        job = store.get(job_id)
        if job is None:
            raise ScheduleError("That job doesn't exist any more.")
        kept = [item for item in job.get("standing") or [] if item.get("label") != label]
        if len(kept) == len(job.get("standing") or []):
            raise ScheduleError("That job doesn't always allow that.")
        if kept:
            job["standing"] = kept
        else:
            job.pop("standing", None)
        store.save()
        self._changed(owner)
        return dict(job)

    def _set_run_status(self, owner, run_id, status):
        """how a parked run's request ended, on its run log entry and its job"""
        entry = self._log_entry(owner, run_id)
        if entry is not None:
            entry["status"] = status
            self.run_log(owner).save()
        store = self._store(owner)
        job = next((j for j in store.values() if j.get("last_run_id") == run_id), None)
        if job is not None:
            job["last_status"] = status
            store.save()

    def decide_approval(self, owner, approval_id, allow: bool, always: bool = False) -> dict:
        """the user's answer to a request (the WebUI's Allow / Deny, for the logged-in user
        only). Single use. It records the answer and starts the follow-up run; the allowed
        call runs there, never here"""
        owner = owner or None
        store = self._approval_store(owner)
        record = store.get(approval_id)
        if record is None:
            raise ScheduleError("That request doesn't exist any more.")
        if record.get("status") != PENDING:
            raise ScheduleError("That request was already answered.")
        now = self._clock()
        if _parse_time(record["expires"]) <= now:
            self._expire(owner, record, now)
            raise ScheduleError("That request has expired.")
        record["status"] = APPROVED if allow else DENIED
        record["decided"] = now.isoformat()
        if allow and always and self.standing_allowed(owner, record):
            scope = standing_scope(record["module"], record["tool"], record.get("args"))
            label = _standing_label(record["tool"], scope)
            job = self._store(owner).get(record["job_id"])
            standing = job.setdefault("standing", [])
            if not any(item.get("label") == label for item in standing):
                standing.append({"tool": record["tool"], "scope": scope, "label": label, "created": now.isoformat()})
                self._store(owner).save()
            record["standing"] = label
        self._set_run_status(owner, record["run_id"], record["status"])
        if record.get("standing"):
            self.note_standing(owner, record["run_id"], record["standing"])
        record["attempt"] = int(record.get("attempt") or 0) + 1
        record["followup_run_id"] = str(ulid.ULID())
        store.save()
        self._changed(owner)
        self._spawn_followup(owner, record["id"], record["followup_run_id"])
        return dict(record)

    def _spawn_followup(self, owner, approval_id, followup_run_id):
        task = asyncio.ensure_future(self._run_followup(owner, approval_id, followup_run_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _followup_job(self, owner, record):
        """the job a follow-up runs for: as it is now, or as it was if it's gone (a one-off),
        in the chat the request was made in"""
        job = dict(self._store(owner).get(record.get("job_id")) or record.get("job") or {})
        job.update(owner=owner, new_chat=False)
        if record.get("chat_id"):
            job["chat_id"] = record["chat_id"]
        job.setdefault("id", record.get("job_id"))
        job.setdefault("title", "Scheduled")
        job.setdefault("kind", "task")
        job.setdefault("when", {"type": "once"})
        return job

    @staticmethod
    def _followup_message(job, record, outcome):
        """what the follow-up tells the AI: allowed (the result is above), declined,
        interrupted (a restart came while the call ran: it may have run) or too_late (the
        server came back after the request's time ran out: it didn't run)"""
        tool = record.get("tool") or "the tool"
        if outcome == "allowed":
            note, label = f"The user allowed {tool}, and its result is above. Carry on with the task.", "Allowed"
        elif outcome == "interrupted":
            note = (f"The user allowed {tool}, but the server restarted while it was running, so it may or may "
                    "not have run. Don't run it again: carry on without it, and tell the user to check.")
            label = "Allowed, interrupted by a restart"
        elif outcome == "too_late":
            note = (f"The user allowed {tool}, but the server was down until after the request's time ran out, "
                    "so it didn't run. Carry on with the task without it, and say what you couldn't do.")
            label = "Allowed, too late to run"
        else:
            note = (f"The user declined {tool}, so it didn't run. Carry on with the task without it, "
                    "and say what you couldn't do.")
            label = "Declined"
        return {
            "role": "user",
            "content": f"[Scheduled task: {job['title']}. {note}]\n\n{label}: {tool}",
            # not the user speaking (the memory module's outside-content check looks past it)
            "_metadata": {"scheduled": {"job_id": job.get("id"), "title": job["title"]}, "approval_followup": True},
        }

    async def _run_followup(self, owner, approval_id, followup_run_id):
        """carries on after the user answered: a new run in the job's chat, which runs the
        allowed call first (inside its own execution) and then tells the AI what was decided.
        It doesn't move the job's next run. One at a time per owner, like every run"""
        owner = owner or None
        lock = self._locks.setdefault(owner, asyncio.Lock())
        async with lock:
            token = core.current_user.set(owner)
            try:
                record = self._approval_store(owner).get(approval_id)
                if (record is None or record.get("done") or record.get("followup_run_id") != followup_run_id
                        or record.get("status") not in (APPROVED, DENIED)):
                    return None
                record = dict(record)
                job = self._followup_job(owner, record)
                now = self._clock()
                live = self._store(owner).get(record.get("job_id"))
                if live is not None:
                    live.update(last_run=now.isoformat(), last_run_id=followup_run_id, last_status=RUNNING)
                    self._store(owner).save()
                self._log_run(owner, _run_entry(job, followup_run_id, now, RUNNING))
                self._changed(owner)

                allowed = record["status"] == APPROVED

                async def run_allowed_call(channel):
                    # the follow-up's first step, inside its execution: the allowed call.
                    # Marked started first: if the server dies while it runs, it never runs again
                    self._mark_call(owner, approval_id, "call_started")
                    try:
                        await channel.tc_manager.run_approved(record)
                    finally:
                        self._mark_call(owner, approval_id, "call_done")

                async def close_interrupted_call(channel):
                    # the call the restart cut off keeps its place in the history, with a result
                    await channel.tc_manager.close_interrupted_call(
                        record.get("approved_call_id"), "The server restarted while this was running: "
                                                        "it may or may not have run.")

                before = None
                if not allowed:
                    outcome = "declined"
                elif record.get("call_done"):
                    outcome = "allowed"
                elif record.get("call_started"):
                    outcome, before = "interrupted", close_interrupted_call
                elif int(record.get("attempt") or 0) > 1 and _parse_time(record["expires"]) <= now:
                    # carried on after a restart, too late: a call allowed yesterday mustn't run today
                    outcome = "too_late"
                else:
                    outcome, before = "allowed", run_allowed_call
                message = self._followup_message(job, record, outcome)
                try:
                    outcome = await self.run_task(owner, job, run_id=followup_run_id, manual=record.get("manual"),
                                                  message=message, before=before)
                except ScheduleError as e:
                    outcome = f"error: {e}"
                except Exception as e:
                    core.log("scheduler", f"the follow-up of request {approval_id} failed: {core.detail_error(e)}")
                    outcome = f"error: {type(e).__name__}"
                status, result = _outcome(outcome)
                if status == STILL_RUNNING:
                    self._mark_still_running(owner, record.get("job_id"), followup_run_id)
                else:
                    self.finish_run(owner, followup_run_id, status, result=result, job_id=record.get("job_id"))
                return status
            finally:
                core.current_user.reset(token)

    def _mark_call(self, owner, approval_id, key):
        """call_started / call_done on a request: a follow-up resumed after a restart never
        runs a call that started (it may have run)"""
        store = self._approval_store(owner)
        record = store.get(approval_id)
        if record is not None and not record.get(key):
            record[key] = True
            store.save()

    def _settle_followup(self, owner, run_id, status) -> bool:
        """a follow-up run ended: its request is done. The job's run counts (and a one-off
        goes) once the chain ends, not when the follow-up parked at another request"""
        store = self._approval_store(owner)
        record = next((r for r in store.values() if r.get("followup_run_id") == run_id and not r.get("done")), None)
        if record is None:
            return False
        record["done"] = True
        record["resolved"] = self._clock().isoformat()
        self._prune_approvals(store)
        store.save()
        if status != NEEDS_APPROVAL and not record.get("counted"):
            self._count_run(owner, record.get("job_id"), record.get("manual"), notify=False)
        return True

    @staticmethod
    def _prune_approvals(store):
        done = sorted((r for r in store.values() if r.get("done")), key=lambda r: r.get("created") or "")
        for record in done[:-MAX_RESOLVED_APPROVALS] if len(done) > MAX_RESOLVED_APPROVALS else []:
            store.pop(record["id"], None)

    def _expire(self, owner, record, now):
        """nobody answered in time: the call never runs. The chat says so (with a dot),
        the run log says expired, and a one-off it held back is removed"""
        store = self._approval_store(owner)
        record.update(status=EXPIRED, done=True, resolved=now.isoformat())
        self._prune_approvals(store)
        store.save()
        self._set_run_status(owner, record.get("run_id"), EXPIRED)
        job = self._followup_job(owner, record)
        text = (f"The request to run {record.get('tool')} for \"{job['title']}\" expired without an answer, "
                "so it didn't run.")
        task = asyncio.ensure_future(self._deliver_quietly(owner, job, text, record.get("run_id")))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if not record.get("counted"):
            self._count_run(owner, record.get("job_id"), record.get("manual"), notify=False)
        self._changed(owner)

    async def _deliver_quietly(self, owner, job, text, run_id=None):
        # the run it belongs to, so its notification replaces the "Needs your OK" one
        try:
            await self.deliver(owner, job, text, run_id=run_id, status=EXPIRED)
        except Exception as e:
            core.log("scheduler", f"couldn't post an expired request: {core.detail_error(e)}")

    def _expire_approvals(self, owner, now):
        """expires the owner's unanswered requests that are due; seconds until the next one"""
        soonest = None
        for record in list(self._approval_store(owner).values()):
            if record.get("status") != PENDING:
                continue
            try:
                expires = _parse_time(record["expires"])
            except (KeyError, TypeError, ValueError):
                expires = now
            if expires <= now:
                self._expire(owner, record, now)
            else:
                wait = (expires - now).total_seconds()
                soonest = wait if soonest is None else min(soonest, wait)
        return soonest

    def _cancel_approvals(self, owner, job_id):
        """the job was paused or deleted: its waiting requests are cancelled (no Stop on a
        parked run: it already ended)"""
        store = self._approval_store(owner)
        now = self._clock().isoformat()
        cancelled = False
        for record in store.values():
            if record.get("job_id") == job_id and record.get("status") == PENDING:
                record.update(status=CANCELLED, done=True, resolved=now)
                self._set_run_status(owner, record.get("run_id"), CANCELLED)
                cancelled = True
        if cancelled:
            store.save()

    def _recover_approvals(self):
        """after a restart: an answered request whose follow-up never finished carries on
        once (attempt and the follow-up run id guard it); a second failure gives up. Waiting
        requests stay waiting until they expire"""
        for owner in self._owners():
            store = self._approval_store(owner)
            changed = False
            for record in store.values():
                if record.get("done") or record.get("status") not in (APPROVED, DENIED):
                    continue
                if int(record.get("attempt") or 0) >= 2:
                    record.update(done=True, resolved=self._clock().isoformat())
                    self._set_run_status(owner, record.get("followup_run_id") or record.get("run_id"),
                                         "error: couldn't carry on after a restart")
                else:
                    record["attempt"] = int(record.get("attempt") or 0) + 1
                    record["followup_run_id"] = str(ulid.ULID())
                    self._spawn_followup(owner, record["id"], record["followup_run_id"])
                changed = True
            if changed:
                store.save()
                self._changed(owner)

    def approval_view(self, owner, record, tz=None) -> dict:
        """a request as the WebUI shows it: the whole call, never cut"""
        tz = tz or user_timezone(owner)
        args = record.get("args") or {}

        def local(value):
            try:
                return _parse_time(value).astimezone(tz).strftime("%a %d %b, %H:%M")
            except (TypeError, ValueError):
                return ""
        return {
            "id": record["id"],
            "job_id": record.get("job_id"),
            "title": (record.get("job") or {}).get("title") or "Scheduled task",
            "tool": record.get("tool"),
            "module": record.get("module"),
            "reason": record.get("reason") or "",
            # the request in a line, with what it touches (url, path, command ...)
            "summary": approval_summary(record),
            "args": args,
            "status": record.get("status"),
            "done": bool(record.get("done")),
            "standing": record.get("standing") or "",
            "standing_allowed": record.get("status") == PENDING and self.standing_allowed(owner, record),
            "standing_label": _standing_label(record.get("tool"),
                                              standing_scope(record.get("module"), record.get("tool") or "", args)),
            "chat_id": record.get("chat_id"),
            "run_id": record.get("run_id"),
            "created_text": local(record.get("created")),
            "expires_text": local(record.get("expires")),
        }

    def set_chat(self, owner, job_id, chat_id):
        """remembers the chat a job's results go to (the WebUI makes one when needed)"""
        store = self._store(owner)
        job = store.get(job_id)
        if job is not None and job.get("chat_id") != chat_id:
            job["chat_id"] = chat_id
            store.save()
            # the run that made the chat can be opened from Recent while it runs
            entry = self._log_entry(owner, job.get("last_run_id"))
            if entry is not None and not entry.get("chat_id"):
                entry["chat_id"] = chat_id
                self.run_log(owner).save()
            self._changed(owner)


def job_view(job: dict, tz) -> dict:
    """a job as the UI and the AI see it: times in the owner's timezone, in words"""
    def local(value, fmt="%a %d %b, %H:%M"):
        if not value:
            return None
        try:
            return _parse_time(value).astimezone(tz).strftime(fmt)
        except (TypeError, ValueError):
            return None

    return {
        "id": job["id"],
        "kind": job["kind"],
        "title": job.get("title") or "",
        "text": job.get("text") or "",
        "schedule": describe(job["when"], tz),
        "repeats": job["when"].get("type") != "once",
        "paused": bool(job.get("paused")),
        "next_run": job.get("next_run"),
        "next_run_text": None if job.get("paused") else local(job.get("next_run")),
        "last_run_text": local(job.get("last_run")),
        "last_status": job.get("last_status"),
        "last_result": job.get("last_result") or "",
        "chat_id": job.get("chat_id"),
        "category": job.get("category"),
        "handler": job.get("handler"),
        # fork: calls the user always allows for this job (revoked on its card)
        "standing": [item.get("label") for item in job.get("standing") or [] if item.get("label")],
    }


def excerpt(text, limit: int = EXCERPT_CHARS) -> str:
    """the start of a result, on one line, for a card"""
    if isinstance(text, list):
        text = " ".join(part.get("text", "") for part in text if isinstance(part, dict))
    words = " ".join(str(text or "").split())
    if len(words) <= limit:
        return words
    return words[:limit - 1].rstrip() + "…"


def is_quiet(reply) -> bool:
    """whether a task's reply is the quiet answer (QUIET_REPLY, maybe in quotes or bold)"""
    if not isinstance(reply, str):
        return False
    return reply.strip().strip("*_`\"'.! \n").upper() == QUIET_REPLY


def _run_entry(job, run_id, when, status) -> dict:
    """a run log entry: what ran, when, how it went and where its result is"""
    return {
        "id": run_id,
        "job_id": job.get("id"),
        "title": job.get("title") or "",
        "kind": job.get("kind"),
        "repeats": (job.get("when") or {}).get("type") != "once",
        "time": when.isoformat(),
        "finished": None,
        "status": status,
        "chat_id": job.get("chat_id"),
        "result": "",
    }


def run_view(entry: dict, tz, now=None) -> dict:
    """a run as the Check-ins panel's Recent list shows it, times in the owner's zone"""
    try:
        moment = _parse_time(entry.get("time")).astimezone(tz)
    except (TypeError, ValueError):
        moment = None
    today = (now or utcnow()).astimezone(tz).date()
    if moment is None:
        time_text = ""
    elif moment.date() == today:
        time_text = moment.strftime("%H:%M")
    elif (today - moment.date()).days < 7:
        time_text = moment.strftime("%a %H:%M")
    else:
        time_text = moment.strftime("%d %b")
    return {
        "id": entry.get("id"),
        "job_id": entry.get("job_id"),
        "title": entry.get("title") or "",
        "kind": entry.get("kind"),
        "repeats": bool(entry.get("repeats")),
        "time": entry.get("time"),
        "time_text": time_text,
        "status": entry.get("status") or "",
        "result": entry.get("result") or "",
        "chat_id": entry.get("chat_id"),
    }


def approval_summary(record) -> str:
    """a waiting request in a line, for a card and the run log ("Wants to send a web
    request: http_get https://example.com/feed")"""
    args = record.get("args") or {}
    detail = ""
    for key in ("command", "cmd", "url", "path", "title", "name", "to"):
        if args.get(key):
            detail = f" {args[key]}"
            break
    return excerpt(f"Wants to {record.get('reason') or 'run a tool'}: {record.get('tool')}{detail}")


def _outcome(outcome):
    """(status, result) from what running a job returned: a status, or a dict"""
    if isinstance(outcome, dict):
        return str(outcome.get("status") or "done"), outcome.get("result")
    return str(outcome or "done"), None


def _default_title(kind, text):
    words = (text or "").strip().split()
    title = " ".join(words[:6])
    if len(words) > 6:
        title += "…"
    return title or ("Reminder" if kind == "reminder" else "Scheduled task")
