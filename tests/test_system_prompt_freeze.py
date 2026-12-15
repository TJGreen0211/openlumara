"""
Self-contained tests for the frozen system prompt (Chat.get_system_prompt, upstream
3bfb1004 with the fork's changes).

The system prompt is the first thing in every request, so when a tool call changes what
a module puts in it (docs_save adds a doc to the docs listing, a new job joins the
scheduler's list...) a prompt-caching server processes the whole conversation again.
So it is a snapshot per chat, built again only at a turn's first request, and only for a
new day, saved settings or a different character.
(The tools list stays the same too: tests/test_tool_bridge.py.)

Uses the REAL core/storage.py, core/messages.py and core/chat.py
with a fake `core` package, so the app is never bootstrapped.

Run:  venv\\Scripts\\python tests\\test_system_prompt_freeze.py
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
CONFIG = {"core": {"auto_resume_chats": False},
          "model": {"dynamic_tool_loading": True, "preloaded_modules": ["memory"]}}
EXECUTION = {"current": None}


def _config_get(*keys, default=None):
    if len(keys) == 2 and isinstance(keys[1], dict):
        # chat.py calls get("core", {}) with a positional default
        keys, default = keys[:1], keys[1]
    node = CONFIG
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


_core_mod = types.ModuleType("core")
_core_mod.debug = False
_core_mod.log = lambda category, msg: None
_core_mod.detail_error = lambda e: f"{type(e).__name__}: {e}"
_core_mod.get_data_path = lambda subpath=None, user=None: (
    os.path.join(DATA_DIR["path"], subpath) if subpath else DATA_DIR["path"])
_core_mod.sandbox_path = lambda base, name: os.path.join(base, name)
_core_mod.config = types.SimpleNamespace(get=_config_get)
_core_mod.current_execution = contextvars.ContextVar("current_execution", default=None)
_core_mod.current_user = contextvars.ContextVar("current_user", default=None)
_core_mod.context = types.SimpleNamespace(get_execution=lambda **kwargs: EXECUTION["current"])
sys.modules["core"] = _core_mod


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *rel.split("/")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_core_mod.storage = _load("ol_storage_freeze_under_test", "core/storage.py")
_core_mod.messages = _load("ol_messages_freeze_under_test", "core/messages.py")
chat_mod = _load("ol_chat_freeze_under_test", "core/chat.py")


class FakeManager:
    """builds the prompt from state a tool call can change, like the docs listing"""
    def __init__(self):
        self.modules = {}
        self.docs = []
        self.builds = 0

    async def get_system_prompt(self):
        self.builds += 1
        if getattr(self, "empty", False):
            return ""
        return "You are helpful.\n# Docs\n" + "\n".join(f"- {d}" for d in self.docs)


class FakeChannel:
    name = "test"

    def __init__(self):
        self.manager = FakeManager()
        self.tool_loader = types.SimpleNamespace(reset_for_new_chat=lambda: None, restore_chat_tools=lambda: None)
        self.context = types.SimpleNamespace(get_total_tokens=self._zero)
        self.logs = []

    @staticmethod
    async def _zero():
        return 0

    def should_defer_chat_switch(self, old_id):
        return False

    def defer_chat_switch(self, old_id, new_id, old_messages):
        pass

    def log(self, category, message):
        self.logs.append((category, message))

    def log_error(self, message, error=None):
        self.logs.append(("error", message))

    async def save(self):
        pass


class FrozenSystemPromptTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="openlumara_sysprompt_")
        EXECUTION["current"] = None
        self.channel = FakeChannel()
        self.manager = self.channel.manager
        self.chat = chat_mod.Chat(self.channel)
        self.chat_id = await self.chat.new()

    async def asyncTearDown(self):
        EXECUTION["current"] = None
        # let debounced message/index saves land before deleting the folder
        await asyncio.sleep(0.4)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    async def test_a_tool_call_changing_module_state_keeps_the_prompt(self):
        first = await self.chat.get_system_prompt()
        self.manager.docs.append("recipes.md: Recipes")  # docs_save, mid tool loop
        self.assertEqual(await self.chat.get_system_prompt(), first)
        self.manager.docs[0] = "recipes.md: Pancake recipes"  # the AI description lands
        self.assertEqual(await self.chat.get_system_prompt(), first)
        self.assertEqual(self.manager.builds, 1)

    async def test_each_chat_has_its_own_frozen_prompt(self):
        a_prompt = await self.chat.get_system_prompt()
        self.manager.docs.append("new.md")
        b = await self.chat.new()  # the view moves to B
        b_prompt = await self.chat.get_system_prompt()
        self.assertIn("new.md", b_prompt)

        # a run in chat A while the view shows B still gets A's prompt
        messages = await self.chat.get_messages(self.chat_id)
        EXECUTION["current"] = types.SimpleNamespace(chat_id=self.chat_id, messages=messages)
        self.assertEqual(await self.chat.get_system_prompt(), a_prompt)
        EXECUTION["current"] = None
        self.assertEqual(await self.chat.get_system_prompt(), b_prompt)
        self.assertEqual(self.chat.get("id"), b)

    async def test_switching_back_to_a_chat_keeps_its_prompt(self):
        # a run may still be going in it: rebuilding mid-loop would undo the freeze
        await self.chat.get_system_prompt()
        other = await self.chat.new()
        self.manager.docs.append("new.md")
        await self.chat.load(self.chat_id)
        self.assertNotIn("new.md", await self.chat.get_system_prompt())
        self.assertNotEqual(other, self.chat_id)

    async def test_a_new_turn_keeps_it_while_nothing_it_depends_on_changed(self):
        # what the AI saves itself (a doc, a memory) it already sees in the chat
        first = await self.chat.get_system_prompt(new_turn=True)
        self.manager.docs.append("new.md")
        self.assertEqual(await self.chat.get_system_prompt(new_turn=True), first)
        self.assertEqual(self.manager.builds, 1)

    async def test_saved_settings_build_it_again_at_the_next_turn(self):
        first = await self.chat.get_system_prompt(new_turn=True)
        self.manager.docs.append("new.md")
        chat_mod.refresh_system_prompts()
        self.assertEqual(await self.chat.get_system_prompt(), first)  # never mid-loop
        self.assertIn("new.md", await self.chat.get_system_prompt(new_turn=True))

    async def test_a_change_the_user_made_elsewhere_builds_it_again_at_the_next_turn(self):
        # a memory deleted in the panel, a doc uploaded, memory_forget
        first = await self.chat.get_system_prompt(new_turn=True)
        self.manager.docs.append("new.md")
        chat_mod.refresh_user_system_prompts("someone else")
        self.assertEqual(await self.chat.get_system_prompt(new_turn=True), first)
        chat_mod.refresh_user_system_prompts(None)  # this chat's owner: the global data/
        self.assertEqual(await self.chat.get_system_prompt(), first)  # never mid-loop
        self.assertIn("new.md", await self.chat.get_system_prompt(new_turn=True))

    async def test_a_new_day_builds_it_again(self):
        first = await self.chat.get_system_prompt(new_turn=True)
        self.manager.docs.append("new.md")
        original = chat_mod.Chat.__dict__["_today"]
        chat_mod.Chat._today = staticmethod(lambda: "2099-01-01")
        try:
            self.assertEqual(await self.chat.get_system_prompt(), first)
            self.assertIn("new.md", await self.chat.get_system_prompt(new_turn=True))
        finally:
            chat_mod.Chat._today = original

    async def test_a_character_change_builds_it_again(self):
        await self.chat.get_system_prompt(new_turn=True)
        self.manager.docs.append("new.md")
        self.chat.get("metadata")["character"] = "Ada"
        self.assertIn("new.md", await self.chat.get_system_prompt(new_turn=True))

    async def test_an_empty_prompt_is_kept_for_the_turn_too(self):
        self.manager.empty = True
        self.assertEqual(await self.chat.get_system_prompt(new_turn=True), "")
        await self.chat.get_system_prompt()
        self.assertEqual(self.manager.builds, 1)

    async def test_clear_and_delete_forget_it(self):
        await self.chat.get_system_prompt()
        await self.chat.clear()
        self.assertNotIn(self.chat_id, self.chat._system_prompts)

        await self.chat.get_system_prompt()
        await self.chat.delete(self.chat_id)
        self.assertNotIn(self.chat_id, self.chat._system_prompts)

    async def test_the_cache_is_bounded(self):
        self.chat.SYSTEM_PROMPTS_MAX = 3
        for _ in range(5):
            await self.chat.new()
            await self.chat.get_system_prompt()
        self.assertEqual(len(self.chat._system_prompts), 3)
        self.assertIn(self.chat.get("id"), self.chat._system_prompts)

    async def test_without_a_loaded_chat_it_is_built_each_time(self):
        self.chat._current = None
        self.chat._messages = None
        await self.chat.get_system_prompt()
        await self.chat.get_system_prompt()
        self.assertEqual(self.manager.builds, 2)


if __name__ == "__main__":
    unittest.main()
