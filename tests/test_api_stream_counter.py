"""
Self-contained tests for overlapping API streams:

  - is_streaming stays true until the last active stream finishes
  - a global API.cancel() does not stop WebUI runs, which carry their own
    cancel token; token-less channels keep the old behavior

Run:  venv\\Scripts\\python tests\\test_api_stream_counter.py
"""
import asyncio
import importlib.util
import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _fake_get(section=None, key=None, default=None):
    if isinstance(key, dict):
        return key
    if section == "model" and key == "name":
        return "test-model"
    if section == "model" and key == "use_tools":
        return True
    if section == "model" and key == "enable_thinking":
        return False
    if section == "api" and key == "max_output_tokens":
        return 8192
    return default if default is not None else {}


_core = types.ModuleType("core")
_core.debug = False
_core.debug_stream = False
_core.detail_error = lambda e: f"{type(e).__name__}: {e}"
_core.log = lambda *a, **k: None
_core.config = types.SimpleNamespace(get=_fake_get)
sys.modules["core"] = _core

_spec = importlib.util.spec_from_file_location("ol_api_stream_under_test", os.path.join(ROOT, "core", "api.py"))
api_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api_mod)


class FakeManager:
    tools = []

    def log(self, *a, **k):
        pass


class ApiStreamCounterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = api_mod.APIClient(FakeManager())
        self.api.connected = True
        self.gates = []

        async def fake_request(*a, **k):
            return object()

        async def fake_recv(response, use_tools=True, cancel_token=None):
            yield {"type": "content", "content": "first"}
            gate = asyncio.Event()
            self.gates.append(gate)
            await gate.wait()
            yield {"type": "content", "content": "second"}

        self.api._request = fake_request
        self.api._recv_stream = fake_recv

    def _context(self):
        return [{"role": "user", "content": "hi"}]

    async def test_counter_waits_for_last_stream(self):
        token_a, token_b = asyncio.Event(), asyncio.Event()
        results = []

        async def drain(cancel_token):
            results.append([
                chunk async for chunk in self.api.send_stream(
                    self._context(), use_tools=False, cancel_token=cancel_token)
            ])

        task_a = asyncio.create_task(drain(token_a))
        await asyncio.sleep(0)
        self.assertTrue(self.api.is_streaming)
        task_b = asyncio.create_task(drain(token_b))
        await asyncio.sleep(0)

        # a global stop must not reach token-scoped WebUI streams
        self.api.cancel_request = True
        self.assertFalse(await self.api.cancel())
        self.assertTrue(self.api.cancel_request)
        self.gates[0].set()
        await task_a
        self.assertTrue(self.api.is_streaming, "second stream is still running")
        self.assertFalse(token_a.is_set())
        self.gates[1].set()
        await task_b
        self.assertFalse(self.api.is_streaming)
        self.assertEqual([len(r) for r in results], [2, 2])

    async def test_tokenless_stream_still_honours_global_cancel(self):
        results = []

        async def drain():
            results.append([chunk async for chunk in self.api.send_stream(self._context(), use_tools=False)])

        task = asyncio.create_task(drain())
        await asyncio.sleep(0)
        self.assertTrue(self.api.is_streaming)
        self.api.cancel_request = True
        await asyncio.sleep(0.01)
        self.gates[0].set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.api.is_streaming)
        self.assertFalse(self.api.cancel_request)
        self.assertEqual(results, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
