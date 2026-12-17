"""
Route-level regression tests for the planned Email panel in modules/mail/module.py.
The module is loaded directly with a fake core: no app bootstrap, network, real files
or real credentials. It covers the three GET extension routes, the data each one
forwards, the effective panel guard, and the WebUI user context.

Run:  venv\\Scripts\\python tests\\test_mail_panel_routes.py
"""
import asyncio
import contextvars
import importlib.util
import inspect
import json
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # the module imports channels.webui.api

import channels.webui.api as webui  # noqa: F401,E402  (real route decorator metadata)

_GLOBAL_CONFIG = {"modules": {"enabled": ["mail"]}}


def _config_get(*keys, default=None):
    parts = list(keys)
    if parts and not isinstance(parts[-1], str):
        default = parts.pop()
    value = _GLOBAL_CONFIG
    for part in parts:
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


class _FakeConfig:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def get(self, key, default=None):
        return self.values.get(key, default)


class _FakeModuleBase:
    settings = {}

    def __init__(self):
        self.name = "mail"
        defaults = {key: value.get("default") for key, value in getattr(self, "settings", {}).items()}
        self.config = _FakeConfig(defaults)
        self.disabled_tools = []

    def log(self, category, message):
        pass

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}


def _tool(func=None, bypass_timeout=False, approval=False, reason=""):
    def decorator(f):
        f._is_tool = True
        f._bypass_timeout = bypass_timeout
        return f
    return decorator(func) if func is not None else decorator


_core = types.ModuleType("core")
_core.current_user = contextvars.ContextVar("current_user", default=None)
_core.log = lambda category, message: None
_core.detail_error = lambda error: str(error)
_core.get_path = lambda path: path
_core.get_data_path = lambda subpath=None, user=None: os.path.join(ROOT, "data", user or "")
_core.storage = types.SimpleNamespace(StorageDict=lambda *args, **kwargs: {})

_config_mod = types.ModuleType("core.config")
_config_mod.get = _config_get
_module_mod = types.ModuleType("core.module")
_module_mod.Module = _FakeModuleBase
_module_mod.tool = _tool
_core.config = _config_mod
_core.module = _module_mod
sys.modules["core"] = _core
sys.modules["core.config"] = _config_mod
sys.modules["core.module"] = _module_mod

_spec = importlib.util.spec_from_file_location(
    "ol_mail_panel_under_test", os.path.join(ROOT, "modules", "mail", "module.py"))
mail = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mail)


def run(coro):
    return asyncio.run(coro)


def content(result):
    if isinstance(result, dict) and "content" in result:
        return result["content"]
    return result


def failed(result):
    if not isinstance(result, dict):
        return False
    return result.get("success") is False or result.get("status") == "error"


def all_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from all_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from all_keys(item)


