import datetime
from typing import Optional

import core
import channels.webui.api as webui


class Scheduler(core.module.Module):
    """Reminders and tasks the AI runs at set times, once or on repeat. One-off jobs come back \
to the chat you asked in; repeating ones get a chat of their own in Check-ins. Times are in your \
own timezone. The sidebar's Check-ins panel is the one place for everything the assistant does \
on its own: it lists schedules and holds the welcome switch."""
    category = "core"

    settings = {
        "checkins_welcome": {
            "default": True,
            "description": "Give each user a chat in Check-ins that walks them through what the assistant can do "
                           "on its own. Users can delete it or turn off the welcome switch at the bottom of the "
                           "sidebar's Check-ins panel."
        },
        "insert_system_prompt": {
            "default": True,
            "description": "Tell the AI about the user's scheduled jobs, so it can mention and manage them "
                           "without looking them up first."
        },
        "allow_recurring_jobs": {
            "default": True,
            "description": "Let the AI set up repeating reminders and tasks."
        },
        "max_jobs_per_user": {
            "type": "number",
            "default": 50,
            "min": 1,
            "max": 500,
            "step": 1,
            "description": "The most scheduled jobs one user can have."
        },
        "missed_run_grace_minutes": {
            "type": "number",
            "default": core.scheduler.DEFAULT_GRACE_MINUTES,
            "min": 0,
            "max": 1440,
            "step": 15,
            "description": "If the server was off when a repeating job was due, it still runs when the server "
                           "comes back within this many minutes. After that it waits for its next time. One-off "
                           "jobs always run, late if need be."
        },
        "approval_policy": {
            "type": "object",
            "default": dict(core.scheduler.DEFAULT_APPROVAL_POLICY),
            "description": "What scheduled tasks may do with each module, as module name: allow, ask or block. "
                           "Nobody is watching those runs, so an email or web page the AI reads could try to "
                           "talk it into running commands or changing things. 'ask' stops the run until the "
                           "user allows or declines the call in its chat; 'block' leaves the module out, and "
                           "users can't change that. A module not listed is allowed, except tools that change "
                           "things (calendar events, drafts, deletes), which ask. Any other value counts as "
                           "ask. Normal chats never ask."
        },
    }

    @property
    def _engine(self):
        return self.manager.scheduler

    def _owner(self):
        return core.current_user.get() or None

    def _view(self, job):
        return core.scheduler.job_view(job, core.scheduler.user_timezone(self._owner()))

    def _task_examples(self) -> list:
        """the tasks the welcome chat suggests and the Check-ins panel offers as starters,
        from the modules that are turned on. again/once/what are the welcome chat's words;
        the rest fills the job form (days for the repeating one, a weekday for the one-off:
        0 is Monday, None the next day)"""
        modules = self.manager.modules
        examples = []
        mail, calendar = "mail" in modules, "calendar" in modules
        if mail or calendar:
            # fork: a morning brief, from what this server can read
            what = {(True, True): "go through my email and today's calendar, and tell me what needs me today.",
                    (True, False): "go through my email and tell me what needs me today.",
                    (False, True): "tell me what my day looks like and what needs me today."}[(mail, calendar)]
            examples.append({"again": "Every morning at 7:30", "once": "Tomorrow at 7:30", "what": what,
                             "label": "Morning brief", "time": "07:30", "days": "", "weekday": None})
        if mail and self.config.get("allow_recurring_jobs", True):
            # fork: a check every few hours that stays quiet (NOTHING_NEW) unless something
            # needs the user. Repeating only: once, it's just an inbox check
            examples.append({"again": "Every 3 hours from 8:00 to 20:00", "once": "",
                             "what": "check my email for anything new that needs me soon, and only tell me if "
                             "something does.",
                             "label": "Inbox watch", "mode": "relative", "duration": "3h", "time": "",
                             "days": "", "weekday": None, "window": ("08:00", "20:00")})
        if "web_search" in modules:
            examples.append({"again": "Every Monday at 9", "once": "On Monday at 9",
                             "what": "find this week's news about electric cars and summarise it.",
                             "label": "Weekly news", "time": "09:00", "days": "mon", "weekday": 0})
        if not examples:
            examples.append({"again": "Every Friday at 5pm", "once": "On Friday at 5pm",
                             "what": "help me plan next week.",
                             "label": "Plan next week", "time": "17:00", "days": "fri", "weekday": 4})
        return examples

    def _starters(self, owner) -> list:
        """fork: the Check-ins panel's starter chips (the welcome chat's examples), each the
        job form's fields. A one-off gets the date its words mean, in the owner's timezone"""
        repeating = bool(self.config.get("allow_recurring_jobs", True))
        today = self._engine.now().astimezone(core.scheduler.user_timezone(owner)).date()

        def form(label, kind, text, time, days="", weekday=None, recurring=repeating, date=None, mode="clock",
                 duration="", window=None):
            if date is None and not recurring and mode == "clock":
                ahead = 1 if weekday is None else ((weekday - today.weekday()) % 7 or 7)
                date = (today + datetime.timedelta(days=ahead)).isoformat()
            return {"label": label, "kind": kind, "title": label, "text": text[:1].upper() + text[1:],
                    "recurring": recurring, "mode": mode, "time": time, "duration": duration,
                    "days": days if recurring else "", "date": "" if recurring else (date or ""),
                    "window": bool(window and recurring), "from": window[0] if window else "",
                    "until": window[1] if window else ""}

        starters = [form("Call the dentist", "reminder", "call the dentist", "15:00", recurring=False, date="")]
        if repeating:
            starters.append(form("Stand-up", "reminder", "post my standup", "09:00", days="weekdays"))
        starters += [form(ex["label"], "task", ex["what"], ex["time"], ex["days"], ex["weekday"],
                          mode=ex.get("mode", "clock"), duration=ex.get("duration", ""), window=ex.get("window"))
                     for ex in self._task_examples()]
        return starters

    def _welcome_text(self) -> str:
        """the Check-ins welcome chat's message: what this server's assistant can do on a
        schedule, from the modules that are actually turned on"""
        modules = self.manager.modules
        repeating = self.config.get("allow_recurring_jobs", True)
        lines = [
            "**Check-ins** is one panel. I keep everything I do on my own in Check-ins. Here's what I can do:",
            "",
            "**Remind you.** Just ask, in any chat:",
            '- "Remind me to call the dentist at 3pm."',
        ]
        if repeating:
            lines.append('- "Every weekday at 9:00, remind me to post my standup."')
        lines += ["", "**Do things at set times and report back.** I carry them out with my tools while you're "
                      "away, then leave you the results:"]
        lines += [f'- "{ex["again"] if repeating else ex["once"]}, {ex["what"]}"' for ex in self._task_examples()]
        if "calendar" in modules:
            window = core.config.get("modules", "settings", "calendar", "notification_window", default=30)
            lines += ["", f'**Keep your calendar.** "Add lunch with Sam on Friday at 12:30" and I\'ll remind you '
                          f"{window} minutes before."]
            connected = getattr(modules["calendar"], "_connected", lambda: None)()
            if connected:
                name = "Outlook" if connected.get("provider") == "outlook" else "iCloud"
                lines += ["", f"**Reminders in your calendar.** Your {name} calendar is connected, so \"remind me "
                              "to...\" goes straight into it, with an alert at 9 AM that day, or at the time if you "
                              "give one."]
            else:
                lines += ["", "**Get reminders on your phone or in Outlook.** Connect your iCloud or Outlook "
                              "calendar in the sidebar's Calendar tab and \"remind me to...\" goes straight into "
                              "it, with an alert at 9 AM that day, or at the time if you give one."]
        lines += [
            "",
            "**Where things show up.** One-off reminders and tasks come back to the chat you asked in. "
            + ("Each repeating job gets a chat of its own here in Check-ins. " if repeating else "")
            + "A dot in the sidebar marks anything new.",
            "",
            "**Changing them.** The Check-ins panel lists your schedules and everything else I do on my own: "
            "add, edit, pause, run now or delete. "
            'Or just ask me: "what have I got scheduled?", "move my morning brief to 8:00", '
            '"stop the inbox watch".',
            "",
            "Want to try? Reply here with something you'd like me to do for you.",
            "",
            "_Don't need this? Delete this chat, or turn off the welcome switch at the bottom of the "
            "Check-ins panel. Anything you schedule later still shows up in Check-ins._",
        ]
        return "\n".join(lines)

    # -- AI tools --
    @core.module.tool
    async def add_job(self, action: str, kind: str = "task", title: str = "", in_duration: str = "",
                      at_time: str = "", on_date: str = "", days: str = "", repeat: bool = False,
                      from_time: str = "", until_time: str = ""):
        """Schedules a reminder or a task for the user. A 'reminder' shows the user `action` word for word at \
the time, with no AI involved: use it for "remind me to...", unless the user has connected a calendar for \
reminders (then use calendar_add_reminder). A 'task' has you carry out `action` at the time, with \
your tools, and report back: use it for things like "every morning, check my email and tell me what's urgent". Give \
either in_duration or at_time. Times are the user's local time. One-off results arrive in this chat; repeating jobs \
get a chat of their own. For "every 2 hours from 7 AM to 9 PM", give in_duration '2h', repeat, from_time \
'07:00' and until_time '21:00': one job, quiet outside those hours.

        Args:
            action: For a reminder, the message to show the user. For a task, the instruction to carry out, \
written to yourself.
            kind: 'reminder' or 'task'.
            title: A short name for the job, eg. 'Morning inbox check'.
            in_duration: Run after this long, eg. '20m', '2h 30m', '1d'. With repeat, run every this long.
            at_time: Run at this time of day, 24-hour HH:MM, eg. '07:30'.
            on_date: With at_time and no repeat: the date, YYYY-MM-DD. Leave empty for the next time the clock \
shows at_time.
            days: With at_time, or with from_time and until_time: which days, eg. 'weekdays', 'daily', \
'weekends' or 'mon,wed,fri'.
            repeat: Keep repeating (every in_duration, or at at_time on `days`) instead of running once.
            from_time: With a repeating in_duration: the first run of the day, 24-hour HH:MM, eg. '07:00'.
            until_time: With from_time: the last time of day it may run, HH:MM, eg. '21:00'. It doesn't run \
between until_time and the next from_time.
        """
        kind = (kind or "task").strip().lower()
        if kind not in ("reminder", "task"):
            return self.result("kind must be 'reminder' or 'task'.", success=False)
        if repeat and not self.config.get("allow_recurring_jobs", True):
            return self.result("Repeating jobs are turned off on this server. Tell the user.", success=False)

        owner = self._owner()
        channel_name, chat_id = core.scheduler.asked_from(self.channel)
        try:
            when = core.scheduler.build_when(
                self._engine.now(), core.scheduler.user_timezone(owner),
                in_duration=in_duration, at_time=at_time, on_date=on_date, days=days, repeat=repeat,
                from_time=from_time, until_time=until_time)
            job = self._engine.add(
                owner, kind, action, when, title=title, channel=channel_name,
                # one-off results come back here; repeating jobs get a chat of their own
                chat_id=None if repeat else chat_id,
                max_jobs=int(self.config.get("max_jobs_per_user", 50) or 50))
        except core.scheduler.ScheduleError as e:
            return self.result(str(e), success=False)
        return self.result({"scheduled": self._view(job)})

    @core.module.tool
    async def list_jobs(self):
        """Lists the user's scheduled reminders and tasks, with their ids, schedules and next run times."""
        jobs = [self._view(job) for job in self._engine.jobs(self._owner())]
        return self.result(jobs or "No scheduled jobs.")

    @core.module.tool
    async def pause_job(self, id: str):
        """Pauses a scheduled job until it's resumed.

        Args:
            id: The job's id, from scheduler_list_jobs.
        """
        try:
            job = self._engine.pause(self._owner(), id.strip(), True)
        except core.scheduler.ScheduleError as e:
            return self.result(str(e), success=False)
        return self.result({"paused": self._view(job)})

    @core.module.tool
    async def resume_job(self, id: str):
        """Resumes a paused job. It runs at its next scheduled time, not for the times it missed.

        Args:
            id: The job's id, from scheduler_list_jobs.
        """
        try:
            job = self._engine.pause(self._owner(), id.strip(), False)
        except core.scheduler.ScheduleError as e:
            return self.result(str(e), success=False)
        return self.result({"resumed": self._view(job)})

    @core.module.tool
    async def update_job(self, id: str, action: str = "", title: str = "", in_duration: str = "",
                         at_time: str = "", on_date: str = "", days: str = "", repeat: Optional[bool] = None,
                         from_time: str = "", until_time: str = ""):
        """Changes a scheduled job: its text, its title or when it runs. Give only what changes. A new time \
replaces the old schedule; a repeating job keeps its days and active hours unless you give new ones. \
Changing a task's instruction takes back any "always allow" the user gave it.

        Args:
            id: The job's id, from scheduler_list_jobs.
            action: The new reminder text or task instruction. Leave empty to keep it.
            title: A new short name. Leave empty to keep it.
            in_duration: A new wait, or with repeat a new interval, eg. '45m', '3h'.
            at_time: A new time of day, 24-hour HH:MM.
            on_date: With at_time, for a one-off: the date, YYYY-MM-DD.
            days: For a repeating job at a time of day or with active hours: 'weekdays', 'daily', 'weekends' or \
'mon,wed,fri'.
            repeat: Whether it repeats from now on. Leave it out to keep it as it is.
            from_time: For a job repeating every in_duration: new active hours start, HH:MM. 'off' runs it \
around the clock again.
            until_time: With from_time: the active hours' end, HH:MM.
        """
        owner = self._owner()
        job = self._engine.get(owner, (id or "").strip())
        if job is None:
            return self.result("There's no scheduled job with that id.", success=False)
        if job["kind"] == "handler":
            return self.result(f"This job belongs to the {job.get('handler') or 'other'} module: change it "
                               "there (a calendar reminder moves with its event).", success=False)
        fields = {}
        if (action or "").strip():
            fields["text"] = action.strip()
        if (title or "").strip():
            fields["title"] = title.strip()
        if any((v or "").strip() for v in (in_duration, at_time, on_date, days, from_time, until_time)) \
                or repeat is not None:
            try:
                fields.update(self._changed_when(owner, job, in_duration, at_time, on_date, days, repeat,
                                                 from_time, until_time))
            except core.scheduler.ScheduleError as e:
                return self.result(str(e), success=False)
        if not fields:
            return self.result("Say what to change: the text, the title or the time.", success=False)
        try:
            job = self._engine.update(owner, job["id"], **fields)
        except core.scheduler.ScheduleError as e:
            return self.result(str(e), success=False)
        return self.result({"updated": self._view(job)})

    def _changed_when(self, owner, job, in_duration, at_time, on_date, days, repeat, from_time="",
                      until_time="") -> dict:
        """the fields for a job's new schedule (update_job): what isn't given comes from the
        job's own, so "move it to 8:00" keeps a weekday job on weekdays, and "every 3 hours
        instead" keeps a job's active hours"""
        tz = core.scheduler.user_timezone(owner)
        when = job["when"]
        repeating = when.get("type") != "once"
        repeat = repeating if repeat is None else bool(repeat)
        if repeat and not repeating and not self.config.get("allow_recurring_jobs", True):
            raise core.scheduler.ScheduleError("Repeating jobs are turned off on this server. Tell the user.")
        in_duration, at_time = (in_duration or "").strip(), (at_time or "").strip()
        days, on_date = (days or "").strip(), (on_date or "").strip()
        from_time, until_time = (from_time or "").strip(), (until_time or "").strip()
        window_off = from_time.lower() in ("off", "none")
        if window_off:
            from_time = until_time = ""
        if not in_duration and not at_time and (from_time or until_time or window_off) \
                and when.get("type") != "every":
            raise core.scheduler.ScheduleError("Active hours go with a job that repeats every in_duration: give "
                                               "in_duration too.")
        if not in_duration and not at_time:
            # only the days or repeat changed: the job's own time or interval
            if when.get("type") == "every":
                in_duration = _duration_text(int(when["seconds"]))
            elif when.get("type") == "daily":
                at_time = when["time"]
            else:
                at_time = core.scheduler._parse_time(when["at"]).astimezone(tz).strftime("%H:%M")
        if at_time and repeat and not days and when.get("type") == "daily":
            days = _days_text(when.get("days")) or "daily"
        window = when.get("window") if when.get("type") == "every" else None
        if in_duration and repeat and window and not window_off:
            # a windowed job keeps its hours (or the end not given) and days
            from_time = from_time or window["from"]
            until_time = until_time or window["to"]
            days = days or _days_text(when.get("days")) or "daily"
        new = core.scheduler.build_when(self._engine.now(), tz, in_duration=in_duration, at_time=at_time,
                                        on_date=on_date, days=days, repeat=repeat, from_time=from_time,
                                        until_time=until_time)
        fields = {"when": new}
        if not repeating and new.get("type") != "once":
            # it starts repeating: a chat of its own in Check-ins, not the one it was asked in
            fields["chat_id"] = None
        return fields

    @core.module.tool
    async def remove_job(self, id: str):
        """Deletes a scheduled job. To change one, use scheduler_update_job.

        Args:
            id: The job's id, from scheduler_list_jobs.
        """
        if not self._engine.remove(self._owner(), id.strip()):
            return self.result("There's no scheduled job with that id.", success=False)
        return self.result("Removed.")

    async def on_system_prompt(self):
        if not self.config.get("insert_system_prompt", True):
            return None
        # module-owned jobs (calendar reminders...) are already in their module's own prompt
        jobs = [self._view(job) for job in self._engine.jobs(self._owner()) if job["kind"] != "handler"]
        if not jobs:
            return None
        lines = []
        for job in jobs[:20]:
            # no next run time: it moves every time a repeating job runs, and any change to
            # the system prompt makes the server process the whole conversation again
            paused = ", paused" if job["paused"] else ""
            lines.append(f"- {job['title']} ({job['kind']}, {job['schedule']}{paused}) id {job['id']}")
        more = f"\n(and {len(jobs) - 20} more)" if len(jobs) > 20 else ""
        return ("The user's scheduled jobs (scheduler_list_jobs gives their next run times):\n"
                + "\n".join(lines) + more)

    async def on_user_deleted(self, username):
        self._engine.forget_owner(username)

    # -- the sidebar's Check-ins panel (webui/), at /api/ext/scheduler/<path> --
    # fork: upstream's route names (list, create, update, delete) and panel. Upstream's
    # routes edit one global job list and are admin-only; these go through the fork's
    # engine for the logged-in user, so every user manages their own jobs and
    # max_jobs_per_user, allow_recurring_jobs and the owner's timezone apply as they do
    # for the AI's tools. pause and run are the fork's (what Settings > Schedule had).
    def _ui_form(self, job, tz) -> dict:
        """the job's schedule as the panel's form fields, in the owner's timezone"""
        when = job["when"]
        form = {"mode": "clock", "recurring": when.get("type") != "once", "duration": "", "time": "", "date": "",
                "days": "", "window": False, "from": "", "until": ""}
        if when.get("type") == "every":
            form.update(mode="relative", duration=_duration_text(int(when["seconds"])))
            if when.get("window"):
                # fork: active hours (quiet the rest of the day), on these days
                form.update(window=True, days=_days_text(when.get("days")), until=when["window"]["to"],
                            **{"from": when["window"]["from"]})
        elif when.get("type") == "daily":
            form.update(time=when["time"], days=_days_text(when.get("days")))
        else:
            # a one-off edits as a date and time, however it was set
            local = core.scheduler._parse_time(when["at"]).astimezone(tz)
            form.update(time=local.strftime("%H:%M"), date=local.date().isoformat())
        return form

    def _ui_job(self, job, tz) -> dict:
        view = core.scheduler.job_view(job, tz)
        # a module's own job (a calendar reminder) changes with what it belongs to
        view["editable"] = job["kind"] != "handler"
        view["form"] = self._ui_form(job, tz)
        return view

    def _ui_when(self, body, tz) -> dict:
        """the form's fields as a schedule (raises ScheduleError, worded for the user)"""
        mode = body.get("mode") or "relative"
        recurring = bool(body.get("recurring"))
        now = self._engine.now()
        if mode == "relative":
            duration = str(body.get("duration") or "").strip()
            if not duration:
                raise core.scheduler.ScheduleError("Say how long to wait, eg. '45m' or '2h 30m'.")
            if recurring and _truthy(body.get("window")):
                from_time, until_time = str(body.get("from") or "").strip(), str(body.get("until") or "").strip()
                if not from_time or not until_time:
                    raise core.scheduler.ScheduleError("Give the hours it runs between, eg. 07:00 and 21:00.")
                return core.scheduler.build_when(now, tz, in_duration=duration, repeat=True,
                                                 days=str(body.get("days") or ""), from_time=from_time,
                                                 until_time=until_time)
            return core.scheduler.build_when(now, tz, in_duration=duration, repeat=recurring)
        if mode != "clock":
            raise core.scheduler.ScheduleError("Choose when it runs: in a while, or at a time of day.")
        time_text = str(body.get("time") or "").strip()
        core.scheduler.parse_clock(time_text)
        if recurring:
            return core.scheduler.build_when(now, tz, at_time=time_text, days=str(body.get("days") or ""),
                                             repeat=True)
        return core.scheduler.build_when(now, tz, at_time=time_text, on_date=str(body.get("date") or "").strip())

    def _ui_same_schedule(self, job, body, tz) -> bool:
        """whether the form still shows the job's schedule (so saving keeps its timing: an
        'every hour' job made again would start its hour over)"""
        old = self._ui_form(job, tz)
        if (body.get("mode") or "relative") != old["mode"] or bool(body.get("recurring")) != old["recurring"]:
            return False
        try:
            if old["mode"] == "relative":
                if (core.scheduler.parse_duration(str(body.get("duration") or ""))
                        != core.scheduler.parse_duration(old["duration"])):
                    return False
                window = old["recurring"] and _truthy(body.get("window"))
                if window != old["window"]:
                    return False
                if not window:
                    return True
                clock = core.scheduler.parse_clock
                return (clock(str(body.get("from") or "")) == clock(old["from"])
                        and clock(str(body.get("until") or "")) == clock(old["until"])
                        and core.scheduler.parse_days(str(body.get("days") or ""))
                        == core.scheduler.parse_days(old["days"]))
            if core.scheduler.parse_clock(str(body.get("time") or "")) != core.scheduler.parse_clock(old["time"]):
                return False
            if old["recurring"]:
                return (core.scheduler.parse_days(str(body.get("days") or ""))
                        == core.scheduler.parse_days(old["days"]))
            return str(body.get("date") or "").strip() == old["date"]
        except core.scheduler.ScheduleError:
            return False

    def _ui_text(self, body):
        text = str(body.get("text") or "").strip()
        if not text:
            raise core.scheduler.ScheduleError("Say what the reminder or task is.")
        return text

    def _ui_refuse_repeating(self, body):
        if body.get("recurring") and not self.config.get("allow_recurring_jobs", True):
            raise core.scheduler.ScheduleError("Repeating jobs are turned off on this server.")

    @webui.route("list")
    async def _route_list(self, body=None, query=None):
        """the user's jobs, soonest first (paused ones last)"""
        owner = self._owner()
        tz = core.scheduler.user_timezone(owner)
        return [self._ui_job(job, tz) for job in self._engine.jobs(owner)]

    async def _chat_exists_check(self):
        """a function telling whether one of the user's chats still exists (a run whose
        chat was deleted isn't clickable in Recent). Without the WebUI it can't tell"""
        webui_channel = (getattr(self.manager, "channels", None) or {}).get("webui")
        try:
            owner = self._owner()
            uctx = await webui_channel._get_user_context(owner) if owner else webui_channel.context
            chats = uctx.chat
        except Exception:
            return bool
        return lambda chat_id: bool(chat_id) and chats._find_index(chat_id) is not None

    @webui.route("runs")
    async def _route_runs(self, body=None, query=None):
        """fork: the user's last runs, newest first (the panel's Recent list)"""
        owner = self._owner()
        tz = core.scheduler.user_timezone(owner)
        now = self._engine.now()
        exists = await self._chat_exists_check()
        runs = []
        for entry in self._engine.runs(owner):
            view = core.scheduler.run_view(entry, tz, now)
            view["chat_exists"] = exists(view["chat_id"])
            runs.append(view)
        return runs

    @webui.route("starters")
    async def _route_starters(self, body=None, query=None):
        """fork: the empty panel's starter chips, and whether jobs may repeat here"""
        return {"starters": self._starters(self._owner()),
                "recurring_allowed": bool(self.config.get("allow_recurring_jobs", True))}

    @webui.route("preview")
    async def _route_preview(self, body=None, query=None):
        """fork: when the form's schedule would next run, and in which timezone, without
        saving anything (a GET: it changes nothing). With an id and the job's own schedule,
        the job keeps its timing, so that is what it shows"""
        form = dict(query or {})
        form["recurring"] = _truthy(form.get("recurring"))
        owner = self._owner()
        tz = core.scheduler.user_timezone(owner)
        try:
            self._ui_refuse_repeating(form)
            job = self._engine.get(owner, str(form.get("id") or "")) if form.get("id") else None
            if job is not None and job["kind"] != "handler" and self._ui_same_schedule(job, form, tz):
                when = job["when"]
                first = core.scheduler._parse_time(job["next_run"]) if job.get("next_run") else None
            else:
                when = self._ui_when(form, tz)
                first = core.scheduler.next_run(when, self._engine.now(), tz)
            if first is None:
                raise core.scheduler.ScheduleError("That time has already passed.")
        except core.scheduler.ScheduleError as e:
            return self.result(str(e), success=False)
        answer = {
            "schedule": core.scheduler.describe(when, tz),
            "next_run_text": first.astimezone(tz).strftime("%a %d %b, %H:%M"),
            "timezone": getattr(tz, "key", None) or str(tz),
        }
        times = core.scheduler.window_times(when)
        if times:
            # fork: the times it runs each day it's on, so the window's ends are plain
            answer["times"] = times
        return answer

    @webui.route("create", method="POST")
    async def _route_create(self, body=None, query=None):
        body = body or {}
        owner = self._owner()
        tz = core.scheduler.user_timezone(owner)
        kind = str(body.get("kind") or "reminder").strip().lower()
        try:
            if kind not in ("reminder", "task"):
                raise core.scheduler.ScheduleError("Choose a reminder or a task.")
            text = self._ui_text(body)
            self._ui_refuse_repeating(body)
            job = self._engine.add(
                owner, kind, text, self._ui_when(body, tz), title=str(body.get("title") or ""), channel="webui",
                # not asked for in a chat: the job gets its own chat in Check-ins
                chat_id=None, max_jobs=int(self.config.get("max_jobs_per_user", 50) or 50))
        except core.scheduler.ScheduleError as e:
            return self.result(str(e), success=False)
        return self._ui_job(job, tz)

    @webui.route("update", method="POST")
    async def _route_update(self, body=None, query=None):
        """changes a job's title, text and schedule. A job keeps its kind; one that starts
        repeating leaves the chat it was asked in for a chat of its own in Check-ins"""
        body = body or {}
        owner = self._owner()
        tz = core.scheduler.user_timezone(owner)
        job = self._engine.get(owner, str(body.get("id") or ""))
        try:
            if job is None:
                raise core.scheduler.ScheduleError("That job doesn't exist any more.")
            if job["kind"] == "handler":
                name = (job.get("handler") or "its module").capitalize()
                raise core.scheduler.ScheduleError(f"This job belongs to {name}: change it there (a calendar "
                                                   "reminder moves with its event in the Calendar tab).")
            text = self._ui_text(body)
            fields = {"text": text,
                      "title": str(body.get("title") or "").strip() or core.scheduler._default_title(job["kind"], text)}
            if not self._ui_same_schedule(job, body, tz):
                repeated = job["when"].get("type") != "once"
                if not repeated:
                    self._ui_refuse_repeating(body)
                fields["when"] = self._ui_when(body, tz)
                if not repeated and fields["when"].get("type") != "once":
                    fields["chat_id"] = None
            job = self._engine.update(owner, job["id"], **fields)
        except core.scheduler.ScheduleError as e:
            return self.result(str(e), success=False)
        return self._ui_job(job, tz)

    @webui.route("delete", method="POST")
    async def _route_delete(self, body=None, query=None):
        """deletes a job (its chat stays)"""
        if not self._engine.remove(self._owner(), str((body or {}).get("id") or "")):
            return self.result("That job doesn't exist any more.", success=False)
        return self.result("Deleted.")

    @webui.route("pause", method="POST")
    async def _route_pause(self, body=None, query=None):
        """pauses or resumes a job ({"id", "paused": true/false})"""
        body = body or {}
        owner = self._owner()
        try:
            job = self._engine.pause(owner, str(body.get("id") or ""), bool(body.get("paused", True)))
        except core.scheduler.ScheduleError as e:
            return self.result(str(e), success=False)
        return self._ui_job(job, core.scheduler.user_timezone(owner))

    @webui.route("paused_all")
    async def _route_paused_all(self, body=None, query=None):
        """fork: whether "Pause repeating check-ins" is on"""
        return {"paused_all": self._engine.paused_all(self._owner())}

    @webui.route("pause_all", method="POST")
    async def _route_pause_all(self, body=None, query=None):
        """fork: turns "Pause repeating check-ins" on or off ({"paused": true/false}): every
        repeating job, for a holiday; one-off reminders still run"""
        paused = self._engine.pause_all(self._owner(), bool((body or {}).get("paused", True)))
        return {"paused_all": paused}

    @webui.route("revoke_standing", method="POST")
    async def _route_revoke_standing(self, body=None, query=None):
        """fork: takes back an "always allow" on a repeating job ({"id", "label"})"""
        body = body or {}
        owner = self._owner()
        try:
            job = self._engine.revoke_standing(owner, str(body.get("id") or ""), str(body.get("label") or ""))
        except core.scheduler.ScheduleError as e:
            return self.result(str(e), success=False)
        return self._ui_job(job, core.scheduler.user_timezone(owner))

    @webui.route("run", method="POST")
    async def _route_run(self, body=None, query=None):
        """runs a job now, without changing when it next runs"""
        try:
            self._engine.run_now(self._owner(), str((body or {}).get("id") or ""))
        except core.scheduler.ScheduleError as e:
            return self.result(str(e), success=False)
        return self.result("Started.")


def _truthy(value) -> bool:
    """a form flag from JSON (a bool) or a query string ('true')"""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _duration_text(seconds: int) -> str:
    """9000 -> '2h 30m' (what parse_duration reads back)"""
    parts = []
    for unit, size in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size:
            parts.append(f"{seconds // size}{unit}")
            seconds %= size
    return " ".join(parts)


def _days_text(days) -> str:
    """[0..4] -> 'weekdays', [0, 3] -> 'mon,thu' (what parse_days reads back; '' is every day)"""
    days = sorted(days or core.scheduler.EVERY_DAY)
    if days == core.scheduler.EVERY_DAY:
        return ""
    if days == core.scheduler.WEEKDAYS:
        return "weekdays"
    if days == [5, 6]:
        return "weekends"
    return ",".join(core.scheduler.DAY_NAMES[d] for d in days)
