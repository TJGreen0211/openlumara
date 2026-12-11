"""Chat API routes: loading, listing, grouping, search, mutations, input history.

The upstream structure from c1f5a135 is used for the listing/category routes;
the fork's per-user, paged and meeting-room handlers are marked "fork:".
"""


import fastapi
import core

import channels.webui.chat_listing as listing
import channels.webui.chat_ops as chat_ops
import channels.webui.security as security
import channels.webui.utils as utils


TURN_PAGE_SIZE = 25
TURN_PAGE_MAX = 200


async def _get_uctx(channel, request):
    """fork: resolve the request's per-user context, as create_fastapi does."""
    username = request.session.get("username")
    if username:
        core.current_user.set(username)
        return await channel._get_user_context(username), username
    return channel.context, None


def _page_limit(request, default=TURN_PAGE_SIZE):
    try:
        limit = int(request.query_params.get("limit", default))
    except (TypeError, ValueError):
        limit = default

    return max(1, min(limit, TURN_PAGE_MAX))


def _reserved_name(name):
    """fork: reserved category names cannot be created or deleted by hand."""
    lowered = (name or "").casefold()
    return lowered in {
        core.scheduler.CHECKINS_CATEGORY.casefold(),
        core.chat.MEETINGS_CATEGORY.casefold(),
    }


def _csrf_ok(channel, request):
    """fork: the unread-dot and pin mutations are protected when login is enabled."""
    return (not channel.config.get("require_login", False)
            or security.verify_csrf(channel, request))


async def _search_chats(uctx, data):
    """fork: the fork's Chat.search takes no search_in_content keyword."""
    query = str(data.get("query") or "").strip()
    if not query:
        return []

    results = await uctx.chat.search(query)
    category = data.get("category")
    if category and category != "general":
        results = [r for r in results if r.get("category") == category]
    elif category == "general":
        results = [r for r in results
                   if not r.get("category") or r.get("category") == "general"]

    tags = data.get("tags") or []
    if tags:
        results = [r for r in results if all(t in (r.get("tags") or []) for t in tags)]

    if (data.get("sort") or "updated") != "relevance":
        results.sort(key=lambda r: r.get("updated") or "", reverse=True)

    return results


async def _get_prompt(uctx):
    try:
        sysprompt = await uctx.get(system_prompt=True, end_prompt=False, history=False)
    except Exception as e:
        return utils.api_result(str(e), success=False)

    if isinstance(sysprompt, core.api.APIError):
        return utils.api_result(str(sysprompt), success=False)

    # fork: --pure with every prompt module off gives an empty list, not a failure
    if not sysprompt:
        return utils.api_result("")
    return utils.api_result(sysprompt[-1].get("content"))


async def _announce(channel, username, request, message):
    """fork: tell the user's other tabs and devices about a chat change, as upstream's
    chat ops do for every client. origin lets the tab that made it skip the echo."""
    origin = request.headers.get("x-client-id")
    if origin:
        message = {**message, "origin": origin}
    await channel.websocket_manager.broadcast(message, username=username)


async def _set_category(uctx, chat_id, data, announce=None):
    """fork: shared by /api/chat/category/* and the upstream set-category alias."""
    try:
        # an empty name is refused, as upstream does, rather than meaning General
        category = str(data.get("category") or "").strip()
        if not category:
            return utils.api_result("Category cannot be empty", success=False)
        index = uctx.chat._find_index(chat_id)
        if index is None:
            return utils.api_result("Chat not found", success=False)

        metadata = uctx.chat.get("metadata", index=index)
        if not chat_ops.category_allowed(category, metadata):
            return utils.api_result(f"That chat can't go in {category}", success=False)

        entry = uctx.chat.data[index]
        if _is_pinned(entry) and entry.get("category") != category:
            # fork: its position was within the old category's pins; put it last
            # among the new one's instead of at a place that may be taken
            positions = [c["pinned"] for c in uctx.chat.data if _is_pinned(c)]
            uctx.chat.set_pinned(max(positions) + 1, index=index)
        await uctx.chat.set("category", category, index=index)
        if announce:
            await announce({"type": "chat_metadata_updated", "id": chat_id, "category": category})
        return utils.api_result(success=True)
    except Exception as e:
        return utils.api_result(str(e), success=False)


