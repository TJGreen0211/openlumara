"""
Self-contained unit test for the /api/settings/save and /api/settings/load routes
in channels/webui/channel.py:
  - module settings apply to the whole server: an admin's save lands in the global
    config, a regular user's save never touches it
  - a save merges into the global config, so whatever the payload leaves out stays
    (it used to replace it, which wiped modules.settings from config.yml and left
    every module without settings until the next restart)
  - stale per-user module settings in data/{username}/config.json are ignored

Like test_html_preview.py, it injects a lightweight stand-in `core` module into
sys.modules, so the app is never bootstrapped. _merge_user_config_over and
_deep_merge are lifted out of the REAL core/config.py so the merge rules under test
are the real ones.

Run:  venv\\Scripts\\python tests\\test_settings_save.py
"""
import ast
import base64
import contextvars
import copy
import json
import importlib.util
import os
import shutil
import sys
import tempfile
import types
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # channel.py imports channels.webui.* (as upstream does)

try:
    from fastapi.testclient import TestClient
except ImportError:
    TestClient = None


class _FakeConfig:
    def __init__(self, values):
        self._values = dict(values)

    def get(self, key, default=None):
        return self._values.get(key, default)


class _FakeGlobalConfig(dict):
    """load(data) replaces everything, like core.storage.StorageDict. load() with no data
    re-reads `disk` when a test has put something there (an edit made outside this copy)"""
    disk = None

    def load(self, data=None):
        if data is None and self.disk is not None:
            data, self.disk = self.disk, None
        if data is not None:
            self.clear()
            self.update(data)
        return True

    def save(self):
        pass


