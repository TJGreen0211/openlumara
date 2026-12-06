"""
Self-contained tests for the upstream skills module copied into
modules/skills/module.py. Uses fake core plus the real sandbox helpers so the
scan, prompt, tool and commands are checked without booting the app.

Run:  venv\\Scripts\\python tests\\test_skills_module.py
"""
import asyncio
import importlib.util
import os
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="openlumara_skills_test_")


class _Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class _FakeModule:
    def __init__(self, config=None):
        defaults = {k: v.get("default") for k, v in getattr(self, "settings", {}).items()}
        defaults.update(config or {})
        self.config = _Cfg(defaults)
        self.disabled_tools = []
        self.name = "skills"

    def log(self, category, message):
        pass

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}


def _tool(func=None, **kwargs):
    def apply(f):
        f._is_tool = True
        return f
    return apply(func) if func is not None else apply


def _command(name=None, **kwargs):
    def apply(f):
        f._is_command = True
        return f
    return apply


_core = types.ModuleType("core")
_core.get_path = lambda path: path if os.path.isabs(path) else os.path.join(TMP, path)
_core_config = types.ModuleType("core.config")
_core_config.get = lambda *keys, default=None: default
_core_module = types.ModuleType("core.module")
_core_module.Module = _FakeModule
_core_module.tool = _tool
_core_module.command = _command
_core.config = _core_config
_core.module = _core_module
for _name, _mod in {"core": _core, "core.config": _core_config, "core.module": _core_module}.items():
    sys.modules[_name] = _mod

_spec = importlib.util.spec_from_file_location("ol_functions_under_test", os.path.join(ROOT, "core", "functions.py"))
_functions = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_functions)
for _fn in ("sandbox_open", "sandbox_listdir"):
    setattr(_core, _fn, getattr(_functions, _fn))

_spec = importlib.util.spec_from_file_location(
    "ol_skills_under_test", os.path.join(ROOT, "modules", "skills", "module.py"))
skills_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(skills_mod)


def _write(rel, text):
    path = os.path.join(TMP, "skills", rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


_write("review/SKILL.md", "---\nname: code review\n---\nRead the diff first.\n")
_write("plain/SKILL.md", "Use the plain skill.\n")


def run(coro):
    return asyncio.run(coro)


class SkillsModuleTest(unittest.TestCase):
    def setUp(self):
        self.skills = skills_mod.Skills()
        run(self.skills.on_ready())

    def test_scan_uses_frontmatter_name_and_folder_fallback(self):
        self.assertEqual(set(self.skills.index), {"code review", "plain"})
        # upstream lists scan order (folder name), not frontmatter-name order
        self.assertEqual(run(self.skills.on_system_prompt()), "plain, code review")

    def test_use_tool_returns_only_the_body(self):
        used = run(self.skills.use("code review"))
        self.assertEqual(used["status"], "success")
        self.assertEqual(used["content"], "Read the diff first.")

        missing = run(self.skills.use("missing"))
        self.assertEqual(missing["status"], "error")
        self.assertIn("Available skills", missing["content"])

    def test_commands_list_reload_and_load(self):
        listing = run(self.skills.skills([]))
        self.assertIn("code review", listing)
        self.assertEqual(run(self.skills.skills(["reload"])), "Skills reloaded (2 loaded)")

        loaded = run(self.skills.skill_command(["plain"]))
        self.assertIn("Use the plain skill.", loaded)

        spaced = run(self.skills.skill_command(["code", "review"]))
        self.assertIn("Read the diff first.", spaced)
        self.assertEqual(run(self.skills.skill_command([])), "Please provide a skill to load")

    def test_empty_folder_is_allowed(self):
        empty = skills_mod.Skills({"folder": ""})
        run(empty.on_ready())
        self.assertEqual(empty.index, {})
        self.assertIsNone(run(empty.on_system_prompt()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
