"""
The tool bridge (upstream b50f25d7 and after, with the fork's changes).

With dynamic tool loading, tools_load returns tool schemas instead of adding the tools to
the request, and the AI runs them with tools_call(name, params). The tools list sent to
the API never changes mid-chat: a change makes a prompt-caching server process the whole
conversation again.

Covers the loader (tools_load, tools_call, argument checks, blocked modules in scheduled
runs), the agentic loop (a bridged tool keeps its own timeout setting, a tool called by
name without the bridge still runs), and how a tools_call call is shown: as the tool it
runs, in history, while streaming and in logs, while the stored history keeps the call
as the AI made it.

Uses the REAL core/tool_loader.py, core/toolcalls.py, core/turns.py and core/context.py
against a fake `core`.

Run:  venv\\Scripts\\python tests\\test_tool_bridge.py
"""
import asyncio
import contextvars
import copy
import importlib.util
import json
import os
import sys
import types
import typing
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

CONFIG = {
    "api": {"max_context": 100000, "max_messages": 200},
    "model": {
        "automatically_compress_context": False,
        "context_compression_threshold": 0.9,
        "keep_reasoning_in_context": True,
        "only_preserve_reasoning_for_current_agentic_loop": False,
        "dynamic_tool_loading": True,
        "preloaded_modules": ["memory"],
    },
    "core": {"cmd_prefix": "/", "tool_timeout": 0.2},
}
EXECUTION = {"current": None}


def _config_get(*keys, default=None):
    current = CONFIG
    for key in keys:
        if not isinstance(current, dict) or key not in current:
            return default
        current = current[key]
    return current


_core_mod = types.ModuleType("core")
_core_mod.log = lambda category, msg: None
_core_mod.debug = False
_core_mod.detail_error = lambda e: str(e)
_core_mod.config = types.SimpleNamespace(get=_config_get)
_core_mod.api = types.SimpleNamespace(APIError=type("APIError", (Exception,), {}))
_core_mod.current_execution = contextvars.ContextVar("current_execution", default=None)
sys.modules["core"] = _core_mod


def _load(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *rel_path.split("/")))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


loader_mod = _load("ol_tool_loader_bridge_test", "core/tool_loader.py")
_core_mod.tool_loader = loader_mod
ctx_mod = _load("ol_context_bridge_test", "core/context.py")
turns_mod = _load("ol_turns_bridge_test", "core/turns.py")
toolcalls_mod = _load("ol_toolcalls_bridge_test", "core/toolcalls.py")
# the loader reads the run's execution (blocked modules, its own tool set)
_core_mod.context = types.SimpleNamespace(get_execution=lambda **kwargs: EXECUTION["current"],
                                          Context=ctx_mod.Context)


def _tool(bypass_timeout=False):
    def decorator(f):
        f._is_tool = True
        f._bypass_timeout = bypass_timeout
        return f
    return decorator


class FakeModule:
    disabled_tools = []

    def __init__(self, name):
        self.name = name
        self.calls = []

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}


class Docs(FakeModule):
    @_tool()
    async def save(self, name: str, content: str, pinned: bool = False):
        """saves a doc"""
        self.calls.append(("save", name, content, pinned))
        return self.result(f"saved {name}")


class Memory(FakeModule):
    @_tool()
    async def search(self, query: str):
        """searches memories"""
        return self.result([])


class Viewer(FakeModule):
    @_tool()
    async def picture(self):
        """returns an image, as coder_view_image does"""
        return {"status": "success", "content": "a picture",
                "_images": [{"name": "a.png", "url": "data:image/png;base64,AAAA"}]}


class Shell(FakeModule):
    @_tool(bypass_timeout=True)
    async def run(self, command: str):
        """runs a command; may take a while"""
        await asyncio.sleep(0.4)  # longer than tool_timeout
        return self.result(f"ran {command}")

    @_tool()
    async def quick(self):
        """times out like any tool"""
        await asyncio.sleep(0.4)
        return self.result("never")


