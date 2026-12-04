import core
import asyncio
import datetime
import os
import re
import urllib.parse
import uuid
import xml.etree.ElementTree as ET

import requests
import ulid

REMINDER_HANDLER = "calendar"

# ---------------------------------------------------------------------------
# iCloud calendar (CalDAV). each user connects their own Apple ID with an app-specific
# password in Settings > Calendar; reminders the AI makes go there as events with an
# alert, so the user's phone does the reminding
# ---------------------------------------------------------------------------
ICLOUD_CALDAV = "https://caldav.icloud.com/"
CALENDAR_ACCOUNTS = "calendar_accounts"
# an all-day reminder alerts at this hour on its day
REMINDER_HOUR = 9
# how long a reminder with a time of day lasts in the calendar
TIMED_REMINDER_MINUTES = 30

DAV_NS = "DAV:"
CALDAV_NS = "urn:ietf:params:xml:ns:caldav"


class CalendarError(Exception):
    """a problem to show the user (or tell the AI) as is"""


def _icloud_url(url: str) -> bool:
    """an Apple ID and its password only ever go to iCloud, over https"""
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "icloud.com" or host.endswith(".icloud.com"))


def ics_text(text: str) -> str:
    """escapes a TEXT value (RFC 5545 3.3.11)"""
    text = text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return text.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")


def ics_fold(line: str) -> str:
    """folds a content line at 75 bytes, never inside a UTF-8 character"""
    data = line.encode("utf-8")
    parts = []
    while len(data) > (75 if not parts else 74):
        cut = 75 if not parts else 74
        while cut > 0 and (data[cut] & 0xC0) == 0x80:
            cut -= 1
        parts.append(data[:cut])
        data = data[cut:]
    parts.append(data)
    return "\r\n ".join(part.decode("utf-8") for part in parts)


