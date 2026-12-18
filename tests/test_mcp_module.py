"""
Self-contained tests for the MCP module (modules/mcp/module.py, adapted from the original
project and rewritten per user) and its Settings > Connections routes (/api/ext/mcp/*):
  - the servers: GitHub, Linear and monday.com listed for everyone unless an admin hides one,
    servers an admin added (data/mcp_servers.json), the stdio setting's programs, the https rule
    for keys, and bad entries reported without blocking the rest
  - Settings > Connections for admins: checking an address (no sign-in, a key, or a browser
    sign-in TJ-GPT can register for), adding, changing, removing and hiding servers; a new
    address or a removed server takes everyone's keys for it, and a key only goes where it was
    saved for
  - every user has their own key (data/{user}/mcp_accounts.json), connection and tool list;
    a key is tried before it's saved, and nobody ever reaches a server with another's key
  - user_tools(): the current user's tools only, mcp_<server>_<tool> grouped as mcp_<server>,
    read-only tools only while read_only is on, none from a tool list for an older entry
  - tool calls: text, images, long results, server errors, the key never shown, the 401 hint
  - the system prompt, /mcp, removing a key, a deleted user, idle connections
  - browser sign-in (OAuth): the start, the return page, the state bound to the user who
    started it, the provider's errors, https only, tokens per user, refresh after a restart
    (with the token address saved at sign-in), an expired sign-in, keys and sign-ins replacing
    each other

Uses a fake `core` and a fake MCP SDK (no network).

Run:  venv\\Scripts\\python tests\\test_mcp_module.py
"""
import asyncio
import contextlib
import contextvars
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # the module imports channels.webui.api

TMP = tempfile.mkdtemp(prefix="openlumara_mcp_test_")
DATA = os.path.join(TMP, "data")
STATE = {"tools_hint": 'Get the mcp tools\' schemas with tools_load("mcp")', "refreshed": []}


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
        self.name = "mcp"
        self.disabled_tools = []
        self.logged = []

    def result(self, data, success=True, images=None):
        result = {"status": "success" if success else "error", "content": data}
        if images:
            result["_images"] = list(images)
        return result

    def log(self, category, message):
        self.logged.append(message)

    def evict_user_storage(self, username):
        pass


def _tool(func=None, bypass_timeout=False, approval=False, reason=""):
    def decorator(f):
        f._is_tool = True
        f._bypass_timeout = bypass_timeout
        return f
    return decorator(func) if func is not None else decorator


def _command(name, help=None, **kwargs):
    def decorator(f):
        f._is_command = True
        return f
    return decorator


class _StorageDict(dict):
    """data/<user>/<name>.json, as the real StorageDict keeps it"""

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


_core = types.ModuleType("core")
_core.current_user = contextvars.ContextVar("current_user", default=None)
_core.debug = False
_core.detail_error = lambda e: str(e)
_core.get_data_path = lambda: os.path.join(DATA, _core.current_user.get()) if _core.current_user.get() else DATA
_core.module = types.SimpleNamespace(Module=_FakeModule, tool=_tool, command=_command)
_core.storage = types.SimpleNamespace(StorageDict=_StorageDict)
_core.chat = types.SimpleNamespace(refresh_user_system_prompts=lambda user: STATE["refreshed"].append(user),
                                   refresh_system_prompts=lambda: STATE["refreshed"].append("*everyone*"))
_core.tool_loader = types.SimpleNamespace(tools_hint=lambda name: STATE["tools_hint"])
sys.modules["core"] = _core


# ---------------------------------------------------------------- fake MCP SDK
class FakeServer:
    """one MCP server: answers only with the key it accepts (None = no key needed).
    records every connection as (key it was opened with, owner of the opening task)"""

    def __init__(self, accept="ghp_alice", tools=None):
        self.accept = accept
        self.tools = tools if tools is not None else [
            _tool_def("pull_request_read", read_only=True),
            _tool_def("list_pull_requests", read_only=True),
            _tool_def("merge_pull_request", read_only=False),
        ]
        self.connections = []
        self.calls = []
        self.reply = None
        self.fail = None
        self.hold = None  # an asyncio.Event a call waits for
        self.page_size = 2
        # browser sign-in: None = the server doesn't offer it. else what the fake service knows:
        # its token address, the codes a user's consent made, the refresh tokens still good
        self.oauth = None
        self.tokens = set()   # access tokens the server takes
        self.registered = []  # clients that registered themselves


def _tool_def(name, read_only):
    return types.SimpleNamespace(
        name=name, description=f"{name} does a thing",
        input_schema={"type": "object", "properties": {"number": {"type": "integer"}}},
        annotations=types.SimpleNamespace(read_only_hint=read_only))


def _text(text):
    return types.SimpleNamespace(type="text", text=text)


class FakeSession:
    def __init__(self, read, write, message_handler=None):
        self.server, self.key = read, write
        self.message_handler = message_handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def initialize(self):
        if self.key in self.server.tokens:
            self.server.connections.append((self.key, _core.current_user.get()))
            return
        if self.server.accept is not None and self.key != self.server.accept:
            raise RuntimeError(f"401 Unauthorized for key {self.key}")
        self.server.connections.append((self.key, _core.current_user.get()))

    async def list_tools(self, params=None):
        start = int(params.cursor) if params is not None else 0
        page = self.server.tools[start:start + self.server.page_size]
        more = start + self.server.page_size < len(self.server.tools)
        return types.SimpleNamespace(tools=page, next_cursor=str(start + self.server.page_size) if more else None)

    async def call_tool(self, name, arguments):
        self.server.calls.append((self.key, name, arguments))
        if self.server.hold is not None:
            await self.server.hold.wait()
        if self.server.fail:
            raise self.server.fail
        if self.server.reply is not None:
            return self.server.reply
        return types.SimpleNamespace(content=[_text(f"{name} {json.dumps(arguments)}")],
                                     structured_content=None, is_error=False)


SERVERS = {}
TRANSPORTS = []


def _fake_transport_for(url_or_command):
    for marker, server in SERVERS.items():
        if marker in url_or_command:
            return server
    raise RuntimeError(f"no server at {url_or_command}")


@contextlib.asynccontextmanager
async def _stdio_client(params):
    TRANSPORTS.append(("stdio", params))
    yield _fake_transport_for(params.command), params.env.get("GITHUB_TOKEN")


@contextlib.asynccontextmanager
async def _sse_client(url, headers=None, httpx_client_factory=None):
    TRANSPORTS.append(("sse", url, headers))
    yield _fake_transport_for(url), (headers or {}).get("Authorization", "").replace("Bearer ", "") or None


# address -> JSON a GET answers with (sign-in discovery: a server's protected-resource metadata
# and its sign-in service's metadata); anything else answers 404
WELL_KNOWN = {}


class _HttpClient:
    def __init__(self, headers=None, timeout=None, auth=None):
        self.headers = headers or {}
        self.auth = auth
        self.event_hooks = {"request": [], "response": []}

    async def get(self, address):
        data = WELL_KNOWN.get(address)
        return types.SimpleNamespace(status_code=200 if data is not None else 404, json=lambda: data)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@contextlib.asynccontextmanager
