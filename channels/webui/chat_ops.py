"""
functions/operations that affect chats

Copied from upstream channels/webui/chat_ops.py at c1f5a135; this fork's
reserved-category check is marked "fork:".

fork: upstream's op_chat_switch, op_chat_delete and op_chat_rename are left out.
they act on the global context and tell every user's clients; the routes here
work on the requesting user's context instead (routes/chats.py).
"""

import core


async def op_chat_new(uctx, ws_mgr, username, category="general", title=None, tags=None):
    """creates a chat in the caller's context and tells only their clients."""
    kwargs = {"category": category}
    if title:
        kwargs["title"] = title

    new_id = await uctx.chat.new(**kwargs)

    if tags:
        await uctx.chat.set("tags", list(tags))
        uctx.chat.data.save()

    if username and ws_mgr is not None:
        await ws_mgr.broadcast({"type": "chat_switched", "id": new_id}, username=username)

    return new_id


def validate_category_format(name):
    name = (name or "").strip()

    if not name:
        return "category name cannot be empty", None
    if ":" in name:
        return "':' is reserved for subcategories", None

    return None, name


def validate_category_name(name, chat_store):
    """for explicitly creating a new category"""
    error, name = validate_category_format(name)
    if error:
        return error, None

    existing = [
        (chat.get("category") or "general")
        for chat in chat_store.data
    ]
    if name in existing:
        return f"'{name}' already exists", None

    return None, name


def category_allowed(category, metadata=None):
    """fork: built-in categories only take their own kind of chat, and their
    names (any capitalisation) can't be used for the user's own.
    js/stores/chat.js BUILT_IN_CATEGORIES has the same rules"""
    metadata = metadata if isinstance(metadata, dict) else {}
    kinds = {
        "general": True,
        core.scheduler.CHECKINS_CATEGORY: bool(metadata.get("scheduled_job") or metadata.get("checkins_welcome")),
        core.chat.MEETINGS_CATEGORY: bool(metadata.get("meeting_room")),
    }
    for name, fits in kinds.items():
        if category.casefold() == name.casefold():
            return category == name and fits
    return True
