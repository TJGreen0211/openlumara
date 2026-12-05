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
import re
import zoneinfo

import ulid

JOBS_FILE = "scheduled_jobs"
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
# a scheduled AI run nobody is watching can't use these modules: an email or web
# page it reads could otherwise talk it into running commands or writing files
DEFAULT_BLOCKED_MODULES = ["unsafe_shell", "sandboxed_shell", "file_manager", "http", "scheduler"]
# how long the scheduler waits on one AI task before moving on (the run continues)
RUN_WAIT_SECONDS = 1800
# the loop re-checks at least this often, to pick up clock changes and new owners
MAX_SLEEP_SECONDS = 3600


class ScheduleError(Exception):
    """a problem with a job's settings, worded for the user / AI"""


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
# ---------------------------------------------------------------------------
def next_run(when: dict, after: datetime.datetime, tz):
    """the first time strictly after `after` the schedule fires (aware, utc), or None"""
    kind = when.get("type")
    if kind == "once":
        at = _parse_time(when["at"])
        return at if at > after else None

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
        for unit, size in (("week", 604800), ("day", 86400), ("hour", 3600), ("minute", 60)):
            if seconds % size == 0:
                count = seconds // size
                return f"every {unit}" if count == 1 else f"every {count} {unit}s"
        return f"every {seconds} seconds"
    if kind == "daily":
        days = sorted(when.get("days") or EVERY_DAY)
        if days == EVERY_DAY:
            label = "every day"
        elif days == WEEKDAYS:
            label = "weekdays"
        elif days == [5, 6]:
            label = "weekends"
        else:
            label = ", ".join(DAY_NAMES[d].capitalize() for d in days)
        return f"{label} at {when['time']}"
    return "unknown schedule"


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
               days: str = "", repeat: bool = False) -> dict:
    """turns the AI tool's arguments into a schedule. exactly one of in_duration / at_time"""
    if bool(in_duration) == bool(at_time):
        raise ScheduleError("Give either in_duration (eg. '2h') or at_time (eg. '07:30'), not both.")

    if in_duration:
        seconds = parse_duration(in_duration)
        if repeat:
            if seconds < MIN_INTERVAL_SECONDS:
                raise ScheduleError("A repeating job can run at most once a minute.")
            start = now + datetime.timedelta(seconds=seconds)
            return {"type": "every", "seconds": seconds, "start": start.isoformat()}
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
        self._welcome = {}      # owner -> StorageDict: their Check-ins welcome chat state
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
        """None (shared) plus every user with a jobs file, plus anyone already loaded"""
        owners = {None, *self._stores.keys()}
        try:
            base = core.get_data_path(user="")
            for entry in os.listdir(base):
                if os.path.isfile(os.path.join(base, entry, f"{JOBS_FILE}.json")):
                    owners.add(entry)
        except OSError:
            pass
        return owners

    def forget_owner(self, owner):
        """a deleted user: drop their cached jobs (their data folder is gone)"""
        self._stores.pop(owner or None, None)
        self._welcome.pop(owner or None, None)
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
        for key, value in fields.items():
            if key not in allowed:
                raise ScheduleError(f"Can't change '{key}'.")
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

    def remove(self, owner, job_id) -> bool:
        store = self._store(owner)
        if job_id not in store:
            return False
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
                    core.log("scheduler", f"skipped job {job_id} ({late / 60:.0f} minutes late)")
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
                try:
                    status = await self._execute(owner, job, late)
                except ScheduleError as e:
                    status = f"error: {e}"
                except Exception as e:
                    core.log("scheduler", f"job {job_id} failed: {core.detail_error(e)}")
                    status = f"error: {type(e).__name__}"

                store = self._store(owner)
                stored = store.get(job_id)
                if stored is not None:
                    stored["last_run"] = started.isoformat()
                    stored["last_status"] = status or "done"
                    stored["runs"] = int(stored.get("runs") or 0) + 1
                    if stored["when"].get("type") == "once" and not manual:
                        del store[job_id]
                    store.save()
                    self._changed(owner)
                return status
            finally:
                core.current_user.reset(token)

    # -- running a job --
    async def _execute(self, owner, job, late):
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
            await self.deliver(owner, job, f"Reminder: {text}")
            return "done"

        return await self.run_task(owner, job)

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

    def blocked_modules(self) -> list:
        blocked = module_setting("blocked_modules", DEFAULT_BLOCKED_MODULES)
        return list(blocked) if isinstance(blocked, list) else list(DEFAULT_BLOCKED_MODULES)

    async def deliver(self, owner, job, text: str):
        """puts a message in front of the user (a reminder, or a module's own note)"""
        channel = self.channel_for(owner, job)
        if channel is None:
            raise ScheduleError("No channel is running to deliver it to.")
        await channel.scheduled_message(job, text)

    async def run_task(self, owner, job, instruction: str = None) -> str:
        """has the AI carry out an instruction like a message the user typed, in the
        job's chat, without the tools in blocked_modules()"""
        channel = self.channel_for(owner, job)
        if channel is None:
            raise ScheduleError("No channel is running to do it in.")
        text = instruction if instruction is not None else job["text"]
        message = {
            "role": "user",
            "content": (f"[Scheduled task: {job['title']}. This runs automatically; the user isn't watching, "
                        f"so don't ask them questions, just do it and report back.]\n\n{text}"),
            "_metadata": {"scheduled": {"job_id": job["id"], "title": job["title"]}},
        }
        return await channel.scheduled_task(job, message, self.blocked_modules())

    def set_chat(self, owner, job_id, chat_id):
        """remembers the chat a job's results go to (the WebUI makes one when needed)"""
        store = self._store(owner)
        job = store.get(job_id)
        if job is not None and job.get("chat_id") != chat_id:
            job["chat_id"] = chat_id
            store.save()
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
        "chat_id": job.get("chat_id"),
        "category": job.get("category"),
        "handler": job.get("handler"),
    }


def _default_title(kind, text):
    words = (text or "").strip().split()
    title = " ".join(words[:6])
    if len(words) > 6:
        title += "…"
    return title or ("Reminder" if kind == "reminder" else "Scheduled task")