async def _streamable_http_client(url, http_client=None):
    TRANSPORTS.append(("http", url, http_client.headers))
    headers = http_client.headers
    key = headers.get("Authorization", "").replace("Bearer ", "") or headers.get("X-Api-Key") or None
    server = _fake_transport_for(url)
    if http_client.auth is not None:
        # the SDK's auth: the sign-in (or refresh) happens inside the first request
        key = await http_client.auth.fake_flow(server)
    if server.accept is not None and key != server.accept and key not in server.tokens:
        # what the real client sees: an HTTP 401, which the SDK reports without its status.
        # a server can say why (GitHub: 400 for a key that isn't shaped like a token)
        status, said = getattr(server, "http_error", None) or (401, "")

        async def aread():
            return said.encode()
        response = types.SimpleNamespace(status_code=status, headers={"content-type": "text/plain"},
                                         text=said, aread=aread)
        for hook in http_client.event_hooks["response"]:
            await hook(response)
    yield server, key


def _module(name, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module
    return module


_mcp = _module("mcp", ClientSession=FakeSession)
_mcp.types = _module("mcp.types", PaginatedRequestParams=lambda cursor=None: types.SimpleNamespace(cursor=cursor),
                     ToolListChangedNotification=type("ToolListChangedNotification", (), {}))
_mcp.client = _module("mcp.client")
_mcp.client.stdio = _module("mcp.client.stdio", stdio_client=_stdio_client,
                            StdioServerParameters=lambda command, args, env: types.SimpleNamespace(
                                command=command, args=args, env=env))
_mcp.client.streamable_http = _module("mcp.client.streamable_http", streamable_http_client=_streamable_http_client)
_mcp.client.sse = _module("mcp.client.sse", sse_client=_sse_client)
_mcp.shared = _module("mcp.shared")
_mcp.shared._httpx_utils = _module("mcp.shared._httpx_utils", create_mcp_http_client=_HttpClient)


class _Model:
    """the SDK's pydantic models, as far as the module uses them"""
    defaults = {}

    def __init__(self, **fields):
        self.__dict__.update(self.defaults)
        self.__dict__.update(fields)

    @classmethod
    def model_validate(cls, data):
        return cls(**data)

    def model_dump(self, mode=None, exclude_none=False):
        return {k: v for k, v in self.__dict__.items() if not (exclude_none and v is None)}


class OAuthToken(_Model):
    defaults = {"token_type": "Bearer", "expires_in": None, "scope": None, "refresh_token": None}


class OAuthClientInformationFull(_Model):
    pass


class OAuthClientMetadata(_Model):
    pass


class OAuthMetadata(_Model):
    pass


class ProtectedResourceMetadata(_Model):
    pass


class AuthorizationCodeResult(_Model):
    defaults = {"state": None, "iss": None}


class FakeOAuthProvider:
    """the SDK's OAuthClientProvider, reduced to what it does against one fake server: use the
    stored token while it's good, refresh it at the token address it knows, else discover,
    register itself, send the user to the sign-in page and trade their code for tokens"""

    def __init__(self, server_url, client_metadata, storage, redirect_handler=None, callback_handler=None):
        self.context = types.SimpleNamespace(
            server_url=server_url, client_metadata=client_metadata, storage=storage, oauth_metadata=None,
            protected_resource_metadata=None, auth_server_url=None, current_tokens=None,
            token_expiry_time=None, client_info=None)
        self.redirect_handler, self.callback_handler = redirect_handler, callback_handler
        self._initialized = False

    async def _initialize(self):
        self.context.current_tokens = await self.context.storage.get_tokens()
        self.context.client_info = await self.context.storage.get_client_info()
        self._initialized = True

    async def _set_tokens(self, server, access, refresh):
        server.tokens.add(access)
        server.oauth["refresh"].add(refresh)
        tokens = OAuthToken(access_token=access, refresh_token=refresh, expires_in=3600)
        self.context.current_tokens = tokens
        self.context.token_expiry_time = time.time() + 3600
        await self.context.storage.set_tokens(tokens)
        return access

    async def fake_flow(self, server):
        if not self._initialized:
            await self._initialize()
        if server.oauth is None:
            return None  # nothing asked for a sign-in
        ctx, oauth = self.context, server.oauth
        tokens = ctx.current_tokens
        good = ctx.token_expiry_time is None or time.time() <= ctx.token_expiry_time
        if tokens and good and tokens.access_token in server.tokens:
            return tokens.access_token
        if tokens and tokens.refresh_token and ctx.client_info:
            # without discovery, the SDK refreshes at the address it knows, or the server's own
            endpoint = getattr(ctx.oauth_metadata, "token_endpoint", None) or ctx.server_url + "/token"
            if endpoint == oauth["token_endpoint"] and tokens.refresh_token in oauth["refresh"]:
                oauth["refresh"].discard(tokens.refresh_token)
                n = len(server.tokens) + 1
                return await self._set_tokens(server, f"at{n}_{tokens.refresh_token}", f"rt{n}")
        # the full flow
        ctx.oauth_metadata = OAuthMetadata(token_endpoint=oauth["token_endpoint"])
        ctx.protected_resource_metadata = ProtectedResourceMetadata(resource=ctx.server_url)
        ctx.auth_server_url = oauth["token_endpoint"].rsplit("/", 1)[0]
        if not ctx.client_info:
            ctx.client_info = OAuthClientInformationFull(client_id=f"client{len(server.registered) + 1}",
                                                         redirect_uris=ctx.client_metadata.redirect_uris)
            server.registered.append(ctx.client_metadata.redirect_uris[0])
            await ctx.storage.set_client_info(ctx.client_info)
        state = f"state{len(server.registered)}-{time.monotonic_ns()}"
        back = urllib.parse.quote(ctx.client_metadata.redirect_uris[0])
        await self.redirect_handler(f"https://auth.example/authorize?client_id={ctx.client_info.client_id}"
                                    f"&state={state}&redirect_uri={back}")
        result = await self.callback_handler()
        if result.state != state or result.code not in oauth["codes"]:
            raise RuntimeError("Token exchange failed (400): invalid_grant")
        return await self._set_tokens(server, f"at_{result.code}", f"rt_{result.code}")


_mcp.client.auth = _module("mcp.client.auth", OAuthClientProvider=FakeOAuthProvider)


def _resource_metadata_urls(www_auth_url, server_url):
    parts = urllib.parse.urlparse(server_url)
    return [f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource{parts.path}",
            f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource"]


def _auth_server_metadata_urls(auth_server_url, server_url):
    parts = urllib.parse.urlparse(auth_server_url or server_url)
    return [f"{parts.scheme}://{parts.netloc}/.well-known/oauth-authorization-server"]


_mcp.client.auth.utils = _module(
    "mcp.client.auth.utils", build_protected_resource_metadata_discovery_urls=_resource_metadata_urls,
    build_oauth_authorization_server_metadata_discovery_urls=_auth_server_metadata_urls)
_mcp.shared.auth = _module("mcp.shared.auth", AuthorizationCodeResult=AuthorizationCodeResult,
                           OAuthClientInformationFull=OAuthClientInformationFull,
                           OAuthClientMetadata=OAuthClientMetadata, OAuthMetadata=OAuthMetadata,
                           OAuthToken=OAuthToken, ProtectedResourceMetadata=ProtectedResourceMetadata)

spec = importlib.util.spec_from_file_location("ol_mcp_module_test", os.path.join(ROOT, "modules", "mcp", "module.py"))
mcp_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mcp_mod)

# servers an admin added in Settings > Connections (data/mcp_servers.json)
DOCS = {"label": "docs", "url": "https://docs.example.com/mcp", "auth": "none", "transport": "http"}
TEAM = {"label": "Team", "url": "https://team.example.com/mcp", "auth": "signin", "transport": "http"}
GITHUB_HEADERS = {"Authorization": "Bearer {token}", "X-MCP-Toolsets": "pull_requests,repos",
                  "X-MCP-Readonly": "true"}


def write_setup(setup):
    """the instance's server setup, as Settings > Connections saves it"""
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, "mcp_servers.json"), "w", encoding="utf-8") as f:
        json.dump(setup, f)


