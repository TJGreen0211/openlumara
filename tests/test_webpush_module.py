"""
Self-contained tests for the Web Push module (modules/webpush/module.py) and its routes
(/api/ext/webpush/*):
  - one server-wide VAPID key pair in data/, made once and never replaced when unreadable
  - each user's subscriptions in data/{user}/webpush_subscriptions.json: subscribe, status,
    remove, at most MAX_SUBSCRIPTIONS, never another user's
  - only browser push services over https are pushed to (no made-up addresses)
  - a scheduled result is pushed as the job's title and status only (never the result's
    text), tagged with its run id, to the owner's devices only; a gone device (404, 410)
    is forgotten, another error keeps it and logs the service, not the address

Uses a fake `core` and a fake pywebpush (no network); the keys are real.

Run:  venv\\Scripts\\python tests\\test_webpush_module.py
"""
import asyncio
import base64
import contextvars
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # the module imports channels.webui.api

DATA = {"path": None}


# ---------------------------------------------------------------- fake core
class _Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class _FakeModule:
    settings = {}

    def __init__(self, config=None):
        defaults = {k: v.get("default") for k, v in self.settings.items()}
        defaults.update(config or {})
        self.config = _Cfg(defaults)
        self.name = "webpush"
        self.logged = []

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}

    def log(self, category, message):
        self.logged.append(message)

    async def on_user_deleted(self, username):
        pass


class _StorageDict(dict):
    def __init__(self, name, type, path=None):
        super().__init__()
        self.path = os.path.join(path, f"{name}.json")
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                self.update(json.load(f))

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(dict(self), f)


def _get_data_path(subpath=None, user=None):
    user = _core.current_user.get() if user is None else user
    base = os.path.join(DATA["path"], user) if user else DATA["path"]
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, subpath) if subpath else base


def _atomic_write(path, content, binary=False):
    with open(path, "wb" if binary else "w", encoding=None if binary else "utf-8") as f:
        f.write(content)


_core = types.ModuleType("core")
_core.current_user = contextvars.ContextVar("current_user", default=None)
_core.detail_error = lambda e: f"{type(e).__name__}: {e}"
_core.get_data_path = _get_data_path
_core.module = types.SimpleNamespace(Module=_FakeModule)
_core.storage = types.SimpleNamespace(StorageDict=_StorageDict, atomic_write=_atomic_write)
sys.modules["core"] = _core


# ---------------------------------------------------------------- fake pywebpush
class WebPushException(Exception):
    def __init__(self, message, response=None):
        super().__init__(message)
        self.response = response


PUSHES = []          # (endpoint, payload, vapid key, claims, headers)
ANSWERS = {}         # endpoint -> status code a push gets (201 when missing), or an exception it raises
BARRIER = {"wait": None}  # a threading.Barrier every push waits at (pushes made at once pass it)


def _webpush(subscription_info, data=None, vapid_private_key=None, vapid_claims=None, ttl=0, timeout=None,
             headers=None, **kwargs):
    endpoint = subscription_info["endpoint"]
    PUSHES.append((endpoint, json.loads(data), vapid_private_key, dict(vapid_claims), dict(headers or {})))
    if BARRIER["wait"] is not None:
        BARRIER["wait"].wait(timeout=5)
    code = ANSWERS.get(endpoint, 201)
    if isinstance(code, Exception):
        raise code
    if code >= 400:
        raise WebPushException(f"Push failed: {code}", response=types.SimpleNamespace(status_code=code))


class _Vapid:
    @classmethod
    def from_pem(cls, pem):
        assert pem.startswith(b"-----BEGIN PRIVATE KEY-----")
        vapid = cls()
        vapid.pem = pem
        return vapid


sys.modules["pywebpush"] = types.SimpleNamespace(webpush=_webpush, WebPushException=WebPushException)
sys.modules["py_vapid"] = types.SimpleNamespace(Vapid=_Vapid)

_spec = importlib.util.spec_from_file_location("ol_webpush_under_test",
                                               os.path.join(ROOT, "modules", "webpush", "module.py"))
