"""Meeting routes: multipart audio/transcription plus meeting-chat metadata.

Copied from channels/webui/channel.py during the WebUI backend split. The
fork's module/extension gates are marked "fork:".
"""

import datetime

import fastapi
import core

from channels.webui.security import meetings_enabled
from channels.webui.utils import api_result


def register(app, channel):
    async def _get_uctx(request):
        """Get the user context and username from the request session."""
        username = request.session.get("username")
        if username:
            core.current_user.set(username)
            return await channel._get_user_context(username), username
        return channel.context, None

    @app.post("/api/chat/meeting_room/{chat_id}")
    async def chat_set_meeting_room(chat_id: str, request: fastapi.Request):
        """Marks or unmarks a chat as a meeting room (multiple meetings in one chat)"""
        # fork: the module-backed panel owns meeting chats; all of these routes
        # check the same effective module/extension state as the panel itself.
        if not meetings_enabled(channel):
            return api_result("The meetings module is turned off", success=False)
        uctx, username = await _get_uctx(request)
        try:
            data = await request.json()
            enabled = bool(data.get("enabled"))

            index = uctx.chat._find_index(chat_id)
            if index is None:
                return api_result("Chat not found", success=False)

            uctx.chat.update_metadata("meeting_room", enabled, index=index)

            await channel.websocket_manager.broadcast({
                "type": "chat_metadata_updated",
                "id": uctx.chat.data[index].get("id"),
                "metadata": uctx.chat.data[index].get("metadata"),
            }, username=username)

            return api_result(success=True)
        except Exception as e:
            return api_result(str(e), success=False)

    @app.post("/api/chat/meeting_attendees/{chat_id}")
    async def chat_set_meeting_attendees(chat_id: str, request: fastapi.Request):
        """Remembers who attends a meeting room, so its next meeting starts pre-filled"""
        if not meetings_enabled(channel):
            return api_result("The meetings module is turned off", success=False)
        uctx, username = await _get_uctx(request)
        try:
            data = await request.json()
            names = data.get("attendees") or []
            if not isinstance(names, list):
                return api_result("attendees must be a list of names", success=False)
            names = [str(n).strip()[:100] for n in names if str(n).strip()][:50]

            index = uctx.chat._find_index(chat_id)
            if index is None:
                return api_result("Chat not found", success=False)

            uctx.chat.update_metadata("meeting_attendees", names, index=index)

            await channel.websocket_manager.broadcast({
                "type": "chat_metadata_updated",
                "id": uctx.chat.data[index].get("id"),
                "metadata": uctx.chat.data[index].get("metadata"),
            }, username=username)

            return api_result(success=True)
        except Exception as e:
            return api_result(str(e), success=False)

    @app.post("/api/chat/meeting/boundary/{chat_id}")
    async def chat_meeting_boundary(chat_id: str, request: fastapi.Request):
        """Appends a meeting boundary marker to a chat, isolating the new meeting's
        context from previous meetings (no-op on an empty chat)"""
        if not meetings_enabled(channel):
            return api_result("The meetings module is turned off", success=False)
        uctx, username = await _get_uctx(request)
        try:
            try:
                data = await request.json()
            except Exception:
                data = {}

            index = uctx.chat._find_index(chat_id)
            if index is None:
                return api_result("Chat not found", success=False)

            # a meeting can start while another chat is being viewed: write
            # straight into the target chat's canonical history
            history = await uctx.chat.get_messages(chat_id)
            if history is None:
                return api_result("Chat not found", success=False)
            if not history:
                # first meeting in a fresh room needs no divider
                return api_result({"appended": False}, success=True)

            now = datetime.datetime.now()
            await history.add({
                "role": "user",
                "content": f"New meeting · {now.strftime('%Y-%m-%d %H:%M')}",
                "_metadata": {
                    "signal": "MEETING_CUTOFF",
                    "meeting": {
                        "startedAt": now.isoformat(),
                        "title": data.get("title") or "",
                    },
                },
            })

            return api_result({"appended": True}, success=True)
        except Exception as e:
            return api_result(str(e), success=False)

    @app.post("/api/meeting/diarize")
    async def meeting_diarize(request: fastapi.Request):
        """Transcribes a finished meeting recording with speaker labels.

        Multipart form with one `file` per recorder session, in order. Returns segments
        [{start, end, speaker, text}]."""
        if not meetings_enabled(channel):
            return api_result("The meetings module is turned off", success=False)
        # fork: this setting moved to the meetings module; see core.config.MOVED_SETTING_KEYS
        if not core.config.get("modules", "settings", "meetings", "stt_diarize_meetings", default=False):
            return api_result("Meeting diarization is turned off (meetings.stt_diarize_meetings)", success=False)

        form = await request.form()
        try:
            parts = []
            for i, upload in enumerate(form.getlist("file")):
                if hasattr(upload, "read"):
                    parts.append((upload.filename or f"part{i}.webm", await upload.read(),
                                  upload.content_type or "application/octet-stream"))
        finally:
            await form.close()
        if not parts:
            return api_result("No audio uploaded", success=False)

        try:
            segments = await core.stt.transcribe_meeting(parts)
        except core.stt.STTError as e:
            return api_result(str(e), success=False)
        except Exception as e:
            return api_result(f"Diarization failed: {core.detail_error(e)}", success=False)

        return api_result({"segments": segments}, success=True)

    # fork: session start/finish/discard are JSON routes in the meetings module.
    # this multipart upload stays here: /api/ext/ only accepts JSON, and the
    # owner registry lives in core.stt so both sides use the same guard.
    @app.post("/api/meeting/session/{session_id}/audio")
    async def meeting_session_audio(session_id: str, request: fastapi.Request):
        if not meetings_enabled(channel):
            return api_result("The meetings module is turned off", success=False)
        if not core.stt.meeting_session_owner_ok(
                session_id, getattr(request.state, "username", None)):
            return api_result("Unknown meeting session", success=False)
        form = await request.form()
        try:
            upload = form.get("file")
            part = int(form.get("part") or 1)
            seq = int(form["seq"]) if form.get("seq") not in (None, "") else None
            if not hasattr(upload, "read"):
                return api_result("No audio uploaded", success=False)
            data = await upload.read()
            name, ctype = upload.filename or "chunk.webm", upload.content_type or "application/octet-stream"
        except ValueError:
            return api_result("Invalid part or piece number", success=False)
        finally:
            await form.close()
        try:
            await core.stt.meeting_session_append(session_id, part, name, data, ctype, seq)
        except core.stt.STTError as e:
            return api_result(str(e), success=False)
        return api_result(True, success=True)