def _real_config_functions():
    """pulls functions out of core/config.py without importing it (that needs the whole app)"""
    with open(os.path.join(ROOT, "core", "config.py"), encoding="utf-8") as f:
        tree = ast.parse(f.read())
    wanted = {"_deep_merge", "_merge_user_config_over"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    namespace = {"copy": copy}
    exec(compile(ast.Module(nodes, []), "core/config.py", "exec"), namespace)
    return namespace


_real = _real_config_functions()

_user_configs = {}

_config_mod = types.ModuleType("core.config")
_config_mod.config = _FakeGlobalConfig()
_config_mod.default_config = {}
_config_mod.PER_USER_KEYS = {"api", "model", "appearance", "audio"}
_config_mod.PER_USER_CORE_KEYS = {"auto_resume_chats", "cmd_prefix", "tool_timeout"}
_config_mod.load_user_config = lambda username: _user_configs.get(username, {})
_config_mod.save_user_config = lambda username, data: _user_configs.__setitem__(username, data)
_config_mod.UserConfigError = type("UserConfigError", (Exception,), {})


def _config_get(*keys, default=None):
    """core.config.get over the global config (a non-string last argument is the default)"""
    keys = list(keys)
    if keys and not isinstance(keys[-1], str):
        default = keys.pop()
    value = _config_mod.config
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return default
        value = value[key]
    return value


_config_mod.get = _config_get

_real["default_config"] = _config_mod.default_config
_real["load_user_config"] = _config_mod.load_user_config
_real["PER_USER_KEYS"] = _config_mod.PER_USER_KEYS
_real["PER_USER_CORE_KEYS"] = _config_mod.PER_USER_CORE_KEYS
_config_mod._deep_merge = _real["_deep_merge"]
_config_mod._merge_user_config_over = _real["_merge_user_config_over"]

_core_mod = types.ModuleType("core")
_core_mod.debug = False
_core_mod.log = lambda category, msg: None
_core_mod.detail_error = lambda e: str(e)
_core_mod.get_path = lambda p: os.path.abspath(p)
_core_mod.current_user = contextvars.ContextVar("current_user", default=None)
_core_mod.config = _config_mod
# a saved setting makes every chat build its frozen system prompt again
PROMPT_REFRESHES = []
_core_mod.chat = types.SimpleNamespace(refresh_system_prompts=lambda: PROMPT_REFRESHES.append(1))
sys.modules["core"] = _core_mod

_channel_mod = types.ModuleType("core.channel")
_channel_mod.Channel = type("Channel", (), {})
_core_mod.channel = _channel_mod

_spec = importlib.util.spec_from_file_location(
    "ol_webui_settings_test", os.path.join(ROOT, "channels", "webui", "channel.py"))
webui_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(webui_mod)


class _FakeManager:
    def __init__(self):
        self.modules = {}
        self.reloaded = []

    async def reload_module(self, name):
        self.reloaded.append(name)


class _FakeExtensionModule:
    """Minimal module with a discoverable WebUI extension."""
    settings = {"label": {"type": "text", "default": ""}}

    def __init__(self):
        self.name = "ext_settings_save"
        self.config = _FakeConfig({"enable_webui_extension": True, "label": "from settings"})


class _FakeUsers:
    roles = {"root": "admin", "bob": "user"}

    def __init__(self):
        self.passwords = {"root": "old", "bob": "old"}
        self.session_epochs = {"root": 0, "bob": 0}
        self.fail_change = False

    def authenticate(self, username, password):
        return {
            "username": username,
            "role": self.roles[username],
            "session_epoch": self.session_epochs[username],
        }

    def get_user(self, username):
        return {"role": self.roles[username]} if username in self.roles else None

    def verify_password(self, username, password):
        return self.passwords.get(username) == password

    def is_session_valid(self, username, epoch):
        return self.session_epochs.get(username) == epoch

    def change_password(self, username, password):
        if self.fail_change or username not in self.passwords:
            return False
        self.passwords[username] = password
        self.session_epochs[username] += 1
        return True


class _FakeWebsocketManager:
    def __init__(self):
        self.closed = []

    async def close_where(self, **kwargs):
        self.closed.append(kwargs)


class _FakeChannel(webui_mod.ui_extensions.UiExtensionsMixin):
    def __init__(self, tmp_dir, require_login=True):
        self.name = "webui"
        self.config = _FakeConfig({"require_login": require_login, "login_lifetime": 30})
        self.assets_path = tmp_dir
        self.path = tmp_dir
        self.manager = _FakeManager()
        self.user_manager = _FakeUsers()
        self.websocket_manager = _FakeWebsocketManager()
        self.login_attempts = {}
        # the real templates and extension loader (no module ships webui files here)
        from fastapi.templating import Jinja2Templates
        self.template_path = os.path.join(ROOT, "channels", "webui", "templates")
        self.templates = Jinja2Templates(directory=self.template_path)
        self.ui_extension_setups = 0
        self.setup_ui_extensions()

    def setup_ui_extensions(self):
        self.ui_extension_setups += 1
        super().setup_ui_extensions()

    def log(self, *args, **kwargs):
        pass

    def _get_session_secret(self):
        return "test-session-secret"


class _ExtensionFakeChannel(webui_mod.Webui, _FakeChannel):
    """Fake channel with the real Webui methods, so asset version changes are observable."""

    def _get_session_secret(self):
        return "test-session-secret"


def _global_config():
    return {
        "core": {"data_folder": "data"},
        "channels": {"enabled": ["webui"], "settings": {"webui": {"port": 3000}}},
        "modules": {
            "enabled": ["coder"],
            "disabled": [],
            "disabled_prompts": ["calendar"],
            "settings": {
                "coder": {"sandbox_paths": ["coder"], "global_line_limit": 1000},
                "memory": {"top_k": 5},
            },
        },
    }


@unittest.skipIf(TestClient is None, "fastapi test client not installed")
class _SettingsTest(unittest.IsolatedAsyncioTestCase):
    require_login = True

    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_settings_test_")
        _config_mod.config.load(_global_config())
        _user_configs.clear()
        self.channel = _FakeChannel(self.tmp, require_login=self.require_login)
        self.client = TestClient(await webui_mod.create_fastapi(self.channel), follow_redirects=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self, username):
        self.assertEqual(self.client.post("/login", data={"username": username, "password": "x"}).status_code, 303)

    def _csrf_headers(self):
        raw = self.client.cookies.get("session").split(".")[0]
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4))
        return {"X-CSRF-Token": json.loads(decoded)["_csrf"]}

    def _save(self, payload):
        resp = self.client.post("/api/settings/save", json=payload)
        self.assertTrue(resp.json()["success"], resp.text)


