"""
Self-contained regression tests for context compression (core/context.py
Context.compress, ported from upstream) and its callers.

- compress() recounts chat.token_usage once the summary is in, so the next message
  is not warned to compress again. a failed compression changes nothing (the
  measurement and the system prompt snapshot stay), and isn't tried again
  automatically in the same turn.
- the summary request leaves room for its prompt and its reply.
- it writes the cutoff and the summary into the run's own chat, merges a
  previous summary and quotes the user's active request.
- is_over_threshold() measures the untrimmed context against the setting.
- get() never trims the pinned summary away.
- Messages.add() compresses before a user message lands; /compress uses the
  same compress().

Run:  venv\\Scripts\\python tests\\test_compress_token_usage.py
"""
import asyncio
import json
import contextvars
import importlib.util
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

CONFIG = {
    "api": {"max_context": 1000},
    "model": {
        "automatically_compress_context": True,
        "context_compression_threshold": 0.7,
        "keep_reasoning_in_context": True,
        "only_preserve_reasoning_for_current_agentic_loop": False,
    },
    "core": {"cmd_prefix": "/"},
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
_core_mod.detail_error = lambda e: str(e)
_core_mod.api = types.SimpleNamespace(APIError=type("APIError", (Exception,), {}))
_core_mod.module = types.SimpleNamespace(command_is_temporary=lambda name: False)
_core_mod.config = types.SimpleNamespace(get=_config_get)
_core_mod.current_execution = contextvars.ContextVar("current_execution", default=None)
sys.modules["core"] = _core_mod


def _load(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *rel_path.split("/")))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ctx_mod = _load("ol_context_under_test", "core/context.py")
commands_mod = _load("ol_commands_under_test", "core/commands.py")
messages_mod = _load("ol_messages_under_test", "core/messages.py")
_core_mod.context = ctx_mod

CUTOFF = {"_metadata": {"signal": "SUMMARIZATION_CUTOFF"}}


class FakeHistory:
    def __init__(self, chat_id, messages=None):
        self.chat_id = chat_id
        self.data = list(messages or [])

    async def get(self):
        return self.data

    async def add(self, message, **kwargs):
        self.data.append(dict(message))
        return True


class FakeChat:
    def __init__(self, history, system_prompt=None):
        self.data = [{"id": "chat-1", "token_usage": 15000, "title": "t"}]
        self.messages = history
        self.set_calls = []
        self.system_prompt = system_prompt
        self.forgotten = []

    async def get_system_prompt(self, new_turn=False):
        return await self.system_prompt()

    def forget_system_prompt(self, chat_id):
        self.forgotten.append(chat_id)

    def get(self, key=None, default=None, index=None):
        return self.data[0].get(key, default)

    async def set(self, key, value, index=None):
        self.set_calls.append((key, value, index))
        self.data[0][key] = value
        return True

    def set_token_usage(self, tokens, mark=0, index=None, through=0, trim=0):
        self.set_calls.append(("token_usage", tokens, index))
        self.set_calls.append(("token_usage_mark", mark, index))
        self.data[0]["token_usage"] = tokens
        self.data[0]["token_usage_mark"] = mark
        self.data[0]["token_usage_through"] = through
        self.data[0]["token_usage_trim"] = trim

    def set_shorten_through(self, value, index=None):
        self.data[0]["shorten_through"] = value

    def set_trim_from(self, value, index=None, check=None):
        self.set_calls.append(("trim_from", value, index))
        if value:
            self.data[0]["trim_from"], self.data[0]["trim_check"] = value, check
        else:
            self.data[0].pop("trim_from", None)
            self.data[0].pop("trim_check", None)

    def _find_index(self, chat_id):
        return 0 if chat_id == "chat-1" else None


class FakeAPI:
    def __init__(self, reply=None):
        self.connected = True
        self.supports_developer_role = False
        self.reply = reply if reply is not None else {"content": "compressed summary"}
        self.requests = []
        self.gate = None

    async def connect(self):
        return True

    def _cancelled(self, cancel_token):
        return cancel_token is not None and cancel_token.is_set()

    async def send(self, messages, use_tools=True, cancel_token=None, **kwargs):
        self.requests.append({"messages": messages, "use_tools": use_tools, "kwargs": kwargs})
        if self.gate is not None:
            await self.gate.wait()
        return self.reply


class FakeChannel:
    def __init__(self, history, api=None, end_prompt=None):
        self.api = api or FakeAPI()
        self.end_prompt = end_prompt
        self.pushes = []
        self.logs = []
        self.manager = types.SimpleNamespace(
            API=self.api, tools=[], modules={},
            get_system_prompt=self._system_prompt, get_end_prompt=self._end_prompt,
        )
        context = object.__new__(ctx_mod.Context)
        context.channel = self
        context.model_name = None
        context.using_api_token_data = False
        context.token_encoding = None
        context._compressing = set()
        context._compress_failed = {}
        context._cancel_token = None
        context.chat = FakeChat(history, self._system_prompt)
        self.context = context

    async def _system_prompt(self):
        return "system prompt"

    async def _end_prompt(self, prevent_recursion=False):
        return self.end_prompt(self.context) if self.end_prompt else ""

    def _extract_content(self, message):
        return message.get("content")

    def log(self, category, message):
        self.logs.append((category, message))

    def log_error(self, message, e):
        self.logs.append(("error", f"{message}: {e}"))

    async def push(self, message):
        self.pushes.append(message)


def _chat(messages=None):
    return FakeChannel(FakeHistory("chat-1", messages or [
        {"role": "user", "content": "find the flight to Lisbon"},
        {"role": "assistant", "content": "found TP1234"},
    ]))


def _summary_prompt(api):
    return api.requests[-1]["messages"][-1]["content"]


