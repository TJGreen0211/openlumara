"""
Self-contained tests for the WebUI extension system (adapted from the original project; see
PROVENANCE.md): channels/webui/ui_extensions.py, channels/webui/api.py and the
/ext-assets/ and /api/ext/ routes in channels/webui/channel.py.

A throwaway module folder (`ext_test`) ships templates, assets and routes:
  - slot macros render into the core template they mirror, with the module's settings
  - modals and sidebar tabs are discovered; a broken template is skipped, not fatal
  - css/js are listed for the page and served, without escaping the module folder
  - routes run as the logged-in user, admin_only routes are admin-only, writes need
    the CSRF token, and unknown paths/methods give 404/405

Like test_settings_save.py, it injects a stand-in `core` module, so the app is never
bootstrapped.

Run:  venv\\Scripts\\python tests\\test_webui_extensions.py
"""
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
sys.path.insert(0, ROOT)  # channel.py imports channels.webui.* (as upstream does)

try:
    from fastapi.testclient import TestClient
except ImportError:
    TestClient = None

_global_config = {"modules": {"enabled": ["ext_test"]}, "user_modules": {"enabled": []}}


def _config_get(*keys, default=None):
    keys = list(keys)
    if keys and not isinstance(keys[-1], str):
        default = keys.pop()
    value = _global_config
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return default
        value = value[key]
    return value


_config_mod = types.ModuleType("core.config")
_config_mod.get = _config_get

_core_mod = types.ModuleType("core")
_core_mod.debug = False
_core_mod.log = lambda category, msg: None
_core_mod.detail_error = lambda e: str(e)
_core_mod.get_path = lambda p: os.path.abspath(p)
_core_mod.current_user = contextvars.ContextVar("current_user", default=None)
_core_mod.config = _config_mod
# root() reads these category constants; the fake channel only renders pages.
_scheduler_mod = types.ModuleType("core.scheduler")
_scheduler_mod.CHECKINS_CATEGORY = "Check-ins"
_core_mod.scheduler = _scheduler_mod
_chat_mod = types.ModuleType("core.chat")
_chat_mod.MEETINGS_CATEGORY = "Meetings"
# a panel write asks for the user's system prompts to be built again at their next turn
PROMPT_REFRESHES = []
_chat_mod.refresh_user_system_prompts = PROMPT_REFRESHES.append
_core_mod.chat = _chat_mod
sys.modules["core"] = _core_mod

_channel_mod = types.ModuleType("core.channel")
_channel_mod.Channel = type("Channel", (), {})
_core_mod.channel = _channel_mod

# the extension loader finds module folders through the `modules` package's __path__;
# point it at a temp folder holding only the fixture module
_MODULES_DIR = tempfile.mkdtemp(prefix="openlumara_ext_test_")
_modules_pkg = types.ModuleType("modules")
_modules_pkg.__path__ = [_MODULES_DIR]
sys.modules["modules"] = _modules_pkg

_spec = importlib.util.spec_from_file_location(
    "ol_webui_ext_test", os.path.join(ROOT, "channels", "webui", "channel.py"))
webui_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(webui_mod)

import channels.webui.api as webui  # noqa: E402  (the decorator modules use)


def _write(rel, text):
    path = os.path.join(_MODULES_DIR, "ext_test", *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


_write("webui/templates/chat/header.html",
       '{% macro right() %}<span id="ext-right">{{ module_config.get("label") }}</span>{% endmacro %}')
_write("webui/templates/chat/input.html", "{% macro before_input() %}{% if %}{% endmacro %}")  # broken
_write("webui/templates/modals/ext_modal.html", '<div id="ext-modal">{{ module_config.get("label") }}</div>')
_write("webui/templates/sidebars/my_panel.html", '<div id="ext-panel"></div>')
_write("webui/templates/sidebars/my_panel.svg", '<svg id="ext-icon"></svg>')
_write("webui/assets/css/ext.css", "#ext-right { color: red; }")
_write("webui/assets/js/ext.js", "console.log('ext');")
_write("secret.txt", "outside the assets folder")


def _write_sidebar_tab(module, name):
    """Create one discoverable sidebar HTML/SVG fixture for a module."""
    base = os.path.join(_MODULES_DIR, module, "webui", "templates", "sidebars")
    os.makedirs(base, exist_ok=True)
    paths = []
    for suffix, content in (
        (".html", f"<div id=\"{module}-{name}\"></div>"),
        (".svg", f"<svg id=\"{module}-{name}-icon\"></svg>"),
    ):
        path = os.path.join(base, name + suffix)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        paths.append(path)
    return paths


class _ModuleConfig:
    def __init__(self, values):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)


