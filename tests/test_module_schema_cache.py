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

    def test_discovered_module_with_missing_deps_does_not_trigger_reload(self):
        self._patches()
        folder = os.path.join(self.tmp.name, "channels", "blocked")
        os.makedirs(folder)
        with open(os.path.join(folder, "channel.py"), "w", encoding="utf-8") as handle:
            handle.write("class Blocked:\n    dependencies = ['definitely-not-installed-xyz']\n")

        with open(self.cache_file, "rb") as handle:
            before = handle.read()

        with mock.patch.object(config.core.modules, "load", side_effect=AssertionError("unexpected reload")):
            config._get_module_schema_cache()

        with open(self.cache_file, "rb") as handle:
            self.assertEqual(handle.read(), before)

    def test_cached_module_with_missing_deps_ignores_stale_checksum(self):
        self._patches()
        folder = os.path.join(self.tmp.name, "channels", "olddep")
        os.makedirs(folder)
        entry_file = os.path.join(folder, "channel.py")
        with open(entry_file, "w", encoding="utf-8") as handle:
            handle.write("class OldDep:\n    dependencies = ['definitely-not-installed-xyz']\n")

        self.cache["channels"]["olddep"] = {
            "schema": {},
            "checksum": "stale",
            "metadata": {"docstring": "", "unsafe": False, "category": ""},
        }
        self._write_cache()
        with open(self.cache_file, "rb") as handle:
            before = handle.read()

        with mock.patch.object(config.core.modules, "load", side_effect=AssertionError("unexpected reload")):
            config._get_module_schema_cache()

        with open(self.cache_file, "rb") as handle:
            self.assertEqual(handle.read(), before)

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
