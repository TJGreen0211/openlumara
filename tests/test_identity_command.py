"""
Self-contained unit test for `/identity set` and command argument parsing.

Loads the real core/module.py (command decorator + registry), core/commands.py (parser + dispatcher)
and modules/identity/module.py on top of a stand-in `core` package, then checks that:

  * `/identity set <text>` stores the text exactly as typed: newlines, quotes and apostrophes intact
  * `/identity` shows the stored text (not a python list repr)
  * commands with an unbalanced quote ("don't") are still parsed as commands instead of being
    dropped and sent to the AI as a normal message
  * commands without raw_args still receive the usual shell-split list

Run:  venv\\Scripts\\python tests/test_identity_command.py
"""
import asyncio
import importlib.util
import os
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


class _StorageList(list):
    def load(self):
        pass

    def save(self):
        pass


_core = types.ModuleType("core")
_core_config = types.ModuleType("core.config")
_core_config.get = lambda *keys, default=None: {"cmd_prefix": "/"} if keys == ("core",) else default
_core_storage = types.ModuleType("core.storage")
_core_storage.StorageList = _StorageList
_core.config = _core_config
_core.storage = _core_storage
sys.modules["core"] = _core
sys.modules["core.config"] = _core_config
sys.modules["core.storage"] = _core_storage


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


module_mod = _load("core.module", ("core", "module.py"))
_core.module = module_mod
commands_mod = _load("core.commands", ("core", "commands.py"))
identity_mod = _load("ol_identity_under_test", ("modules", "identity", "module.py"))


class _Echo(module_mod.Module):
    """module with a normal (shell-split) command, to check old behaviour is unchanged"""

    @module_mod.command("echoargs")
    async def echoargs(self, args):
        return args


def _instance(cls, store, config=None):
    # skip Module.__init__ (needs the real app); give the module just what these commands use
    inst = object.__new__(cls)
    inst._identity_cache = {}
    inst.user_storage = lambda *a, **k: store
    inst.config = dict(config or {})
    inst.channel = None
    return inst


def run(coro):
    return asyncio.run(coro)


class IdentityCommandTest(unittest.TestCase):
    def setUp(self):
        self.store = _StorageList()
        modules = {"identity": _instance(identity_mod.Identity, self.store), "echo": _instance(_Echo, None)}
        self.commands = object.__new__(commands_mod.Commands)
        self.commands.channel = types.SimpleNamespace(
            manager=types.SimpleNamespace(modules=modules),
            log_error=lambda *a: None,
        )

    def send(self, text):
        return run(self.commands._process_input(text))

    def test_set_keeps_newlines_and_apostrophes(self):
        text = 'You are a personal AI assistant.\n\nHow you work:\n- Don\'t guess.\n- Say "I don\'t know".'
        self.assertEqual(self.send(f"/identity set {text}"), "identity set!")
        self.assertEqual("\n".join(self.store), text)

    def test_show_returns_text(self):
        self.send("/identity set Line one.\nLine two.")
        self.assertEqual(self.send("/identity"), "Line one.\nLine two.")

    def test_show_when_empty(self):
        self.assertEqual(self.send("/identity"), "You have not yet set up an identity.")

    def test_set_without_text_shows_usage(self):
        self.assertIn("usage", self.send("/identity set   "))
        self.assertEqual(len(self.store), 0)

    def test_clear(self):
        self.send("/identity set something")
        self.assertEqual(self.send("/identity clear"), "identity cleared.")
        self.assertEqual("\n".join(self.store).strip(), "")

    def test_ai_can_set_but_not_clear_the_identity(self):
        # @core.module.tool methods become AI tools (tool_loader.register_module); the model used to
        # wipe identities on its own with identity_clear, so clearing is /identity clear only
        tools = {name for name, attr in vars(identity_mod.Identity).items()
                 if getattr(attr, "_is_tool", False) and not getattr(attr, "_is_command", False)}
        self.assertEqual(tools, {"set"})
        self.assertIn("explicitly asks", identity_mod.Identity.set.__doc__)

    def test_subcommand_is_case_insensitive_and_unknown_rejected(self):
        self.assertEqual(self.send("/identity SET hi"), "identity set!")
        self.assertEqual(self.send("/identity bogus"), "invalid argument")

    def test_unbalanced_quote_is_still_a_command(self):
        prefix, cmd, args = run(self.commands._extract_cmd("/echoargs don't stop"))
        self.assertEqual((prefix, cmd, args), ("/", "echoargs", ["don't", "stop"]))

    def test_normal_commands_still_get_shell_split_list(self):
        self.assertEqual(self.send('/echoargs a "b c" d'), ["a", "b c", "d"])

    def test_no_identity_and_no_default_gives_no_prompt(self):
        self.assertIsNone(run(self.identity.on_system_prompt()))

    @property
    def identity(self):
        return self.commands.channel.manager.modules["identity"]


DEFAULT = "You are TJ-GPT.\n\nHow you work:\n- Search first."


class DefaultIdentityTest(unittest.TestCase):
    def setUp(self):
        self.store = _StorageList()
        self.identity = _instance(identity_mod.Identity, self.store, {"default_identity": f"  {DEFAULT}\n"})
        self.commands = object.__new__(commands_mod.Commands)
        self.commands.channel = types.SimpleNamespace(
            manager=types.SimpleNamespace(modules={"identity": self.identity}),
            log_error=lambda *a: None,
        )

    def send(self, text):
        return run(self.commands._process_input(text))

    def prompt(self):
        return run(self.identity.on_system_prompt())

    def test_default_used_when_user_has_none(self):
        self.assertEqual(self.prompt(), DEFAULT)

    def test_default_used_after_legacy_clear(self):
        # older clear() left a single blank line behind
        self.store.append("")
        self.assertEqual(self.prompt(), DEFAULT)

    def test_own_identity_overrides_default(self):
        self.send("/identity set You are someone else.")
        self.assertEqual(self.prompt(), "You are someone else.")

    def test_clear_returns_to_default(self):
        self.send("/identity set You are someone else.")
        self.assertEqual(self.send("/identity clear"), "identity reset to the default.")
        self.assertEqual(self.prompt(), DEFAULT)

    def test_show_labels_default(self):
        self.assertEqual(self.send("/identity"), f"(using the default identity)\n{DEFAULT}")

    def test_clear_help_mentions_default(self):
        self.assertIn("default", identity_mod.Identity.cmd_set._command_description["clear"])

    def test_ai_set_tool_overrides_default(self):
        run(self.identity.set("You are TJ-GPT, but more formal."))
        self.assertEqual(self.prompt(), "You are TJ-GPT, but more formal.")

    def test_no_identity_in_character_chats(self):
        chat = types.SimpleNamespace(get=lambda key: {"character": "bob"})
        self.identity.channel = types.SimpleNamespace(context=types.SimpleNamespace(chat=chat))
        self.assertIsNone(self.prompt())


if __name__ == "__main__":
    unittest.main()