class AdminSaveTest(_SettingsTest):
    async def test_payload_without_module_settings_keeps_them(self):
        # the bug: this emptied modules.settings for the whole server
        self._login("root")
        self._save({"modules": {"enabled": ["coder"], "disabled": []}})
        settings = _config_mod.config["modules"]["settings"]
        self.assertEqual(settings["coder"]["sandbox_paths"], ["coder"])
        self.assertEqual(settings["memory"], {"top_k": 5})

    async def test_module_settings_apply_to_the_whole_server(self):
        self._login("root")
        self._save({"modules": {"settings": {"coder": {"global_line_limit": 50}}}, "changed_modules": ["coder"]})
        coder = _config_mod.config["modules"]["settings"]["coder"]
        self.assertEqual(coder["global_line_limit"], 50)
        self.assertEqual(coder["sandbox_paths"], ["coder"], "keys left out of the payload must stay")
        self.assertNotIn("modules", _user_configs.get("root", {}))
        self.assertEqual(self.channel.manager.reloaded, ["coder"])
        self.assertEqual(self.channel.ui_extension_setups, 2, "a save rebuilds the webui extensions")

    async def test_keys_the_frontend_never_sends_survive(self):
        self._login("root")
        self._save({"modules": {"enabled": ["coder"], "disabled": [], "settings": {}}})
        self.assertEqual(_config_mod.config["modules"]["disabled_prompts"], ["calendar"])

    async def test_per_user_keys_stay_per_user(self):
        self._login("root")
        self._save({"api": {"url": "http://mine"}, "core": {"cmd_prefix": "!", "data_folder": "elsewhere"}})
        self.assertEqual(_user_configs["root"]["api"], {"url": "http://mine"})
        self.assertEqual(_user_configs["root"]["core"], {"cmd_prefix": "!"})
        self.assertNotIn("api", _config_mod.config)
        self.assertEqual(_config_mod.config["core"]["data_folder"], "elsewhere")

    async def test_replace_paths_drop_removed_dict_keys(self):
        # the key/value editor: a removed/renamed key must not survive the deep merge
        _config_mod.config["modules"]["settings"]["coder"]["aliases"] = {"a": "1", "old": "2"}
        self._login("root")
        self._save({
            "modules": {"settings": {"coder": {"aliases": {"a": "1", "new": "2"}}}},
            "replace_paths": [["modules", "settings", "coder", "aliases"]],
        })
        coder = _config_mod.config["modules"]["settings"]["coder"]
        self.assertEqual(coder["aliases"], {"a": "1", "new": "2"})
        self.assertEqual(coder["sandbox_paths"], ["coder"], "siblings are still merged")
        self.assertNotIn("replace_paths", _config_mod.config)

    async def test_replace_paths_apply_to_per_user_config(self):
        _user_configs["root"] = {"api": {"custom_fields": {"x": "1", "y": "2"}, "url": "http://mine"}}
        self._login("root")
        self._save({
            "api": {"custom_fields": {"x": "1"}},
            "replace_paths": [["api", "custom_fields"], ["modules", "settings", "nope", "missing"]],
        })
        self.assertEqual(_user_configs["root"]["api"], {"custom_fields": {"x": "1"}, "url": "http://mine"})
        self.assertNotIn("nope", _config_mod.config["modules"]["settings"])

    async def test_save_merges_into_the_config_on_disk(self):
        # config.yml changed after this copy was loaded (hand edit, another writer): the save
        # must merge into that, not write the stale in-memory copy back over it
        on_disk = _global_config()
        on_disk["modules"]["settings"]["memory"]["top_k"] = 9
        _config_mod.config.disk = on_disk
        self._login("root")
        self._save({"modules": {"settings": {"coder": {"global_line_limit": 50}}}})
        settings = _config_mod.config["modules"]["settings"]
        self.assertEqual(settings["memory"]["top_k"], 9)
        self.assertEqual(settings["coder"]["global_line_limit"], 50)

    async def test_toggles_apply_to_the_lists_as_they_are_now(self):
        # another panel enabled "notes" since this one loaded; this one turns "coder" off
        _config_mod.config["modules"]["enabled"] = ["coder", "notes"]
        self._login("root")
        self._save({"toggles": {"modules": {"enable": ["lists"], "disable": ["coder"]},
                                "bogus": {"enable": ["x"]}}})
        modules = _config_mod.config["modules"]
        self.assertEqual(modules["enabled"], ["notes", "lists"])
        self.assertEqual(modules["disabled"], ["coder"])
        self.assertEqual(modules["settings"]["coder"]["sandbox_paths"], ["coder"])
        self.assertNotIn("bogus", _config_mod.config)
        self.assertNotIn("toggles", _config_mod.config)

    async def test_an_empty_config_on_disk_is_not_saved_over(self):
        _config_mod.config.disk = {}
        self._login("root")
        resp = self.client.post("/api/settings/save",
                                json={"modules": {"settings": {"coder": {"global_line_limit": 50}}}})
        self.assertFalse(resp.json()["success"])
        self.assertIn("config.yml", resp.json()["data"])
        self.assertEqual(_config_mod.config, _global_config(), "the copy in memory is kept, unchanged")

    async def test_without_replace_paths_dicts_still_merge(self):
        _config_mod.config["modules"]["settings"]["coder"]["aliases"] = {"a": "1"}
        self._login("root")
        self._save({"modules": {"settings": {"coder": {"aliases": {"b": "2"}}}}})
        self.assertEqual(_config_mod.config["modules"]["settings"]["coder"]["aliases"], {"a": "1", "b": "2"})


