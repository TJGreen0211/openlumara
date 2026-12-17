"""
WebSocket frame-level tests for channels/webui/channel.py:

  - typed /stop cancels the active run for the target chat without creating a
    chat message or a run of its own
  - resync sends one snapshot per owned run followed by resync_complete
  - chat-targeted mutations reject unknown chat ids instead of falling back to
    the viewed chat, and rename writes to the requested chat id

The real create_fastapi() WebSocket endpoint is driven through a fake socket.

Run:  venv\\Scripts\\python tests\\test_webui_ws_frames.py
"""
import asyncio
import importlib
import json
import os
import shutil
import tempfile
import types
import unittest

from test_webui_concurrent_runs import (
    DATA_DIR, FakeChannel, webui_mod,
)


def _upload_size_error_target():
    """Patch the canonical utils module after the split, or the old webui module."""
    try:
        utils = importlib.import_module("channels.webui.utils")
        if hasattr(utils, "upload_size_error"):
            return utils
    except Exception:
        pass
    return webui_mod


class FakeCommands:
    async def _extract_cmd(self, text):
        text = text.strip()
        if not text.startswith("/"):
            return None, None, []
        parts = text[1:].split()
        return "/", (parts[0] if parts else ""), parts[1:]


class FakeWebSocket:
    def __init__(self, messages, session=None):
        self.pending = list(messages)
        self.sent = []
        self.closed = False
        self.scope = {"session": session or {
            "authenticated": True, "username": "u", "_csrf": "sid-1"
        }}
        self.headers = {}
        self.query_params = {}
        self.client = types.SimpleNamespace(host="127.0.0.1")

    async def accept(self):
        pass

    async def close(self, code=None, reason=None):
        self.closed = True

    async def receive_text(self):
        if not self.pending:
            raise webui_mod.fastapi.WebSocketDisconnect()
        return json.dumps(self.pending.pop(0))

    def send_json(self, message):
        self.sent.append(message)


class WebuiWsFramesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        DATA_DIR["path"] = tempfile.mkdtemp(prefix="ol_ws_frames_")
        self.channel = FakeChannel()
        uctx = await self.channel._get_user_context("u")
        self.channel.context = uctx
        self.uctx = uctx
        self.chat_a = await uctx.chat.new(title="A")
        self.chat_b = await uctx.chat.new(title="B")
        self.channel.commands = FakeCommands()
        self.manager = webui_mod.WebSocketManager(self.channel)
        self.channel.websocket_manager = self.manager
        self.direct_sent = []
        self.manager.send = lambda websocket, message: self.direct_sent.append(dict(message))
        self.channel.config = types.SimpleNamespace(
            get=lambda key, default=None: (
                7 if key == "login_lifetime" else
                True if key == "require_login" else default
            ))
        self.channel.websocket_origin_allowed = lambda ws: True
        self.channel.login_attempts = {}
        self.channel.user_manager = types.SimpleNamespace(
            get_user=lambda name: None,
            is_session_valid=lambda username, epoch: True,
        )
        self.channel._get_session_secret = lambda: "test-session-secret"
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.channel.assets_path = os.path.join(root, "channels", "webui", "assets")
        self.channel.version = "test"
        self.channel._sw_version = "test"
        self.channel.templates = types.SimpleNamespace(TemplateResponse=lambda *a, **k: None)
        self.channel.group_history = lambda messages: messages
        self.app = await webui_mod.create_fastapi(self.channel)
        self.endpoint = next(
            route.endpoint for route in self.app.routes
            if getattr(route, "path", None) == "/ws"
        )
        self.events = []

        async def record(message, username=None, admins_only=False):
            self.events.append(dict(message))

        self.manager.broadcast = record

    async def asyncTearDown(self):
        await self.manager.cancel_all_runs()
        shutil.rmtree(DATA_DIR["path"], ignore_errors=True)

    def _events(self, event_type):
        return [e for e in self.events if e.get("type") == event_type]

    async def _wait(self, predicate, timeout=2):
        for _ in range(int(timeout / 0.01)):
            if predicate():
                return True
            await asyncio.sleep(0.01)
        return False

    async def _drive(self, messages):
        ws = FakeWebSocket(messages)
        await self.endpoint(ws)
        await self.manager.drain(timeout=1)
        return ws

    async def _start(self, chat_id, run_id, message):
        await self.manager.start_stream(
            self.channel, chat_id, message, ws_username="u",
            run_id=run_id, sid="sid-1", client_id="tab-1",
        )

    async def test_typed_stop_cancels_only_the_chat_run(self):
        await self._start(self.chat_a, "run-a", "A")
        await self._start(self.chat_b, "run-b", "B")
        self.assertTrue(await self._wait(lambda: len(self._events("run_started")) == 2))

        await self._drive([{"type": "user_message", "content": "/stop", "chat_id": self.chat_a}])

        self.assertIsNone(self.manager.runs.get(("u", "run-a")))
        self.assertIsNotNone(self.manager.runs.get(("u", "run-b")))
        self.assertEqual(self._events("run_cancelled")[-1]["run_id"], "run-a")
        added = [e["message"]["content"] for e in self._events("user_message_added")]
        self.assertNotIn("/stop", added)

        self.channel.gates["B"].set()
        await self._wait(lambda: not self.manager.runs)

    async def test_resync_sends_every_owned_run_then_ack(self):
        await self._start(self.chat_a, "run-a", "A")
        await self._start(self.chat_a, "run-b", "queued-text")
        self.assertTrue(await self._wait(lambda: len(self._events("run_started")) == 1))

        await self._drive([{"type": "resync"}])
        snapshots = [m for m in self.direct_sent if m.get("type") == "stream_resume"]
        by_id = {m["run_id"]: m for m in snapshots}
        self.assertEqual(set(by_id), {"run-a", "run-b"})
        self.assertEqual(by_id["run-b"]["status"], "queued")
        self.assertEqual(self.direct_sent[-1], {"type": "resync_complete"})

        await self.manager.stop("u", "run-b")
        self.channel.gates["A"].set()
        await self._wait(lambda: not self.manager.runs)

    async def test_unknown_chat_mutation_does_not_touch_viewed_chat(self):
        history_b = await self.uctx.chat.get_messages(self.chat_b)
        await history_b.add({"role": "user", "content": "keep me"})
        before = await history_b.get()

        await self._drive([{
            "type": "message_delete", "chat_id": "MISSING_CHAT", "index": 0
        }])

        errors = self._events("error")
        self.assertEqual(errors[-1]["error"], "Chat not found")
        self.assertEqual(await history_b.get(), before)

    async def test_rename_frame_targets_chat_id_not_view(self):
        index_a = self.uctx.chat._find_index(self.chat_a)
        index_b = self.uctx.chat._find_index(self.chat_b)
        title_b = self.uctx.chat.data[index_b]["title"]

        await self._drive([{
            "type": "rename", "chat_id": self.chat_a, "title": "Renamed A"
        }])

        self.assertEqual(self.uctx.chat.data[index_a]["title"], "Renamed A")
        self.assertEqual(self.uctx.chat.data[index_b]["title"], title_b)
        updated = self._events("chat_metadata_updated")[-1]
        self.assertEqual(updated["id"], self.chat_a)
        self.assertEqual(updated["title"], "Renamed A")

    async def test_heartbeat_is_answered_while_a_command_is_still_running(self):
        # a stop waits for its run to wind down; the client's ping must not wait
        # behind it, or the client force-reconnects right after pressing Stop
        release = asyncio.Event()
        stops = []

        async def slow_stop(*args, **kwargs):
            stops.append(args)
            await release.wait()
            return True

        self.manager.stop = slow_stop
        ws = FakeWebSocket([
            {"type": "stop", "run_id": "run-x", "chat_id": self.chat_a},
            {"type": "ping", "id": 42},
        ])
        endpoint = asyncio.create_task(self.endpoint(ws))
        try:
            self.assertTrue(await self._wait(lambda: len(stops) == 1))
            # the stop is still blocked, yet the ping that came after it is answered
            self.assertTrue(await self._wait(
                lambda: {"type": "pong", "id": 42} in self.direct_sent))
            self.assertFalse(endpoint.done())
        finally:
            release.set()
            await asyncio.wait_for(endpoint, timeout=2)

    async def test_rejected_upload_error_is_scoped_to_its_run(self):
        target = _upload_size_error_target()
        original = target.upload_size_error
        target.upload_size_error = lambda files: "Attachments are too large"
        try:
            await self._drive([{
                "type": "user_message", "content": "see file", "chat_id": self.chat_b,
                "run_id": "run-big", "files": [{"name": "a.bin", "data": "AAAA"}],
            }])
        finally:
            target.upload_size_error = original

        error = self._events("error")[-1]
        self.assertEqual(error["error"], "Attachments are too large")
        self.assertEqual(error["run_id"], "run-big")
        self.assertEqual(error["chat_id"], self.chat_b)
        self.assertEqual(self._events("run_queued"), [])

    async def test_failing_command_reports_an_error_instead_of_going_silent(self):
        await self._drive([{
            "type": "message_edit", "chat_id": self.chat_a, "index": 99, "content": "x",
        }])
        error = self._events("error")[-1]
        self.assertIn("message_edit", error["error"])
        self.assertEqual(error["chat_id"], self.chat_a)


if __name__ == "__main__":
    unittest.main(verbosity=2)
