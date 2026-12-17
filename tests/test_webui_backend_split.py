"""
Self-contained guards for the planned WebUI backend split.

The split moves FastAPI construction out of channels/webui/channel.py into
channels/webui/server.py and the route groups into channels/webui/routes/*.py.
This test checks the target layout and route inventory without booting the app.

Run: venv\\Scripts\\python tests\\test_webui_backend_split.py
"""
import ast
import asyncio
import contextvars
import importlib
import importlib.util
import inspect
import os
import re
import shutil
import sys
import tempfile
import types
import unittest

from starlette.routing import WebSocketRoute

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # server.py imports channels.webui.* (as upstream does)

CHANNEL_PATH = os.path.join(ROOT, "channels", "webui", "channel.py")
SERVER_PATH = os.path.join(ROOT, "channels", "webui", "server.py")
CHAT_OPS_PATH = os.path.join(ROOT, "channels", "webui", "chat_ops.py")
ROUTE_FILES = (
    "routes/pages.py",
    "routes/chats.py",
    "routes/settings.py",
    "routes/mail.py",
    "routes/libraries.py",
    "routes/system.py",
    "routes/themes.py",
    "routes/pwa.py",
    "routes/ws.py",
    "routes/ext.py",
    "routes/meetings.py",
    "routes/schedule.py",
    "routes/artifact.py",
    "routes/site_media.py",
)
ROUTE_GROUP_NAMES = tuple(os.path.splitext(os.path.basename(path))[0] for path in ROUTE_FILES)

REPRESENTATIVE_ROUTES = {
    "pages": {
        ("GET", "/"),
        ("GET", "/login"),
        ("POST", "/login"),
        ("GET", "/logout"),
    },
    "chats": {
        ("GET", "/api/chat/load/{chat_id}"),
        ("GET", "/api/chat/{chat_id}"),
        ("GET", "/api/chats"),
        ("GET", "/api/greeting-name"),
        ("POST", "/api/chat/new"),
    },
    "settings": {
        ("GET", "/api/settings/load"),
        ("GET", "/api/settings/get_module_info"),
        ("POST", "/api/settings/save"),
    },
    "mail": {
        ("GET", "/api/mail/accounts"),
        ("POST", "/api/mail/accounts"),
        ("GET", "/api/mail/google/client"),
        ("POST", "/api/mail/google/start"),
        ("GET", "/api/mail/google/callback"),
        ("GET", "/api/mail/microsoft/client"),
        ("POST", "/api/mail/microsoft/start"),
        ("GET", "/api/mail/microsoft/callback"),
    },
    "ext": {
        ("GET", "/ext-assets/{module_name}/{asset_path:path}"),
        ("GET", "/api/ext/{module_name}/{route_path:path}"),
        ("POST", "/api/ext/{module_name}/{route_path:path}"),
        ("PUT", "/api/ext/{module_name}/{route_path:path}"),
        ("DELETE", "/api/ext/{module_name}/{route_path:path}"),
    },
    "meetings": {
        ("POST", "/api/meeting/diarize"),
        ("POST", "/api/meeting/session/{session_id}/audio"),
    },
    "schedule": {
        ("GET", "/api/schedule"),
        ("POST", "/api/schedule/welcome"),
        ("POST", "/api/schedule/approvals/{approval_id}"),
        ("DELETE", "/api/schedule/{job_id}"),
    },
    "artifact": {
        ("GET", "/api/artifact-token"),
        ("GET", "/api/artifact/{token}/{sandbox}/{path:path}"),
    },
    "site_media": {
        ("GET", "/api/site-media"),
        ("POST", "/api/site-media/upload"),
        ("POST", "/api/site-media/replace"),
        ("POST", "/api/site-media/delete"),
    },
    "system": {
        ("GET", "/api/system/data"),
        ("GET", "/api/system/version"),
        ("GET", "/api/system/logs"),
        ("POST", "/api/system/restart"),
    },
    "themes": {
        ("GET", "/api/themes"),
        ("GET", "/api/themes/{family_name}"),
    },
    "pwa": {
        ("GET", "/sw.js"),
        ("GET", "/manifest.json"),
        ("GET", "/icon-192.png"),
        ("GET", "/icon-512.png"),
        ("GET", "/favicon.ico"),
    },
}

_CONFIG = {
    "modules": {"enabled": []},
    "user_modules": {"enabled": []},
    "core": {"cmd_prefix": "/"},
}


