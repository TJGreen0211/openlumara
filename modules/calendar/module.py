import core
import channels.webui.api as webui
import asyncio
import datetime
import os
import re
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
import zoneinfo

import requests
import ulid

REMINDER_HANDLER = "calendar"

# ---------------------------------------------------------------------------
# iCloud calendar (CalDAV). each user connects their own Apple ID with an app-specific
# password in the sidebar's Calendar tab; reminders the AI makes go there as events with an
# alert, so the user's phone does the reminding
# ---------------------------------------------------------------------------
ICLOUD_CALDAV = "https://caldav.icloud.com/"
CALENDAR_ACCOUNTS = "calendar_accounts"
# an all-day reminder alerts at this hour on its day
REMINDER_HOUR = 9
# how long a reminder with a time of day lasts in the calendar
TIMED_REMINDER_MINUTES = 30
# the connected calendar's events are read live and kept this long (the system prompt is
# built every turn); the Calendar tab's refresh button reads them again
REMOTE_CACHE_SECONDS = 120
# how long building the system prompt waits for the calendar before going on without it
PROMPT_WAIT_SECONDS = 8
# events read from each Outlook calendar at a time
OUTLOOK_PAGE = 250

DAV_NS = "DAV:"
CALDAV_NS = "urn:ietf:params:xml:ns:caldav"


# an Outlook calendar is reached through an Outlook account the user connected in
# Settings > Email (modules/mail/module.py signs in with Microsoft and makes the Graph calls)
OUTLOOK = "outlook"
PROVIDER_NAMES = {"icloud": "iCloud", OUTLOOK: "Outlook"}


class CalendarError(Exception):
    """a problem to show the user (or tell the AI) as is. `status` is the calendar
    server's HTTP status when there is one (404: already gone)"""

    def __init__(self, message: str = "", status: int = 0):
        super().__init__(message)
        self.status = status


def provider_name(provider) -> str:
    return PROVIDER_NAMES.get(provider or "icloud", "iCloud")


def outlook_event(title: str, starts: datetime.datetime, minutes: int) -> dict:
    """an Outlook (Graph) event from `starts` (aware) that alerts as it starts. shown as
    free time: it's a reminder, it shouldn't block the user's day for colleagues"""
    utc = datetime.timezone.utc
    begin = starts.astimezone(utc)
    end = begin + datetime.timedelta(minutes=minutes)
    return {
        "subject": title,
        "start": {"dateTime": begin.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
        "end": {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
        "isReminderOn": True,
        "reminderMinutesBeforeStart": 0,
        "showAs": "free",
    }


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


# ---------------------------------------------------------------------------
# reading events. iCloud sends iCalendar text (RFC 5545). it's asked to expand repeating
# events itself (CalDAV's <expand>); a server that doesn't sends the rule, and
# ics_occurrences follows the common ones (no new dependency for an iCalendar library)
# ---------------------------------------------------------------------------
WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
RRULE_PARTS = {"FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "BYMONTHDAY", "BYMONTH", "WKST"}
# how many days/weeks/months/years of a repeating event are walked before giving up
MAX_PERIODS = 40000


def ics_unfold(text: str) -> list:
    """the content lines of iCalendar text, folded lines joined"""
    lines = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] in (" ", "\t") and lines:
            lines[-1] += line[1:]
        elif line:
            lines.append(line)
    return lines


def ics_property(line: str):
    """'DTSTART;TZID=Europe/London:20261205T090000' -> ('DTSTART', {'TZID': 'Europe/London'},
    '20261205T090000'), or None"""
    quoted = False
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            head, value = line[:i], line[i + 1:]
            break
    else:
        return None
    parts = re.split(r';(?=(?:[^"]*"[^"]*")*[^"]*$)', head)
    params = {}
    for part in parts[1:]:
        if "=" in part:
            key, val = part.split("=", 1)
            params[key.strip().upper()] = val.strip().strip('"')
    return parts[0].strip().upper(), params, value


def ics_unescape(value: str) -> str:
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m[1] in "nN" else m[1], value or "")


def ics_events(text: str) -> list:
    """the VEVENTs in iCalendar text: [{NAME: [(params, value), ..]}], with their own
    properties only (not their alarms')"""
    events, current, depth = [], None, 0
    for line in ics_unfold(text):
        prop = ics_property(line)
        if not prop:
            continue
        name, params, value = prop
        if name == "BEGIN":
            if current is None and value.strip().upper() == "VEVENT":
                current, depth = {}, 0
            elif current is not None:
                depth += 1
        elif name == "END":
            if current is not None:
                if depth:
                    depth -= 1
                elif value.strip().upper() == "VEVENT":
                    events.append(current)
                    current = None
        elif current is not None and depth == 0:
            current.setdefault(name, []).append((params, value))
    return events


def _first(event: dict, name: str):
    """(params, value) of the event's first `name` property, or None"""
    values = event.get(name)
    return values[0] if values else None


def ics_zone(tzid, default):
    """a TZID as a timezone. Apple and Microsoft use IANA names; some clients put a path
    before them (/mozilla.org/.../Europe/London). anything else is `default`"""
    name = (tzid or "").strip().strip('"')
    if not name:
        return default
    for candidate in (name, "/".join(name.strip("/").split("/")[-2:])):
        try:
            return zoneinfo.ZoneInfo(candidate)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
            continue
    return default


def ics_times(params: dict, value: str, default_tz) -> list:
    """an iCalendar DATE or DATE-TIME value (or a comma-separated list) -> dates, or aware
    datetimes. a floating time is in `default_tz`; values that can't be read are left out"""
    found = []
    tz = ics_zone(params.get("TZID"), default_tz)
    for item in (value or "").split(","):
        item = item.strip().upper()
        try:
            if (params.get("VALUE") or "").upper() == "DATE" or re.fullmatch(r"\d{8}", item):
                found.append(datetime.datetime.strptime(item[:8], "%Y%m%d").date())
            elif item.endswith("Z"):
                found.append(datetime.datetime.strptime(item[:-1], "%Y%m%dT%H%M%S")
                             .replace(tzinfo=datetime.timezone.utc))
            else:
                found.append(datetime.datetime.strptime(item, "%Y%m%dT%H%M%S").replace(tzinfo=tz))
        except ValueError:
            continue
    return found


def ics_duration(value: str):
    """'PT1H30M' -> timedelta, or None"""
    match = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?",
                         (value or "").strip().upper())
    if not match:
        return None
    delta = datetime.timedelta(weeks=int(match[2] or 0), days=int(match[3] or 0), hours=int(match[4] or 0),
                               minutes=int(match[5] or 0), seconds=int(match[6] or 0))
    return -delta if match[1] == "-" else delta


