import core
import datetime
import os
import ulid

REMINDER_HANDLER = "calendar"


class Calendar(core.module.Module):
    """Lets your AI manage a calendar for you"""

    # TODO: add caldav support, iCal support, etc. maybe also google cal

    settings = {
        "insert_system_prompt": {
            "description": "Whether to add the calendar events within your configured range (defined below) to the system prompt. This will make your AI aware of your upcoming appointments at all times!",
            "default": True
        },
        "range": {
            "description": "The range of days relative to today that you want the AI to see the events of",
            "default": 7,
            "depends": "insert_system_prompt"
        },
        "include_past_events": {
            "description": "Whether or not to make the AI aware of calendar events that have already passed. Many local AI's don't handle this very well, so it's recommended to leave this off, or they will start to remind you of appointments that have already happened. It's still included for posterity, in case you're using a model that handles this better.",
            "default": False,
            "depends": "insert_system_prompt"
        },
        "notifications": {
            "description": "Whether to receive notifications about upcoming events",
            "default": True
        },
        "notification_channel": {
            "type": "select",
            "default": "webui",
            "description": "Which channel to send calendar notifications to",
            "options": {name: f"Send notifications via {name}" for name in core.channel.get_available_channels()},
            "depends": "notifications"
        },
        "notification_window": {
            "description": "Amount of minutes in advance you should be notified. You can set this to 0 to be notified at the time of the event.",
            "default": 30,
            "depends": "notifications"
        }
    }

    async def on_ready(self):
        # per-owner event storage lists, keyed by username.
        # None = the global (shared, non-webui) calendar
        self._events = {}

        # reminders are one-off jobs in the core scheduler (core/scheduler.py), so they
        # survive restarts and show up in Settings > Schedule. events from before that
        # get one now, across all owners
        self.manager.scheduler.register(REMINDER_HANDLER, self._reminder_due)
        for owner in self._list_owners():
            storage = self._owner_storage(owner)
            changed = False
            for event in storage:
                if not event.get("notify"):
                    continue
                job_id = event.get("reminder_job")
                if job_id:
                    if self.manager.scheduler.get(owner, job_id) is None:
                        # the user deleted the reminder in Settings > Schedule: keep it off
                        event["notify"] = False
                        event.pop("reminder_job", None)
                        changed = True
                    continue
                self._arm_reminder(event, owner)
                changed = True
            if changed:
                storage.save()

    async def on_user_deleted(self, username):
        """drop the deleted owner's cached event list, so an account recreated
        with the same name starts from its (new) file on disk instead of the
        deleted user's in-memory events. (their reminder jobs go with the scheduler's
        own cleanup)"""
        self._events.pop(username, None)

    @property
    def events(self):
        """Events for the current user (core.current_user), or the global
        calendar when no user context is active. lazily creates the
        per-owner storage list on first access."""
        return self._owner_storage(core.current_user.get())

    def _owner_storage(self, owner):
        """Get (or lazily create) the event storage list for a given owner.
        owner may be None, which means the global shared calendar."""
        if owner not in self._events:
            # pin the path with an explicit contextvar token, so a stray
            # user context in the calling task can't misdirect it
            token = core.current_user.set(owner)
            try:
                path = core.get_data_path()
            finally:
                core.current_user.reset(token)
            self._events[owner] = core.storage.StorageList(
                "calendar", "json", path=path
            )
        return self._events[owner]

    def _list_owners(self):
        """List all calendar owners: None (global) plus any user data dir that
        contains a calendar file or a user config file."""
        owners = [None]

        # resolve the global data root independent of any active user context
        token = core.current_user.set(None)
        try:
            base = core.get_data_path()
            entries = os.listdir(base)
        except Exception:
            return owners
        finally:
            core.current_user.reset(token)

        for entry in entries:
            path = os.path.join(base, entry)
            if not os.path.isdir(path):
                continue
            if (os.path.exists(os.path.join(path, "calendar.json"))
                    or os.path.exists(os.path.join(path, "config.json"))):
                owners.append(entry)

        return owners

    # -- reminders --
    def _event_time(self, event, owner):
        """an event's start as an aware datetime. event dates are the owner's local
        wall-clock time, as the AI wrote them"""
        when = datetime.datetime.fromisoformat(event["date"])
        if when.tzinfo is None:
            when = when.replace(tzinfo=core.scheduler.user_timezone(owner))
        return when

    def _window(self, event):
        """minutes before the event to remind the user"""
        try:
            return max(0, int(event.get("notification_window", self.config.get("notification_window", 30))))
        except (TypeError, ValueError):
            return 30

    def _disarm_reminder(self, event, owner):
        job_id = event.pop("reminder_job", None)
        if job_id:
            self.manager.scheduler.remove(owner, job_id)

    def _arm_reminder(self, event, owner, chat_id=None):
        """gives the event a one-off scheduler job at its reminder time, replacing any
        it had. the caller saves the event. an event already over gets no reminder"""
        self._disarm_reminder(event, owner)
        if not event.get("notify") or not self.config.get("notifications", True):
            return
        try:
            starts = self._event_time(event, owner)
        except (KeyError, TypeError, ValueError):
            return
        now = core.scheduler.utcnow()
        if starts <= now - datetime.timedelta(minutes=self._window(event)):
            # long over (eg. the server was off): don't remind about the past
            event["notify"] = False
            return
        # due now (added inside its window): remind straight away
        remind_at = max(starts - datetime.timedelta(minutes=self._window(event)),
                        now + datetime.timedelta(seconds=1))
        try:
            job = self.manager.scheduler.add(
                owner, "handler", "", {"type": "once", "at": remind_at.isoformat()},
                title=f"Calendar: {event['title']}", handler=REMINDER_HANDLER,
                channel=event.get("notify_channel") or self.config.get("notification_channel"),
                chat_id=chat_id, data={"event_id": event["id"]})
        except core.scheduler.ScheduleError as e:
            self.log("calendar", f"couldn't schedule the reminder for {event.get('id')}: {e}")
            return
        event["reminder_job"] = job["id"]

    async def _reminder_due(self, job):
        """the scheduler's handler for a calendar reminder (runs as the job's owner)"""
        owner = job.get("owner") or None
        storage = self._owner_storage(owner)
        event = next((e for e in storage if e.get("id") == job["data"].get("event_id")), None)
        if event is None or not event.get("notify"):
            return "skipped: the event was removed or its reminder turned off"

        starts = self._event_time(event, owner)
        now = core.scheduler.utcnow()
        event["notify"] = False
        event.pop("reminder_job", None)
        storage.save()
        if starts <= now - datetime.timedelta(minutes=self._window(event)):
            return "skipped: the event was already over"

        minutes_left = int((starts - now).total_seconds() // 60)
        if minutes_left <= 0:
            when = "now!"
        elif minutes_left == 1:
            when = "in 1 minute"
        else:
            when = f"in {minutes_left} minutes"
        await self.manager.scheduler.deliver(owner, job, f"🔔 **Calendar**: {event['title']} is starting {when}")
        return "done"

    async def _get_events_in_range(self):
        # display appointments between certain range
        matches = []

        date_range = int(self.config.get("range", default=7))
        include_past = self.config.get("include_past_events")

        today = datetime.datetime.today()

        # future is always today + the configured range
        future_boundary = today + datetime.timedelta(days=date_range)

        # past boundary depends on the setting. if we want to include past events, it's the configured amount of days into the past
        if include_past:
            past_boundary = today - datetime.timedelta(days=date_range)
        else:
            past_boundary = today

        for event in self.events:
            event_date = datetime.datetime.fromisoformat(event["date"])
            if past_boundary <= event_date <= future_boundary:
                matches.append(event)

        return matches

    async def _get_event_by_id(self, id: str):
        for index, event in enumerate(self.events):
            if event['id'].strip() == id.strip():
                return index

        return -1

    async def on_system_prompt(self):
        matches = await self._get_events_in_range()
        output = []

        for event in matches:
            output.append(f"{event.get('id')}: on {event['date']}: {event['title']}")

        if not output:
            return None

        return "\n".join(output)

    async def add_event(self, title: str, year: int, month: int, day: int, hour: int, minute: int, should_notify: bool = True, notify_channel: str = None):
        event = {
            "id": str(ulid.ULID()),
            # record the owner so notifications restore the right context
            # (None = global calendar, used by non-webui channels)
            "user": core.current_user.get(),
            "title": title,
            "date": datetime.datetime.isoformat(
                datetime.datetime(
                    year=year,
                    month=month,
                    day=day,
                    hour=hour,
                    minute=minute
                )
            ),
            "notify": should_notify,
            "notify_channel": notify_channel or self.config.get("notification_channel")
        }

        if should_notify:
            # the reminder comes back to the chat the event was made in
            _, chat_id = core.scheduler.asked_from(self.channel)
            self._arm_reminder(event, event["user"], chat_id=chat_id)

        self.events.append(event)
        self.events.save()

        return self.result(f"appointment added with ID {event['id']}")

    async def edit_event(self, id: str, title: str = None, year: int = None, month: int = None, day: int = None, hour: int = None, minute: int = None, should_notify: bool = None, notify_channel: str = None):
        index = await self._get_event_by_id(id)
        if index < 0:
            return self.result("Error: Event with that ID does not exist", success=False)

        event = self.events[index]
        event_date = datetime.datetime.fromisoformat(event['date'])
        # `is None`, not `or`: midnight (hour 0) and minute 0 are real values
        new_date_iso = datetime.datetime.isoformat(
            datetime.datetime(
                year=event_date.year if year is None else year,
                month=event_date.month if month is None else month,
                day=event_date.day if day is None else day,
                hour=event_date.hour if hour is None else hour,
                minute=event_date.minute if minute is None else minute
            )
        )

        event["title"] = title or event['title']
        event["date"] = new_date_iso
        if should_notify is not None:
            event["notify"] = should_notify
        event["notify_channel"] = notify_channel or event.get('notify_channel')
        # backfill the owner for legacy events (created before the field
        # existed), using the user doing the edit, who owns this calendar
        event.setdefault("user", core.current_user.get())

        # re-time the reminder (or drop it), keeping the chat it goes to
        owner = core.current_user.get()
        old_job = self.manager.scheduler.get(owner, event.get("reminder_job") or "")
        _, asked_in = core.scheduler.asked_from(self.channel)
        chat_id = (old_job or {}).get("chat_id") or asked_in
        if event.get("notify"):
            self._arm_reminder(event, owner, chat_id=chat_id)
        else:
            self._disarm_reminder(event, owner)
        self.events.save()

        return self.result(f"event {event['id']} edited")

    async def delete_event(self, id: str):
        index = await self._get_event_by_id(id)
        if index < 0:
            return self.result("Error: Event with that ID does not exist", success=False)

        event = self.events.pop(index)
        self._disarm_reminder(event, core.current_user.get())
        self.events.save()
        return self.result(f"event {id} deleted")

    @core.module.command("calendar", send_to_ai=False)
    async def cmd_calendar(self, args: list):
        """Look up calendar events in a date range. Without dates, uses configured range."""
        today = datetime.datetime.today()

        # No args = configured range
        if not args:
            date_range = int(self.config.get("range", default=7))
            include_past = self.config.get("include_past_events")
            if include_past:
                past_boundary = today - datetime.timedelta(days=date_range)
            else:
                past_boundary = today
            future_boundary = today + datetime.timedelta(days=date_range)
        else:
            # Custom range
            try:
                past_boundary = datetime.datetime.fromisoformat(args[0])
                future_boundary = datetime.datetime.fromisoformat(args[1]) if len(args) > 1 else past_boundary + datetime.timedelta(days=1)
            except ValueError:
                return "Error: Invalid date format. Use ISO format (e.g., 2024-01-15)."

        matches = []
        for event in self.events:
            try:
                event_date = datetime.datetime.fromisoformat(event["date"])
                if past_boundary <= event_date <= future_boundary:
                    matches.append(event)
            except (ValueError, KeyError):
                continue

        if not matches:
            return "No events found in this range."

        output = []
        for event in matches:
            date_str = datetime.datetime.fromisoformat(event['date']).strftime("%x at %X")
            output.append(f"{date_str}: {event['title']}")

        return "\n".join(output)

    async def read_calendar_range(self, start_date: str, end_date: str):
        """Read calendar events within a date range. Both dates are required."""
        today = datetime.datetime.today()

        try:
            past_boundary = datetime.datetime.fromisoformat(start_date)
            future_boundary = datetime.datetime.fromisoformat(end_date)
        except ValueError:
            return self.result("Error: Invalid date format. Use ISO format (e.g., 2024-01-15).", success=False)

        matches = []
        for event in self.events:
            try:
                event_date = datetime.datetime.fromisoformat(event["date"])
                if past_boundary <= event_date <= future_boundary:
                    matches.append(event)
            except (ValueError, KeyError):
                continue

        if not matches:
            return self.result("No events found in this range.", success=False)

        output = []
        for event in matches:
            output.append(f"{event.get('id')}: on {event['date']}: {event['title']}")

        return self.result("\n".join(output))