def _config_get(*keys, default=None):
    keys = list(keys)
    if keys and not isinstance(keys[-1], str):
        default = keys.pop()
    value = _CONFIG
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return default
        value = value[key]
    return value


# A throwaway core: enough attributes for the split modules to import and
# register routes, but no manager bootstrap, real storage or API client.
_core = types.ModuleType("core")
_core.debug = False
_core.log = lambda *args, **kwargs: None
_core.detail_error = lambda error: str(error)
_core.get_path = lambda path="": os.path.join(ROOT, path)
_core.get_data_path = lambda subpath=None, user=None: os.path.join(ROOT, "data", subpath or "")
_core.current_user = contextvars.ContextVar("current_user", default=None)
_core.current_execution = contextvars.ContextVar("current_execution", default=None)

_config_mod = types.ModuleType("core.config")
_config_mod.get = _config_get
_config_mod.config = types.SimpleNamespace(
    get=lambda key=None, default=None: _config_get(key, default=default),
    load=lambda *args, **kwargs: None,
    save=lambda *args, **kwargs: None,
)
_config_mod.default_config = {}
_config_mod.PER_USER_KEYS = set()
_config_mod.PER_USER_CORE_KEYS = set()
_config_mod.get_module_structure = lambda: {}
_config_mod.get_core_settings_structure = lambda: {}
_config_mod._merge_user_config_over = lambda data, username: dict(data)
_config_mod._deep_merge = lambda left, right: dict(left, **right)
_config_mod.load_user_config = lambda username: {}
_config_mod.save_user_config = lambda username, data: None
_core.config = _config_mod

_channel_mod = types.ModuleType("core.channel")
_channel_mod.Channel = type("Channel", (), {})
_core.channel = _channel_mod

_auth_mod = types.ModuleType("core.auth")
_auth_mod.UserManager = type("UserManager", (), {"__init__": lambda self, *a, **k: None})
_core.auth = _auth_mod

_scheduler_mod = types.ModuleType("core.scheduler")
_scheduler_mod.CHECKINS_CATEGORY = "Check-ins"
_scheduler_mod.RUN_WAIT_SECONDS = 30
_scheduler_mod.ScheduleError = type("ScheduleError", (Exception,), {})
_scheduler_mod.user_timezone = lambda owner: "UTC"
_scheduler_mod.job_view = lambda job, tz: job
_core.scheduler = _scheduler_mod

_chat_mod = types.ModuleType("core.chat")
_chat_mod.MEETINGS_CATEGORY = "Meetings"
_core.chat = _chat_mod

_api_mod = types.ModuleType("core.api")
_api_mod.APIError = type("APIError", (Exception,), {})
_core.api = _api_mod

_module_mod = types.ModuleType("core.module")
_module_mod.Module = type("Module", (), {})
_core.module = _module_mod

_tts_mod = types.ModuleType("core.tts")
_tts_mod.MAX_PIECE_CHARS = 1000
_tts_mod.TTSError = type("TTSError", (Exception,), {})
_tts_mod.server_url = lambda: ""
_tts_mod.plan = lambda text: []
_tts_mod.fetch_voices = lambda: []
_core.tts = _tts_mod

_stt_mod = types.ModuleType("core.stt")
_stt_mod.STTError = type("STTError", (Exception,), {})
_core.stt = _stt_mod

_commands_mod = types.ModuleType("core.commands")
_commands_mod.Commands = type("Commands", (), {"PUBLIC_COMMANDS": []})
_commands_mod.get_commands = lambda modules: {}
_core.commands = _commands_mod

_context_mod = types.ModuleType("core.context")
_context_mod.Context = type("Context", (), {})
_context_mod.ExecutionContext = type("ExecutionContext", (), {})
_context_mod.get_execution = lambda channel=None: None
_core.context = _context_mod

sys.modules.update({
    "core": _core,
    "core.api": _api_mod,
    "core.auth": _auth_mod,
    "core.channel": _channel_mod,
    "core.chat": _chat_mod,
    "core.commands": _commands_mod,
    "core.config": _config_mod,
    "core.context": _context_mod,
    "core.module": _module_mod,
    "core.scheduler": _scheduler_mod,
    "core.stt": _stt_mod,
    "core.tts": _tts_mod,
})

