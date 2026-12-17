"""
Session-ownership regression test for meeting diarization.

A meeting session opened by one WebUI user must not accept audio, finish or
discard requests from another user. Drives the real WebUI routes through a
throwaway FastAPI app with a fake speech server, so no app bootstrap is needed.

Run:  venv\\Scripts\\python tests\\test_meeting_session_owner.py
"""
import base64
import contextvars
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # channel.py imports channels.webui.* (as upstream does)

try:
    from fastapi.testclient import TestClient
except ImportError:
    TestClient = None


class _FakeSTTError(Exception):
    pass


class _FakeSTT:
    def __init__(self):
        self.calls = []
        self.owners = {}

    async def meeting_session_start(self, max_speakers=None, owner=None):
        self.calls.append(("start", max_speakers))
        session_id = f"session-{len(self.calls)}"
        self.owners[session_id] = owner
        return session_id

    def meeting_session_owner_ok(self, session_id, owner):
        return session_id in self.owners and self.owners[session_id] == owner

    def meeting_session_close(self, session_id):
        self.owners.pop(session_id, None)

    async def meeting_session_append(self, session_id, part, filename, data, content_type, seq=None):
        self.calls.append(("audio", session_id, part, seq))

    async def meeting_session_finish(self, session_id):
        self.calls.append(("finish", session_id))
        return [{"start": 0, "end": 1, "text": "hello", "speaker": "SPEAKER_00"}]

    async def meeting_session_discard(self, session_id):
        self.calls.append(("discard", session_id))

    async def transcribe_meeting(self, parts):
        return []


_STT = _FakeSTT()
_CONFIG = {
    "require_login": True,
    "login_lifetime": 30,
    "modules": {
        "enabled": ["meetings"],
        "settings": {"meetings": {"stt_diarize_meetings": True}},
    },
}


def _config_get(*keys, default=None):
    keys = list(keys)
    if keys and not isinstance(keys[-1], str):
        default = keys.pop()
    value = _CONFIG
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return default
        value = value[key]
    return value


_core = types.ModuleType("core")
_core.debug = False
_core.log = lambda category, msg: None
_core.detail_error = lambda err: str(err)
_core.get_path = lambda path="": os.path.join(ROOT, path)
_core.current_user = contextvars.ContextVar("current_user", default=None)
_core.STTError = _FakeSTTError
_core.stt = _STT

_config_mod = types.ModuleType("core.config")
_config_mod.get = _config_get
_core.config = _config_mod

_channel_mod = types.ModuleType("core.channel")
_channel_mod.Channel = type("Channel", (), {})
_core.channel = _channel_mod

_chat_mod = types.ModuleType("core.chat")
_chat_mod.MEETINGS_CATEGORY = "Meetings"
_chat_mod.refresh_user_system_prompts = lambda username: None
_core.chat = _chat_mod

_scheduler_mod = types.ModuleType("core.scheduler")
_scheduler_mod.CHECKINS_CATEGORY = "Check-ins"
_core.scheduler = _scheduler_mod

_module_mod = types.ModuleType("core.module")


class _ModuleBase:
    def __init__(self, manager=None, config=None):
        self.manager = manager
        self.config = config

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}


_module_mod.Module = _ModuleBase
_core.module = _module_mod

sys.modules["core"] = _core
sys.modules["core.config"] = _config_mod
sys.modules["core.channel"] = _channel_mod
sys.modules["core.chat"] = _chat_mod
sys.modules["core.scheduler"] = _scheduler_mod
sys.modules["core.module"] = _module_mod

_WEBUI_PY = (os.environ.get("OL_WEBUI_SERVER_PY")
             or os.path.join(ROOT, "channels", "webui", "channel.py"))
_spec = importlib.util.spec_from_file_location("ol_webui_meeting_owner_test", _WEBUI_PY)
webui_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(webui_mod)

_ui_extensions = getattr(webui_mod, "ui_extensions", None)
if _ui_extensions is None:
    import channels.webui.ui_extensions as _ui_extensions