def reminder_ics(uid: str, title: str, day: datetime.date, starts: datetime.datetime = None,
                 now: datetime.datetime = None) -> str:
    """a calendar event with an alert. without `starts` it's all day on `day`, alerting at
    REMINDER_HOUR that morning in whatever timezone the phone is in; with `starts` (an aware
    datetime) it lasts TIMED_REMINDER_MINUTES and alerts as it starts"""
    utc = datetime.timezone.utc
    stamp = (now or datetime.datetime.now(utc)).astimezone(utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//OpenLumara//Calendar//EN",
        "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{stamp}",
        f"SUMMARY:{ics_text(title)}",
    ]
    if starts is None:
        lines += [
            f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
            f"DTEND;VALUE=DATE:{day + datetime.timedelta(days=1):%Y%m%d}",
            # an all-day reminder doesn't make the user look busy
            "TRANSP:TRANSPARENT",
        ]
        # relative to the start of the day: the same trigger Apple's own "on the day at 9 AM" uses
        trigger = f"PT{REMINDER_HOUR}H"
    else:
        begin = starts.astimezone(utc)
        end = begin + datetime.timedelta(minutes=TIMED_REMINDER_MINUTES)
        lines += [f"DTSTART:{begin:%Y%m%dT%H%M%SZ}", f"DTEND:{end:%Y%m%dT%H%M%SZ}"]
        trigger = "PT0S"
    lines += [
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{ics_text(title)}",
        f"TRIGGER:{trigger}",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "\r\n".join(ics_fold(line) for line in lines) + "\r\n"


def event_url(calendar_url: str, uid: str) -> str:
    """where a new event with this uid goes in the calendar"""
    base = calendar_url if calendar_url.endswith("/") else calendar_url + "/"
    return urllib.parse.urljoin(base, f"{uid}.ics")


def _find_href(tree, tag: str):
    return (tree.findtext(f".//{tag}/{{{DAV_NS}}}href") or "").strip() or None


class CalDavClient:
    """one iCloud account over CalDAV. blocking: use it from a worker thread.
    `send(method, url, headers, body) -> (status, headers, content)` replaces the HTTP
    call (tests)"""

    def __init__(self, username: str, password: str, send=None):
        self.auth = (username, password)
        self._send = send or self._http

    def _http(self, method, url, headers, body):
        reply = requests.request(method, url, headers=headers, data=body, auth=self.auth,
                                 timeout=30, allow_redirects=False)
        return reply.status_code, reply.headers, reply.content

    def request(self, method: str, url: str, body: bytes = None, headers: dict = None):
        """-> (status, final url, content). follows iCloud's redirects to its other servers"""
        for _ in range(5):
            if not _icloud_url(url):
                raise CalendarError("iCloud sent the request to a server that isn't iCloud, so it was stopped.")
            try:
                status, reply_headers, content = self._send(method, url, dict(headers or {}), body)
            except requests.RequestException as e:
                raise CalendarError(f"Couldn't reach iCloud ({type(e).__name__}).")
            location = reply_headers.get("Location") or reply_headers.get("location")
            if status in (301, 302, 303, 307, 308) and location:
                url = urllib.parse.urljoin(url, location)
                continue
            if status == 401:
                raise CalendarError("iCloud didn't accept that Apple ID and app-specific password.")
            return status, url, content
        raise CalendarError("iCloud redirected too many times.")

    def propfind(self, url: str, props: str, depth: str = "0"):
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                f'<d:propfind xmlns:d="{DAV_NS}" xmlns:c="{CALDAV_NS}"><d:prop>{props}</d:prop></d:propfind>')
        status, final, content = self.request(
            "PROPFIND", url, body.encode("utf-8"),
            {"Depth": depth, "Content-Type": "application/xml; charset=utf-8"})
        if status != 207:
            raise CalendarError(f"iCloud didn't list the calendars (it answered {status}).")
        try:
            return final, ET.fromstring(content)
        except ET.ParseError:
            raise CalendarError("iCloud sent an answer that couldn't be read.")

    def calendars(self) -> list:
        """[{url, name}]: the account's calendars that can hold events"""
        final, tree = self.propfind(ICLOUD_CALDAV, "<d:current-user-principal/>")
        principal = _find_href(tree, f"{{{DAV_NS}}}current-user-principal")
        if not principal:
            raise CalendarError("iCloud didn't say where this account's calendars are.")
        final, tree = self.propfind(urllib.parse.urljoin(final, principal), "<c:calendar-home-set/>")
        home = _find_href(tree, f"{{{CALDAV_NS}}}calendar-home-set")
        if not home:
            raise CalendarError("iCloud didn't say where this account's calendars are.")
        final, tree = self.propfind(
            urllib.parse.urljoin(final, home),
            "<d:displayname/><d:resourcetype/><c:supported-calendar-component-set/>", depth="1")

        found = []
        for response in tree.findall(f"{{{DAV_NS}}}response"):
            href = (response.findtext(f"{{{DAV_NS}}}href") or "").strip()
            if not href or response.find(f".//{{{DAV_NS}}}resourcetype/{{{CALDAV_NS}}}calendar") is None:
                continue
            # a calendar that only holds tasks (VTODO) can't take events
            components = [c.get("name") for c in response.iter(f"{{{CALDAV_NS}}}comp")]
            if components and "VEVENT" not in components:
                continue
            name = (response.findtext(f".//{{{DAV_NS}}}displayname") or "").strip() or "Calendar"
            found.append({"url": urllib.parse.urljoin(final, href), "name": name})
        return found

    def put_event(self, url: str, ics: str) -> str:
        """saves (or replaces) the event at `url` (see event_url); -> where it ended up"""
        status, final, _ = self.request(
            "PUT", url, ics.encode("utf-8"), {"Content-Type": "text/calendar; charset=utf-8"})
        if status not in (200, 201, 204):
            raise CalendarError(f"iCloud didn't save the event (it answered {status}).")
        return final

    def delete_event(self, url: str):
        status, _, _ = self.request("DELETE", url)
        # 404: the user already deleted it on their phone
        if status not in (200, 204, 404):
            raise CalendarError(f"iCloud didn't delete the event (it answered {status}).")


