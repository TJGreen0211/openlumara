"""Websocket manager shared by the WebUI's route modules.

Copied from upstream channels/webui/ws_manager.py at c1f5a135, then replaced
with this fork's run queue / per-connection outbox implementation moved from
channels/webui/channel.py.
"""

import asyncio
import uuid

import fastapi

import core
# -------------------
# Websocket Manager
# -------------------


async def execute_command(channel, ws_mgr, text, chat_id, username, sid, run_id, client_id):
    """Run a slash command as its own task, scoped by chat_id."""
    user_token = core.current_user.set(username) if username else None
    exec_token = None
    execution = None
    try:
        uctx = await channel._get_user_context(username) if username else channel.context
        history = await uctx.chat.get_messages(chat_id) if chat_id else uctx.chat.messages
        if history is None:
            history = uctx.chat.messages
        prefix, cmd, args = await channel.commands._extract_cmd(text)
        command = (cmd or "").lower()
        # /new and /chat <n> move the view pointer on purpose; /chat rename and
        # /chat category only mutate metadata and must stay scoped to chat_id
        is_chat_view = command == "chat" and (
            not args or args[0].lower() not in ("rename", "category")
        )
        view_commands = {"new", "load"}
        if is_chat_view:
            view_commands.add("chat")
        if command in ("clear", "compress"):
            await ws_mgr.cancel_chat_runs(username, chat_id)

        await ws_mgr.broadcast({
            "type": "user_message_added",
            "message": {
                "role": "user",
                "content": text,
                "_metadata": {"is_cmd": True, "ghost": channel.commands._check_if_temporary(cmd or "")},
            },
            "run_id": run_id,
            "chat_id": chat_id,
            "is_cmd": True,
        }, username=username)

        execution = core.context.ExecutionContext(
            chat=uctx.chat, channel=channel, username=username, sid=sid,
            run_id=None, chat_id=chat_id, messages=history,
        )
        view_before = None
        if uctx.chat._current is not None:
            view_before = uctx.chat.data[uctx.chat._current].get("id")
        if command not in view_commands:
            exec_token = core.current_execution.set(execution)
            # commands use the same tool set as runs
            channel.tool_loader.reset_for_new_chat()

        # a module's slash command must act on this channel, not whichever
        # other channel happened to be active last
        await channel._set_as_active_channel()

        result = await channel.commands.process_input(
            text, authorized=channel._commands_authorized_for(username)
        )
        await ws_mgr.broadcast({
            "type": "command_result",
            "run_id": run_id,
            "chat_id": chat_id,
            "command": text,
            "reply": str(result),
            "is_cmd": True,
        }, username=username)

        if command in view_commands and uctx.chat._current is not None:
            new_id = uctx.chat.data[uctx.chat._current].get("id")
            if new_id and new_id != view_before:
                await ws_mgr.broadcast({
                    "type": "chat_switched", "id": new_id, "buffer": []
                }, username=username)
    except asyncio.CancelledError:
        # stopped (stop button, typed /stop, logout): the client created a run for
        # this command and waits for a terminal event, or its spinner never clears
        ws_mgr.broadcast_nowait({
            "type": "run_cancelled",
            "reason": "stopped",
            "run_id": run_id,
            "chat_id": chat_id,
        }, username=username)
        raise
    except Exception as e:
        await ws_mgr.broadcast({
            "type": "error",
            "error": core.detail_error(e),
            "run_id": run_id,
            "chat_id": chat_id,
        }, username=username)
    finally:
        if execution is not None:
            execution.active = False
        if exec_token is not None:
            core.current_execution.reset(exec_token)
        if user_token is not None:
            core.current_user.reset(user_token)


def _utf16_len(text):
    # offsets are checked against JS string lengths, which count UTF-16 units
    return len(text.encode("utf-16-le")) // 2


def _same_slot(a, b):
    """whether segment b updates segment a in place (the frontend's grouping rule)"""
    return a.get("type") == b.get("type") and a.get("tool_call_id") == b.get("tool_call_id")


