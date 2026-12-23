"""
Images in the AI's context.

- Context.get() keeps the images of earlier messages (upstream d4a17af4). It used to
  strip them from all but the last message, so an image posted in chat was gone as
  soon as the AI made a tool call.
- A tool can show the AI an image: Module.result(images=...) -> toolcalls.py keeps it
  on the tool message's metadata -> Context.get() sends it in a user message after
  that run of tool results. The stored history gets no extra message, and the
  chat's turns (what the browser loads) leave the image data out.

Run:  venv\\Scripts\\python tests\\test_tool_images.py
"""
import contextvars
import copy
import importlib.util
import json
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

CONFIG = {
    "api": {"max_context": 100000},
    "model": {
        "automatically_compress_context": False,
        "context_compression_threshold": 0.9,
        "keep_reasoning_in_context": True,
        "only_preserve_reasoning_for_current_agentic_loop": False,
        "dynamic_tool_loading": True,
    },
    "core": {"cmd_prefix": "/", "tool_timeout": 10},
}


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


# turns.py and toolcalls.py show a tools_call call as the tool it runs, with the real loader's helpers
_core_mod.tool_loader = _load("ol_tool_loader_images_test", "core/tool_loader.py")
ctx_mod = _load("ol_context_images_test", "core/context.py")
turns_mod = _load("ol_turns_images_test", "core/turns.py")
toolcalls_mod = _load("ol_toolcalls_images_test", "core/toolcalls.py")
module_mod = _load("ol_module_images_test", "core/module.py")
_core_mod.context = ctx_mod

RED = "data:image/png;base64,UkVE"
BLUE = "data:image/png;base64,QkxVRQ=="


def _user_with_image(text, url=RED):
    return {"role": "user", "content": [{"type": "text", "text": text},
                                        {"type": "image_url", "image_url": {"url": url}}]}


def _call(call_id, name, args):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _images_in(message):
    content = message.get("content")
    if not isinstance(content, list):
        return []
    return [b["image_url"]["url"] for b in content if isinstance(b, dict) and b.get("type") == "image_url"]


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

    async def set(self, key, value, index=None):
        self.data[0][key] = value
        return True

    def set_token_usage(self, tokens, mark=0, index=None, through=0, trim=0):
        self.data[0]["token_usage"] = tokens
        self.data[0]["token_usage_mark"] = mark


class FakeAPI:
    """replies with the queued turns, recording each context it was sent"""

    def __init__(self, replies=()):
        self.replies = list(replies)
        self.requests = []
        self.connected = True
        self.supports_developer_role = False
        self.cancel_request = False

    async def send_stream(self, context, tools=None, **kwargs):
        self.requests.append(copy.deepcopy(context))
        reply = self.replies.pop(0)
        if reply.get("tool_calls"):
            yield {"type": "tool_calls", "content": reply["tool_calls"], "tool_calls": reply["tool_calls"]}
        else:
            yield {"type": "content", "content": reply["content"]}


class FakeChannel:
    def __init__(self, messages, api=None, modules=None, catalog=None):
        api = api or FakeAPI()
        self.api = api
        self.logs = []
        self.manager = types.SimpleNamespace(
            API=api, tools=[], modules=modules or {}, tool_names=set(catalog or {}),
            get_system_prompt=self._system_prompt, get_end_prompt=self._end_prompt,
        )
        self.tool_loader = types.SimpleNamespace(meta_tool_names=set(), catalog=catalog or {},
                                                 call_rejection=lambda name: None)
        context = object.__new__(ctx_mod.Context)
        context.channel = self
        context.model_name = None
        context.using_api_token_data = False
        context.token_encoding = None
        context._compressing = set()
        context._compress_failed = {}
        context._cancel_token = None
        context.chat = FakeChat(FakeHistory(messages))
        self.context = context

    async def _system_prompt(self):
        return "system prompt"

    async def _end_prompt(self, prevent_recursion=False):
        return ""

    def _extract_content(self, message):
        return message.get("content")

    def log(self, category, message):
        self.logs.append((category, message))

    def log_error(self, message, e):
        self.logs.append(("error", f"{message}: {e}"))

    async def push(self, message):
        self.logs.append(("push", message))