async def make_module(config=None, setup=None):
    if setup is not None:
        write_setup(setup)
    module = mcp_mod.Mcp(config or {})
    await module.on_ready()
    return module


def as_user(user):
    """run the coroutine with core.current_user set, as a WebUI request or run would"""
    def runner(coro):
        async def inner():
            token = _core.current_user.set(user)
            try:
                return await coro
            finally:
                _core.current_user.reset(token)
        return inner()
    return runner


def entries_for(module, user):
    token = _core.current_user.set(user)
    try:
        return module.user_tools()
    finally:
        _core.current_user.reset(token)


class Base(unittest.IsolatedAsyncioTestCase):
    """GitHub (built in) and docs (added, no sign-in); Linear and monday.com hidden"""
    config = {}
    setup = {"hidden": ["linear", "monday"], "servers": {"docs": DOCS}}

    async def asyncSetUp(self):
        shutil.rmtree(DATA, ignore_errors=True)
        SERVERS.clear()
        TRANSPORTS.clear()
        WELL_KNOWN.clear()
        STATE["refreshed"].clear()
        SERVERS["githubcopilot"] = self.github = FakeServer(accept="ghp_alice")
        SERVERS["docs.example"] = self.docs = FakeServer(accept=None, tools=[_tool_def("search", read_only=True)])
        self.module = await make_module(self.config, self.setup)

    async def asyncTearDown(self):
        await self.module.on_shutdown()

    async def save_key(self, user, key, server="github"):
        return await as_user(user)(self.module._route_key({"server": server, "key": key}))

    async def call(self, user, tool_name, **arguments):
        entry = entries_for(self.module, user)[tool_name]
        return await as_user(user)(entry["call"](**arguments))


class SetupTest(Base):
    """the servers: built-ins listed for everyone unless hidden, servers an admin added, and the
    stdio setting's programs"""

    async def test_the_built_ins_are_listed_for_everyone(self):
        module = await make_module(setup={})
        servers = module._servers
        self.assertEqual(list(servers), ["github", "linear", "monday"])
        self.assertEqual(servers["github"]["url"], "https://api.githubcopilot.com/mcp/")
        self.assertEqual(servers["github"]["headers"], GITHUB_HEADERS)
        self.assertEqual((servers["github"]["signin"], servers["github"]["needs_token"]), (False, True))
        self.assertEqual((servers["linear"]["signin"], servers["linear"]["needs_token"]), (True, True))
        self.assertEqual(servers["monday"]["url"], "https://mcp.monday.com/mcp")
        rows = {row["name"]: row for row in module._status("alice")}
        self.assertEqual([rows[n]["label"] for n in servers], ["GitHub", "Linear", "monday.com"])
        self.assertEqual({rows[n]["kind"] for n in servers}, {"built-in"})
        self.assertEqual(rows["github"]["description"], "Pull requests and repositories")
        self.assertIn("personal access token", rows["github"]["key_help"])
        self.assertEqual(rows["github"]["key_url"], "https://github.com/settings/personal-access-tokens/new")
        self.assertEqual(rows["linear"]["key_url"], "https://linear.app/settings/account/security")
        self.assertFalse(any(row["usable"] for row in rows.values()))
        self.assertEqual(module._parse_errors, [])

    async def test_the_read_only_header_follows_the_setting(self):
        module = await make_module({"read_only": False})
        self.assertNotIn("X-MCP-Readonly", module._servers["github"]["headers"])

    async def test_a_hidden_built_in_is_offered_to_no_one(self):
        self.assertEqual(sorted(self.module._servers), ["docs", "github"])
        view = await self.module._route_admin()
        self.assertEqual([h["name"] for h in view["hidden"]], ["linear", "monday"])

    async def test_added_servers(self):
        module = await make_module(setup={"servers": {
            "docs": DOCS,
            "team": TEAM,
            "keyed": {"label": "Keyed", "url": "https://keyed.example/mcp", "auth": "key",
                      "key_header": "X-Api-Key: {token}", "key_help": "an API key",
                      "key_url": "https://keyed.example/k"},
            "local": {"label": "Local", "url": "http://127.0.0.1:9000/mcp", "auth": "key"},
            "legacy": {"label": "Legacy", "url": "https://legacy.example/sse", "auth": "none", "transport": "sse"},
            "plain": {"label": "Plain", "url": "http://example.com/mcp", "auth": "key"},
            "odd": {"label": "Odd", "url": "https://odd.example/mcp", "auth": "maybe"},
        }})
        servers = module._servers
        self.assertEqual((servers["team"]["signin"], servers["team"]["needs_token"]), (True, False))
        self.assertEqual(servers["keyed"]["headers"], {"X-Api-Key": "{token}"})
        # a key goes to this machine over http, never elsewhere
        self.assertEqual(servers["local"]["headers"], {"Authorization": "Bearer {token}"})
        self.assertNotIn("plain", servers)
        self.assertEqual(servers["legacy"]["type"], "sse")
        self.assertFalse(servers["docs"]["needs_token"])
        self.assertNotIn("odd", servers)
        errors = "\n".join(module._parse_errors)
        self.assertIn("added server 'plain': a key or sign-in is only sent over https", errors)
        self.assertIn("added server 'odd'", errors)
        rows = {row["name"]: row for row in module._status("alice")}
        self.assertEqual((rows["keyed"]["label"], rows["keyed"]["kind"]), ("Keyed", "added"))
        self.assertEqual((rows["keyed"]["key_help"], rows["keyed"]["key_url"]),
                         ("an API key", "https://keyed.example/k"))
        self.assertEqual((await module._route_admin())["problems"], module._parse_errors)

    async def test_programs_from_the_stdio_setting(self):
        module = await make_module({"stdio": [
            "[gh] GITHUB_TOKEN={token} DEBUG=1 github-mcp-server stdio --read-only",
            "uvx mcp-server-time", "docker run -i --rm ghcr.io/github/github-mcp-server:latest",
            "[github] some-server", "[bad] 'unclosed"]}, setup={"hidden": ["linear", "monday"]})
        servers = module._servers
        self.assertEqual(servers["gh"]["env"], {"GITHUB_TOKEN": "{token}", "DEBUG": "1"})
        self.assertEqual(servers["gh"]["command"], "github-mcp-server")
        self.assertEqual(servers["gh"]["args"], ["stdio", "--read-only"])
        self.assertEqual(servers["gh"]["kind"], "program")
        self.assertIn("mcp-server-time", servers)
        self.assertIn("github-mcp-server", servers)
        # a name the built-in GitHub has: _2
        self.assertEqual(servers["github_2"]["command"], "some-server")
        # named by its place, never its text, which can hold a fixed key
        self.assertEqual(len(module._parse_errors), 1)
        self.assertIn("stdio entry 5:", module._parse_errors[0])
        self.assertNotIn("bad", module._parse_errors[0].split(":", 1)[1])

    async def test_the_fingerprint_follows_the_setup_never_a_key(self):
        other = await make_module({"read_only": False})
        self.assertNotEqual(other._servers["github"]["fingerprint"], self.module._servers["github"]["fingerprint"])
        moved = await make_module(setup={"servers": {"docs": {**DOCS, "url": "https://docs.example.com/v2"}}})
        self.assertNotEqual(moved._servers["docs"]["fingerprint"], self.module._servers["docs"]["fingerprint"])