class OwnPasswordChangeTest(_SettingsTest):
    """A logged-in user can change only their own password."""

    def _change(self, payload, headers=True):
        return self.client.post(
            "/api/me/password",
            json=payload,
            headers=self._csrf_headers() if headers else None,
        )

    async def test_user_changes_only_their_own_password(self):
        self._login("bob")
        resp = self._change({
            "current_password": "old",
            "new_password": "new",
            "username": "root",
        })
        self.assertTrue(resp.json()["success"], resp.text)
        self.assertEqual(self.channel.user_manager.passwords["bob"], "new")
        self.assertEqual(self.channel.user_manager.passwords["root"], "old")

    async def test_wrong_current_password_is_refused(self):
        self._login("bob")
        resp = self._change({"current_password": "wrong", "new_password": "new"})
        self.assertFalse(resp.json()["success"])
        self.assertIn("incorrect", resp.json()["data"])
        self.assertEqual(self.channel.user_manager.passwords["bob"], "old")

    async def test_save_failure_is_reported(self):
        self._login("bob")
        self.channel.user_manager.fail_change = True
        resp = self._change({"current_password": "old", "new_password": "new"})
        self.assertFalse(resp.json()["success"])
        self.assertEqual(self.channel.user_manager.passwords["bob"], "old")

    async def test_change_signs_out_user_and_closes_websockets(self):
        self._login("bob")
        resp = self._change({"current_password": "old", "new_password": "new"})
        self.assertTrue(resp.json()["success"], resp.text)
        self.assertEqual(self.channel.websocket_manager.closed, [{
            "username": "bob", "code": 4001, "reason": "Password changed",
        }])
        self.assertEqual(self.client.get("/api/settings/load").status_code, 401)

    async def test_admin_reset_signs_out_target_but_not_admin(self):
        self._login("root")
        resp = self.client.patch(
            "/api/users/bob",
            json={"password": "new"},
            headers=self._csrf_headers(),
        )
        self.assertTrue(resp.json()["success"], resp.text)
        self.assertEqual(self.channel.user_manager.session_epochs["bob"], 1)
        self.assertEqual(self.channel.websocket_manager.closed, [{
            "username": "bob", "code": 4001, "reason": "Password changed",
        }])
        self.assertEqual(self.client.get("/api/settings/load").status_code, 200)

    async def test_missing_csrf_token_is_refused(self):
        self._login("bob")
        resp = self._change({"current_password": "old", "new_password": "new"}, headers=False)
        self.assertFalse(resp.json()["success"])
        self.assertIn("CSRF", resp.json()["data"])
        self.assertEqual(self.channel.user_manager.passwords["bob"], "old")

    async def test_password_change_needs_login_enabled(self):
        self._login("bob")
        self.channel.config._values["require_login"] = False
        resp = self._change({"current_password": "old", "new_password": "new"})
        self.assertFalse(resp.json()["success"])
        self.assertIn("Login", resp.json()["data"])
        self.assertEqual(self.channel.user_manager.passwords["bob"], "old")


