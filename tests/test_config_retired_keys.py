"""
Self-contained test for retired core settings (core/config.py RETIRED_KEYS):
sync_config only adds missing keys, so settings removed from the schema (the
llama.cpp slot cache keys) used to linger in config.yml and per-user
config.json files and kept showing up in the webui settings. load() and
load_user_config() must now strip them, and leave everything else alone.

Uses the REAL core.config with get_schema/_get_registry_data patched so no
module/channel scanning (app bootstrap) happens, like test_config_save_once.

Run:  venv\\Scripts\\python tests\\test_config_retired_keys.py
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import core  # noqa: E402
import core.config  # noqa: E402

SCHEMA = {
    "core": {"data_folder": "data"},
    "api": {"url": "http://API_URL_HERE/v1", "key": "k"},
    # the meetings module's default is injected by sync_config on a real upgrade
    "modules": {
        "enabled": [], "disabled": [],
        "settings": {"meetings": {"stt_diarize_meetings": False}},
    },
}

RETIRED = {"slot_cache": True, "slot_id": 0, "slot_save_path": ""}


class RetiredKeysTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_retired_")
        self.cfg = os.path.join(self.tmp, "config.yml")
        patcher_schema = mock.patch.object(core.config, "get_schema", return_value=copy.deepcopy(SCHEMA))
        patcher_registry = mock.patch.object(core.config, "_get_registry_data", return_value=[])
        patcher_schema.start()
        patcher_registry.start()
        self.addCleanup(patcher_schema.stop)
        self.addCleanup(patcher_registry.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_global_config_retired_keys_are_removed_and_saved(self):
        data = copy.deepcopy(SCHEMA)
        data["api"].update(RETIRED)
        data["api"]["url"] = "http://example:5002/v1"
        with open(self.cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f)

        core.config.load(self.cfg)

        with open(self.cfg, encoding="utf-8") as f:
            saved = yaml.safe_load(f)
        for key in RETIRED:
            self.assertNotIn(key, saved["api"])
        # non-retired values survive untouched
        self.assertEqual(saved["api"]["url"], "http://example:5002/v1")
        self.assertEqual(saved["api"]["key"], "k")

    def test_per_user_config_retired_keys_are_hidden_then_persisted(self):
        user_dir = os.path.join(self.tmp, "alice")
        os.makedirs(user_dir)
        user_cfg = os.path.join(user_dir, "config.json")
        with open(user_cfg, "w", encoding="utf-8") as f:
            json.dump({"api": dict(RETIRED, url="http://example:5002/v1"), "model": {"name": "m"}}, f)

        def fake_data_path(subpath=None, user=None):
            base = os.path.join(self.tmp, user) if user else self.tmp
            return os.path.join(base, subpath) if subpath else base

        with mock.patch.object(core, "get_data_path", side_effect=fake_data_path):
            if hasattr(core.config.load_user_config, "_cache"):
                core.config.load_user_config._cache.clear()
            loaded = core.config.load_user_config("alice")
            for key in RETIRED:
                self.assertNotIn(key, loaded["api"])
            self.assertEqual(loaded["api"]["url"], "http://example:5002/v1")
            self.assertEqual(loaded["model"]["name"], "m")

            # the file is only rewritten by a normal save, which then drops them
            core.config.save_user_config("alice", loaded)

        with open(user_cfg, encoding="utf-8") as f:
            on_disk = json.load(f)
        for key in RETIRED:
            self.assertNotIn(key, on_disk["api"])

    def test_old_docs_folder_is_renamed_and_saved(self):
        # the original project moved the docs module's folder from openlumara_docs/ to docs/
        data = copy.deepcopy(SCHEMA)
        data["modules"]["settings"]["docs"] = {"folders": ["openlumara_docs/", "~/recipes"], "insert_system_prompt": True}
        with open(self.cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f)

        core.config.load(self.cfg)

        with open(self.cfg, encoding="utf-8") as f:
            saved = yaml.safe_load(f)
        self.assertEqual(saved["modules"]["settings"]["docs"]["folders"], ["docs", "~/recipes"])
        self.assertTrue(saved["modules"]["settings"]["docs"]["insert_system_prompt"])

    def test_rename_keeps_other_folders_and_drops_a_duplicate(self):
        cfg = {"modules": {"settings": {"docs": {"folders": ["docs", "openlumara_docs", "~/x/openlumara_docs"]}}}}
        core.config.rename_setting_values(cfg)
        self.assertEqual(cfg["modules"]["settings"]["docs"]["folders"], ["docs", "~/x/openlumara_docs"])
        for broken in ({}, {"modules": None}, {"modules": {"settings": None}}, None):
            core.config.rename_setting_values(broken)

    def test_shell_module_ids_are_renamed_everywhere(self):
        cfg = {
            "model": {"preloaded_modules": ["sandboxed_shell", "web_search"]},
            "modules": {
                "enabled": ["unsafe_shell", "sandboxed_shell", "docs"],
                "disabled": ["unsafe_shell"],
                "disabled_prompts": ["unsafe_shell", "sandboxed_shell"],
                "settings": {
                    "unsafe_shell": {"read-only": True},
                    "sandboxed_shell": {
                        "execution_timeout": 5,
                        "dockerfile_path": "modules/sandboxed_shell/Dockerfile",
                    },
                    "scheduler": {"blocked_modules": ["unsafe_shell", "sandboxed_shell", "http"]},
                },
            }
        }
        core.config.rename_module_names(cfg)
        modules = cfg["modules"]
        self.assertEqual(modules["enabled"], ["host_shell", "shell", "docs"])
        self.assertEqual(modules["disabled"], ["host_shell"])
        self.assertEqual(modules["disabled_prompts"], ["host_shell", "shell"])
        self.assertEqual(modules["settings"]["host_shell"], {"read-only": True})
        self.assertEqual(modules["settings"]["shell"], {
            "execution_timeout": 5,
            "dockerfile_path": "modules/shell/Dockerfile",
        })
        self.assertEqual(modules["settings"]["scheduler"]["blocked_modules"],
                         ["host_shell", "shell", "http"])
        self.assertEqual(cfg["model"]["preloaded_modules"], ["shell", "web_search"])

        # an existing value at the new name wins, and broken sections are ignored
        cfg = {"modules": {"settings": {"unsafe_shell": {"a": 1}, "host_shell": {"a": 2}}}}
        core.config.rename_module_names(cfg)
        self.assertEqual(cfg["modules"]["settings"]["host_shell"], {"a": 2})
        for broken in ({}, {"modules": None}, {"modules": {"settings": None}}, None):
            core.config.rename_module_names(broken)

    def test_meeting_diarize_setting_moves_to_the_meetings_module(self):
        # sync_module_settings prunes settings that are no longer in a module's
        # schema, and the old channel key has no schema at all: without this move
        # a config that explicitly turned diarization on would silently reset
        data = copy.deepcopy(SCHEMA)
        # an upgrading config.yml has the old key but not the new module defaults
        data["modules"]["settings"].pop("meetings", None)
        data["channels"] = {"settings": {"webui": {
            "stt_diarize_meetings": True,
            "stt_whisper_server_url": "http://speech.test/v1/audio/transcriptions",
        }}}
        with open(self.cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f)

        core.config.load(self.cfg)

        with open(self.cfg, encoding="utf-8") as f:
            saved = yaml.safe_load(f)
        self.assertNotIn("stt_diarize_meetings", saved["channels"]["settings"]["webui"])
        self.assertIs(saved["modules"]["settings"]["meetings"]["stt_diarize_meetings"], True)
        self.assertEqual(saved["channels"]["settings"]["webui"]["stt_whisper_server_url"],
                         "http://speech.test/v1/audio/transcriptions")

    def test_moved_setting_keeps_an_explicit_false_and_ignores_broken_configs(self):
        cfg = {
            "channels": {"settings": {"webui": {"stt_diarize_meetings": False}}},
            "modules": {"settings": {"meetings": {"stt_diarize_meetings": True}}},
        }
        core.config.move_setting_keys(cfg)
        self.assertIs(cfg["modules"]["settings"]["meetings"]["stt_diarize_meetings"], True)
        self.assertNotIn("stt_diarize_meetings", cfg["channels"]["settings"]["webui"])
        for broken in ({}, {"channels": None}, {"channels": {"settings": None}}, None):
            core.config.move_setting_keys(broken)

    def test_blocked_modules_become_the_approval_policy(self):
        # fork: the old default list: the schema sync fills in the new default (they ask)
        cfg = {"modules": {"settings": {"scheduler": {
            "blocked_modules": ["host_shell", "shell", "file_manager", "http", "scheduler"]}}}}
        core.config.migrate_blocked_modules(cfg)
        self.assertEqual(cfg["modules"]["settings"]["scheduler"], {})
        # a list the admin changed: those modules stay blocked, the rest of the default asks
        cfg = {"modules": {"settings": {"scheduler": {"blocked_modules": ["HTTP", "mail"]}}}}
        core.config.migrate_blocked_modules(cfg)
        self.assertEqual(cfg["modules"]["settings"]["scheduler"]["approval_policy"], {
            "host_shell": "ask", "shell": "ask", "file_manager": "ask", "http": "block", "scheduler": "ask",
            "mail": "block"})
        self.assertNotIn("blocked_modules", cfg["modules"]["settings"]["scheduler"])
        # a policy already there wins; the old key still goes
        cfg = {"modules": {"settings": {"scheduler": {"blocked_modules": ["mail"],
                                                      "approval_policy": {"http": "allow"}}}}}
        core.config.migrate_blocked_modules(cfg)
        self.assertEqual(cfg["modules"]["settings"]["scheduler"], {"approval_policy": {"http": "allow"}})
        for broken in ({}, None, {"modules": {"settings": {"scheduler": None}}},
                       {"modules": {"settings": {"scheduler": {"blocked_modules": "http"}}}}):
            core.config.migrate_blocked_modules(broken)

    def test_moved_setting_is_never_lost(self):
        # an empty `meetings:` section loads as None: the value moves into it
        cfg = {
            "channels": {"settings": {"webui": {"stt_diarize_meetings": True}}},
            "modules": {"settings": {"meetings": None}},
        }
        core.config.move_setting_keys(cfg)
        self.assertIs(cfg["modules"]["settings"]["meetings"]["stt_diarize_meetings"], True)
        self.assertNotIn("stt_diarize_meetings", cfg["channels"]["settings"]["webui"])

        # a section that isn't a mapping can't take it: the old key stays put
        cfg = {
            "channels": {"settings": {"webui": {"stt_diarize_meetings": True}}},
            "modules": {"settings": "broken"},
        }
        core.config.move_setting_keys(cfg)
        self.assertIs(cfg["channels"]["settings"]["webui"]["stt_diarize_meetings"], True)

    def test_voice_enabled_defaults_in_when_missing_but_user_false_wins(self):
        # A post-migration global config may have an api section that predates
        # voice_enabled; the per-user api section can be just as incomplete.
        data = copy.deepcopy(SCHEMA)
        data["api"] = {"url": "http://example:5002/v1", "key": "k"}
        with open(self.cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f)
        core.config.load(self.cfg)
        self.assertIn("api", core.config.config)
        self.assertNotIn("voice_enabled", core.config.config["api"])

        def fake_data_path(subpath=None, user=None):
            base = os.path.join(self.tmp, user) if user else self.tmp
            return os.path.join(base, subpath) if subpath else base

        for name, user_api in (
            ("alice", {"url": "http://alice:5002/v1"}),
            ("bob", {"voice_enabled": False}),
        ):
            user_dir = os.path.join(self.tmp, name)
            os.makedirs(user_dir)
            with open(os.path.join(user_dir, "config.json"), "w", encoding="utf-8") as f:
                json.dump({"api": user_api}, f)

        with open(os.path.join(self.tmp, "alice", "config.json"), encoding="utf-8") as f:
            self.assertNotIn("voice_enabled", json.load(f)["api"])

        cache = getattr(core.config.load_user_config, "_cache", {})
        cache.clear()
        self.addCleanup(cache.clear)

        with mock.patch.object(core, "get_data_path", side_effect=fake_data_path):
            for name, expected in (("alice", True), ("bob", False)):
                token = core.current_user.set(name)
                try:
                    self.assertIs(core.config.get("api", "voice_enabled"), expected)
                finally:
                    core.current_user.reset(token)

    def test_strip_ignores_missing_or_non_dict_sections(self):
        core.config.strip_retired_keys({})
        core.config.strip_retired_keys({"api": None})
        core.config.strip_retired_keys(None)


class PreloadedModulesUpgradeTest(RetiredKeysTest):
    """model.preloaded_modules still at an old default gets the new one (docs added)"""
    OLD = ["identity", "memory", "scheduler", "web_search", "web_reader"]

    def test_global_old_default_gets_docs(self):
        data = copy.deepcopy(SCHEMA)
        data["model"] = {"preloaded_modules": list(self.OLD)}
        with open(self.cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(data, f)

        core.config.load(self.cfg)

        with open(self.cfg, encoding="utf-8") as f:
            saved = yaml.safe_load(f)
        self.assertEqual(saved["model"]["preloaded_modules"], core.config.PRELOADED_MODULES)
        self.assertIn("docs", saved["model"]["preloaded_modules"])

    def test_per_user_old_default_in_any_order_gets_docs(self):
        data = {"model": {"preloaded_modules": list(reversed(self.OLD))}}
        core.config.upgrade_default_values(data)
        self.assertEqual(data["model"]["preloaded_modules"], core.config.PRELOADED_MODULES)

    def test_a_custom_list_is_kept(self):
        for custom in (["identity", "memory"], self.OLD + ["coder"], []):
            data = {"model": {"preloaded_modules": list(custom)}}
            core.config.upgrade_default_values(data)
            self.assertEqual(data["model"]["preloaded_modules"], custom)


if __name__ == "__main__":
    unittest.main(verbosity=2)