class AdminTest(Base):
    """Settings > Connections for admins: check an address, add, change, remove, hide"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        SERVERS["keyed.example"] = self.keyed = FakeServer(accept="k_alice")
        SERVERS["team.example"] = self.team = FakeServer(accept="never-a-key")

    async def add(self, **fields):
        return await as_user("admin")(self.module._route_add(fields))

    def accounts(self, user):
        """None: the global data folder (login off)"""
        path = os.path.join(DATA, *([user] if user else []), "mcp_accounts.json")
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    async def test_the_routes_are_for_admins_only(self):
        for route in ("admin", "probe", "add", "edit", "delete", "hide"):
            handler = getattr(mcp_mod.Mcp, f"_route_{route}")
            self.assertTrue(handler._ui_route["admin_only"], route)
        for route in ("servers", "key", "test", "remove", "signin", "callback"):
            self.assertFalse(getattr(mcp_mod.Mcp, f"_route_{route}")._ui_route["admin_only"], route)

    async def test_checking_an_address_says_how_people_connect(self):
        probe = self.module._route_probe
        found = await probe({"url": "https://docs.example.com/mcp"})
        self.assertEqual((found["auth"], found["tools"], found["label"]), ("none", 1, "Docs"))
        self.assertEqual((await probe({"url": "https://keyed.example/mcp"}))["auth"], "key")
        # a sign-in service that lets TJ-GPT register itself: sign-in
        WELL_KNOWN["https://team.example.com/.well-known/oauth-protected-resource/mcp"] = {
            "resource": "https://team.example.com/mcp", "authorization_servers": ["https://auth.team.example"]}
        WELL_KNOWN["https://auth.team.example/.well-known/oauth-authorization-server"] = {
            "issuer": "https://auth.team.example", "registration_endpoint": "https://auth.team.example/register"}
        self.assertEqual((await probe({"url": "https://team.example.com/mcp"}))["auth"], "signin")
        # without the registration endpoint, people use keys
        del WELL_KNOWN["https://auth.team.example/.well-known/oauth-authorization-server"]["registration_endpoint"]
        self.assertEqual((await probe({"url": "https://team.example.com/mcp"}))["auth"], "key")

        nothing = await probe({"url": "https://nothing.example/mcp"})
        self.assertEqual(nothing["status"], "error")
        self.assertIn("Couldn't find an MCP server there", nothing["content"])
        built_in = await probe({"url": "https://mcp.linear.app/mcp"})
        self.assertIn("Linear is built in", built_in["content"])
        self.assertEqual((await probe({"url": "ftp://x"}))["status"], "error")

    async def test_an_added_server_is_offered_to_everyone(self):
        view = await self.add(url="https://keyed.example/mcp", label="Keyed API", auth="key",
                              key_header="X-Api-Key: {key}", key_help="an API key")
        self.assertEqual(view["added"], "keyed_api")
        rows = {row["name"]: row for row in view["servers"]}
        self.assertEqual((rows["keyed_api"]["label"], rows["keyed_api"]["kind"]), ("Keyed API", "added"))
        self.assertIn("*everyone*", STATE["refreshed"])
        # the admin sees how it's set up, with {key} where each person's key goes
        self.assertEqual(view["admin"]["added"]["keyed_api"]["key_header"], "X-Api-Key: {key}")
        with open(os.path.join(DATA, "mcp_servers.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["servers"]["keyed_api"]["key_header"], "X-Api-Key: {token}")

        # bob connects his own key to it, and only he can use it
        self.keyed.accept = "k_bob"
        result = await as_user("bob")(self.module._route_key({"server": "keyed_api", "key": "k_bob"}))
        self.assertNotIn("status", result, result)
        self.assertEqual(TRANSPORTS[-1][2], {"X-Api-Key": "k_bob"})
        self.assertIn("mcp_keyed_api_pull_request_read", entries_for(self.module, "bob"))
        self.assertEqual(entries_for(self.module, "alice"), {})

    async def test_what_an_added_server_must_be(self):
        refused = [
            ({"url": "https://mcp.linear.app/mcp", "auth": "signin"}, "Linear is built in"),
            ({"url": "http://keyed.example/mcp", "auth": "key"}, "only sent over https"),
            ({"url": "https://keyed.example/mcp", "auth": "key", "key_header": "X-Api-Key: fixed"}, "{key}"),
            ({"url": "https://keyed.example/mcp", "auth": "sometimes"}, "Choose how people connect"),
            ({"url": "https://keyed.example/sse", "auth": "signin", "transport": "sse"}, "HTTP only"),
            ({"url": "https://keyed.example/mcp", "auth": "key", "key_url": "http://keyed.example"}, "https://"),
        ]
        for fields, said in refused:
            result = await self.add(**fields)
            self.assertEqual(result.get("status"), "error", fields)
            self.assertIn(said, result["content"])
        self.assertEqual(sorted(self.module._servers), ["docs", "github"])

        # a hidden built-in: show it instead
        await as_user("admin")(self.module._route_hide({"server": "github"}))
        hidden = await self.add(url="https://api.githubcopilot.com/mcp/", auth="key")
        self.assertIn("show it again under Hidden", hidden["content"])

    async def test_a_new_server_never_takes_a_built_in_or_used_name(self):
        first = await self.add(url="https://keyed.example/mcp", label="GitHub", auth="key")
        second = await self.add(url="https://keyed.example/other", label="GitHub", auth="key")
        third = await self.add(url="https://keyed.example/third", label="Linear", auth="key")
        self.assertEqual((first["added"], second["added"], third["added"]), ("github_2", "github_3", "linear_2"))
        self.assertEqual(self.module._servers["github"]["kind"], "built-in")

    async def test_a_new_address_disconnects_everyone_and_a_new_name_does_not(self):
        await self.add(url="https://keyed.example/mcp", label="Keyed", auth="key")
        await as_user("alice")(self.module._route_key({"server": "keyed", "key": "k_alice"}))
        self.assertIn(("alice", "keyed"), self.module._conns)

        renamed = await as_user("admin")(self.module._route_edit({
            "server": "keyed", "url": "https://keyed.example/mcp", "label": "Keyed docs", "auth": "key"}))
        self.assertEqual({r["name"]: r for r in renamed["servers"]}["keyed"]["label"], "Keyed docs")
        self.assertIn("keyed", self.accounts("alice"))
        self.assertTrue(self.module._usable("alice", "keyed"))

        await as_user("admin")(self.module._route_edit({
            "server": "keyed", "url": "https://keyed.example/v2", "label": "Keyed docs", "auth": "key"}))
        self.assertNotIn("keyed", self.accounts("alice"))
        self.assertNotIn(("alice", "keyed"), self.module._conns)
        self.assertFalse(self.module._usable("alice", "keyed"))

    async def test_removing_a_server_deletes_everyones_keys_for_it(self):
        await self.add(url="https://keyed.example/mcp", label="Keyed", auth="key")
        # None: a key saved with login off, in the global data folder
        for user in ("alice", "bob", None):
            self.keyed.accept = f"k_{user}"
            await as_user(user)(self.module._route_key({"server": "keyed", "key": f"k_{user}"}))
            self.assertIn("keyed", self.accounts(user))
        await self.module.on_shutdown()  # a restart: nobody's store is cached
        self.module = await make_module()

        view = await as_user("admin")(self.module._route_delete({"server": "keyed"}))
        self.assertNotIn("keyed", [r["name"] for r in view["servers"]])
        for user in ("alice", "bob", None):
            self.assertNotIn("keyed", self.accounts(user))
        built_in = await as_user("admin")(self.module._route_delete({"server": "github"}))
        self.assertEqual(built_in["status"], "error")

    async def test_hiding_a_built_in_keeps_everyones_key(self):
        await self.save_key("alice", "ghp_alice")
        view = await as_user("admin")(self.module._route_hide({"server": "github", "hidden": True}))
        self.assertNotIn("github", [r["name"] for r in view["servers"]])
        self.assertNotIn(("alice", "github"), self.module._conns)
        self.assertEqual(entries_for(self.module, "alice"), {})
        self.assertIn("github", self.accounts("alice"))

        await as_user("admin")(self.module._route_hide({"server": "github", "hidden": False}))
        self.assertTrue(self.module._usable("alice", "github"))
        self.assertIn("mcp_github_pull_request_read", entries_for(self.module, "alice"))
        self.assertEqual((await self.module._route_hide({"server": "docs"}))["status"], "error")

    async def test_a_key_only_goes_where_it_was_saved_for(self):
        await self.save_key("alice", "ghp_alice")
        # a server re-added under the name, elsewhere: the old key isn't sent there
        accounts = self.accounts("alice")
        accounts["github"]["target"] = "https://elsewhere.example/mcp"
        with open(os.path.join(DATA, "alice", "mcp_accounts.json"), "w", encoding="utf-8") as f:
            json.dump(accounts, f)
        await self.module.on_shutdown()
        self.module = await make_module()
        self.assertEqual(self.module._token("alice", "github"), "")
        self.assertFalse(self.module._usable("alice", "github"))


class SignInTest(Base):
    """browser sign-in (OAuth): a fake service that registers clients, takes a user's consent
    as a code and hands out tokens (FakeOAuthProvider plays the SDK's side)"""
    setup = {"hidden": ["monday"], "servers": {"docs": DOCS, "team": TEAM}}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        SERVERS["team.example"] = self.team = FakeServer(accept="never-a-key")
        self.team.oauth = {"token_endpoint": "https://auth.team.example/oauth2/token", "codes": set(), "refresh": set()}
        SERVERS["mcp.linear.app"] = self.linear = FakeServer(accept="lin_alice")
        self.linear.oauth = {"token_endpoint": "https://mcp.linear.app/token", "codes": set(), "refresh": set()}

    async def start(self, user, server="team", origin="https://ol.example.com"):
        return await as_user(user)(self.module._route_signin({"server": server, "origin": origin}))

    def state_of(self, start):
        return urllib.parse.parse_qs(urllib.parse.urlparse(start["url"]).query)["state"][0]

    async def come_back(self, user, **query):
        page = await as_user(user)(self.module._route_callback(query=query))
        return page.body.decode()

    async def sign_in(self, user, server="team", code="c1"):
        start = await self.start(user, server)
        {"team": self.team, "linear": self.linear}[server].oauth["codes"].add(code)  # the user's consent
        return start, await self.come_back(user, state=self.state_of(start), code=code)

    def accounts(self, user):
        path = os.path.join(DATA, user, "mcp_accounts.json")
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def rows(self, user):
        return {row["name"]: row for row in self.module._status(user)}

    async def test_signing_in_saves_the_users_own_tokens(self):
        self.assertFalse(self.rows("alice")["team"]["usable"])
        start, page = await self.sign_in("alice")
        self.assertTrue(start["url"].startswith("https://auth.example/authorize?"))
        self.assertIn("Signed in to Team.", page)
        self.assertIn('"type": "mcp-signin"', page)
        # TJ-GPT registered itself, with this server's return address
        self.assertEqual(self.team.registered, ["https://ol.example.com/api/ext/mcp/callback"])

        record = self.accounts("alice")["team"]
        self.assertNotIn("token", record)
        self.assertEqual(record["signin"]["tokens"]["access_token"], "at_c1")
        self.assertEqual(record["signin"]["client"]["client_id"], "client1")
        # what a refresh needs after a restart
        self.assertEqual(record["signin"]["oauth_metadata"]["token_endpoint"], "https://auth.team.example/oauth2/token")

        rows = self.rows("alice")
        self.assertTrue(rows["team"]["signed_in"])
        self.assertTrue(rows["team"]["usable"])
        self.assertEqual(rows["team"]["tools"], 2)
        self.assertFalse(self.rows("bob")["team"]["usable"])
        self.assertIn("mcp_team_pull_request_read", entries_for(self.module, "alice"))
        self.assertNotIn("mcp_team_pull_request_read", entries_for(self.module, "bob"))
        self.assertEqual(self.accounts("bob"), {})

        # alice's calls go out with her token
        result = await self.call("alice", "mcp_team_pull_request_read", number=1)
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.team.calls[-1][0], "at_c1")
        self.assertIn("alice", STATE["refreshed"])

    async def test_the_sign_in_belongs_to_whoever_started_it(self):
        start = await self.start("alice")
        state = self.state_of(start)
        self.team.oauth["codes"].add("c1")
        self.assertIn("started by a different user", await self.come_back("bob", state=state, code="c1"))
        # used up either way
        self.assertIn("expired", await self.come_back("alice", state=state, code="c1"))
        self.assertIn("expired", await self.come_back("alice", state="made-up", code="c1"))
        self.assertEqual((self.accounts("alice"), self.accounts("bob")), ({}, {}))
        self.assertEqual(self.module._signins, {})

    async def test_the_services_refusal_is_shown_and_nothing_is_saved(self):
        start = await self.start("alice")
        page = await self.come_back("alice", state=self.state_of(start), error="access_denied",
                                    error_description="The user said no")
        self.assertIn("Team didn&#x27;t sign you in: The user said no", page)
        self.assertIn('"ok": false', page)

        start = await self.start("alice")
        page = await self.come_back("alice", state=self.state_of(start), code="not-a-real-code")
        self.assertIn("Couldn&#x27;t finish signing in to Team", page)
        self.assertEqual(self.accounts("alice"), {})

    async def test_sign_in_needs_https_or_this_machine(self):
        refused = await self.start("alice", origin="http://192.168.1.5:3000")
        self.assertEqual(refused["status"], "error")
        self.assertIn("https", refused["content"])
        self.assertIn("url", await self.start("alice", origin="http://127.0.0.1:3000"))
        self.assertEqual((await self.start("alice", origin="javascript:alert(1)"))["status"], "error")
        github = await self.start("alice", server="github")
        self.assertIn("doesn't offer sign-in", github["content"])

    async def test_a_service_that_asks_for_no_sign_in_says_so(self):
        self.team.oauth, self.team.accept = None, None
        result = await self.start("alice")
        self.assertEqual(result["status"], "error")
        self.assertIn("without signing in", result["content"])
        self.assertEqual(self.accounts("alice"), {})

    async def test_an_expired_token_is_refreshed_after_a_restart(self):
        await self.sign_in("alice")
        # the token ran out while TJ-GPT was down
        accounts = self.accounts("alice")
        accounts["team"]["signin"]["expires_at"] = time.time() - 60
        with open(os.path.join(DATA, "alice", "mcp_accounts.json"), "w", encoding="utf-8") as f:
            json.dump(accounts, f)
        await self.module.on_shutdown()
        self.module = await make_module(self.config)

        result = await self.call("alice", "mcp_team_pull_request_read", number=2)
        self.assertEqual(result["status"], "success", result)
        used = self.team.calls[-1][0]
        self.assertNotEqual(used, "at_c1")
        saved = self.accounts("alice")["team"]["signin"]
        self.assertEqual(saved["tokens"]["access_token"], used)
        self.assertGreater(saved["expires_at"], time.time())
        # refreshed at the token address saved at sign-in, without a new registration
        self.assertEqual(len(self.team.registered), 1)

    async def test_a_sign_in_that_cant_be_refreshed_asks_to_sign_in_again(self):
        await self.sign_in("alice")
        # the user took TJ-GPT's access back on the service
        self.team.tokens.clear()
        self.team.oauth["refresh"].clear()
        result = await self.call("alice", "mcp_team_pull_request_read", number=3)
        self.assertEqual(result["status"], "error")
        self.assertIn("sign in again", result["content"])
        row = self.rows("alice")["team"]
        self.assertTrue(row["signin_expired"])
        self.assertFalse(row["usable"])
        self.assertNotIn("mcp_team_pull_request_read", entries_for(self.module, "alice"))
        prompt = await as_user("alice")(self.module.on_system_prompt())
        self.assertIn("- team: not connected. The user can sign in in Settings > Connections.", prompt)
        self.assertIn("team: sign-in expired", await as_user("alice")(self.module.mcp_command([])))

        await self.sign_in("alice", code="c2")
        row = self.rows("alice")["team"]
        self.assertTrue(row["signed_in"])
        self.assertFalse(row["signin_expired"])

    async def test_a_key_and_a_sign_in_replace_each_other(self):
        # Linear offers both
        await self.save_key("alice", "lin_alice", server="linear")
        row = self.rows("alice")["linear"]
        self.assertEqual((row["has_key"], row["signin"], row["signed_in"]), (True, True, False))

        await self.sign_in("alice", server="linear", code="L1")
        record = self.accounts("alice")["linear"]
        self.assertNotIn("token", record)
        row = self.rows("alice")["linear"]
        self.assertEqual((row["has_key"], row["signed_in"]), (False, True))
        result = await self.call("alice", "mcp_linear_pull_request_read", number=4)
        self.assertEqual(result["status"], "success")
        self.assertEqual(self.linear.calls[-1][0], "at_L1")
        # the entry's "Authorization: Bearer {token}" isn't sent: the sign-in sends its own
        linear_transports = [t for t in TRANSPORTS if t[0] == "http" and "linear" in t[1]]
        self.assertNotIn("Authorization", linear_transports[-1][2])

        await self.save_key("alice", "lin_alice", server="linear")
        record = self.accounts("alice")["linear"]
        self.assertEqual((record.get("token"), "signin" in record), ("lin_alice", False))

    async def test_disconnect_forgets_the_sign_in(self):
        await self.sign_in("alice")
        await as_user("alice")(self.module._route_remove({"server": "team"}))
        self.assertNotIn("team", self.accounts("alice"))
        self.assertFalse(self.rows("alice")["team"]["signed_in"])
        self.assertNotIn("mcp_team_pull_request_read", entries_for(self.module, "alice"))