_module_spec = importlib.util.spec_from_file_location(
    "ol_meetings_module_under_test",
    os.environ.get("OL_MEETINGS_MODULE_PY") or os.path.join(ROOT, "modules", "meetings", "module.py"))
meetings_mod = importlib.util.module_from_spec(_module_spec)
_module_spec.loader.exec_module(meetings_mod)


class _FakeConfig:
    def get(self, key, default=None):
        return _CONFIG.get(key, default)


class _ModuleConfig:
    def __init__(self):
        self.values = {"stt_diarize_meetings": True, "enable_webui_extension": True}

    def get(self, key, default=None):
        return self.values.get(key, default)


class _FakeUsers:
    roles = {"alice": "user", "bob": "user"}

    def authenticate(self, username, password):
        return {"username": username, "role": self.roles[username]} if username in self.roles else None

    def is_session_valid(self, username, epoch):
        return True

    def get_user(self, username):
        return {"role": self.roles[username]} if username in self.roles else None


class _FakeChannel(_ui_extensions.UiExtensionsMixin):
    def __init__(self, tmp):
        from fastapi.templating import Jinja2Templates
        self.name = "webui"
        self.version = 2.0
        self.config = _FakeConfig()
        self.assets_path = tmp
        self.path = tmp
        self.template_path = os.path.join(ROOT, "channels", "webui", "templates")
        self.templates = Jinja2Templates(directory=self.template_path)
        self.manager = types.SimpleNamespace(modules={})
        self.manager.modules["meetings"] = meetings_mod.Meetings(
            manager=self.manager, config=_ModuleConfig())
        self.setup_ui_extensions()
        self.user_manager = _FakeUsers()
        self.login_attempts = {}
        self.logs = []
        self._sw_version = "test"

    def log(self, category, message):
        self.logs.append((category, message))

    def _get_session_secret(self):
        return "meeting-owner-test-secret"

    def _ui_extension_enabled(self, module):
        return module.config.get("enable_webui_extension") is not False

    def _ui_asset_urls(self, ext):
        return []

    async def _set_as_active_channel(self):
        pass


def _csrf(client):
    raw = client.cookies.get("session").split(".")[0]
    return {"X-CSRF-Token": json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)))["_csrf"]}