class Calendar(core.module.Module):
    """Lets your AI manage a calendar for you. Each user can also connect their own iCloud calendar in \
Settings > Calendar: then when they ask to be reminded of something, the AI puts it in their calendar with an \
alert, so their phone reminds them."""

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
        # per-user connected calendar (iCloud), keyed by username
        self._accounts_cache = {}
        # tests replace the HTTP call to iCloud
        self._caldav_send = None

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
        self._accounts_cache.pop(username, None)

    # -- the user's connected calendar (iCloud) --
    @property
    def _account_store(self):
        """this user's connected calendar: data/{user}/calendar_accounts.json. built by hand,
        not with user_storage(): that seeds a new user's file from the global one, which
        would hand the single-user owner's Apple ID password to every new account"""
        user = core.current_user.get()
        if user not in self._accounts_cache:
            self._accounts_cache[user] = core.storage.StorageDict(
                CALENDAR_ACCOUNTS, "json", path=core.get_data_path())
        return self._accounts_cache[user]

    def _connected(self):
        """the user's iCloud account with a calendar picked, or None"""
        account = self._account_store.get("icloud")
        if account and account.get("calendar_url"):
            return account
        return None

    def _client(self, account) -> CalDavClient:
        return CalDavClient(account["username"], account["password"], send=self._caldav_send)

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

    def _event_line(self, event) -> str:
        if event.get("all_day"):
            when = f"{event['date'][:10]} (all day)"
        else:
            when = event["date"]
        where = " [in their iCloud calendar]" if event.get("remote") else ""
        return f"{event.get('id')}: on {when}: {event['title']}{where}"

    async def on_system_prompt(self):
        parts = []
        account = self._connected()
        if account:
            parts.append(
                f"The user has connected their iCloud calendar \"{account.get('calendar_name')}\". When they ask to "
                "be reminded of something, or tell you about something they need to do, use calendar_add_reminder: "
                "it goes in that calendar with an alert, and their phone reminds them. Don't also schedule a "
                "reminder for it.")

        output = [self._event_line(event) for event in await self._get_events_in_range()]
        if output:
            parts.append("\n".join(output))

        return "\n\n".join(parts) or None

    # -- reminders in the user's own calendar --
    def _reminder_when(self, date: str, time: str, now: datetime.datetime):
        """-> (day, time of day or None) from the AI's arguments, in the user's local time.
        no date: today, or tomorrow once the alert's time has passed"""
        at = None
        if (time or "").strip():
            match = re.fullmatch(r"(\d{1,2}):(\d{2})", time.strip())
            if not match or int(match[1]) > 23 or int(match[2]) > 59:
                raise CalendarError("time must be 24-hour HH:MM, eg. '15:00'.")
            at = datetime.time(int(match[1]), int(match[2]))
        if (date or "").strip():
            try:
                day = datetime.date.fromisoformat(date.strip())
            except ValueError:
                raise CalendarError("date must be YYYY-MM-DD.")
        else:
            alert = at or datetime.time(REMINDER_HOUR)
            day = now.date() if now.time() < alert else now.date() + datetime.timedelta(days=1)
        return day, at

    def _remote_ics(self, event, owner) -> str:
        """the iCloud copy of one of our reminder events"""
        when = datetime.datetime.fromisoformat(event["date"])
        starts = None
        if not event.get("all_day"):
            starts = when.replace(tzinfo=core.scheduler.user_timezone(owner))
        return reminder_ics(event["remote"]["uid"], event["title"], when.date(), starts,
                            now=core.scheduler.utcnow())

    async def add_reminder(self, title: str, date: str = "", time: str = ""):
        """Puts a reminder in the user's own calendar (iCloud), where their phone alerts them. Use it when the \
user asks to be reminded of something, or tells you about something they need to do. Without a time it's an \
all-day event on that day with an alert at 9 AM; with a time it's an event at that time with an alert as it starts.

        Args:
            title: What to remind them of, short, eg. 'Renew passport'.
            date: The day, YYYY-MM-DD, in the user's local time. Leave empty for today (tomorrow if it's already \
past the alert's time).
            time: A time of day, 24-hour HH:MM, eg. '15:00', for a reminder at that time. Leave empty for an \
all-day reminder.
        """
        title = (title or "").strip()
        if not title:
            return self.result("The reminder needs a title.", success=False)
        account = self._connected()
        if not account:
            return self.result(
                "The user hasn't connected a calendar (they can in Settings > Calendar), so this can't go in "
                "their calendar. Use a scheduled reminder instead.", success=False)

        owner = core.current_user.get()
        tz = core.scheduler.user_timezone(owner)
        now = core.scheduler.utcnow().astimezone(tz)
        try:
            day, at = self._reminder_when(date, time, now)
        except CalendarError as e:
            return self.result(str(e), success=False)
        starts = datetime.datetime.combine(day, at, tzinfo=tz) if at else None
        if (starts and starts <= now) or (not starts and day < now.date()):
            return self.result("That time has already passed. Check the date with the user.", success=False)

        uid = str(uuid.uuid4()).upper()
        ics = reminder_ics(uid, title, day, starts, now=now)
        try:
            url = await asyncio.to_thread(
                self._client(account).put_event, event_url(account["calendar_url"], uid), ics)
        except CalendarError as e:
            return self.result(f"Couldn't add it to the user's iCloud calendar: {e}", success=False)

        event = {
            "id": str(ulid.ULID()),
            "user": owner,
            "title": title,
            "date": datetime.datetime.combine(day, at or datetime.time()).isoformat(),
            "all_day": at is None,
            # the alert is in their calendar; the server doesn't remind them as well
            "notify": False,
            "remote": {"uid": uid, "url": url, "calendar": account.get("calendar_name")},
        }
        self.events.append(event)
        self.events.save()

        if at is None:
            when = f"all day on {day.isoformat()}, with an alert at {REMINDER_HOUR}:00 that morning"
        else:
            when = f"on {day.isoformat()} at {at:%H:%M}, with an alert then"
        return self.result(
            f"Added \"{title}\" to the user's iCloud calendar \"{account.get('calendar_name')}\" {when}. "
            f"Event id {event['id']}.")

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

        owner = core.current_user.get()
        if event.get("remote"):
            # a reminder in the user's iCloud calendar: change it there first. a time makes an
            # all-day reminder a timed one; its alert stays in their calendar
            account = self._connected()
            if not account:
                return self.result("The user's iCloud calendar isn't connected any more, so this reminder "
                                   "can't be changed. They can reconnect it in Settings > Calendar.", success=False)
            changed = dict(event, title=title or event["title"], date=new_date_iso,
                           all_day=bool(event.get("all_day")) and hour is None and minute is None)
            try:
                await asyncio.to_thread(self._client(account).put_event, event["remote"]["url"],
                                        self._remote_ics(changed, owner))
            except CalendarError as e:
                return self.result(f"Couldn't change it in the user's iCloud calendar: {e}", success=False)
            event.update(changed)
            self.events.save()
            return self.result(f"event {event['id']} edited in the user's iCloud calendar")

        event["title"] = title or event['title']
        event["date"] = new_date_iso
        if should_notify is not None:
            event["notify"] = should_notify
        event["notify_channel"] = notify_channel or event.get('notify_channel')
        # backfill the owner for legacy events (created before the field
        # existed), using the user doing the edit, who owns this calendar
        event.setdefault("user", owner)

        # re-time the reminder (or drop it), keeping the chat it goes to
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

        note = ""
        remote = self.events[index].get("remote")
        if remote:
            account = self._connected()
            if account:
                try:
                    await asyncio.to_thread(self._client(account).delete_event, remote["url"])
                except CalendarError as e:
                    return self.result(f"Couldn't delete it from the user's iCloud calendar: {e}", success=False)
            else:
                note = (" Their iCloud calendar isn't connected any more, so it's still there: they can delete "
                        "it on their phone.")

        event = self.events.pop(index)
        self._disarm_reminder(event, core.current_user.get())
        self.events.save()
        return self.result(f"event {id} deleted.{note}")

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

        return self.result("\n".join(self._event_line(event) for event in matches))

    # -- WebUI panel (settings > calendar); always the logged-in user's own account --
    def _panel_view(self) -> dict:
        # never hand the password back to the browser
        account = self._account_store.get("icloud")
        if not account:
            return {"account": None}
        return {"account": {
            "provider": "icloud",
            "username": account.get("username", ""),
            "calendar_url": account.get("calendar_url", ""),
            "calendar_name": account.get("calendar_name", ""),
            "calendars": account.get("calendars", []),
            "added": account.get("added", ""),
        }}

    async def _panel_account(self) -> dict:
        return self._panel_view()

    async def _panel_connect(self, username: str, password: str) -> dict:
        """lists the account's calendars before saving, so a saved account is one that works"""
        username = (username or "").strip()
        # app-specific passwords are shown as abcd-efgh-ijkl-mnop; pasted spaces don't belong
        password = re.sub(r"\s+", "", password or "")
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", username):
            raise CalendarError("Enter your Apple ID (the email address you sign in to iCloud with).")
        if not password:
            raise CalendarError("Enter an app-specific password.")

        calendars = await asyncio.to_thread(CalDavClient(username, password, send=self._caldav_send).calendars)
        if not calendars:
            raise CalendarError("No calendars were found in this iCloud account.")

        store = self._account_store
        previous = store.get("icloud") or {}
        chosen = next((c for c in calendars if c["url"] == previous.get("calendar_url")), calendars[0])
        store["icloud"] = {
            "provider": "icloud",
            "username": username,
            "password": password,
            "calendars": calendars,
            "calendar_url": chosen["url"],
            "calendar_name": chosen["name"],
            "added": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        store.save()
        self.log("calendar", f"connected iCloud for user {core.current_user.get() or '(global)'}")
        return self._panel_view()

    async def _panel_choose_calendar(self, url: str) -> dict:
        store = self._account_store
        account = store.get("icloud")
        if not account:
            raise CalendarError("No iCloud calendar is connected.")
        chosen = next((c for c in account.get("calendars", []) if c["url"] == url), None)
        if chosen is None:
            raise CalendarError("That calendar isn't in this iCloud account.")
        account["calendar_url"] = chosen["url"]
        account["calendar_name"] = chosen["name"]
        store.save()
        return self._panel_view()

    async def _panel_test(self) -> dict:
        """signs in again and refreshes the list of calendars"""
        store = self._account_store
        account = store.get("icloud")
        if not account:
            raise CalendarError("No iCloud calendar is connected.")
        calendars = await asyncio.to_thread(self._client(account).calendars)
        account["calendars"] = calendars
        chosen = next((c for c in calendars if c["url"] == account.get("calendar_url")), None)
        if chosen is not None:
            account["calendar_name"] = chosen["name"]
        store.save()
        if chosen is None:
            raise CalendarError(f"The calendar \"{account.get('calendar_name')}\" isn't in this iCloud account any "
                                "more. Pick another one.")
        return self._panel_view()

    async def _panel_disconnect(self) -> dict:
        store = self._account_store
        if "icloud" in store:
            del store["icloud"]
            store.save()
        return self._panel_view()
