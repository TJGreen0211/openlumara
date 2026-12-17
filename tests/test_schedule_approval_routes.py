"""The answer to a scheduled run's request for the user's OK (channels/webui/routes/schedule.py).

POST /api/schedule/approvals/{id} with {"decision": "allow" | "deny", "always": bool}.
The owner comes from the session, never the body; the CSRF token is checked when
login is on; anything but allow or deny is refused; the engine's refusals (another
user's request, one already answered or expired) come back as errors. GET
/api/schedule lists the user's requests next to their jobs.

Run: venv\\Scripts\\python tests\\test_schedule_approval_routes.py
"""
import datetime
import os
import sys
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import fastapi  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402

import core  # noqa: E402
import channels.webui.routes.schedule as schedule_routes  # noqa: E402


class FakeEngine:
    """the approval side of core.scheduler.Scheduler, per owner"""

    def __init__(self):
        self.records = {"alice": {"a1": {"id": "a1", "status": "pending", "tool": "http_get"}},
                        "bob": {"b1": {"id": "b1", "status": "pending", "tool": "http_get"}}}
        self.decisions = []

    def jobs(self, owner):
        return []

    def approvals(self, owner):
        return list(self.records.get(owner, {}).values())

    def approval_view(self, owner, record, tz=None):
        return {"id": record["id"], "status": record["status"], "tool": record["tool"]}

    def decide_approval(self, owner, approval_id, allow, always=False):
        record = self.records.get(owner, {}).get(approval_id)
        if record is None:
            raise core.scheduler.ScheduleError("That request doesn't exist any more.")
        if record["status"] != "pending":
            raise core.scheduler.ScheduleError("That request was already answered.")
        record["status"] = "approved" if allow else "denied"
        self.decisions.append((owner, approval_id, allow, always))
        return dict(record)


def _make_client(require_login=True):
    engine = FakeEngine()

    async def _get_user_context(username):
        return types.SimpleNamespace(chat=None)

    channel = types.SimpleNamespace(
        context=types.SimpleNamespace(chat=None),
        manager=types.SimpleNamespace(scheduler=engine),
        _get_user_context=_get_user_context,
        welcome_view=lambda owner, uctx: {"available": False},
        config={"require_login": require_login},
    )
    app = fastapi.FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test")

    @app.get("/test-login/{name}")
    async def _login(request: fastapi.Request, name: str):
        request.session["username"] = name
        request.session["_csrf"] = "token"
        return {}

    schedule_routes.register(app, channel)
    return TestClient(app), engine


class ApprovalRouteTest(unittest.TestCase):
    def setUp(self):
        patches = [mock.patch.object(core.scheduler, "user_timezone", return_value=datetime.timezone.utc),
                   mock.patch.object(core.chat, "refresh_user_system_prompts", lambda owner: None)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.client, self.engine = _make_client()
        self.client.get("/test-login/alice")

    def tearDown(self):
        core.current_user.set(None)

    def _decide(self, approval_id, body, token="token"):
        headers = {"X-CSRF-Token": token} if token else {}
        return self.client.post(f"/api/schedule/approvals/{approval_id}", json=body, headers=headers).json()

    def test_the_list_has_the_users_requests(self):
        data = self.client.get("/api/schedule").json()["data"]
        self.assertEqual(data["approvals"], [{"id": "a1", "status": "pending", "tool": "http_get"}])

    def test_allow_and_deny_as_the_logged_in_user(self):
        result = self._decide("a1", {"decision": "allow", "always": True})
        self.assertTrue(result["success"], result)
        self.assertEqual(self.engine.decisions, [("alice", "a1", True, True)])
        self.assertEqual(result["data"]["approvals"][0]["status"], "approved")
        # single use
        again = self._decide("a1", {"decision": "deny"})
        self.assertFalse(again["success"])
        self.assertIn("already answered", again["data"])

    def test_deny_never_sets_always(self):
        self.assertTrue(self._decide("a1", {"decision": "deny", "always": False})["success"])
        self.assertEqual(self.engine.decisions, [("alice", "a1", False, False)])

    def test_another_users_request_cant_be_answered(self):
        result = self._decide("b1", {"decision": "allow", "owner": "bob"})
        self.assertFalse(result["success"])
        self.assertEqual(self.engine.records["bob"]["b1"]["status"], "pending")
        self.assertEqual(self.engine.decisions, [])

    def test_the_csrf_token_and_a_real_decision_are_needed(self):
        for token in (None, "wrong"):
            result = self._decide("a1", {"decision": "allow"}, token=token)
            self.assertFalse(result["success"])
            self.assertIn("CSRF", result["data"])
        for body in ({}, {"decision": "yes"}, {"decision": True}, ["allow"]):
            result = self._decide("a1", body)
            self.assertFalse(result["success"], body)
        self.assertEqual(self.engine.decisions, [])
        self.assertEqual(self.engine.records["alice"]["a1"]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