class ExtTestModule:
    settings = {"label": {"type": "text", "default": ""}}

    def __init__(self):
        self.name = "ext_test"
        self.config = _ModuleConfig({"label": "from settings"})

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}

    @webui.route("whoami")
    async def _route_whoami(self, body=None, query=None):
        return {"user": _core_mod.current_user.get(), "query": query}

    @webui.route("echo", method="POST")
    async def _route_echo(self, body=None, query=None):
        return self.result(body)

    @webui.route("fails")
    async def _route_fails(self, body=None, query=None):
        return self.result("nope", success=False)

    @webui.route("raises")
    async def _route_raises(self, body=None, query=None):
        raise RuntimeError("boom")

    @webui.route("danger", method="POST", admin_only=True)
    async def _route_danger(self, body=None, query=None):
        return "done"

    @webui.route("page")
    async def _route_page(self, body=None, query=None):
        import fastapi.responses
        return fastapi.responses.HTMLResponse(f"<p>{_core_mod.current_user.get()}</p>")


class _SidebarFixtureModule:
    settings = {}

    def __init__(self, name):
        self.name = name
        self.config = _ModuleConfig({})


class _FakeConfig:
    def __init__(self, values):
        self._values = dict(values)

    def get(self, key, default=None):
        return self._values.get(key, default)


class _FakeManager:
    def __init__(self, module_names=None):
        if module_names is None:
            self.modules = {"ext_test": ExtTestModule()}
        else:
            self.modules = {name: _SidebarFixtureModule(name) for name in module_names}


class _FakeUsers:
    roles = {"root": "admin", "bob": "user"}

    def authenticate(self, username, password):
        return {"username": username, "role": self.roles[username]}

    def is_session_valid(self, username, epoch):
        return True

    def get_user(self, username):
        return {"role": self.roles[username]} if username in self.roles else None


class _FakeChannel(webui_mod.ui_extensions.UiExtensionsMixin):
    # these live on Webui, not the mixin, but the fake channel needs them to
    # render the same page context and service-worker list as the real server
    _compute_cache_version = webui_mod.Webui._compute_cache_version
    _compute_sw_assets = webui_mod.Webui._compute_sw_assets

    def __init__(self, tmp_dir, require_login=True, module_names=None):
        from fastapi.templating import Jinja2Templates
        self.name = "webui"
        self.config = _FakeConfig({"require_login": require_login, "login_lifetime": 30})
        self.assets_path = tmp_dir
        self.path = tmp_dir
        self.manager = _FakeManager(module_names)
        self.user_manager = _FakeUsers()
        self.login_attempts = {}
        self.logs = []
        self.template_path = os.path.join(ROOT, "channels", "webui", "templates")
        self.templates = Jinja2Templates(directory=self.template_path)
        self.setup_ui_extensions()
        self.version = "test"
        self._sw_version = self._compute_cache_version()
        self._sw_assets = self._compute_sw_assets()

    def log(self, category, message):
        self.logs.append((category, message))

    def _get_session_secret(self):
        return "test-session-secret"

    def extension_sidebars(self):
        """Public sidebar output used by the template."""
        return self.templates.env.globals["extension_sidebars"]()

    async def _set_as_active_channel(self):
        pass


def _session(client):
    """the signed session cookie's payload (starlette: base64 json, then the signature)"""
    raw = client.cookies.get("session").split(".")[0]
    return json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4)))


def _make_core_asset_dirs(tmp_dir):
    """root() lists these folders; the fake channel starts with an empty tmp dir."""
    # assets_path is the tmp dir itself for /assets, while _compute_sw_assets()
    # scans <path>/assets; make both shapes available.
    for rel in ("css", "js/stores", "js/utils", "assets/css", "assets/js/stores", "assets/js/utils"):
        os.makedirs(os.path.join(tmp_dir, *rel.split("/")), exist_ok=True)


