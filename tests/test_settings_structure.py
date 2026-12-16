"""Schema-only settings fields must render before config.yml contains them."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import channels.webui.settings_structure as settings_structure  # noqa: E402


class SettingsStructureTest(unittest.TestCase):
    def test_a_new_core_field_shows_with_its_default(self):
        structure = settings_structure.build_settings_structure(
            {"api": {"url": "http://example.test/v1"}},
            {},
            {"api": {"settings_schema": {
                "url": {"type": "url", "default": "", "description": "API URL"},
                "key": {"type": "text", "default": "", "description": "A newly added key"},
            }}},
        )
        fields = structure["api"]["settings"]
        self.assertEqual(set(fields), {"url", "key"})
        self.assertEqual(fields["url"]["value"], "http://example.test/v1")
        self.assertEqual(fields["key"]["value"], "")
        self.assertEqual(fields["key"]["description"], "A newly added key")

    def test_a_module_with_no_saved_settings_still_shows_its_schema(self):
        structure = settings_structure.build_settings_structure(
            {"modules": {"enabled": [], "disabled": ["mcp"], "settings": {}}},
            {"mcp": {"description": "MCP", "type": "module", "settings_schema": {
                "http": {"type": "list", "default": [], "description": "Servers"},
                "read_only": {"type": "boolean", "default": True},
                "advanced": {"headers": {"type": "array", "default": []}},
            }}},
            {},
        )
        fields = structure["modules"]["settings"]["mcp"]["value"]
        self.assertEqual(set(fields), {"http", "read_only", "advanced"})
        self.assertEqual(fields["http"]["value"], [])
        self.assertTrue(fields["read_only"]["value"])
        self.assertEqual(fields["advanced"]["settings"]["headers"]["value"], [])

    def test_a_schema_only_item_is_listed_under_its_own_kind_only(self):
        structure = settings_structure.build_settings_structure(
            {
                "modules": {"enabled": [], "disabled": [], "settings": {}},
                "channels": {"enabled": [], "disabled": [], "settings": {}},
            },
            {
                "mcp": {"type": "module", "settings_schema": {"read_only": {"type": "boolean", "default": True}}},
                "telegram": {"type": "channel", "settings_schema": {"token": {"type": "text", "default": ""}}},
                "mine": {"type": "user_module", "settings_schema": {"x": {"type": "text", "default": ""}}},
            },
            {"api": {"settings_schema": {"url": {"type": "url", "default": ""}}}},
        )
        self.assertEqual(list(structure["modules"]["settings"]), ["mcp"])
        self.assertEqual(list(structure["channels"]["settings"]), ["telegram"])

    def test_module_info_says_each_items_kind(self):
        real = settings_structure.core.config.get_module_structure
        settings_structure.core.config.get_module_structure = lambda: {
            "mcp": {"settings": {}, "metadata": {"doc": "", "unsafe": False, "type": "module"}},
            "telegram": {"settings": {}, "metadata": {"doc": "", "unsafe": False, "type": "channel"}},
        }
        try:
            module_info, _ = settings_structure.get_module_info()
        finally:
            settings_structure.core.config.get_module_structure = real
        self.assertEqual(module_info["mcp"]["type"], "module")
        self.assertEqual(module_info["telegram"]["type"], "channel")


if __name__ == "__main__":
    unittest.main()