class _TurnSender:
    """coalesces a stream's turn updates before they hit the socket.

    group_stream yields the whole accumulated segment on every token, so
    forwarding each one costs O(n^2) bytes over a reply (megabytes for a long
    answer, which backs up slow mobile connections until the ping timeout
    drops them). instead:
      - updates are sent at most every FLUSH_INTERVAL; a segment change or
        the end of the stream always flushes first, so nothing is lost
      - growing text segments go out as turn_delta appends with the UTF-16
        offset they apply at, so a client can drop a duplicate (e.g. after a
        stream_resume snapshot raced ahead of it) or ask for a resync
    entry["turn"] tracks exactly what was broadcast, which is what
    stream_resume hands out and what the next delta is relative to.
    """

    FLUSH_INTERVAL = 0.05
    TEXT_KEYS = {"content": "content", "reasoning": "reasoning_content"}

    def __init__(self, manager, entry, username):
        self.manager = manager
        self.entry = entry
        self.username = username
        self.pending = None
        self.timer = None

    async def update(self, segment):
        if self.pending is not None and not _same_slot(self.pending, segment):
            await self.flush()
        self.pending = segment
        if self.timer is None or self.timer.done():
            self.timer = asyncio.create_task(self._flush_later())

    async def _flush_later(self):
        # keep going while updates land during a flush, so the latest one is
        # never stranded until the next token (which may be a while away)
        while True:
            await asyncio.sleep(self.FLUSH_INTERVAL)
            await self.flush()
            if self.pending is None:
                return

    async def flush(self):
        segment, self.pending = self.pending, None
        if segment is None:
            return

        messages = self.entry["turn"]["messages"]
        last = messages[-1] if messages else None
        key = self.TEXT_KEYS.get(segment.get("type"))
        old = (last.get(key) or "") if key and last else ""
        new = (segment.get(key) or "") if key else ""

        if key and last and _same_slot(last, segment) and new.startswith(old):
            messages[-1] = segment
            if new == old:
                return
            payload = {"type": "turn_delta", "key": key, "offset": _utf16_len(old), "append": new[len(old):]}
        else:
            WebSocketManager._merge_segment(self.entry["turn"], segment)
            payload = {"type": "turn_stream", "turn": segment}

        payload["run_id"] = self.entry["run_id"]
        payload["chat_id"] = self.entry["chat_id"]
        await self.manager.broadcast(payload, username=self.username)

    async def close(self):
        if self.timer and not self.timer.done():
            self.timer.cancel()
        await self.flush()


