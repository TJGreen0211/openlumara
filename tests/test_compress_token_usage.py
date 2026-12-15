"""
Self-contained regression tests for context compression (core/context.py
Context.compress, ported from upstream) and its callers.

- compress() resets the cached chat.token_usage before asking for the summary
  (the token_threshold module reads it when building the end prompt) and
  recounts afterwards, so the next message is not warned to compress again.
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
    "api": {"max_context": 1000, "max_messages": 200},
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

    def set_token_usage(self, tokens, mark=0, index=None, through=0):
        self.set_calls.append(("token_usage", tokens, index))
        self.set_calls.append(("token_usage_mark", mark, index))
        self.data[0]["token_usage"] = tokens
        self.data[0]["token_usage_mark"] = mark
        self.data[0]["token_usage_through"] = through

    def set_shorten_through(self, value, index=None):
        self.data[0]["shorten_through"] = value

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
        self.requests.append({"messages": messages, "use_tools": use_tools})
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

    async def test_resets_stale_count_and_recounts(self):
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
        # reset before the request, then recounted against the compressed context
        token_sets = [(value, index) for key, value, index in chat.set_calls if key == "token_usage"]
        self.assertEqual(token_sets[0], (0, 0))
        self.assertEqual(token_sets[1][1], 0)
        self.assertGreater(token_sets[1][0], 0)
        self.assertLess(token_sets[1][0], 12000)
        # the cutoff and summary are persisted in the run's chat
        self.assertEqual(chat.messages.data[-2], CUTOFF)
        self.assertEqual(chat.messages.data[-1], {"role": "assistant", "content": "compressed summary"})
        # upstream 1b30248b: the chat's frozen system prompt is built anew
        self.assertEqual(chat.forgotten, [chat.messages.chat_id])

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

    async def test_max_messages_keeps_the_pinned_summary(self):
        CONFIG["api"]["max_messages"] = 3
        CONFIG["api"]["max_context"] = 100000
        try:
            channel = self._long_chat(turns=5, summary="STATE: pinned handoff")
            context = await channel.context.get(system_prompt=False)
        finally:
            CONFIG["api"]["max_messages"] = 200
        self.assertEqual(context[0]["content"], "STATE: pinned handoff")
        self.assertEqual(len([m for m in context if m.get("content") != " "]), 3)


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
        # a quarter of 1000 tokens is about 1000 characters
        messages = _turns(3)
        messages[-1]["content"] = "z" * 1200
        channel = _chat(messages)
        await channel.context.compress()
        self.assertEqual(channel.context.chat.messages.data[-2], CUTOFF)

        # the newest fits on its own, the one before doesn't: only the newest is kept
        messages = _turns(3)
        messages[-3]["content"] = "z" * 1200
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
