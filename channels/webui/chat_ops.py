"""
functions/operations that affect chats

Copied from upstream channels/webui/chat_ops.py at c1f5a135; this fork's
reserved-category check is marked "fork:".
"""

import core


async def op_chat_switch(channel, chat_id):
    """loads a chat, cancels any stream, notifies all clients"""
    ws_mgr = channel.websocket_manager
    if ws_mgr.active_stream_task and not ws_mgr.active_stream_task.done():
        ws_mgr.active_stream_task.cancel()

    try:
        success = await channel.context.chat.load(chat_id)
    except Exception:
        return False

    if success:
        ws_mgr.active_chat_id = chat_id
        await ws_mgr.broadcast({"type": "chat_switched", "id": chat_id})

    return True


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


async def op_chat_delete(channel, chat_id):
    """deletes a chat and points all clients at whatever is loaded now"""
    await channel.context.chat.delete(chat_id)
    await channel.websocket_manager.broadcast({
        "type": "chat_switched",
        "id": channel.context.chat.get("id"),
    })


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


async def op_chat_rename(channel, title, chat_id=None):
    """renames a chat (current chat when no id given), saves, notifies"""
    chat_store = channel.context.chat

    if chat_id:
        index = chat_store._find_index(chat_id)
        if index is None:
            return False
        await chat_store.set("title", title, index=index)
        tags = chat_store.data[index].get("tags") or []
    else:
        await chat_store.set("title", title)
        tags = chat_store.get("tags") or []

    chat_store.data.save()

    await channel.websocket_manager.broadcast({
        "type": "chat_metadata_updated",
        "title": title,
        "tags": tags,
    })
    return True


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
