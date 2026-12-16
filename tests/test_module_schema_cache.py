"""Regression tests for the module schema cache's folder-entry lookup."""

import hashlib
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core.config as config  # noqa: E402


def _md5(path):
    hasher = hashlib.md5()
    with open(path, "rb") as handle:
        hasher.update(handle.read())
    return hasher.hexdigest()


class SchemaCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name

        self.packages = {}
        for name in ("channels", "user_channels", "modules", "user_modules"):
            path = os.path.join(root, name)
            os.makedirs(path)
            self.packages[name] = types.SimpleNamespace(__name__=name, __path__=[path])

        self.entries = {
            "channels": ("chat", "channel.py"),
            "modules": ("tools", "module.py"),
        }
        self.files = {}
        for section, (name, entry) in self.entries.items():
            folder = os.path.join(root, section, name)
            os.makedirs(folder)
            entry_file = os.path.join(folder, entry)
            with open(entry_file, "w", encoding="utf-8") as handle:
                handle.write("class Entry:\n    settings = {}\n")
            self.files[section] = entry_file

        self.cache_file = os.path.join(root, "module_cache.json")
        self.cache = {
            section: {
                name: {
                    "schema": {},
                    "checksum": _md5(self.files[section]),
                    "metadata": {"docstring": "", "unsafe": False, "category": ""},
                }
            }
            for section, (name, _) in self.entries.items()
        }
        for section in ("user_channels", "user_modules"):
            self.cache[section] = {}
        self._write_cache()

    def _write_cache(self):
        with open(self.cache_file, "w", encoding="utf-8") as handle:
            json.dump(self.cache, handle)

    def _patches(self):
        patches = [
            mock.patch.object(config, "SCHEMA_CACHE_FILE", self.cache_file),
            mock.patch.object(config, "channels", self.packages["channels"]),
            mock.patch.object(config, "user_channels", self.packages["user_channels"]),
            mock.patch.object(config, "modules", self.packages["modules"]),
            mock.patch.object(config, "user_modules", self.packages["user_modules"]),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_warm_folder_entries_do_not_trigger_reload(self):
        self._patches()
        with open(self.cache_file, "rb") as handle:
            before = handle.read()

        with mock.patch.object(config.core.modules, "load", side_effect=AssertionError("unexpected reload")):
            cache = config._get_module_schema_cache()

        self.assertEqual(set(cache["channels"]), {"chat"})
        self.assertEqual(set(cache["modules"]), {"tools"})
        with open(self.cache_file, "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_discovered_module_with_missing_deps_gets_a_static_schema(self):
        self._patches()
        folder = os.path.join(self.tmp.name, "channels", "blocked")
        os.makedirs(folder)
        with open(os.path.join(folder, "channel.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "class Blocked:\n"
                "    '''A blocked channel.'''\n"
                "    dependencies = ['definitely-not-installed-xyz']\n"
                "    settings = {'token': {'type': 'text', 'default': '', 'description': 'A token'}}\n"
            )

        with open(self.cache_file, "rb") as handle:
            before = handle.read()

        with mock.patch.object(config.core.modules, "load", side_effect=AssertionError("unexpected reload")):
            cache = config._get_module_schema_cache()

        with open(self.cache_file, "rb") as handle:
            self.assertNotEqual(handle.read(), before)
        entry = cache["channels"]["blocked"]
        self.assertEqual(entry["metadata"]["docstring"], "A blocked channel.")
        self.assertEqual(entry["schema"]["token"]["description"], "A token")
        self.assertEqual(entry["checksum"], _md5(os.path.join(folder, "channel.py")))
        # the schema is usable by config sync, so the new field reaches config.yml
        self.assertEqual(config.get_schema()["channels"]["settings"]["blocked"], {"token": ""})

    def test_a_static_schema_keeps_the_webui_extension_flag(self):
        self._patches()
        folder = os.path.join(self.tmp.name, "modules", "blockedmod")
        os.makedirs(os.path.join(folder, "webui"))
        with open(os.path.join(folder, "module.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "class BlockedMod:\n"
                "    dependencies = ['definitely-not-installed-xyz']\n"
                "    settings = {'token': {'type': 'text', 'default': ''}}\n"
            )

        with mock.patch.object(config.core.modules, "load", side_effect=AssertionError("unexpected reload")):
            cache = config._get_module_schema_cache()

        self.assertIn("enable_webui_extension", cache["modules"]["blockedmod"]["schema"])

    def test_cached_module_with_missing_deps_refreshes_its_static_schema(self):
        self._patches()
        folder = os.path.join(self.tmp.name, "channels", "olddep")
        os.makedirs(folder)
        entry_file = os.path.join(folder, "channel.py")
        with open(entry_file, "w", encoding="utf-8") as handle:
            handle.write(
                "class OldDep:\n"
                "    '''An old channel.'''\n"
                "    dependencies = ['definitely-not-installed-xyz']\n"
                "    settings = {'enabled': {'type': 'boolean', 'default': False}}\n"
            )

        self.cache["channels"]["olddep"] = {
            "schema": {},
            "checksum": "stale",
            "metadata": {"docstring": "", "unsafe": False, "category": ""},
        }
        self._write_cache()
        with open(self.cache_file, "rb") as handle:
            before = handle.read()

        with mock.patch.object(config.core.modules, "load", side_effect=AssertionError("unexpected reload")):
            cache = config._get_module_schema_cache()

        with open(self.cache_file, "rb") as handle:
            self.assertNotEqual(handle.read(), before)
        entry = cache["channels"]["olddep"]
        self.assertEqual(entry["schema"]["enabled"]["default"], False)
        self.assertEqual(entry["checksum"], _md5(entry_file))

    def test_a_static_schema_comes_from_the_module_class(self):
        # helpers and errors defined before the module's class don't stand in for it
        self._patches()
        folder = os.path.join(self.tmp.name, "modules", "helpers")
        os.makedirs(folder)
        with open(os.path.join(folder, "module.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "import core\n"
                "class NotConnected(Exception):\n"
                "    '''the user has not connected this'''\n"
                "class Helpers(core.module.Module):\n"
                "    '''The real description.'''\n"
                "    dependencies = ['definitely-not-installed-xyz']\n"
                "    category = 'core'\n"
                "    settings = {'token': {'type': 'text', 'default': ''}}\n"
            )
        with mock.patch.object(config.core.modules, "load", side_effect=AssertionError("unexpected reload")):
            entry = config._get_module_schema_cache()["modules"]["helpers"]
        self.assertEqual(entry["metadata"]["docstring"], "The real description.")
        self.assertEqual(entry["metadata"]["category"], "core")
        self.assertIn("token", entry["schema"])

    def test_the_real_mcp_and_memory_modules_read_as_themselves(self):
        # what Settings shows for them before their packages are installed
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        package = types.SimpleNamespace(__name__="modules", __path__=[os.path.join(root, "modules")])
        for name, first_words, setting in (("mcp", "Lets your AI read outside services", "read_only"),
                                           ("memory", "Gives your AI a long-term memory", "auto_extract")):
            static = config.core.modules._static_schema_from_file(
                os.path.join(root, "modules", name, "module.py"), package, name)
            self.assertTrue(static["metadata"]["docstring"].startswith(first_words), name)
            self.assertIn(setting, static["schema"])
            self.assertIn("enable_webui_extension", static["schema"])
            # each module gets its own copy: a change to one module's must not reach the others
            self.assertIsNot(static["schema"]["enable_webui_extension"],
                             config.core.modules.WEBUI_EXTENSION_SETTING)

    def test_a_computed_setting_leaves_the_others(self):
        self._patches()
        folder = os.path.join(self.tmp.name, "modules", "computed")
        os.makedirs(folder)
        with open(os.path.join(folder, "module.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "import core\n"
                "LIMIT = 5\n"
                "class Computed(core.module.Module):\n"
                "    dependencies = ['definitely-not-installed-xyz']\n"
                "    settings = {\n"
                "        **core.module.Module.settings,\n"
                "        'limit': {'type': 'number', 'default': LIMIT},\n"
                "        'name': {'type': 'text', 'default': 'x'},\n"
                "    }\n"
            )
        with mock.patch.object(config.core.modules, "load", side_effect=AssertionError("unexpected reload")):
            entry = config._get_module_schema_cache()["modules"]["computed"]
        self.assertEqual(entry["schema"], {"name": {"type": "text", "default": "x"}})

    def test_a_static_schema_is_replaced_once_the_dependencies_are_installed(self):
        self._patches()
        folder = os.path.join(self.tmp.name, "modules", "later")
        os.makedirs(folder)
        entry_file = os.path.join(folder, "module.py")
        with open(entry_file, "w", encoding="utf-8") as handle:
            handle.write(
                "import core\n"
                "class Later(core.module.Module):\n"
                "    '''Read from the file.'''\n"
                "    dependencies = ['definitely-not-installed-xyz']\n"
                "    settings = {'name': {'type': 'text', 'default': 'x'}}\n"
            )
        with mock.patch.object(config.core.modules, "load", side_effect=AssertionError("unexpected reload")):
            self.assertTrue(config._get_module_schema_cache()["modules"]["later"]["static"])
            # still missing: no reload, the same entry
            self.assertTrue(config._get_module_schema_cache()["modules"]["later"]["static"])

        class Later:
            """Loaded."""
            settings = {"name": {"type": "text", "default": "x"}, "computed": {"type": "number", "default": 5}}
            unsafe = False
            category = ""

        later_module = types.SimpleNamespace(__file__=entry_file)
        with mock.patch.object(config.core.modules, "_check_missing_deps", return_value=[]), \
                mock.patch.object(config.core.modules, "load", return_value=[Later]) as load, \
                mock.patch.object(config.core.modules, "get_name", return_value="later"), \
                mock.patch.object(config.inspect, "getmodule", return_value=later_module):
            entry = config._get_module_schema_cache()["modules"]["later"]
        load.assert_called_once()
        self.assertNotIn("static", entry)
        self.assertEqual(entry["metadata"]["docstring"], "Loaded.")
        self.assertIn("computed", entry["schema"])
        self.assertEqual(entry["checksum"], _md5(entry_file))

    def test_a_static_schema_that_still_fails_to_load_is_tried_once(self):
        self._patches()
        config._STATIC_REFRESH_TRIED.clear()
        folder = os.path.join(self.tmp.name, "modules", "broken")
        os.makedirs(folder)
        with open(os.path.join(folder, "module.py"), "w", encoding="utf-8") as handle:
            handle.write(
                "import core\n"
                "class Broken(core.module.Module):\n"
                "    '''Read from the file.'''\n"
                "    dependencies = ['definitely-not-installed-xyz']\n"
                "    settings = {'name': {'type': 'text', 'default': 'x'}}\n"
            )
        with mock.patch.object(config.core.modules, "load", side_effect=AssertionError("unexpected reload")):
            config._get_module_schema_cache()
        # installed now, but the import still fails: the loader returns nothing for it
        with mock.patch.object(config.core.modules, "_check_missing_deps", return_value=[]), \
                mock.patch.object(config.core.modules, "load", return_value=[]) as load:
            for _ in range(3):
                entry = config._get_module_schema_cache()["modules"]["broken"]
        load.assert_called_once()
        self.assertTrue(entry["static"])

    def test_changed_module_still_triggers_reload(self):
        self._patches()
        with open(self.files["channels"], "w", encoding="utf-8") as handle:
            handle.write("class Entry:\n    settings = {'changed': True}\n")

        class FakeEntry:
            __module__ = "channels.chat.module"
            settings = {}
            unsafe = False
            category = ""

        with mock.patch.object(config.core.modules, "load", return_value=[FakeEntry]) as load:
            config._get_module_schema_cache()

        load.assert_called_once()
        self.assertTrue(load.call_args.kwargs["reload"])


if __name__ == "__main__":
    unittest.main()