class TemplateExtensionTest(unittest.TestCase):
    def setUp(self):
        self.channel = _FakeChannel(tempfile.gettempdir())
        self.env = self.channel.templates.env

    def test_slot_renders_into_the_core_template_with_module_settings(self):
        html = self.env.get_template("chat/header.html").render(config=_FakeConfig({}))
        self.assertIn('<span id="ext-right">from settings</span>', html)

    def test_broken_extension_template_is_skipped_and_logged(self):
        html = self.env.get_template("chat/input.html").render(config=_FakeConfig({}))
        self.assertIn('id="user-input"', html, "the core template still renders")
        self.assertTrue(any("chat/input.html" in message for _, message in self.channel.logs))

    def test_modals_and_sidebar_tabs_are_discovered(self):
        modals = self.env.globals["extension_modals"]()
        self.assertEqual([m["template"] for m in modals], ["ext_test/modals/ext_modal.html"])
        self.assertEqual(modals[0]["config"], {"label": "from settings"})

        tabs = self.env.globals["extension_sidebars"]()
        self.assertEqual(len(tabs), 1)
        self.assertEqual(tabs[0]["label"], "My Panel")
        self.assertIn('id="ext-icon"', str(tabs[0]["icon"]))

    def test_saved_module_settings_show_on_the_next_render(self):
        module = self.channel.manager.modules["ext_test"]
        self.env.globals["extension_modals"]()
        self.env.globals["extension_sidebars"]()
        module.config.values["label"] = "saved later"
        try:
            self.assertEqual(self.env.globals["extension_modals"]()[0]["config"], {"label": "saved later"})
            self.assertEqual(self.env.globals["extension_sidebars"]()[0]["config"], {"label": "saved later"})
            html = self.env.get_template("modals/index.html").render(config=_FakeConfig({}))
            self.assertIn('<div id="ext-modal">saved later</div>', html)
        finally:
            module.config.values["label"] = "from settings"

    def test_modal_is_included_in_the_modal_area(self):
        html = self.env.get_template("modals/index.html").render(config=_FakeConfig({}))
        self.assertIn('<div id="ext-modal">from settings</div>', html)

    def test_asset_urls(self):
        self.assertEqual(self.channel._ui_asset_urls("css"), ["/ext-assets/ext_test/css/ext.css"])
        self.assertEqual(self.channel._ui_asset_urls("js"), ["/ext-assets/ext_test/js/ext.js"])

    def test_disabled_extension_contributes_nothing(self):
        module = self.channel.manager.modules["ext_test"]
        module.config.values["enable_webui_extension"] = False
        try:
            self.channel.setup_ui_extensions()
            self.assertEqual(self.channel._ui_asset_urls("css"), [])
            self.assertEqual(self.env.globals["extension_modals"](), [])
        finally:
            del module.config.values["enable_webui_extension"]


class SidebarTabOrderTest(unittest.TestCase):
    KNOWN_ORDER = (
        ("scheduler", "check-ins"),
        ("meetings", "meetings"),
        ("calendar", "calendar"),
        ("mail", "email"),
        ("memory", "memories"),
        ("docs", "docs"),
        ("shell", "terminal"),
    )

    @classmethod
    def setUpClass(cls):
        for module, name in cls.KNOWN_ORDER + (("alpha", "extra"), ("zeta", "extra")):
            _write_sidebar_tab(module, name)

    def setUp(self):
        original_enabled = _global_config["modules"]["enabled"]

        def restore_enabled():
            _global_config["modules"]["enabled"] = original_enabled

        self.addCleanup(restore_enabled)

    def _channel(self, module_names):
        _global_config["modules"]["enabled"] = list(module_names)
        return _FakeChannel(tempfile.gettempdir(), module_names=module_names)

    def _tabs(self, channel):
        return channel.extension_sidebars()

    def _keys(self, tabs):
        return [(tab["module"], tab["name"]) for tab in tabs]

    def _add_jobs_tab(self):
        for path in _write_sidebar_tab("scheduler", "jobs"):
            self.addCleanup(os.remove, path)

    def test_known_sidebar_tabs_use_approved_order(self):
        channel = self._channel(["docs", "memory", "mail", "calendar", "meetings", "scheduler", "shell"])
        self.assertEqual(self._keys(self._tabs(channel)), list(self.KNOWN_ORDER))

    def test_unknown_sidebar_tabs_sort_after_known_tabs_alphabetically(self):
        channel = self._channel(
            ["zeta", "docs", "memory", "alpha", "mail", "calendar", "meetings", "scheduler", "shell"])
        expected = list(self.KNOWN_ORDER) + [("alpha", "extra"), ("zeta", "extra")]
        self.assertEqual(self._keys(self._tabs(channel)), expected)

    def test_scheduler_checkins_label_uses_checkins_spelling(self):
        channel = self._channel(["scheduler"])
        tabs = self._tabs(channel)
        self.assertEqual(len(tabs), 1)
        self.assertEqual(tabs[0]["label"], "Check-ins")

    def test_scheduler_jobs_is_not_in_known_order_and_falls_back_after_known_tabs(self):
        self._add_jobs_tab()
        channel = self._channel(["scheduler", "docs", "memory", "mail", "calendar", "meetings", "shell"])
        expected = list(self.KNOWN_ORDER) + [("scheduler", "jobs")]
        self.assertEqual(self._keys(self._tabs(channel)), expected)


