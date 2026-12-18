"""
Self-contained test for @core.module.tool (adapted from the original project; see PROVENANCE.md):
only marked methods become AI tools, commands and helpers never do, disabled tools are
skipped, and a module with public methods but no marked ones logs a warning.

Loads the real core/module.py and core/tool_loader.py against a fake `core`.

Run:  venv\\Scripts\\python tests/test_tool_decorator.py
"""
import importlib.util
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

_core = types.ModuleType("core")
_core_config = types.ModuleType("core.config")
_core_config.get = lambda *keys, default=None: default
_core.config = _core_config
_core.context = types.SimpleNamespace(get_execution=lambda channel=None: None)
sys.modules["core"] = _core
sys.modules["core.config"] = _core_config


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


module_mod = _load("core.module", ("core", "module.py"))
_core.module = module_mod
tool_loader_mod = _load("core.tool_loader", ("core", "tool_loader.py"))

tool = module_mod.tool
command = module_mod.command


class _Channel:
    def __init__(self):
        self.logs = []

    def log(self, category, message):
        self.logs.append((category, message))


def _fake_module(cls, name, disabled=()):
    obj = cls.__new__(cls)
    obj.name = name
    obj.disabled_tools = list(disabled)
    return obj


class Sample:
    @tool
    async def ping(self, latency: int):
        """Pings."""

    @tool(bypass_timeout=True)
    async def long_job(self):
        """Runs for a long time."""

    async def helper(self):
        """Public but not marked: not a tool."""

    @command("sample")
    async def sample_command(self, args):
        pass

    async def on_ready(self):
        pass

    @tool
    async def turned_off(self):
        """Marked, but disabled at runtime."""

    @property
    def _store(self):
        raise AssertionError("registration must not read properties (per-user stores)")

    @property
    def data(self):
        raise AssertionError("registration must not read properties (per-user stores)")


class Unmigrated:
    @property
    def data(self):
        raise AssertionError("registration must not read properties (per-user stores)")

    async def old_style(self):
        """A tool from before @core.module.tool."""

    @command("legacy")
    async def legacy(self, args):
        pass


class ToolDecoratorTest(unittest.TestCase):
    def setUp(self):
        self.channel = _Channel()
        self.loader = tool_loader_mod.ToolLoader(self.channel)

    def test_decorator_marks_with_and_without_arguments(self):
        self.assertTrue(Sample.ping._is_tool)
        self.assertFalse(Sample.ping._bypass_timeout)
        self.assertTrue(Sample.long_job._is_tool)
        self.assertTrue(Sample.long_job._bypass_timeout)
        self.assertFalse(hasattr(Sample.helper, "_is_tool"))

    def test_only_marked_enabled_methods_are_cataloged(self):
        self.loader.register_module(_fake_module(Sample, "sample", disabled=["turned_off"]))
        self.assertEqual(sorted(self.loader.catalog), ["sample_long_job", "sample_ping"])
        entry = self.loader.catalog["sample_ping"]
        self.assertEqual(entry["method"], "ping")
        self.assertEqual(entry["module"], "sample")
        self.assertEqual(entry["description"], "Pings.")
        self.assertEqual(self.channel.logs, [])

    def test_unmigrated_module_warns(self):
        self.loader.register_module(_fake_module(Unmigrated, "unmigrated"))
        self.assertEqual(self.loader.catalog, {})
        self.assertEqual(len(self.channel.logs), 1)
        category, message = self.channel.logs[0]
        self.assertEqual(category, "warning")
        self.assertIn("old_style", message)
        self.assertNotIn("legacy", message)

    def test_command_is_never_a_tool(self):
        class DoubleMarked:
            @tool
            @command("both")
            async def both(self, args):
                pass

        self.loader.register_module(_fake_module(DoubleMarked, "double"))
        self.assertEqual(self.loader.catalog, {})


if __name__ == "__main__":
    unittest.main()
