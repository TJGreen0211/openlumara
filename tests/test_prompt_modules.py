"""
Self-contained unit tests for the system-prompt output of several modules:

  * modules/lists/module.py         - lists stay out of the prompt by default, max_pinned_lists only counts
                               pinned lists, lists_index / lists_get help the model find lists on demand
  * modules/writing_style/module.py - prose guidelines: on by default, custom override, skipped when another
                               style setting asks for a different way of writing
  * modules/models/module.py        - "Current model" line, respects insert_current_model_into_system_prompt
  * modules/channel/module.py       - tutorial text is dedented, non-chat channels (logger) are hidden
  * modules/chats/module.py         - category list comes with usage guidance

Like the other tests, it injects stand-in `core` modules into sys.modules so the app is never bootstrapped.

Run:  venv\\Scripts\\python tests/test_prompt_modules.py
"""
import asyncio
import importlib.util
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # modules import channels.webui.api for their WebUI routes

# ---------------------------------------------------------------------------
# fake core
# ---------------------------------------------------------------------------
_state = {"channels_enabled": [], "channel_name": "webui", "dynamic_tool_loading": True}


class _Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)

    def to_dict(self):
        return dict(self)


class _Store(dict):
    def save(self):
        pass


class _FakeModule:
    def __init__(self, config=None, manager=None, channel=None, store=None):
        # start from each setting's declared default, like the real config sync does
        defaults = {k: v.get("default") for k, v in getattr(self, "settings", {}).items()}
        defaults.update(config or {})
        self.config = _Cfg(defaults)
        self.manager = manager
        self.channel = channel
        self.disabled_tools = []
        self._store = store if store is not None else _Store()
        self._data_cache = {}  # normally set in Lists.on_ready()

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}

    def user_storage(self, name, type, cache, storage_cls):
        return self._store

    def log(self, category, message):
        pass


def _command(name, help=None):
    return lambda func: func


def _fake_config_get(*keys, default=None):
    if keys == ("channels", "enabled"):
        return _state["channels_enabled"]
    if keys == ("model", "dynamic_tool_loading"):
        return _state["dynamic_tool_loading"]
    return default


def _tool(func=None, bypass_timeout=False):
    """stand-in for core.module.tool (@core.module.tool marks AI tools)"""
    def decorator(f):
        f._is_tool = True
        f._bypass_timeout = bypass_timeout
        return f
    return decorator(func) if func is not None else decorator


_core = types.ModuleType("core")
_core.get_path = lambda path: os.path.join(ROOT, path)
_core_config = types.ModuleType("core.config")
_core_config.get = _fake_config_get
_core_module = types.ModuleType("core.module")
_core_module.Module = _FakeModule
_core_module.command = _command
_core_module.tool = _tool
_core_modules = types.ModuleType("core.modules")
_core_modules.get_name = lambda obj: _state["channel_name"]
_core_storage = types.ModuleType("core.storage")
_core_storage.StorageDict = _Store

_core.config = _core_config
_core.module = _core_module
_core.modules = _core_modules
_core.storage = _core_storage
for _name, _mod in {"core": _core, "core.config": _core_config, "core.module": _core_module,
                    "core.modules": _core_modules, "core.storage": _core_storage}.items():
    sys.modules[_name] = _mod