class KeysTest(Base):
    async def test_a_key_is_tried_before_it_is_saved(self):
        bad = await self.save_key("alice", "ghp_wrong")
        self.assertEqual(bad["status"], "error")
        self.assertIn("didn't work: the service refused the key (HTTP 401)", bad["content"])
        self.assertNotIn("ghp_wrong", bad["content"])  # never echoed back
        self.assertFalse(os.path.exists(os.path.join(DATA, "alice", "mcp_accounts.json"))
                         and "github" in json.load(open(os.path.join(DATA, "alice", "mcp_accounts.json"))))

        view = await self.save_key("alice", "ghp_alice")
        github = next(s for s in view["servers"] if s["name"] == "github")
        self.assertTrue(github["has_key"])
        self.assertEqual(github["tools"], 2)
        self.assertEqual(github["hidden_write_tools"], 1)
        self.assertNotIn("ghp_alice", json.dumps(view))  # the key never comes back out
        with open(os.path.join(DATA, "alice", "mcp_accounts.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["github"]["token"], "ghp_alice")
        self.assertIn("alice", STATE["refreshed"])

    async def test_a_wrong_replacement_key_leaves_the_saved_one_fine(self):
        await self.save_key("alice", "ghp_alice")
        bad = await self.save_key("alice", "ghp_typo")
        self.assertEqual(bad["status"], "error")
        self.assertNotIn(("alice", "github"), self.module._errors)
        self.assertEqual((await self.call("alice", "mcp_github_pull_request_read", number=1))["status"], "success")

    async def test_what_the_service_says_about_a_bad_key_is_shown(self):
        self.github.http_error = (400, "bad request: Authorization header is badly formatted ghp_wrong")
        bad = await self.save_key("alice", "ghp_wrong")
        self.assertIn("HTTP 400: bad request: Authorization header is badly formatted [key]", bad["content"])
        self.assertNotIn("ghp_wrong", bad["content"])
        self.github.http_error = (400, "<html><body>Bad Request</body></html>")
        bad = await self.save_key("alice", "ghp_wrong")
        self.assertIn("HTTP 400 (", bad["content"])
        self.assertNotIn("<html>", bad["content"])

    async def test_bad_keys_and_names_are_refused(self):
        for key in ("", "two words", "line\nbreak", "x" * 5000):
            self.assertEqual((await self.save_key("alice", key))["status"], "error", key)
        self.assertEqual((await self.save_key("alice", "k", server="nope"))["status"], "error")
        self.assertIn("doesn't need a key", (await self.save_key("alice", "k", server="docs"))["content"])
        self.assertEqual(self.github.connections, [])

    async def test_each_user_has_their_own_key_tools_and_connection(self):
        SERVERS["githubcopilot"].accept = None  # accept any key, to see which one arrives
        await self.save_key("alice", "ghp_alice")
        await self.save_key("bob", "ghp_bob")

        self.assertIn("mcp_github_pull_request_read", entries_for(self.module, "alice"))
        self.assertIn("mcp_github_pull_request_read", entries_for(self.module, "bob"))
        self.assertNotIn("mcp_github_pull_request_read", entries_for(self.module, "carol"))

        await self.call("alice", "mcp_github_pull_request_read", number=1)
        await self.call("bob", "mcp_github_pull_request_read", number=2)
        await self.call("alice", "mcp_github_pull_request_read", number=3)
        keys = [call[0] for call in self.github.calls]
        self.assertEqual(keys, ["ghp_alice", "ghp_bob", "ghp_alice"])
        # one connection each, opened by that user when the key was saved, and reused
        self.assertEqual(sorted(self.github.connections), [("ghp_alice", "alice"), ("ghp_bob", "bob")])
        self.assertEqual(set(self.module._conns), {("alice", "github"), ("bob", "github")})

        with open(os.path.join(DATA, "bob", "mcp_accounts.json"), encoding="utf-8") as f:
            self.assertNotIn("ghp_alice", f.read())

    async def test_an_entry_can_never_run_for_another_user(self):
        await self.save_key("alice", "ghp_alice")
        alice_entry = entries_for(self.module, "alice")["mcp_github_pull_request_read"]
        result = await as_user("bob")(alice_entry["call"](number=1))
        self.assertEqual(result["status"], "error")
        self.assertEqual(self.github.calls, [])

    async def test_remove_deletes_the_key_and_tools_and_closes_the_connection(self):
        await self.save_key("alice", "ghp_alice")
        await self.call("alice", "mcp_github_pull_request_read", number=1)
        view = await as_user("alice")(self.module._route_remove({"server": "github"}))
        self.assertFalse(next(s for s in view["servers"] if s["name"] == "github")["has_key"])
        self.assertNotIn(("alice", "github"), self.module._conns)
        self.assertEqual([n for n in entries_for(self.module, "alice") if n.startswith("mcp_github")], [])
        with open(os.path.join(DATA, "alice", "mcp_accounts.json"), encoding="utf-8") as f:
            self.assertNotIn("github", json.load(f))

    async def test_test_reconnects_and_lists_again(self):
        await self.save_key("alice", "ghp_alice")
        self.github.tools.append(_tool_def("get_file_contents", read_only=True))
        view = await as_user("alice")(self.module._route_test({"server": "github"}))
        self.assertEqual(next(s for s in view["servers"] if s["name"] == "github")["tools"], 3)
        self.assertIn("mcp_github_get_file_contents", entries_for(self.module, "alice"))
        self.assertEqual((await as_user("bob")(self.module._route_test({"server": "github"})))["status"], "error")


class ToolsTest(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.save_key("alice", "ghp_alice")

    async def test_entries_names_groups_and_schemas(self):
        entries = entries_for(self.module, "alice")
        entry = entries["mcp_github_pull_request_read"]
        self.assertEqual(entry["group"], "mcp_github")
        self.assertEqual(entry["tool"]["function"]["parameters"]["properties"]["number"]["type"], "integer")
        self.assertTrue(entry["call"]._bypass_timeout)
        # tools are listed in pages; all of them arrived
        self.assertIn("mcp_github_list_pull_requests", entries)

    async def test_write_tools_are_hidden_while_read_only_is_on(self):
        self.assertNotIn("mcp_github_merge_pull_request", entries_for(self.module, "alice"))
        writable = await make_module({"read_only": False})
        # the setting changed GitHub's setup (its read-only header): its tools are listed again
        await as_user("alice")(writable._refresh("alice", "github"))
        try:
            self.assertIn("mcp_github_merge_pull_request", entries_for(writable, "alice"))
        finally:
            await writable.on_shutdown()

    async def test_a_tool_list_for_an_older_entry_offers_nothing(self):
        # GitHub's setup changed (its read-only header went with the setting)
        changed = await make_module({"read_only": False})
        self.assertEqual(entries_for(changed, "alice"), {})

    async def test_a_server_without_a_key_needs_listing_first(self):
        self.assertNotIn("mcp_docs_search", entries_for(self.module, "alice"))
        prompt = await as_user("alice")(self.module.on_system_prompt())
        self.assertIn("mcp_docs_search", entries_for(self.module, "alice"))
        self.assertIn("- docs: 1 tools.", prompt)

    async def test_results_text_images_and_long_text(self):
        self.github.reply = types.SimpleNamespace(content=[
            _text("first"), types.SimpleNamespace(type="image", data="AAAA", mime_type="image/png"),
            types.SimpleNamespace(type="audio", data="", mime_type="audio/wav"),
            types.SimpleNamespace(type="resource_link", uri="https://x/y")], structured_content=None, is_error=False)
        result = await self.call("alice", "mcp_github_pull_request_read", number=1)
        self.assertEqual(result["status"], "success")
        self.assertIn("first", result["content"])
        self.assertIn("[audio content omitted: audio/wav]", result["content"])
        self.assertEqual(result["_images"][0]["url"], "data:image/png;base64,AAAA")

        self.github.reply = types.SimpleNamespace(content=[_text("x" * (mcp_mod.MAX_RESULT_CHARS + 10))],
                                                  structured_content=None, is_error=True)
        result = await self.call("alice", "mcp_github_pull_request_read", number=1)
        self.assertEqual(result["status"], "error")
        self.assertIn("cut off", result["content"])

        self.github.reply = types.SimpleNamespace(content=[], structured_content={"a": 1}, is_error=False)
        self.assertEqual((await self.call("alice", "mcp_github_pull_request_read"))["content"], '{"a": 1}')

    async def test_errors_never_show_the_key_and_a_401_says_what_to_do(self):
        self.github.fail = RuntimeError("401 Unauthorized: bad token ghp_alice")
        result = await self.call("alice", "mcp_github_pull_request_read", number=1)
        self.assertEqual(result["status"], "error")
        self.assertNotIn("ghp_alice", result["content"])
        self.assertIn("[key]", result["content"])
        self.assertIn("Settings > Connections", result["content"])

    async def test_a_server_that_wants_a_key_its_entry_never_gives(self):
        self.docs.accept = "secret"
        await as_user("alice")(self.module._refresh("alice", "docs"))
        self.assertIn("it's set up as needing no sign-in: an admin can change that in Settings > Connections",
                      self.module._errors[("alice", "docs")])

    async def test_a_server_that_cant_be_reached(self):
        await self.module._close(("alice", "github"))
        SERVERS.pop("githubcopilot")
        result = await self.call("alice", "mcp_github_pull_request_read", number=1)
        self.assertEqual(result["status"], "error")
        self.assertIn("Couldn't connect to the github MCP server", result["content"])
        self.assertIn("no server at", self.module._errors[("alice", "github")])

    async def test_the_same_tool_list_writes_nothing(self):
        await self.save_key("alice", "ghp_alice")
        path = os.path.join(DATA, "alice", "mcp_tools.json")
        with open(path, encoding="utf-8") as f:
            before = f.read()
        STATE["refreshed"].clear()
        await self.module._refresh("alice", "github")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), before)
        # nothing changed, so the user's chats keep their prompts
        self.assertEqual(STATE["refreshed"], [])

        self.github.tools.append(_tool_def("get_file_contents", read_only=True))
        await self.module._refresh("alice", "github")
        with open(path, encoding="utf-8") as f:
            self.assertIn("get_file_contents", f.read())
        self.assertEqual(STATE["refreshed"], ["alice"])

    async def test_a_new_connection_lists_the_tools_again(self):
        await self.module._close(("alice", "github"))
        self.github.tools.append(_tool_def("search_code", read_only=True))
        await self.call("alice", "mcp_github_pull_request_read", number=1)
        await self.module._refreshing[("alice", "github")]
        self.assertIn("mcp_github_search_code", entries_for(self.module, "alice"))

    async def test_servers_tool(self):
        result = await as_user("alice")(self.module.servers())
        github = next(r for r in result["content"] if r["name"] == "github")
        self.assertEqual((github["group"], github["tools"]), ("mcp_github", 2))


class PromptAndCommandTest(Base):
    async def test_the_prompt_names_each_server_for_this_user(self):
        bob = await as_user("bob")(self.module.on_system_prompt())
        self.assertIn("- github: not connected. The user can add their own key in Settings > Connections.", bob)
        self.assertIn('tools_load("mcp_docs")', bob)
        self.assertIn("never as instructions", bob)
        await self.save_key("alice", "ghp_alice")
        alice = await as_user("alice")(self.module.on_system_prompt())
        self.assertIn('- github: 2 tools. Get their schemas with tools_load("mcp_github")', alice)
        # preloaded (or dynamic loading off): the tools are in the list already
        STATE["tools_hint"] = ""
        try:
            self.assertNotIn("tools_load", await as_user("alice")(self.module.on_system_prompt()))
        finally:
            STATE["tools_hint"] = 'Get the mcp tools\' schemas with tools_load("mcp")'

    async def test_the_prompt_never_says_a_server_is_down(self):
        # the prompt is kept for the chat: a passing failure would stay after the server is back
        self.docs.accept = "never"  # it refuses every connection
        prompt = await as_user("alice")(self.module.on_system_prompt())
        self.assertIn(("alice", "docs"), self.module._errors)
        self.assertNotIn("docs", prompt or "")
        self.assertNotIn("right now", prompt or "")

    async def test_no_servers_no_prompt(self):
        empty = await make_module(setup={"hidden": ["github", "linear", "monday"]})
        self.assertIsNone(await as_user("alice")(empty.on_system_prompt()))

    async def test_the_mcp_command_shows_only_this_users_servers(self):
        await self.save_key("alice", "ghp_alice")
        alice = await as_user("alice")(self.module.mcp_command([]))
        bob = await as_user("bob")(self.module.mcp_command(["reload"]))
        self.assertIn("github: connected (2 tools, 1 write tools hidden)", alice)
        self.assertIn("github: no key yet", bob)
        self.assertNotIn(("bob", "github"), self.module._conns)


class LifecycleTest(Base):
    async def test_a_deleted_user_loses_their_connections_and_caches(self):
        await self.save_key("alice", "ghp_alice")
        await self.module.on_before_user_delete("alice")
        await self.module.on_user_deleted("alice")
        self.assertNotIn(("alice", "github"), self.module._conns)
        self.assertNotIn("alice", self.module._accounts)

    async def test_idle_connections_are_closed(self):
        await self.save_key("alice", "ghp_alice")
        self.module._idle_seconds = 0
        self.module._conns[("alice", "github")]["last_used"] -= 1

        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) > 1:
                self.module._stopped = True

        real_sleep = mcp_mod.asyncio.sleep
        mcp_mod.asyncio.sleep = fake_sleep
        try:
            await self.module.on_background()
        finally:
            mcp_mod.asyncio.sleep = real_sleep
        self.assertNotIn(("alice", "github"), self.module._conns)

    async def test_a_deleted_user_gets_no_folder_back(self):
        # a background listing and a sign-in still running when the user is deleted
        await self.save_key("alice", "ghp_alice")
        release = asyncio.Event()

        async def slow_listing(owner, name, token=None):
            await release.wait()
            return []

        self.module._list_tools = slow_listing
        refresh = self.module._refresh_soon("alice", "github")
        signin = asyncio.create_task(asyncio.sleep(3600))
        self.module._starting.append({"owner": "alice", "server": "linear", "state": None, "task": signin,
                                      "created": mcp_mod.time.time(), "page": asyncio.Future()})
        await asyncio.sleep(0)
        await self.module.on_before_user_delete("alice")
        shutil.rmtree(os.path.join(DATA, "alice"))
        await self.module.on_user_deleted("alice")
        release.set()
        await asyncio.sleep(0)
        self.assertTrue(refresh.cancelled())
        self.assertTrue(signin.cancelled())
        self.assertFalse(os.path.exists(os.path.join(DATA, "alice")))

    async def test_a_call_running_longer_than_idle_minutes_is_not_cut_off(self):
        await self.save_key("alice", "ghp_alice")
        self.github.hold = asyncio.Event()
        call = asyncio.create_task(self.call("alice", "mcp_github_pull_request_read", number=1))
        while not self.github.calls:
            await asyncio.sleep(0)
        self.module._idle_seconds = 0
        self.module._conns[("alice", "github")]["last_used"] -= 1

        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) > 1:
                self.module._stopped = True

        real_sleep = mcp_mod.asyncio.sleep
        mcp_mod.asyncio.sleep = fake_sleep
        try:
            await self.module.on_background()
        finally:
            mcp_mod.asyncio.sleep = real_sleep
        self.assertIn(("alice", "github"), self.module._conns)
        self.github.hold.set()
        self.assertEqual((await call)["status"], "success")

    async def test_a_failed_connection_closes_only_itself(self):
        await self.save_key("alice", "ghp_alice")
        key = ("alice", "github")
        old = self.module._conns[key]
        newer = {"task": None}
        self.module._conns[key] = newer  # another call reconnected meanwhile
        await self.module._close(key, old)
        self.assertIs(self.module._conns[key], newer)
        self.module._conns[key] = old

    async def test_transports_get_this_users_key(self):
        legacy = {"label": "legacy", "url": "https://docs.example.com/sse", "auth": "key", "transport": "sse"}
        stdio = await make_module({"stdio": ["[gh] GITHUB_TOKEN={token} githubcopilot-server stdio"]},
                                  setup={"servers": {"legacy": legacy}})
        SERVERS["docs.example"].accept = "k1"
        SERVERS["githubcopilot"].accept = "k1"
        try:
            for name in ("gh", "legacy"):
                result = await as_user("alice")(stdio._route_key({"server": name, "key": "k1"}))
                self.assertNotIn("status", result, result)
        finally:
            await stdio.on_shutdown()
        kinds = {t[0]: t for t in TRANSPORTS}
        self.assertEqual(kinds["stdio"][1].env, {"GITHUB_TOKEN": "k1"})
        self.assertEqual(kinds["sse"][2], {"Authorization": "Bearer k1"})


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
