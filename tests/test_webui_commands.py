"""
Tests for WebUI slash commands (channels/webui/channel.py execute_command):

  - commands are scoped by chat_id and receive commands_authorized
  - history-mutating commands cancel only the target chat's runs
  - view-switching commands run without an execution mask

Reuses the standalone harness from test_webui_concurrent_runs.py.
Run:  venv\\Scripts\\python tests\\test_webui_commands.py
"""
import asyncio
import unittest

from test_webui_concurrent_runs import (
    DATA_DIR, FakeChannel, _core, webui_mod,
)


class FakeCommands:
    def __init__(self, channel):
        self.channel = channel
        self.calls = []

    async def _extract_cmd(self, text):
        text = text.strip()
        if not text.startswith("/"):
            return None, None, []
        parts = text[1:].split()
        return "/", (parts[0] if parts else ""), parts[1:]

    def _check_if_temporary(self, cmd):
        return cmd in ("clear", "new", "stop")

    async def process_input(self, text, authorized=False):
        parts = text.strip()[1:].split()
        command, args = parts[0], parts[1:]
        self.calls.append((command, authorized, _core.current_execution.get()))
        if command == "new":
            await self.channel.context.chat.new()
        elif command == "chat" and len(args) > 1 and args[0] == "rename":
            await self.channel.context.chat.set("title", args[1])
        else:
            await self.channel.context.chat.messages.add({"role": "assistant", "content": f"result:{text}"})
        return "done"


class WebuiCommandsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        DATA_DIR["path"] = __import__("tempfile").mkdtemp(prefix="ol_webui_cmds_")
        self.channel = FakeChannel()
        uctx = await self.channel._get_user_context("u")
        self.channel.context = uctx
        self.chat_a = await uctx.chat.new(title="A")
        self.chat_b = await uctx.chat.new(title="B")
        self.channel.commands = FakeCommands(self.channel)
        self.manager = webui_mod.WebSocketManager(self.channel)
        self.channel.websocket_manager = self.manager
        self.events = []

        async def record(message, username=None, admins_only=False):
            self.events.append(dict(message))

        self.manager.broadcast = record

    async def asyncTearDown(self):
        await self.manager.cancel_all_runs()
        import shutil
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _events(self, event_type):
        return [e for e in self.events if e.get("type") == event_type]

    async def _wait(self, predicate, timeout=2):
        for _ in range(int(timeout / 0.01)):
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return False

    async def _run(self, chat_id, run_id, message):
        await self.manager.start_stream(
            self.channel, chat_id, message, ws_username="u",
            run_id=run_id, sid="sid-1", client_id="tab-1",
        )

    async def test_command_is_scoped_and_authorized(self):
        self.channel.tool_loader.view_tools = ["view"]
        await self._run(self.chat_a, "run-a", "A")
        self.assertTrue(await self._wait(lambda: len(self._events("run_started")) == 1))
        await webui_mod.execute_command(
            self.channel, self.manager, "/ping", self.chat_a, "u", "sid-1", "cmd-1", "tab-1")
        result = self._events("command_result")[-1]
        self.assertEqual(result["run_id"], "cmd-1")
        self.assertEqual(result["chat_id"], self.chat_a)
        self.assertEqual(result["reply"], "done")
        self.assertTrue(result["is_cmd"])
        self.assertEqual(self.channel.commands.calls[0][1], True)
        self.assertIsNotNone(self.channel.commands.calls[0][2])  # execution scoped
        self.assertEqual(self.channel.commands.calls[0][2].active_names, ["baseline"])
        self.assertEqual(self.channel.tool_loader.view_tools, ["view"])
        self.assertEqual(self.channel.active_channel_calls, 1)
        history_a = await self.channel.context.chat.get_messages(self.chat_a)
        self.assertEqual(
            [m["content"] for m in await history_a.get() if "content" in m],
            ["reply:A", "result:/ping"],
        )
        history_b = await self.channel.context.chat.get_messages(self.chat_b)
        self.assertEqual(len(await history_b.get()), 0)
        self.assertIsNotNone(self.manager.runs.get(("u", "run-a")))
        self.channel.gates["A"].set()
        await self._wait(lambda: not self.manager.runs)

    async def test_clear_command_cancels_only_target_chat(self):
        await self._run(self.chat_a, "run-a", "A")
        await self._run(self.chat_b, "run-b", "B")
        self.assertTrue(await self._wait(lambda: len(self._events("run_started")) == 2))
        await webui_mod.execute_command(
            self.channel, self.manager, "/clear", self.chat_a, "u", "sid-1", "cmd-2", "tab-1")
        self.assertIsNone(self.manager.runs.get(("u", "run-a")))
        self.assertIsNotNone(self.manager.runs.get(("u", "run-b")))
        self.channel.gates["B"].set()
        await self._wait(lambda: not self.manager.runs)

    async def test_view_switching_command_runs_without_execution_mask(self):
        before = self.channel.context.chat.get("id")
        await webui_mod.execute_command(
            self.channel, self.manager, "/new", before, "u", "sid-1", "cmd-3", "tab-1")
        command, authorized, execution = self.channel.commands.calls[0]
        self.assertEqual(command, "new")
        self.assertTrue(authorized)
        self.assertIsNone(execution)
        self.assertNotEqual(self.channel.context.chat.get("id"), before)
        switched = [e for e in self.events if e.get("type") == "chat_switched"]
        self.assertEqual(len(switched), 1)
        self.assertEqual(switched[0]["id"], self.channel.context.chat.get("id"))

    async def test_chat_rename_stays_scoped_to_command_chat(self):
        index_a = self.channel.context.chat._find_index(self.chat_a)
        index_b = self.channel.context.chat._find_index(self.chat_b)
        old_b = self.channel.context.chat.data[index_b]["title"]
        await webui_mod.execute_command(
            self.channel, self.manager, "/chat rename Renamed", self.chat_a,
            "u", "sid-1", "cmd-4", "tab-1",
        )
        self.assertEqual(self.channel.context.chat.data[index_a]["title"], "Renamed")
        self.assertEqual(self.channel.context.chat.data[index_b]["title"], old_b)
        self.assertIsNotNone(self.channel.commands.calls[0][2])


if __name__ == "__main__":
    unittest.main(verbosity=2)