def _load(filename):
    spec = importlib.util.spec_from_file_location(f"ol_{filename}_under_test",
                                                  os.path.join(ROOT, "modules", filename, "module.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lists_mod = _load("lists")
style_mod = _load("writing_style")
models_mod = _load("models")
channel_mod = _load("channel")
chats_mod = _load("chats")
coder_mod = _load("coder")
docs_mod = _load("docs")


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# lists
# ---------------------------------------------------------------------------
def _lists_store():
    return _Store({
        "Projects": {
            "Big plan": {"items": [f"step {i}" for i in range(50)], "pinned": True},
            "Side idea": {"items": ["one"], "pinned": False},
        },
        "Shopping": {
            "Groceries": {"items": ["milk", "eggs"], "pinned": True},
            "Empty": {"items": [], "pinned": True},
        },
    })


class ListsTest(unittest.TestCase):
    def test_lists_stay_out_of_prompt_by_default(self):
        mod = lists_mod.Lists(store=_lists_store())
        self.assertIsNone(run(mod.on_system_prompt()))

    def test_stale_insert_system_prompt_key_is_ignored(self):
        # configs written while the old insert_system_prompt key defaulted to True still carry it
        mod = lists_mod.Lists(config={"insert_system_prompt": True}, store=_lists_store())
        self.assertIsNone(run(mod.on_system_prompt()))
        self.assertNotIn("insert_system_prompt", lists_mod.Lists.settings)

    def test_max_pinned_counts_only_pinned_lists(self):
        mod = lists_mod.Lists(config={"pinned_lists_in_prompt": True, "max_pinned_lists": 1}, store=_lists_store())
        prompt = run(mod.on_system_prompt())
        # Shopping is visited first (reversed order): Groceries takes the single pinned slot
        self.assertIn("- milk", prompt)
        # the second pinned list is past the cap, so only its name is listed
        self.assertNotIn("step 0", prompt)
        self.assertIn("Big plan", prompt)
        self.assertIn("Side idea", prompt)
        # empty lists are skipped entirely
        self.assertNotIn("Empty", prompt)

    def test_all_pinned_lists_shown_under_cap(self):
        mod = lists_mod.Lists(config={"pinned_lists_in_prompt": True, "max_pinned_lists": 10}, store=_lists_store())
        prompt = run(mod.on_system_prompt())
        self.assertIn("- step 49", prompt)
        self.assertIn("- eggs", prompt)

    def test_index_lists_names_counts_and_pins(self):
        mod = lists_mod.Lists(store=_lists_store())
        result = run(mod.index())
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["content"]["Projects"], ["Big plan (50 items, pinned)", "Side idea (1 item)"])
        self.assertIn("Empty (0 items, pinned)", result["content"]["Shopping"])

    def test_index_with_no_lists(self):
        mod = lists_mod.Lists(store=_Store())
        self.assertEqual(run(mod.index())["content"], "the user has no lists yet")

    def test_get_unknown_list_returns_error_with_index(self):
        mod = lists_mod.Lists(store=_lists_store())
        result = run(mod.get("Projects", "big plan"))
        self.assertEqual(result["status"], "error")
        self.assertIn("Big plan (50 items, pinned)", result["content"]["available_lists"]["Projects"])

    def test_get_known_list(self):
        mod = lists_mod.Lists(store=_lists_store())
        self.assertEqual(run(mod.get("Shopping", "Groceries"))["content"], ["milk", "eggs"])


# ---------------------------------------------------------------------------
# writing style
# ---------------------------------------------------------------------------
class WritingStyleTest(unittest.TestCase):
    def test_prose_guidelines_on_by_default(self):
        prompt = run(style_mod.WritingStyle().on_system_prompt())
        self.assertEqual(prompt, style_mod.PROSE_GUIDELINES)

    def test_prose_guidelines_can_be_disabled(self):
        mod = style_mod.WritingStyle(config={"prose_guidelines": False})
        self.assertIsNone(run(mod.on_system_prompt()))

    def test_custom_prose_guidelines_replace_builtin(self):
        mod = style_mod.WritingStyle(config={"custom_prose_guidelines": "  Be brief.  "})
        self.assertEqual(run(mod.on_system_prompt()), "Be brief.")

    def test_blank_custom_falls_back_to_builtin(self):
        mod = style_mod.WritingStyle(config={"custom_prose_guidelines": "   "})
        self.assertEqual(run(mod.on_system_prompt()), style_mod.PROSE_GUIDELINES)

    def test_guidelines_combine_with_compatible_constraints(self):
        mod = style_mod.WritingStyle(config={"writing_style": "formal", "writing_flair": "default",
                                             "forbid_tables": True})
        prompt = run(mod.on_system_prompt())
        self.assertTrue(prompt.startswith("- Style: Very formal/Business.\n- No tables"))
        self.assertTrue(prompt.endswith(style_mod.PROSE_GUIDELINES))

    def test_guidelines_skipped_when_style_contradicts_them(self):
        for config in ({"writing_style": "chat with slang"},
                       {"writing_flair": "pirate"},
                       {"vocabulary_level": "poetic"}):
            with self.subTest(config=config):
                prompt = run(style_mod.WritingStyle(config=config).on_system_prompt())
                self.assertNotIn("conversational replies", prompt)

    def test_builtin_guidelines_have_no_em_dash(self):
        self.assertNotIn("—", style_mod.PROSE_GUIDELINES)

    def test_no_wrap_up_rule(self):
        self.assertNotIn("wrap-up", style_mod.PROSE_GUIDELINES)
        self.assertIn("most to least important", style_mod.PROSE_GUIDELINES)

    def test_header(self):
        self.assertEqual(style_mod.WritingStyle.header, "Writing style")


# ---------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------
class _FakeAPI:
    def __init__(self, model="tj-gpt-flash", models=None):
        self.model = model
        self.models = models or []

    def get_model(self):
        return self.model

    async def list_models(self):
        return self.models


class ModelsTest(unittest.TestCase):
    def _mod(self, config=None, api=None):
        mod = models_mod.Models(config=config, manager=types.SimpleNamespace(API=api or _FakeAPI()))
        mod.models = None
        return mod

    def test_current_model_line(self):
        self.assertEqual(run(self._mod().on_system_prompt()), "Current model: tj-gpt-flash")
        self.assertFalse(getattr(self._mod(), "header", None))

    def test_current_model_setting_off(self):
        mod = self._mod(config={"insert_current_model_into_system_prompt": False})
        self.assertIsNone(run(mod.on_system_prompt()))

    def test_no_model_configured(self):
        self.assertIsNone(run(self._mod(api=_FakeAPI(model=None)).on_system_prompt()))

    def test_available_models(self):
        mod = self._mod(config={"insert_available_models_into_system_prompt": True},
                        api=_FakeAPI(models=["a", "b"]))
        self.assertEqual(run(mod.on_system_prompt()),
                         "Current model: tj-gpt-flash\nModels you can switch to with models_switch: a, b")


# ---------------------------------------------------------------------------
# channel
# ---------------------------------------------------------------------------
def _fake_channel(character=None, categories=()):
    chat = types.SimpleNamespace(get=lambda key: {"character": character} if key == "metadata" else None,
                                 get_categories=lambda: list(categories))
    return types.SimpleNamespace(context=types.SimpleNamespace(chat=chat))


class ChannelTest(unittest.TestCase):
    def setUp(self):
        _state["channels_enabled"] = ["cli", "logger", "webui"]
        _state["channel_name"] = "webui"

    def test_logger_hidden_from_available_channels(self):
        prompt = run(channel_mod.Channel(channel=_fake_channel()).on_system_prompt())
        self.assertIn("Available channels: cli, webui", prompt)
        self.assertNotIn("logger", prompt)

    def test_tutorial_text_is_dedented(self):
        prompt = run(channel_mod.Channel(channel=_fake_channel()).on_system_prompt())
        tutorial = prompt.split("Instructions for the user:\n", 1)[1]
        for line in tutorial.splitlines():
            self.assertFalse(line.startswith(" "), repr(line))

    def test_tutorial_can_be_disabled(self):
        mod = channel_mod.Channel(config={"enable_tutorial_prompts": False}, channel=_fake_channel())
        self.assertNotIn("Instructions for the user", run(mod.on_system_prompt()))

    def test_no_prompt_in_character_chats(self):
        self.assertIsNone(run(channel_mod.Channel(channel=_fake_channel(character="x")).on_system_prompt()))


# ---------------------------------------------------------------------------
# chats
# ---------------------------------------------------------------------------
class ChatsTest(unittest.TestCase):
    def test_categories_with_guidance(self):
        mod = chats_mod.Chats(channel=_fake_channel(categories=["general", "Work", "Work:sub", ""]))
        prompt = run(mod.on_system_prompt())
        self.assertTrue(prompt.startswith("Chat categories: general, Work\n"))
        self.assertIn("chats_organize", prompt)
        # chats_organize renames the chat and resets its tags, so it must only run when the user asks
        self.assertIn("When the user asks you to organize this chat", prompt)
        self.assertNotIn("clearly belongs", prompt)

    def test_single_category_gives_no_prompt(self):
        mod = chats_mod.Chats(channel=_fake_channel(categories=["general"]))
        self.assertIsNone(run(mod.on_system_prompt()))


# ---------------------------------------------------------------------------
# coder
# ---------------------------------------------------------------------------
class CoderTest(unittest.TestCase):
    def setUp(self):
        _state["dynamic_tool_loading"] = True

    def _mod(self, config=None):
        # sandbox listing needs the real data folder layout; test_site_media covers that
        cfg = {"insert_sandbox_paths_into_system_prompt": False}
        cfg.update(config or {})
        return coder_mod.Coder(config=cfg)

    def test_prompt_is_short_and_uses_real_tool_names(self):
        prompt = run(self._mod().on_system_prompt())
        self.assertIn('tools_load("coder")', prompt)
        self.assertIn("coder_read_template", prompt)
        self.assertIn("should see in the WebUI, show it with coder_open_preview", prompt)
        for gone in ("Live Preview", "Site Media", "object-fit", "media_placeholder"):
            self.assertNotIn(gone, prompt)

    def test_templates_exclude_pycache_and_folders(self):
        templates = run(self._mod()._get_templates())
        self.assertIn("openlumara_module.py", templates)
        self.assertIn("openlumara_channel.py", templates)
        self.assertNotIn("__pycache__", templates)

    def test_missing_template_folder_is_skipped(self):
        mod = self._mod({"template_paths": ["does/not/exist"]})
        self.assertIn("openlumara_module.py", run(mod._get_templates()))

    def test_tools_load_hint_only_with_dynamic_loading(self):
        _state["dynamic_tool_loading"] = False
        self.assertNotIn("tools_load", run(self._mod().on_system_prompt()))

    def test_preview_hint_setting(self):
        prompt = run(self._mod({"show_preview_hint": False}).on_system_prompt())
        self.assertNotIn("coder_open_preview", prompt)
        prompt = run(self._mod({"read-only": True}).on_system_prompt())
        self.assertNotIn("coder_open_preview", prompt)
        self.assertIn("Read-Only Mode", prompt)

    def test_site_guidance_moved_into_tool_docstrings(self):
        self.assertIn("object-fit: cover", coder_mod.Coder.media_placeholder.__doc__)
        self.assertIn("points at the WebUI instead of the site", coder_mod.Coder.media_placeholder.__doc__)
        self.assertIn("call open_preview again", coder_mod.Coder.open_preview.__doc__)
        self.assertIn("own\n        folder", coder_mod.Coder.file_create.__doc__)
        self.assertIn("image or video URL", coder_mod.Coder.media_import_url.__doc__)


# ---------------------------------------------------------------------------
# docs
# ---------------------------------------------------------------------------
class DocsTest(unittest.TestCase):
    def setUp(self):
        _state["dynamic_tool_loading"] = True

    def test_prompt_names_tools_and_when_to_use_them(self):
        prompt = run(docs_mod.Docs().on_system_prompt())
        self.assertIn("docs_list", prompt)
        self.assertIn("docs_read", prompt)
        self.assertIn(": docs", prompt)
        self.assertIn("OpenLumara itself", prompt)
        self.assertIn('tools_load("docs")', prompt)

    def test_no_tools_load_hint_without_dynamic_loading(self):
        _state["dynamic_tool_loading"] = False
        self.assertNotIn("tools_load", run(docs_mod.Docs().on_system_prompt()))

    def test_custom_folders_without_the_openlumara_docs(self):
        prompt = run(docs_mod.Docs(config={"folders": ["~/notes/recipes"]}).on_system_prompt())
        self.assertIn(": recipes", prompt)
        self.assertNotIn("OpenLumara itself", prompt)

    def test_insert_system_prompt_setting_is_respected(self):
        self.assertIsNone(run(docs_mod.Docs(config={"insert_system_prompt": False}).on_system_prompt()))


if __name__ == "__main__":
    unittest.main()