def _is_pinned(chat):
    """fork: a pinned chat has a `pinned` position; unpinned chats have none."""
    return chat.get("pinned") is not None


def _pinned_order(chats):
    """fork: pinned chats in their section's order (position, then newest first)."""
    pinned = sorted((c for c in chats if _is_pinned(c)),
                    key=lambda c: c.get("updated") or "", reverse=True)
    return sorted(pinned, key=lambda c: c["pinned"])


def _exclude_pinned(request):
    """fork: the Chats panel lists pinned chats in their own section, so its pages
    leave them out (the Check-ins and Meetings panels still ask for every chat)."""
    return request.query_params.get("exclude_pinned") in ("1", "true")


async def _mark_seen(channel, uctx, username, chat_id, request):
    """fork: clear a scheduled result's unread dot and tell other tabs."""
    if not _csrf_ok(channel, request):
        return utils.api_result("CSRF token missing or invalid", success=False)

    index = uctx.chat._find_index(chat_id)
    if index is None:
        return utils.api_result("Chat not found", success=False)

    if (uctx.chat.data[index].get("metadata") or {}).get("unread"):
        uctx.chat.update_metadata("unread", False, index=index)
        await channel.websocket_manager.broadcast(
            {"type": "chat_metadata_updated", "id": chat_id, "unread": False},
            username=username)
    return utils.api_result(success=True)