wp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wp)


def run(coro):
    return asyncio.run(coro)


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def subscription(endpoint="https://fcm.googleapis.com/fcm/send/abc"):
    return {"endpoint": endpoint, "keys": {"p256dh": _b64(b"\x04" + b"k" * 64), "auth": _b64(b"a" * 16)}}


class WebPushTest(unittest.TestCase):
    def setUp(self):
        DATA["path"] = tempfile.mkdtemp(prefix="ol_webpush_test_")
        PUSHES.clear()
        ANSWERS.clear()
        BARRIER["wait"] = None
        self.module = wp.Webpush()
        run(self.module.on_ready())
        self.as_user("alice")

    def tearDown(self):
        _core.current_user.set(None)
        shutil.rmtree(DATA["path"], ignore_errors=True)

    def as_user(self, name):
        _core.current_user.set(name)

    def subscribe(self, sub=None, origin="https://ol.example"):
        return run(self.module._route_subscribe(body={"subscription": sub or subscription(), "origin": origin}))

    # -- addresses
    def test_only_browser_push_services_over_https(self):
        for good in ("https://fcm.googleapis.com/fcm/send/x", "https://updates.push.services.mozilla.com/wpush/v2/x",
                     "https://web.push.apple.com/QF", "https://wns2-by3p.notify.windows.com/w/?token=x",
                     "https://api.push.apple.com/3/device/x"):
            self.assertTrue(wp.push_host_allowed(good), good)
        for bad in ("http://fcm.googleapis.com/fcm/send/x", "https://fcm.googleapis.com.evil.example/x",
                    "https://127.0.0.1/x", "https://localhost/x", "https://evil.example/fcm.googleapis.com",
                    "https://fcm.googleapis.com:8443/x", "https://user@fcm.googleapis.com/x", "", None,
                    "https://notify.windows.com.evil.example/x", "javascript:alert(1)",
                    "https://fcm.googleapis.com:abc/x", "https://fcm.googleapis.com:99999/x", "https://[::1/x"):
            self.assertFalse(wp.push_host_allowed(bad), bad)

    def test_a_malformed_address_is_refused_not_an_error(self):
        # a port that isn't a number made urlsplit().port raise: a 500 instead of a refusal
        answer = self.subscribe(subscription("https://fcm.googleapis.com:abc/x"))
        self.assertEqual(answer["status"], "error")
        self.assertEqual(self.module._store("alice"), {})
        # a broken origin is dropped, the subscription kept
        answer = self.subscribe(origin="http://[broken")
        self.assertTrue(answer["subscribed"])
        self.assertEqual(next(iter(self.module._store("alice").values()))["origin"], "")

    def test_a_subscription_is_checked(self):
        self.assertEqual(wp.clean_subscription(subscription()), subscription())
        bad_point = subscription()
        bad_point["keys"]["p256dh"] = _b64(b"\x02" + b"k" * 64)
        short_auth = subscription()
        short_auth["keys"]["auth"] = _b64(b"a" * 8)
        for bad in (None, [], {}, subscription("https://10.0.0.5/push"), bad_point, short_auth,
                    {"endpoint": subscription()["endpoint"]}, {**subscription(), "keys": "x"}):
            self.assertIsNone(wp.clean_subscription(bad))
        refused = self.subscribe(subscription("https://intranet.local/push"))
        self.assertEqual(refused["status"], "error")
        self.assertFalse(os.path.exists(os.path.join(DATA["path"], "alice", "webpush_subscriptions.json")))

    # -- keys
    def test_one_key_pair_made_once_and_only_its_public_half_goes_out(self):
        status = run(self.module._route_status(query={}))
        public = base64.urlsafe_b64decode(status["public_key"] + "==")
        self.assertEqual((len(public), public[0]), (65, 4))
        self.assertNotIn("private", json.dumps(status))
        path = os.path.join(DATA["path"], "webpush_vapid.json")
        with open(path, encoding="utf-8") as f:
            stored = json.load(f)
        self.assertTrue(stored["private_pem"].startswith("-----BEGIN PRIVATE KEY-----"))
        # a restart reads the same pair
        again = wp.Webpush()
        run(again.on_ready())
        self.assertEqual(run(again._route_status(query={}))["public_key"], status["public_key"])

    def test_an_unreadable_key_file_is_never_replaced(self):
        path = os.path.join(DATA["path"], "webpush_vapid.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        with self.assertRaises(RuntimeError):
            self.module._vapid_keys()
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")

    # -- subscriptions
    def test_subscribe_status_and_remove_per_user(self):
        endpoint = subscription()["endpoint"]
        self.assertEqual(self.subscribe(), {"subscribed": True, "devices": 1})
        self.assertTrue(os.path.exists(os.path.join(DATA["path"], "alice", "webpush_subscriptions.json")))
        self.assertTrue(run(self.module._route_status(query={"endpoint": endpoint}))["subscribed"])
        # bob has none, and doesn't see alice's
        self.as_user("bob")
        self.assertEqual(run(self.module._route_status(query={"endpoint": endpoint}))["subscribed"], False)
        removed = {"subscribed": False, "devices": 0}
        self.assertEqual(run(self.module._route_remove(body={"endpoint": endpoint})), removed)
        self.as_user("alice")
        self.assertTrue(run(self.module._route_status(query={"endpoint": endpoint}))["subscribed"])
        removed = {"subscribed": False, "devices": 0}
        self.assertEqual(run(self.module._route_remove(body={"endpoint": endpoint})), removed)

    def test_the_oldest_device_goes_past_the_limit(self):
        for i in range(wp.MAX_SUBSCRIPTIONS + 2):
            self.subscribe(subscription(f"https://fcm.googleapis.com/fcm/send/{i}"))
        store = self.module._store("alice")
        self.assertEqual(len(store), wp.MAX_SUBSCRIPTIONS)
        endpoints = {s["endpoint"] for s in store.values()}
        self.assertNotIn("https://fcm.googleapis.com/fcm/send/0", endpoints)
        self.assertIn(f"https://fcm.googleapis.com/fcm/send/{wp.MAX_SUBSCRIPTIONS + 1}", endpoints)

    # -- sending
    def test_a_result_goes_to_the_owners_devices_as_title_and_status_only(self):
        self.subscribe()
        self.as_user("bob")
        self.subscribe(subscription("https://web.push.apple.com/bob"))
        self.as_user(None)
        result = {"run_id": "r1", "job_id": "j1", "title": "Inbox check", "status": "done", "chat_id": "c1",
                  "approval_id": None, "excerpt": "Two urgent: the Acme invoice"}
        run(self.module.on_scheduled_result("alice", result))
        (endpoint, payload, key, claims, headers), = PUSHES
        self.assertEqual(endpoint, subscription()["endpoint"])
        self.assertEqual(payload, {"title": "Inbox check", "body": "New result", "tag": "r1", "chat_id": "c1"})
        self.assertNotIn("Acme", json.dumps([(e, p, c, h) for e, p, _, c, h in PUSHES]))
        self.assertIsInstance(key, _Vapid)
        self.assertEqual(claims, {"sub": "https://ol.example"})
        self.assertEqual(headers, {"Urgency": "normal"})

    def test_each_status_and_the_ones_that_send_nothing(self):
        self.subscribe()
        for status, body in (("error", "Failed"), ("skipped", "Skipped: it missed its time"),
                             ("needs approval", "Needs your OK"),
                             ("expired", "Nobody answered in time: it didn't run")):
            PUSHES.clear()
            run(self.module.on_scheduled_result("alice", {"run_id": "r", "title": "T", "status": status}))
            self.assertEqual(PUSHES[0][1]["body"], body)
            self.assertEqual(PUSHES[0][4]["Urgency"], "high" if status == "needs approval" else "normal")
        PUSHES.clear()
        for status in ("quiet", "cancelled", "running", None):
            run(self.module.on_scheduled_result("alice", {"run_id": "r", "title": "T", "status": status}))
        self.assertEqual(PUSHES, [])

    def test_a_gone_device_is_forgotten_and_another_error_keeps_it(self):
        gone = subscription("https://fcm.googleapis.com/fcm/send/gone")
        moved = subscription("https://updates.push.services.mozilla.com/wpush/v2/moved")
        busy = subscription("https://web.push.apple.com/busy-secret-token")
        for sub in (gone, moved, busy, subscription()):
            self.subscribe(sub)
        ANSWERS.update({gone["endpoint"]: 410, moved["endpoint"]: 404, busy["endpoint"]: 500})
        sent = run(self.module._send("alice", {"title": "T", "body": "B", "tag": "t", "chat_id": ""}))
        self.assertEqual(sent, 1)
        left = {s["endpoint"] for s in self.module._store("alice").values()}
        self.assertEqual(left, {busy["endpoint"], subscription()["endpoint"]})
        with open(os.path.join(DATA["path"], "alice", "webpush_subscriptions.json"), encoding="utf-8") as f:
            self.assertEqual(len(json.load(f)), 2)
        # the log names the service, never the device's secret address
        self.assertTrue(any("web.push.apple.com" in line for line in self.module.logged))
        self.assertFalse(any("busy-secret-token" in line for line in self.module.logged))

    def test_a_connection_error_never_logs_the_devices_address(self):
        # the HTTP client's errors quote the url, and the endpoint works as a credential
        down = subscription("https://fcm.googleapis.com/fcm/send/secret-device-token")
        self.subscribe(down)
        ANSWERS[down["endpoint"]] = ConnectionError(
            f"HTTPSConnectionPool(host='fcm.googleapis.com', port=443): Max retries exceeded with url: "
            f"{down['endpoint']}")
        self.assertEqual(run(self.module._send("alice", {"title": "T"})), 0)
        self.assertTrue(any("fcm.googleapis.com" in line and "ConnectionError" in line for line in self.module.logged))
        self.assertFalse(any("secret-device-token" in line for line in self.module.logged))
        # a device that can't be reached right now is kept
        self.assertEqual(len(self.module._store("alice")), 1)

    def test_devices_are_pushed_at_once(self):
        # a slow push service mustn't hold up the user's other devices: both pushes are in
        # flight together (one after the other, the first would wait at the barrier alone)
        import threading
        self.subscribe()
        self.subscribe(subscription("https://web.push.apple.com/phone"))
        BARRIER["wait"] = threading.Barrier(2)
        self.assertEqual(run(self.module._send("alice", {"title": "T"})), 2)

    def test_the_contact_claim(self):
        self.subscribe(origin="http://127.0.0.1:3000")
        run(self.module._send("alice", {"title": "T"}))
        self.assertEqual(PUSHES[-1][3], {"sub": "mailto:webpush@openlumara.invalid"})
        self.module.config["contact"] = "mailto:admin@ol.example"
        run(self.module._send("alice", {"title": "T"}))
        self.assertEqual(PUSHES[-1][3], {"sub": "mailto:admin@ol.example"})
        # anything else isn't a contact
        self.module.config["contact"] = "admin@ol.example"
        run(self.module._send("alice", {"title": "T"}))
        self.assertEqual(PUSHES[-1][3], {"sub": "mailto:webpush@openlumara.invalid"})

    def test_the_test_route_reaches_only_the_users_own_devices(self):
        self.subscribe()
        self.as_user("bob")
        self.assertEqual(run(self.module._route_test()), {"sent": 0})
        self.as_user("alice")
        self.assertEqual(run(self.module._route_test()), {"sent": 1})

    def test_a_deleted_user_starts_fresh(self):
        self.subscribe()
        self.assertIn("alice", self.module._subscriptions)
        run(self.module.on_user_deleted("alice"))
        self.assertNotIn("alice", self.module._subscriptions)


if __name__ == "__main__":
    unittest.main()