class MailPanelRoutesTest(unittest.TestCase):
    def setUp(self):
        _GLOBAL_CONFIG["modules"]["enabled"] = ["mail"]
        self.mail = mail.Mail()

    def test_routes_are_private_get_routes_and_not_tools(self):
        for name, path in (("_route_accounts", "accounts"), ("_route_recent", "recent"),
                           ("_route_message", "message")):
            method = getattr(type(self.mail), name)
            self.assertEqual(method._ui_route, {"path": path, "method": "GET", "admin_only": False})
            self.assertTrue(name.startswith("_route_"))
            self.assertFalse(getattr(method, "_is_tool", False), name)
            self.assertTrue(asyncio.iscoroutinefunction(method), name)
            self.assertEqual(list(inspect.signature(method).parameters), ["self", "body", "query"])

    def test_accounts_route_returns_only_sanitized_account_data(self):
        # source accounts carry every secret the real store can contain; only the
        # panel's public fields may reach the browser
        raw_accounts = {
            "alice@example.com": {
                "id": "alice@example.com",
                "email": "alice@example.com",
                "provider": "gmail",
                "password": "app-password-secret",
                "token": {"access_token": "access-secret"},
                "refresh_token": "refresh-secret",
                "client_secret": "client-secret",
                "scopes": ["https://mail.google.com/"],
                "added": "2026-12-01T00:00:00",
            }
        }

        async def fake_panel_accounts(self):
            return {
                "accounts": [self._panel_account(dict(account)) for account in raw_accounts.values()],
                "providers": [{"id": key, **value} for key, value in mail.PROVIDERS.items()],
                "google_signin": True,
                "microsoft_signin": False,
                "calendar_wanted": False,
            }

        with patch.object(mail.Mail, "_panel_accounts", fake_panel_accounts):
            payload = content(run(self.mail._route_accounts()))

        self.assertIsInstance(payload, dict)
        for key in ("accounts", "providers", "google_signin", "microsoft_signin", "calendar_wanted"):
            self.assertIn(key, payload)
        self.assertEqual(payload["accounts"][0]["email"], "alice@example.com")
        self.assertEqual(payload["accounts"][0]["provider_title"], "Gmail")

        for key in all_keys(payload):
            lowered = key.lower()
            for marker in ("password", "token", "refresh", "client_secret", "secret"):
                self.assertNotIn(marker, lowered, f"{key!r} leaked from the raw account")
        blob = json.dumps(payload, sort_keys=True)
        for value in ("app-password-secret", "access-secret", "refresh-secret", "client-secret"):
            self.assertNotIn(value, blob)

    def test_recent_route_forwards_defaults_and_validated_query_values(self):
        expected = {"accounts": [{"account": "alice@example.com", "messages": []}]}
        with patch.object(mail.Mail, "check_inbox", new_callable=AsyncMock) as check:
            check.return_value = expected
            result = run(self.mail._route_recent())
            check.assert_awaited_once_with(query="", unread_only=False, days=7, limit=25, account="")
            self.assertEqual(content(result), expected)

        query = {"query": "invoice", "unread_only": "true", "days": "14", "limit": "10",
                 "account": "alice@example.com"}
        with patch.object(mail.Mail, "check_inbox", new_callable=AsyncMock) as check:
            check.return_value = expected
            run(self.mail._route_recent(query=query))
            check.assert_awaited_once_with(query="invoice", unread_only=True, days=14, limit=10,
                                          account="alice@example.com")

        with patch.object(mail.Mail, "check_inbox", new_callable=AsyncMock) as check:
            run(self.mail._route_recent(query={"unread_only": "0", "days": "oops", "limit": "oops"}))
            forwarded = check.await_args.kwargs
            self.assertFalse(forwarded["unread_only"])
            self.assertIsInstance(forwarded["days"], int)
            self.assertGreaterEqual(forwarded["days"], 0)
            self.assertIsInstance(forwarded["limit"], int)
            self.assertGreaterEqual(forwarded["limit"], 0)
            self.assertLessEqual(forwarded["limit"], 25)

        self.mail.config.values["max_results"] = 5
        try:
            with patch.object(mail.Mail, "check_inbox", new_callable=AsyncMock) as check:
                run(self.mail._route_recent(query={"limit": "999"}))
                self.assertLessEqual(check.await_args.kwargs["limit"], 5)
        finally:
            self.mail.config.values["max_results"] = 25

    def test_message_route_requires_id_and_forwards_it(self):
        expected = {"notice": "untrusted", "email": {"subject": "Invoice"}}
        with patch.object(mail.Mail, "read_email", new_callable=AsyncMock) as read:
            read.return_value = expected
            result = run(self.mail._route_message(query={"id": "alice@example.com|INBOX|7"}))
            read.assert_awaited_once_with("alice@example.com|INBOX|7")
            self.assertEqual(content(result), expected)

        for query in (None, {}, {"id": ""}, {"id": "   "}):
            with patch.object(mail.Mail, "read_email", new_callable=AsyncMock) as read:
                result = run(self.mail._route_message(query=query))
                self.assertTrue(failed(result), f"missing id must fail: {query!r} -> {result!r}")
                read.assert_not_awaited()

    def _assert_routes_refuse(self):
        with patch.object(mail.Mail, "_panel_accounts", new_callable=AsyncMock) as accounts, \
                patch.object(mail.Mail, "check_inbox", new_callable=AsyncMock) as recent, \
                patch.object(mail.Mail, "read_email", new_callable=AsyncMock) as read:
            accounts.return_value = {"accounts": []}
            recent.return_value = {"accounts": []}
            read.return_value = {"email": {}}
            calls = (
                lambda: self.mail._route_accounts(),
                lambda: self.mail._route_recent(),
                lambda: self.mail._route_message(query={"id": "alice@example.com|INBOX|7"}),
            )
            for make_call in calls:
                self.assertTrue(failed(run(make_call())))
            accounts.assert_not_awaited()
            recent.assert_not_awaited()
            read.assert_not_awaited()

    def test_routes_refuse_when_mail_module_is_disabled(self):
        previous = list(_GLOBAL_CONFIG["modules"]["enabled"])
        _GLOBAL_CONFIG["modules"]["enabled"] = []
        try:
            self._assert_routes_refuse()
        finally:
            _GLOBAL_CONFIG["modules"]["enabled"] = previous

    def test_routes_refuse_when_webui_extension_is_disabled(self):
        self.mail.config.values["enable_webui_extension"] = False
        try:
            self._assert_routes_refuse()
        finally:
            self.mail.config.values.pop("enable_webui_extension", None)

    def test_routes_run_as_the_current_webui_user(self):
        seen = []
        fake_user = types.SimpleNamespace(get=lambda: "webui-user")

        async def accounts_helper(self):
            seen.append(("accounts", fake_user.get()))
            return {"accounts": []}

        async def recent_helper(*args, **kwargs):
            seen.append(("recent", fake_user.get()))
            return {"accounts": []}

        async def read_helper(*args, **kwargs):
            seen.append(("message", fake_user.get()))
            return {"email": {}}

        with patch.object(_core, "current_user", fake_user):
            with patch.object(mail.Mail, "_panel_accounts", accounts_helper):
                run(self.mail._route_accounts())
            with patch.object(mail.Mail, "check_inbox", recent_helper):
                run(self.mail._route_recent())
            with patch.object(mail.Mail, "read_email", read_helper):
                run(self.mail._route_message(query={"id": "alice@example.com|INBOX|7"}))

        self.assertEqual(seen, [("accounts", "webui-user"), ("recent", "webui-user"),
                                ("message", "webui-user")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