@unittest.skipIf(TestClient is None, "fastapi test client not installed")
class ExtensionAssetVersioningTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_ext_versions_")
        _make_core_asset_dirs(self.tmp)
        self.channel = _FakeChannel(self.tmp)
        self.client = TestClient(await webui_mod.create_fastapi(self.channel), follow_redirects=False)
        self.assertEqual(self.client.post("/login", data={"username": "bob", "password": "x"}).status_code, 303)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _expected_urls(self):
        return self.channel._ui_asset_urls("css") + self.channel._ui_asset_urls("js")

    def _versioned(self, url):
        if f"v={self.channel._sw_version}" in url:
            return url
        separator = "&" if "?" in url else "?"
        return f"{url}{separator}v={self.channel._sw_version}"

    def test_index_renders_versioned_extension_asset_urls(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200, response.text[:500])
        expected = [self._versioned(url) for url in self._expected_urls()]
        self.assertTrue(expected, "the ext_test fixture ships CSS and JS assets")
        for url in expected:
            self.assertIn(url, response.text)

    def test_artifacts_menu_entry_follows_the_coder_module(self):
        # fork: the kebab menu's artifacts entry; the panel's routes need the coder
        from channels.webui.routes.pages import _coder_enabled

        self.assertFalse(_coder_enabled(self.channel))
        self.channel.manager.modules["coder"] = _SidebarFixtureModule("coder")
        self.assertFalse(_coder_enabled(self.channel))   # loaded but disabled (until a restart)
        original_enabled = _global_config["modules"]["enabled"]
        self.addCleanup(lambda: _global_config["modules"].__setitem__("enabled", original_enabled))
        _global_config["modules"]["enabled"] = original_enabled + ["coder"]
        self.assertTrue(_coder_enabled(self.channel))

        header = self.channel.templates.env.get_template("chat/header.html")
        shown = header.render(config=_FakeConfig({}), artifacts_enabled=True)
        self.assertIn('id="kebab-artifacts"', shown)
        self.assertIn("$store.artifact.openPanel()", shown)
        self.assertNotIn('id="kebab-artifacts"', header.render(config=_FakeConfig({}), artifacts_enabled=False))

    def test_sw_asset_list_includes_versioned_extension_assets(self):
        sw_assets = self.channel._compute_sw_assets()
        expected = [self._versioned(url) for url in self._expected_urls()]
        self.assertTrue(expected, "the ext_test fixture ships CSS and JS assets")
        for url in expected:
            self.assertIn(url, sw_assets)

    def test_versioned_extension_assets_are_immutable(self):
        url = self._versioned(self._expected_urls()[0])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text[:200])
        self.assertEqual(
            response.headers["cache-control"], "public, max-age=31536000, immutable")

    def test_a_missing_versioned_asset_is_not_cached(self):
        response = self.client.get("/ext-assets/ext_test/css/missing.css?v=abc")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.headers["cache-control"], "no-store")


class ServiceWorkerAssetCoverageTest(unittest.TestCase):
    def test_sw_js_has_offline_coverage_for_extension_assets(self):
        with open(os.path.join(ROOT, "channels", "webui", "sw.js"), encoding="utf-8") as fh:
            sw_source = fh.read()

        ext_index = sw_source.find("/ext-assets/")
        self.assertNotEqual(
            ext_index, -1,
            "sw.js must precache /ext-assets/ URLs or include them in its versioned cache-first branch"
        )
        context = sw_source[max(0, ext_index - 1000):ext_index + 1000]
        self.assertTrue(
            "searchParams.has('v')" in context or "ASSETS_TO_CACHE" in context or "cache.put" in context,
            "/ext-assets/ must be in the versioned cache-first branch or the precache list"
        )