@unittest.skipIf(TestClient is None, "fastapi test client not installed")
class MeetingSessionOwnerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_meeting_owner_")
        for sub in ("js/stores", "js/utils", "css"):
            os.makedirs(os.path.join(self.tmp, sub), exist_ok=True)
        self.channel = _FakeChannel(self.tmp)
        self.client = TestClient(await webui_mod.create_fastapi(self.channel), follow_redirects=False)
        _STT.calls.clear()

    async def asyncTearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self, username):
        response = self.client.post("/login", data={"username": username, "password": "x"})
        self.assertEqual(response.status_code, 303)
        return _csrf(self.client)

    def _post(self, path, headers, payload=None):
        return self.client.post("/api/ext/meetings/" + path, headers=headers, json=payload or {})

    def _session_action(self, action, session_id, headers):
        return self.client.post(
            f"/api/ext/meetings/session/{action}", headers=headers, json={"id": session_id})

    async def test_session_is_private_to_its_owner(self):
        alice = self._login("alice")
        started = self._post("session/start", alice, {"max_speakers": 3})
        self.assertTrue(started.json()["success"], started.text)
        session_id = started.json()["data"]["id"]

        bob = self._login("bob")
        audio = self.client.post(
            f"/api/meeting/session/{session_id}/audio", headers=bob,
            data={"part": "1", "seq": "0"},
            files={"file": ("chunk.webm", b"audio", "audio/webm")},
        ).json()
        self.assertFalse(audio["success"], "another user must not be able to upload session audio")
        self.assertFalse(any(call[0] == "audio" for call in _STT.calls))

        finished = self._session_action("finish", session_id, bob)
        self.assertFalse(finished.json()["success"], "another user must not be able to finish the session")
        self.assertFalse(any(call[0] == "finish" for call in _STT.calls))

        discarded = self._session_action("discard", session_id, bob)
        self.assertFalse(discarded.json()["success"], "another user must not be able to discard the session")
        self.assertFalse(any(call[0] == "discard" for call in _STT.calls))

        self._login("alice")
        own_audio = self.client.post(
            f"/api/meeting/session/{session_id}/audio", headers=_csrf(self.client),
            data={"part": "1", "seq": "0"},
            files={"file": ("chunk.webm", b"audio", "audio/webm")},
        ).json()
        self.assertTrue(own_audio["success"], own_audio)
        self.assertTrue(any(call[0] == "audio" for call in _STT.calls))

        own_finish = self._session_action("finish", session_id, _csrf(self.client))
        self.assertTrue(own_finish.json()["success"], own_finish.text)
        self.assertEqual(own_finish.json()["data"]["segments"][0]["text"], "hello")
        self.assertTrue(any(call[0] == "finish" for call in _STT.calls))

        # leave no owner behind for the other tests
        _STT.meeting_session_close(session_id)

    async def test_routes_are_off_when_the_module_is_disabled(self):
        alice = self._login("alice")
        started = self._post("session/start", alice, {"max_speakers": 3})
        session_id = started.json()["data"]["id"]
        enabled = list(_CONFIG["modules"]["enabled"])
        _CONFIG["modules"]["enabled"] = []
        try:
            start = self._post("session/start", alice, {})
            self.assertFalse(start.json()["success"], "a disabled module must not open sessions")

            audio = self.client.post(
                f"/api/meeting/session/{session_id}/audio", headers=alice,
                data={"part": "1", "seq": "0"},
                files={"file": ("chunk.webm", b"audio", "audio/webm")},
            ).json()
            self.assertFalse(audio["success"], "a disabled module must not accept session audio")
            self.assertFalse(any(call[0] == "audio" for call in _STT.calls))

            diarize = self.client.post(
                "/api/meeting/diarize", headers=alice,
                files={"file": ("part.webm", b"audio", "audio/webm")},
            ).json()
            self.assertFalse(diarize["success"], "a disabled module must not upload for diarization")

            for action in ("finish", "discard"):
                response = self._session_action(action, session_id, alice)
                self.assertFalse(response.json()["success"], action)
        finally:
            _CONFIG["modules"]["enabled"] = enabled
            self._session_action("discard", session_id, alice)

    async def test_header_record_button_is_absent_while_module_is_enabled(self):
        self._login("alice")
        previous = {key: _CONFIG.get(key) for key in ("enable_chat_header", "enable_sidebar")}
        _CONFIG["enable_chat_header"] = True
        _CONFIG["enable_sidebar"] = True
        try:
            page = self.client.get("/")
        finally:
            for key, value in previous.items():
                if value is None:
                    _CONFIG.pop(key, None)
                else:
                    _CONFIG[key] = value
        self.assertEqual(page.status_code, 200, page.text[:500])
        self.assertNotIn('id="record-meet-btn"', page.text)
        self.assertNotIn(":title=\"$store.meets.error || 'Record a meeting'\"", page.text)
        self.assertIn('id="new-meet-btn"', page.text)
        # Only the sidebar's Start meeting control keeps this tooltip.
        self.assertEqual(page.text.count('title="Record a meeting"'), 1)
        sidebar = page.text.split('title="Record a meeting"', 1)[1]
        self.assertIn("await $store.meets.startMeeting()", sidebar[:2000])
        self.assertIn("'Start meeting'", sidebar[:2000])

    async def test_routes_are_off_when_the_webui_extension_is_disabled(self):
        alice = self._login("alice")
        module = self.channel.manager.modules["meetings"]
        module.config.values["enable_webui_extension"] = False
        self.channel.setup_ui_extensions()
        try:
            start = self._post("session/start", alice, {})
            self.assertFalse(start.json()["success"])
            page = self.client.get("/")
            self.assertNotIn('id="record-meet-btn"', page.text)
            self.assertNotIn('Convert to meeting room', page.text)
        finally:
            module.config.values["enable_webui_extension"] = True
            self.channel.setup_ui_extensions()


if __name__ == "__main__":
    unittest.main(verbosity=2)
