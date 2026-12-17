"""WebSocket route group for the WebUI.

fork: ported from the /ws endpoint in channels/webui/channel.py so the backend
split keeps a single handler. The run queue and slash-command context handling
stay in channels.webui.ws_manager; attachment helpers and the canonical upload
size check stay in channels.webui.utils (tests patch that module); and the
current-chat helper stays in channels.webui.chat_listing.
"""

import asyncio
import json
import time
import uuid

import fastapi

import core
from channels.webui import utils
from channels.webui.chat_listing import _current_chat_id
from channels.webui.ws_manager import WebSocketManager, execute_command


def register(app, channel):
    # ------------------
    # WebSocket endpoint
    # ------------------
    @app.websocket("/ws")
    async def websocket_endpoint(websocket: fastapi.WebSocket):
        # cross-origin guard: must run before accept(), browsers do not apply
        # CORS to WebSockets, so this is the only thing standing between a
        # hostile page and driving the agent over ws://localhost:3000/ws
        if not channel.websocket_origin_allowed(websocket):
            origin = websocket.headers.get("origin", "<missing>")
            channel.log(channel.name, f"Rejected WebSocket handshake from origin {origin}")
            await websocket.close(code=4003, reason="Cross-origin WebSocket rejected")
            return

        # fork: session/CSRF identity comes from the signed session, not an
        # x-csrf-token header; security.verify_csrf() is HTTP-only.
        # WebSocket auth check: trust only the signed session contents.
        # SessionMiddleware leaves scope["session"] empty for a missing, forged
        # or expired cookie, so the mere presence of a "session" cookie proves
        # nothing (any client could send session=x and land on the global context)
        ws_username = None
        ws_sid = None
        if channel.config.get("require_login", False):
            session = websocket.scope.get("session") or {}
            if session.get("authenticated"):
                ws_username = session.get("username")
                if ws_username and not channel.user_manager.is_session_valid(
                        ws_username, session.get("session_epoch", 0)):
                    ws_username = None
                # per-login random token: lets /logout close this session's sockets
                ws_sid = session.get("_csrf")
            if not ws_username:
                # check if rate limited
                client_ip = websocket.client.host if websocket.client else "unknown"
                now = time.time()
                reason = "Unauthorized"

                if client_ip in channel.login_attempts:
                    channel.login_attempts[client_ip] = [
                        t for t in channel.login_attempts[client_ip] if now - t < 900
                    ]
                    if len(channel.login_attempts[client_ip]) >= 5:
                        reason = "Rate limited"

                # closing before accept() turns into an HTTP 403 on the handshake,
                # which the browser reports as a bare 1006 - then the client can't
                # tell "logged out" from "network down" and retries forever.
                # accept first so it receives 4001 and goes to the login page
                await websocket.accept()
                await websocket.close(code=4001, reason=reason)
                return

        ws_mgr: WebSocketManager = channel.websocket_manager

        # the reader answers heartbeats on its own, so a command that takes a while
        # (a stop waiting for its run to save, a chat mutation) can't starve the
        # client's ping and make it force-reconnect; everything else is handled
        # below, one message at a time and in order
        inbox = asyncio.Queue()

        async def _reader():
            try:
                while True:
                    text = await websocket.receive_text()
                    try:
                        peek = json.loads(text)
                    except (ValueError, TypeError):
                        peek = None
                    if isinstance(peek, dict) and peek.get("type") == "ping":
                        ws_mgr.send(websocket, {"type": "pong", "id": peek.get("id")})
                        continue
                    inbox.put_nowait(text)
            except BaseException as e:  # disconnect (or cancellation): hand it to the loop
                inbox.put_nowait(e)
                if isinstance(e, asyncio.CancelledError):
                    raise

        reader_task = None
        try:
            await ws_mgr.connect(websocket, username=ws_username, sid=ws_sid)
            reader_task = asyncio.create_task(_reader())

            while True:
                data_text = await inbox.get()
                if isinstance(data_text, BaseException):
                    raise data_text

                data = None
                try:
                    data = json.loads(data_text)
                    msg_type = data.get("type")

                    # heartbeat: the client can't see protocol-level pings, so it
                    # uses this to spot a half-open socket (e.g. after iOS
                    # resumes a backgrounded page) and reconnect
                    if msg_type == "ping":
                        ws_mgr.send(websocket, {"type": "pong", "id": data.get("id")})
                        continue

                    # fork: stream snapshots and the terminal ack belong to
                    # this fork's run queue.
                    # the client's copy of the streaming turn no longer lines up
                    # with a turn_delta offset: resend the whole snapshot
                    if msg_type == "resync":
                        ws_mgr.send_resume(websocket, ws_username)
                        # one snapshot per run; a terminal ack lets the client
                        # retire local runs the server no longer owns and clear
                        # its one-outstanding-request guard
                        ws_mgr.send(websocket, {"type": "resync_complete"})
                        continue

                    # Set user context for per-user data isolation
                    if ws_username:
                        core.current_user.set(ws_username)

                    # Get per-user context
                    uctx = await channel._get_user_context(ws_username) if ws_username else channel.context

                    data_chat_id = data.get("chat_id") or _current_chat_id(uctx)
                    data_run_id = data.get("run_id")

                    # slash commands bypass the run queue entirely; the receive
                    # loop stays free to answer stop/heartbeats while they work
                    if msg_type == "user_message" and isinstance(data.get("content"), str):
                        prefix, cmd, _ = await channel.commands._extract_cmd(data["content"])
                        if prefix is not None:
                            if (cmd or "").lower() == "stop":
                                active = next((
                                    entry for (user, _), entry in ws_mgr.runs.items()
                                    if user == ws_username and entry["chat_id"] == data_chat_id
                                    and entry["status"] == "running"
                                ), None)
                                if active:
                                    await ws_mgr.stop(ws_username, active["run_id"], reason="typed stop")
                                elif ws_mgr._stop_command(ws_username, chat_id=data_chat_id):
                                    pass  # a slash command was running in this chat
                                else:
                                    await ws_mgr.broadcast({
                                        "type": "error", "error": "No active run to stop",
                                        "chat_id": data_chat_id, "run_id": data_run_id,
                                    }, username=ws_username)
                                continue

                            # fork: current_user/current_execution are set and reset
                            # by the shared ws_manager, exactly as in channel.py.
                            command_run_id = data_run_id or f"cmd-{uuid.uuid4().hex}"
                            command_task = asyncio.create_task(execute_command(
                                channel, ws_mgr, data["content"], data_chat_id, ws_username, ws_sid,
                                command_run_id, data.get("client_id"),
                            ))
                            ws_mgr.register_command(ws_username, ws_sid, command_run_id, command_task,
                                                    chat_id=data_chat_id)
                            continue

                    match msg_type:
                        case "stop":
                            # run ids are client supplied: ownership is checked
                            # by the (username, run_id) key in stop()
                            await ws_mgr.stop(ws_username, data_run_id, data_chat_id, reason="stop button")
                        case "reload_messages":
                            # only the user who requested the reload should resync
                            await ws_mgr.broadcast({
                                "type": "sync",
                                "chat_id": data_chat_id,
                            }, username=ws_username)
                        case "rename":
                            new_title = data.get("title")
                            if channel and new_title:
                                rename_index = uctx.chat._find_index(data_chat_id)
                                if rename_index is not None:
                                    await uctx.chat.set("title", new_title, index=rename_index)
                                await ws_mgr.broadcast({
                                    "type": "chat_metadata_updated",
                                    "id": data_chat_id,
                                    "title": new_title,
                                    "tags": (
                                        uctx.chat.data[rename_index].get("tags") or []
                                    ) if rename_index is not None else [],
                                }, username=ws_username)
                        case "switch_chat":
                            new_chat_id = data.get("chat_id")
                            if new_chat_id:
                                try:
                                    await uctx.chat.load(new_chat_id)
                                except Exception as e:
                                    await ws_mgr.broadcast({
                                        "type": "error",
                                        "content": f"Failed to load chat: {e}",
                                    }, username=ws_username)

                                await ws_mgr.broadcast({
                                    "type": "chat_switched",
                                    "id": new_chat_id,
                                }, username=ws_username)
                        case "new_chat":
                            new_id = await uctx.chat.new()

                            await ws_mgr.broadcast({
                                "type": "chat_switched",
                                "id": new_id,
                                "buffer": []
                            }, username=ws_username)
                        case "chat_delete":
                            chat_id = data.get("chat_id")
                            if not chat_id:
                                continue

                            ws_mgr.deferred_switches.pop((ws_username, chat_id), None)
                            await ws_mgr.cancel_chat_runs(ws_username, chat_id)
                            if await uctx.chat.delete(chat_id) is not False:
                                await utils.delete_chat_files(channel, chat_id)
                            current_index = uctx.chat._current
                            current_id = (uctx.chat.data[current_index].get("id")
                                          if current_index is not None else None)
                            await ws_mgr.broadcast({
                                "type": "chat_switched",
                                "id": current_id,
                                "buffer": []
                            }, username=ws_username)
                        case "user_message":
                            text = data.get("content")
                            files_data = data.get("files")
                            target_chat_id = data.get("chat_id") or _current_chat_id(uctx)

                            if not text and not files_data:
                                continue

                            files_list = None
                            if files_data:
                                size_error = utils.upload_size_error(files_data)
                                if size_error:
                                    # scoped to the run, so the client fails exactly
                                    # that send and gives its text/files back
                                    await ws_mgr.broadcast({
                                        "type": "error",
                                        "error": size_error,
                                        "run_id": data_run_id,
                                        "chat_id": target_chat_id,
                                    }, username=ws_username)
                                    continue

                                files_list = await utils.decode_upload_files(files_data)

                            # the client names the site open in the preview panel; its
                            # media attachments get saved there. the note rides along in
                            # metadata so it reaches the AI without showing in the bubble
                            message = text
                            coder = utils.enabled_coder(channel)
                            attachment_note = await utils.save_attachments_to_site(
                                coder, data.get("site"), files_list)
                            # fork: every attachment is also kept in the chat's files, for the AI's
                            # file tools and the artifacts panel's Files tab. only for one of this
                            # user's chats: nothing ever deletes files saved under another id
                            chat_known = bool(target_chat_id) and uctx.chat._find_index(target_chat_id) is not None
                            files_note, files_location = (await utils.save_attachments_to_chat(
                                coder, target_chat_id, files_list) if chat_known else (None, None))
                            notes = "\n".join(n for n in (files_note, attachment_note) if n)
                            if notes:
                                metadata = {"attachment_note": notes}
                                if files_location:
                                    metadata["chat_files"] = files_location
                                message = {"content": text or "", "_metadata": metadata}

                            # no view switch and no cancel: meeting transcripts and
                            # background chats target their chat by id directly
                            await ws_mgr.start_stream(
                                channel, target_chat_id, message=message, files=files_list,
                                ws_username=ws_username, run_id=data_run_id,
                                sid=ws_sid, client_id=data.get("client_id"),
                            )
                        case "message_edit":
                            index = data.get("index")
                            if index is None or index < 0:
                                continue

                            await ws_mgr.cancel_chat_runs(ws_username, data_chat_id)
                            history = await uctx.chat.get_messages(data_chat_id) if data_chat_id else None
                            if history is None:
                                await ws_mgr.broadcast({
                                    "type": "error", "error": "Chat not found", "chat_id": data_chat_id
                                }, username=ws_username)
                                continue
                            message = await history.get(index)
                            content = data.get("content")
                            filenames = data.get("filenames")

                            # new files attached during edit (same format as user_message)
                            files_data = data.get("files")
                            if files_data:
                                size_error = utils.upload_size_error(files_data)
                                if size_error:
                                    await ws_mgr.broadcast({
                                        "type": "error",
                                        "error": size_error,
                                        "run_id": data_run_id,
                                        "chat_id": data_chat_id,
                                    }, username=ws_username)
                                    continue

                                files_list = await utils.decode_upload_files(files_data)

                                # if the message had plain string content, convert it to blocks
                                # so file blocks can be appended
                                if isinstance(content, str):
                                    content = [{"type": "text", "text": content}]
                                    filenames = [""]

                                # keep filenames aligned with content if not provided
                                if filenames is None:
                                    filenames = ["" for _ in content]

                                for filename, file_data in files_list:
                                    block = channel._file_to_block(filename, file_data)
                                    if block is None:
                                        continue
                                    content.append(block)
                                    filenames.append(filename)

                                # fork: files added in an edit join the chat's files too
                                files_note, files_location = await utils.save_attachments_to_chat(
                                    utils.enabled_coder(channel), data_chat_id, files_list)
                                if files_note:
                                    meta = message.setdefault("_metadata", {})
                                    meta["attachment_note"] = "\n".join(
                                        n for n in (meta.get("attachment_note"), files_note) if n)
                                    meta["chat_files"] = files_location

                            message["content"] = content

                            if filenames is not None:
                                message.setdefault("_metadata", {})["filenames"] = filenames

                            await history.edit(index, message)

                            await ws_mgr.broadcast({
                                "type": "sync", "chat_id": data_chat_id
                            }, username=ws_username)
                        case "message_delete":
                            index = data.get("index")
                            if index is None or index < 0:
                                continue

                            # a running stream would append after the cut
                            await ws_mgr.cancel_chat_runs(ws_username, data_chat_id)
                            history = await uctx.chat.get_messages(data_chat_id) if data_chat_id else None
                            if history is None:
                                await ws_mgr.broadcast({
                                    "type": "error", "error": "Chat not found", "chat_id": data_chat_id
                                }, username=ws_username)
                                continue
                            await history.delete_from(index)
                            await ws_mgr.broadcast({
                                "type": "sync", "chat_id": data_chat_id
                            }, username=ws_username)
                        case "message_regenerate":
                            index = data.get("index")

                            if index is not None and channel:
                                await ws_mgr.cancel_chat_runs(ws_username, data_chat_id)
                                history = await uctx.chat.get_messages(data_chat_id) if data_chat_id else None
                                if history is None:
                                    await ws_mgr.broadcast({
                                        "type": "error", "error": "Chat not found", "chat_id": data_chat_id
                                    }, username=ws_username)
                                    continue

                                last_user_message_index = await history.get_last_message_with_role(
                                    "user", cutoff_index=index
                                )

                                if last_user_message_index == -1:
                                    await ws_mgr.broadcast({
                                        "type": "error",
                                        "error": "Could not regenerate message (no preceding user message found)",
                                        "run_id": data_run_id,
                                        "chat_id": data_chat_id,
                                    }, username=ws_username)
                                    continue

                                user_message = await history.get(last_user_message_index)

                                # delete_from deletes all messages AFTER the target, so we need to do index-1
                                # max(0, index) clamps it so that it never goes below 0
                                await history.delete_from(max(0, last_user_message_index))

                                await ws_mgr.broadcast({"type": "sync", "chat_id": data_chat_id}, username=ws_username)
                                # pass the full message so _metadata survives re-sending
                                await ws_mgr.start_stream(
                                    channel, data_chat_id, user_message, ws_username=ws_username,
                                    run_id=data_run_id, sid=ws_sid, client_id=data.get("client_id"),
                                )
                        case _:
                            channel.log(channel.name, f"Unknown websocket command received: {msg_type}")

                except json.JSONDecodeError:
                    pass
                except Exception as e:
                    channel.log(channel.name, f"WebSocket command error: {core.detail_error(e)}")
                    # tell the client instead of leaving it waiting on a reply that
                    # never comes (a bad upload, an edit index past the end...)
                    if isinstance(data, dict):
                        await ws_mgr.broadcast({
                            "type": "error",
                            "error": f"Could not handle '{data.get('type')}': {core.detail_error(e)}",
                            "run_id": data.get("run_id"),
                            "chat_id": data.get("chat_id"),
                        }, username=ws_username)

        except fastapi.WebSocketDisconnect:
            pass
        except Exception as e:
            channel.log(channel.name, f"WebSocket error: {core.detail_error(e)}")
        finally:
            if reader_task is not None:
                reader_task.cancel()
            # also runs on cancellation (shutdown), so no connection is ever leaked
            ws_mgr.disconnect(websocket)