importlib.import_module("channels.webui")
_ui_extensions = importlib.import_module("channels.webui.ui_extensions")


class _FakeConfig:
    def __init__(self):
        self.values = {"require_login": False, "login_lifetime": 30}

    def get(self, key, default=None):
        return self.values.get(key, default)


class _FakeChannel(_ui_extensions.UiExtensionsMixin):
    def __init__(self, assets_path):
        self.name = "webui"
        self.config = _FakeConfig()
        self.assets_path = assets_path
        self.path = assets_path
        self.template_path = os.path.join(ROOT, "channels", "webui", "templates")
        self.templates = types.SimpleNamespace(TemplateResponse=lambda *args, **kwargs: None)
        self.version = "test"
        self._sw_version = "test"
        self._sw_assets = []
        self.login_attempts = {}
        self.manager = types.SimpleNamespace(
            modules={},
            scheduler=types.SimpleNamespace(listeners=[], jobs=lambda owner: []),
        )
        self.user_manager = types.SimpleNamespace(
            authenticate=lambda *args: None,
            get_user=lambda username: None,
        )
        self.user_contexts = {}
        self._context_tasks = {}
        self.websocket_manager = None

    def log(self, *args):
        pass

    def _get_session_secret(self):
        return "webui-split-test-secret"

    def _versioned_ui_asset_urls(self, ext):
        return []

    def _compute_cache_version(self):
        return "test"

    def _compute_sw_assets(self):
        return []

    async def _set_as_active_channel(self):
        pass


_server_module = None


