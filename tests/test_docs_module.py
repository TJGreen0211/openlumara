"""
Self-contained tests for the docs module (modules/docs/module.py, upstream's file with
the fork's system prompt) and its sidebar panel routes (/api/ext/docs/folders, list,
read). Uses the real sandbox helpers from core/functions.py (sandbox_path, upstream's
sandbox_open / sandbox_listdir) on a temp folder:
  - folders, one directory level, and file contents come back as the panel expects
  - a path that starts with the folder's name has it stripped only when it is the
    folder itself or followed by a separator (docs_index.md stays as it is)
  - nothing outside the configured folder can be listed or read
  - the routes are GET, open to every logged-in user (as upstream), and not AI tools

Run:  venv\\Scripts\\python tests\\test_docs_module.py
"""
import asyncio
import importlib.util
import os
import shutil
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # the module imports channels.webui.api

TMP = tempfile.mkdtemp(prefix="openlumara_docs_test_")


class _Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class _FakeModule:
    def __init__(self, config=None):
        defaults = {k: v.get("default") for k, v in getattr(self, "settings", {}).items()}
        defaults.update(config or {})
        self.config = _Cfg(defaults)
        self.disabled_tools = []

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}


def _tool(func=None, bypass_timeout=False):
    def decorator(f):
        f._is_tool = True
        f._bypass_timeout = bypass_timeout
        return f
    return decorator(func) if func is not None else decorator


_core = types.ModuleType("core")
_core.get_path = lambda path: path if os.path.isabs(path) else os.path.join(TMP, path)
_core_config = types.ModuleType("core.config")
_core_config.get = lambda *keys, default=None: default
_core_module = types.ModuleType("core.module")
_core_module.Module = _FakeModule
_core_module.tool = _tool
_core.config = _core_config
_core.module = _core_module
for _name, _mod in {"core": _core, "core.config": _core_config, "core.module": _core_module}.items():
    sys.modules[_name] = _mod

# the real sandbox code
_spec = importlib.util.spec_from_file_location("ol_functions_under_test", os.path.join(ROOT, "core", "functions.py"))
_functions = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_functions)
for _fn in ("validate_path_string", "sandbox_path", "sandbox_open", "sandbox_listdir"):
    setattr(_core, _fn, getattr(_functions, _fn))

_spec = importlib.util.spec_from_file_location("ol_docs_under_test", os.path.join(ROOT, "modules", "docs", "module.py"))
docs_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(docs_mod)


def _write(rel, text):
    path = os.path.join(TMP, *rel.split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


_write("docs/openlumara/START_HERE.md", "# Start here")
_write("docs/docs_index.md", "index")
_write("docs/sub/deep/a.txt", "deep file")
_write("secret.txt", "outside the docs folder")


def run(coro):
    return asyncio.run(coro)


def failed(result):
    return isinstance(result, dict) and result.get("status") == "error"


class DocsPanelRoutesTest(unittest.TestCase):
    def setUp(self):
        self.docs = docs_mod.Docs()  # default folders: ["docs"]

    def test_folders(self):
        self.assertEqual(run(self.docs._route_folders()), ["docs"])

    def test_list_root_and_subfolders(self):
        root = run(self.docs._route_list(query={"folder": "docs", "subfolder": ""}))
        self.assertEqual(root, {"subfolders": ["openlumara", "sub"], "files": ["docs_index.md"]})
        self.assertEqual(run(self.docs._route_list(query={"folder": "docs", "subfolder": "sub"})),
                         {"subfolders": ["sub/deep"], "files": []})
        self.assertEqual(run(self.docs._route_list(query={"folder": "docs", "subfolder": "sub/deep"})),
                         {"subfolders": [], "files": ["sub/deep/a.txt"]})

    def test_read(self):
        data = run(self.docs._route_read(query={"folder": "docs", "path": "openlumara/START_HERE.md"}))
        self.assertEqual(data, {"path": "openlumara/START_HERE.md", "content": "# Start here"})

    def test_folder_name_prefix_is_stripped_only_before_a_separator(self):
        # the old fork code turned docs_index.md into _index.md
        read = run(self.docs._route_read(query={"folder": "docs", "path": "docs_index.md"}))
        self.assertEqual(read["content"], "index")
        prefixed = os.path.join("docs", "openlumara", "START_HERE.md")
        read = run(self.docs._route_read(query={"folder": "docs", "path": prefixed}))
        self.assertEqual(read["content"], "# Start here")

    def test_nothing_outside_the_folder(self):
        for path in ("../secret.txt", "sub/../../secret.txt", "%2e%2e/secret.txt", "..%2fsecret.txt",
                     os.path.join(TMP, "secret.txt"), "sub/deep/../../../secret.txt"):
            result = run(self.docs._route_read(query={"folder": "docs", "path": path}))
            self.assertTrue(failed(result), f"{path!r} must not be readable: {result!r}")
        for sub in ("..", "../", "sub/../.."):
            self.assertTrue(failed(run(self.docs._route_list(query={"folder": "docs", "subfolder": sub}))), sub)

    def test_unknown_folder_and_missing_arguments(self):
        self.assertTrue(failed(run(self.docs._route_list(query={"folder": "nope"}))))
        self.assertTrue(failed(run(self.docs._route_list(query={}))))
        self.assertTrue(failed(run(self.docs._route_read(query={"folder": "docs"}))))
        self.assertTrue(failed(run(self.docs._route_read(query={"folder": "nope", "path": "docs_index.md"}))))

    def test_routes_are_open_get_routes_and_not_tools(self):
        for name, path in (("_route_folders", "folders"), ("_route_list", "list"), ("_route_read", "read")):
            method = getattr(docs_mod.Docs, name)
            self.assertEqual(method._ui_route, {"path": path, "method": "GET", "admin_only": False})
            self.assertFalse(getattr(method, "_is_tool", False))


class DocsToolsTest(unittest.TestCase):
    def setUp(self):
        self.docs = docs_mod.Docs()

    def test_tools_list_and_read(self):
        listed = run(self.docs.list("docs"))["content"]
        self.assertEqual(listed["files"], ["docs_index.md"])
        self.assertEqual(run(self.docs.read("docs", "docs_index.md"))["content"], "index")
        self.assertEqual(run(self.docs.read("docs", "sub/deep/a.txt"))["content"], "deep file")

    def test_tools_stay_inside_the_folder(self):
        self.assertTrue(failed(run(self.docs.read("docs", "../secret.txt"))))
        self.assertTrue(failed(run(self.docs.list("docs", "../"))))


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
