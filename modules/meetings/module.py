import core
import channels.webui.api as webui


class Meetings(core.module.Module):
    """Records meetings into their own chats and writes a transcript and notes when you stop.

    Use the record button in the chat header to start, or Start new meeting in an
    existing meeting room. Speaker labels come from the speech server when
    diarization is on; the recording is always kept in the browser as well.
    """
    category = "core"

    settings = {
        "stt_diarize_meetings": {
            "default": False,
            "description": "Replace a meeting's live transcript with one labelled by speaker. The recording "
                           "streams to the speech server while the meeting runs (tj-server-tools meeting "
                           "sessions, e.g. http://host:5003/v1/audio/transcriptions), so only the last few "
                           "minutes are left to process when it stops; if streaming isn't available the whole "
                           "recording is sent with diarize=true at the end. If both fail, the live transcript "
                           "is used."
        },
    }

    def _enabled(self):
        """the module can be disabled, or just its WebUI extension, without a restart"""
        return ("meetings" in (core.config.get("modules", "enabled", []) or [])
                and self.config.get("enable_webui_extension", True))

    # fork: the multipart /api/meeting/diarize and /api/meeting/session/{id}/audio
    # routes stay in the WebUI channel; /api/ext/ takes JSON bodies only. Owner
    # checks use core.stt so the core audio upload sees the same session registry.
    @webui.route("session/start", method="POST")
    async def _route_session_start(self, body=None, query=None):
        if not self._enabled():
            return self.result("The meetings module is turned off", success=False)
        if not self.config.get("stt_diarize_meetings", False):
            return self.result("Meeting diarization is turned off (meetings.stt_diarize_meetings)", success=False)
        try:
            max_speakers = int((body or {}).get("max_speakers") or 0)
        except (TypeError, ValueError):
            max_speakers = 0
        max_speakers = max_speakers if 2 <= max_speakers <= 32 else None
        try:
            session_id = await core.stt.meeting_session_start(
                max_speakers, owner=core.current_user.get())
        except core.stt.STTError as e:
            return self.result(str(e), success=False)
        return self.result({"id": session_id})

    @webui.route("session/finish", method="POST")
    async def _route_session_finish(self, body=None, query=None):
        if not self._enabled():
            return self.result("The meetings module is turned off", success=False)
        session_id = str((body or {}).get("id") or "")
        if not core.stt.meeting_session_owner_ok(session_id, core.current_user.get()):
            return self.result("Unknown meeting session", success=False)
        core.stt.meeting_session_close(session_id)
        try:
            segments = await core.stt.meeting_session_finish(session_id)
        except core.stt.STTError as e:
            return self.result(str(e), success=False)
        except Exception as e:
            return self.result(f"Diarization failed: {core.detail_error(e)}", success=False)
        return self.result({"segments": segments})

    @webui.route("session/discard", method="POST")
    async def _route_session_discard(self, body=None, query=None):
        if not self._enabled():
            return self.result("The meetings module is turned off", success=False)
        session_id = str((body or {}).get("id") or "")
        if not core.stt.meeting_session_owner_ok(session_id, core.current_user.get()):
            return self.result("Unknown meeting session", success=False)
        core.stt.meeting_session_close(session_id)
        await core.stt.meeting_session_discard(session_id)
        return self.result(True)
