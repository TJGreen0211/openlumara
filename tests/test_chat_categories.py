"""Category names on the chats routes (channels/webui/routes/chats.py).

General, Check-ins and Meetings are built in: no other capitalisation of them can be
made by hand, and an empty name is refused instead of quietly meaning General.

Run: venv\\Scripts\\python tests\\test_chat_categories.py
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
            {"id": "c1", "category": "work", "metadata": {}},
            {"id": "c2", "category": "general", "metadata": {}},
        ]
        self.created = []

    def _find_index(self, chat_id):
        return next((i for i, chat in enumerate(self.data) if chat["id"] == chat_id), None)

    def get(self, key, index=None):
        return self.data[index].get(key)

    async def set(self, key, value, index=None):
        self.data[index][key] = value

    async def new(self, **kwargs):
        self.created.append(kwargs)
        self.data.append({"id": f"n{len(self.created)}", "metadata": {}, **kwargs})
        return self.data[-1]["id"]


def _make_client():
    store = _ChatStore()

    async def _broadcast(message, username=None):
        pass

    channel = types.SimpleNamespace(
        context=types.SimpleNamespace(chat=store),
        websocket_manager=types.SimpleNamespace(broadcast=_broadcast),
        config={},
    )
    app = fastapi.FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test")
    chats_routes.register(app, channel)
    return TestClient(app), store


class CategoryNameTest(unittest.TestCase):
    def setUp(self):
        self.client, self.store = _make_client()

    def _create(self, name):
        return self.client.post("/api/chats/categories/create", json={"name": name}).json()

    def test_no_capitalisation_of_a_built_in_category_can_be_created(self):
        for name in ("GENERAL", "General", "check-ins", "MEETINGS"):
            with self.subTest(name=name):
                result = self._create(name)
                self.assertFalse(result["success"], result)
        self.assertEqual(self.store.created, [])

    def test_a_new_category_is_still_created(self):
        result = self._create("  projects ")
        self.assertTrue(result["success"], result)
        self.assertEqual(self.store.created, [{"category": "projects"}])

    def test_an_empty_category_is_refused_not_general(self):
        for body in ({"category": ""}, {"category": "   "}, {}):
            with self.subTest(body=body):
                result = self.client.post("/api/chat/category/c1", json=body).json()
                self.assertFalse(result["success"], result)
        self.assertEqual(self.store.data[0]["category"], "work", "the chat stays where it was")

    def test_moving_to_general_still_works(self):
        result = self.client.post("/api/chat/category/c1", json={"category": "general"}).json()
        self.assertTrue(result["success"], result)
        self.assertEqual(self.store.data[0]["category"], "general")


if __name__ == "__main__":
    unittest.main(verbosity=2)