def parse_rrule(text: str):
    """an RRULE -> a dict rrule_starts follows, or None for a rule it doesn't"""
    parts = {}
    for piece in (text or "").split(";"):
        if "=" in piece:
            key, val = piece.split("=", 1)
            parts[key.strip().upper()] = val.strip().upper()
    if parts.get("FREQ") not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY") or set(parts) - RRULE_PARTS:
        return None
    try:
        rule = {
            "FREQ": parts["FREQ"],
            "INTERVAL": max(1, int(parts.get("INTERVAL") or 1)),
            "COUNT": int(parts["COUNT"]) if "COUNT" in parts else None,
            "UNTIL": parts.get("UNTIL"),
            "BYMONTH": [int(m) for m in parts["BYMONTH"].split(",")] if parts.get("BYMONTH") else [],
            "BYMONTHDAY": [int(d) for d in parts["BYMONTHDAY"].split(",")] if parts.get("BYMONTHDAY") else [],
            "WKST": WEEKDAYS.get(parts.get("WKST") or "MO", 0),
            "BYDAY": [],
        }
    except ValueError:
        return None
    if any(not 1 <= m <= 12 for m in rule["BYMONTH"]) or any(not d or abs(d) > 31 for d in rule["BYMONTHDAY"]):
        return None
    for item in parts["BYDAY"].split(",") if parts.get("BYDAY") else []:
        match = re.fullmatch(r"([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)", item.strip())
        if not match:
            return None
        rule["BYDAY"].append((int(match[1]) if match[1] else None, WEEKDAYS[match[2]]))
    # "the 2nd Tuesday" is followed within a month only (not "the 20th Monday of the year")
    if any(n for n, _ in rule["BYDAY"]) and not (
            rule["FREQ"] == "MONTHLY" or (rule["FREQ"] == "YEARLY" and rule["BYMONTH"])):
        return None
    return rule