@unittest.skipIf(TestClient is None, "fastapi test client not installed")
class RouteTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_ext_routes_")
        self.channel = _FakeChannel(self.tmp)
        self.client = TestClient(await webui_mod.create_fastapi(self.channel), follow_redirects=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self, username):
        self.assertEqual(self.client.post("/login", data={"username": username, "password": "x"}).status_code, 303)
        return {"X-CSRF-Token": _session(self.client)["_csrf"]}

    def test_routes_need_a_login(self):
        self.assertEqual(self.client.get("/api/ext/ext_test/whoami").status_code, 401)

    def test_the_manifest_and_icons_need_no_login(self):
        # the browser fetches the manifest without cookies (installing the app, which
        # iOS needs for push), and a notification loads its icon: upstream's sw_paths
        shutil.copy(os.path.join(ROOT, "channels", "webui", "manifest.json"), self.tmp)
        shutil.copy(os.path.join(ROOT, "channels", "webui", "icon-192.png"), self.tmp)
        self.channel.path = self.tmp
        self.assertEqual(self.client.get("/manifest.json").json()["start_url"], "/")
        self.assertEqual(self.client.get("/icon-192.png").headers["content-type"], "image/png")
        self.assertEqual(self.client.get("/", follow_redirects=False).status_code, 303)

    def test_route_runs_as_the_logged_in_user(self):
        self._login("bob")
        resp = self.client.get("/api/ext/ext_test/whoami?days=7").json()
        self.assertEqual(resp, {"success": True, "data": {"user": "bob", "query": {"days": "7"}}})

    def test_result_envelope_and_errors(self):
        headers = self._login("bob")
        PROMPT_REFRESHES.clear()
        resp = self.client.post("/api/ext/ext_test/echo", json={"a": 1}, headers=headers).json()
        self.assertEqual(resp, {"success": True, "data": {"a": 1}})
        # a panel changed something the system prompt may list: bob's chats, next turn
        self.assertEqual(PROMPT_REFRESHES, ["bob"])
        self.assertEqual(self.client.get("/api/ext/ext_test/fails").json(), {"success": False, "data": "nope"})
        self.assertEqual(PROMPT_REFRESHES, ["bob"])  # reads don't
        self.assertEqual(self.client.get("/api/ext/ext_test/raises").json(), {"success": False, "data": "boom"})

    def test_a_route_can_answer_with_a_page(self):
        # fork: a ready-made response goes out as it is (the mcp module's sign-in return page)
        self._login("bob")
        resp = self.client.get("/api/ext/ext_test/page")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.headers["content-type"].startswith("text/html"))
        self.assertEqual(resp.text, "<p>bob</p>")

    def test_writes_need_the_csrf_token(self):
        self._login("bob")
        resp = self.client.post("/api/ext/ext_test/echo", json={"a": 1})
        self.assertEqual(resp.status_code, 403)

    def test_admin_only_route(self):
        headers = self._login("bob")
        self.assertEqual(self.client.post("/api/ext/ext_test/danger", headers=headers).status_code, 403)
        headers = self._login("root")
        resp = self.client.post("/api/ext/ext_test/danger", headers=headers)
        self.assertEqual(resp.json(), {"success": True, "data": "done"})

    def test_unknown_module_path_and_wrong_method(self):
        headers = self._login("bob")
        self.assertEqual(self.client.get("/api/ext/nope/whoami").status_code, 404)
        self.assertEqual(self.client.get("/api/ext/ext_test/nope").status_code, 404)
        self.assertEqual(self.client.post("/api/ext/ext_test/whoami", headers=headers).status_code, 405)

    def test_assets_are_served_but_never_outside_the_assets_folder(self):
        self._login("bob")
        resp = self.client.get("/ext-assets/ext_test/css/ext.css")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("#ext-right", resp.text)
        self.assertEqual(resp.headers["cache-control"], "no-cache")
        for path in ("/ext-assets/ext_test/../../secret.txt", "/ext-assets/ext_test/%2e%2e/%2e%2e/secret.txt",
                     "/ext-assets/ext_test/..%2f..%2fsecret.txt", "/ext-assets/nope/css/ext.css"):
            self.assertEqual(self.client.get(path).status_code, 404, path)


def tearDownModule():
    shutil.rmtree(_MODULES_DIR, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