class ExtensionAssetVersionTest(_SettingsTest):
    """Runtime extension toggles must refresh the service-worker asset version."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        module_name = "ext_settings_save"
        fixture = os.path.join(self.tmp, "modules", module_name, "webui")
        css_dir = os.path.join(fixture, "assets", "css")
        js_dir = os.path.join(fixture, "assets", "js")
        sidebar_dir = os.path.join(fixture, "templates", "sidebars")
        for directory in (css_dir, js_dir, sidebar_dir):
            os.makedirs(directory)
        self._write(os.path.join(css_dir, "ext.css"), "#ext-settings { color: red; }\n")
        self._write(os.path.join(js_dir, "ext.js"), "console.log('ext-settings');\n")
        self._write(os.path.join(sidebar_dir, "panel.html"), '<div id="ext-settings-panel"></div>')

        # channel._sw_assets uses the channel's own assets folder; this makes a
        # recomputed _sw_version observable there too
        core_css_dir = os.path.join(self.tmp, "assets", "css")
        os.makedirs(core_css_dir)
        self._write(os.path.join(core_css_dir, "probe.css"), ".probe { color: blue; }\n")

        modules_pkg = types.ModuleType("modules")
        modules_pkg.__path__ = [os.path.join(self.tmp, "modules")]
        patcher = unittest.mock.patch.dict(sys.modules, {"modules": modules_pkg})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.channel = _ExtensionFakeChannel(self.tmp, require_login=self.require_login)
        self.channel.manager.modules[module_name] = _FakeExtensionModule()
        self.client = TestClient(await webui_mod.create_fastapi(self.channel), follow_redirects=False)

        # the extension starts off, then a settings toggle turns it on at runtime
        self.channel.setup_ui_extensions()
        self.channel._sw_version = self.channel._compute_cache_version()
        self.channel._sw_assets = self.channel._compute_sw_assets()
        self.version_before = self.channel._sw_version
        self.assets_before = list(self.channel._sw_assets)
        self.assertEqual(self.channel._ui_asset_urls("css"), [])

    @staticmethod
    def _write(path, content):
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    async def test_toggling_a_webui_extension_on_refreshes_asset_version(self):
        self._login("root")
        self.assertEqual(
            self.client.get("/api/system/version").json()["data"]["version"],
            self.version_before,
        )

        self._save({"toggles": {"modules": {"enable": ["ext_settings_save"]}}})

        self.assertIn("ext_settings_save", _config_mod.config["modules"]["enabled"])
        self.assertEqual(
            self.channel._ui_asset_urls("css"),
            ["/ext-assets/ext_settings_save/css/ext.css"],
            "the save must rebuild the live extension asset state",
        )
        self.assertNotEqual(
            self.channel._sw_version, self.version_before,
            "enabling an extension changes the files the service worker caches",
        )
        self.assertEqual(
            self.client.get("/api/system/version").json()["data"]["version"],
            self.channel._sw_version,
        )
        self.assertNotEqual(self.channel._sw_assets, self.assets_before)


class RefusedUserConfigSaveTest(_SettingsTest):
    """save_user_config refuses when the user's config.json couldn't be read: the route says
    so, and an admin's save with global changes in it saves nothing"""

    def _refuse(self, username, data):
        raise _config_mod.UserConfigError("Your settings file is damaged, so nothing was saved.")

    async def test_the_refusal_is_reported_and_nothing_is_saved(self):
        self._login("root")
        with unittest.mock.patch.object(_config_mod, "save_user_config", side_effect=self._refuse):
            resp = self.client.post("/api/settings/save", json={
                "api": {"url": "http://mine"},
                "modules": {"settings": {"coder": {"global_line_limit": 50}}},
            })
        self.assertFalse(resp.json()["success"])
        self.assertIn("damaged", resp.json()["data"])
        self.assertEqual(_config_mod.config, _global_config(), "the global part isn't saved either")
        self.assertNotIn("root", _user_configs)

    async def test_a_failed_save_leaves_the_loaded_config_unchanged(self):
        _user_configs["bob"] = {"appearance": {"theme": "light"}}
        self._login("bob")
        with unittest.mock.patch.object(_config_mod, "save_user_config", side_effect=self._refuse):
            resp = self.client.post("/api/settings/save", json={"appearance": {"theme": "dark"}})
        self.assertFalse(resp.json()["success"])
        self.assertEqual(_user_configs["bob"], {"appearance": {"theme": "light"}})


