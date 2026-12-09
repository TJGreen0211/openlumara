"""Chat list, search highlighting and day-grouping helpers.

Copied from upstream channels/webui/chat_listing.py at c1f5a135; the fork's
turn-paging helpers moved from channel.py are marked "fork:".
"""

import calendar
import datetime
import html as html_lib
import re

import core

CHAT_LIST_FIELDS = (
    "id", "title", "category", "tags", "created", "updated",
    "messages_found", "message_snippets",
)


def project_chat(chat, extra_fields=()):
    projected = {key: chat.get(key) for key in CHAT_LIST_FIELDS if key in chat}
    for key in extra_fields:
        if key in chat:
            projected[key] = chat[key]
    return projected


def highlight_query(text, query):
    """html-escaped text with case-insensitive query matches wrapped in <strong>"""
    if text is None:
        return None
    escaped_text = html_lib.escape(str(text), quote=True)
    if not query:
        return escaped_text

    candidates = ([str(query).strip()] + core.search.normalize_words(query))[:12]
    pattern = "|".join(dict.fromkeys(
        re.escape(html_lib.escape(c, quote=True)) for c in candidates if c
    ))
    if not pattern:
        return escaped_text
    return re.sub(
        f"({pattern})",
        lambda m: '<strong class="search-highlight">' + m.group(1) + "</strong>",
        escaped_text,
        flags=re.IGNORECASE,
    )


def day_label_from_key(key, tz_offset_min=0):
    """human-readable label for a day/week/month group key (see group_key)"""
    if not key:
        return "Undated"
    if key.startswith("last-week"):
        return "Last Week"

    parts = key.split("-")
    try:
        year = int(parts[0])
        month = int(parts[1])
        day = int(parts[2]) if len(parts) > 2 else 1
        date = datetime.date(year, month, day)
    except (ValueError, IndexError):
        return "Undated"

    # month group keys are 'YYYY-MM': always show the year, month groups
    # can span years and 'September' alone gets ambiguous
    if len(parts) == 2:
        return f"{calendar.month_name[month]} {year}"

    today = (datetime.datetime.utcnow() - datetime.timedelta(minutes=tz_offset_min)).date()
    diff_days = (today - date).days

    if diff_days == 0:
        return "Today"
    if diff_days == 1:
        return "Yesterday"
    if 1 < diff_days < 7:
        return date.strftime("%A")
    if date.year == today.year:
        return f"{calendar.month_name[month]} {day}"
    return f"{calendar.month_name[month]} {day}, {year}"


def chats_for_category(channel, category, tags=None):
    """get all chats in a category"""
    all_chats = channel.context.chat.get_all()
    if category:
        all_chats = [c for c in all_chats if c.get("category") == category]

    if tags:
        all_chats = [
            c for c in all_chats
            if all(t in (c.get("tags") or []) for t in tags)
        ]

    return all_chats


def local_day(updated_str, tz_offset_min):
    # naive UTC isoformat -> local date string 'YYYY-MM-DD'
    if not updated_str:
        return ""

    try:
        dt = datetime.datetime.fromisoformat(updated_str)
    except ValueError:
        return ""

    if dt.tzinfo is not None:
        dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)

    dt = dt - datetime.timedelta(minutes=tz_offset_min)
    return dt.date().isoformat()


def local_today(tz_offset_min):
    return (datetime.datetime.utcnow() - datetime.timedelta(minutes=tz_offset_min)).date()


# sidebar grouping tiers:
# - this week (Mon..today): one group per day ('YYYY-MM-DD')
# - last week (Mon..Sun):   one group, key 'last-week-<monday>'
# - older:                  one group per month ('YYYY-MM')
def group_key(updated_str, tz_offset_min):
    day = local_day(updated_str, tz_offset_min)
    if not day:
        return ""

    today = local_today(tz_offset_min)
    this_monday = today - datetime.timedelta(days=today.weekday())
    last_monday = this_monday - datetime.timedelta(days=7)

    if day >= this_monday.isoformat():
        return day
    if day >= last_monday.isoformat():
        return f"last-week-{last_monday.isoformat()}"
    return day[:7]


# fork: paged turn history helpers used by /api/chat/load and /api/chat/{id}/turns.
def _current_chat_id(uctx):
    # chat.get() raises when no chat is loaded yet
    try:
        index = uctx.chat._current
        return uctx.chat.data[index].get("id") if index is not None else None
    except Exception:
        return None


def _page_turns(turns, request):
    params = request.query_params
    try:
        if params.get("from") is not None:
            start = int(params["from"])
            sliced = [turn for turn in turns if turn.get("first_message_index", 0) >= start]
        elif params.get("tail") is not None:
            sliced = turns[-max(1, int(params["tail"])):]
        else:
            sliced = turns
    except ValueError:
        sliced = turns
    return sliced, len(turns) - len(sliced)


async def _with_turns(channel, chat, uctx, chat_id, request):
    """adds a chat's grouped history (paged, see _page_turns) to its payload"""
    history = await uctx.chat.get_messages(chat_id)
    turns = await channel.group_messages(history) if history is not None else []
    chat["turn_history"], chat["turn_offset"] = _page_turns(turns, request)

    # the context ring shows what the compression check reads: the API's last
    # measurement plus the messages added since (the stored count leaves those out)
    measure = getattr(uctx, "measured_tokens", None)
    if history is not None and measure is not None:
        try:
            measured = await measure(chat, await history.get())
        except Exception:
            measured = None
        if measured is not None:
            chat["token_usage"] = measured
    return chat
