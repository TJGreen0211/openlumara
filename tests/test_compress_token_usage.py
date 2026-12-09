"""
Self-contained regression test for /compress token accounting.

/compress rewrites the history behind a cutoff, but the token_threshold module
reads the cached chat.token_usage when building the end prompt. If compression
leaves the old, over-limit value in place, the next message is warned to
compress again. The stale value also gets injected into the summarization
prompt itself.

Run:  venv\\Scripts\\python tests\\test_compress_token_usage.py
"""
import importlib.util
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
COMMANDS_PATH = os.path.join(ROOT, "core", "commands.py")

_core_mod = types.ModuleType("core")
_core_mod.api = types.SimpleNamespace(APIError=type("APIError", (Exception,), {}))
_core_mod.module = types.SimpleNamespace(command_is_temporary=lambda name: False)
_core_mod.config = types.SimpleNamespace(get=lambda *args, **kwargs: {})
sys.modules.setdefault("core", _core_mod)

_spec = importlib.util.spec_from_file_location("ol_commands_under_test", COMMANDS_PATH)
commands_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(commands_mod)


class FakeMessages:
    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.added = []

    async def add(self, message):
        self.added.append(dict(message))


class FakeChat:
    def __init__(self):
        # an over-limit chat, as it would be just before /compress
        self.data = [{"id": "chat-1", "token_usage": 15000}]
        self.messages = FakeMessages("chat-1")
        self.set_calls = []

    def get(self, key, default=None):
        return self.data[0].get(key, default)

    async def set(self, key, value, index=None):
        self.set_calls.append((key, value, index))
        self.data[0][key] = value

    def _find_index(self, chat_id):
        return 0 if chat_id == "chat-1" else None


class FakeContext:
    def __init__(self):
        self.chat = FakeChat()
        self.SUMMARIZATION_CUTOFF = {"_metadata": {"signal": "SUMMARIZATION_CUTOFF"}}
        self.warning_in_summary_prompt = False
        self.token_count_calls = []

    async def get(self):
        # mirrors token_threshold: a stale high count injects the warning
        if self.chat.get("token_usage", 0) >= 12000:
            self.warning_in_summary_prompt = True
        return [{"role": "user", "content": "old chat"}]

    async def get_total_tokens(self):
        self.token_count_calls.append(self.chat.get("token_usage", 0))
        return 900


class FakeAPI:
    async def send(self, messages, use_tools=False, use_thinking=False):
        self.messages = messages
        return {"content": "compressed summary"}


class FakeChannel:
    def __init__(self):
        self.context = FakeContext()
        self.manager = types.SimpleNamespace(API=FakeAPI())
        self.pushes = []

    async def push(self, message):
        self.pushes.append(message)


class TestCompressTokenUsage(unittest.IsolatedAsyncioTestCase):
    async def test_compress_resets_stale_count_and_recounts(self):
        channel = FakeChannel()
        context = channel.context
        commands = commands_mod.Commands(channel)

        result = await commands.cmd_compress([])

        self.assertEqual(result, "chat compressed")
        # the warning must not be part of the summarization prompt
        self.assertFalse(context.warning_in_summary_prompt)
        # the recount happens after the reset, not against the stale value
        self.assertEqual(context.token_count_calls, [0])
        self.assertEqual(context.chat.get("token_usage"), 900)
        indexes = [index for key, _value, index in context.chat.set_calls if key == "token_usage"]
        self.assertEqual(indexes, [0, 0])
        # the cutoff and summary are still persisted in the command's chat
        self.assertEqual(context.chat.messages.added[0], context.SUMMARIZATION_CUTOFF)
        self.assertEqual(context.chat.messages.added[1],
                         {"role": "assistant", "content": "compressed summary"})


if __name__ == "__main__":
    unittest.main()
