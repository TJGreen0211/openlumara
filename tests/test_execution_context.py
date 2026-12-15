"""
Self-contained tests for execution-scoped chat/tool resolution:

  - Chat.current / Chat.messages / Manager.tools / Context.cancel_token /
    Channel._tool_state resolve to the active run
  - executions are isolated by identity and fall back after being deactivated
    or after their chat is deleted
  - tasks spawned by a run inherit the context but stop using it once the run
    ends, and an anonymous WebUI run cannot capture a CLI context

Uses the real core chat/messages/context/tool_loader/channel/manager modules
with a fake `core` package, so the app is never bootstrapped.

Run:  venv\\Scripts\\python tests\\test_execution_context.py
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
    if section == "core" and key == "cmd_prefix":
        return "/"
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
_core.config = types.SimpleNamespace(
    get=_fake_get,
    ConfigManager=lambda *a, **k: types.SimpleNamespace(get=lambda *a2, **k2: {}),
)
_core.current_user = contextvars.ContextVar("current_user", default=None)
_core.current_execution = contextvars.ContextVar("current_execution", default=None)
_core.modules = types.SimpleNamespace(get_name=lambda cls: "test")
_core.api = types.ModuleType("core.api")
_core.api.APIClient = lambda manager: types.SimpleNamespace(connected=False)
sys.modules["core"] = _core
sys.modules["core.api"] = _core.api
# Manager() builds the core scheduler; nothing here runs jobs
_core.scheduler = types.SimpleNamespace(Scheduler=lambda manager: types.SimpleNamespace())


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *rel.split("/")))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


for module_name, path in (
    ("commands", "core/commands.py"),
    ("toolcalls", "core/toolcalls.py"),
    ("turns", "core/turns.py"),
):
    stub = types.ModuleType(f"core.{module_name}")
    if module_name == "commands":
        stub.Commands = lambda channel: types.SimpleNamespace()
    elif module_name == "toolcalls":
        stub.ToolcallManager = lambda channel: types.SimpleNamespace()
    else:
        stub.TurnCollector = lambda: types.SimpleNamespace()
    setattr(_core, module_name, stub)
    sys.modules[f"core.{module_name}"] = stub

_core.storage = _load("ol_exec_storage", "core/storage.py")
_core.messages = _load("ol_exec_messages", "core/messages.py")
_core.chat = _load("ol_exec_chat", "core/chat.py")
_core.context = _load("ol_exec_context", "core/context.py")
_core.tool_loader = _load("ol_exec_tool_loader", "core/tool_loader.py")
_core.channel = _load("ol_exec_channel", "core/channel.py")
sys.modules["modules"] = types.ModuleType("modules")
manager_mod = _load("ol_exec_manager", "core/manager.py")


class FakeChannel(_core.channel.Channel):
    def __init__(self, name="test"):
        # minimal setup: the real Channel's properties are what we are testing
        self.name = name
        self.manager = manager_mod.Manager(types.SimpleNamespace())
        self._default_context = None
        self.tool_loader = _core.tool_loader.ToolLoader(self)
        self._view_tool_state = {"name": None, "raw_args": "", "keys_state": {}}
        self.logs = []

    @property
    def context(self):
        return self._default_context

    def log(self, category, message):
        self.logs.append((category, message))

    def _extract_content(self, message):
        return message.get("content", "")


class TestContext(_core.context.Context):
    """Avoid an LLM round-trip just to initialize token_usage."""

    async def get_total_tokens(self):
        return 0


def _new_channel(name="test"):
    channel = FakeChannel(name)
    context = TestContext(channel, username=None)
    channel._default_context = context
    channel.manager.channel = channel
    return channel, context


class ExecutionContextTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_exec_context_")
        self.channel, self.context = _new_channel()
        self.chat = self.context.chat
        self.a = await self.chat.new(title="A")
        self.b = await self.chat.new(title="B")  # B is the viewed chat
        self.history_a = await self.chat.get_messages(self.a)
        self.history_b = await self.chat.get_messages(self.b)

    async def asyncTearDown(self):
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _execution(self, chat_id, messages, token=None):
        return _core.context.ExecutionContext(
            chat=self.chat, channel=self.channel, chat_id=chat_id,
            username=None, messages=messages, cancel_token=token,
        )

    async def test_runs_resolve_their_own_chat_and_tools(self):
        token_a = asyncio.Event()
        token_b = asyncio.Event()
        exec_a = self._execution(self.a, self.history_a, token_a)
        exec_a.active_tools = [{"function": {"name": "a_only"}}]
        exec_a.active_names = ["a_only"]
        exec_a.tool_state["name"] = "a_tool"
        token1 = _core.current_execution.set(exec_a)
        self.channel.manager.tools = exec_a.active_tools
        self.context.cancel_token = token_a
        self.assertEqual(self.chat.current, self.chat._find_index(self.a))
        self.assertIs(self.chat.messages, self.history_a)
        self.assertIs(self.context.cancel_token, token_a)
        self.assertEqual(self.channel._tool_state["name"], "a_tool")
        self.assertEqual(self.channel.manager.tool_names, ["a_only"])

        exec_b = self._execution(self.b, self.history_b, token_b)
        exec_b.active_tools = [{"function": {"name": "b_only"}}]
        exec_b.active_names = ["b_only"]
        exec_b.tool_state["name"] = "b_tool"
        token2 = _core.current_execution.set(exec_b)
        self.assertEqual(self.chat.current, self.chat._find_index(self.b))
        self.assertIs(self.chat.messages, self.history_b)
        self.assertIs(self.context.cancel_token, token_b)
        self.assertEqual(self.channel._tool_state["name"], "b_tool")
        self.assertEqual(self.channel.manager.tool_names, ["b_only"])

        # resetting the inner token must restore A, not the view state
        _core.current_execution.reset(token2)
        self.assertIs(self.chat.messages, self.history_a)
        self.assertEqual(self.channel._tool_state["name"], "a_tool")
        _core.current_execution.reset(token1)
        self.assertIs(self.chat.messages, self.chat._messages)
        self.assertEqual(self.channel._tool_state["name"], None)

    async def test_inactive_and_deleted_runs_fall_back_to_view(self):
        execution = self._execution(self.a, self.history_a)
        token = _core.current_execution.set(execution)
        self.assertIs(self.chat.messages, self.history_a)
        execution.active = False
        self.assertIs(self.chat.messages, self.chat._messages)
        execution.active = True
        index = self.chat._find_index(self.a)
        self.chat.data.pop(index)  # simulate deletion without touching the file
        self.assertIs(self.chat.messages, self.chat._messages)
        _core.current_execution.reset(token)

    async def test_explicit_none_suppresses_view_history(self):
        execution = self._execution(self.a, self.history_a)
        token = _core.current_execution.set(execution)
        self.chat.messages = None  # Chat.delete() sentinel
        self.assertIs(self.chat.messages, self.history_a)
        execution.active = False
        self.assertIsNone(self.chat.messages)
        _core.current_execution.reset(token)

    async def test_spawned_task_stops_using_run_context_after_it_ends(self):
        execution = self._execution(self.a, self.history_a)
        token = _core.current_execution.set(execution)
        observed = {}

        async def spawned():
            await wake.wait()
            observed["messages"] = self.chat.messages
            observed["execution"] = _core.context.get_execution(channel=self.channel)

        wake = asyncio.Event()
        task = asyncio.create_task(spawned())
        await asyncio.sleep(0)  # let the task inherit the context
        execution.active = False
        _core.current_execution.reset(token)
        wake.set()
        await task
        self.assertIs(observed["messages"], self.chat._messages)
        self.assertIsNone(observed["execution"])

    async def test_anonymous_webui_run_cannot_capture_cli_chat(self):
        other_channel, other_context = _new_channel("cli")
        other_chat = other_context.chat
        other_id = await other_chat.new(title="CLI")
        await other_chat.get_messages(other_id)
        execution = self._execution(self.a, self.history_a)
        token = _core.current_execution.set(execution)
        self.assertIs(other_chat.messages, other_chat._messages)
        self.assertIs(_core.context.get_execution(channel=other_channel), None)
        self.assertEqual(other_chat.current, other_chat._find_index(other_id))
        self.assertIs(self.chat.messages, self.history_a)
        _core.current_execution.reset(token)


class TurnStartTest(unittest.IsolatedAsyncioTestCase):
    """a turn's first request is the one that builds the chat's system prompt"""

    async def asyncSetUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_turn_start_")
        self.channel, self.context = _new_channel()

        async def connected():
            return True
        self.channel.manager.API = types.SimpleNamespace(
            connected=True, supports_developer_role=False, attempt_connect=connected)
        await self.context.chat.new(title="A")

    async def asyncTearDown(self):
        await asyncio.sleep(0.4)  # debounced saves
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    async def test_the_users_message_builds_the_system_prompt(self):
        chat = self.context.chat
        calls = []
        original = chat.get_system_prompt

        async def recording(new_turn=False):
            calls.append(new_turn)
            return await original(new_turn=new_turn)
        chat.get_system_prompt = recording
        result = await self.channel._send_preprocess("hello")
        self.assertEqual(result["type"], "ready", result)
        self.assertEqual(calls, [True])


if __name__ == "__main__":
    unittest.main(verbosity=2)
