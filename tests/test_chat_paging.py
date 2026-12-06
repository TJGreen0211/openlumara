"""
Self-contained unit test for paged chat history in channels/webui/channel.py:
  - /api/chat/{id}?tail=N sends only the newest N turns, with turn_offset = how many
    older turns were left out; ?from=<message index> sends everything from that turn on
  - /api/chat/{id}/turns?before=<message index>&limit=N is the next page up
  - without a paging parameter the whole history is sent, as before
  - /api/commands lists the slash commands for the composer's suggestions, only the
    public ones for a user who can't run admin commands

Like test_settings_save.py, it injects a stand-in `core` module into sys.modules and
drives the real FastAPI app through TestClient (login off, so the global context is used).
Grouping is the REAL core/turns.py TurnCollector.

Run:  venv\\Scripts\\python tests\\test_chat_paging.py
"""
import contextvars
import importlib.util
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

_config_mod = types.ModuleType("core.config")
_config_mod.config = {}
_config_mod.default_config = {}

_core_mod = types.ModuleType("core")
_core_mod.debug = False
_core_mod.log = lambda category, msg: None
_core_mod.detail_error = lambda e: str(e)
_core_mod.get_path = lambda p: os.path.abspath(p)
_core_mod.current_user = contextvars.ContextVar("current_user", default=None)
_core_mod.config = _config_mod
sys.modules["core"] = _core_mod

_channel_mod = types.ModuleType("core.channel")
_channel_mod.Channel = type("Channel", (), {})
_core_mod.channel = _channel_mod

_config_mod.get = lambda key, default=None: {"core": {"cmd_prefix": "/"}}.get(key, default)

_commands_mod = types.ModuleType("core.commands")
_commands_mod.Commands = type("Commands", (), {"PUBLIC_COMMANDS": ("new", "clear")})
_commands_mod.get_commands = lambda modules=None: {
    "core": {"/new": "starts a new session", "": "", "/restart": "restarts the server",
             "/chat rename <name>": "renames current chat"},
    "notes": {"/clear": "dupe name from a module"},
}
_core_mod.commands = _commands_mod

_spec = importlib.util.spec_from_file_location("ol_turns_paging_test", os.path.join(ROOT, "core", "turns.py"))
turns_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(turns_mod)

_spec = importlib.util.spec_from_file_location("ol_webui_paging_test", os.path.join(ROOT, "channels", "webui", "channel.py"))
webui_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(webui_mod)


class _FakeMessages:
    def __init__(self, data):
        self.data = data
        self.version = 0
        self._turns_cache = None

    async def get(self):
        return self.data


class _FakeChat:
    def __init__(self, history):
        self.data = [{"id": "c1", "title": "long chat", "category": "general"}]
        self._current = 0
        self.messages = _FakeMessages(history)

    def _find_index(self, chat_id):
        return 0 if chat_id == "c1" else None

    def get_all(self):
        return list(self.data)

    def get_categories(self):
        return sorted({c.get("category") or "general" for c in self.data})

    async def get_messages(self, chat_id):
        return self.messages if chat_id == "c1" else None


class _FakeChannel:
    def __init__(self, tmp_dir, history):
        self.name = "webui"
        self.config = _FakeConfig({"require_login": False, "login_lifetime": 30})
        self.assets_path = tmp_dir
        self.path = tmp_dir
        self.context = types.SimpleNamespace(chat=_FakeChat(history))
        self.turncollector = turns_mod.TurnCollector()
        self.manager = types.SimpleNamespace(modules={})
        self.admin = True

    def _commands_authorized_for(self, username):
        return self.admin

    async def group_messages(self, messages):
        return await self.turncollector.group_messages(messages)

    def log(self, *args, **kwargs):
        pass

    def _get_session_secret(self):
        return "test-session-secret"


class _FakeConfig:
    def __init__(self, values):
        self._values = dict(values)

    def get(self, key, default=None):
        return self._values.get(key, default)