class EarlierImagesTest(unittest.IsolatedAsyncioTestCase):
    """upstream d4a17af4: the images of earlier messages stay in the context"""

    async def test_an_image_stays_after_the_ai_makes_a_tool_call(self):
        # the user's image, then a tool call made while answering it
        channel = FakeChannel([
            _user_with_image("what colour is this?"),
            {"role": "assistant", "content": "", "tool_calls": [_call("t1", "coder_glob", {"pattern": "*"})]},
            {"role": "tool", "tool_call_id": "t1", "content": "[]"},
        ])
        sent = await channel.context.get(system_prompt=False, end_prompt=False)
        self.assertEqual([_images_in(m) for m in sent if m["role"] == "user"], [[RED]])

    async def test_images_from_earlier_turns_stay_and_history_is_unchanged(self):
        history = [
            _user_with_image("first", RED),
            {"role": "assistant", "content": "red"},
            _user_with_image("second", BLUE),
            {"role": "assistant", "content": "blue"},
            {"role": "user", "content": "which came first?"},
        ]
        stored = copy.deepcopy(history)
        channel = FakeChannel(history)
        sent = await channel.context.get(system_prompt=False, end_prompt=False)
        self.assertEqual([url for m in sent for url in _images_in(m)], [RED, BLUE])
        self.assertEqual(channel.context.chat.messages.data, stored)


class ToolImagesTest(unittest.IsolatedAsyncioTestCase):
    def test_module_result_carries_images(self):
        result = module_mod.Module.result(None, "Showing a.png", images=[{"name": "a.png", "url": RED}])
        self.assertEqual(result, {"status": "success", "content": "Showing a.png",
                                  "_images": [{"name": "a.png", "url": RED}]})
        # without images it's upstream's result
        self.assertEqual(module_mod.Module.result(None, "x", success=False), {"status": "error", "content": "x"})

    def test_split_tool_images(self):
        response = {"status": "success", "content": "ok",
                    "_images": [{"name": "a.png", "url": RED}, {"name": "bad", "url": "https://x/y.png"},
                                {"name": "no url"}, "junk"]}
        rest, images = toolcalls_mod.split_tool_images(response)
        self.assertEqual(rest, {"status": "success", "content": "ok"})
        # only data:image urls: a tool can't make the AI fetch a url
        self.assertEqual(images, [{"name": "a.png", "url": RED}])
        self.assertIn("_images", response)   # the tool's own dict isn't changed
        for plain in ("text", {"status": "success", "content": "ok"}, None):
            self.assertEqual(toolcalls_mod.split_tool_images(plain), (plain, []))

    async def test_images_follow_the_run_of_tool_results(self):
        history = [
            {"role": "user", "content": "compare the two photos in the chat's files"},
            {"role": "assistant", "content": "", "tool_calls": [
                _call("a", "coder_view_image", {"path": "a.png"}),
                _call("b", "coder_file_read", {"path": "notes.txt"}),
                _call("c", "coder_view_image", {"path": "b.png"})]},
            {"role": "tool", "tool_call_id": "a", "content": "Showing a.png",
             "_metadata": {"images": [{"name": "a.png", "url": RED}]}},
            {"role": "tool", "tool_call_id": "b", "content": "notes"},
            {"role": "tool", "tool_call_id": "c", "content": "Showing b.png",
             "_metadata": {"images": [{"name": "b.png", "url": BLUE}]}},
            {"role": "assistant", "content": "the first is red, the second blue"},
        ]
        stored = copy.deepcopy(history)
        channel = FakeChannel(history)
        sent = await channel.context.get(system_prompt=False, end_prompt=False)

        roles = [m["role"] for m in sent]
        # every tool result follows its call; the images come after all of them
        self.assertEqual(roles, ["user", "assistant", "tool", "tool", "tool", "assistant", "user", "assistant"])
        self.assertEqual(sent[5]["content"], " ")   # the turn-order spacer between tool and user
        self.assertEqual(_images_in(sent[6]), [RED, BLUE])
        self.assertIn("a.png, b.png", sent[6]["content"][0]["text"])
        # the tool results themselves are text, with no metadata
        self.assertEqual([m["content"] for m in sent[2:5]], ["Showing a.png", "notes", "Showing b.png"])
        self.assertTrue(all("_metadata" not in m for m in sent))
        # nothing was added to the stored history
        self.assertEqual(channel.context.chat.messages.data, stored)

    async def test_images_at_the_end_of_the_history(self):
        # the request the agentic loop makes right after the tool ran
        channel = FakeChannel([
            {"role": "user", "content": "what's in photo.png?"},
            {"role": "assistant", "content": "", "tool_calls": [_call("a", "coder_view_image", {"path": "photo.png"})]},
            {"role": "tool", "tool_call_id": "a", "content": "Showing photo.png",
             "_metadata": {"images": [{"name": "photo.png", "url": RED}]}},
        ])
        sent = await channel.context.get(system_prompt=False, end_prompt=False)
        self.assertEqual([m["role"] for m in sent], ["user", "assistant", "tool", "assistant", "user"])
        self.assertEqual(_images_in(sent[-1]), [RED])

    async def test_turns_leave_the_image_data_out(self):
        history = [
            {"role": "user", "content": "look"},
            {"role": "assistant", "content": "", "tool_calls": [_call("a", "coder_view_image", {"path": "p.png"})]},
            {"role": "tool", "tool_call_id": "a", "content": "Showing p.png",
             "_metadata": {"images": [{"name": "p.png", "url": RED}], "timestamp": 5}},
            {"role": "assistant", "content": "red"},
        ]
        stored = copy.deepcopy(history)
        turns = await turns_mod.TurnCollector().group_history(history)
        payload = json.dumps(turns)
        self.assertNotIn("UkVE", payload)
        tool = next(m for t in turns for m in t["messages"] if m.get("role") == "tool")
        self.assertEqual(tool["_metadata"], {"timestamp": 5})
        self.assertEqual(turns[1]["messages"][0]["tool_calls"][0]["response"], "Showing p.png")
        self.assertEqual(history, stored)