class FakeHistory:
    def __init__(self, messages=None):
        self.data = list(messages or [])

    async def get(self):
        return self.data

    async def add(self, message, **kwargs):
        self.data.append(dict(message))
        return True


class FakeChat:
    def __init__(self, history):
        self.data = [{"id": "chat-1", "title": "t"}]
        self.messages = history

    def get(self, key=None, default=None, index=None):
        return self.data[0].get(key, default)

    async def get_system_prompt(self, new_turn=False):
        # which requests asked for a new build (only a turn's first may)
        self.prompt_turns = getattr(self, "prompt_turns", []) + [new_turn]
        return "system prompt"

    def set_token_usage(self, tokens, mark=0, index=None, through=0):
        self.data[0]["token_usage"] = tokens


class FakeAPI:
    """replies with the queued turns, recording the tools each request was sent"""

    def __init__(self, replies=()):
        self.replies = list(replies)
        self.tools_sent = []
        self.contexts = []
        self.connected = True
        self.supports_developer_role = False
        self.cancel_request = False

    async def send_stream(self, context, tools=None, **kwargs):
        self.tools_sent.append([t["function"]["name"] for t in tools or []])
        self.contexts.append(context)
        reply = self.replies.pop(0)
        if reply.get("tool_calls"):
            yield {"type": "tool_calls", "content": reply["tool_calls"], "tool_calls": reply["tool_calls"]}
        else:
            yield {"type": "content", "content": reply["content"]}


class FakeManager:
    def __init__(self, channel):
        self.channel = channel
        self.API = channel.api
        self.modules = channel.modules

    @property
    def tools(self):
        return self.channel.tool_loader.active_tools

    async def get_end_prompt(self, prevent_recursion=False):
        return ""


class FakeChannel:
    def __init__(self, messages=(), api=None):
        self.api = api or FakeAPI()
        self.logs = []
        self.modules = {"docs": Docs("docs"), "memory": Memory("memory"), "shell": Shell("shell")}
        self.tool_loader = loader_mod.ToolLoader(self)
        self.manager = FakeManager(self)
        for module in self.modules.values():
            self.tool_loader.register_module(module)
        self.tool_loader.register_meta_tools()
        context = object.__new__(ctx_mod.Context)
        context.channel = self
        context.model_name = None
        context.using_api_token_data = False
        context.token_encoding = None
        context._compressing = set()
        context._cancel_token = None
        context.chat = FakeChat(FakeHistory(messages))
        self.context = context

    def _extract_content(self, message):
        return message.get("content")

    def log(self, category, message):
        self.logs.append((category, message))

    def log_error(self, message, e):
        self.logs.append(("error", f"{message}: {e}"))

    async def push(self, message):
        self.logs.append(("push", message))


def _call(call_id, name, args):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _bridge(call_id, name, params):
    return _call(call_id, "tools_call", {"name": name, "params": json.dumps(params)})


def _names(tools):
    return [t["function"]["name"] for t in tools]


class LoaderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        EXECUTION["current"] = None
        self.channel = FakeChannel()
        self.loader = self.channel.tool_loader

    async def test_the_tools_list_is_the_meta_tools_and_the_preloaded_modules(self):
        self.assertEqual(_names(self.loader.active_tools), ["tools_load", "tools_call", "memory_search"])

    async def test_tools_load_returns_schemas_and_leaves_the_tools_list_alone(self):
        before = copy.deepcopy(self.loader.active_tools)
        result = await self.loader.tools_load(["docs"])
        self.assertEqual(result["status"], "success")
        self.assertEqual([t["name"] for t in result["tools"]], ["docs_save"])
        self.assertIn("content", result["tools"][0]["parameters"]["properties"])
        self.assertIn("tools_call", result["note"])
        self.assertEqual(self.loader.active_tools, before)
        # a module name on its own works too (module prompts say tools_load("docs"))
        self.assertEqual((await self.loader.tools_load("docs"))["status"], "success")
        # and the old argument name, which older chats show the model
        self.assertEqual((await self.loader.tools_load(module_name="docs"))["status"], "success")

    async def test_tools_load_with_an_unknown_module(self):
        result = await self.loader.tools_load(["nope"])
        self.assertEqual(result["status"], "error")
        self.assertIn("Enabled modules: docs, memory, shell", result["content"])

    async def test_tools_call_runs_the_tool_with_checked_arguments(self):
        result = await self.loader.tools_call("docs_save", json.dumps(
            {"name": "a.md", "content": "hi", "pinned": "true"}))
        self.assertEqual(result, {"status": "success", "content": "saved a.md"})
        # "true" became a bool
        self.assertEqual(self.channel.modules["docs"].calls, [("save", "a.md", "hi", True)])

    async def test_tools_call_refuses_bad_calls(self):
        cases = {
            "missing": (await self.loader.tools_call("docs_save", '{"name": "a.md"}'), "Valid parameters"),
            "extra": (await self.loader.tools_call("docs_save", '{"name": "a", "content": "b", "x": 1}'),
                      "Invalid arguments"),
            "unknown": (await self.loader.tools_call("docs_nope", "{}"), "No tool named 'docs_nope'"),
            "meta": (await self.loader.tools_call("tools_load", "{}"), "meta tool"),
            "not an object": (await self.loader.tools_call("docs_save", "[1]"), "must be a JSON object"),
            "no name": (await self.loader.tools_call(None, "{}"), "name must be"),
            "2 for a bool": (await self.loader.tools_call("docs_save", '{"name": "a", "content": "b", "pinned": 2}'),
                             "'pinned' expects boolean"),
            "a bool for text": (await self.loader.tools_call("docs_save", '{"name": true, "content": "b"}'),
                                "'name' expects string"),
            "garbage params": (await self.loader.tools_call("docs_save", "hello"), "must be a JSON object"),
        }
        for label, (result, text) in cases.items():
            self.assertEqual(result["status"], "error", label)
            self.assertIn(text, result["content"], label)
        self.assertEqual(self.channel.modules["docs"].calls, [])

    async def test_params_encoded_twice_and_optional_annotations(self):
        twice = json.dumps(json.dumps({"name": "a.md", "content": "hi", "pinned": 1}))
        self.assertEqual((await self.loader.tools_call("docs_save", twice))["status"], "success")
        self.assertEqual(self.channel.modules["docs"].calls, [("save", "a.md", "hi", True)])

        def f(count: typing.Optional[int] = None, tags: list = None):
            pass
        args, error = self.loader._preflight_args(f, "f", {"count": "3", "tags": '["a"]'})
        self.assertIsNone(error)
        self.assertEqual(args, {"count": 3, "tags": ["a"]})

    async def test_a_scheduled_runs_blocked_module_is_refused_both_ways(self):
        EXECUTION["current"] = types.SimpleNamespace(blocked_modules={"shell"}, active_tools=[], active_names=[])
        try:
            self.loader.reset_for_new_chat()
            self.assertNotIn("shell_run", self.loader.active_names)
            loaded = await self.loader.tools_load(["shell"])
            called = await self.loader.tools_call("shell_run", '{"command": "ls"}')
        finally:
            EXECUTION["current"] = None
        for result in (loaded, called):
            self.assertEqual(result["status"], "error")
            self.assertIn("isn't available in scheduled runs", result["content"])

    async def test_without_dynamic_loading_every_tool_is_listed(self):
        CONFIG["model"]["dynamic_tool_loading"] = False
        try:
            channel = FakeChannel()
            channel.tool_loader.reset_for_new_chat()
            self.assertEqual(sorted(channel.tool_loader.active_names),
                             ["docs_save", "memory_search", "shell_quick", "shell_run"])
        finally:
            CONFIG["model"]["dynamic_tool_loading"] = True


class AgenticLoopTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        EXECUTION["current"] = None

    async def _run(self, *calls, reply="done", extra=()):
        api = FakeAPI([{"content": reply}])
        channel = FakeChannel([{"role": "user", "content": "go"}], api=api)
        for module in extra:
            channel.modules[module.name] = module
            channel.tool_loader.register_module(module)
        manager = toolcalls_mod.ToolcallManager(channel)
        tokens = [t async for t in manager.process({"role": "assistant", "content": "", "tool_calls": list(calls)})]
        results = [json.loads(t["content"]) for t in tokens if t.get("type") == "tool"]
        return channel, api, results

    async def test_a_bridged_call_runs_and_the_tools_list_stays_the_same(self):
        channel, api, results = await self._run(_bridge("b1", "docs_save", {"name": "a.md", "content": "hi"}))
        self.assertEqual(results, [{"status": "success", "content": "saved a.md"}])
        self.assertEqual(api.tools_sent, [["tools_load", "tools_call", "memory_search"]])
        # the history keeps the call as the AI made it
        stored = channel.context.chat.messages.data[1]["tool_calls"][0]
        self.assertEqual(stored["function"]["name"], "tools_call")

    async def test_a_bridged_tool_keeps_its_own_timeout_setting(self):
        _, _, results = await self._run(_bridge("b1", "shell_run", {"command": "ls"}),
                                        _bridge("b2", "shell_quick", {}))
        self.assertEqual(results[0], {"status": "success", "content": "ran ls"})
        self.assertEqual(results[1]["status"], "error")
        self.assertIn("timed out", results[1]["content"])

    async def test_a_bridged_tools_images_reach_the_tool_message(self):
        channel, _, results = await self._run(_bridge("i1", "viewer_picture", {}), extra=[Viewer("viewer")])
        self.assertEqual(results, [{"status": "success", "content": "a picture"}])
        tool_message = channel.context.chat.messages.data[2]
        self.assertEqual(tool_message["_metadata"]["images"][0]["name"], "a.png")

    async def test_a_tool_called_by_name_without_the_bridge_still_runs(self):
        # the AI saw docs_save's schema from tools_load and called it directly
        _, _, results = await self._run(_call("d1", "docs_save", {"name": "b.md", "content": "x"}))
        self.assertEqual(results, [{"status": "success", "content": "saved b.md"}])

    async def test_a_direct_call_to_a_blocked_module_is_refused(self):
        EXECUTION["current"] = types.SimpleNamespace(
            blocked_modules={"shell"}, active_tools=[], active_names=[],
            messages=None, cancel_token=None)
        try:
            _, _, results = await self._run(_call("s1", "shell_run", {"command": "ls"}))
        finally:
            EXECUTION["current"] = None
        self.assertEqual(results[0]["status"], "error")
        self.assertIn("isn't available in scheduled runs", results[0]["content"])


CURRENT_USER = {"name": None}


class Connected(FakeModule):
    """a module with tools of each user's own (Module.user_tools(), as the MCP module's
    servers): alice has a github server, bob has none"""

    @_tool()
    async def servers(self):
        """lists the user's servers"""
        return self.result(CURRENT_USER["name"])

    def user_tools(self):
        if CURRENT_USER["name"] != "alice":
            return {}

        async def read_pr(**arguments):
            self.calls.append(("alice", arguments))
            return self.result(f"pr {arguments.get('number')}")
        read_pr._bypass_timeout = True
        schema = {"type": "object", "properties": {"number": {"type": "integer"}}}
        return {
            "connected_github_read_pr": {
                "tool": {"type": "function", "function": {"name": "connected_github_read_pr",
                                                          "description": "reads a PR", "parameters": schema}},
                "description": "reads a PR", "group": "connected_github", "call": read_pr},
            # never shadows a shared tool, and must carry the module's prefix
            "connected_servers": {"tool": {}, "description": "", "call": read_pr},
            "github_read_pr": {"tool": {}, "description": "", "call": read_pr},
        }


