"""Pinned chats on the chats routes (channels/webui/routes/chats.py).

A pinned chat has a `pinned` position. The Chats panel's pages leave pinned chats out
(exclude_pinned=1) and the summary sends the category's pinned chats whole and in order,
so one that would sit on a later page is still at the top. The Check-ins and Meetings
panels ask without the flag and still get every chat.

Run: venv\\Scripts\\python tests\\test_pinned_chats.py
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
            {"id": f"c{n}", "title": f"Chat {n}", "category": "general", "metadata": {},
             "updated": f"2026-12-{n:02d}T10:00:00"}
            for n in range(1, 8)
        ]
        self.data.append({"id": "w1", "title": "Work", "category": "work", "metadata": {},
                          "updated": "2026-12-09T10:00:00"})

    def _find_index(self, chat_id):
        return next((i for i, chat in enumerate(self.data) if chat["id"] == chat_id), None)

    def get_all(self):
        return sorted(self.data, key=lambda c: c.get("updated", ""), reverse=True)

    def get_categories(self):
        return list(dict.fromkeys(c["category"] for c in self.data))

    def set_pinned(self, position, index=None):
        if position is None:
            self.data[index].pop("pinned", None)
        else:
            self.data[index]["pinned"] = position

    def get(self, key, index=None):
        return self.data[index].get(key)

    async def set(self, key, value, index=None):
        self.data[index][key] = value

    def by_id(self, chat_id):
        return self.data[self._find_index(chat_id)]


def _make_client(config=None):
    store = _ChatStore()
    sent = []

    async def _broadcast(message, username=None):
        sent.append(message)

    channel = types.SimpleNamespace(
        context=types.SimpleNamespace(chat=store),
        websocket_manager=types.SimpleNamespace(broadcast=_broadcast),
        config=config or {},
    )
    app = fastapi.FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test")
    chats_routes.register(app, channel)
    return TestClient(app), store, sent


class PinnedChatsTest(unittest.TestCase):
    def setUp(self):
        self.client, self.store, self.sent = _make_client()

    def _pin(self, chat_id, pinned=True):
        return self.client.post(f"/api/chat/pin/{chat_id}", json={"pinned": pinned},
                                headers={"X-Client-Id": "tab-1"}).json()

    def _summary(self, **params):
        query = {"offset": 0, "limit": 2, "category": "general", "exclude_pinned": 1, **params}
        return self.client.get("/api/chats/summary", params=query).json()["data"]

    def test_pinning_appends_to_the_end_of_the_pinned_order(self):
        self.assertTrue(self._pin("c1")["success"])
        self.assertTrue(self._pin("c3")["success"])
        self.assertEqual(self.store.by_id("c1")["pinned"], 0)
        self.assertEqual(self.store.by_id("c3")["pinned"], 1)
        # pinning again keeps its place
        self._pin("c1")
        self.assertEqual(self.store.by_id("c1")["pinned"], 0)

    def test_unpinning_removes_the_position(self):
        self._pin("c2")
        self.assertTrue(self._pin("c2", pinned=False)["success"])
        self.assertNotIn("pinned", self.store.by_id("c2"))

    def test_an_unknown_chat_is_refused(self):
        self.assertFalse(self._pin("nope")["success"])

    def test_other_tabs_hear_about_a_pin(self):
        self._pin("c4")
        self.assertEqual(self.sent[-1], {"type": "chat_metadata_updated", "id": "c4",
                                         "pinned": True, "origin": "tab-1"})

    def test_summary_lists_pinned_chats_apart_from_the_pages(self):
        # c1 is the oldest: unpinned, it would be on the last page
        self._pin("c1")
        self._pin("c6")
        data = self._summary()
        self.assertEqual([c["id"] for c in data["pinned"]], ["c1", "c6"])
        self.assertEqual([c["id"] for c in data["messages"]], ["c7", "c5"])
        self.assertEqual(data["pinned"][0]["pinned"], 0)

    def test_pinned_list_is_only_the_selected_category(self):
        self._pin("w1")
        self._pin("c2")
        self.assertEqual([c["id"] for c in self._summary()["pinned"]], ["c2"])
        self.assertEqual([c["id"] for c in self._summary(category="work")["pinned"]], ["w1"])

    def test_pages_without_the_flag_still_list_every_chat(self):
        self._pin("c7")
        data = self.client.get("/api/chats", params={"category": "general", "limit": 50}).json()["data"]
        self.assertIn("c7", [c["id"] for c in data["messages"]])
        paged = self.client.get("/api/chats", params={
            "category": "general", "limit": 50, "exclude_pinned": 1}).json()["data"]
        self.assertNotIn("c7", [c["id"] for c in paged["messages"]])

    def test_reorder_sets_the_listed_order(self):
        for chat_id in ("c1", "c2", "c3"):
            self._pin(chat_id)
        result = self.client.post("/api/chats/pinned/order", json={"ids": ["c3", "c1", "c2"]}).json()
        self.assertTrue(result["success"], result)
        self.assertEqual([c["id"] for c in self._summary()["pinned"]], ["c3", "c1", "c2"])
        self.assertEqual(self.sent[-1]["type"], "chat_metadata_updated")

    def test_reorder_skips_unpinned_and_unknown_chats(self):
        self._pin("c1")
        self._pin("c2")
        self.client.post("/api/chats/pinned/order", json={"ids": ["c5", "nope", "c2", "c1"]})
        self.assertNotIn("pinned", self.store.by_id("c5"))
        self.assertEqual([c["id"] for c in self._summary()["pinned"]], ["c2", "c1"])

    def test_reorder_refuses_a_bad_body(self):
        for body in ({}, {"ids": "c1"}, {"ids": [1, 2]}):
            with self.subTest(body=body):
                self.assertFalse(self.client.post("/api/chats/pinned/order", json=body).json()["success"])

    def test_a_bad_pin_body_is_refused_not_a_server_error(self):
        for body in ([], "x", {"pinned": "false"}, {"pinned": 1}):
            with self.subTest(body=body):
                response = self.client.post("/api/chat/pin/c1", json=body)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.json()["success"])
        self.assertNotIn("pinned", self.store.by_id("c1"))

    def test_the_page_fallback_sends_the_pinned_chats_it_leaves_out(self):
        # the sidebar uses /api/chats when the summary fails: without the pinned list
        # every pinned chat would vanish from it
        self._pin("c1")
        self._pin("w1")
        data = self.client.get("/api/chats", params={
            "category": "general", "limit": 2, "exclude_pinned": 1}).json()["data"]
        self.assertEqual([c["id"] for c in data["pinned"]], ["c1"])
        plain = self.client.get("/api/chats", params={"category": "general"}).json()["data"]
        self.assertNotIn("pinned", plain)

    def test_a_pinned_chat_moved_to_another_category_goes_last_there(self):
        self._pin("w1")
        self._pin("c1")
        self.client.post("/api/chats/pinned/order", json={"ids": ["w1"]})
        self.client.post("/api/chats/pinned/order", json={"ids": ["c1"]})
        # both are at position 0 in their own category now
        self.assertEqual(self.store.by_id("c1")["pinned"], self.store.by_id("w1")["pinned"])
        result = self.client.post("/api/chat/category/c1", json={"category": "work"}).json()
        self.assertTrue(result["success"], result)
        pinned = self._summary(category="work")["pinned"]
        self.assertEqual([c["id"] for c in pinned], ["w1", "c1"])

    def test_moving_within_the_same_category_keeps_the_position(self):
        self._pin("c1")
        self._pin("c2")
        self.client.post("/api/chat/category/c1", json={"category": "general"})
        self.assertEqual(self.store.by_id("c1")["pinned"], 0)


class PinnedChatsCsrfTest(unittest.TestCase):
    def test_pin_and_reorder_need_the_token_with_login_on(self):
        client, store, _ = _make_client({"require_login": True})
        self.assertFalse(client.post("/api/chat/pin/c1", json={"pinned": True}).json()["success"])
        self.assertNotIn("pinned", store.by_id("c1"))
        self.assertFalse(client.post("/api/chats/pinned/order", json={"ids": ["c1"]}).json()["success"])


if __name__ == "__main__":
    unittest.main()
