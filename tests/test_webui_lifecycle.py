"""
Tests for WebUI run lifecycle ownership and save flushing:

  - logout (sid) cancels only that login session's runs
  - user deletion cancels all of that user's runs and flushes every cached
    history, not just the viewed chat
  - shutdown cancels every run

Reuses the standalone harness from test_webui_concurrent_runs.py.
Run:  venv\\Scripts\\python tests\\test_webui_lifecycle.py
"""
import asyncio
import json
import os
import shutil
import tempfile
import unittest

from test_webui_concurrent_runs import DATA_DIR, FakeChannel, webui_mod


class WebuiLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_webui_life_")
        self.channel = FakeChannel()
        uctx = await self.channel._get_user_context("u")
        self.channel.context = uctx
        self.uctx = uctx
        self.chat_a = await uctx.chat.new(title="A")
        self.chat_b = await uctx.chat.new(title="B")
        self.manager = webui_mod.WebSocketManager(self.channel)
        self.channel.websocket_manager = self.manager
        self.events = []

        async def record(message, username=None, admins_only=False):
            self.events.append((username, dict(message)))

        self.manager.broadcast = record

    async def asyncTearDown(self):
        await self.manager.cancel_all_runs()
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    async def _wait(self, predicate, timeout=2):
        for _ in range(int(timeout / 0.01)):
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return False

    async def _start(self, chat_id, run_id, sid, message):
        await self.manager.start_stream(
            self.channel, chat_id, message, ws_username="u",
            run_id=run_id, sid=sid, client_id="tab",
        )

    async def test_sid_cancel_only_affects_one_login(self):
        await self._start(self.chat_a, "run-a", "sid-a", "A")
        await self._start(self.chat_b, "run-b", "sid-b", "B")
        self.assertTrue(await self._wait(
            lambda: len([m for _, m in self.events if m.get("type") == "run_started"]) == 2))
        await self.manager.cancel_sid_runs("sid-a")
        self.assertIsNone(self.manager.runs.get(("u", "run-a")))
        self.assertIsNotNone(self.manager.runs.get(("u", "run-b")))
        self.channel.gates["B"].set()
        await self._wait(lambda: not self.manager.runs)

    async def test_user_cancel_and_flush_every_cached_history(self):
        history_a = await self.uctx.chat.get_messages(self.chat_a)
        history_b = await self.uctx.chat.get_messages(self.chat_b)
        await self._start(self.chat_a, "run-a", "sid-1", "A")
        await self._start(self.chat_b, "run-b", "sid-2", "B")
        self.assertTrue(await self._wait(lambda: len(self.manager.runs) == 2))

        await self.manager.cancel_user_runs("u")
        self.assertFalse(self.manager.runs)

        # debounced writes from both chats must reach disk before the folder goes
        await history_a.add({"role": "user", "content": "keep A"})
        await history_b.add({"role": "user", "content": "keep B"})
        await self.uctx.chat.flush_pending_saves()

        def read(chat_id):
            path = os.path.join(DATA_DIR["path"], "chats", "webui", "history", f"{chat_id}.json")
            with open(path, encoding="utf-8") as f:
                return json.load(f)

        self.assertIn("keep A", [m["content"] for m in read(self.chat_a)])
        self.assertIn("keep B", [m["content"] for m in read(self.chat_b)])

    async def test_shutdown_cancels_all_remaining_runs(self):
        await self._start(self.chat_a, "run-a", "sid-1", "A")
        await self._start(self.chat_b, "run-b", "sid-2", "B")
        self.assertTrue(await self._wait(lambda: len(self.manager.runs) == 2))
        await self.manager.cancel_all_runs()
        self.assertFalse(self.manager.runs)
        self.assertTrue(any(msg.get("reason") == "shutdown" for _, msg in self.events))

    async def test_command_tasks_are_cancelled_by_lifecycle(self):
        gate = asyncio.Event()
        task = asyncio.create_task(gate.wait())
        self.manager.register_command("u", "sid-1", "cmd-1", task)
        await asyncio.sleep(0)
        await self.manager.cancel_sid_commands("sid-1")
        self.assertTrue(task.cancelled())
        self.assertEqual(self.manager.command_tasks, {})

    async def test_deferred_hooks_are_purged_for_a_user(self):
        self.manager.defer_chat_switch("u", self.chat_a, self.chat_b, [])
        self.manager.defer_chat_switch("other", self.chat_a, self.chat_b, [])
        self.manager.purge_deferred("u")
        self.assertEqual(list(self.manager.deferred_switches), [("other", self.chat_a)])

    async def test_discarding_user_context_cancels_in_flight_creation(self):
        webui = webui_mod.Webui.__new__(webui_mod.Webui)
        webui.user_contexts = {}
        webui._context_tasks = {}
        gate = asyncio.Event()

        async def create():
            await gate.wait()
            webui.user_contexts["u"] = object()

        task = asyncio.create_task(create())
        webui._context_tasks["u"] = task
        await asyncio.sleep(0)
        await webui._discard_user_context("u")
        self.assertTrue(task.cancelled())
        self.assertEqual(webui.user_contexts, {})

    async def test_delete_chat_cancels_running_and_queued_runs_drops_deferred_hook(self):
        calls = []

        class Recorder:
            async def on_chat_switch(self, old_id, new_id, old_messages, old_metadata):
                calls.append(old_id)

        self.channel.manager.modules = {"recorder": Recorder()}
        await self._start(self.chat_a, "run-a", "sid-1", "A")
        await self._start(self.chat_a, "run-queued", "sid-1", "queued-text")
        await self._start(self.chat_b, "run-b", "sid-1", "B")
        self.assertTrue(await self._wait(
            lambda: len([m for _, m in self.events if m.get("type") == "run_started"]) == 2))

        # chat_delete pops the pending hook before cancelling, then deletes
        self.manager.defer_chat_switch("u", self.chat_a, self.chat_b, [])
        self.manager.deferred_switches.pop(("u", self.chat_a), None)
        await self.manager.cancel_chat_runs("u", self.chat_a)

        self.assertIsNone(self.manager.runs.get(("u", "run-a")))
        self.assertIsNone(self.manager.runs.get(("u", "run-queued")))
        self.assertIsNotNone(self.manager.runs.get(("u", "run-b")))
        self.assertNotIn(self.chat_a, calls)

        await self.uctx.chat.delete(self.chat_a)
        self.channel.gates["B"].set()
        await self._wait(lambda: not self.manager.runs)
        await asyncio.sleep(0.05)
        self.assertNotIn(self.chat_a, calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
