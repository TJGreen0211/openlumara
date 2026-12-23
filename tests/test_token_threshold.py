"""
Tests for modules/token_threshold/module.py: with automatic compression on, the AI is
never told to warn the user or suggest /compress; with it off, the upstream warning stays.

Run:  venv\\Scripts\\python tests\\test_token_threshold.py
"""
import asyncio
import importlib.util
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

CONFIG = {"api": {"max_context": 1000}, "model": {}}


def _config_get(section, key=None, default=None):
    value = CONFIG.get(section, {})
    if key is None:
        return value
    return value.get(key, default)


class _Module:
    settings = {}

    def __init__(self):
        self.config = {k: v["default"] for k, v in self.settings.items()}


core = types.ModuleType("core")
core.module = types.SimpleNamespace(Module=_Module)
core.config = types.SimpleNamespace(get=_config_get)
sys.modules["core"] = core

spec = importlib.util.spec_from_file_location(
    "token_threshold_module", os.path.join(ROOT, "modules", "token_threshold", "module.py")
)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _make(token_usage, measured=None):
    module = mod.TokenThreshold()
    context = types.SimpleNamespace(chat={"token_usage": token_usage})
    if measured is not None:
        async def measured_tokens():
            return measured
        context.measured_tokens = measured_tokens
    module.channel = types.SimpleNamespace(context=context)
    return module


class TokenThresholdTests(unittest.TestCase):
    def test_no_warning_while_auto_compress_on(self):
        CONFIG["model"] = {"automatically_compress_context": True, "context_compression_threshold": 0.9}
        # 85%: past the 0.8 warning, before the 0.9 compression
        self.assertIsNone(asyncio.run(_make(850).on_end_prompt()))

    def test_warns_when_auto_compress_off(self):
        CONFIG["model"] = {"automatically_compress_context": False}
        result = asyncio.run(_make(850).on_end_prompt())
        self.assertIn("/compress", result)

    def test_reads_the_chats_size_not_only_what_was_sent(self):
        # fork: a chat that outgrew its context is trimmed to 75% of it: the stored count
        # (what was sent) is under the warning, the chat's size (measured_tokens) is not
        CONFIG["model"] = {"automatically_compress_context": False}
        result = asyncio.run(_make(750, measured=1300).on_end_prompt())
        self.assertIn("100.0%", result)
        self.assertIn("0.0% remaining", result)
        self.assertIsNone(asyncio.run(_make(750, measured=700).on_end_prompt()))

    def test_no_warning_below_threshold(self):
        CONFIG["model"] = {"automatically_compress_context": False}
        self.assertIsNone(asyncio.run(_make(500).on_end_prompt()))


if __name__ == "__main__":
    unittest.main()
