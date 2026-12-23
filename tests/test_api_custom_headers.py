"""
api.custom_headers go to the API as HTTP headers, through the OpenAI SDK's extra_headers.
Custom fields are top-level create() arguments, so a header name put there (for example
X-Radiance-Cache) made create() fail with "unexpected keyword argument".

Run:  venv\\Scripts\\python tests\\test_api_custom_headers.py
"""
import asyncio
import importlib.util
import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_config = {"api": {}, "model": {"name": "test-model"}}


def _get(section, key=None, default=None):
    # like core.config.get: get("api", {}) is a section with a default, get("model", "name") a key
    if key is None or isinstance(key, dict):
        return _config.get(section, key if key is not None else default)
    value = _config.get(section, {})
    return value.get(key, default) if isinstance(value, dict) else default


_core = types.ModuleType("core")
_core.config = types.SimpleNamespace(get=_get)
_core.debug = False
sys.modules["core"] = _core

_spec = importlib.util.spec_from_file_location("ol_api_headers_under_test", os.path.join(ROOT, "core", "api.py"))
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)


def sent_request(api_config):
    """the keyword arguments _request() gives the SDK's create()"""
    _config["api"] = api_config
    seen = {}

    async def create(**kwargs):
        seen.update(kwargs)
        return "response"

    client = api.APIClient(types.SimpleNamespace(log=lambda *a: None))

    async def connected():
        return True

    client.attempt_connect = connected
    client._AI = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create)))
    result = asyncio.run(client._request([{"role": "user", "content": "x"}]))
    assert result == "response", result
    return seen


class CustomHeadersTest(unittest.TestCase):
    def test_headers_are_sent_as_extra_headers(self):
        seen = sent_request({"custom_headers": {"X-Radiance-Cache": "on"}})
        self.assertEqual(seen["extra_headers"], {"X-Radiance-Cache": "on"})
        self.assertNotIn("X-Radiance-Cache", seen)

    def test_no_headers_sends_no_extra_headers(self):
        self.assertNotIn("extra_headers", sent_request({}))
        self.assertNotIn("extra_headers", sent_request({"custom_headers": {}}))

    def test_yaml_values_become_header_strings(self):
        seen = sent_request({"custom_headers": {"X-On": True, "X-Off": False, "X-Ttl": 60, "X-None": None, " ": "x"}})
        self.assertEqual(seen["extra_headers"], {"X-On": "true", "X-Off": "false", "X-Ttl": "60"})

    def test_a_setting_that_is_not_a_map_is_ignored(self):
        self.assertNotIn("extra_headers", sent_request({"custom_headers": "X-Radiance-Cache: on"}))

    def test_custom_fields_still_go_in_the_request(self):
        seen = sent_request({"custom_fields": {"top_p": 0.9}, "custom_headers": {"X-A": "1"}})
        self.assertEqual(seen["top_p"], 0.9)
        self.assertEqual(seen["extra_headers"], {"X-A": "1"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
