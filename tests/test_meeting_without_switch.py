"""
Tests for meeting-targeted writes and deferred on_chat_switch hooks:
  - a meeting marker can be appended to a chat while another chat is viewed,
    with no view switch / chat_switched broadcast
  - a busy chat's exit hook waits for its queue to drain, then sees the final
    history; hooks are dropped when the chat is deleted

Reuses the standalone harness from test_webui_concurrent_runs.py.
Run:  venv\\Scripts\\python tests\\test_meeting_without_switch.py
"""
import asyncio
import shutil
import tempfile
import unittest

from test_webui_concurrent_runs import DATA_DIR, FakeChannel, webui_mod


class DeferChannel(FakeChannel):
    def should_defer_chat_switch(self, old_id):
        return bool(self.websocket_manager and self.websocket_manager.has_runs("u", old_id))

    def defer_chat_switch(self, old_id, new_id, old_messages):
        self.websocket_manager.defer_chat_switch("u", old_id, new_id, old_messages)


class Recorder:
    def __init__(self):
        self.calls = []

    async def on_chat_switch(self, old_id, new_id, old_messages, old_metadata):
        self.calls.append((old_id, new_id, [m.get("content") for m in old_messages]))


class MeetingAndDeferredTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_meeting_defer_")
        self.channel = DeferChannel()
        uctx = await self.channel._get_user_context("u")
        self.channel.context = uctx
        self.uctx = uctx
        self.chat_a = await uctx.chat.new(title="A")
        self.chat_b = await uctx.chat.new(title="B")
        self.recorder = Recorder()
        self.channel.manager.modules = {"recorder": self.recorder}
        self.manager = webui_mod.WebSocketManager(self.channel)
        self.channel.websocket_manager = self.manager
        self.events = []

        async def record(message, username=None, admins_only=False):
            self.events.append(dict(message))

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

    async def test_meeting_marker_targets_chat_without_switch(self):
        await self.uctx.chat.load(self.chat_b)
        viewed = self.uctx.chat.get("id")
        history = await self.uctx.chat.get_messages(self.chat_a)
        await history.add({
            "role": "user",
            "content": "New meeting",
            "_metadata": {"signal": "MEETING_CUTOFF"},
        })
        self.assertEqual(self.uctx.chat.get("id"), viewed)
        self.assertEqual([m["content"] for m in await history.get()], ["New meeting"])
        self.assertFalse(any(e.get("type") == "chat_switched" for e in self.events))

    async def test_transcript_run_and_normal_chat_run_coexist_without_view_switch(self):
        await self.uctx.chat.load(self.chat_b)
        viewed = self.uctx.chat.get("id")

        # normal chat run starts first
        await self.manager.start_stream(
            self.channel, self.chat_b, "normal", ws_username="u",
            run_id="normal-run", sid="sid-1", client_id="tab-1",
        )
        # meeting transcript is pinned to the meeting chat, exactly as
        # meets._sendTranscript() queues it
        await self.manager.start_stream(
            self.channel, self.chat_a,
            "Meeting: QA\n<transcript>hello team</transcript>",
            ws_username="u", run_id="meeting-run", sid="sid-1", client_id="tab-1",
        )

        self.assertTrue(await self._wait(
            lambda: len([e for e in self.events if e.get("type") == "run_started"]) == 2))
        self.assertEqual(
            {(e["run_id"], e["chat_id"]) for e in self.events if e.get("type") == "run_started"},
            {("normal-run", self.chat_b), ("meeting-run", self.chat_a)},
        )
        self.assertEqual(self.uctx.chat.get("id"), viewed)
        self.assertEqual(len(self.manager.chat_workers), 2)
        self.assertFalse(any(e.get("type") == "chat_switched" for e in self.events))

        self.channel.gates["normal"].set()
        self.channel.gates["Meeting: QA\n<transcript>hello team</transcript>"].set()
        self.assertTrue(await self._wait(lambda: not self.manager.runs))
        history_a = await self.uctx.chat.get_messages(self.chat_a)
        history_b = await self.uctx.chat.get_messages(self.chat_b)
        self.assertIn("reply:normal", [m["content"] for m in await history_b.get()])
        self.assertIn("reply:Meeting: QA\n<transcript>hello team</transcript>",
                      [m["content"] for m in await history_a.get()])

    async def test_deferred_hook_fires_after_busy_chat_drains(self):
        await self.uctx.chat.load(self.chat_a)
        self.recorder.calls.clear()
        await self.manager.start_stream(
            self.channel, self.chat_a, "A", ws_username="u",
            run_id="run-a", sid="sid-1", client_id="tab",
        )
        self.assertTrue(await self._wait(
            lambda: any(e.get("type") == "run_started" for e in self.events)))
        await self.uctx.chat.new(title="C")
        self.assertEqual(self.recorder.calls, [])
        self.assertIn(("u", self.chat_a), self.manager.deferred_switches)

        self.channel.gates["A"].set()
        self.assertTrue(await self._wait(lambda: not self.manager.runs))
        self.assertTrue(await self._wait(lambda: len(self.recorder.calls) == 1))
        old_id, new_id, contents = self.recorder.calls[0]
        self.assertEqual(old_id, self.chat_a)
        self.assertEqual(new_id, self.uctx.chat.get("id"))
        self.assertIn("reply:A", contents)

    async def test_deleted_chat_drops_its_deferred_hook(self):
        await self.uctx.chat.load(self.chat_a)
        self.recorder.calls.clear()
        await self.manager.start_stream(
            self.channel, self.chat_a, "A", ws_username="u",
            run_id="run-a", sid="sid-1", client_id="tab",
        )
        self.assertTrue(await self._wait(
            lambda: any(e.get("type") == "run_started" for e in self.events)))
        await self.uctx.chat.new(title="C")
        self.assertIn(("u", self.chat_a), self.manager.deferred_switches)

        # chat_delete cancels the runs and drops the pending hook before delete()
        self.manager.deferred_switches.pop(("u", self.chat_a), None)
        await self.manager.cancel_chat_runs("u", self.chat_a)
        await self.uctx.chat.delete(self.chat_a)
        self.assertTrue(await self._wait(lambda: not self.manager.runs))
        await asyncio.sleep(0.05)
        # the view pointer may move and fire its own hook, but the deleted
        # chat's postponed hook must be gone
        self.assertTrue(all(old_id != self.chat_a for old_id, _, _ in self.recorder.calls))


if __name__ == "__main__":
    unittest.main(verbosity=2)