class UserToolsTest(unittest.IsolatedAsyncioTestCase):
    """fork: Module.user_tools(), tools that belong to the current user: found by
    tools_load (by module or group), tools_call and a direct call, never another user's"""

    def setUp(self):
        EXECUTION["current"] = None
        CURRENT_USER["name"] = "alice"
        self.channel = FakeChannel()
        self.module = Connected("connected")
        self.channel.modules["connected"] = self.module
        self.channel.tool_loader.register_module(self.module)
        self.loader = self.channel.tool_loader

    def tearDown(self):
        CURRENT_USER["name"] = None

    async def test_tools_load_finds_them_by_module_and_by_group(self):
        by_module = await self.loader.tools_load(["connected"])
        self.assertEqual([t["name"] for t in by_module["tools"]], ["connected_servers", "connected_github_read_pr"])
        by_group = await self.loader.tools_load(["connected_github"])
        self.assertEqual([t["name"] for t in by_group["tools"]], ["connected_github_read_pr"])
        self.assertIn("number", by_group["tools"][0]["parameters"]["properties"])

    async def test_tools_call_runs_the_users_own_tool(self):
        result = await self.loader.tools_call("connected_github_read_pr", '{"number": 7}')
        self.assertEqual(result, {"status": "success", "content": "pr 7"})
        self.assertEqual(self.module.calls, [("alice", {"number": 7})])
        # the shared tool of the same name wins, and a name without the prefix isn't taken
        self.assertEqual((await self.loader.tools_call("connected_servers", "{}"))["content"], "alice")
        self.assertIn("No tool named", (await self.loader.tools_call("github_read_pr", "{}"))["content"])

    async def test_another_user_never_reaches_them(self):
        CURRENT_USER["name"] = "bob"
        loaded = await self.loader.tools_load(["connected_github"])
        called = await self.loader.tools_call("connected_github_read_pr", '{"number": 7}')
        self.assertEqual(loaded["status"], "error")
        self.assertIn("No tool named", called["content"])
        self.assertEqual(self.module.calls, [])
        # alice's group is named only in alice's errors
        CURRENT_USER["name"] = "alice"
        self.assertIn("Your own tool groups: connected_github", (await self.loader.tools_load(["nope"]))["content"])

    async def test_a_direct_call_and_a_bridged_call_run_through_the_agentic_loop(self):
        api = FakeAPI([{"content": "done"}])
        channel = FakeChannel([{"role": "user", "content": "go"}], api=api)
        channel.modules["connected"] = self.module
        channel.tool_loader.register_module(self.module)
        manager = toolcalls_mod.ToolcallManager(channel)
        calls = [_call("d1", "connected_github_read_pr", {"number": 1}),
                 _bridge("b1", "connected_github_read_pr", {"number": 2})]
        tokens = [t async for t in manager.process({"role": "assistant", "content": "", "tool_calls": calls})]
        results = [json.loads(t["content"]) for t in tokens if t.get("type") == "tool"]
        self.assertEqual(results, [{"status": "success", "content": "pr 1"}, {"status": "success", "content": "pr 2"}])
        # the tools list sent to the API is unchanged
        self.assertEqual(api.tools_sent, [["tools_load", "tools_call", "memory_search"]])

    async def test_a_disabled_tool_and_a_blocked_module_are_refused(self):
        self.module.disabled_tools = ["github_read_pr"]
        try:
            result = await self.loader.tools_call("connected_github_read_pr", "{}")
            self.assertIn("disabled", result["content"])
        finally:
            self.module.disabled_tools = []
        EXECUTION["current"] = types.SimpleNamespace(blocked_modules={"connected"}, active_tools=[], active_names=[])
        try:
            loaded = await self.loader.tools_load(["connected_github"])
            called = await self.loader.tools_call("connected_github_read_pr", "{}")
        finally:
            EXECUTION["current"] = None
        for result in (loaded, called):
            self.assertIn("isn't available in scheduled runs", result["content"])
        self.assertEqual(self.module.calls, [])

    async def test_without_dynamic_loading_the_users_tools_are_listed(self):
        CONFIG["model"]["dynamic_tool_loading"] = False
        try:
            self.loader.reset_for_new_chat()
            self.assertIn("connected_github_read_pr", self.loader.active_names)
            CURRENT_USER["name"] = "bob"
            self.loader.reset_for_new_chat()
            self.assertNotIn("connected_github_read_pr", self.loader.active_names)
        finally:
            CONFIG["model"]["dynamic_tool_loading"] = True

    async def test_a_failing_hook_is_logged_and_the_rest_still_works(self):
        def broken():
            raise RuntimeError("boom")
        self.module.user_tools = broken
        self.assertEqual(self.loader.user_entries(), {})
        self.assertTrue(any("boom" in message for _, message in self.channel.logs))
        self.assertEqual((await self.loader.tools_call("docs_save", '{"name": "a", "content": "b"}'))["status"],
                         "success")