def _days_in_month(year: int, month: int) -> int:
    following = datetime.date(year + month // 12, month % 12 + 1, 1)
    return (following - datetime.timedelta(days=1)).day


def _month_dates(year: int, month: int, rule: dict, anchor_day: int) -> list:
    """the days of one month a MONTHLY (or YEARLY) rule picks"""
    size = _days_in_month(year, month)
    weekdays = {wd for _, wd in rule["BYDAY"]}
    if rule["BYMONTHDAY"]:
        days = sorted({d if d > 0 else size + d + 1 for d in rule["BYMONTHDAY"]})
        dates = [datetime.date(year, month, d) for d in days if 1 <= d <= size]
        return [d for d in dates if not weekdays or d.weekday() in weekdays]
    if rule["BYDAY"]:
        found = set()
        for n, weekday in rule["BYDAY"]:
            matching = [datetime.date(year, month, d) for d in range(1, size + 1)
                        if datetime.date(year, month, d).weekday() == weekday]
            if n is None:
                found.update(matching)
            elif 0 < abs(n) <= len(matching):
                found.add(matching[n - 1 if n > 0 else n])
        return sorted(found)
    return [datetime.date(year, month, anchor_day)] if anchor_day <= size else []


def _period(rule: dict, anchor: datetime.date, k: int):
    """-> (the first day of the k-th period after anchor's, the days in it the rule picks)"""
    freq, step = rule["FREQ"], k * rule["INTERVAL"]
    weekdays = {wd for _, wd in rule["BYDAY"]}
    months = rule["BYMONTH"]
    if freq == "DAILY":
        day = anchor + datetime.timedelta(days=step)
        size = _days_in_month(day.year, day.month)
        picked = ((not months or day.month in months) and (not weekdays or day.weekday() in weekdays)
                  and (not rule["BYMONTHDAY"]
                       or day.day in {d if d > 0 else size + d + 1 for d in rule["BYMONTHDAY"]}))
        return day, [day] if picked else []
    if freq == "WEEKLY":
        start = (anchor - datetime.timedelta(days=(anchor.weekday() - rule["WKST"]) % 7)
                 + datetime.timedelta(weeks=step))
        days = [start + datetime.timedelta(days=(wd - rule["WKST"]) % 7) for wd in (weekdays or {anchor.weekday()})]
        return start, sorted(d for d in days if not months or d.month in months)
    if freq == "MONTHLY":
        year, month = divmod(anchor.year * 12 + anchor.month - 1 + step, 12)
        month += 1
        first = datetime.date(year, month, 1)
        if months and month not in months:
            return first, []
        return first, _month_dates(year, month, rule, anchor.day)
    year = anchor.year + step
    dates = []
    for month in months or [anchor.month]:
        dates += _month_dates(year, month, rule, anchor.day)
    return datetime.date(year, 1, 1), sorted(dates)


def rrule_starts(first, rule: dict, stop, until=None):
    """the starts of a repeating event from `first` (a date, or a naive wall-clock datetime)
    up to `stop`. `until` (the rule's UNTIL) is the same kind as `first`"""
    timed = isinstance(first, datetime.datetime)
    anchor = first.date() if timed else first
    stop_day = stop.date() if isinstance(stop, datetime.datetime) else stop
    made = 0
    try:
        for k in range(MAX_PERIODS):
            period_start, days = _period(rule, anchor, k)
            if period_start > stop_day:
                return
            for day in days:
                if day < anchor:
                    continue
                when = datetime.datetime.combine(day, first.time()) if timed else day
                if (until is not None and when > until) or when > stop:
                    return
                made += 1
                if rule["COUNT"] is not None and made > rule["COUNT"]:
                    return
                yield when
    except (ValueError, OverflowError):
        # walked past the last date Python has
        return


def _instance_key(when) -> str:
    """the same occurrence written the same way (a RECURRENCE-ID, an EXDATE, a start)"""
    if isinstance(when, datetime.datetime):
        return when.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return when.isoformat()


def _as_instant(when, tz) -> datetime.datetime:
    if isinstance(when, datetime.datetime):
        return when
    return datetime.datetime.combine(when, datetime.time(), tzinfo=tz)


def _event_spans(event: dict, start, end, default_tz, repeat: bool = True) -> list:
    """[(starts, ends)] of one VEVENT that overlap [start, end): dates for an all-day event,
    aware datetimes otherwise"""
    dtstart = _first(event, "DTSTART")
    times = ics_times(dtstart[0], dtstart[1], default_tz) if dtstart else []
    if not times:
        return []
    first = times[0]
    all_day = not isinstance(first, datetime.datetime)

    length = None
    dtend = _first(event, "DTEND")
    ends = ics_times(dtend[0], dtend[1], default_tz) if dtend else []
    if ends and isinstance(ends[0], datetime.datetime) != all_day:
        length = ends[0] - first
    elif _first(event, "DURATION"):
        length = ics_duration(_first(event, "DURATION")[1])
    if length is None or length < datetime.timedelta(0):
        length = datetime.timedelta(0)
    if all_day:
        length = max(datetime.timedelta(days=length.days), datetime.timedelta(days=1))

    starts = [first]
    rrule = _first(event, "RRULE") if repeat else None
    rule = parse_rrule(rrule[1]) if rrule else None
    if rule:
        tz = None if all_day else first.tzinfo

        def wall(when):
            return when if all_day else when.astimezone(tz).replace(tzinfo=None)

        stop = end.astimezone(default_tz).date() if all_day else wall(end)
        until = None
        found = ics_times({}, rule["UNTIL"], tz or default_tz) if rule["UNTIL"] else []
        if found:
            value = found[0]
            if all_day:
                until = value.astimezone(default_tz).date() if isinstance(value, datetime.datetime) else value
            elif isinstance(value, datetime.datetime):
                until = wall(value)
            else:
                until = datetime.datetime.combine(value, datetime.time.max)
        excluded = {_instance_key(t) for params, value in event.get("EXDATE", [])
                    for t in ics_times(params, value, tz or default_tz)}
        starts = []
        for when in rrule_starts(wall(first), rule, stop, until):
            when = when if all_day else when.replace(tzinfo=tz)
            if _instance_key(when) not in excluded:
                starts.append(when)
        for params, value in event.get("RDATE", []):
            starts += [t for t in ics_times(params, value, tz or default_tz)
                       if isinstance(t, datetime.datetime) != all_day]

    spans = []
    for when in starts:
        finish = when + length
        a, b = _as_instant(when, default_tz), _as_instant(finish, default_tz)
        if a < end and (b > start or (a == b and a >= start)):
            spans.append((when, finish))
    return spans


def ics_occurrences(text: str, start: datetime.datetime, end: datetime.datetime, default_tz) -> list:
    """the events in iCalendar text that overlap [start, end) (aware), repeating ones expanded:
    [{uid, title, location, start, end, all_day}], start/end dates for all-day events and aware
    datetimes otherwise. cancelled ones are left out"""
    groups = {}
    for event in ics_events(text):
        uid = ics_unescape((_first(event, "UID") or ({}, ""))[1]).strip()
        groups.setdefault(uid, []).append(event)

    found = []
    for uid, events in groups.items():
        # a changed (or cancelled) occurrence of a repeating event replaces the one the rule makes
        moved = {}
        for event in events:
            rid = _first(event, "RECURRENCE-ID")
            for when in ics_times(rid[0], rid[1], default_tz)[:1] if rid else []:
                moved[_instance_key(when)] = event
        spans = []
        for event in events:
            if _first(event, "RECURRENCE-ID"):
                spans += [(event, s, e) for s, e in _event_spans(event, start, end, default_tz, repeat=False)]
            else:
                spans += [(event, s, e) for s, e in _event_spans(event, start, end, default_tz)
                          if _instance_key(s) not in moved]
        for event, starts, ends in spans:
            if (_first(event, "STATUS") or ({}, ""))[1].strip().upper() == "CANCELLED":
                continue
            found.append({
                "uid": uid,
                "title": ics_unescape((_first(event, "SUMMARY") or ({}, ""))[1]).strip() or "(no title)",
                "location": ics_unescape((_first(event, "LOCATION") or ({}, ""))[1]).strip(),
                "start": starts,
                "end": ends,
                "all_day": not isinstance(starts, datetime.datetime),
            })
    return found


def graph_time(value):
    """a Graph dateTimeTimeZone ({dateTime, timeZone}) -> an aware datetime, or None"""
    try:
        wall = datetime.datetime.fromisoformat(str(value["dateTime"])[:19])
    except (KeyError, TypeError, ValueError):
        return None
    zone = str(value.get("timeZone") or "UTC")
    utc = datetime.timezone.utc
    return wall.replace(tzinfo=utc if zone.upper() == "UTC" else ics_zone(zone, utc))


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

    def events(self, calendar_url: str, start: datetime.datetime, end: datetime.datetime) -> list:
        """[(event url, iCalendar text)]: the calendar's events overlapping [start, end) (aware).
        iCloud is asked to expand repeating events; ics_occurrences follows a rule it sends instead"""
        utc = datetime.timezone.utc
        span = f'start="{start.astimezone(utc):%Y%m%dT%H%M%SZ}" end="{end.astimezone(utc):%Y%m%dT%H%M%SZ}"'
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                f'<c:calendar-query xmlns:d="{DAV_NS}" xmlns:c="{CALDAV_NS}">'
                f'<d:prop><d:getetag/><c:calendar-data><c:expand {span}/></c:calendar-data></d:prop>'
                '<c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
                f'<c:time-range {span}/></c:comp-filter></c:comp-filter></c:filter></c:calendar-query>')
        status, final, content = self.request(
            "REPORT", calendar_url, body.encode("utf-8"),
            {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"})
        if status != 207:
            raise CalendarError(f"iCloud didn't send the events (it answered {status}).")
        try:
            tree = ET.fromstring(content)
        except ET.ParseError:
            raise CalendarError("iCloud sent an answer that couldn't be read.")
        found = []
        for response in tree.findall(f"{{{DAV_NS}}}response"):
            data = response.findtext(f".//{{{CALDAV_NS}}}calendar-data")
            if data and data.strip():
                href = (response.findtext(f"{{{DAV_NS}}}href") or "").strip()
                found.append((urllib.parse.urljoin(final, href), data))
        return found


class Calendar(core.module.Module):
    """Lets your AI manage a calendar for you. Each user can also connect their own iCloud or Outlook calendar in \
the sidebar's Calendar tab: its events show in that tab and the AI knows about them, and when they ask to be \
reminded of something, the AI puts it in their calendar with an alert, so their phone or Outlook reminds them."""
    category = "life"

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
        # the connected calendar's events as last read, per user (_remote_events)
        self._remote_cache = {}
        # the last read without a problem, per user: what the system prompt shows when a
        # read fails (_remote_events stale_ok)
        self._last_good_read = {}

        # reminders are one-off jobs in the core scheduler (core/scheduler.py), so they
        # survive restarts and show up in the Check-ins panel. events from before that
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
                        # the user deleted the reminder in the Check-ins panel: keep it off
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
        self._remote_cache.pop(username, None)
        self._last_good_read.pop(username, None)

    # -- the user's connected calendar (iCloud, or Outlook through the mail module) --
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
        """the user's connected calendar with a calendar picked (iCloud or Outlook), or None.
        there's only ever one: connecting one replaces the other. an Outlook calendar only
        counts while the mail module still has its account (see _outlook_problem)"""
        outlook = self._outlook_entry()
        if outlook:
            return None if self._outlook_problem(outlook) else outlook
        return self._icloud_account()

    def _outlook_entry(self):
        outlook = self._account_store.get(OUTLOOK)
        return outlook if outlook and outlook.get("calendar_id") else None

    def _outlook_problem(self, entry):
        """why the stored Outlook calendar can't take reminders right now, or None. the calendar
        never holds tokens, so it depends on the mail module and the account staying there"""
        if self._mail() is None:
            return "The email module is off, so the Outlook calendar can't be reached."
        account = next((a for a in self._outlook_accounts() if a["id"] == entry.get("account")), None)
        if account is None:
            return f"The Outlook account {entry.get('username') or ''} was removed from Settings > Email."
        if not account.get("calendar"):
            return ("The Outlook account was connected without calendar access. Sign in with Microsoft again "
                    "for it in Settings > Email.")
        return None

    def _forget_outlook_account(self, account_id: str):
        """the mail module removed this Outlook account: a calendar connected through it is gone
        too, so the Calendar tab offers to connect one again"""
        store = self._account_store
        if (store.get(OUTLOOK) or {}).get("account") == (account_id or "").strip().lower():
            store.pop(OUTLOOK, None)
            store.save()
            self._forget_remote()

    def _icloud_account(self):
        account = self._account_store.get("icloud")
        if account and account.get("calendar_url"):
            return account
        return None

    def _client(self, account) -> CalDavClient:
        return CalDavClient(account["username"], account["password"], send=self._caldav_send)

    def _mail(self):
        """the mail module, which holds the user's Outlook sign-ins"""
        mail = (getattr(self.manager, "modules", None) or {}).get("mail")
        return mail if hasattr(mail, "_microsoft_api") else None

    def _outlook_accounts(self) -> list:
        mail = self._mail()
        return mail._microsoft_accounts() if mail else []

    async def _outlook(self, account_id: str, method: str, path: str, params: dict = None, body=None) -> dict:
        """a Graph call as one of the user's Outlook accounts (made by the mail module)"""
        mail = self._mail()
        if mail is None:
            raise CalendarError("The email module is off, so the Outlook calendar can't be reached.")
        try:
            return await mail._microsoft_api(account_id, method, path, params=params, body=body)
        except Exception as e:
            # the mail module's errors are written for people; anything else is a bug
            if type(e).__name__ not in ("MailError", "GraphError"):
                self.log("calendar", f"outlook call failed: {type(e).__name__}: {e}")
            raise CalendarError(str(e) or type(e).__name__, getattr(e, "status", 0))

    async def _outlook_calendars(self, account_id: str) -> list:
        """[{id, name}]: the calendars the account can add events to, its main one first"""
        reply = await self._outlook(account_id, "GET", "/me/calendars",
                                    {"$select": "id,name,canEdit,isDefaultCalendar", "$top": "100"})
        found = [c for c in reply.get("value") or [] if c.get("id") and c.get("canEdit", True)]
        found.sort(key=lambda c: not c.get("isDefaultCalendar"))
        return [{"id": c["id"], "name": c.get("name") or "Calendar"} for c in found]

    def _outlook_body(self, event, owner) -> dict:
        """the Outlook copy of one of our reminder events. Outlook can't alert partway through
        an all-day event, so a reminder for a day is a short event at REMINDER_HOUR instead"""
        tz = core.scheduler.user_timezone(owner)
        when = datetime.datetime.fromisoformat(event["date"])
        if event.get("all_day"):
            starts = datetime.datetime.combine(when.date(), datetime.time(REMINDER_HOUR), tzinfo=tz)
        else:
            starts = when.replace(tzinfo=tz)
        return outlook_event(event["title"], starts, TIMED_REMINDER_MINUTES)

    @staticmethod
    def _quote(value: str) -> str:
        return urllib.parse.quote(str(value), safe="")

    # -- reading the connected calendar: the Calendar tab and the AI see its events --
    def _forget_remote(self):
        """the user's calendar changed (an event made, moved or deleted, another calendar
        connected): read it again next time"""
        self._remote_cache.pop(core.current_user.get(), None)
        self._last_good_read.pop(core.current_user.get(), None)

    async def _remote_events(self, start, end, fresh: bool = False, wait: float = None,
                             stale_ok: bool = False) -> dict:
        """the connected calendar's events from `start` to `end` (naive, the user's wall clock),
        as _fetch_remote reads them. kept REMOTE_CACHE_SECONDS; one read at a time per range,
        so the tab and the system prompt share it. `wait`: give up waiting after that many
        seconds (the read goes on and is kept for next time). stale_ok (the system prompt):
        when it can't be read, the last good read's events in the range instead of an error.
        a chat keeps its system prompt for the day, so a passing failure would stay in it,
        and the calendar tools still read it live"""
        owner = core.current_user.get()
        read = await self._read_remote(start, end, fresh=fresh, wait=wait)
        if not read["errors"]:
            if read["provider"]:
                self._last_good_read[owner] = read
            return read
        good = self._last_good_read.get(owner)
        if not stale_ok or good is None or self._connected() is None:
            return read
        # every event overlapping the range, as the live read gives (one that began
        # before it, like a trip, is still going on)
        low, high = start.isoformat(), end.isoformat()
        return {**good, "events": [e for e in good["events"] if (e.get("end") or e["date"]) >= low
                                   and e["date"] <= high]}

    async def _read_remote(self, start, end, fresh: bool = False, wait: float = None) -> dict:
        """_remote_events without the last good read"""
        owner = core.current_user.get()
        cache = self._remote_cache.setdefault(owner, {})
        key = (start.isoformat(), end.isoformat())
        now = time.monotonic()
        entry = cache.get(key)
        if entry is None or fresh or (entry["task"].done() and now - entry["at"] > REMOTE_CACHE_SECONDS):
            for old in [k for k, e in cache.items() if e["task"].done() and now - e["at"] > REMOTE_CACHE_SECONDS]:
                del cache[old]
            entry = {"at": now, "task": asyncio.ensure_future(self._fetch_remote(owner, start, end))}
            cache[key] = entry
        task = entry["task"]
        if task.done():
            return task.result()
        try:
            if wait is None:
                return await asyncio.shield(task)
            return await asyncio.wait_for(asyncio.shield(task), wait)
        except asyncio.TimeoutError:
            return {"events": [], "errors": ["your calendar didn't answer in time"], "fetched": set(),
                    "provider": None, "account": None}

    async def _fetch_remote(self, owner, start, end) -> dict:
        """reads the connected calendar (every calendar in the account) -> {events, errors,
        fetched: the calendars read (iCloud urls, Outlook names), provider, account}. never raises"""
        result = {"events": [], "errors": [], "fetched": set(), "provider": None, "account": None}
        try:
            account = self._connected()
            if account is None:
                outlook = self._outlook_entry()
                if outlook:
                    result["errors"].append(self._outlook_problem(outlook))
                return result
            tz = core.scheduler.user_timezone(owner)
            begin, until = start.replace(tzinfo=tz), end.replace(tzinfo=tz)
            provider = account.get("provider") or "icloud"
            result["provider"], result["account"] = provider, account.get("account")
            if provider == OUTLOOK:
                calendars = [c for c in account.get("calendars") or [] if c.get("id")]
                reads = [self._read_outlook(account["account"], c, begin, until, tz) for c in calendars]
            else:
                calendars = [c for c in account.get("calendars") or [] if c.get("url")]
                client = self._client(account)
                reads = [self._read_icloud(client, c, begin, until, tz) for c in calendars]
            failed = {}
            for calendar, outcome in zip(calendars, await asyncio.gather(*reads, return_exceptions=True)):
                if isinstance(outcome, BaseException):
                    if not isinstance(outcome, CalendarError):
                        self.log("calendar", f"reading {provider} failed: {type(outcome).__name__}: {outcome}")
                    failed.setdefault(str(outcome) or type(outcome).__name__, []).append(calendar.get("name") or "")
                    continue
                result["events"] += outcome
                result["fetched"].add(calendar["id"] if provider == OUTLOOK else calendar["url"])
                result["fetched"].add(calendar.get("name"))
            name = provider_name(provider)
            for message, names in failed.items():
                result["errors"].append(f"Couldn't read your {name} calendar \"{', '.join(names)}\": {message}")
        except Exception as e:
            self.log("calendar", f"reading the calendar failed: {type(e).__name__}: {e}")
            result["errors"].append(f"Couldn't read your calendar ({type(e).__name__}).")
        return result

    def _remote_item(self, provider: str, ref: str, found: dict, calendar: str, tz) -> dict:
        """an event read from the connected calendar, with times on the user's wall clock"""
        def local(when):
            if isinstance(when, datetime.datetime):
                return when.astimezone(tz).replace(tzinfo=None).isoformat()
            return datetime.datetime.combine(when, datetime.time()).isoformat()

        return {
            "ref": (provider, ref),
            "key": f"{provider}:{ref}:{_instance_key(found['start'])}",
            "title": found["title"],
            "date": local(found["start"]),
            "end": local(found["end"]),
            "all_day": found["all_day"],
            "location": found.get("location") or "",
            "calendar": calendar,
        }

    async def _read_icloud(self, client, calendar, begin, until, tz) -> list:
        found = await asyncio.to_thread(client.events, calendar["url"], begin, until)
        return [self._remote_item("icloud", occurrence["uid"], occurrence, calendar.get("name"), tz)
                for _, text in found for occurrence in ics_occurrences(text, begin, until, tz)]

    async def _read_outlook(self, account_id, calendar, begin, until, tz) -> list:
        """calendarView expands repeating events; times come back in UTC"""
        utc = datetime.timezone.utc
        reply = await self._outlook(account_id, "GET", f"/me/calendars/{self._quote(calendar['id'])}/calendarView", {
            "startDateTime": begin.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endDateTime": until.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "$select": "id,subject,start,end,isAllDay,location,isCancelled",
            "$orderby": "start/dateTime",
            "$top": str(OUTLOOK_PAGE),
        })
        events = []
        for item in reply.get("value") or []:
            starts, ends = graph_time(item.get("start")), graph_time(item.get("end"))
            if item.get("isCancelled") or not item.get("id") or starts is None:
                continue
            ends = ends or starts
            all_day = bool(item.get("isAllDay"))
            if all_day:
                # an all-day event is a whole day wherever the user is
                starts, ends = starts.date(), max(ends.date(), starts.date() + datetime.timedelta(days=1))
            found = {"title": (item.get("subject") or "").strip() or "(no title)", "start": starts, "end": ends,
                     "all_day": all_day, "location": ((item.get("location") or {}).get("displayName") or "").strip()}
            events.append(self._remote_item(OUTLOOK, item["id"], found, calendar.get("name"), tz))
        return events

    @staticmethod
    def _local_ref(event):
        """(provider, uid or Outlook id) of one of our events that's in the user's calendar"""
        remote = event.get("remote")
        if not remote:
            return None
        provider = remote.get("provider") or "icloud"
        return (provider, remote.get("id") if provider == OUTLOOK else remote.get("uid"))

    @staticmethod
    def _was_read(remote: dict, read: dict) -> bool:
        """whether the calendar one of our events went to was read just now (so if the event
        wasn't in it, it was deleted or moved there)"""
        provider = remote.get("provider") or "icloud"
        if provider != read["provider"]:
            return False
        if provider == OUTLOOK:
            return remote.get("account") == read["account"] and remote.get("calendar") in read["fetched"]
        return any(remote.get("url", "").startswith(url) for url in read["fetched"] if url and "://" in url)

    def _local_when(self, event, owner) -> datetime.datetime:
        when = datetime.datetime.fromisoformat(event["date"])
        if when.tzinfo is not None:
            when = when.astimezone(core.scheduler.user_timezone(owner)).replace(tzinfo=None)
        return when

    async def _calendar_events(self, start, end, fresh: bool = False, wait: float = None, stale_ok: bool = False):
        """the user's events from `start` to `end` (naive, their wall clock): their connected
        calendar's, read live, and the ones kept here. -> (events sorted by date, problems reading
        the calendar). one of our reminders shows as its calendar has it now (moved or renamed on
        the phone), and not at all once deleted there"""
        owner = core.current_user.get()
        read = await self._remote_events(start, end, fresh=fresh, wait=wait, stale_ok=stale_ok)
        ours = {}
        for event in self.events:
            ref = self._local_ref(event)
            if ref:
                ours[ref] = event

        items, shown = [], set()
        for found in read["events"]:
            event = ours.get(found["ref"])
            if event is None:
                # made in the calendar itself: shown, but not changed from here
                items.append({"id": found["key"], "title": found["title"], "date": found["date"],
                              "end": found["end"], "all_day": found["all_day"], "notify": False,
                              "provider": provider_name(found["ref"][0]), "calendar": found["calendar"],
                              "location": found["location"], "editable": False})
            elif event["id"] not in shown:
                shown.add(event["id"])
                # an all-day reminder stays all-day (in Outlook it's a 9:00 event)
                all_day = bool(event.get("all_day")) or found["all_day"]
                items.append({**self._ui_event(event, owner), "title": found["title"],
                              "date": found["date"][:10] + "T00:00:00" if all_day else found["date"],
                              "end": found["end"], "all_day": all_day, "location": found["location"],
                              "calendar": found["calendar"]})

        for event in self.events:
            if event.get("id") in shown:
                continue
            try:
                when = self._local_when(event, owner)
            except (KeyError, TypeError, ValueError):
                continue
            if not start <= when <= end:
                continue
            if event.get("remote") and self._was_read(event["remote"], read):
                continue
            items.append(self._ui_event(event, owner))
        return sorted(items, key=lambda item: item["date"]), read["errors"]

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
        date_range = int(self.config.get("range", default=7))
        include_past = self.config.get("include_past_events")

        # fork: use the user's clock so the prompt follows their timezone and test clock
        today = self._ui_now(core.current_user.get()).replace(hour=0, minute=0, second=0, microsecond=0)

        # future is always today + the configured range
        future_boundary = today + datetime.timedelta(days=date_range)

        # past boundary depends on the setting. if we want to include past events, it's the configured amount of days into the past
        if include_past:
            past_boundary = today - datetime.timedelta(days=date_range)
        else:
            past_boundary = today

        # fork: their connected calendar's events too, read live (not waiting long for it).
        # this is for the system prompt only: a failed read gives the last good one
        matches, errors = await self._calendar_events(past_boundary, future_boundary, wait=PROMPT_WAIT_SECONDS,
                                                      stale_ok=True)
        return matches, errors

    async def _get_event_by_id(self, id: str):
        for index, event in enumerate(self.events):
            if event['id'].strip() == id.strip():
                return index

        return -1

    def _event_line(self, item) -> str:
        """one event (from _calendar_events) for the AI. events it can't change have no id"""
        date = item["date"]
        end = item.get("end") or ""
        if item.get("all_day"):
            when = f"{date[:10]} (all day)"
            if end:
                # the end is the day after the last one
                last = (datetime.date.fromisoformat(end[:10]) - datetime.timedelta(days=1)).isoformat()
                if last > date[:10]:
                    when = f"{date[:10]} to {last} (all day)"
        else:
            when = date
            if end > date:
                when += f" to {end[11:16] if end[:10] == date[:10] else end}"
        where = ""
        if item.get("provider"):
            name = f" \"{item['calendar']}\"" if item.get("calendar") else ""
            where = f" [in their {item['provider']} calendar{name}]"
        place = f" at {item['location']}" if item.get("location") else ""
        line = f"on {when}: {item['title']}{place}{where}"
        return f"{item['id']}: {line}" if item.get("editable", True) else line

    async def on_system_prompt(self):
        parts = []
        account = self._connected()
        if account:
            parts.append(
                f"The user has connected their {provider_name(account.get('provider'))} calendar "
                f"\"{account.get('calendar_name')}\". When they ask to be reminded of something, or tell you about "
                "something they need to do, use calendar_add_reminder: it goes in that calendar with an alert, so "
                "they get reminded there. Don't also schedule a reminder for it. Events you add go in that "
                "calendar too.")

        if self.config.get("insert_system_prompt", True):
            items, errors = await self._get_events_in_range()
            output = [self._event_line(item) for item in items]
            if output:
                if any(not item.get("editable", True) for item in items):
                    output.insert(0, "Their upcoming events (the ones without an id were made in their own calendar "
                                     "and can't be changed with your calendar tools):")
                parts.append("\n".join(output))
            if errors:
                parts.append("Their calendar couldn't be read just now, so events in it may be missing: "
                             + " ".join(errors))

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

    @core.module.tool
    async def add_reminder(self, title: str, date: str = "", time: str = ""):
        """Puts a reminder in the user's own calendar (iCloud or Outlook), which alerts them. Use it when the \
user asks to be reminded of something, or tells you about something they need to do. Without a time it alerts at \
9 AM on that day (in iCloud an all-day event; in Outlook a 9:00 event); with a time it's an event at that time with \
an alert as it starts.

        Args:
            title: What to remind them of, short, eg. 'Renew passport'.
            date: The day, YYYY-MM-DD, in the user's local time. Leave empty for today (tomorrow if it's already \
past the alert's time).
            time: A time of day, 24-hour HH:MM, eg. '15:00', for a reminder at that time. Leave empty for an \
all-day reminder (not for today once it's past 9 AM: give a time then).
        """
        title = (title or "").strip()
        if not title:
            return self.result("The reminder needs a title.", success=False)
        account = self._connected()
        if not account:
            outlook = self._outlook_entry()
            if outlook:
                return self.result(
                    f"The user's Outlook calendar can't take reminders right now: {self._outlook_problem(outlook)} "
                    "Use a scheduled reminder instead, and tell them how to fix the calendar.", success=False)
            return self.result(
                "The user hasn't connected a calendar (they can in the sidebar's Calendar tab), so this can't go in "
                "their calendar. Use a scheduled reminder instead.", success=False)
        return await self._add_to_connected(account, title, date, time)

    async def _add_to_connected(self, account, title, date, time):
        """fork: puts an event with an alert in the user's connected calendar (iCloud or
        Outlook), keeping a local copy that points at it. date/time as add_reminder takes them"""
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
        # without a time the alert is at REMINDER_HOUR (iCloud's all-day alarm, Outlook's 9:00
        # event): for today after that, it would be made in the past and never alert
        if not starts and datetime.datetime.combine(day, datetime.time(REMINDER_HOUR), tzinfo=tz) <= now:
            return self.result(
                f"Without a time, a reminder alerts at {REMINDER_HOUR}:00, which has already passed today. "
                "Give it a time later today, or ask the user which day they want it.", success=False)

        event = {
            "id": str(ulid.ULID()),
            "user": owner,
            "title": title,
            "date": datetime.datetime.combine(day, at or datetime.time()).isoformat(),
            "all_day": at is None,
            # the alert is in their calendar; the server doesn't remind them as well
            "notify": False,
        }
        provider = account.get("provider") or "icloud"
        name = provider_name(provider)
        try:
            if provider == OUTLOOK:
                created = await self._outlook(
                    account["account"], "POST", f"/me/calendars/{self._quote(account['calendar_id'])}/events",
                    body=self._outlook_body(event, owner))
                if not created.get("id"):
                    raise CalendarError("Outlook didn't say what it saved.")
                event["remote"] = {"provider": OUTLOOK, "account": account["account"], "id": created["id"],
                                   "calendar": account.get("calendar_name")}
            else:
                uid = str(uuid.uuid4()).upper()
                url = await asyncio.to_thread(
                    self._client(account).put_event, event_url(account["calendar_url"], uid),
                    reminder_ics(uid, title, day, starts, now=now))
                event["remote"] = {"provider": "icloud", "uid": uid, "url": url,
                                   "calendar": account.get("calendar_name")}
        except CalendarError as e:
            return self.result(f"Couldn't add it to the user's {name} calendar: {e}", success=False)
        self.events.append(event)
        self.events.save()
        self._forget_remote()

        if at is None and provider == OUTLOOK:
            when = f"on {day.isoformat()} as a {REMINDER_HOUR}:00 event (shown as free) with an alert then"
        elif at is None:
            when = f"all day on {day.isoformat()}, with an alert at {REMINDER_HOUR}:00 that morning"
        else:
            when = f"on {day.isoformat()} at {at:%H:%M}, with an alert then"
        return self.result(
            f"Added \"{title}\" to the user's {name} calendar \"{account.get('calendar_name')}\" {when}. "
            f"Event id {event['id']}.")

    @core.module.tool(approval=True, reason="add an event to your calendar")
    async def add_event(self, title: str, year: int, month: int, day: int, hour: int, minute: int, should_notify: bool = True, notify_channel: str = None):
        """Adds an event at a time of day to the user's calendar. If they connected their own calendar (iCloud \
or Outlook), it goes there, with an alert as it starts; otherwise it stays in OpenLumara's calendar, with a \
reminder from the server if should_notify.

        Args:
            title: What the event is, eg. 'Dinner with Sam'.
            year: The year, in the user's local time.
            month: The month, 1-12.
            day: The day of the month.
            hour: The hour, 0-23, in the user's local time.
            minute: The minute, 0-59.
            should_notify: Without a connected calendar: whether the server reminds the user when it starts.
            notify_channel: Without a connected calendar: where that reminder goes (leave empty for the usual place).
        """
        # fork: the user's own calendar takes it, as calendar_add_reminder with a time does.
        # The AI picked this tool for "add an event" and the event never reached their phone
        account = self._connected()
        if account:
            try:
                when = datetime.datetime(year=year, month=month, day=day, hour=hour, minute=minute)
            except (TypeError, ValueError) as e:
                return self.result(f"That isn't a date and time: {e}", success=False)
            return await self._add_to_connected(account, (title or "").strip() or "Event",
                                                when.date().isoformat(), when.strftime("%H:%M"))
        outlook = self._outlook_entry()
        if outlook:
            # it is set up but can't be reached: a local event would never reach their calendar
            return self.result(
                f"The user's Outlook calendar can't take events right now: {self._outlook_problem(outlook)} "
                "Tell them how to fix the calendar.", success=False)

        # the reminder comes back to the chat the event was made in
        _, chat_id = core.scheduler.asked_from(self.channel) if should_notify else (None, None)
        event = self._new_event(title, datetime.datetime(year=year, month=month, day=day, hour=hour, minute=minute),
                                should_notify, notify_channel, chat_id)
        return self.result(f"appointment added with ID {event['id']}")

    def _new_event(self, title: str, when: datetime.datetime, should_notify: bool, notify_channel, chat_id):
        """a local event (with a server reminder if should_notify). chat_id: where the reminder
        goes, None for its own Check-ins chat"""
        event = {
            "id": str(ulid.ULID()),
            # record the owner so notifications restore the right context
            # (None = global calendar, used by non-webui channels)
            "user": core.current_user.get(),
            "title": title,
            "date": datetime.datetime.isoformat(when),
            "notify": should_notify,
            "notify_channel": notify_channel or self.config.get("notification_channel")
        }

        if should_notify:
            self._arm_reminder(event, event["user"], chat_id=chat_id)

        self.events.append(event)
        self.events.save()
        return event

    @core.module.tool(approval=True, reason="change an event in your calendar")
    async def edit_event(self, id: str, title: str = None, year: int = None, month: int = None, day: int = None, hour: int = None, minute: int = None, should_notify: bool = None, notify_channel: str = None):
        # a new reminder goes to the chat the AI was asked in
        _, asked_in = core.scheduler.asked_from(self.channel)
        return await self._edit_event(id, title, year, month, day, hour, minute, should_notify, notify_channel,
                                      reminder_chat=asked_in)

    async def _edit_event(self, id, title, year, month, day, hour, minute, should_notify, notify_channel,
                          reminder_chat=None):
        """reminder_chat: where a reminder that had no chat yet goes (None: its own Check-ins chat)"""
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
        remote = event.get("remote")
        if remote:
            # a reminder in the user's own calendar: change it there first. a time makes an
            # all-day reminder a timed one; its alert stays in their calendar
            provider = remote.get("provider") or "icloud"
            name = provider_name(provider)
            changed = dict(event, title=title or event["title"], date=new_date_iso,
                           all_day=bool(event.get("all_day")) and hour is None and minute is None)
            try:
                if provider == OUTLOOK:
                    # the outlook account it was made in, even if reminders now go elsewhere
                    await self._outlook(remote["account"], "PATCH", f"/me/events/{self._quote(remote['id'])}",
                                        body=self._outlook_body(changed, owner))
                else:
                    account = self._icloud_account()
                    if not account:
                        return self.result("The user's iCloud calendar isn't connected any more, so this reminder "
                                           "can't be changed. They can reconnect it in the sidebar's Calendar tab.",
                                           success=False)
                    await asyncio.to_thread(self._client(account).put_event, remote["url"],
                                            self._remote_ics(changed, owner))
            except CalendarError as e:
                return self.result(f"Couldn't change it in the user's {name} calendar: {e}", success=False)
            event.update(changed)
            self.events.save()
            self._forget_remote()
            return self.result(f"event {event['id']} edited in the user's {name} calendar")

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
        chat_id = (old_job or {}).get("chat_id") or reminder_chat
        if event.get("notify"):
            self._arm_reminder(event, owner, chat_id=chat_id)
        else:
            self._disarm_reminder(event, owner)
        self.events.save()

        return self.result(f"event {event['id']} edited")

    @core.module.tool(approval=True, reason="delete an event from your calendar")
    async def delete_event(self, id: str):
        index = await self._get_event_by_id(id)
        if index < 0:
            return self.result("Error: Event with that ID does not exist", success=False)

        note = ""
        remote = self.events[index].get("remote")
        if remote:
            provider = remote.get("provider") or "icloud"
            name = provider_name(provider)
            if provider == OUTLOOK:
                reachable = any(a["id"] == remote.get("account") for a in self._outlook_accounts())
            else:
                account = self._icloud_account()
                reachable = account is not None
            if reachable:
                try:
                    if provider == OUTLOOK:
                        await self._outlook(remote["account"], "DELETE", f"/me/events/{self._quote(remote['id'])}")
                    else:
                        await asyncio.to_thread(self._client(account).delete_event, remote["url"])
                except CalendarError as e:
                    # 404: they already deleted it themselves
                    if e.status != 404:
                        return self.result(f"Couldn't delete it from the user's {name} calendar: {e}",
                                           success=False)
            else:
                note = (f" Their {name} calendar isn't connected any more, so it's still there: they can delete "
                        "it themselves.")

        event = self.events.pop(index)
        self._disarm_reminder(event, core.current_user.get())
        self.events.save()
        if remote:
            self._forget_remote()
        return self.result(f"event {id} deleted.{note}")

    @core.module.command("calendar", send_to_ai=False)
    async def cmd_calendar(self, args: list):
        """Look up calendar events in a date range. Without dates, uses configured range."""
        # fork: the user's clock, as the system prompt and the Calendar tab use
        today = self._ui_now(core.current_user.get()).replace(hour=0, minute=0, second=0, microsecond=0)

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

        # fork: their connected calendar's events too
        matches, errors = await self._calendar_events(past_boundary, future_boundary)
        output = []
        for event in matches:
            when = datetime.datetime.fromisoformat(event["date"])
            date_str = when.strftime("%x") + (" (all day)" if event.get("all_day") else when.strftime(" at %X"))
            output.append(f"{date_str}: {event['title']}")
        output += errors

        return "\n".join(output) or "No events found in this range."

    @core.module.tool
    async def read_calendar_range(self, start_date: str, end_date: str):
        """Read calendar events within a date range, including the ones in the user's connected iCloud or Outlook \
calendar. Both dates are required (YYYY-MM-DD; the end date's whole day is included)."""
        owner = core.current_user.get()
        try:
            past_boundary = datetime.datetime.fromisoformat(start_date.strip())
            future_boundary = datetime.datetime.fromisoformat(end_date.strip())
        except (AttributeError, ValueError):
            return self.result("Error: Invalid date format. Use ISO format (e.g., 2024-01-15).", success=False)
        # fork: times on the user's clock, and a bare end date means to the end of that day
        tz = core.scheduler.user_timezone(owner)
        past_boundary, future_boundary = (
            when.astimezone(tz).replace(tzinfo=None) if when.tzinfo else when
            for when in (past_boundary, future_boundary))
        if len(end_date.strip()) == 10:
            future_boundary += datetime.timedelta(days=1, microseconds=-1)

        matches, errors = await self._calendar_events(past_boundary, future_boundary)
        if not matches:
            return self.result(" ".join(["No events found in this range."] + errors), success=False)

        lines = [self._event_line(event) for event in matches]
        if any(not event.get("editable", True) for event in matches):
            lines.insert(0, "(Events without an id were made in the user's own calendar and can't be changed with "
                            "the calendar tools.)")
        return self.result("\n".join(lines + errors))

    # -- the connected calendar (the Calendar tab's account modal, through the routes at the end);
    # always the logged-in user's own account --
    def _panel_entry(self):
        """(key, stored entry) of the user's connected calendar, or (None, None)"""
        store = self._account_store
        for key in (OUTLOOK, "icloud"):
            if store.get(key):
                return key, store[key]
        return None, None

    def _panel_view(self) -> dict:
        # never hand the password back to the browser. calendars are {id, name} for both
        # kinds (an iCloud calendar's id is its address)
        mail = self._mail()
        view = {"account": None, "outlook": {
            "signin": bool(mail and mail._microsoft_ready()),
            "accounts": self._outlook_accounts(),
        }}
        key, account = self._panel_entry()
        if account:
            view["account"] = {
                "provider": key,
                "username": account.get("username", ""),
                "calendar_id": account.get("calendar_id") or account.get("calendar_url", ""),
                "calendar_name": account.get("calendar_name", ""),
                "calendars": [{"id": c.get("id") or c.get("url"), "name": c.get("name", "")}
                              for c in account.get("calendars", [])],
                "added": account.get("added", ""),
                # an Outlook calendar that can't take reminders now (account removed, mail off)
                "problem": self._outlook_problem(account) if key == OUTLOOK else None,
            }
        return view

    async def _panel_account(self) -> dict:
        return self._panel_view()

    async def _panel_connect(self, username: str, password: str) -> dict:
        """iCloud. lists the account's calendars before saving, so a saved account is one that works"""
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
        # one connected calendar at a time
        store.pop(OUTLOOK, None)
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
        self._forget_remote()
        return self._panel_view()

    async def _panel_connect_outlook(self, account_id: str) -> dict:
        """puts reminders in the calendar of an Outlook account from Settings > Email"""
        account_id = (account_id or "").strip().lower()
        outlook = next((a for a in self._outlook_accounts() if a["id"] == account_id), None)
        if outlook is None:
            raise CalendarError("That Outlook account isn't connected. Connect it in Settings > Email first.")
        if not outlook["calendar"]:
            raise CalendarError("That Outlook account was connected without calendar access. Sign in with "
                                "Microsoft again for it in Settings > Email, then try again.")
        calendars = await self._outlook_calendars(account_id)
        if not calendars:
            raise CalendarError("No calendars you can add events to were found in this Outlook account.")

        store = self._account_store
        previous = store.get(OUTLOOK) or {}
        chosen = calendars[0]
        if previous.get("account") == account_id:
            chosen = next((c for c in calendars if c["id"] == previous.get("calendar_id")), chosen)
        # one connected calendar at a time: this replaces iCloud (and forgets its password)
        store.pop("icloud", None)
        store[OUTLOOK] = {
            "provider": OUTLOOK,
            "account": account_id,
            "username": outlook["email"],
            "calendars": calendars,
            "calendar_id": chosen["id"],
            "calendar_name": chosen["name"],
            "added": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        store.save()
        self.log("calendar", f"connected Outlook calendar for user {core.current_user.get() or '(global)'}")
        self._forget_remote()
        return self._panel_view()

    async def _panel_choose_calendar(self, calendar_id: str) -> dict:
        key, account = self._panel_entry()
        if not account:
            raise CalendarError("No calendar is connected.")
        chosen = next((c for c in account.get("calendars", []) if (c.get("id") or c.get("url")) == calendar_id), None)
        if chosen is None:
            raise CalendarError(f"That calendar isn't in this {provider_name(key)} account.")
        if key == OUTLOOK:
            account["calendar_id"] = chosen["id"]
        else:
            account["calendar_url"] = chosen["url"]
        account["calendar_name"] = chosen["name"]
        self._account_store.save()
        return self._panel_view()

    async def _panel_test(self) -> dict:
        """reaches the calendar again and refreshes the list of calendars"""
        key, account = self._panel_entry()
        if not account:
            raise CalendarError("No calendar is connected.")
        if key == OUTLOOK:
            calendars = await self._outlook_calendars(account["account"])
            chosen = next((c for c in calendars if c["id"] == account.get("calendar_id")), None)
        else:
            calendars = await asyncio.to_thread(self._client(account).calendars)
            chosen = next((c for c in calendars if c["url"] == account.get("calendar_url")), None)
        account["calendars"] = calendars
        if chosen is not None:
            account["calendar_name"] = chosen["name"]
        self._account_store.save()
        # the calendars read for the Calendar tab may have changed
        self._forget_remote()
        if chosen is None:
            raise CalendarError(f"The calendar \"{account.get('calendar_name')}\" isn't in this "
                                f"{provider_name(key)} account any more. Pick another one.")
        return self._panel_view()

    async def _panel_disconnect(self) -> dict:
        """forgets the connected calendar (an iCloud password; an Outlook account stays in Email)"""
        store = self._account_store
        changed = False
        for key in (OUTLOOK, "icloud"):
            if key in store:
                del store[key]
                changed = True
        if changed:
            store.save()
            self._forget_remote()
        return self._panel_view()

    # ------------------
    # webui sidebar panel (upstream's modules/calendar/webui/, /api/ext/calendar/<path>):
    # upstream's route names and fields, written against this fork's calendar. events are
    # the logged-in user's; new events go to the connected iCloud/Outlook calendar
    # (add_reminder) when there is one, else they're local events whose reminder arrives
    # in its own Check-ins chat; edits go through _edit_event (moves the reminder job,
    # changes the remote copy). upstream's "notify via" channels are not offered: a WebUI
    # user's reminders always come to the WebUI
    # ------------------
    def _ui_event(self, event: dict, owner) -> dict:
        remote = event.get("remote")
        job_id = event.get("reminder_job")
        reminding = bool(event.get("notify") and not remote and job_id
                         and self.manager.scheduler.get(owner, job_id))
        return {
            "id": event["id"],
            "title": event.get("title", ""),
            "date": event["date"],
            "all_day": bool(event.get("all_day")),
            "notify": reminding,
            "provider": provider_name(remote.get("provider")) if remote else None,
            # fork: the fields of an event read from the connected calendar (_calendar_events)
            "end": None,
            "location": "",
            "calendar": remote.get("calendar") if remote else None,
            "editable": True,
        }

    def _ui_now(self, owner) -> datetime.datetime:
        """now on the owner's wall clock (event dates are naive local times)"""
        return core.scheduler.utcnow().astimezone(core.scheduler.user_timezone(owner)).replace(tzinfo=None)

    def _ui_day_and_time(self, body: dict):
        """-> (date, time or None) from the panel's form. raises CalendarError"""
        date = str(body.get("date") or "").strip()
        if not date:
            raise CalendarError("a date is required")
        # _reminder_when checks the formats; `now` only matters without a date
        return self._reminder_when(date, str(body.get("time") or ""), self._ui_now(core.current_user.get()))

    @webui.route("upcoming")
    async def _route_upcoming(self, body=None, query=None):
        """the user's events from the start of today (their timezone) through `days` days ahead:
        fork: their connected iCloud/Outlook calendar's, read live (`fresh=1` skips the copy kept
        for a couple of minutes), and the local ones. -> {events, errors}: errors say which
        calendar couldn't be read, so the tab doesn't look empty without saying why. `day` is the
        day an event is listed under (today for one that began earlier and is still going)"""
        owner = core.current_user.get()
        query = query if isinstance(query, dict) else {}
        try:
            days = max(1, min(int(query.get("days", 14) or 14), 366))
        except (TypeError, ValueError):
            days = 14
        fresh = str(query.get("fresh") or "").strip().lower() in ("1", "true", "yes")
        start = self._ui_now(owner).replace(hour=0, minute=0, second=0, microsecond=0)
        # whole days, so the copy of the calendar kept for a while is the same range all day
        end = start + datetime.timedelta(days=days + 1)
        events, errors = await self._calendar_events(start, end, fresh=fresh)
        today = start.date().isoformat()
        for event in events:
            event["day"] = max(event["date"][:10], today)
        return {"events": events, "errors": errors}

    @webui.route("create", method="POST")
    async def _route_create(self, body=None, query=None):
        body = body or {}
        title = str(body.get("title") or "").strip()
        if not title:
            return self.result("a title is required", success=False)
        try:
            day, at = self._ui_day_and_time(body)
        except CalendarError as e:
            return self.result(str(e), success=False)

        if self._connected():
            # as the AI does: into their own calendar, which alerts them
            return await self.add_reminder(title, day.isoformat(), f"{at:%H:%M}" if at else "")
        outlook = self._outlook_entry()
        if outlook:
            return self.result(f"Your Outlook calendar can't take events right now: {self._outlook_problem(outlook)}",
                               success=False)
        if at is None:
            return self.result("a time is required (connect a calendar for all-day reminders)", success=False)
        event = self._new_event(title, datetime.datetime.combine(day, at), bool(body.get("notify", True)), None,
                                chat_id=None)
        return self._ui_event(event, core.current_user.get())

    @webui.route("update", method="POST")
    async def _route_update(self, body=None, query=None):
        body = body or {}
        event_id = str(body.get("id") or "")
        index = await self._get_event_by_id(event_id)
        if index < 0:
            return self.result("that event doesn't exist any more", success=False)
        event = self.events[index]
        try:
            day, at = self._ui_day_and_time(body)
        except CalendarError as e:
            return self.result(str(e), success=False)

        remote = event.get("remote")
        if at is None and not (remote and event.get("all_day")):
            return self.result("a time is required", success=False)
        # an all-day reminder in their calendar stays all-day while no time is given
        hour, minute = (at.hour, at.minute) if at else (None, None)
        should_notify = None if remote or "notify" not in body else bool(body.get("notify"))
        result = await self._edit_event(event_id, str(body.get("title") or "").strip() or None,
                                        day.year, day.month, day.day, hour, minute, should_notify, None,
                                        reminder_chat=None)
        if result.get("status") == "error":
            return result
        return self._ui_event(self.events[await self._get_event_by_id(event_id)], core.current_user.get())

    @webui.route("delete", method="POST")
    async def _route_delete(self, body=None, query=None):
        event_id = str((body or {}).get("id") or "")
        if not event_id:
            return self.result("no event id given", success=False)
        return await self.delete_event(event_id)

    # fork: the connected calendar (what Settings > Calendar did). the password goes in,
    # never back out (_panel_view)
    @webui.route("account")
    async def _route_account(self, body=None, query=None):
        return self._panel_view()

    @webui.route("account/icloud", method="POST")
    async def _route_account_icloud(self, body=None, query=None):
        body = body or {}
        return await self._panel_connect(str(body.get("username") or ""), str(body.get("password") or ""))

    @webui.route("account/outlook", method="POST")
    async def _route_account_outlook(self, body=None, query=None):
        return await self._panel_connect_outlook(str((body or {}).get("account_id") or ""))

    @webui.route("account/calendar", method="POST")
    async def _route_account_calendar(self, body=None, query=None):
        return await self._panel_choose_calendar(str((body or {}).get("id") or ""))

    @webui.route("account/test", method="POST")
    async def _route_account_test(self, body=None, query=None):
        return await self._panel_test()

    @webui.route("account/disconnect", method="POST")
    async def _route_account_disconnect(self, body=None, query=None):
        return await self._panel_disconnect()