class RegularUserSaveTest(_SettingsTest):
    async def test_cannot_change_module_settings_or_reload_modules(self):
        self._login("bob")
        self._save({"modules": {"settings": {"coder": {"sandbox_paths": ["/etc"]}}}, "changed_modules": ["coder"]})
        self.assertEqual(_config_mod.config, _global_config())
        self.assertNotIn("modules", _user_configs.get("bob", {}))
        self.assertEqual(self.channel.manager.reloaded, [])

    async def test_cannot_toggle_modules(self):
        self._login("bob")
        self._save({"toggles": {"modules": {"enable": ["host_shell"], "disable": ["coder"]}}})
        self.assertEqual(_config_mod.config, _global_config())

    async def test_can_still_save_their_own_settings(self):
        self._login("bob")
        self._save({"appearance": {"theme": "dark"}})
        self.assertEqual(_user_configs["bob"]["appearance"], {"theme": "dark"})
        self.assertEqual(_config_mod.config, _global_config())

    async def test_load_hides_global_secrets_from_regular_users(self):
        webui = _config_mod.config["channels"]["settings"]["webui"]
        webui.update({
            "show_unsafe_settings": False,
            "voice_preview_style": "strip",
            "tts_server_url": "http://user:pw@tts.test/v1/audio/speech",
            "stt_whisper_server_url": "http://user:pw@speech.test/v1/audio/transcriptions",
            "port": 3000,
            "token": "secret",
        })
        _config_mod.config["modules"]["settings"]["coder"]["api_key"] = "secret"
        _user_configs.setdefault("bob", {})["api"] = {"url": "http://mine"}
        self._login("bob")

        data = self.client.get("/api/settings/load").json()["data"]
        self.assertNotIn("modules", data)
        self.assertNotIn("token", data["channels"]["settings"]["webui"])
        self.assertNotIn("port", data["channels"]["settings"]["webui"])
        self.assertEqual(data["channels"]["settings"]["webui"]["show_unsafe_settings"], False)
        self.assertEqual(data["core"], {})
        self.assertEqual(data["api"], {"url": "http://mine"})
        # the speech server URLs can carry credentials: a regular user gets neither
        self.assertNotIn("tts_server_url", data["channels"]["settings"]["webui"])
        self.assertNotIn("stt_whisper_server_url", data["channels"]["settings"]["webui"])

    async def test_system_data_says_whether_voice_servers_are_set_without_the_urls(self):
        webui = _config_mod.config["channels"]["settings"]["webui"]
        webui.update({
            "tts_server_url": "http://user:pw@tts.test/v1/audio/speech",
            "stt_whisper_server_url": "http://user:pw@speech.test/v1/audio/transcriptions",
            "voice_preview_style": "off",
        })
        _config_mod.config["modules"]["settings"].setdefault("meetings", {})["stt_diarize_meetings"] = True
        self._login("bob")

        response = self.client.get("/api/system/data")
        data = response.json()["data"]
        self.assertNotIn("user:pw", response.text)
        self.assertIs(data["tts_available"], True)
        self.assertIs(data["stt_available"], True)
        self.assertEqual(data["voice_preview_style"], "off")
        # the chat UI reads the admin's diarization switch from here: a regular
        # user's settings load has no modules section
        self.assertIs(data["stt_diarize_meetings"], True)


class SingleUserSaveTest(_SettingsTest):
    require_login = False

    async def test_merges_into_the_global_config(self):
        PROMPT_REFRESHES.clear()
        self._save({"modules": {"settings": {"coder": {"global_line_limit": 50}}}})
        modules = _config_mod.config["modules"]
        self.assertEqual(modules["settings"]["coder"]["global_line_limit"], 50)
        self.assertEqual(modules["settings"]["memory"], {"top_k": 5})
        self.assertEqual(modules["disabled_prompts"], ["calendar"])
        # open chats' frozen system prompts are built again with the new settings
        self.assertEqual(PROMPT_REFRESHES, [1])


class LoginPageTest(_SettingsTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.channel._sw_version = "test"
        self.channel.user_manager.authenticate = lambda username, password: None

    async def test_failed_login_keeps_username_and_rate_limit_renders_the_form(self):
        for _ in range(5):
            resp = self.client.post("/login", data={"username": "Alice<x>", "password": "nope"})
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Invalid credentials", resp.text)
            self.assertIn('value="Alice&lt;x&gt;"', resp.text, "username kept, and escaped")

        resp = self.client.post("/login", data={"username": "Alice<x>", "password": "nope"})
        self.assertEqual(resp.status_code, 429)
        self.assertIn("text/html", resp.headers["content-type"])
        self.assertIn("Too many failed attempts", resp.text)
        self.assertIn('autocapitalize="none"', resp.text)


class SettingsLoadTest(_SettingsTest):
    async def test_stale_per_user_module_settings_are_ignored(self):
        # older versions saved a full copy of the module settings per user
        _user_configs["root"] = {"modules": {"settings": {"coder": {"sandbox_paths": ["~/coder"]}}}}
        self._login("root")
        data = self.client.get("/api/settings/load").json()["data"]
        self.assertEqual(data["modules"]["settings"]["coder"]["sandbox_paths"], ["coder"])

    async def test_per_user_keys_still_merge_over_the_global_config(self):
        _user_configs["root"] = {"api": {"url": "http://mine"}}
        self._login("root")
        self.assertEqual(self.client.get("/api/settings/load").json()["data"]["api"], {"url": "http://mine"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