class ImageTool:
    """a stand-in module with a tool that shows an image, as coder_view_image does"""
    disabled_tools = []

    def result(self, data, success=True, images=None):
        return module_mod.Module.result(self, data, success, images)

    async def view_image(self, path):
        return self.result(f"Showing {path}", images=[{"name": path, "url": BLUE}])


class AgenticLoopTest(unittest.IsolatedAsyncioTestCase):
    """the whole round: the AI calls the tool, the next request shows it the image"""

    async def test_the_next_request_has_the_image_and_the_users_own(self):
        api = FakeAPI([{"content": "It's blue, and your photo is red."}])
        channel = FakeChannel(
            [_user_with_image("is my photo the same colour as photo.png?")], api=api,
            modules={"coder": ImageTool()},
            catalog={"coder_view_image": {"module": "coder", "method": "view_image"}})
        manager = toolcalls_mod.ToolcallManager(channel)
        call = {"role": "assistant", "content": "",
                "tool_calls": [_call("v1", "coder_view_image", {"path": "photo.png"})]}

        tokens = [t async for t in manager.process(call)]

        # what the browser streamed is the text result, never the image data
        tool_tokens = [t for t in tokens if t.get("type") == "tool"]
        self.assertEqual([json.loads(t["content"]) for t in tool_tokens],
                         [{"status": "success", "content": "Showing photo.png"}])
        # stored: the tool message keeps the image on its metadata, text without it
        stored = channel.context.chat.messages.data
        self.assertEqual([m["role"] for m in stored], ["user", "assistant", "tool"])
        self.assertEqual(stored[2]["_metadata"], {"images": [{"name": "photo.png", "url": BLUE}]})
        self.assertNotIn("QkxVRQ", stored[2]["content"])
        # the AI was sent both: the user's photo and the tool's, after the tool result
        request = api.requests[0]
        users = [m for m in request if m["role"] == "user"]
        self.assertEqual([_images_in(m) for m in users], [[RED], [BLUE]])
        self.assertEqual(request[-1]["role"], "user")
        # the reply goes back to the channel, which stores it
        final = [t for t in tokens if t.get("type") == "final"]
        self.assertEqual(final[0]["content"]["content"], "It's blue, and your photo is red.")


if __name__ == "__main__":
    unittest.main(verbosity=2)
