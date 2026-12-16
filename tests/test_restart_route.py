"""
/api/system/restart answers first and restarts a moment later (channels/webui/routes/system.py).
A restart that fails after that answer is logged and told to the page that asked
(`restart_failed` over the websocket): the server never went down, so the page's "Restarting"
overlay would otherwise wait for a reconnect that never comes.

Run:  venv\\Scripts\\python tests\\test_restart_route.py
"""
import asyncio
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import channels.webui.routes.system as system_routes  # noqa: E402


class _App:
    """collects the route functions register() defines"""

    def __init__(self):
        self.routes = {}

    def _route(self, method):
        def decorator_for(path, **kwargs):
            def decorator(func):
                self.routes[(method, path)] = func
                return func
            return decorator
        return decorator_for

    def __getattr__(self, method):
        if method in ("get", "post", "put", "delete", "websocket", "api_route"):
            return self._route(method)
        raise AttributeError(method)


class _Manager:
    def __init__(self, fail):
        self.fail = fail
        self.restarted = asyncio.Event()
        self.errors = []

    async def restart(self):
        self.restarted.set()
        if self.fail:
            raise RuntimeError("a module wouldn't stop")

    def log_error(self, message, e):
        self.errors.append(f"{message}: {e}")


class _Sockets:
    def __init__(self):
        self.sent = []

    async def broadcast(self, message, username=None, admins_only=False):
        self.sent.append((message, username))


class RestartRouteTest(unittest.IsolatedAsyncioTestCase):
    async def restart(self, fail, require_login=True):
        channel = types.SimpleNamespace(
            config={"require_login": require_login}, manager=_Manager(fail), websocket_manager=_Sockets(),
            logs=[])
        app = _App()
        system_routes.register(app, channel)
        original = system_routes.security.system_authorize
        system_routes.security.system_authorize = lambda channel, request: True
        try:
            request = types.SimpleNamespace(session={"username": "admin"})
            answer = await app.routes[("post", "/api/system/restart")](request)
        finally:
            system_routes.security.system_authorize = original
        await asyncio.wait_for(channel._restart_task, timeout=5)
        return answer, channel

    async def test_it_answers_before_restarting(self):
        answer, channel = await self.restart(fail=False)
        self.assertTrue(answer["success"])
        self.assertTrue(channel.manager.restarted.is_set())
        self.assertEqual(channel.websocket_manager.sent, [])

    async def test_a_failed_restart_is_logged_and_told_to_who_asked(self):
        answer, channel = await self.restart(fail=True)
        self.assertTrue(answer["success"])
        self.assertEqual(channel.manager.errors, ["Restart failed: a module wouldn't stop"])
        (message, username), = channel.websocket_manager.sent
        self.assertEqual(message["type"], "restart_failed")
        self.assertIn("a module wouldn't stop", message["message"])
        self.assertEqual(username, "admin")


if __name__ == "__main__":
    unittest.main(verbosity=2)