class TestCompress(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        CONFIG["api"]["max_context"] = 1000
        CONFIG["model"]["automatically_compress_context"] = True
        CONFIG["model"]["context_compression_threshold"] = 0.7

    async def test_recounts_after_the_summary(self):
        seen_in_end_prompt = []

        def end_prompt(context):
            # mirrors token_threshold: the stale high count would inject the warning
            seen_in_end_prompt.append(context.chat.get("token_usage", 0))
            return "WARNING" if context.chat.get("token_usage", 0) >= 12000 else ""

        channel = FakeChannel(_chat().context.chat.messages, end_prompt=end_prompt)
        chat = channel.context.chat

        summary = await channel.context.compress()

        self.assertEqual(summary, {"role": "assistant", "content": "compressed summary"})
        # the summary request has no end prompt, so never the warning
        self.assertNotIn("WARNING", str(channel.api.requests[0]["messages"]))
        self.assertFalse(channel.api.requests[0]["use_tools"])
        # fork: kept until the summary is in (a failed try keeps the measurement), then
        # recounted against the compressed context
        token_sets = [(value, index) for key, value, index in chat.set_calls if key == "token_usage"]
        self.assertEqual(len(token_sets), 1)
        self.assertEqual(token_sets[0][1], 0)
        self.assertGreater(token_sets[0][0], 0)
        self.assertLess(token_sets[0][0], 12000)
        # the cutoff and summary are persisted in the run's chat
        self.assertEqual(chat.messages.data[-2], CUTOFF)
        self.assertEqual(chat.messages.data[-1], {"role": "assistant", "content": "compressed summary"})
        # upstream 1b30248b: the chat's frozen system prompt is built anew
        self.assertEqual(chat.forgotten, [chat.messages.chat_id])

    async def test_the_recount_is_of_the_compressed_context(self):
        # never through the old measurement: that would store about the old size again
        channel = _chat()
        await channel.context.record_api_usage(5000)
        await channel.context.compress()
        stored = channel.context.chat.data[0]["token_usage"]
        self.assertGreater(stored, 0)
        self.assertLess(stored, 1000)
        self.assertEqual(channel.context.chat.data[0]["token_usage_mark"], 0)

    async def test_prompt_quotes_active_request_and_merges_previous_summary(self):
        channel = _chat([
            {"role": "user", "content": "old"},
            dict(CUTOFF),
            {"role": "assistant", "content": "FACTS: booking ref ABC123"},
            {"role": "user", "content": "now book the hotel"},
            {"role": "user", "content": "/status", "_metadata": {"is_cmd": True}},
        ])

        await channel.context.compress()

        prompt = _summary_prompt(channel.api)
        self.assertIn("handoff summary", prompt)
        self.assertIn("PREVIOUS HANDOFF SUMMARY", prompt)
        self.assertIn("booking ref ABC123", prompt)
        # the newest real request, not the command
        self.assertIn('ACTIVE USER REQUEST:" followed by this message quoted verbatim', prompt)
        self.assertIn('"""\nnow book the hotel\n"""', prompt)
        # the previous summary reaches the model as the pinned user message
        sent = channel.api.requests[0]["messages"]
        self.assertEqual(sent[1], {"role": "user", "content": "FACTS: booking ref ABC123"})

    async def test_answered_request_is_not_quoted_as_active(self):
        # between turns (or /compress) the newest request already has its reply
        channel = _chat([
            {"role": "user", "content": "write a packing list"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
            {"role": "tool", "content": "{}"},
            {"role": "assistant", "content": "here is the packing list"},
            {"role": "user", "content": "/compress", "_metadata": {"is_cmd": True}},
        ])
        await channel.context.compress()
        self.assertNotIn("ACTIVE USER REQUEST", _summary_prompt(channel.api))

    async def test_request_mid_tool_loop_is_active(self):
        channel = _chat([
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "search the web for flights"},
            {"role": "assistant", "content": "Searching.", "tool_calls": [{"id": "1"}]},
            {"role": "tool", "content": "{}"},
        ])
        await channel.context.compress()
        self.assertIn('"""\nsearch the web for flights\n"""', _summary_prompt(channel.api))

    async def test_falls_back_to_reasoning(self):
        channel = _chat()
        channel.api.reply = {"content": "", "reasoning_content": "STATE: thinking summary"}

        summary = await channel.context.compress()

        self.assertEqual(summary["content"], "STATE: thinking summary")
        self.assertNotIn("reasoning_content", summary)
        self.assertEqual(channel.context.chat.messages.data[-1]["content"], "STATE: thinking summary")

    async def test_blank_or_error_reply_changes_nothing(self):
        for reply in ({"content": "  "}, _core_mod.api.APIError("boom")):
            channel = _chat()
            before = list(channel.context.chat.messages.data)
            channel.api.reply = reply

            self.assertFalse(await channel.context.compress())
            self.assertEqual(channel.context.chat.messages.data, before)
            self.assertFalse(channel.context._compressing)

    async def test_same_chat_is_not_compressed_twice_at_once(self):
        channel = _chat()
        channel.api.gate = asyncio.Event()

        first = asyncio.create_task(channel.context.compress())
        await asyncio.sleep(0)
        self.assertFalse(await channel.context.compress())
        channel.api.gate.set()
        self.assertTrue(await first)
        self.assertEqual(len(channel.api.requests), 1)
        self.assertEqual(sum(1 for m in channel.context.chat.messages.data if m == CUTOFF), 1)


class TestThresholdAndPinning(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        CONFIG["api"]["max_context"] = 1000
        CONFIG["model"]["automatically_compress_context"] = True
        CONFIG["model"]["context_compression_threshold"] = 0.7

    def _long_chat(self, turns=40, summary=None):
        messages = []
        if summary:
            messages += [dict(CUTOFF), {"role": "assistant", "content": summary}]
        for i in range(turns):
            messages.append({"role": "user", "content": f"question {i} " + "x" * 80})
            messages.append({"role": "assistant", "content": f"answer {i} " + "y" * 80})
        return _chat(messages)

    async def test_threshold(self):
        channel = _chat()
        self.assertFalse(await channel.context.is_over_threshold())

        channel = self._long_chat()
        self.assertTrue(await channel.context.is_over_threshold())

        CONFIG["model"]["automatically_compress_context"] = False
        self.assertFalse(await channel.context.is_over_threshold())

    async def test_threshold_measures_the_untrimmed_context(self):
        # trimmed, the context never passes 95%; untrimmed it is far over
        CONFIG["model"]["context_compression_threshold"] = 0.99
        channel = self._long_chat()
        self.assertTrue(await channel.context.is_over_threshold())

    async def test_trimming_keeps_the_pinned_summary(self):
        channel = self._long_chat(summary="STATE: pinned handoff")

        context = await channel.context.get()

        self.assertEqual(context[0]["role"], "system")
        self.assertEqual(context[1], {"role": "user", "content": "STATE: pinned handoff"})
        # older turns were trimmed, the newest one survived
        contents = [m.get("content") for m in context]
        self.assertNotIn("question 0 " + "x" * 80, contents)
        self.assertIn("answer 39 " + "y" * 80, contents)
        self.assertLessEqual(await channel.context.count_tokens(context), 1000)

    async def test_no_cap_on_the_number_of_messages(self):
        # fork: api.max_messages is retired. it counted tool calls and results, and its
        # cut slid on every request, so the server processed a long chat again at every
        # tool call. a stale value left in a config changes nothing
        CONFIG["api"]["max_context"] = 1000000
        CONFIG["api"]["max_messages"] = 3
        history = []
        for t in range(30):  # 300 messages, far under the token limit
            history.append({"role": "user", "content": f"question {t}"})
            for c in range(4):
                call_id = f"call-{t}-{c}"
                history.append({"role": "assistant", "content": "", "tool_calls": [
                    {"id": call_id, "type": "function", "function": {"name": "web_search_text", "arguments": "{}"}}]})
                history.append({"role": "tool", "tool_call_id": call_id, "content": f"result {t}.{c}"})
            history.append({"role": "assistant", "content": f"answer {t}"})
        try:
            channel = _chat(list(history))
            sent = []
            for n in range(250, len(history) + 1):
                channel.context.chat.messages.data = history[:n]
                sent.append(await channel.context.get(system_prompt=False, end_prompt=False))
        finally:
            CONFIG["api"].pop("max_messages")
            CONFIG["api"]["max_context"] = 1000
        self.assertEqual(len(sent[-1]), len(history))
        self.assertEqual(sent[-1][0]["content"], "question 0")
        # each request is the one before plus what was added, so the server reuses its cache
        for before, after in zip(sent, sent[1:]):
            self.assertEqual(after[:len(before)], before)


def _tool_turns(turns, calls=3, result_chars=400, start=0):
    """turns of a user question, tool calls with their results, and an answer"""
    messages = []
    for t in range(start, start + turns):
        messages.append({"role": "user", "content": f"question {t}"})
        for c in range(calls):
            call_id = f"call-{t}-{c}"
            messages.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": "web_search_text", "arguments": "{}"}}]})
            messages.append({"role": "tool", "tool_call_id": call_id,
                             "content": f"result {t}.{c} " + "r" * result_chars})
        messages.append({"role": "assistant", "content": f"answer {t}"})
    return messages


def _moves(sent):
    """requests that aren't the one before plus what was added: the server's cache is lost"""
    return sum(1 for before, after in zip(sent, sent[1:]) if after[:len(before)] != before)


class TestTrimMark(unittest.IsolatedAsyncioTestCase):
    """fork: past 95% of the context the oldest messages are dropped down to 75% at once,
    from a turn's start, and that start is kept (trim_from), so it holds for many
    requests. dropping the fewest that fit moved it at every tool call, and the server
    processed the whole chat again each time"""

    def setUp(self):
        CONFIG["api"]["max_context"] = 3000
        CONFIG["model"]["automatically_compress_context"] = False

    def tearDown(self):
        CONFIG["api"]["max_context"] = 1000
        CONFIG["model"]["automatically_compress_context"] = True

    async def _grow(self, history, first=1, channel=None):
        """what each request is sent while the history grows one message at a time"""
        channel = channel or _chat(list(history))
        sent = []
        for n in range(first, len(history) + 1):
            channel.context.chat.messages.data = history[:n]
            sent.append(await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move"))
        return channel, sent

    async def test_the_start_holds_until_the_context_is_full_again(self):
        history = _tool_turns(12)  # about three times the context
        channel, sent = await self._grow(history)
        context = channel.context

        trims = [n for n, (a, b) in enumerate(zip(sent, sent[1:])) if b[:len(a)] != a]
        self.assertGreater(len(trims), 0)
        self.assertLessEqual(len(trims), 8)  # the fewest that fit moved it ~100 times
        for request in sent:
            self.assertLessEqual(await context.count_tokens(request), 3000 * 0.95)
        # it opens on a question, and the mark is that question's place in the history
        self.assertTrue(sent[-1][0]["content"].startswith("question"))
        mark = channel.context.chat.data[0]["trim_from"]
        self.assertEqual(history[mark]["content"], sent[-1][0]["content"])
        # a cut leaves room: right after one, the context is at most 75%
        for n in trims:
            self.assertLessEqual(await context.count_tokens(sent[n + 1][:-1]), 3000 * 0.75)

    async def test_without_a_trim_nothing_changes(self):
        history = _tool_turns(2)
        channel, sent = await self._grow(history)
        self.assertEqual(_moves(sent), 0)
        self.assertNotIn("trim_from", channel.context.chat.data[0])
        self.assertEqual(len(sent[-1]), len(history))

    async def test_the_pinned_summary_stays_in_front(self):
        history = [dict(CUTOFF), {"role": "assistant", "content": "STATE: pinned"}] + _tool_turns(12)
        channel, sent = await self._grow(history, first=3)
        self.assertLessEqual(_moves(sent), 8)
        last = sent[-1]
        self.assertEqual(last[0], {"role": "user", "content": "STATE: pinned"})
        self.assertEqual(last[1], {"role": "assistant", "content": " "})
        self.assertTrue(last[2]["content"].startswith("question"))
        self.assertNotIn("question 0", [m.get("content") for m in last])

    async def test_a_long_turn_is_kept_when_it_fits(self):
        # 75% falls inside a long turn: the next start would leave only the new question,
        # so the turn's own start is used, since it fits under 95%
        history = (_tool_turns(1, calls=2) + _tool_turns(1, calls=16, start=1)
                   + [{"role": "user", "content": "question 2"}])
        channel = _chat(list(history))
        sent = await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        self.assertEqual(sent[0]["content"], "question 1")
        self.assertLessEqual(await channel.context.count_tokens(sent), 3000 * 0.95)
        self.assertEqual(history[channel.context.chat.data[0]["trim_from"]]["content"], "question 1")

    async def test_one_turn_too_big_for_the_context_still_fits(self):
        # nothing can hold still then: the fewest that fit are dropped, as before
        history = _tool_turns(1, calls=40)
        channel, sent = await self._grow(history)
        for request in sent:
            self.assertLessEqual(await channel.context.count_tokens(request), 3000 * 0.95)
        self.assertNotIn("trim_from", channel.context.chat.data[0])
        self.assertNotEqual(sent[-1][0].get("role"), "tool")

    async def test_the_summary_request_and_status_never_move_the_mark(self):
        history = _tool_turns(12)
        channel = _chat(list(history))
        await channel.context.get(system_prompt=False, end_prompt=False, history_end=len(history) - 5,
                                  trim_mark="off")
        await channel.context.get_size()
        await channel.context.get(system_prompt=False, end_prompt=False)  # /history, /context
        self.assertNotIn("trim_from", channel.context.chat.data[0])
        await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        self.assertIn("trim_from", channel.context.chat.data[0])

    async def test_a_mark_past_the_history_is_dropped(self):
        history = _tool_turns(2)
        channel = _chat(list(history))
        channel.context.chat.data[0]["trim_from"] = 500  # messages were deleted since
        context = await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        self.assertEqual(len(context), len(history))
        self.assertNotIn("trim_from", channel.context.chat.data[0])

    async def test_compressing_drops_the_mark(self):
        channel = _chat(_tool_turns(12))
        await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        self.assertIn("trim_from", channel.context.chat.data[0])
        await channel.context.compress()
        self.assertNotIn("trim_from", channel.context.chat.data[0])

    async def test_the_summary_request_ignores_the_mark(self):
        # it summarizes what the AI stopped seeing too, as far as it fits. with no kept
        # turns it covers the whole history (history_end None), like a turn's request
        CONFIG["core"]["context_compression_keep_turns"] = 0
        try:
            history = _tool_turns(12)
            channel = _chat(list(history))
            sent = await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
            mark = channel.context.chat.data[0]["trim_from"]
            self.assertEqual(sent[0]["content"], history[mark]["content"])
            # a bigger context, so the summary request has room for more than the 75% the
            # mark left (it leaves room for its prompt and reply)
            CONFIG["api"]["max_context"] = 6000
            await channel.context.compress()
        finally:
            CONFIG["core"].pop("context_compression_keep_turns", None)
        summarized = [m["content"] for m in channel.api.requests[0]["messages"]
                      if str(m.get("content")).startswith("question")]
        self.assertLess(history.index({"role": "user", "content": summarized[0]}), mark)

    async def test_a_trim_doesnt_hold_compression_off(self):
        # compression failed once (or was switched on later): the trim brought what's sent
        # down to 75%, under the threshold, but the chat is still over it
        channel = _chat(_tool_turns(12))
        context = channel.context
        await context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        self.assertIn("trim_from", context.chat.data[0])
        threshold = CONFIG["model"].get("context_compression_threshold")
        CONFIG["model"]["automatically_compress_context"] = True
        CONFIG["model"]["context_compression_threshold"] = 0.9
        try:
            await context.record_api_usage(int(3000 * 0.75))
            self.assertTrue(await context.is_over_threshold())
            # the same measurement of a chat that wasn't trimmed: under the threshold
            untrimmed = _chat(_tool_turns(2))
            await untrimmed.context.record_api_usage(int(3000 * 0.75))
            self.assertFalse(await untrimmed.context.is_over_threshold())
        finally:
            CONFIG["model"]["context_compression_threshold"] = threshold

    async def test_the_size_includes_what_the_trim_left_out(self):
        # the context ring and the token_threshold warning: a chat that outgrew its context
        # reads as full, not as the 75% a trim brought what's sent down to
        history = _tool_turns(12)
        channel = _chat(list(history))
        context = channel.context
        sent = await context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        mark = context.chat.data[0]["trim_from"]
        await context.record_api_usage(await context.count_tokens(sent))
        left_out = await context.count_tokens(history[:mark])
        self.assertEqual(await context.measured_tokens(), await context.count_tokens(sent) + left_out)
        self.assertGreater(await context.get_total_tokens(), 3000)

    async def test_a_mark_moved_since_the_measurement_counts_nothing_twice(self):
        # measured with no mark: then a request trims. until the next measurement the size
        # is the measurement plus what was added, never plus what the new mark leaves out
        history = _tool_turns(12)
        channel = _chat(list(history))
        context = channel.context
        await context.record_api_usage(2900)
        await context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        self.assertIn("trim_from", context.chat.data[0])
        self.assertEqual(await context.measured_tokens(), 2900)

    async def test_fingerprints_only_when_a_mark_is_checked_or_set(self):
        # every request would otherwise serialize every user message, images included
        calls = []
        check = ctx_mod.Context._message_check
        ctx_mod.Context._message_check = staticmethod(lambda m: calls.append(m) or check(m))
        try:
            channel = _chat(_tool_turns(2))
            await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
            self.assertEqual(calls, [])
            channel = _chat(_tool_turns(12))
            await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
            await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
            self.assertLessEqual(len(calls), 3)  # set once, then checked at each request
        finally:
            ctx_mod.Context._message_check = staticmethod(check)

    def test_a_fingerprint_reads_text_not_image_data(self):
        def message(text, data):
            return {"role": "user", "content": [{"type": "text", "text": text},
                                                {"type": "image_url", "image_url": {"url": data}}]}
        check = ctx_mod.Context._message_check
        self.assertEqual(check(message("look", "data:image/png;base64,AAAA")),
                         check(message("look", "data:image/png;base64,BBBB")))
        self.assertNotEqual(check(message("look", "x")), check(message("see", "x")))

    async def test_the_left_out_estimate_is_kept_until_it_changes(self):
        history = _tool_turns(12)
        channel = _chat(list(history))
        context = channel.context
        sent = await context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        await context.record_api_usage(await context.count_tokens(sent))
        first = await context.measured_tokens()
        counted = []
        count = context.count_tokens

        async def counting(data):
            counted.append(data)
            return await count(data)
        context.count_tokens = counting
        self.assertEqual(await context.measured_tokens(), first)
        self.assertEqual(counted, [])  # nothing was serialized again
        # a message before the mark changed: estimated again
        context.chat.messages.data[2]["content"] += " and more " * 50
        self.assertGreater(await context.measured_tokens(), first)
        self.assertNotEqual(counted, [])

    async def test_reading_the_context_never_drops_the_mark(self):
        # /history leaves the system prompt out: it could read as fitting and drop it
        history = _tool_turns(12)
        channel = _chat(list(history))
        await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        mark = dict(channel.context.chat.data[0])
        CONFIG["api"]["max_context"] = 100000
        await channel.context.get(system_prompt=False)
        await channel.context.get_size()
        self.assertEqual(channel.context.chat.data[0]["trim_from"], mark["trim_from"])

    async def test_the_same_words_later_are_another_message(self):
        # after a /clear or a delete the same text ("continue") can land at the mark's
        # place: when it was sent tells them apart
        def stamped(messages, day):
            for n, message in enumerate(messages):
                message["_metadata"] = {"timestamp": f"2026-12-{day:02d}T00:00:{n % 60:02d}"}
            return messages
        history = stamped(_tool_turns(12), 1)
        channel = _chat(list(history))
        await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        mark = channel.context.chat.data[0]["trim_from"]
        again = stamped(_tool_turns(12), 2)
        self.assertEqual(again[mark]["content"], history[mark]["content"])
        channel.context.chat.messages.data = list(again)
        channel.context.chat.set_calls.clear()
        await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        self.assertIn(("trim_from", 0, 0), channel.context.chat.set_calls)

    async def test_the_mark_is_dropped_once_the_history_fits_again(self):
        history = _tool_turns(12)
        channel = _chat(list(history))
        await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        self.assertIn("trim_from", channel.context.chat.data[0])
        CONFIG["api"]["max_context"] = 100000  # the admin gave the model a bigger context
        sent = await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        self.assertEqual(len(sent), len(history))
        self.assertNotIn("trim_from", channel.context.chat.data[0])
        self.assertNotIn("trim_check", channel.context.chat.data[0])

    async def test_a_mark_whose_message_changed_is_never_used(self):
        # a /clear or a delete before the mark puts other messages at its place
        channel = _chat(_tool_turns(12))
        await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        mark = channel.context.chat.data[0]["trim_from"]
        other = _tool_turns(12, start=100)
        channel.context.chat.messages.data = list(other)
        channel.context.chat.set_calls.clear()
        sent = await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        self.assertIn(("trim_from", 0, 0), channel.context.chat.set_calls)
        entry = channel.context.chat.data[0]
        self.assertTrue(sent[0]["content"].startswith("question 1"))
        self.assertEqual(other[entry["trim_from"]]["content"], sent[0]["content"])
        self.assertEqual(entry["trim_check"], ctx_mod.Context._message_check(other[entry["trim_from"]]))
        # the message at the old place is still a question: only its check tells them apart
        self.assertTrue(other[mark]["content"].startswith("question"))

    async def test_the_mark_holds_while_its_message_is_unchanged(self):
        history = _tool_turns(12)
        channel = _chat(list(history))
        first = await channel.context.get(system_prompt=False, end_prompt=False, trim_mark="move")
        mark = dict(channel.context.chat.data[0])
        again = _chat(list(history))
        again.context.chat.data[0].update(trim_from=mark["trim_from"], trim_check=mark["trim_check"])
        self.assertEqual(await again.context.get(system_prompt=False, end_prompt=False, trim_mark="move"), first)
        self.assertNotIn(("trim_from", 0, 0), again.context.chat.set_calls)

    async def test_an_approval_follow_up_is_never_a_cut(self):
        # it carries on the loop that asked: opening on it would cut that loop's call off
        history = _tool_turns(12)
        for n, message in enumerate(m for m in history if m["role"] == "user"):
            if n and n % 2 == 0:  # where the cuts land: equal turns cut every second one
                message["content"] = "followup " + message["content"]
                message["_metadata"] = {"approval_followup": True}
        channel, sent = await self._grow(history)
        self.assertGreater(_moves(sent), 0)
        for request in sent:
            self.assertFalse(request[0]["content"].startswith("followup"))


class TestApiMeasurement(unittest.IsolatedAsyncioTestCase):
    """the context ring and the threshold read the same number: the API's prompt count
    for the messages it was measured over, plus an estimate of the ones added since"""

    def setUp(self):
        CONFIG["api"]["max_context"] = 1000
        CONFIG["model"]["automatically_compress_context"] = True
        CONFIG["model"]["context_compression_threshold"] = 0.7

    async def test_measurement_plus_what_was_added_since(self):
        channel = _chat()
        context = channel.context
        await context.record_api_usage(500)
        self.assertEqual(context.chat.data[0]["token_usage"], 500)
        self.assertEqual(context.chat.data[0]["token_usage_mark"], 2)
        self.assertEqual(await context.get_total_tokens(), 500)

        reply = {"role": "assistant", "content": "z" * 400, "_metadata": {"timestamp": "x" * 200}}
        await context.chat.messages.add(reply)
        added = await context.count_tokens([{"role": "assistant", "content": "z" * 400}])
        self.assertEqual(await context.get_total_tokens(), 500 + added)

    async def test_threshold_reads_the_measurement(self):
        # the estimate of this short chat is far under 70%, the API's count is over it
        channel = _chat()
        self.assertFalse(await channel.context.is_over_threshold())
        await channel.context.record_api_usage(750)
        self.assertTrue(await channel.context.is_over_threshold())
        await channel.context.record_api_usage(100)
        self.assertFalse(await channel.context.is_over_threshold())

    async def test_estimates_without_a_usable_measurement(self):
        channel = _chat()
        context = channel.context
        estimate = await context.get_total_tokens()

        # no mark: an estimate stored by new() or compress(), never a base
        context.chat.data[0]["token_usage"] = 900
        self.assertEqual(await context.get_total_tokens(), estimate)

        # messages deleted since the measurement
        await context.record_api_usage(900)
        context.chat.messages.data.pop()
        self.assertIsNone(await context.measured_tokens())
        self.assertLess(await context.get_total_tokens(), estimate)

        # nothing to record a zero against
        await context.record_api_usage(0)
        self.assertEqual(context.chat.data[0]["token_usage"], 900)

    async def test_compressing_drops_the_measurement(self):
        channel = _chat()
        await channel.context.record_api_usage(900)
        await channel.context.compress()
        self.assertEqual(channel.context.chat.data[0]["token_usage_mark"], 0)
        self.assertIsNone(await channel.context.measured_tokens())

    async def test_another_chats_size(self):
        channel = _chat()
        messages = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b" * 40}]
        size = await channel.context.measured_tokens({"token_usage": 300, "token_usage_mark": 1}, messages)
        self.assertEqual(size, 300 + await channel.context.count_tokens([messages[1]]))
        self.assertIsNone(await channel.context.measured_tokens({"token_usage": 300}, messages))


def _turns(count, size=20):
    messages = []
    for i in range(count):
        messages.append({"role": "user", "content": f"question {i} " + "x" * size})
        messages.append({"role": "assistant", "content": f"answer {i} " + "y" * size})
    return messages


class TestKeptTurns(unittest.IsolatedAsyncioTestCase):
    """fork: compress() keeps the newest turns word for word after the summary"""

    def setUp(self):
        CONFIG["api"]["max_context"] = 1000
        CONFIG["core"]["context_compression_keep_turns"] = 2

    def tearDown(self):
        CONFIG["core"].pop("context_compression_keep_turns", None)

    def _contents(self, context):
        return [m.get("content") for m in context if m.get("content") != " "]

    async def test_newest_turns_stay_after_the_summary(self):
        channel = _chat(_turns(4))
        await channel.context.compress()

        history = channel.context.chat.messages.data
        self.assertEqual(history[-2]["_metadata"], {"signal": "SUMMARIZATION_CUTOFF", "keep": 4})
        # the summary request covers only the older turns, and says so
        summarized = str(channel.api.requests[0]["messages"])
        self.assertIn("question 1", summarized)
        self.assertNotIn("question 2", summarized)
        self.assertIn("not shown above", _summary_prompt(channel.api))

        context = await channel.context.get(system_prompt=False, end_prompt=False)
        self.assertEqual(self._contents(context), [
            "compressed summary",
            "question 2 " + "x" * 20, "answer 2 " + "y" * 20,
            "question 3 " + "x" * 20, "answer 3 " + "y" * 20,
        ])

    async def test_the_oldest_turn_is_always_summarized(self):
        channel = _chat(_turns(2))
        await channel.context.compress()
        self.assertEqual(channel.context.chat.messages.data[-2]["_metadata"]["keep"], 2)

        # a single turn since the last cutoff: nothing is kept
        channel = _chat(_turns(1))
        await channel.context.compress()
        self.assertEqual(channel.context.chat.messages.data[-2], CUTOFF)

    async def test_turns_that_do_not_fit_are_summarized(self):
        # a quarter of 2000 tokens is about 2000 characters. (at 1000, the summary request
        # had room for none of the turns: it summarized nothing)
        CONFIG["api"]["max_context"] = 2000
        messages = _turns(3)
        messages[-1]["content"] = "z" * 2400
        channel = _chat(messages)
        await channel.context.compress()
        self.assertEqual(channel.context.chat.messages.data[-2], CUTOFF)

        # the newest fits on its own, the one before doesn't: only the newest is kept
        messages = _turns(3)
        messages[-3]["content"] = "z" * 2400
        channel = _chat(messages)
        await channel.context.compress()
        self.assertEqual(channel.context.chat.messages.data[-2]["_metadata"]["keep"], 2)

        CONFIG["core"]["context_compression_keep_turns"] = 0
        channel = _chat(_turns(4))
        await channel.context.compress()
        self.assertEqual(channel.context.chat.messages.data[-2], CUTOFF)

    async def test_a_kept_request_is_not_quoted(self):
        channel = _chat(_turns(2) + [
            {"role": "user", "content": "search the web for flights"},
            {"role": "assistant", "content": "Searching.", "tool_calls": [{"id": "1"}]},
            {"role": "tool", "tool_call_id": "1", "content": "{}"},
        ])
        await channel.context.compress()
        self.assertNotIn("ACTIVE USER REQUEST", _summary_prompt(channel.api))
        context = await channel.context.get(system_prompt=False, end_prompt=False)
        self.assertEqual(context[-1], {"role": "tool", "tool_call_id": "1", "content": "{}"})

    async def test_kept_turns_never_reach_past_an_earlier_cutoff(self):
        messages = [
            {"role": "user", "content": "very old"},
            dict(CUTOFF),
            {"role": "assistant", "content": "first summary"},
            {"role": "user", "content": "kept question"},
            {"role": "assistant", "content": "kept answer"},
            {"_metadata": {"signal": "SUMMARIZATION_CUTOFF", "keep": 9}},
            {"role": "assistant", "content": "second summary"},
        ]
        self.assertEqual([m.get("content") for m in ctx_mod.apply_cutoff(messages)],
                         ["second summary", "kept question", "kept answer"])

        # compressing again summarizes the kept turns with the rest
        channel = _chat(messages + _turns(1))
        await channel.context.compress()
        self.assertIn("kept question", str(channel.api.requests[0]["messages"]))
        self.assertEqual(channel.context.chat.messages.data[-2], CUTOFF)

    async def test_incoming_message_lands_after_the_kept_turns(self):
        channel = TestThresholdAndPinning._long_chat(self)
        messages = TestCallers._messages(self, channel)

        await messages.add({"role": "user", "content": "next question"})

        self.assertIn('"""\nnext question\n"""', _summary_prompt(channel.api))
        context = await channel.context.get(system_prompt=False, end_prompt=False)
        self.assertEqual(self._contents(context), [
            "compressed summary",
            "question 38 " + "x" * 80, "answer 38 " + "y" * 80,
            "question 39 " + "x" * 80, "answer 39 " + "y" * 80,
            "next question",
        ])


def _tool_turn(call_id, content):
    return [
        {"role": "assistant", "content": "", "tool_calls": [{"id": call_id}]},
        {"role": "tool", "tool_call_id": call_id, "content": content},
    ]


# a shorten_through mark past any history: every result that qualifies is shortened
ALL = 10 ** 6


class TestShortenedToolResults(unittest.IsolatedAsyncioTestCase):
    """fork: long tool results from earlier turns are sent shortened, except the newest 3.
    the newest turn's results are always sent whole. they are shortened in batches
    (the chat's shorten_through mark), so the server's cache isn't broken every turn"""

    def setUp(self):
        CONFIG["api"]["max_context"] = 100000
        CONFIG["core"]["shorten_old_tool_results"] = True

    def tearDown(self):
        CONFIG["core"].pop("shorten_old_tool_results", None)
        CONFIG["api"]["max_context"] = 1000

    def _page_turns(self, turns=5, current=0):
        messages = []
        for t in range(turns):
            messages.append({"role": "user", "content": f"read page {t}"})
            messages += _tool_turn(str(t), f"page {t} " + "p" * 3000)
            messages.append({"role": "assistant", "content": f"read {t}"})
        messages.append({"role": "user", "content": "now the current task"})
        for c in range(current):
            messages += _tool_turn(f"c{c}", f"current {c} " + "q" * 3000)
        return messages

    def _tools(self, messages):
        return [i for i, m in enumerate(messages) if m.get("role") == "tool"]

    def test_which_results_are_shortened(self):
        messages = self._page_turns(turns=5)
        tools = self._tools(messages)
        # the two oldest; the newest 3 stay whole
        self.assertEqual(ctx_mod.shortened_tool_results(messages, ALL), set(tools[:2]))

        # short results are never shortened
        messages[tools[0]]["content"] = "short"
        self.assertEqual(ctx_mod.shortened_tool_results(messages, ALL), {tools[1]})

        # only before the chat's mark
        self.assertEqual(ctx_mod.shortened_tool_results(messages, tools[1]), set())
        self.assertEqual(ctx_mod.shortened_tool_results(messages, tools[1] + 1), {tools[1]})
        self.assertEqual(ctx_mod.shortened_tool_results(messages), set())

        CONFIG["core"]["shorten_old_tool_results"] = False
        self.assertEqual(ctx_mod.shortened_tool_results(messages, ALL), set())

    def test_the_current_turn_keeps_what_it_read(self):
        # however many calls the task makes, its own results stay whole
        messages = self._page_turns(turns=0, current=6)
        self.assertEqual(ctx_mod.shortened_tool_results(messages, ALL), set())

        messages = self._page_turns(turns=4, current=6)
        self.assertEqual(ctx_mod.shortened_tool_results(messages, ALL), {self._tools(messages)[0]})

    def test_results_the_ai_is_not_sent_do_not_count(self):
        # before the last cutoff (not kept): never sent, so never shortened
        messages = self._page_turns(turns=5)[:-1] + [
            dict(CUTOFF), {"role": "assistant", "content": "summary"},
            {"role": "user", "content": "next"},
        ]
        self.assertEqual(ctx_mod.shortened_tool_results(messages, ALL), set())

        # kept turns are sent, so theirs count
        messages[-3] = {"_metadata": {"signal": "SUMMARIZATION_CUTOFF", "keep": 20}}
        self.assertEqual(ctx_mod.shortened_tool_results(messages, ALL), set(self._tools(messages)[:2]))

    async def test_the_ai_is_sent_the_start_and_the_chat_keeps_all(self):
        channel = _chat(self._page_turns(turns=4))
        channel.context.chat.data[0]["shorten_through"] = ALL
        context = await channel.context.get(system_prompt=False, end_prompt=False)
        tools = [m["content"] for m in context if m.get("role") == "tool"]

        self.assertTrue(tools[0].startswith("page 0 " + "p" * 100))
        self.assertIn("older tool result shortened: 2007 more characters not shown", tools[0])
        self.assertLess(len(tools[0]), 1200)
        self.assertEqual(tools[1:], [f"page {i} " + "p" * 3000 for i in (1, 2, 3)])
        self.assertEqual(len(channel.context.chat.messages.data[2]["content"]), 3007)

    async def test_measurement_follows_results_shortened_since(self):
        channel = _chat(self._page_turns(turns=3, current=1))
        channel.context.chat.data[0]["shorten_through"] = ALL
        context = channel.context
        await context.record_api_usage(5000)
        self.assertEqual(await context.measured_tokens(), 5000)

        # the task ends and a new one starts: its result joins the earlier turns, so the
        # oldest falls out of the newest 3
        added = [{"role": "assistant", "content": "done"}, {"role": "user", "content": "next task"}]
        for message in added:
            await context.chat.messages.add(message)
        page = "page 0 " + "p" * 3000
        saved = (len(json.dumps(page)) - len(json.dumps(ctx_mod.shorten_tool_result(page)))) // 4
        self.assertEqual(await context.measured_tokens(), 5000 + await context.count_tokens(added) - saved)

    async def test_measurement_ignores_results_before_the_trim_mark(self):
        # they weren't sent, so shortening them changes nothing the server measured
        channel = _chat(self._page_turns(turns=3, current=1))
        channel.context.chat.data[0]["shorten_through"] = ALL
        context = channel.context
        # measured with "read page 1" as the trim mark: page 0 wasn't sent
        context.chat.set_trim_from(4, check=ctx_mod.Context._message_check(context.chat.messages.data[4]))
        await context.record_api_usage(5000)
        added = [{"role": "assistant", "content": "done"}, {"role": "user", "content": "next task"}]
        for message in added:
            await context.chat.messages.add(message)
        # page 0's turn counts as left out (as it would be sent: its result shortened),
        # never as a result shortened since the measurement
        left_out = [dict(m) for m in context.chat.messages.data[:4]]
        left_out[2]["content"] = ctx_mod.shorten_tool_result(left_out[2]["content"])
        left_out = await context.count_tokens(left_out)
        self.assertEqual(await context.measured_tokens(), 5000 + await context.count_tokens(added) + left_out)

    async def test_measurement_ignores_results_before_a_cutoff(self):
        # three results before the cutoff, then a new task with two calls of its own
        history = self._page_turns(turns=3)[:-1] + [
            dict(CUTOFF), {"role": "assistant", "content": "summary"},
            {"role": "user", "content": "new task"},
        ]
        channel = _chat(history)
        channel.context.chat.data[0]["shorten_through"] = ALL
        context = channel.context
        await context.record_api_usage(4000)

        added = _tool_turn("n1", "new 1 " + "n" * 3000) + _tool_turn("n2", "new 2 " + "n" * 3000) + [
            {"role": "assistant", "content": "done"}, {"role": "user", "content": "next"},
        ]
        for message in added:
            await context.chat.messages.add(message)
        # the old results were never in the measurement: nothing is taken off for them
        self.assertEqual(await context.measured_tokens(), 4000 + await context.count_tokens(added))


class TestShorteningBatches(unittest.IsolatedAsyncioTestCase):
    """fork: older tool results are shortened at a turn's first request, all waiting ones
    at once, once the context is half full and it saves SHORTEN_MIN_CHARS"""

    def setUp(self):
        CONFIG["api"]["max_context"] = 100000
        CONFIG["core"]["shorten_old_tool_results"] = True

    def tearDown(self):
        CONFIG["core"].pop("shorten_old_tool_results", None)
        CONFIG["api"]["max_context"] = 1000

    async def _sent(self, channel, new_turn=True):
        context = await channel.context.get(system_prompt=False, end_prompt=False, new_turn=new_turn)
        return [m["content"] for m in context if m.get("role") == "tool"]

    def _chat(self, turns):
        return _chat(TestShortenedToolResults._page_turns(None, turns=turns))

    async def test_nothing_while_the_context_is_under_half_full(self):
        channel = self._chat(turns=14)  # 11 waiting: ~22,000 characters to save
        await channel.context.record_api_usage(49000)
        self.assertTrue(all(len(t) > 3000 for t in await self._sent(channel)))
        self.assertNotIn("shorten_through", channel.context.chat.data[0])

    async def test_a_batch_once_half_full_then_nothing_until_it_saves_enough(self):
        channel = self._chat(turns=14)
        context = channel.context
        await context.record_api_usage(50000)
        self.assertTrue(all(len(t) > 3000 for t in await self._sent(channel, new_turn=False)))  # never mid-loop
        sent = await self._sent(channel)
        self.assertEqual([len(t) < 1200 for t in sent], [True] * 11 + [False] * 3)
        mark = context.chat.data[0]["shorten_through"]

        # one more turn: one more result waits, too little to be worth breaking the cache
        for message in [{"role": "assistant", "content": "done"}, {"role": "user", "content": "next"},
                        *_tool_turn("x", "page x " + "p" * 3000), {"role": "assistant", "content": "read x"},
                        {"role": "user", "content": "and now"}]:
            await context.chat.messages.add(message)
        self.assertEqual([len(t) < 1200 for t in await self._sent(channel)], [True] * 11 + [False] * 4)
        self.assertEqual(context.chat.data[0]["shorten_through"], mark)

    async def test_the_measurement_follows_a_batch(self):
        # measured before the batch: the results it shortened come off the size at once,
        # not only at the next measurement (the context ring and the compression check)
        channel = self._chat(turns=14)
        context = channel.context
        await context.record_api_usage(50000)
        await self._sent(channel)
        messages = context.chat.messages.data
        saved = sum((len(json.dumps(messages[i]["content"]))
                     - len(json.dumps(ctx_mod.shorten_tool_result(messages[i]["content"])))) // 4
                    for i in ctx_mod.shortened_tool_results(messages, ALL))
        self.assertGreater(saved, 0)
        self.assertEqual(await context.measured_tokens(), 50000 - saved)
        # measured again with the batch in: nothing more comes off
        await context.record_api_usage(44000)
        self.assertEqual(await context.measured_tokens(), 44000)

    async def test_results_before_the_trim_mark_never_make_a_batch(self):
        # they aren't sent: shortening them would break the cache and save nothing
        channel = self._chat(turns=14)
        messages = channel.context.chat.messages.data
        channel.context.chat.set_trim_from(48, check=ctx_mod.Context._message_check(messages[48]))  # "read page 12"
        await channel.context.record_api_usage(50000)
        await self._sent(channel)
        self.assertNotIn("shorten_through", channel.context.chat.data[0])

    async def test_too_little_to_save_waits(self):
        channel = self._chat(turns=12)  # 9 waiting: ~18,000 characters
        await channel.context.record_api_usage(90000)
        self.assertTrue(all(len(t) > 3000 for t in await self._sent(channel)))


class TestCompressHooks(unittest.IsolatedAsyncioTestCase):
    """fork: modules get the chat's history before it is compressed (memory learns from it)"""

    async def test_modules_see_the_history_first(self):
        channel = _chat()
        channel.context.chat.data[0]["metadata"] = {"character": "pirate"}
        token = asyncio.Event()
        channel.context._cancel_token = token
        calls = []

        class Module:
            async def on_before_compress(self, chat_id, messages, metadata, cancel_token=None):
                calls.append((chat_id, [m["content"] for m in messages], metadata, cancel_token,
                              len(channel.api.requests)))

        class Broken:
            async def on_before_compress(self, chat_id, messages, metadata, cancel_token=None):
                raise RuntimeError("boom")

        channel.manager.modules = {"broken": Broken(), "memory": Module()}
        self.assertTrue(await channel.context.compress())
        self.assertEqual(calls, [("chat-1", ["find the flight to Lisbon", "found TP1234"],
                                  {"character": "pirate"}, token, 0)])
        self.assertTrue(any("on_before_compress" in message for _, message in channel.logs))

    async def test_a_stop_during_the_hooks_skips_the_summary(self):
        channel = _chat()
        channel.context._cancel_token = asyncio.Event()
        before = list(channel.context.chat.messages.data)

        class Module:
            async def on_before_compress(self, chat_id, messages, metadata, cancel_token=None):
                cancel_token.set()

        channel.manager.modules = {"memory": Module()}
        self.assertFalse(await channel.context.compress())
        self.assertEqual(channel.api.requests, [])
        self.assertEqual(channel.context.chat.messages.data, before)


class TestCallers(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        CONFIG["api"]["max_context"] = 1000
        CONFIG["model"]["automatically_compress_context"] = True
        CONFIG["model"]["context_compression_threshold"] = 0.7

    def _messages(self, channel, chat_messages=True):
        messages = object.__new__(messages_mod.Messages)
        messages.channel = channel
        messages.chat = channel.context.chat
        messages.chat_id = "chat-1"
        messages.data = list(channel.context.chat.messages.data)
        messages._append_lock = asyncio.Lock()
        messages._schedule_save = lambda: None
        if chat_messages:
            channel.context.chat.messages = messages
        return messages

    def _over_threshold_channel(self):
        return TestThresholdAndPinning._long_chat(self)

    async def test_user_message_compresses_before_it_lands(self):
        channel = self._over_threshold_channel()
        messages = self._messages(channel)

        await messages.add({"role": "user", "content": "next question"})

        self.assertEqual(len(channel.api.requests), 1)
        # the incoming message is the active request, not the answered one before it
        self.assertIn('"""\nnext question\n"""', _summary_prompt(channel.api))
        self.assertNotIn('"""\nquestion 39', _summary_prompt(channel.api))
        self.assertEqual(messages.data[-3]["_metadata"]["signal"], "SUMMARIZATION_CUTOFF")
        self.assertEqual(messages.data[-2]["content"], "compressed summary")
        self.assertEqual(messages.data[-1]["content"], "next question")

    async def test_commands_ghosts_and_other_chats_do_not_compress(self):
        channel = self._over_threshold_channel()
        messages = self._messages(channel)
        await messages.add({"role": "user", "content": "/status"}, cmd=True)
        await messages.add({"role": "user", "content": "hidden"}, ghost=True)
        await messages.add({"role": "assistant", "content": "reply"})

        other = self._messages(channel, chat_messages=False)
        await other.add({"role": "user", "content": "into a chat this run isn't sending from"})

        self.assertEqual(channel.api.requests, [])

    async def test_compress_command_uses_context_compress(self):
        channel = _chat()
        commands = commands_mod.Commands(channel)

        self.assertEqual(await commands.cmd_compress([]), "chat compressed")
        self.assertEqual(channel.pushes, ["Compressing your chat history.."])
        self.assertEqual(channel.context.chat.messages.data[-2], CUTOFF)

        channel.api.reply = {"content": ""}
        result = await commands.cmd_compress([])
        self.assertTrue(result.startswith("Error while compressing chat"))


def _messages_for(channel):
    """a real Messages for the channel's chat (Messages.add() compresses before a user
    message lands), as TestCallers builds it"""
    return TestCallers._messages(None, channel)


async def _agent_step(context):
    """what ToolcallManager.process() does before each agent-loop request"""
    if await context.should_compress():
        await context.compress()


class TestFailedCompression(unittest.IsolatedAsyncioTestCase):
    """fork: a failing compression (AI unreachable, a blank summary) used to be tried again
    before every request: each try ran the memory module's extraction, reset the
    measurement and dropped the system prompt snapshot, so the server lost its cache at
    every agent-loop step. now it is tried at most once per turn and changes nothing"""

    def setUp(self):
        CONFIG["api"]["max_context"] = 1000
        CONFIG["model"]["automatically_compress_context"] = True
        CONFIG["model"]["context_compression_threshold"] = 0.7

    def _failing_chat(self):
        channel = TestThresholdAndPinning._long_chat(self)
        channel.api.reply = {"content": "  "}
        hooks = []

        class Memory:
            async def on_before_compress(self, chat_id, messages, metadata, cancel_token=None):
                hooks.append(len(messages))

        channel.manager.modules = {"memory": Memory()}
        return channel, hooks

    async def test_a_failure_keeps_the_snapshot_and_the_measurement(self):
        channel, _ = self._failing_chat()
        chat = channel.context.chat
        await channel.context.record_api_usage(900)
        before = dict(chat.data[0])

        self.assertFalse(await channel.context.compress())

        self.assertEqual(chat.forgotten, [])
        self.assertEqual(chat.data[0], before)
        self.assertEqual(await channel.context.measured_tokens(), 900)

    async def test_tried_once_per_turn_in_the_agent_loop(self):
        channel, hooks = self._failing_chat()
        messages = _messages_for(channel)
        context = channel.context

        # the user's message lands after one failed try (Messages.add)
        await messages.add({"role": "user", "content": "plan the trip"})
        self.assertEqual(len(channel.api.requests), 1)
        self.assertEqual(len(hooks), 1)
        self.assertEqual(messages.data[-1]["content"], "plan the trip")

        # the agent loop's steps don't try again in this turn
        for step in range(5):
            messages.data.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{step}"}]})
            messages.data.append({"role": "tool", "tool_call_id": f"c{step}", "content": "r" * 200})
            self.assertTrue(await context.is_over_threshold())
            self.assertFalse(await context.should_compress())
            await _agent_step(context)
        self.assertEqual(len(channel.api.requests), 1)
        self.assertEqual(len(hooks), 1)
        self.assertEqual(context.chat.forgotten, [])

        # the next turn tries again, once
        messages.data.append({"role": "assistant", "content": "here is the plan"})
        await messages.add({"role": "user", "content": "and the hotel?"})
        await _agent_step(context)
        self.assertEqual(len(channel.api.requests), 2)
        self.assertEqual(len(hooks), 2)

    async def test_a_failure_in_the_loop_holds_until_the_next_turn(self):
        # under the threshold when the message landed, over it after a tool result
        channel, hooks = self._failing_chat()
        context = channel.context
        history = context.chat.messages.data
        history.append({"role": "user", "content": "search the web"})
        for step in range(3):
            history.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{step}"}]})
            history.append({"role": "tool", "tool_call_id": f"c{step}", "content": "r" * 200})
            await _agent_step(context)
        self.assertEqual(len(channel.api.requests), 1)
        self.assertEqual(len(hooks), 1)

    async def test_an_edited_message_is_a_new_turn(self):
        channel, _ = self._failing_chat()
        context = channel.context
        history = context.chat.messages.data
        history.append({"role": "user", "content": "search the web"})
        await _agent_step(context)
        await _agent_step(context)
        self.assertEqual(len(channel.api.requests), 1)
        history[-1] = {"role": "user", "content": "search the web for hotels"}
        await _agent_step(context)
        self.assertEqual(len(channel.api.requests), 2)

    async def test_it_works_again_once_the_ai_answers(self):
        channel, _ = self._failing_chat()
        context = channel.context
        context.chat.messages.data.append({"role": "user", "content": "search the web"})
        await _agent_step(context)
        self.assertIn("chat-1", context._compress_failed)

        # /compress always tries, and a success clears the failure
        channel.api.reply = {"content": "compressed summary"}
        self.assertTrue(await context.compress())
        self.assertNotIn("chat-1", context._compress_failed)
        self.assertEqual(context.chat.forgotten, ["chat-1"])

    async def test_one_chats_failure_doesnt_hold_another(self):
        channel, _ = self._failing_chat()
        context = channel.context
        context.chat.messages.data.append({"role": "user", "content": "search the web"})
        await _agent_step(context)
        self.assertFalse(await context.should_compress())
        context._compress_failed = {"chat-2": context._compress_failed["chat-1"]}
        self.assertTrue(await context.should_compress())

    async def test_the_compressing_notice_follows_the_same_rule(self):
        # Channel._compresses_before() asks should_compress() for the incoming message:
        # a new message always starts a turn, so it may be tried
        channel, _ = self._failing_chat()
        context = channel.context
        context.chat.messages.data.append({"role": "user", "content": "search the web"})
        await _agent_step(context)
        self.assertFalse(await context.should_compress())
        self.assertTrue(await context.should_compress(pending={"role": "user", "content": "next"}))


class TestSummaryRequestFits(unittest.IsolatedAsyncioTestCase):
    """fork: the summary request's history was trimmed to 95% of the context before the
    compress prompt (with the previous summary and the active request in it) was added,
    so it could overflow the context or leave no room for the reply"""

    def setUp(self):
        CONFIG["api"]["max_context"] = 3000
        CONFIG["model"]["automatically_compress_context"] = True
        CONFIG["model"]["context_compression_threshold"] = 0.7
        CONFIG["core"]["context_compression_keep_turns"] = 0

    def tearDown(self):
        CONFIG["api"]["max_context"] = 1000
        CONFIG["api"].pop("max_output_tokens", None)
        CONFIG["core"].pop("context_compression_keep_turns", None)

    def _chat(self, summary=None, request=None):
        messages = []
        if summary:
            messages += [dict(CUTOFF), {"role": "assistant", "content": summary}]
        messages += _tool_turns(12)
        if request:
            messages.append({"role": "user", "content": request})
        return _chat(messages)

    async def _sent(self, channel):
        self.assertTrue(await channel.context.compress())
        request = channel.api.requests[-1]
        return request["messages"], request["kwargs"]["max_completion_tokens"]

    @staticmethod
    def _history(sent):
        return [m for m in sent[:-1] if str(m.get("content")).startswith(("question", "result"))]

    async def test_the_request_and_its_reply_fit(self):
        channel = self._chat(summary="FACTS: " + "f" * 800, request="now book it " + "q" * 800)
        sent, reply = await self._sent(channel)
        context = channel.context
        self.assertEqual(reply, 750)  # a quarter of the context
        self.assertLessEqual(await context.count_tokens(sent) + reply, 3000)
        # history is still summarized, as much as fits besides the prompt
        self.assertTrue(self._history(sent))
        prompt = await context.count_tokens(sent[-1:])
        self.assertLessEqual(await context.count_tokens(sent[:-1]), int(3000 * 0.95) - prompt - reply)

    async def test_a_bigger_prompt_leaves_less_history(self):
        plain, _ = await self._sent(self._chat())
        merged, _ = await self._sent(self._chat(summary="FACTS: " + "f" * 800))
        self.assertLess(len(self._history(merged)), len(self._history(plain)))

    async def test_the_reply_room_is_at_most_the_output_limit(self):
        CONFIG["api"]["max_output_tokens"] = 120
        _, reply = await self._sent(self._chat())
        self.assertEqual(reply, 120)

    async def test_tools_take_no_room(self):
        # the summary request is sent without tools
        plain, _ = await self._sent(self._chat())
        channel = self._chat()
        channel.manager.tools = [{"type": "function", "function": {"description": "t" * 4000}}]
        with_tools, _ = await self._sent(channel)
        self.assertEqual(self._history(with_tools), self._history(plain))

    async def test_no_summary_of_nothing(self):
        # a long active request quoted in the prompt leaves no room for the conversation:
        # compressing then would cut it all off with nothing summarized
        CONFIG["api"]["max_context"] = 2000
        channel = _chat(_tool_turns(3) + [{"role": "user", "content": "question 3"},
                                          {"role": "assistant", "content": "long answer " + "a" * 2000}])
        before = list(channel.context.chat.messages.data)
        self.assertFalse(await channel.context.compress(active_request="a pasted document " + "d" * 3200))
        self.assertEqual(channel.api.requests, [])
        self.assertTrue(any("none of the conversation fits" in message for _, message in channel.logs))
        self.assertEqual(channel.context.chat.messages.data, before)
        self.assertIn("chat-1", channel.context._compress_failed)

    async def test_no_request_when_the_prompt_alone_doesnt_fit(self):
        CONFIG["api"]["max_context"] = 500  # the compress prompt alone is ~450 tokens
        channel = self._chat()
        before = list(channel.context.chat.messages.data)
        self.assertFalse(await channel.context.compress())
        self.assertEqual(channel.api.requests, [])
        self.assertEqual(channel.pushes, [])  # not the "system prompt exceeds" error
        self.assertTrue(any("doesn't fit" in message for _, message in channel.logs))
        self.assertEqual(channel.context.chat.messages.data, before)
        # and it waits for the next turn like any failure
        self.assertIn("chat-1", channel.context._compress_failed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
