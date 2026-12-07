"""Chat changes reach the user's other tabs and devices (channels/webui/routes/chats.py).

A new, renamed, moved or deleted chat is broadcast to the user who made it (and only
them), tagged with the X-Client-Id of the tab that made it so that tab skips the echo.
A new chat, and deleting the open chat, also send chat_switched, as upstream's chat ops
do, so the other tabs follow the backend's current chat.

Run: venv\\Scripts\\python tests\\test_chat_sync.py
"""
import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import fastapi  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402

import channels.webui.routes.chats as chats_routes  # noqa: E402


class _ChatStore:
    def __init__(self):
        self.data = [
            {"id": "c1", "category": "work", "title": "One", "metadata": {}},
            {"id": "c2", "category": "general", "title": "Two", "metadata": {}},
        ]
        self._current = 0

    def _find_index(self, chat_id):
        return next((i for i, chat in enumerate(self.data) if chat["id"] == chat_id), None)

    def get(self, key, index=None):
        return self.data[self._current if index is None else index].get(key)

    async def set(self, key, value, index=None):
        self.data[index][key] = value

    async def new(self, **kwargs):
        self.data.append({"id": f"n{len(self.data)}", "metadata": {}, **kwargs})
        self._current = len(self.data) - 1
        return self.data[-1]["id"]

    async def delete(self, chat_id):
        index = self._find_index(chat_id)
        if index is None:
            return False
        current_id = self.data[self._current]["id"]
        self.data.pop(index)
        if current_id == chat_id:
            self._current = 0
        else:
            self._current = self._find_index(current_id)
        return self.data[self._current]


def _make_client():
    store = _ChatStore()
    sent = []

    async def _broadcast(message, username=None):
        sent.append((message, username))

    async def _cancel_chat_runs(username, chat_id):
        pass

    async def _get_user_context(username):
        return types.SimpleNamespace(chat=store)

    channel = types.SimpleNamespace(
        context=types.SimpleNamespace(chat=types.SimpleNamespace()),
        websocket_manager=types.SimpleNamespace(
            broadcast=_broadcast, cancel_chat_runs=_cancel_chat_runs, deferred_switches={}),
        _get_user_context=_get_user_context,
        config={},
    )
    app = fastapi.FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test")

    @app.get("/test-login")
    async def _login(request: fastapi.Request):
        request.session["username"] = "alice"
        return {}

    chats_routes.register(app, channel)
    client = TestClient(app, headers={"X-Client-Id": "tab-a"})
    client.get("/test-login")
    return client, store, sent


class ChatSyncTest(unittest.TestCase):
    def setUp(self):
        self.client, self.store, self.sent = _make_client()

    def _post(self, url, body=None):
        result = self.client.post(url, json=body or {}).json()
        self.assertTrue(result["success"], result)
        return result

    def test_a_new_chat_is_followed_by_the_users_other_tabs(self):
        new_id = self._post("/api/chat/new", {"category": "work"})["data"]
        self.assertEqual(self.sent, [
            ({"type": "chat_switched", "id": new_id, "origin": "tab-a"}, "alice"),
        ])

    def test_a_rename_is_sent_to_the_users_other_tabs(self):
        self._post("/api/chat/rename/c2", {"title": "Renamed"})
        self.assertEqual(self.sent, [({
            "type": "chat_metadata_updated", "id": "c2", "title": "Renamed", "origin": "tab-a",
        }, "alice")])

    def test_a_move_is_sent_to_the_users_other_tabs(self):
        for url in ("/api/chat/category/c2", "/api/chat/set-category/c2"):
            with self.subTest(url=url):
                self.sent.clear()
                self._post(url, {"category": "work"})
                self.assertEqual(self.sent, [({
                    "type": "chat_metadata_updated", "id": "c2", "category": "work",
                    "origin": "tab-a",
                }, "alice")])

    def test_deleting_another_chat_only_drops_it_from_the_lists(self):
        self._post("/api/chat/delete/c2")
        self.assertEqual(self.sent, [({
            "type": "chat_metadata_updated", "id": "c2", "deleted": True, "origin": "tab-a",
        }, "alice")])

    def test_deleting_the_open_chat_moves_the_other_tabs_with_the_backend(self):
        self.store._current = 1
        self._post("/api/chat/delete/c2")
        self.assertEqual(self.sent, [
            ({"type": "chat_metadata_updated", "id": "c2", "deleted": True, "origin": "tab-a"}, "alice"),
            ({"type": "chat_switched", "id": "c1", "origin": "tab-a"}, "alice"),
        ])

    def test_a_missing_chat_announces_nothing(self):
        self._post("/api/chat/delete/nope")
        self.assertEqual(self.sent, [])

    def test_a_refused_move_announces_nothing(self):
        result = self.client.post("/api/chat/category/c2", json={"category": "Meetings"}).json()
        self.assertFalse(result["success"], result)
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