class LoopReasoningTest(unittest.IsolatedAsyncioTestCase):
    """only_preserve_reasoning_for_current_agentic_loop: finished loops lose their
    tool-call reasoning, the loop in progress keeps it"""

    def setUp(self):
        EXECUTION["current"] = None
        CONFIG["model"]["only_preserve_reasoning_for_current_agentic_loop"] = True

    def tearDown(self):
        CONFIG["model"]["only_preserve_reasoning_for_current_agentic_loop"] = False

    async def test_the_loop_in_progress_keeps_its_reasoning(self):
        earlier = [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "", "reasoning_content": "old plan",
             "tool_calls": [_call("o1", "memory_search", {"query": "a"})]},
            {"role": "tool", "tool_call_id": "o1", "content": "[]"},
            {"role": "assistant", "content": "answered", "reasoning_content": "old conclusion"},
            {"role": "user", "content": "second"},
        ]
        api = FakeAPI([{"content": "done"}])
        channel = FakeChannel(earlier, api=api)
        # a WebUI run: its own execution, as every run has
        EXECUTION["current"] = types.SimpleNamespace(
            blocked_modules=set(), active_tools=channel.tool_loader.active_tools,
            active_names=channel.tool_loader.active_names, messages=None, cancel_token=None)
        try:
            manager = toolcalls_mod.ToolcallManager(channel)
            call = {"role": "assistant", "content": "", "reasoning_content": "new plan",
                    "tool_calls": [_call("n1", "memory_search", {"query": "b"})]}
            [t async for t in manager.process(call)]
        finally:
            EXECUTION["current"] = None
        # no request or measurement inside the loop may build the system prompt again
        self.assertNotIn(True, channel.context.chat.prompt_turns)
        sent = api.contexts[0]
        reasoning = {m.get("content") or m["tool_calls"][0]["id"]: m.get("reasoning_content")
                     for m in sent if m["role"] == "assistant"}
        self.assertEqual(reasoning, {"o1": None, "answered": "old conclusion", "n1": "new plan"})

    def test_without_a_user_message_nothing_is_stripped(self):
        messages = [{"role": "assistant", "reasoning_content": "r", "tool_calls": []}]
        self.assertEqual(ctx_mod.strip_earlier_loop_reasoning(messages), messages)


