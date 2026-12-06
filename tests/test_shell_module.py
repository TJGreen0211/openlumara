"""
Self-contained tests for modules/shell/module.py (upstream shell with the
fork's container fixes and no passthrough mode). Uses fake core/webui modules
so no Docker or app bootstrap is needed.

Run:  venv\\Scripts\\python tests\\test_shell_module.py
"""
import asyncio
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # the module imports channels.webui.api

TMP = tempfile.mkdtemp(prefix="openlumara_shell_test_")


class _Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class _FakeModule:
    settings = {}

    def __init__(self, config=None):
        defaults = {k: v.get("default") for k, v in self.settings.items()}
        defaults.update(config or {})
        self.config = _Cfg(defaults)
        self.disabled_tools = []
        self.name = "shell"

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
_core.get_data_path = lambda subpath=None: os.path.join(TMP, subpath) if subpath else TMP
_core.detail_error = lambda exc: str(exc)
_core_module = types.ModuleType("core.module")
_core_module.Module = _FakeModule
_core_module.tool = _tool
_core_module.command = _command
_core.module = _core_module
sys.modules["core"] = _core
sys.modules["core.module"] = _core_module


def _route(path, method="GET", admin_only=False):
    def apply(f):
        f._webui_route = (path, method, admin_only)
        return f
    return apply


_channels = types.ModuleType("channels")
_webui_pkg = types.ModuleType("channels.webui")
_api = types.ModuleType("channels.webui.api")
_api.route = _route
_channels.webui = _webui_pkg
_webui_pkg.api = _api
for _name, _mod in {
    "channels": _channels,
    "channels.webui": _webui_pkg,
    "channels.webui.api": _api,
}.items():
    sys.modules[_name] = _mod

_spec = importlib.util.spec_from_file_location(
    "ol_shell_under_test", os.path.join(ROOT, "modules", "shell", "module.py"))
shell_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(shell_mod)


def run(coro):
    return asyncio.run(coro)


class ShellModuleTest(unittest.TestCase):
    def setUp(self):
        self.shell = shell_mod.Shell()
        self.shell.runtime = None
        self.shell.container_name = None
        self.shell.use_gvisor = False
        self.shell.host_user_gid = 0
        self.shell.host_user_uid = 0

    def test_fork_defaults_and_data_path(self):
        self.assertIs(self.shell.config.get("internet_access"), True)
        self.assertEqual(self.shell.config.get("sandbox_path"), "~/sandbox")
        self.assertEqual(self.shell.config.get("dockerfile_path"), "modules/shell/Dockerfile")

        self.shell.config["sandbox_path"] = os.path.join(TMP, "sandbox")
        with mock.patch.object(os, "getuid", create=True, return_value=1000), \
                mock.patch.object(os, "getgid", create=True, return_value=1000), \
                mock.patch.object(shell_mod.shutil, "which", return_value=None):
            run(self.shell.on_ready())
        self.assertEqual(self.shell.image_hash_path, os.path.join(TMP, "shell", "docker_image_hash"))
        self.assertIs(self.shell.use_gvisor, False)

    def test_passthrough_is_not_copied(self):
        self.assertFalse(hasattr(self.shell, "passthrough"))
        self.assertFalse(hasattr(shell_mod.Shell, "_run_passthrough"))
        self.assertFalse(hasattr(shell_mod, "_is_running_in_container"))

    def test_webui_routes(self):
        self.assertEqual(shell_mod.Shell._route_run._webui_route, ("run", "POST", False))
        self.assertEqual(shell_mod.Shell._route_status._webui_route, ("status", "GET", False))

        empty = run(self.shell._route_run({}))
        self.assertEqual(empty["status"], "error")
        self.assertIn("no command given", empty["content"])

        status = run(self.shell._route_status())
        self.assertIn("Not available", status)

    def test_webui_assets_are_present(self):
        for rel in (
            "webui/assets/css/shell.css",
            "webui/assets/js/shell.js",
            "webui/templates/sidebars/terminal.html",
            "webui/templates/sidebars/terminal.svg",
            "webui/templates/modals/shell_terminal.html",
        ):
            self.assertTrue(os.path.isfile(os.path.join(ROOT, "modules", "shell", *rel.split("/"))), rel)


if __name__ == "__main__":
    unittest.main(verbosity=2)
