"""
Self-contained tests for per-chat canonical histories:

  - title and timestamp writes from a background run land in the run's chat,
    not in whichever chat the WebUI happens to be viewing
  - Chat.get_messages() caches one canonical Messages per chat id and returns
    None for unknown ids
  - the explicit `messages = None` deletion sentinel is preserved

Run:  venv\\Scripts\\python tests\\test_messages_chat_id.py
"""
import asyncio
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
DATA_DIR = {"path": None}


def _fake_get(section=None, key=None, default=None):
    if section == "model" and key == "dynamic_tool_loading":
        return True
    if section == "core":
        return {"auto_resume_chats": False}
    return default if default is not None else {}


_core = types.ModuleType("core")
_core.debug = False
_core.log = lambda *a, **k: None
_core.detail_error = lambda e: f"{type(e).__name__}: {e}"
_core.get_data_path = lambda subpath=None, user=None: (
    os.path.join(DATA_DIR["path"], subpath) if subpath else DATA_DIR["path"])
_core.sandbox_path = lambda base, name: os.path.join(base, name)
_core.config = types.SimpleNamespace(get=_fake_get)
_core.current_user = contextvars.ContextVar("current_user", default=None)
_core.current_execution = contextvars.ContextVar("current_execution", default=None)
sys.modules["core"] = _core


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *rel.split("/")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_core.storage = _load("ol_chatid_storage", "core/storage.py")
_core.messages = _load("ol_chatid_messages", "core/messages.py")
_core.chat = _load("ol_chatid_chat", "core/chat.py")
_core.context = _load("ol_chatid_context", "core/context.py")


class FakeToolLoader:
    def reset_for_new_chat(self):
        pass

    def restore_chat_tools(self):
        pass


class FakeContext:
    async def get_total_tokens(self):
        return 0


class FakeChannel:
    name = "chatid"

    def __init__(self):
        self.tool_loader = FakeToolLoader()
        self.context = FakeContext()
        self.manager = types.SimpleNamespace(modules={})

    def log(self, *a, **k):
        pass

    def _extract_content(self, message):
        return message.get("content", "")

    def should_defer_chat_switch(self, old_id):
        return False

    def defer_chat_switch(self, old_id, new_id, old_messages):
        pass


class MessagesChatIdTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_chatid_")
        self.channel = FakeChannel()
        self.chat = _core.chat.Chat(self.channel)
        self.a = await self.chat.new(title="New chat")
        self.b = await self.chat.new(title="New chat")  # viewed chat
        self.history_a = await self.chat.get_messages(self.a)
        self.history_b = await self.chat.get_messages(self.b)

    async def asyncTearDown(self):
        await asyncio.sleep(0.2)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _activate_a(self):
        execution = _core.context.ExecutionContext(
            chat=self.chat, channel=self.channel, username=None,
            chat_id=self.a, messages=self.history_a,
        )
        return _core.current_execution.set(execution)

    async def test_cache_is_canonical_per_chat_id(self):
        self.assertIs(await self.chat.get_messages(self.a), self.history_a)
        self.assertIs(await self.chat.get_messages(self.b), self.history_b)
        self.assertIsNone(await self.chat.get_messages("UNKNOWN_ID"))

    async def test_cache_is_bounded_but_keeps_view_and_pinned_chats(self):
        self.chat.MESSAGES_CACHE_MAX = 2
        self.chat.pin_messages(self.a)
        c = await self.chat.new(title="C")
        d = await self.chat.new(title="D")
        await self.chat.get_messages(c)
        await self.chat.get_messages(d)

        self.assertLessEqual(len(self.chat._messages_cache), 2)
        self.assertIn(self.a, self.chat._messages_cache)   # pinned by a run
        self.assertIn(d, self.chat._messages_cache)        # current view

    async def test_title_and_timestamp_follow_the_execution_chat(self):
        index_a = self.chat._find_index(self.a)
        index_b = self.chat._find_index(self.b)
        old_timestamp_a = self.chat.data[index_a]["updated"]
        old_timestamp_b = self.chat.data[index_b]["updated"]
        token = self._activate_a()
        try:
            await self.history_a.add({"role": "user", "content": "from background A"})
            await self.history_a.save()
        finally:
            _core.current_execution.reset(token)

        self.assertEqual(self.chat.data[index_a]["title"], "from background A")
        self.assertEqual(self.chat.data[index_b]["title"], "New chat")
        self.assertNotEqual(self.chat.data[index_a]["updated"], old_timestamp_a)
        self.assertEqual(self.chat.data[index_b]["updated"], old_timestamp_b)
        self.assertEqual([m["content"] for m in self.history_a.data], ["from background A"])
        self.assertEqual(list(self.history_b.data), [])

    async def test_explicit_none_sentinel(self):
        token = self._activate_a()
        try:
            self.chat.messages = None
            self.assertIs(self.chat.messages, self.history_a)
        finally:
            _core.current_execution.reset(token)
        self.assertIsNone(self.chat.messages)


if __name__ == "__main__":
    unittest.main(verbosity=2)
