"""
Self-contained tests for the WebUI run registry (channels/webui/channel.py):

  - two chats run at once and a view switch does not cancel either
  - stop/delete are scoped by chat and (username, run_id)
  - same-chat sends queue behind one worker; cancelling a queued run returns
    the unsent text in run_cancelled
  - resume reports every active owned run

The real WebSocketManager is loaded with a fake `core` package and a fake
channel, so no server, browser or LLM is involved.

Run:  venv\\Scripts\\python tests\\test_webui_concurrent_runs.py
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
sys.path.insert(0, ROOT)  # channel.py imports channels.webui.* (as upstream does)
DATA_DIR = {"path": None}


def _fake_get(section=None, key=None, default=None):
    if section == "model" and key == "dynamic_tool_loading":
        return True
    if section == "core":
        return {"auto_resume_chats": False}
    return default if default is not None else {}


_core = types.ModuleType("core")
_core.debug = False
_core.debug_stream = False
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


_core.storage = _load("ol_wcon_storage", "core/storage.py")
_core.messages = _load("ol_wcon_messages", "core/messages.py")
_core.chat = _load("ol_wcon_chat", "core/chat.py")
_core.context = _load("ol_wcon_context", "core/context.py")
_core.tool_loader = _load("ol_wcon_tool_loader", "core/tool_loader.py")


class _BaseChannel:
    pass


_core.channel = types.SimpleNamespace(Channel=_BaseChannel)
_core.modules = types.SimpleNamespace(get_name=lambda cls: "webui")
_core.api = types.ModuleType("core.api")
_core.api.APIClient = lambda manager: types.SimpleNamespace()
sys.modules["core.api"] = _core.api

webui_mod = _load("ol_webui_concurrent_under_test", "channels/webui/channel.py")
_core.scheduler = types.SimpleNamespace(CHECKINS_CATEGORY="Check-ins")
_ws_manager_path = os.path.join(ROOT, "channels", "webui", "ws_manager.py")
if os.path.isfile(_ws_manager_path):
    webui_mod.WebSocketManager = _load(
        "ol_webui_ws_manager_under_test", "channels/webui/ws_manager.py").WebSocketManager


class TestContext(_core.context.Context):
    async def get_total_tokens(self):
        return 0


class FakeTurnCollector:
    async def group_stream(self, source):
        async for item in source:
            yield item


class FakeToolLoader:
    def __init__(self, channel):
        self.channel = channel
        self.view_tools = ["view"]

    @property
    def active_names(self):
        execution = _core.context.get_execution(channel=self.channel)
        return execution.active_names if execution is not None else self.view_tools

    @active_names.setter
    def active_names(self, value):
        execution = _core.context.get_execution(channel=self.channel)
        if execution is not None:
            execution.active_names = value
        else:
            self.view_tools = value

    def reset_for_new_chat(self):
        self.active_names = ["baseline"]

    def restore_chat_tools(self):
        pass


class FakeChannel:
    name = "webui"

    def __init__(self):
        self.manager = types.SimpleNamespace(modules={}, API=_core.api.APIClient(None))
        self.user_contexts = {}
        self._context_tasks = {}
        self.turncollector = FakeTurnCollector()
        self.tool_loader = FakeToolLoader(self)
        self.gates = {}
        self.seen_tools = []
        self.active_channel_calls = 0
        self.logs = []
        self.context = None
        self.websocket_manager = None

    async def _get_user_context(self, username):
        uctx = self.user_contexts.get(username)
        if uctx is None:
            uctx = TestContext(self, username=username)
            self.context = uctx  # Chat.new() reads token usage through it
            await uctx.chat.new()
            self.user_contexts[username] = uctx
        return uctx

    def _commands_authorized_for(self, username):
        return True

    async def _set_as_active_channel(self):
        self.active_channel_calls += 1

    def should_defer_chat_switch(self, old_id):
        return bool(self.websocket_manager and self.websocket_manager.has_runs(_core.current_user.get(), old_id))

    def defer_chat_switch(self, old_id, new_id, old_messages):
        pass

    def log(self, *args):
        self.logs.append(args)

    async def send_stream(self, message, files=None, commands_authorized=False, cancel_token=None):
        # runs resolve this through their execution context, not the view
        self.seen_tools.append(list(self.tool_loader.active_names))
        if message == "FAIL":
            # what the api does when it can't answer (eg. no connection set up)
            yield {"type": "token", "content": {"type": "error", "content": "no API"}}
            return
        if message == "COMPRESS":
            # automatic compression adds its cutoff and summary before the user's message,
            # after send_stream announced it
            yield {"type": "token", "content": {"type": "compressing", "content": message}}
            history = self.context.chat.messages
            await history.add({"_metadata": {"signal": "SUMMARIZATION_CUTOFF"}})
            await history.add({"role": "assistant", "content": "summary"})
            await history.add({"role": "user", "content": message}, cmd=True)
            index = len(await history.get()) - 1
            yield {"type": "token", "content": {"type": "user_message", "content": message, "index": index}}
            yield {"type": "token", "content": {"type": "content", "content": "reply"}}
            # and compressing mid-reply hands over the summary as its own segment
            yield {"type": "token", "content": {"type": "compressing", "content": ""}}
            yield {"type": "token", "content": {"type": "summary", "content": "mid summary"}}
            return
        await self.context.chat.messages.add({"role": "assistant", "content": f"reply:{message}"})
        yield {"type": "token", "content": {"type": "user_message", "content": message, "index": 0}}
        yield {"type": "token", "content": {"type": "content", "content": "reply"}}
        gate = self.gates.setdefault(message, asyncio.Event())
        await gate.wait()
        if cancel_token is not None and cancel_token.is_set():
            raise asyncio.CancelledError()

    @property
    def context(self):
        return self._context

    @context.setter
    def context(self, value):
        self._context = value


class WebuiConcurrentRunsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_webui_runs_")
        self.channel = FakeChannel()
        self.uctx = await self.channel._get_user_context("u")
        self.channel.context = self.uctx
        self.chat_a = await self.uctx.chat.new(title="A")
        self.chat_b = await self.uctx.chat.new(title="B")
        self.manager = webui_mod.WebSocketManager(self.channel)
        self.channel.websocket_manager = self.manager
        self.events = []

        async def record(message, username=None, admins_only=False):
            self.events.append((username, dict(message)))

        self.manager.broadcast = record
        self.sent = []
        self.manager.send = lambda websocket, message: self.sent.append(dict(message))

    async def asyncTearDown(self):
        await self.manager.cancel_all_runs()
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _events(self, event_type):
        return [msg for _, msg in self.events if msg.get("type") == event_type]

    async def _wait(self, predicate, timeout=2):
        for _ in range(int(timeout / 0.01)):
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return False

    async def _start(self, chat_id, run_id, message=None):
        return await self.manager.start_stream(
            self.channel, chat_id, message or run_id, ws_username="u",
            run_id=run_id, sid="sid-1", client_id="tab-1",
        )

    async def test_two_chats_run_concurrently_and_switch_does_not_cancel(self):
        await self._start(self.chat_a, "run-a", "A")
        await self._start(self.chat_b, "run-b", "B")
        self.assertTrue(await self._wait(lambda: len(self._events("run_started")) == 2))
        self.assertEqual(len(self.manager.chat_workers), 2)
        self.assertEqual(len(self.manager.runs), 2)

        # a view switch touches only the view pointer
        await self.uctx.chat.load(self.chat_a)
        self.assertEqual(len(self.manager.runs), 2)
        self.assertTrue(all(run["status"] == "running" for run in self.manager.runs.values()))

        await self.manager.stop("u", "run-a", reason="stop button")
        self.assertEqual(self.manager.runs.get(("u", "run-a")), None)
        self.assertTrue(await self._wait(lambda: len(self._events("run_cancelled")) == 1))
        self.assertIsNotNone(self.manager.runs.get(("u", "run-b")))

        self.channel.gates["B"].set()
        self.assertTrue(await self._wait(lambda: not self.manager.runs))
        self.assertEqual(len(self._events("run_cancelled")), 1)
        self.assertEqual(len(self._events("stream_complete")), 1)

    async def test_user_message_index_follows_automatic_compression(self):
        # the client hides history from the run's index on: it must be where the
        # user's message landed, after the cutoff and summary
        await self._start(self.chat_a, "run-c", "COMPRESS")
        self.assertTrue(await self._wait(lambda: len(self._events("stream_complete")) == 1))
        added = self._events("user_message_added")[0]
        confirmed = self._events("user_message_confirmed")[0]
        self.assertEqual(added["message"]["index"], 2)
        self.assertEqual(confirmed["index"], 2)
        self.assertEqual(self._events("stream_complete")[0]["index"], 2)

    async def test_compressing_is_announced_without_confirming_the_message(self):
        # the "compressing" notice comes before the user's message lands: it must not
        # confirm the message at the index it was sent with, and the summary that
        # follows reaches the client as a turn segment, not a token
        await self._start(self.chat_a, "run-c", "COMPRESS")
        self.assertTrue(await self._wait(lambda: len(self._events("stream_complete")) == 1))
        kinds = [
            (e["type"], (e.get("content") or {}).get("type"))
            for _, e in self.events
            if e.get("run_id") == "run-c" and e["type"] in ("token", "user_message_added", "user_message_confirmed")
        ]
        self.assertEqual(kinds[0], ("token", "compressing"))
        self.assertEqual(kinds[1], ("user_message_added", None))
        self.assertEqual(kinds.count(("user_message_confirmed", None)), 1)
        self.assertEqual(self._events("user_message_confirmed")[0]["index"], 2)
        self.assertIn(("token", "compressing"), kinds[2:])
        self.assertNotIn(("token", "summary"), kinds)
        self.assertEqual(self._events("stream_complete")[0]["state"], "processing_tools")

    async def test_a_failed_run_reports_its_error_to_on_done(self):
        # scheduled tasks record this as the job's last status
        done = []
        await self.manager.start_stream(self.channel, self.chat_a, "FAIL", ws_username="u",
                                        run_id="run-f", on_done=done.append)
        self.assertTrue(await self._wait(lambda: len(done) == 1))
        self.assertEqual(done[0]["error"], "no API")

        await self.manager.start_stream(self.channel, self.chat_b, "OK", ws_username="u",
                                        run_id="run-ok", on_done=done.append)
        self.assertTrue(await self._wait(lambda: len(self._events("run_started")) == 2))
        self.channel.gates["OK"].set()
        self.assertTrue(await self._wait(lambda: len(done) == 2))
        self.assertNotIn("error", done[1])
        self.assertEqual(done[1]["final_status"], "done")

    async def test_run_tools_are_initialized_under_execution_scope(self):
        self.channel.tool_loader.view_tools = ["view"]
        await self._start(self.chat_a, "run-a", "A")
        self.assertTrue(await self._wait(lambda: len(self._events("run_started")) == 1))
        self.assertEqual(self.channel.seen_tools, [["baseline"]])
        self.assertEqual(self.channel.tool_loader.view_tools, ["view"])
        self.channel.gates["A"].set()
        await self._wait(lambda: not self.manager.runs)

    async def test_run_enqueued_from_completion_event_is_not_stranded(self):
        queued_second = False

        async def record(message, username=None, admins_only=False):
            nonlocal queued_second
            self.events.append(dict(message))
            if (message.get("type") == "stream_complete"
                    and message.get("run_id") == "run-1" and not queued_second):
                queued_second = True
                await self.manager.start_stream(
                    self.channel, self.chat_a, "second", ws_username="u",
                    run_id="run-2", sid="sid-1", client_id="tab-1",
                )

        self.manager.broadcast = record
        await self._start(self.chat_a, "run-1", "first")
        self.assertTrue(await self._wait(
            lambda: any(e.get("run_id") == "run-1" and e.get("type") == "run_started"
                        for e in self.events)))
        self.channel.gates["first"].set()
        self.assertTrue(await self._wait(lambda: "second" in self.channel.gates))
        self.channel.gates["second"].set()
        self.assertTrue(await self._wait(lambda: not self.manager.runs))
        self.assertEqual(len([e for e in self.events if e.get("type") == "stream_complete"]), 2)

    async def test_stop_during_setup_prevents_the_run_from_starting(self):
        original = self.uctx.chat.get_messages
        entered = asyncio.Event()
        gate = asyncio.Event()

        async def slow_get_messages(chat_id):
            entered.set()
            await gate.wait()
            return await original(chat_id)

        self.uctx.chat.get_messages = slow_get_messages
        try:
            await self._start(self.chat_a, "run-a", "A")
            self.assertTrue(await self._wait(lambda: entered.is_set()))
            await self.manager.stop("u", "run-a", reason="during setup")
            gate.set()
            await asyncio.sleep(0.05)
            self.assertEqual(self._events("run_started"), [])
            self.assertEqual(self.manager.runs, {})
        finally:
            gate.set()
            self.uctx.chat.get_messages = original

    async def test_stopping_a_follow_up_stops_the_call_the_user_allowed(self):
        # a scheduled follow-up runs the allowed call first: Stop (or deleting the chat,
        # which stops its runs and waits) must stop it, and the reply must never start
        entered, stopped = asyncio.Event(), []

        async def allowed_call(channel):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.append(True)
                raise
        done = []
        await self.manager.start_stream(self.channel, self.chat_a, "FOLLOW", ws_username="u", run_id="run-f",
                                        sid="sid-1", client_id="tab-1", before=allowed_call, on_done=done.append)
        self.assertTrue(await self._wait(lambda: entered.is_set()))
        await self.manager.cancel_chat_runs("u", self.chat_a)
        # stop() waited for the call to stop: nothing of the run is left to write
        self.assertEqual(stopped, [True])
        self.assertTrue(await self._wait(lambda: done))
        self.assertEqual(done[0]["final_status"], "cancelled")
        self.assertEqual(len(self._events("run_cancelled")), 1)
        self.assertEqual(self.channel.seen_tools, [], "the reply never started")
        self.assertEqual(self.manager.runs, {})

    async def test_same_chat_sends_queue_and_queued_cancel_returns_text(self):
        await self._start(self.chat_a, "run-1", "first")
        await self._start(self.chat_a, "run-2", "second")
        self.assertTrue(await self._wait(lambda: len(self._events("run_started")) == 1))
        self.assertEqual(len(self.manager.chat_workers), 1)
        queued = [e for e in self._events("run_queued")]
        self.assertEqual([e["position"] for e in queued], [1, 2])

        self.assertTrue(await self.manager.stop("u", "run-2", reason="queued stop"))
        cancelled = self._events("run_cancelled")[-1]
        self.assertEqual(cancelled["content"], "second")
        self.assertEqual(cancelled["run_id"], "run-2")

        self.channel.gates["first"].set()
        self.assertTrue(await self._wait(lambda: not self.manager.runs))
        self.assertEqual(len(self._events("run_started")), 1)

    async def test_stop_is_owned_by_username(self):
        await self._start(self.chat_a, "run-owned", "owned")
        self.assertTrue(await self._wait(lambda: len(self._events("run_started")) == 1))
        self.assertFalse(await self.manager.stop("someone-else", "run-owned"))
        self.assertIsNotNone(self.manager.runs.get(("u", "run-owned")))
        self.channel.gates["owned"].set()
        await self._wait(lambda: not self.manager.runs)

    async def test_cancel_chat_runs_leaves_other_chats_alone(self):
        await self._start(self.chat_a, "run-a", "A")
        await self._start(self.chat_b, "run-b", "B")
        await self._wait(lambda: len(self._events("run_started")) == 2)
        await self.manager.cancel_chat_runs("u", self.chat_a)
        self.assertIsNone(self.manager.runs.get(("u", "run-a")))
        self.assertIsNotNone(self.manager.runs.get(("u", "run-b")))
        self.channel.gates["B"].set()
        await self._wait(lambda: not self.manager.runs)

    async def test_run_waits_for_a_slash_command_in_the_same_chat(self):
        # /compress or /clear rewriting the history must finish before a new run
        # appends to it; commands in other chats don't hold anything up
        gate = asyncio.Event()
        command = asyncio.create_task(gate.wait())
        self.manager.register_command("u", "sid-1", "cmd-1", command, chat_id=self.chat_a)

        await self._start(self.chat_a, "run-a", "A")
        await self._start(self.chat_b, "run-b", "B")
        self.assertTrue(await self._wait(
            lambda: any(e.get("run_id") == "run-b" for e in self._events("run_started"))))
        await asyncio.sleep(0.05)
        self.assertFalse(any(e.get("run_id") == "run-a" for e in self._events("run_started")))

        gate.set()
        self.assertTrue(await self._wait(
            lambda: any(e.get("run_id") == "run-a" for e in self._events("run_started"))))
        self.channel.gates["A"].set()
        self.channel.gates["B"].set()
        await self._wait(lambda: not self.manager.runs)

    async def test_queued_run_waiting_on_a_command_can_be_stopped(self):
        gate = asyncio.Event()
        command = asyncio.create_task(gate.wait())
        self.manager.register_command("u", "sid-1", "cmd-1", command, chat_id=self.chat_a)
        await self._start(self.chat_a, "run-a", "A")
        await asyncio.sleep(0.02)
        self.assertTrue(await self.manager.stop("u", "run-a", reason="stop button"))
        gate.set()
        await asyncio.sleep(0.05)
        self.assertEqual(self._events("run_started"), [])
        self.assertEqual(self.manager.runs, {})

    async def test_stop_reaches_a_running_slash_command(self):
        command = asyncio.create_task(asyncio.Event().wait())
        self.manager.register_command("u", "sid-1", "cmd-1", command, chat_id=self.chat_a)
        # the stop button names the command's run id
        self.assertTrue(await self.manager.stop("u", "cmd-1", self.chat_a, reason="stop button"))
        await asyncio.gather(command, return_exceptions=True)
        self.assertTrue(command.cancelled())

        # typed /stop only knows the chat; another user can't stop it
        other = asyncio.create_task(asyncio.Event().wait())
        self.manager.register_command("u", "sid-1", "cmd-2", other, chat_id=self.chat_b)
        self.assertFalse(self.manager._stop_command("someone-else", chat_id=self.chat_b))
        self.assertTrue(self.manager._stop_command("u", chat_id=self.chat_b))
        await asyncio.gather(other, return_exceptions=True)
        self.assertTrue(other.cancelled())

    async def test_resume_and_duplicate_run_ids(self):
        await self._start(self.chat_a, "run-a", "A")
        await self._wait(lambda: len(self._events("run_started")) == 1)
        await self._start(self.chat_a, "run-b", "queued-text")
        self.manager.send_resume(object(), "u")
        snapshots = [m for m in self.sent if m["type"] == "stream_resume"]
        by_id = {m["run_id"]: m for m in snapshots}
        self.assertEqual(set(by_id), {"run-a", "run-b"})
        self.assertEqual(by_id["run-a"]["status"], "running")
        self.assertEqual(by_id["run-b"]["status"], "queued")

        self.assertIsNone(await self._start(self.chat_a, "run-a", "duplicate"))
        self.assertTrue(any(e.get("error") == "Duplicate run_id" for e in self._events("error")))
        self.channel.gates["A"].set()
        await self._wait(lambda: not self.manager.runs)


class _WelcomeState(dict):
    saves = 0

    def save(self):
        self.saves += 1


class CheckinsWelcomeTest(unittest.IsolatedAsyncioTestCase):
    """the Check-ins welcome chat (Webui.checkins_welcome): made once, stays gone once
    the user deletes it or turns it off, and comes back when turned on again"""

    async def asyncSetUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_webui_welcome_")
        self.channel = FakeChannel()
        self.uctx = await self.channel._get_user_context("u")
        self.state = _WelcomeState()
        self.module = types.SimpleNamespace(
            config={"checkins_welcome": True}, _welcome_text=lambda: "Here's what I can do.")
        self.broadcasts = []
        self.cancelled = []

        async def broadcast(message, username=None, admins_only=False):
            self.broadcasts.append((username, message))

        async def cancel_chat_runs(username, chat_id):
            self.cancelled.append((username, chat_id))

        # Webui's welcome methods on a stand-in for the channel
        self.webui = types.SimpleNamespace(
            manager=types.SimpleNamespace(
                modules={"scheduler": self.module},
                scheduler=types.SimpleNamespace(welcome_state=lambda owner: self.state)),
            websocket_manager=types.SimpleNamespace(broadcast=broadcast, cancel_chat_runs=cancel_chat_runs))
        self.webui._welcome_available = lambda: webui_mod.Webui._welcome_available(self.webui)
        self.webui._checkins_welcome = (
            lambda owner, uctx, enable: webui_mod.Webui._checkins_welcome(self.webui, owner, uctx, enable))

    async def asyncTearDown(self):
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    async def _ensure(self, enable=None):
        return await webui_mod.Webui.checkins_welcome(self.webui, "u", self.uctx, enable)

    def _view(self):
        return webui_mod.Webui.welcome_view(self.webui, "u", self.uctx)

    async def test_made_once_in_check_ins_and_marked_unread(self):
        self.assertTrue(await self._ensure())
        chat_id = self.state["chat_id"]
        chat = self.uctx.chat.data[self.uctx.chat._find_index(chat_id)]
        self.assertEqual(chat["category"], "Check-ins")
        self.assertTrue(chat["metadata"]["unread"])
        messages = await self.uctx.chat.get_messages(chat_id)
        self.assertEqual([m["content"] for m in await messages.get()], ["Here's what I can do."])
        self.assertIn(("u", {"type": "chat_metadata_updated", "id": chat_id, "created": True}), self.broadcasts)
        self.assertIn("Check-ins", self.uctx.chat.get_categories())

        self.assertFalse(await self._ensure())
        self.assertEqual(len(self.uctx.chat.data), 2)  # the user's first chat and the welcome
        self.assertEqual(self._view(), {"available": True, "enabled": True, "chat_id": chat_id})

    async def test_two_tabs_loading_at_once_make_one_welcome(self):
        # creating a chat waits on storage; let the requests interleave there
        create = self.uctx.chat.create

        async def slow_create(**kwargs):
            await asyncio.sleep(0.01)
            return await create(**kwargs)
        self.uctx.chat.create = slow_create
        made = await asyncio.gather(self._ensure(), self._ensure(), self._ensure())
        self.assertEqual(sorted(made), [False, False, True])
        welcomes = [c for c in self.uctx.chat.data if (c.get("metadata") or {}).get("checkins_welcome")]
        self.assertEqual(len(welcomes), 1)

    async def test_check_ins_then_meetings_are_pinned_under_general(self):
        await self.uctx.chat.create(category="Work")
        await self.uctx.chat.create(category="Meetings")
        await self.uctx.chat.create(category="Archive")
        await self._ensure()
        self.assertEqual(self.uctx.chat.get_categories(), ["general", "Check-ins", "Meetings", "Work", "Archive"])

    async def test_meetings_only_shows_while_it_has_chats(self):
        self.assertNotIn("Meetings", self.uctx.chat.get_categories())
        first = await self.uctx.chat.create(category="Meetings")
        second = await self.uctx.chat.create(category="Meetings")
        self.assertIn("Meetings", self.uctx.chat.get_categories())
        # moving every meeting somewhere else takes the category away
        await self.uctx.chat.set("category", "Work", index=self.uctx.chat._find_index(first))
        self.assertIn("Meetings", self.uctx.chat.get_categories())
        await self.uctx.chat.set("category", "general", index=self.uctx.chat._find_index(second))
        self.assertEqual(self.uctx.chat.get_categories(), ["general", "Work"])

    async def test_a_deleted_welcome_stays_gone(self):
        await self._ensure()
        await self.uctx.chat.delete(self.state["chat_id"])
        self.assertFalse(await self._ensure())
        self.assertFalse(await self._ensure())
        self.assertTrue(self.state["dismissed"])
        self.assertNotIn("Check-ins", self.uctx.chat.get_categories())
        self.assertEqual(self._view(), {"available": True, "enabled": False, "chat_id": None})

    async def test_the_switch_deletes_it_and_brings_it_back(self):
        await self._ensure()
        chat_id = self.state["chat_id"]
        self.assertFalse(await self._ensure(enable=False))
        self.assertIsNone(self.uctx.chat._find_index(chat_id))
        self.assertEqual(self.cancelled, [("u", chat_id)])
        self.assertFalse(await self._ensure())

        self.assertTrue(await self._ensure(enable=True))
        self.assertIsNotNone(self.uctx.chat._find_index(self.state["chat_id"]))
        self.assertFalse(self.state["dismissed"])

    async def test_not_made_when_the_admin_turned_it_off(self):
        self.module.config["checkins_welcome"] = False
        self.assertFalse(await self._ensure())
        self.assertNotIn("Check-ins", self.uctx.chat.get_categories())
        self.assertFalse(self._view()["available"])
        # and not when the scheduler module is off
        self.module.config["checkins_welcome"] = True
        self.webui.manager.modules = {}
        self.assertFalse(await self._ensure())


class FakeScheduler:
    """records finish_run() as core.scheduler.Scheduler would get it"""

    def __init__(self):
        self.finished = []
        self.parked = {}
        self.announced = []

    def finish_run(self, owner, run_id, status, result=None, job_id=None, chat_id=None):
        self.finished.append((owner, run_id, status, result))
        return True

    def parked_for_run(self, owner, run_id):
        return self.parked.get(run_id)

    def announce(self, owner, result):
        self.announced.append((owner, result))


class ScheduledWebui(FakeChannel):
    """the real Webui.scheduled_task on a fake channel: the task's message goes in, the
    reply comes once `gate` opens"""
    scheduled_task = webui_mod.Webui.scheduled_task
    _scheduled_task_done = webui_mod.Webui._scheduled_task_done
    _scheduled_reply = staticmethod(webui_mod.Webui._scheduled_reply)
    _scheduled_result = webui_mod.Webui._scheduled_result

    def __init__(self):
        super().__init__()
        self.manager.scheduler = FakeScheduler()
        self.gate = asyncio.Event()
        self.unread = []
        self.chat_id = None
        self.reply_text = "Two urgent:   the Acme invoice\nand Sam's call."

    async def _scheduled_chat(self, job):
        return self.user_contexts["u"], self.chat_id

    async def _scheduled_unread(self, owner, uctx, chat_id):
        self.unread.append((owner, chat_id))

    async def send_stream(self, message, files=None, commands_authorized=False, cancel_token=None):
        history = _core.context.get_execution(channel=self).messages
        await history.add({"role": "user", "content": message})
        index = len(await history.get()) - 1
        yield {"type": "token", "content": {"type": "user_message", "content": message, "index": index}}
        if message == "FAIL":
            yield {"type": "token", "content": {"type": "error", "content": "the model server didn't answer"}}
            return
        await self.gate.wait()
        await history.add({"role": "assistant", "content": self.reply_text})
        yield {"type": "token", "content": {"type": "content", "content": "Two urgent"}}


class ScheduledTaskResultTest(unittest.IsolatedAsyncioTestCase):
    """Webui.scheduled_task: the run's end records status, excerpt and unread, also when it
    ends after the scheduler stopped waiting (plan phase 1, item 2)"""

    async def asyncSetUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_webui_sched_")
        self._saved = dict(vars(_core.scheduler))
        real = _load("ol_wcon_scheduler", "core/scheduler.py")
        for name in ("STILL_RUNNING", "QUIET", "is_quiet", "excerpt", "NEEDS_APPROVAL", "approval_summary"):
            setattr(_core.scheduler, name, getattr(real, name))
        _core.scheduler.RUN_WAIT_SECONDS = 0.2
        self.webui = ScheduledWebui()
        uctx = await self.webui._get_user_context("u")
        self.webui.context = uctx
        self.webui.chat_id = await uctx.chat.new(title="Inbox check")
        self.manager = webui_mod.WebSocketManager(self.webui)
        self.webui.websocket_manager = self.manager

        self.broadcasts = []

        async def record(message, username=None, admins_only=False):
            self.broadcasts.append((username, message))

        self.manager.broadcast = record
        self.job = {"id": "job1", "owner": "u", "title": "Inbox check"}

    def _results(self):
        return [(user, m) for user, m in self.broadcasts if m.get("type") == "scheduled_result"]

    async def asyncTearDown(self):
        await self.manager.cancel_all_runs()
        vars(_core.scheduler).clear()
        vars(_core.scheduler).update(self._saved)
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    async def _until(self, predicate, timeout=2):
        for _ in range(int(timeout / 0.01)):
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return False

    async def test_a_run_that_ends_in_time_reports_its_reply(self):
        self.webui.gate.set()
        outcome = await self.webui.scheduled_task(self.job, "TASK", [], run_id="r1")
        self.assertEqual(outcome["status"], "done")
        self.assertTrue(outcome["result"].startswith("Two urgent"))
        self.assertEqual(self.webui.unread, [("u", self.webui.chat_id)])
        self.assertEqual([f[:3] for f in self.webui.manager.scheduler.finished], [("u", "r1", "done")])

    async def test_a_long_run_still_lands_its_result_after_the_wait(self):
        outcome = await self.webui.scheduled_task(self.job, "TASK", [], run_id="r2")
        self.assertEqual(outcome, "still running")
        self.assertEqual(self.webui.unread, [])
        self.webui.gate.set()
        self.assertTrue(await self._until(lambda: self.webui.manager.scheduler.finished))
        (owner, run_id, status, result), = self.webui.manager.scheduler.finished
        self.assertEqual((owner, run_id, status), ("u", "r2", "done"))
        self.assertIn("Acme invoice", result)
        self.assertEqual(self.webui.unread, [("u", self.webui.chat_id)])

    async def test_a_quiet_run_stays_in_the_chat_without_a_dot(self):
        self.webui.reply_text = "NOTHING_NEW"
        self.webui.gate.set()
        outcome = await self.webui.scheduled_task(self.job, "TASK", [], run_id="r4")
        self.assertEqual(outcome, {"status": "quiet", "result": None})
        self.assertEqual(self.webui.unread, [])
        self.assertEqual([f[2] for f in self.webui.manager.scheduler.finished], ["quiet"])
        history = await self.webui.user_contexts["u"].chat.get_messages(self.webui.chat_id)
        reply = (await history.get())[-1]
        self.assertEqual((reply["content"], reply["_metadata"].get("quiet")), ("NOTHING_NEW", True))

    async def test_a_failed_run_is_never_quiet(self):
        outcome = await self.webui.scheduled_task(self.job, "FAIL", [], run_id="r5")
        self.assertTrue(outcome["status"].startswith("error"))
        self.assertEqual(self.webui.unread, [("u", self.webui.chat_id)])

    async def test_a_result_tells_the_owners_tabs(self):
        # phase 3: the toast and the browser notification. Only the owner's sockets get it,
        # its tag is the run id, and the excerpt is there for the in-app toast
        self.webui.gate.set()
        await self.webui.scheduled_task(self.job, "TASK", [], run_id="r6")
        (user, message), = self._results()
        self.assertEqual(user, "u")
        self.assertEqual((message["run_id"], message["job_id"], message["title"], message["status"],
                          message["chat_id"]), ("r6", "job1", "Inbox check", "done", self.webui.chat_id))
        self.assertEqual(message["excerpt"], "Two urgent: the Acme invoice and Sam's call.")
        # phase 6: modules (Web Push) hear of it too, without what the run found
        (owner, announced), = self.webui.manager.scheduler.announced
        self.assertEqual(owner, "u")
        self.assertEqual(announced, {k: message[k] for k in ("run_id", "job_id", "title", "status", "chat_id",
                                                             "approval_id")})
        self.assertNotIn("excerpt", announced)

    async def test_a_run_that_waits_for_the_users_ok_says_so(self):
        # phase 5: the run stopped at a call that waits; the card, unread dot and
        # notification say it needs the user's OK, with the request's id for Review
        self.webui.manager.scheduler.parked["r10"] = {
            "id": "appr-1", "tool": "http_get", "reason": "send a web request", "args": {"url": "https://x.example"}}
        self.webui.gate.set()
        outcome = await self.webui.scheduled_task(self.job, "TASK", [], run_id="r10")
        self.assertEqual(outcome, {"status": "needs approval",
                                   "result": "Wants to send a web request: http_get https://x.example"})
        (owner, run_id, status, result), = self.webui.manager.scheduler.finished
        self.assertEqual((run_id, status), ("r10", "needs approval"))
        (_, message), = self._results()
        self.assertEqual((message["status"], message["approval_id"]), ("needs approval", "appr-1"))
        self.assertEqual(len(self.webui.unread), 1)

    async def test_a_quiet_run_tells_nobody(self):
        self.webui.reply_text = "NOTHING_NEW"
        self.webui.gate.set()
        await self.webui.scheduled_task(self.job, "TASK", [], run_id="r7")
        self.assertEqual(self._results(), [])

    async def test_a_failure_is_announced_as_failed(self):
        await self.webui.scheduled_task(self.job, "FAIL", [], run_id="r8")
        (_, message), = self._results()
        self.assertEqual(message["status"], "error")

    async def test_a_late_result_is_announced_when_it_lands(self):
        self.assertEqual(await self.webui.scheduled_task(self.job, "TASK", [], run_id="r9"), "still running")
        self.assertEqual(self._results(), [])
        self.webui.gate.set()
        self.assertTrue(await self._until(lambda: self._results()))
        self.assertEqual(self._results()[0][1]["run_id"], "r9")

    async def test_a_reminder_is_announced_with_its_run(self):
        pushed = []

        async def push(message, username=None, chat_id=None):
            pushed.append((username, chat_id, message))
        self.webui.push = push
        self.webui.scheduled_message = types.MethodType(webui_mod.Webui.scheduled_message, self.webui)
        self.webui._scheduled_result = types.MethodType(webui_mod.Webui._scheduled_result, self.webui)
        reminder = {**self.job, "kind": "reminder", "text": "take the pills"}
        await self.webui.scheduled_message(reminder, "Reminder: take the pills", run_id="r10")
        (_, message), = self._results()
        self.assertEqual((message["run_id"], message["status"], message["excerpt"]), ("r10", "done", "take the pills"))
        # a calendar note comes without a run: it still gets an id for the tag
        await self.webui.scheduled_message(self.job, "Calendar: dentist", run_id=None)
        self.assertTrue(self._results()[1][1]["run_id"])

    async def test_an_expired_request_is_announced_as_expired_on_its_run(self):
        pushed = []

        async def push(message, username=None, chat_id=None):
            pushed.append(message)
        self.webui.push = push
        self.webui.scheduled_message = types.MethodType(webui_mod.Webui.scheduled_message, self.webui)
        self.webui._scheduled_result = types.MethodType(webui_mod.Webui._scheduled_result, self.webui)
        await self.webui.scheduled_message(self.job, "The request expired.", run_id="r12", status="expired")
        (_, message), = self._results()
        # the run that asked: its notification replaces the "Needs your OK" one
        self.assertEqual((message["run_id"], message["status"]), ("r12", "expired"))
        self.assertEqual(self.webui.manager.scheduler.announced[0][1]["status"], "expired")

    def test_only_someone_who_can_log_in_can_be_asked(self):
        can_ask = webui_mod.Webui.can_ask_approval
        login_on = types.SimpleNamespace(config={"require_login": True})
        self.assertTrue(can_ask(login_on, "alice"))
        # a job with no user, with login on: nobody can answer it
        self.assertFalse(can_ask(login_on, None))
        self.assertTrue(can_ask(types.SimpleNamespace(config={"require_login": False}), None))

    async def test_a_failed_run_reports_the_error(self):
        outcome = await self.webui.scheduled_task(self.job, "FAIL", [], run_id="r3")
        self.assertEqual(outcome["status"], "error: the model server didn't answer")
        self.assertEqual(outcome["result"], "the model server didn't answer")


class BuiltInCategoryTest(unittest.TestCase):
    """category_allowed(): what /api/chat/new and /api/chat/category accept"""

    allowed = staticmethod(webui_mod.category_allowed)

    def test_meetings_takes_meeting_rooms_only(self):
        self.assertTrue(self.allowed("Meetings", {"meeting_room": True}))
        self.assertFalse(self.allowed("Meetings", {}))
        self.assertFalse(self.allowed("Meetings", None))
        # a room that was ended is a plain chat again
        self.assertFalse(self.allowed("Meetings", {"meeting_room": False}))

    def test_check_ins_takes_job_chats_and_the_welcome(self):
        self.assertTrue(self.allowed("Check-ins", {"scheduled_job": "abc"}))
        self.assertTrue(self.allowed("Check-ins", {"checkins_welcome": True}))
        self.assertFalse(self.allowed("Check-ins", {"meeting_room": True}))

    def test_any_chat_can_go_to_general_or_its_own_categories(self):
        for metadata in ({}, {"meeting_room": True}, {"scheduled_job": "abc"}):
            self.assertTrue(self.allowed("general", metadata))
            self.assertTrue(self.allowed("Work", metadata))

    def test_built_in_names_are_reserved_in_any_capitalisation(self):
        for name in ("meetings", "MEETINGS", "check-ins", "General", "GENERAL"):
            self.assertFalse(self.allowed(name, {"meeting_room": True, "scheduled_job": "abc"}), name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