def register(app, channel):
    # ------------------
    # API routes (/api)
    # ------------------

    # --- chats
    # -- GET
    @app.get("/api/chat/load/{chat_id}")
    async def chat_load(chat_id: str, request: fastapi.Request):
        """Loads a specific chat by its id, with its newest turns."""
        uctx, username = await _get_uctx(channel, request)
        try:
            success = await uctx.chat.load(chat_id)
        except Exception as e:
            return utils.api_result(f"error while loading chat: {core.detail_error(e)}",
                                    success=False)

        if not success:
            index = uctx.chat._find_index(chat_id)
            chat = dict(uctx.chat.data[index]) if index is not None else {}
            return utils.api_result(await listing._with_turns(
                channel, chat, uctx, chat_id, request), success=True)

        # fork: origin lets the requesting tab ignore its own switch echo
        await channel.websocket_manager.broadcast({
            "type": "chat_switched",
            "id": chat_id,
            "origin": request.headers.get("x-client-id"),
        }, username=username)

        # fork: a background run still owns Chat.current until it finishes,
        # so build the response from the target index instead
        index = uctx.chat._find_index(chat_id)
        if index is not None and (uctx.chat.data[index].get("metadata") or {}).get("unread"):
            uctx.chat.update_metadata("unread", False, index=index)
            await channel.websocket_manager.broadcast(
                {"type": "chat_metadata_updated", "id": chat_id, "unread": False},
                username=username)
        chat = dict(uctx.chat.data[index]) if index is not None else {}
        return utils.api_result(await listing._with_turns(
            channel, chat, uctx, chat_id, request), success=True)

    @app.get("/api/chat/current")
    async def chat_get_current(request: fastapi.Request):
        """Gives you the currently loaded chat's data, paged by tail/from."""
        uctx, _ = await _get_uctx(channel, request)
        chat_id = listing._current_chat_id(uctx)
        if chat_id is None:
            await uctx.chat.new()
            chat_id = listing._current_chat_id(uctx)

        chat = dict(uctx.chat.data[uctx.chat._current])
        return utils.api_result(await listing._with_turns(
            channel, chat, uctx, chat_id, request))

    @app.get("/api/chat/turns")
    async def chat_turns(request: fastapi.Request):
        """One page of the current chat's turns, newest last."""
        uctx, _ = await _get_uctx(channel, request)
        chat_id = listing._current_chat_id(uctx)
        history = await uctx.chat.get_messages(chat_id) if chat_id else None
        turns = await channel.group_messages(history) if history is not None else []
        total = len(turns)

        before = request.query_params.get("before")
        if before is not None:
            try:
                end = max(0, min(int(before), total))
            except ValueError:
                end = total
            start = max(0, end - _page_limit(request))
            page = turns[start:end]
        else:
            page, start = listing._page_turns(turns, request)

        return utils.api_result({
            "turns": page,
            "turn_history": page,
            "start": start,
            "total": total,
            "turn_offset": start,
            "has_more": start > 0,
        }, success=True)

    @app.get("/api/stream/state")
    async def stream_state_get():
        """Returns the current stream state as tracked by the backend."""
        # fork: the fork's manager may not expose the upstream attribute
        state = getattr(channel.websocket_manager, "stream_state", None)
        if state is None:
            state = getattr(channel, "stream_state", None)
        return utils.api_result({"state": state})

    @app.get("/api/chat/export")
    async def chat_export(request: fastapi.Request):
        """Gives you the current chat history as a human-readable string."""
        uctx, _ = await _get_uctx(channel, request)
        return utils.api_result(await uctx.chat.export())

    @app.get("/api/chat/export/{chat_id}")
    async def chat_export_by_id(chat_id: str, request: fastapi.Request):
        """Exports one chat by id, independent of the current chat."""
        uctx, _ = await _get_uctx(channel, request)
        try:
            return utils.api_result(await uctx.chat.export(chat_id))
        except Exception as e:
            return utils.api_result(core.detail_error(e), success=False)

    @app.get("/api/chats")
    async def get_chats(request: fastapi.Request):
        """Returns a list of all chats, with pagination."""
        uctx, _ = await _get_uctx(channel, request)
        offset = int(request.query_params.get("offset", 0))
        limit = int(request.query_params.get("limit", 50))
        category = request.query_params.get("category", None)

        all_chats = uctx.chat.get_all()
        if category:
            all_chats = [c for c in all_chats if c.get("category") == category]
        result = {}
        if _exclude_pinned(request):
            # fork: the sidebar's fallback when the summary fails: the pinned chats
            # left out of the pages come whole, as the summary sends them
            result["pinned"] = _pinned_order(all_chats)
            all_chats = [c for c in all_chats if not _is_pinned(c)]

        paginated = all_chats[offset:offset + limit]
        has_more = offset + limit < len(all_chats)
        return utils.api_result({"messages": paginated, "has_more": has_more, **result}, success=True)

    @app.get("/api/chats/summary")
    async def get_chats_summary(request: fastapi.Request):
        """One request for the sidebar: first chat page plus its category metadata.

        The separate categories/counts/unread endpoints each sorted the whole
        index again, and page load fetched the first page twice when the open
        chat was in a non-default category.
        """
        uctx, _ = await _get_uctx(channel, request)
        offset = int(request.query_params.get("offset", 0))
        limit = int(request.query_params.get("limit", 50))
        category = request.query_params.get("category", None)

        all_chats = uctx.chat.get_all()
        counts, unread = {}, {}
        for chat in all_chats:
            key = chat.get("category")
            counts[key] = counts.get(key, 0) + 1
            if (chat.get("metadata") or {}).get("unread"):
                unread[key] = unread.get(key, 0) + 1

        visible = [c for c in all_chats if not category or c.get("category") == category]
        # fork: the category's pinned chats come whole and in order, wherever their
        # last update would put them in the pages
        pinned = _pinned_order(visible)
        if _exclude_pinned(request):
            visible = [c for c in visible if not _is_pinned(c)]
        paginated = visible[offset:offset + limit]
        fields = ("metadata", "token_usage", "pinned")
        return utils.api_result({
            "messages": [listing.project_chat(c, extra_fields=fields) for c in paginated],
            "pinned": [listing.project_chat(c, extra_fields=fields) for c in pinned],
            "has_more": offset + limit < len(visible),
            "categories": uctx.chat.get_categories(),
            "category_counts": counts,
            "unread_counts": unread,
        }, success=True)

    @app.get("/api/chats/days")
    async def get_chat_days(request: fastapi.Request):
        """Returns the day/week/month groups that have chats, newest first."""
        uctx, _ = await _get_uctx(channel, request)
        category = request.query_params.get("category", None)
        tz_offset = int(request.query_params.get("tz_offset", 0))
        tags = request.query_params.getlist("tags")

        counts, newest = {}, {}
        for chat in listing.chats_for_category(channel, category, tags):
            updated = chat.get("updated", "")
            key = listing.group_key(updated, tz_offset)
            day = listing.local_day(updated, tz_offset)
            counts[key] = counts.get(key, 0) + 1
            if day > newest.get(key, ""):
                newest[key] = day

        groups = [
            {"key": key, "count": count,
             "label": listing.day_label_from_key(key, tz_offset)}
            for key, count in counts.items()
        ]
        groups.sort(key=lambda entry: newest.get(entry["key"], ""), reverse=True)
        return utils.api_result(groups, success=True)

    @app.get("/api/chats/day")
    async def get_chats_for_day(request: fastapi.Request):
        """Returns the chats of one day/month group, newest first, paginated."""
        uctx, _ = await _get_uctx(channel, request)
        day = request.query_params.get("day", "")
        offset = int(request.query_params.get("offset", 0))
        limit = int(request.query_params.get("limit", 50))
        category = request.query_params.get("category", None)
        tz_offset = int(request.query_params.get("tz_offset", 0))
        tags = request.query_params.getlist("tags")

        day_chats = [
            c for c in listing.chats_for_category(channel, category, tags)
            if listing.group_key(c.get("updated", ""), tz_offset) == day
        ]
        paginated = day_chats[offset:offset + limit]
        return utils.api_result({
            "messages": [listing.project_chat(c) for c in paginated],
            "has_more": offset + limit < len(day_chats),
            "count": len(day_chats),
        }, success=True)

    @app.get("/api/chats/categories")
    async def get_chat_categories(request: fastapi.Request):
        """Returns a list of all existing chat categories."""
        uctx, _ = await _get_uctx(channel, request)
        return utils.api_result(uctx.chat.get_categories(), True)

    @app.get("/api/chats/categories/count")
    async def get_chat_category_counts(request: fastapi.Request):
        """Returns how many chats are in each category."""
        uctx, _ = await _get_uctx(channel, request)
        counts = {}
        for chat in uctx.chat.get_all():
            category = chat.get("category") or "general"
            counts[category] = counts.get(category, 0) + 1
        return utils.api_result(counts, True)

    @app.get("/api/chats/category_counts")
    async def get_chat_category_counts_fork(request: fastapi.Request):
        """fork: the current UI's spelling of the category count endpoint."""
        uctx, _ = await _get_uctx(channel, request)
        counts = {}
        for chat in uctx.chat.get_all():
            category = chat.get("category")
            counts[category] = counts.get(category, 0) + 1
        return utils.api_result(counts, True)

    @app.get("/api/chats/tags")
    async def get_chat_tags(request: fastapi.Request):
        """Returns the sorted list of tags used by chats in a category."""
        uctx, _ = await _get_uctx(channel, request)
        category = request.query_params.get("category", None)
        tags = set()
        for chat in listing.chats_for_category(channel, category):
            for tag in (chat.get("tags") or []):
                if tag:
                    tags.add(tag)
        return utils.api_result(sorted(tags), success=True)

    @app.get("/api/chats/search")
    async def search_chats_get(request: fastapi.Request):
        """GET alias of the chat search endpoint for upstream clients."""
        uctx, _ = await _get_uctx(channel, request)
        params = request.query_params
        data = {
            "query": params.get("query", ""),
            "search_in_content": params.get("search_in_content", "true").lower() != "false",
            "category": params.get("category"),
            "sort": params.get("sort"),
            "tags": params.getlist("tags"),
        }
        return utils.api_result(await _search_chats(uctx, data))

    @app.get("/api/chat/prompt")
    async def get_prompt(request: fastapi.Request):
        """Returns the system prompt that would be used for a new turn."""
        uctx, _ = await _get_uctx(channel, request)
        return await _get_prompt(uctx)

    # ----------------------------
    # Memories: the new-chat greeting's name. Listing and editing memories is the memory
    # module's sidebar panel (/api/ext/memory/, modules/memory/webui/)
    # always the logged-in user's own memories (the middleware sets current_user)
    # ----------------------------
    def _memory_guard(request):
        """returns (memory module, error_response)"""
        memory = channel.manager.modules.get("memory")
        if not memory:
            return None, utils.api_result("memory module not available", success=False)
        if (request.method != "GET" and channel.config.get("require_login", False)
                and not security.verify_csrf(channel, request)):
            return None, utils.api_result("CSRF token missing or invalid", success=False)
        return memory, None

    async def _memory_call(request, fn, *args, **kwargs):
        memory, error = _memory_guard(request)
        if error:
            return error
        try:
            return utils.api_result(await getattr(memory, fn)(*args, **kwargs))
        except Exception as e:
            return utils.api_result(str(e), success=False)

    @app.get("/api/greeting-name")
    async def greeting_name(request: fastapi.Request):
        """Best name to use in the new-chat greeting, from the user's memories"""
        return await _memory_call(request, "_panel_greeting_name")

    # fork: upstream's /api/input_history routes are left out. upstream keeps one
    # global list, which would share each user's typed messages with every user, and
    # this WebUI doesn't call them. a per-user version would use user_storage().

    @app.get("/api/chat/seen/{chat_id}")
    async def chat_seen_get(chat_id: str, request: fastapi.Request):
        """fork: GET alias for clearing a chat's unread dot."""
        uctx, username = await _get_uctx(channel, request)
        return await _mark_seen(channel, uctx, username, chat_id, request)

    @app.get("/api/chats/unread_counts")
    async def chat_unread_counts(request: fastapi.Request):
        """How many unread chats each category has."""
        uctx, _ = await _get_uctx(channel, request)
        counts = {}
        for chat in uctx.chat.get_all():
            if (chat.get("metadata") or {}).get("unread"):
                category = chat.get("category")
                counts[category] = counts.get(category, 0) + 1
        return utils.api_result(counts)

    # -- POST
    @app.post("/api/chats/search")
    async def search_chats(request: fastapi.Request):
        """Searches across all chats for messages matching a query."""
        uctx, _ = await _get_uctx(channel, request)
        data = await request.json()
        return utils.api_result(await _search_chats(uctx, data))

    @app.post("/api/chat/prompt")
    async def post_prompt(request: fastapi.Request):
        """POST alias of the prompt endpoint for upstream clients."""
        uctx, _ = await _get_uctx(channel, request)
        return await _get_prompt(uctx)

    @app.post("/api/chats/categories/create")
    async def create_chat_category(request: fastapi.Request):
        """Validates a category name and creates a new chat inside it."""
        uctx, username = await _get_uctx(channel, request)
        data = await request.json()
        name = str(data.get("name") or "").strip()
        # fork: no other capitalisation of General, Check-ins or Meetings either
        if _reserved_name(name) or (name and not chat_ops.category_allowed(name)):
            return utils.api_result(f"'{name}' is a built-in category", success=False)

        error, name = chat_ops.validate_category_name(name, uctx.chat)
        if error:
            return utils.api_result(error, success=False)

        new_id = await chat_ops.op_chat_new(uctx, channel.websocket_manager, username, category=name)
        return utils.api_result({"id": new_id}, True)

    @app.post("/api/chats/categories/delete")
    @app.delete("/api/chats/categories/delete")
    async def delete_chat_category(request: fastapi.Request):
        """Moves every chat in the given category to general."""
        uctx, _ = await _get_uctx(channel, request)
        data = await request.json()
        name = str(data.get("name") or "").strip()
        if not name or name == "general" or _reserved_name(name):
            return utils.api_result("That category cannot be deleted", False)

        moved = 0
        for chat in uctx.chat.data:
            if chat.get("category") == name:
                chat["category"] = "general"
                moved += 1
        if moved:
            uctx.chat.data.save()
        return utils.api_result({"moved": moved}, True)

    @app.post("/api/chat/new")
    async def chat_new(request: fastapi.Request):
        """Creates a new chat, optionally with category, title and metadata."""
        uctx, username = await _get_uctx(channel, request)
        category = "general"
        title = None
        metadata = None
        try:
            body = await request.json()
            if body:
                category = body.get("category", "general")
                title = body.get("title")
                metadata = body.get("metadata")
        except Exception:
            pass

        if not isinstance(category, str) or not category.strip():
            category = "general"
        if not chat_ops.category_allowed(category, metadata):
            return utils.api_result(
                f"{category} is a built-in category for its own kind of chat", success=False)

        kwargs = {"category": category}
        if title:
            kwargs["title"] = title
        if isinstance(metadata, dict):
            kwargs["metadata"] = metadata

        new_id = await uctx.chat.new(**kwargs)
        # fork: the new chat is the user's current one now: their other tabs and
        # devices follow it, as upstream's op_chat_new tells every client
        await _announce(channel, username, request, {"type": "chat_switched", "id": new_id})
        return utils.api_result(new_id)

    @app.post("/api/chat/rename/{chat_id}")
    async def chat_rename(chat_id: str, request: fastapi.Request):
        """Renames a chat by its ID."""
        uctx, username = await _get_uctx(channel, request)
        try:
            data = await request.json()
            new_title = data.get("title", "").strip()
            if not new_title:
                return utils.api_result("Title cannot be empty", success=False)

            index = uctx.chat._find_index(chat_id)
            if index is None:
                return utils.api_result("Chat not found", success=False)

            await uctx.chat.set("title", new_title, index=index)
            await _announce(channel, username, request,
                            {"type": "chat_metadata_updated", "id": chat_id, "title": new_title})
            return utils.api_result(success=True)
        except Exception as e:
            return utils.api_result(str(e), success=False)

    @app.post("/api/chat/delete/{chat_id}")
    async def chat_delete(chat_id: str, request: fastapi.Request):
        """Deletes a chat by its ID."""
        uctx, username = await _get_uctx(channel, request)
        # fork: drop the pending hook before cancelling a draining worker
        channel.websocket_manager.deferred_switches.pop((username, chat_id), None)
        await channel.websocket_manager.cancel_chat_runs(username, chat_id)
        was_current = listing._current_chat_id(uctx) == chat_id
        if await uctx.chat.delete(chat_id) is False:
            return utils.api_result(success=True)
        await utils.delete_chat_files(channel, chat_id)
        # fork: other tabs and devices drop it from their lists; if it was the open
        # chat they follow the backend to the one it moved to, as upstream's
        # op_chat_delete does
        await _announce(channel, username, request,
                        {"type": "chat_metadata_updated", "id": chat_id, "deleted": True})
        current = listing._current_chat_id(uctx)
        if was_current and current:
            await _announce(channel, username, request, {"type": "chat_switched", "id": current})
        return utils.api_result(success=True)

    @app.post("/api/chat/set-category/{chat_id}")
    async def chat_set_category(chat_id: str, request: fastapi.Request):
        """fork: upstream-style alias of the current category endpoint."""
        uctx, username = await _get_uctx(channel, request)
        return await _set_category(uctx, chat_id, await request.json(),
                                   lambda message: _announce(channel, username, request, message))

    @app.post("/api/chat/category/{chat_id}")
    async def chat_set_category_fork(chat_id: str, request: fastapi.Request):
        """Changes the category of a chat by its ID."""
        uctx, username = await _get_uctx(channel, request)
        return await _set_category(uctx, chat_id, await request.json(),
                                   lambda message: _announce(channel, username, request, message))

    @app.post("/api/chat/pin/{chat_id}")
    async def chat_pin(chat_id: str, request: fastapi.Request):
        """fork: pins a chat to the bottom of its category's Pinned section, or unpins it."""
        uctx, username = await _get_uctx(channel, request)
        if not _csrf_ok(channel, request):
            return utils.api_result("CSRF token missing or invalid", success=False)
        try:
            data = await request.json()
        except Exception:
            data = None
        pinned = data.get("pinned", True) if isinstance(data, dict) else None
        if not isinstance(pinned, bool):
            return utils.api_result("pinned must be true or false", success=False)

        index = uctx.chat._find_index(chat_id)
        if index is None:
            return utils.api_result("Chat not found", success=False)

        if pinned:
            if _is_pinned(uctx.chat.data[index]):
                return utils.api_result(success=True)
            positions = [c["pinned"] for c in uctx.chat.data if _is_pinned(c)]
            uctx.chat.set_pinned(max(positions, default=-1) + 1, index=index)
        else:
            uctx.chat.set_pinned(None, index=index)
        await _announce(channel, username, request,
                        {"type": "chat_metadata_updated", "id": chat_id, "pinned": pinned})
        return utils.api_result(success=True)

    @app.post("/api/chats/pinned/order")
    async def chats_pinned_order(request: fastapi.Request):
        """fork: puts the listed pinned chats in this order. Chats that aren't pinned,
        or aren't the user's, are skipped; pinned chats left out keep their place."""
        uctx, username = await _get_uctx(channel, request)
        if not _csrf_ok(channel, request):
            return utils.api_result("CSRF token missing or invalid", success=False)
        try:
            ids = (await request.json() or {}).get("ids")
        except Exception:
            ids = None
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return utils.api_result("ids must be a list of chat ids", success=False)

        position = 0
        for chat_id in dict.fromkeys(ids):
            index = uctx.chat._find_index(chat_id)
            if index is None or not _is_pinned(uctx.chat.data[index]):
                continue
            uctx.chat.set_pinned(position, index=index)
            position += 1
        await _announce(channel, username, request,
                        {"type": "chat_metadata_updated", "pinned_order": True})
        return utils.api_result(success=True)

    @app.post("/api/chat/seen/{chat_id}")
    async def chat_seen(chat_id: str, request: fastapi.Request):
        """Clears a chat's unread dot (a scheduled result arrived while open)."""
        uctx, username = await _get_uctx(channel, request)
        return await _mark_seen(channel, uctx, username, chat_id, request)

    @app.get("/api/chat/{chat_id}/turns")
    async def chat_older_turns(chat_id: str, request: fastapi.Request,
                               before: int, limit: int = 20):
        """Turns starting before message index `before`, newest of them first."""
        uctx, _ = await _get_uctx(channel, request)
        if uctx.chat._find_index(chat_id) is None:
            return utils.api_result("Chat not found", success=False)

        history = await uctx.chat.get_messages(chat_id)
        turns = await channel.group_messages(history) if history is not None else []
        older = [turn for turn in turns if turn.get("first_message_index", 0) < before]
        page = older[-max(1, min(limit, 200)):]
        return utils.api_result({"turns": page, "turn_offset": len(older) - len(page)},
                                success=True)

    # fork: keep this catch-all after every specific /api/chat/* route
    @app.get("/api/chat/{chat_id}")
    async def chat_read(chat_id: str, request: fastapi.Request):
        """Read a chat's history without changing the backend's viewed chat."""
        uctx, _ = await _get_uctx(channel, request)
        index = uctx.chat._find_index(chat_id)
        if index is None:
            return utils.api_result("Chat not found", success=False)
        chat = dict(uctx.chat.data[index])
        return utils.api_result(await listing._with_turns(
            channel, chat, uctx, chat_id, request), success=True)