class WebSocketManager:
    # every connection gets its own outbox drained by its own writer task, so a
    # slow or half-dead client (a phone on bad signal) only ever stalls itself.
    # broadcasting used to await each send in turn, so one stuck socket froze
    # the stream for that user's other tabs and every admin log broadcast
    OUTBOX_SIZE = 1000
    SEND_TIMEOUT = 30

    def __init__(self, channel):
        self.channel = channel

        # (websocket, username) pairs
        self.active_connections = []

        # websocket -> {"queue", "task", "sid"} (sid identifies the login session)
        self.outboxes = {}

        # runs are keyed by (username, run_id); run_id is client-supplied
        self.runs = {}
        self.user_runs = {}
        # command tasks run outside the run registry but still belong to a login
        self.command_tasks = {}
        self.chat_queues = {}
        self.chat_workers = {}
        self._worker_lock = asyncio.Lock()
        # (username, chat_id) -> (new_id, old_messages) for delayed exit hooks
        self.deferred_switches = {}
        self.roles = {}

    async def connect(self, websocket: fastapi.WebSocket, username=None, sid=None):
        await websocket.accept()

        queue = asyncio.Queue(maxsize=self.OUTBOX_SIZE)
        self.outboxes[websocket] = {
            "queue": queue,
            "task": asyncio.create_task(self._writer(websocket, queue)),
            "sid": sid,
        }
        self.active_connections.append((websocket, username))

        if username:
            try:
                self.roles[username] = self.channel.user_manager.get_user(username).get("role")
            except Exception:
                self.roles.pop(username, None)

        # always signal ready on connect so the client can load data
        # (the frontend ignores it if a chat isn't selected yet)
        self.send(websocket, {
            "type": "ready"
        })

        # a stream outlives its connections (phones drop the socket whenever the
        # page is backgrounded), so hand a reconnecting tab everything streamed so far
        self.send_resume(websocket, username)

    def send_resume(self, websocket, username):
        """send every owned active run as a snapshot for a reconnecting tab"""
        for key in list(self.user_runs.get(username, ())):
            entry = self.runs.get(key)
            if entry and entry["status"] in ("queued", "running"):
                self.send(websocket, {
                    "type": "stream_resume",
                    "run_id": entry["run_id"],
                    "chat_id": entry["chat_id"],
                    "status": entry["status"],
                    "turn": entry["turn"],
                    "state": entry["state"],
                    "index": entry["index"],
                })

    def has_runs(self, username, chat_id):
        """Whether a chat has queued or running work (for deferred hooks)."""
        return any(
            entry["chat_id"] == chat_id and entry["status"] in ("queued", "running")
            for (user, _), entry in self.runs.items() if user == username
        )

    def defer_chat_switch(self, username, old_id, new_id, old_messages):
        self.deferred_switches[(username, old_id)] = (new_id, old_messages)

    def purge_deferred(self, username):
        """Drop postponed switch hooks before an account's data is removed."""
        for key in [key for key in self.deferred_switches if key[0] == username]:
            self.deferred_switches.pop(key, None)

    async def _maybe_fire_deferred(self, channel, username, chat_id):
        """Fire a postponed on_chat_switch once a chat's queue has drained."""
        pending = self.deferred_switches.pop((username, chat_id), None)
        if pending is None:
            return
        if self.has_runs(username, chat_id):
            self.deferred_switches[(username, chat_id)] = pending
            return
        new_id, _stale_messages = pending
        token = core.current_user.set(username)
        try:
            uctx = await channel._get_user_context(username) if username else channel.context
            # hooks fire only after the user has left the chat; a view switch
            # while it was busy takes care of them itself
            viewed = uctx.chat._current
            viewed_id = uctx.chat.data[viewed].get("id") if viewed is not None else None
            if viewed_id != chat_id and uctx.chat._find_index(chat_id) is not None:
                # the snapshot taken at switch time was mid-run; mine the
                # canonical history now that the queue has drained
                messages = await uctx.chat.get_messages(chat_id)
                if messages is not None:
                    await uctx.chat._run_chat_switch_hooks(chat_id, new_id, list(messages.data))
        finally:
            core.current_user.reset(token)

    def send(self, websocket, message: dict):
        """queue a message for one connection (in order with its broadcasts)"""
        outbox = self.outboxes.get(websocket)
        if outbox is None:
            return
        try:
            outbox["queue"].put_nowait(message)
        except asyncio.QueueFull:
            # it isn't reading: drop it, the client reconnects and resumes
            self.channel.log(self.channel.name, "Dropping a websocket client that stopped reading")
            asyncio.ensure_future(self.close(websocket, code=1013))

    async def _writer(self, websocket, queue):
        while True:
            message = await queue.get()
            try:
                await asyncio.wait_for(websocket.send_json(message), timeout=self.SEND_TIMEOUT)
            except Exception:
                # gone (or stuck past the timeout); the endpoint's receive loop
                # notices too and finishes the cleanup
                self.disconnect(websocket)
                return
            finally:
                queue.task_done()

    def disconnect(self, websocket: fastapi.WebSocket):
        username = None
        for ws, u in self.active_connections:
            if ws is websocket:
                username = u
                break

        self.active_connections = [
            (ws, u) for ws, u in self.active_connections if ws is not websocket
        ]

        outbox = self.outboxes.pop(websocket, None)
        if outbox and outbox["task"] is not asyncio.current_task():
            outbox["task"].cancel()

        # the role is per user, not per tab: only forget it with the last connection
        if username and not any(u == username for _, u in self.active_connections):
            self.roles.pop(username, None)

        # runs deliberately keep going after a disconnect: they save their full
        # reply, and a reconnecting tab picks them up through stream_resume

    async def close(self, websocket, code=1000, reason=None):
        self.disconnect(websocket)
        try:
            await asyncio.wait_for(websocket.close(code=code, reason=reason), timeout=2)
        except Exception:
            pass

    async def close_where(self, username=None, sid=None, code=1000, reason=None):
        """close every connection of a user, or of one login session"""
        targets = [
            ws for ws, u in self.active_connections
            if (username is not None and u == username)
            or (sid is not None and self.outboxes.get(ws, {}).get("sid") == sid)
        ]
        for ws in targets:
            await self.close(ws, code=code, reason=reason)

    def broadcast_nowait(self, message: dict, username=None, admins_only=False):
        for ws, conn_username in list(self.active_connections):
            if username and conn_username != username:
                continue
            if admins_only and self.roles.get(conn_username) != "admin":
                continue
            self.send(ws, message)

    async def broadcast(self, message: dict, username=None, admins_only=False):
        self.broadcast_nowait(message, username=username, admins_only=admins_only)

    async def drain(self, timeout=1.0):
        """wait (briefly) for queued messages to go out, e.g. before shutdown"""
        joins = [asyncio.ensure_future(o["queue"].join()) for o in self.outboxes.values()]
        if joins:
            await asyncio.wait(joins, timeout=timeout)
            for j in joins:
                j.cancel()

    def _forget_run(self, key):
        entry = self.runs.pop(key, None)
        if entry is not None:
            user = entry["username"]
            runs = self.user_runs.get(user)
            if runs is not None:
                runs.discard(key)
                if not runs:
                    self.user_runs.pop(user, None)
        return entry

    def register_command(self, username, sid, run_id, task, chat_id=None):
        key = (username, run_id)
        self.command_tasks[key] = {"task": task, "sid": sid, "chat_id": chat_id}
        task.add_done_callback(lambda _task, key=key: self.command_tasks.pop(key, None))

    def _stop_command(self, username, run_id=None, chat_id=None):
        """Cancel a running slash command by run id, or the one running in a chat."""
        for key, meta in list(self.command_tasks.items()):
            if key[0] != username or meta["task"].done():
                continue
            if run_id is not None:
                if key[1] != run_id:
                    continue
            elif chat_id is None or meta.get("chat_id") != chat_id:
                continue
            # not awaited: execute_command reports run_cancelled itself, and the
            # caller (often the socket's message loop) must not block on it
            meta["task"].cancel()
            return True
        return False

    async def _wait_for_chat_commands(self, username, chat_id):
        """Let slash commands already running in a chat finish before a run starts there.

        commands run outside the per-chat queue; without this a message sent during
        /compress or /clear would start a run that appends to the history while the
        command is rewriting it."""
        tasks = [
            meta["task"] for key, meta in list(self.command_tasks.items())
            if key[0] == username and meta.get("chat_id") == chat_id
            and not meta["task"].done() and meta["task"] is not asyncio.current_task()
        ]
        if tasks:
            # asyncio.wait, not gather: cancelling this run must not cancel the commands
            await asyncio.wait(tasks)

    async def _cancel_commands(self, matches):
        targets = [
            meta["task"] for key, meta in list(self.command_tasks.items())
            if matches(key, meta)
        ]
        for task in targets:
            task.cancel()
        if targets:
            await asyncio.gather(*targets, return_exceptions=True)

    async def cancel_sid_commands(self, sid):
        if sid:
            await self._cancel_commands(lambda key, meta: meta["sid"] == sid)

    async def cancel_user_commands(self, username):
        await self._cancel_commands(lambda key, meta: key[0] == username)

    async def cancel_all_commands(self):
        await self._cancel_commands(lambda key, meta: True)

    async def stop(self, username, run_id=None, chat_id=None, reason=None):
        """Cancel one owned run by id, or the active run of one chat."""
        key = (username, run_id) if run_id is not None else None
        entry = self.runs.get(key) if key else None
        if entry is None and chat_id is not None:
            for candidate_key, candidate in list(self.runs.items()):
                if candidate_key[0] != username or candidate["chat_id"] != chat_id:
                    continue
                if candidate["status"] in ("queued", "running"):
                    key, entry = candidate_key, candidate
                    break
        if entry is None or key[0] != username:
            # not a run: it may be a slash command (they run outside the run registry)
            return self._stop_command(username, run_id, chat_id)

        if entry["status"] == "queued":
            entry["status"] = "cancelled"
            self._forget_run(key)
            await self.broadcast({
                "type": "run_cancelled",
                "run_id": entry["run_id"],
                "chat_id": entry["chat_id"],
                "reason": reason or "stopped",
                "content": entry["message"] if isinstance(entry["message"], str) else "",
            }, username=username)
            return True

        entry["cancel"].set()
        entry["final_status"] = "cancelled"
        entry["cancel_reason"] = reason or "stopped"
        task = entry.get("task")
        if task and not task.done():
            task.cancel()
            # wait for the task's finally block to save its partial reply;
            # a timed wait would let shutdown/delete proceed under a live writer
            await asyncio.gather(task, return_exceptions=True)
        return True

    async def cancel_chat_runs(self, username, chat_id):
        """Mutation of one chat cancels only that chat's runs."""
        for key, entry in list(self.runs.items()):
            if key[0] == username and entry["chat_id"] == chat_id:
                await self.stop(username, entry["run_id"], reason="chat mutated")

    async def cancel_user_runs(self, username):
        for key, entry in list(self.runs.items()):
            if key[0] == username:
                await self.stop(username, entry["run_id"], reason="user deleted")

    async def cancel_sid_runs(self, sid):
        if not sid:
            return
        for key, entry in list(self.runs.items()):
            if entry["sid"] == sid:
                await self.stop(key[0], entry["run_id"], reason="logged out")

    async def cancel_all_runs(self):
        for key, entry in list(self.runs.items()):
            await self.stop(key[0], entry["run_id"], reason="shutdown")

    # stream state a reconnecting client resumes in, by raw token type
    # (mirrors what the frontend derives from the same tokens)
    RESUME_STATES = {
        "reasoning": "thinking",
        "content": "streaming",
        "tool_call_delta": "calling_tools",
        "tool_calls": "calling_tools",
        "tool": "processing_tools",
        "prompt_progress": "processing",
        # fork: after a mid-reply summary the next request goes out, as after a tool result
        "summary": "processing_tools",
    }

    @staticmethod
    def _merge_segment(turn, segment):
        """apply one turn_stream segment to a turn snapshot, the same way the frontend does"""
        messages = turn["messages"]
        last = messages[-1] if messages else None
        if last and last.get("type") == segment.get("type") and last.get("tool_call_id") == segment.get("tool_call_id"):
            messages[-1] = segment
        else:
            messages.append(segment)

    async def _stream_task(self, entry, channel, message, index, files=None):
        """One run's agentic loop. Broadcasts are scoped by run_id/chat_id."""
        ws_username = entry["username"]
        scope = {"run_id": entry["run_id"], "chat_id": entry["chat_id"]}
        user_message_confirmed = False
        sender = _TurnSender(self, entry, ws_username)

        try:
            stream = channel.send_stream(
                message=message,
                files=files,
                commands_authorized=channel._commands_authorized_for(ws_username),
                cancel_token=entry["cancel"],
            )
            async for partial in channel.turncollector.group_stream(stream):
                if partial.get("type") == "token":
                    token = partial.get("content")
                    token_type = token.get("type")
                    match token_type:
                        case "user_message":
                            try:
                                # automatic compression can put its cutoff and summary
                                # before the user's message, so take where it landed
                                if isinstance(token.get("index"), int) and token["index"] >= index:
                                    index = token["index"]
                                    entry["index"] = index
                                user_msg_payload = token.copy()
                                user_msg_payload["index"] = index
                                user_msg_payload.update(scope)

                                # the client already has the files locally, and the
                                # full blocks come back via reloadChat() anyway -
                                # echoing multi-megabyte base64 blocks back over the
                                # socket just doubles bandwidth and stalls the loop
                                content = user_msg_payload.get("content")
                                if isinstance(content, list):
                                    user_msg_payload["content"] = [
                                        b for b in content
                                        if not (isinstance(b, dict) and b.get("type") in ("image_url", "input_audio"))
                                    ]

                                await self.broadcast({
                                    "type": "user_message_added",
                                    "message": user_msg_payload,
                                    **scope,
                                }, username=ws_username)
                            except Exception as e:
                                channel.log(channel.name, f"error sending user message: {core.detail_error(e)}")
                                return
                        case "compressing":
                            # fork: the chat is being summarized. before the user's message
                            # lands this must not confirm it (that would fix the old index)
                            entry["state"] = "compressing"
                            await sender.flush()
                            await self.broadcast({
                                "type": "token", "content": token, **scope
                            }, username=ws_username)
                        case "error":
                            # a scheduled run reports this as its status (see Webui.scheduled_task)
                            entry["error"] = str(token.get("content") or "the AI run failed")
                            await self.broadcast({
                                "type": "user_message_confirmed", "index": index, **scope
                            }, username=ws_username)
                            await self.broadcast({"type": "sync", **scope}, username=ws_username)
                            return
                        case _:
                            if not user_message_confirmed:
                                user_message_confirmed = True
                                entry["state"] = "message_received"
                                await self.broadcast({
                                    "type": "user_message_confirmed", "index": index, **scope
                                }, username=ws_username)

                            previous_state = entry["state"]
                            entry["state"] = self.RESUME_STATES.get(token_type, entry["state"])

                            # content/reasoning text reaches the client through the
                            # turn updates, and repeated tool_call_deltas only re-set
                            # the same state, so don't echo those per token
                            if token_type in ("content", "reasoning", "summary"):
                                continue
                            if token_type == "tool_call_delta" and previous_state == "calling_tools":
                                continue

                            # keep the client's view of the turn ahead of state changes
                            await sender.flush()
                            await self.broadcast({
                                "type": "token", "content": token, **scope
                            }, username=ws_username)

                elif partial.get("type") == "turn":
                    # group_stream re-yields (and keeps mutating) the same segment
                    # dict, so queue a copy of it as it is right now
                    await sender.update(dict(partial.get("content")))
        finally:
            await sender.close()
            entry["final_status"] = entry.get("final_status", "done")
            if entry["final_status"] == "cancelled":
                # no success completion for a stopped run: the client would
                # play the completion sound and finalize artifacts for a reply
                # the user deliberately cancelled
                await self.broadcast({
                    "type": "run_cancelled",
                    "reason": entry.get("cancel_reason", "stopped"),
                    **scope,
                }, username=ws_username)
            else:
                await self.broadcast({
                    "type": "stream_complete",
                    "status": entry["final_status"],
                    "index": entry.get("index"),
                    "state": entry["state"],
                    **scope,
                }, username=ws_username)

    async def _execute_run(self, channel, entry):
        """Set up a run's ContextVars, then execute it in its own task."""
        username = entry["username"]
        user_token = core.current_user.set(username) if username else None
        exec_token = None
        execution = None
        uctx = None
        try:
            uctx = await channel._get_user_context(username) if username else channel.context
            history = await uctx.chat.get_messages(entry["chat_id"])
            if history is None:
                await self.broadcast({
                    "type": "error",
                    "error": "Chat not found",
                    "run_id": entry["run_id"],
                    "chat_id": entry["chat_id"],
                }, username=username)
                return

            uctx.chat.pin_messages(entry["chat_id"])
            # a slash command in this chat (e.g. /compress) may still be rewriting
            # its history; the run stays "queued" (stoppable) while it waits
            await self._wait_for_chat_commands(username, entry["chat_id"])
            # index is computed inside the per-chat worker, after earlier runs
            entry["index"] = len(await history.get())
            if entry["status"] == "cancelled" or entry["cancel"].is_set():
                # stop() may have cancelled this while setup was on disk I/O;
                # it already told the client, so just abandon the run here
                entry["final_status"] = "cancelled"
                return
            execution = core.context.ExecutionContext(
                chat=uctx.chat, channel=channel, username=username, sid=entry["sid"],
                run_id=entry["run_id"], chat_id=entry["chat_id"], messages=history,
                cancel_token=entry["cancel"], blocked_modules=entry.get("blocked_modules"),
                approvals=entry.get("approvals"),
            )
            # tool-loader properties are execution-backed: install the token
            # before resetting so this run gets its own tool set
            exec_token = core.current_execution.set(execution)
            channel.tool_loader.reset_for_new_chat()
            if entry["status"] == "cancelled" or entry["cancel"].is_set():
                entry["final_status"] = "cancelled"
                return
            entry["status"] = "running"

            await self.broadcast({
                "type": "run_started", "run_id": entry["run_id"], "chat_id": entry["chat_id"]
            }, username=username)

            # fork: a scheduled follow-up run's first step (the call the user allowed),
            # inside this run's execution, before its message. The message lands after it
            before = entry.get("before")
            if before is not None:
                # its own task, so stop() cancels it and waits for it (as for _stream_task):
                # a stopped run or a deleted chat mustn't have it carry on writing
                entry["task"] = asyncio.create_task(before(channel))
                try:
                    await entry["task"]
                except asyncio.CancelledError:
                    if not entry["cancel"].is_set():
                        raise
                entry["task"] = None
                if entry["status"] == "cancelled" or entry["cancel"].is_set():
                    entry["final_status"] = "cancelled"
                    entry["status"] = "cancelled"
                    await self.broadcast({
                        "type": "run_cancelled",
                        "run_id": entry["run_id"],
                        "chat_id": entry["chat_id"],
                        "reason": entry.get("cancel_reason", "stopped"),
                    }, username=username)
                    return
                entry["index"] = len(await history.get())

            entry["task"] = asyncio.create_task(self._stream_task(
                entry, channel, entry["message"], entry["index"], files=entry["files"]
            ))
            try:
                await entry["task"]
            except asyncio.CancelledError:
                entry["final_status"] = "cancelled"
                entry["status"] = "cancelled"
                if entry["task"] is None:
                    # cancelled during setup, before _stream_task could finalize
                    await self.broadcast({
                        "type": "run_cancelled",
                        "run_id": entry["run_id"],
                        "chat_id": entry["chat_id"],
                        "reason": entry.get("cancel_reason", "stopped"),
                    }, username=username)
        except asyncio.CancelledError:
            entry["final_status"] = "cancelled"
            entry["status"] = "cancelled"
        except Exception as e:
            channel.log(channel.name, f"Background run error: {core.detail_error(e)}")
            entry["error"] = core.detail_error(e)
            await self.broadcast({
                "type": "error",
                "error": core.detail_error(e),
                "run_id": entry["run_id"],
                "chat_id": entry["chat_id"],
            }, username=username)
        finally:
            on_done = entry.get("on_done")
            if on_done is not None:
                try:
                    on_done(entry)
                except Exception as e:
                    channel.log(channel.name, f"run on_done callback failed: {core.detail_error(e)}")
            # a finished or cancelled run must not stay resumable
            self._forget_run((username, entry["run_id"]))
            if uctx is not None and not self.has_runs(username, entry["chat_id"]):
                uctx.chat.unpin_messages(entry["chat_id"])
            if execution is not None:
                execution.active = False
            if exec_token is not None:
                core.current_execution.reset(exec_token)
            if user_token is not None:
                core.current_user.reset(user_token)

    async def _ensure_worker(self, key, channel, queue):
        async with self._worker_lock:
            if key not in self.chat_workers:
                # a producer may have taken a reference to a queue that the
                # previous worker removed while it was broadcasting; register
                # this queue before starting the replacement worker
                self.chat_queues[key] = queue
                self.chat_workers[key] = asyncio.create_task(self._chat_worker(key, channel))

    async def _chat_worker(self, key, channel):
        """Serialize runs for one chat; different chats run concurrently."""
        async with self._worker_lock:
            queue = self.chat_queues[key]
        try:
            while True:
                entry = await queue.get()
                try:
                    if entry["status"] != "cancelled":
                        await self._execute_run(channel, entry)
                finally:
                    queue.task_done()

                # decide whether to exit while holding the same lock used by
                # _ensure_worker: otherwise a producer can enqueue between the
                # empty check and unregistration and strand its run
                async with self._worker_lock:
                    exiting = queue.empty()
                    if exiting:
                        self.chat_workers.pop(key, None)
                        if self.chat_queues.get(key) is queue:
                            self.chat_queues.pop(key, None)
                if exiting:
                    break
        finally:
            async with self._worker_lock:
                if self.chat_workers.get(key) is asyncio.current_task():
                    self.chat_workers.pop(key, None)
                    if self.chat_queues.get(key) is queue:
                        self.chat_queues.pop(key, None)
            await self._maybe_fire_deferred(channel, key[0], key[1])

    async def start_stream(self, channel, chat_id: str, message: str, files: list = None,
                           ws_username=None, run_id=None, sid=None, client_id=None,
                           blocked_modules=None, on_done=None, approvals=None, before=None):
        """Enqueue a chat run and return immediately.

        blocked_modules: modules this run can't use (scheduled runs nobody watches).
        approvals: a scheduled run's core.scheduler.RunPolicy (calls that wait for the OK).
        before(channel): a follow-up run's first step, inside its execution.
        on_done(entry): called when the run ends, however it ends."""
        run_id = run_id or uuid.uuid4().hex
        key = (ws_username, run_id)
        if key in self.runs:
            await self.broadcast({
                "type": "error", "error": "Duplicate run_id", "run_id": run_id, "chat_id": chat_id
            }, username=ws_username)
            return None

        uctx = await channel._get_user_context(ws_username) if ws_username else channel.context
        if uctx.chat._find_index(chat_id) is None:
            await self.broadcast({
                "type": "error", "error": "Chat not found", "run_id": run_id, "chat_id": chat_id
            }, username=ws_username)
            return None

        chat_key = (ws_username, chat_id)
        queue = self.chat_queues.get(chat_key)
        if queue is None:
            queue = asyncio.Queue()
            self.chat_queues[chat_key] = queue
        position = queue.qsize() + 1
        entry = {
            "run_id": run_id,
            "chat_id": chat_id,
            "username": ws_username,
            "sid": sid,
            "client_id": client_id,
            "message": message,
            "files": files,
            "cancel": asyncio.Event(),
            "turn": {"role": "assistant", "messages": []},
            "state": "message_sending",
            "status": "queued",
            "final_status": "done",
            "index": None,
            "task": None,
            "blocked_modules": blocked_modules,
            "approvals": approvals,
            "before": before,
            "on_done": on_done,
        }
        self.runs[key] = entry
        self.user_runs.setdefault(ws_username, set()).add(key)
        queue.put_nowait(entry)

        await self.broadcast({
            "type": "run_queued", "run_id": run_id, "chat_id": chat_id, "position": position
        }, username=ws_username)
        await self._ensure_worker(chat_key, channel, queue)
        return run_id