def _history(exchanges):
    """user/assistant pairs: turn 2k starts at message 2k"""
    history = []
    for i in range(exchanges):
        history.append({"role": "user", "content": f"q{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})
    return history


@unittest.skipIf(TestClient is None, "fastapi test client not installed")
class ChatPagingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_paging_test_")
        self.channel = _FakeChannel(self.tmp, _history(50))  # 100 turns, messages 0..99
        self.client = TestClient(await webui_mod.create_fastapi(self.channel), follow_redirects=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _chat(self, url):
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["success"], body)
        return body["data"]

    def test_tail_sends_newest_turns(self):
        chat = self._chat("/api/chat/c1?tail=30")
        self.assertEqual(len(chat["turn_history"]), 30)
        self.assertEqual(chat["turn_offset"], 70)
        self.assertEqual(chat["turn_history"][0]["first_message_index"], 70)
        self.assertEqual(chat["turn_history"][-1]["first_message_index"], 99)

    def test_from_keeps_everything_already_shown(self):
        chat = self._chat("/api/chat/c1?from=40")
        self.assertEqual(chat["turn_history"][0]["first_message_index"], 40)
        self.assertEqual(len(chat["turn_history"]), 60)
        self.assertEqual(chat["turn_offset"], 40)

    def test_no_parameter_sends_everything(self):
        chat = self._chat("/api/chat/c1")
        self.assertEqual(len(chat["turn_history"]), 100)
        self.assertEqual(chat["turn_offset"], 0)

    def test_current_chat_is_paged_too(self):
        chat = self._chat("/api/chat/current?tail=5")
        self.assertEqual(len(chat["turn_history"]), 5)
        self.assertEqual(chat["turn_offset"], 95)

    def test_summary_replaces_several_sidebar_requests(self):
        self.channel.context.chat.data[0]["token_usage"] = 12
        self.channel.context.chat.data.append({
            "id": "c2", "title": "unread", "category": "work", "updated": "2026-12-05T12:00:00Z",
            "token_usage": 7, "metadata": {"unread": True},
            "messages": [{"role": "user", "content": "big"}],
        })
        summary = self._chat("/api/chats/summary?limit=1")
        self.assertTrue(summary["has_more"])
        self.assertEqual([c["id"] for c in summary["messages"]], ["c1"])
        self.assertNotIn("messages", summary["messages"][0])
        self.assertEqual(summary["messages"][0]["token_usage"], 12)
        self.assertEqual(summary["categories"], ["general", "work"])
        self.assertEqual(summary["category_counts"], {"general": 1, "work": 1})
        self.assertEqual(summary["unread_counts"], {"work": 1})

        filtered = self._chat("/api/chats/summary?limit=50&category=work")
        self.assertFalse(filtered["has_more"])
        self.assertEqual(filtered["messages"][0]["metadata"], {"unread": True})
        self.assertEqual(filtered["messages"][0]["token_usage"], 7)
        self.assertEqual(filtered["category_counts"], {"general": 1, "work": 1})

    def test_older_page(self):
        page = self._chat("/api/chat/c1/turns?before=70&limit=20")
        indices = [t["first_message_index"] for t in page["turns"]]
        self.assertEqual(indices, list(range(50, 70)))
        self.assertEqual(page["turn_offset"], 50)

        last = self._chat("/api/chat/c1/turns?before=10&limit=20")
        self.assertEqual([t["first_message_index"] for t in last["turns"]], list(range(10)))
        self.assertEqual(last["turn_offset"], 0)

    def test_unknown_chat(self):
        self.assertFalse(self.client.get("/api/chat/nope/turns?before=5").json()["success"])

    def test_commands_for_admin(self):
        listed = self._chat("/api/commands")
        self.assertEqual(listed["prefix"], "/")
        usages = [c["usage"] for c in listed["commands"]]
        self.assertEqual(usages, ["/new", "/restart", "/chat rename <name>", "/clear"])
        rename = listed["commands"][2]
        self.assertEqual((rename["name"], rename["group"]), ("chat", "core"))

    def test_commands_for_regular_user_are_public_only(self):
        self.channel.admin = False
        usages = [c["usage"] for c in self._chat("/api/commands")["commands"]]
        self.assertEqual(usages, ["/new", "/clear"])


if __name__ == "__main__":
    unittest.main()