class DisplayTest(unittest.IsolatedAsyncioTestCase):
    def test_bridged_call_parts(self):
        args = json.dumps({"name": "docs_save", "params": json.dumps({"name": "a.md"})})
        self.assertEqual(loader_mod.bridged_call("tools_call", args), ("docs_save", {"name": "a.md"}))
        self.assertEqual(loader_mod.bridged_call("docs_save", args), (None, None))
        self.assertEqual(loader_mod.called_tool_name(_bridge("x", "web_reader_read", {})), "web_reader_read")
        self.assertEqual(loader_mod.called_tool_name(_call("x", "docs_save", {})), "docs_save")

    def test_called_tool_name_reads_the_name_as_tools_call_does(self):
        # tools_call strips the name and JSON decodes escapes, so the memory module's
        # outside-content check must too, or a web result would count as trusted
        spaced = {"id": "x", "type": "function", "function": {
            "name": "tools_call", "arguments": '{"name": " web_reader_read", "params": "{}"}'}}
        escaped = {"id": "x", "type": "function", "function": {
            "name": "tools_call", "arguments": '{"name": "web\\u005freader_read", "params": "{}"}'}}
        self.assertEqual(loader_mod.called_tool_name(spaced), "web_reader_read")
        self.assertEqual(loader_mod.called_tool_name(escaped), "web_reader_read")

    def _shown(self, arguments):
        call = {"id": "s", "type": "function", "function": {"name": "tools_call", "arguments": arguments}}
        return loader_mod.display_tool_call(call)["function"]

    def test_streaming_arguments_never_read_as_complete(self):
        # artifact.js only takes complete argument JSON, so a half-streamed path
        # ("about.htm" before the "l") must not become a page
        inner = json.dumps({"sandbox": "s", "path": "site/about.html", "content": "a \"q\" \\ é\n" * 50})
        whole = json.dumps({"name": "coder_file_create", "params": inner})
        for cut in range(1, len(whole)):
            shown = self._shown(whole[:cut])
            if shown["name"] == "tools_call":
                continue
            self.assertEqual(shown["name"], "coder_file_create")
            self.assertTrue(inner.startswith(shown["arguments"]), cut)
            if shown["arguments"] != inner:
                with self.assertRaises(ValueError, msg=cut):
                    json.loads(shown["arguments"])
        self.assertEqual(self._shown(whole)["arguments"], inner)
        # the name only counts once its closing quote is in
        self.assertEqual(self._shown('{"name": "docs_sa')["name"], "tools_call")

    def test_display_makes_complete_arguments_valid_json(self):
        raw_newline = '{"name": "docs_save", "params": "{\\"content\\": \\"a\nb\\"}"}'
        self.assertEqual(json.loads(self._shown(raw_newline)["arguments"]), {"content": "a\nb"})
        as_object = json.dumps({"name": "docs_save", "params": {"name": "a.md"}})
        self.assertEqual(json.loads(self._shown(as_object)["arguments"]), {"name": "a.md"})

    def test_display_copy_shows_the_wrapped_tool(self):
        call = _bridge("b1", "docs_save", {"name": "a.md", "content": "hi"})
        original = copy.deepcopy(call)
        shown = loader_mod.display_tool_call(call)
        self.assertEqual(shown["function"]["name"], "docs_save")
        self.assertEqual(json.loads(shown["function"]["arguments"]), {"name": "a.md", "content": "hi"})
        self.assertTrue(shown["_metadata"]["bridge"])
        self.assertEqual(call, original)
        plain = _call("p", "memory_search", {"query": "x"})
        self.assertIs(loader_mod.display_tool_call(plain), plain)

    async def test_history_turns_show_the_wrapped_tool(self):
        history = [{"role": "user", "content": "go"},
                   {"role": "assistant", "content": "", "tool_calls": [_bridge("b1", "docs_save", {"name": "a"})]},
                   {"role": "tool", "tool_call_id": "b1", "content": "saved"}]
        stored = copy.deepcopy(history)
        turns = await turns_mod.TurnCollector().group_history(history)
        call = turns[1]["messages"][0]["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "docs_save")
        self.assertEqual(call["response"], "saved")
        self.assertEqual(history, stored)

    async def test_streamed_turns_show_the_wrapped_tool(self):
        partial = [{"id": "b1", "type": "function",
                    "function": {"name": "tools_call", "arguments": '{"name": "docs_sa'}}]
        whole = [_bridge("b1", "docs_save", {"name": "a"})]

        async def stream():
            yield {"type": "tool_call_delta", "tool_calls": partial}
            yield {"type": "tool_calls", "tool_calls": whole}
            yield {"type": "tool", "tool_call_id": "b1", "content": "saved"}

        shown = [p["content"]["tool_calls"][0] async for p in turns_mod.TurnCollector().group_stream(stream())
                 if p["type"] == "turn"]
        self.assertEqual([c["function"]["name"] for c in shown], ["tools_call", "docs_save", "docs_save"])
        self.assertEqual(shown[-1]["response"], "saved")
        self.assertEqual(whole[0]["function"]["name"], "tools_call")

    def test_log_line_shows_the_wrapped_tool(self):
        manager = toolcalls_mod.ToolcallManager(FakeChannel())
        line = manager.display_call(_bridge("b1", "docs_save", {"name": "a.md"}))
        self.assertTrue(line.startswith("🔧 docs_save("), line)


if __name__ == "__main__":
    unittest.main(verbosity=2)