def _load_server():
    """Load the canonical server file directly, as the other WebUI tests do."""
    global _server_module
    if _server_module is None:
        spec = importlib.util.spec_from_file_location("channels.webui.server", SERVER_PATH)
        if spec is None or spec.loader is None:
            raise ImportError("cannot load " + SERVER_PATH)
        module = importlib.util.module_from_spec(spec)
        sys.modules["channels.webui.server"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("channels.webui.server", None)
            raise
        _server_module = module
    return _server_module


def _read_source(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _find_function(tree, name):
    return next((node for node in tree.body
                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name), None)


def _module_aliases(tree):
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("channels.webui.routes"):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                aliases[local] = alias.name.rsplit(".", 1)[-1]
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if "channels.webui.routes" in alias.name:
                    local = alias.asname or alias.name.split(".")[0]
                    aliases[local] = alias.name.rsplit(".", 1)[-1]
    return aliases


def _register_call_bases(tree, func):
    """Canonical route-group names whose register(app, channel) calls are in func."""
    aliases = _module_aliases(tree)
    calls = set()
    for node in ast.walk(func):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "register" or len(node.args) < 2:
            continue
        if [ast.unparse(arg) for arg in node.args[:2]] != ["app", "channel"]:
            continue
        base = ast.unparse(node.func.value)
        root = base.split(".", 1)[0]
        calls.add(aliases.get(root, base.rsplit(".", 1)[-1]))
    return calls


class SplitLayoutTest(unittest.TestCase):
    def test_canonical_files_exist(self):
        canonical_paths = (
            "channels/webui/server.py", "channels/webui/utils.py",
            "channels/webui/chat_ops.py", "channels/webui/chat_listing.py",
            "channels/webui/ws_manager.py", "channels/webui/settings_structure.py",
        ) + tuple("channels/webui/" + path for path in ROUTE_FILES)
        missing = [path for path in canonical_paths
                   if not os.path.isfile(os.path.join(ROOT, *path.split("/")))]
        self.assertEqual(missing, [], "missing canonical split files")

    def test_route_files_expose_register_signature(self):
        for path in ROUTE_FILES:
            with self.subTest(path=path):
                source = _read_source(os.path.join(ROOT, "channels", "webui", *path.split("/")))
                self.assertIn("def register(app, channel):", source)

    def test_server_defines_create_fastapi_and_registers_route_groups(self):
        source = _read_source(SERVER_PATH)
        self.assertIsNotNone(
            re.search(r"^(?:async\s+)?def create_fastapi\(channel\):", source, re.MULTILINE),
            "server.py must define create_fastapi(channel)",
        )
        tree = ast.parse(source)
        func = _find_function(tree, "create_fastapi")
        self.assertIsNotNone(func)
        self.assertEqual([arg.arg for arg in func.args.args][:1], ["channel"])
        calls = _register_call_bases(tree, func)
        missing = [name for name in ROUTE_GROUP_NAMES if name not in calls]
        self.assertEqual(missing, [], "create_fastapi must register every route group")

    def test_channel_keeps_webui_and_a_lazy_create_fastapi_wrapper(self):
        source = _read_source(CHANNEL_PATH)
        self.assertIsNotNone(re.search(r"^class Webui\b", source, re.MULTILINE))
        func = _find_function(ast.parse(source), "create_fastapi")
        self.assertIsNotNone(func, "channel.py must keep a create_fastapi wrapper")
        lazy_imports = []
        for node in ast.walk(func):
            if isinstance(node, ast.ImportFrom) and node.module and "server" in node.module:
                lazy_imports.append(node)
            elif isinstance(node, ast.Import) and any("server" in alias.name for alias in node.names):
                lazy_imports.append(node)
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr == "import_module" and node.args
                  and isinstance(node.args[0], ast.Constant) and "server" in str(node.args[0].value)):
                lazy_imports.append(node)
        self.assertTrue(lazy_imports, "the channel.py wrapper must import server lazily")

    def test_new_category_uses_the_callers_store_and_scoped_broadcast(self):
        spec = importlib.util.spec_from_file_location("ol_chat_ops_split_test", CHAT_OPS_PATH)
        chat_ops = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(chat_ops)

        created = {}
        broadcasts = []

        class _ChatStore:
            data = types.SimpleNamespace(save=lambda: None)

            async def new(self, **kwargs):
                created.update(kwargs)
                return "new-chat-id"

            async def set(self, key, value):
                created[key] = value

        async def _broadcast(message, username=None):
            broadcasts.append((message, username))

        uctx = types.SimpleNamespace(chat=_ChatStore())
        ws_mgr = types.SimpleNamespace(broadcast=_broadcast)

        new_id = asyncio.run(chat_ops.op_chat_new(uctx, ws_mgr, "bob", category="work"))

        self.assertEqual(new_id, "new-chat-id")
        self.assertEqual(created, {"category": "work"})
        self.assertEqual(broadcasts, [({"type": "chat_switched", "id": "new-chat-id"}, "bob")])

    def test_reserved_category_guard_normalizes_the_name(self):
        source = _read_source(os.path.join(ROOT, "channels", "webui", "routes", "chats.py"))
        route = source.split("async def create_chat_category", 1)[1].split("@app.", 1)[0]
        self.assertIn('str(data.get("name") or "").strip()', route)
        self.assertLess(route.index(".strip()"), route.index("_reserved_name(name)"))


class FastApiInventoryTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ol_webui_split_")
        for rel in ("css", "js/stores", "js/utils", "assets/css", "assets/js/stores", "assets/js/utils"):
            os.makedirs(os.path.join(self.tmp, *rel.split("/")), exist_ok=True)
        self.channel = _FakeChannel(self.tmp)
        server = _load_server()
        app_or_awaitable = server.create_fastapi(self.channel)
        self.app = await app_or_awaitable if inspect.isawaitable(app_or_awaitable) else app_or_awaitable

    async def asyncTearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _http_pairs(app):
        pairs = []
        for route in app.routes:
            methods = getattr(route, "methods", None) or ()
            pairs.extend((method.upper(), route.path) for method in methods)
        return pairs

    def test_representative_routes_are_registered(self):
        pairs = set(self._http_pairs(self.app))
        for group, expected in REPRESENTATIVE_ROUTES.items():
            with self.subTest(group=group):
                self.assertEqual(sorted(expected - pairs), [], f"missing {group} routes")

    def test_http_routes_have_no_duplicate_method_path_pairs(self):
        pairs = self._http_pairs(self.app)
        duplicates = sorted({pair for pair in pairs if pairs.count(pair) > 1})
        self.assertEqual(duplicates, [], "duplicate routes shadow earlier handlers")

    def test_websocket_route_is_unique_and_catch_all_is_last(self):
        ws_routes = [route for route in self.app.routes
                     if isinstance(route, WebSocketRoute) and route.path == "/ws"]
        self.assertEqual(len(ws_routes), 1, "exactly one /ws WebSocket route is expected")
        paths = [getattr(route, "path", "") for route in self.app.routes]
        self.assertLess(paths.index("/api/chat/load/{chat_id}"), paths.index("/api/chat/{chat_id}"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
