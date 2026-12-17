"""
Self-contained tests for the docs module (modules/docs/module.py, the fork's per-user rewrite
of upstream's docs module) and its sidebar panel routes (/api/ext/docs/*):
  - every user has their own docs (data/{username}/docs/); nothing is shared but the bundled
    OpenLumara docs, and the old admin `folders` setting is gone
  - the system prompt lists each doc's name and description only, never its contents
  - a doc added without a description gets one from the AI, unless the user's switch is off;
    an AI failure (error, empty reply, timeout, restart) leaves the first-line fallback
  - upload, describe, rename, delete and the auto-describe switch, and their limits
  - docs_read reads text, Word and long docs in parts; nothing outside a docs folder is reachable
  - docs_save writes the AI's text as a doc, without the coder
  - docs_save_from_chat (a chat file, or any file in a coder sandbox) and docs_copy_to_chat go
    through the coder, only while it's on

Run:  venv\\Scripts\\python tests\\test_docs_module.py
"""
import asyncio
import base64
import contextvars
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
import zipfile
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # the module imports channels.webui.api

TMP = tempfile.mkdtemp(prefix="openlumara_docs_test_")
DATA = os.path.join(TMP, "data")

_state = {"dynamic_tool_loading": True, "preloaded": ["identity", "memory"], "enabled": ["docs", "coder"]}


class _Cfg(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class _FakeModule:
    def __init__(self, config=None, manager=None):
        defaults = {k: v.get("default") for k, v in getattr(self, "settings", {}).items()}
        defaults.update(config or {})
        self.config = _Cfg(defaults)
        self.manager = manager
        self.disabled_tools = []
        self.logged = []

    def result(self, data, success=True):
        return {"status": "success" if success else "error", "content": data}

    def log(self, category, message):
        self.logged.append(message)


def _tool(func=None, bypass_timeout=False, approval=False, reason=""):
    def decorator(f):
        f._is_tool = True
        f._bypass_timeout = bypass_timeout
        return f
    return decorator(func) if func is not None else decorator


def _config_get(*keys, default=None):
    # as the real config.get: a last argument that isn't a key is the default
    if keys and not isinstance(keys[-1], str):
        keys, default = keys[:-1], keys[-1]
    if keys == ("model", "dynamic_tool_loading"):
        return _state["dynamic_tool_loading"]
    if keys == ("model", "preloaded_modules"):
        return _state["preloaded"]
    if keys == ("modules", "enabled"):
        return _state["enabled"]
    return default


class _APIError(Exception):
    pass


_core = types.ModuleType("core")
_core.current_user = contextvars.ContextVar("current_user", default=None)
_core.current_execution = contextvars.ContextVar("current_execution", default=None)
_core.get_path = lambda path: path if os.path.isabs(path) else os.path.join(TMP, path)
_core.detail_error = lambda e: str(e)


def _get_data_path(subpath=None, user=None):
    user = user if user is not None else _core.current_user.get()
    path = os.path.join(DATA, user) if user else DATA
    os.makedirs(path, exist_ok=True)
    return os.path.join(path, subpath) if subpath else path


_core.get_data_path = _get_data_path
_core_config = types.ModuleType("core.config")
_core_config.get = _config_get
_core_module = types.ModuleType("core.module")
_core_module.Module = _FakeModule
_core_module.tool = _tool
_core_storage = types.ModuleType("core.storage")


def _atomic_write(path, content, binary=False):
    with open(path, "wb" if binary else "w", **({} if binary else {"encoding": "utf-8"})) as f:
        f.write(content)


_core_storage.atomic_write = _atomic_write
_core_api = types.ModuleType("core.api")
_core_api.APIError = _APIError
_core.config = _core_config
_core.module = _core_module
_core.storage = _core_storage
_core.api = _core_api
for _name, _mod in {"core": _core, "core.config": _core_config, "core.module": _core_module,
                    "core.storage": _core_storage, "core.api": _core_api}.items():
    sys.modules[_name] = _mod


def _load_tool_loader():
    # the docs prompt takes its tools hint from the real loader (core.tool_loader.tools_hint)
    path = os.path.join(ROOT, "core", "tool_loader.py")
    spec = importlib.util.spec_from_file_location("ol_tool_loader_for_docs", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_core.tool_loader = _load_tool_loader()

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
_write("docs/openlumara/openlumara_index.md", "index")
_write("docs/openlumara/sub/deep/a.txt", "deep file")
_write("docs/secret.txt", "outside the bundled docs")

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGA"
                       "WjR9awAAAABJRU5ErkJggg==")


def _docx(paragraphs):
    body = "".join(f'<w:p><w:r><w:t>{p}</w:t></w:r></w:p>' for p in paragraphs)
    xml = ('<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
           f'wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>')
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", xml)
    return buffer.getvalue()


class _FakeAPI:
    def __init__(self, reply="Brand colors and fonts; use it for anything visual.", fail=None, delay=0):
        self.reply, self.fail, self.delay = reply, fail, delay
        self.prompts = []

    async def send(self, context, **kwargs):
        self.prompts.append(context[0]["content"])
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail == "error":
            return _APIError("model offline")
        if self.fail == "raise":
            raise RuntimeError("connection reset")
        return {"role": "assistant", "content": self.reply}


class _FakeCoder:
    """the coder methods docs uses"""
    def __init__(self):
        self.chat_files = {}
        self.site_media = []

    async def _chat_file_path(self, chat_id, name):
        path = os.path.join(TMP, "chat-files", chat_id, name)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"{name} is not in this chat's files")
        return path

    async def _save_chat_file(self, chat_id, filename, data):
        self.chat_files[(chat_id, filename)] = data
        return {"name": filename, "path": f"chat-files/{chat_id}/{filename}", "sandbox": "coder"}

    async def _get_sandbox_paths(self):
        return ["coder"]

    async def _get_sandbox_subpath(self, sandbox, path):
        if sandbox != "coder":
            raise Exception("That sandbox does not exist")
        return os.path.join(TMP, "sandbox", path)

    async def _save_site_media(self, sandbox, site_folder, filename, data, any_type=False):
        self.site_media.append((sandbox, site_folder, filename, data, any_type))
        return {"name": filename, "path": f"media/{filename}"}


class _Execution:
    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.active = True


def run(coro):
    return asyncio.run(coro)


def failed(result):
    return isinstance(result, dict) and result.get("status") == "error"


def _make(api=None, coder=None, **config):
    manager = types.SimpleNamespace(API=api or _FakeAPI(), modules={"coder": coder} if coder else {})
    docs = docs_mod.Docs(config=config, manager=manager)
    # on_ready never awaits: step it directly, so _make also works inside a running loop
    try:
        docs.on_ready().send(None)
    except StopIteration:
        pass
    return docs


async def _as(user, coro_fn):
    """runs coro_fn() as user, then waits for any description being written"""
    token = _core.current_user.set(user)
    try:
        result = await coro_fn()
    finally:
        _core.current_user.reset(token)
    return result


async def _settle(docs):
    while docs._tasks:
        await asyncio.gather(*list(docs._tasks), return_exceptions=True)


def _upload_body(name, data, description=""):
    return {"name": name, "data": base64.b64encode(data).decode("ascii"), "description": description}


class _Base(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(DATA, ignore_errors=True)
        _state["dynamic_tool_loading"] = True
        _state["preloaded"] = ["identity", "memory"]
        _state["enabled"] = ["docs", "coder"]


class PerUserTest(_Base):
    def test_no_admin_folders_setting(self):
        self.assertNotIn("folders", docs_mod.Docs.settings)

    def test_each_user_has_their_own_docs(self):
        docs = _make()

        async def scenario():
            await _as("alice", lambda: docs._route_upload(body=_upload_body("brand.md", b"# Brand", "Alice's brand")))
            alice = await _as("alice", lambda: docs._route_list(query={"folder": "user"}))
            bob = await _as("bob", lambda: docs._route_list(query={"folder": "user"}))
            bob_prompt = await _as("bob", docs.on_system_prompt)
            bob_read = await _as("bob", lambda: docs.read("user", "brand.md"))
            return alice, bob, bob_prompt, bob_read

        alice, bob, bob_prompt, bob_read = run(scenario())
        self.assertEqual([d["name"] for d in alice["docs"]], ["brand.md"])
        self.assertEqual(bob["docs"], [])
        self.assertNotIn("brand.md", bob_prompt)
        self.assertTrue(failed(bob_read))
        self.assertTrue(os.path.isfile(os.path.join(DATA, "alice", "docs", "brand.md")))

    def test_no_user_uses_the_global_data_folder(self):
        docs = _make()
        run(_as(None, lambda: docs._route_upload(body=_upload_body("cli.md", b"# CLI notes", "notes"))))
        self.assertTrue(os.path.isfile(os.path.join(DATA, "docs", "cli.md")))

    def test_folders_route_lists_the_users_docs_first(self):
        self.assertEqual(run(_make()._route_folders()),
                         [{"id": "user", "label": "My docs"}, {"id": "openlumara", "label": "TJ-GPT"}])


class PromptTest(_Base):
    def test_prompt_has_names_and_descriptions_never_contents(self):
        docs = _make()

        async def scenario():
            await docs._route_upload(body=_upload_body("brand.md", b"# Brand\nPrimary #1A3C5E SECRET_BODY",
                                                       "Colors and fonts; follow for anything visual."))
            return await docs.on_system_prompt()

        prompt = run(_as("alice", scenario))
        self.assertIn("- brand.md: Colors and fonts; follow for anything visual.", prompt)
        self.assertNotIn("SECRET_BODY", prompt)
        self.assertIn('docs_read("user", <name>)', prompt)
        self.assertIn('"openlumara" docs folder', prompt)
        self.assertIn('tools_load("docs")', prompt)

    def test_prompt_caps_the_list(self):
        docs = _make()

        async def scenario():
            for i in range(docs_mod.PROMPT_LIMIT + 3):
                await docs._route_upload(body=_upload_body(f"doc{i:02d}.md", b"text", f"doc {i}"))
            return await docs.on_system_prompt()

        prompt = run(_as("alice", scenario))
        self.assertEqual(prompt.count("\n- doc"), docs_mod.PROMPT_LIMIT)
        self.assertIn('and 3 more: list them all with docs_list("user")', prompt)

    def test_images_and_fonts_mention_the_copy_tool(self):
        docs = _make()
        prompt = run(_as("alice", lambda: _upload_then_prompt(docs, "logo.png", PNG)))
        self.assertIn("- logo.png: PNG image.", prompt)
        self.assertIn("docs_copy_to_chat", prompt)

    def test_without_docs_only_the_openlumara_hint(self):
        prompt = run(_as("alice", _make().on_system_prompt))
        self.assertNotIn("The user's docs", prompt)
        self.assertIn("TJ-GPT itself", prompt)

    def test_no_tools_load_hint_without_dynamic_loading(self):
        _state["dynamic_tool_loading"] = False
        self.assertNotIn("tools_load", run(_as("alice", _make().on_system_prompt)))

    def test_no_tools_load_hint_when_docs_is_preloaded(self):
        _state["preloaded"] = ["identity", "docs"]
        self.assertNotIn("tools_load", run(_as("alice", _make().on_system_prompt)))

    def test_insert_system_prompt_setting_is_respected(self):
        self.assertIsNone(run(_as("alice", _make(insert_system_prompt=False).on_system_prompt)))


async def _upload_then_prompt(docs, name, data, description=""):
    await docs._route_upload(body=_upload_body(name, data, description))
    await _settle(docs)
    return await docs.on_system_prompt()


class DescriptionTest(_Base):
    def _add(self, docs, name, data, description=""):
        async def scenario():
            added = await docs._route_upload(body=_upload_body(name, data, description))
            await _settle(docs)
            listed = await docs._route_list(query={"folder": "user"})
            return added, {d["name"]: d for d in listed["docs"]}
        return run(_as("alice", scenario))

    def test_users_description_is_kept_and_no_ai_call(self):
        api = _FakeAPI()
        _, listed = self._add(_make(api=api), "brand.md", b"# Brand", "My own words")
        self.assertEqual(listed["brand.md"]["description"], "My own words")
        self.assertEqual(listed["brand.md"]["source"], "user")
        self.assertEqual(api.prompts, [])

    def test_ai_writes_a_missing_description(self):
        api = _FakeAPI(reply='"Brand colors and fonts; use it for anything visual."')
        added, listed = self._add(_make(api=api), "brand.md", b"# Brand guide\nPrimary #1A3C5E")
        self.assertTrue(added["pending"])
        self.assertEqual(added["description"], "Brand guide")  # the fallback, until the AI is done
        self.assertEqual(listed["brand.md"]["description"], "Brand colors and fonts; use it for anything visual.")
        self.assertEqual(listed["brand.md"]["source"], "ai")
        self.assertFalse(listed["brand.md"]["pending"])
        self.assertIn("Primary #1A3C5E", api.prompts[0])
        self.assertIn("File name: brand.md", api.prompts[0])

    def test_think_tags_are_dropped_from_the_reply(self):
        api = _FakeAPI(reply="<think>hmm</think>\nPrice list for 2026.")
        _, listed = self._add(_make(api=api), "prices.md", b"# Prices")
        self.assertEqual(listed["prices.md"]["description"], "Price list for 2026.")

    def test_ai_failures_fall_back_to_the_first_line(self):
        for fail, reply in (("error", "x"), ("raise", "x"), (None, "   ")):
            with self.subTest(fail=fail, reply=reply):
                shutil.rmtree(DATA, ignore_errors=True)
                docs = _make(api=_FakeAPI(reply=reply, fail=fail))
                _, listed = self._add(docs, "brand.md", b"\n# Brand guide\nmore")
                self.assertEqual(listed["brand.md"]["description"], "Brand guide")
                self.assertEqual(listed["brand.md"]["source"], "auto")
                self.assertFalse(listed["brand.md"]["pending"])
                self.assertTrue(docs.logged)

    def test_ai_timeout_falls_back(self):
        docs_mod.DESCRIBE_TIMEOUT, saved = 0.05, docs_mod.DESCRIBE_TIMEOUT
        try:
            _, listed = self._add(_make(api=_FakeAPI(delay=1)), "brand.md", b"# Brand guide")
        finally:
            docs_mod.DESCRIBE_TIMEOUT = saved
        self.assertEqual(listed["brand.md"]["description"], "Brand guide")
        self.assertFalse(listed["brand.md"]["pending"])

    def test_switch_off_means_no_ai_call(self):
        api = _FakeAPI()
        docs = _make(api=api)
        run(_as("alice", lambda: docs._route_settings(body={"auto_describe": False})))
        added, listed = self._add(docs, "brand.md", b"# Brand guide")
        self.assertFalse(added["pending"])
        self.assertEqual(listed["brand.md"]["description"], "Brand guide")
        self.assertEqual(api.prompts, [])
        self.assertFalse(run(_as("alice", lambda: docs._route_list(query={"folder": "user"})))["auto_describe"])
        # the switch is the user's own
        self.assertTrue(run(_as("bob", lambda: docs._route_list(query={"folder": "user"})))["auto_describe"])

    def test_files_without_text_get_no_ai_call(self):
        api = _FakeAPI()
        docs = _make(api=api)
        _, listed = self._add(docs, "logo.png", PNG)
        self.assertEqual(listed["logo.png"]["description"], "PNG image.")
        _, listed = self._add(docs, "font.woff2", b"wOF2-not-really")
        self.assertEqual(listed["font.woff2"]["description"], "WOFF2 font.")
        self.assertEqual(api.prompts, [])

    def test_a_pdf_without_text_gets_no_ai_call(self):
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        buffer = io.BytesIO()
        writer.write(buffer)
        api = _FakeAPI()
        docs = _make(api=api)
        _, listed = self._add(docs, "scan.pdf", buffer.getvalue())
        self.assertEqual(listed["scan.pdf"]["description"], "PDF file.")
        self.assertEqual(api.prompts, [])
        read = run(_as("alice", lambda: docs.read("user", "scan.pdf")))
        self.assertTrue(failed(read))
        self.assertIn("no text", read["content"])

    def test_a_description_lost_to_a_restart_falls_back(self):
        docs = _make(api=_FakeAPI(delay=5))

        async def scenario():
            await docs._route_upload(body=_upload_body("brand.md", b"# Brand guide"))
            # a fresh process (after a restart) doesn't know the run that is still going here
            fresh = _make()
            doc = (await fresh._route_list(query={"folder": "user"}))["docs"][0]
            for task in list(docs._tasks):
                task.cancel()
            await asyncio.gather(*list(docs._tasks), return_exceptions=True)
            return doc

        doc = run(_as("alice", scenario))
        self.assertFalse(doc["pending"])
        self.assertEqual(doc["description"], "Brand guide")

    def test_a_description_typed_meanwhile_wins(self):
        docs = _make(api=_FakeAPI(delay=0.05))

        async def scenario():
            await docs._route_upload(body=_upload_body("brand.md", b"# Brand guide"))
            await docs._route_describe(body={"name": "brand.md", "description": "Typed by me"})
            await _settle(docs)
            return (await docs._route_list(query={"folder": "user"}))["docs"][0]

        doc = run(_as("alice", scenario))
        self.assertEqual((doc["description"], doc["source"]), ("Typed by me", "user"))

    def test_write_with_ai_replaces_the_description(self):
        api = _FakeAPI(reply="A fresh description.")
        docs = _make(api=api)

        async def scenario():
            await docs._route_upload(body=_upload_body("brand.md", b"# Brand guide", "old"))
            await docs._route_describe(body={"name": "brand.md", "ai": True})
            await _settle(docs)
            return (await docs._route_list(query={"folder": "user"}))["docs"][0]

        doc = run(_as("alice", scenario))
        self.assertEqual((doc["description"], doc["source"]), ("A fresh description.", "ai"))

    def test_files_added_by_hand_get_a_fallback(self):
        folder = os.path.join(DATA, "alice", "docs")
        os.makedirs(folder)
        with open(os.path.join(folder, "notes.txt"), "w", encoding="utf-8") as f:
            f.write("\n\nMeeting notes for March\n")
        listed = run(_as("alice", lambda: _make()._route_list(query={"folder": "user"})))
        self.assertEqual(listed["docs"][0]["description"], "Meeting notes for March")

    def test_long_descriptions_are_clipped(self):
        _, listed = self._add(_make(), "a.md", b"x", "word " * 100)
        self.assertLessEqual(len(listed["a.md"]["description"]), docs_mod.DESCRIPTION_LIMIT)


class ManageRoutesTest(_Base):
    def test_upload_names_never_overwrite(self):
        docs = _make()

        async def scenario():
            first = await docs._route_upload(body=_upload_body("brand.md", b"one", "1"))
            second = await docs._route_upload(body=_upload_body("../brand.md", b"two", "2"))
            return first, second

        first, second = run(_as("alice", scenario))
        self.assertEqual((first["name"], second["name"]), ("brand.md", "brand-2.md"))

    def test_upload_limits(self):
        docs = _make(max_file_size_mb=1)

        async def scenario():
            big = await docs._route_upload(body=_upload_body("big.bin", b"x" * (1024 * 1024 + 10)))
            bad = await docs._route_upload(body={"name": "x.md", "data": "not base64!!"})
            empty = await docs._route_upload(body={"name": "x.md", "data": ""})
            return big, bad, empty

        for result in run(_as("alice", scenario)):
            self.assertTrue(failed(result), result)

    def test_rename_keeps_the_description_and_extension(self):
        docs = _make()

        async def scenario():
            await docs._route_upload(body=_upload_body("brand.md", b"x", "Mine"))
            await docs._route_upload(body=_upload_body("other.md", b"y", "Other"))
            renamed = await docs._route_rename(body={"name": "brand.md", "new_name": "brand guide"})
            clash = await docs._route_rename(body={"name": "other.md", "new_name": "brand guide.md"})
            empty = await docs._route_rename(body={"name": "other.md", "new_name": "  "})
            escape = await docs._route_rename(body={"name": "../secret.txt", "new_name": "x"})
            listed = await docs._route_list(query={"folder": "user"})
            return renamed, clash, empty, escape, {d["name"]: d["description"] for d in listed["docs"]}

        renamed, clash, empty, escape, listed = run(_as("alice", scenario))
        self.assertEqual(renamed, {"name": "brand guide.md"})
        self.assertTrue(failed(clash))
        self.assertTrue(failed(empty))
        self.assertTrue(failed(escape))
        self.assertEqual(listed, {"brand guide.md": "Mine", "other.md": "Other"})

    def test_file_and_base64_work_runs_off_the_event_loop(self):
        docs = _make()
        real_to_thread = asyncio.to_thread
        ran = []

        async def to_thread(fn, *args, **kwargs):
            ran.append(getattr(fn, "__name__", repr(fn)))
            return await real_to_thread(fn, *args, **kwargs)

        async def scenario():
            await docs._route_upload(body=_upload_body("logo.png", PNG, "d"))
            ran.clear()
            await docs._route_upload(body=_upload_body("brand.md", b"x", "d"))
            uploaded = list(ran)
            ran.clear()
            await docs._route_download(query={"name": "logo.png"})
            downloaded = list(ran)
            ran.clear()
            await docs._route_read(query={"folder": "user", "path": "logo.png"})
            return uploaded, downloaded, list(ran)

        with mock.patch.object(docs_mod.asyncio, "to_thread", side_effect=to_thread):
            uploaded, downloaded, previewed = run(_as("alice", scenario))
        self.assertIn("b64decode", uploaded)
        self.assertIn("_read_base64", downloaded)
        self.assertIn("_read_base64", previewed)

    def test_a_case_only_rename_works(self):
        docs = _make()

        async def scenario():
            await docs._route_upload(body=_upload_body("Brand.md", b"mine", "Mine"))
            renamed = await docs._route_rename(body={"name": "Brand.md", "new_name": "brand.md"})
            listed = await docs._route_list(query={"folder": "user"})
            return renamed, {d["name"]: d["description"] for d in listed["docs"]}

        renamed, listed = run(_as("alice", scenario))
        self.assertEqual(renamed, {"name": "brand.md"})
        self.assertEqual(listed, {"brand.md": "Mine"})

    def test_a_case_only_rename_never_replaces_another_doc(self):
        docs = _make()
        folder = os.path.join(DATA, "alice", "docs")

        async def scenario():
            await docs._route_upload(body=_upload_body("Brand.md", b"mine", "Mine"))
            if os.path.exists(os.path.join(folder, "brand.md")):
                # a case-insensitive disk (windows) has one file: make "brand.md" another doc,
                # as it is on linux
                with mock.patch.object(docs_mod.os.path, "samefile", return_value=False):
                    return await docs._route_rename(body={"name": "Brand.md", "new_name": "brand.md"})
            await docs._route_upload(body=_upload_body("brand.md", b"other", "Other"))
            return await docs._route_rename(body={"name": "Brand.md", "new_name": "brand.md"})

        clash = run(_as("alice", scenario))
        self.assertTrue(failed(clash), clash)
        self.assertIn("already a doc", clash["content"])
        with open(os.path.join(folder, "Brand.md"), "rb") as f:
            self.assertEqual(f.read(), b"mine")

    def test_delete(self):
        docs = _make()

        async def scenario():
            await docs._route_upload(body=_upload_body("brand.md", b"x", "Mine"))
            deleted = await docs._route_delete(body={"name": "brand.md"})
            missing = await docs._route_delete(body={"name": "brand.md"})
            listed = await docs._route_list(query={"folder": "user"})
            return deleted, missing, listed

        deleted, missing, listed = run(_as("alice", scenario))
        self.assertEqual(deleted, {"deleted": "brand.md"})
        self.assertTrue(failed(missing))
        self.assertEqual(listed["docs"], [])
        with open(os.path.join(DATA, "alice", "docs", docs_mod.INDEX_FILE), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["files"], {})

    def test_read_and_download_for_the_viewer(self):
        docs = _make()

        async def scenario():
            await docs._route_upload(body=_upload_body("brand.md", b"# Brand", "d"))
            await docs._route_upload(body=_upload_body("logo.png", PNG, "d"))
            await docs._route_upload(body=_upload_body("font.woff2", b"wOF2", "d"))
            return (await docs._route_read(query={"folder": "user", "path": "brand.md"}),
                    await docs._route_read(query={"folder": "user", "path": "logo.png"}),
                    await docs._route_read(query={"folder": "user", "path": "font.woff2"}),
                    await docs._route_download(query={"name": "logo.png"}))

        text, image, font, download = run(_as("alice", scenario))
        self.assertEqual((text["kind"], text["content"], text["markdown"]), ("text", "# Brand", True))
        self.assertTrue(image["data_url"].startswith("data:image/png;base64,"))
        self.assertEqual(font["kind"], "binary")
        self.assertEqual(base64.b64decode(download["data"]), PNG)

    def test_the_viewer_gets_a_pdf_as_the_file_itself(self):
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        buffer = io.BytesIO()
        writer.write(buffer)
        pdf = buffer.getvalue()
        docs = _make()

        async def scenario():
            await docs._route_upload(body=_upload_body("guide.pdf", pdf, "d"))
            return await docs._route_read(query={"folder": "user", "path": "guide.pdf"})

        read = run(_as("alice", scenario))
        self.assertEqual(read["kind"], "pdf")
        self.assertEqual(base64.b64decode(read["data"]), pdf)
        self.assertNotIn("content", read)

    def test_a_pdf_too_big_to_preview_is_offered_as_a_download(self):
        docs = _make(max_file_size_mb=1)

        async def scenario():
            await docs._route_upload(body=_upload_body("guide.pdf", b"%PDF-1.7\n", "d"))
            with mock.patch.object(docs_mod.os.path, "getsize", return_value=docs_mod.PREVIEW_LIMIT + 1):
                return await docs._route_read(query={"folder": "user", "path": "guide.pdf"})

        self.assertEqual(run(_as("alice", scenario)), {"path": "guide.pdf", "kind": "binary"})

    def test_route_methods(self):
        expected = {"_route_folders": ("folders", "GET"), "_route_list": ("list", "GET"),
                    "_route_read": ("read", "GET"), "_route_download": ("download", "GET"),
                    "_route_upload": ("upload", "POST"), "_route_describe": ("describe", "POST"),
                    "_route_rename": ("rename", "POST"), "_route_delete": ("delete", "POST"),
                    "_route_settings": ("settings", "POST")}
        for name, (path, method) in expected.items():
            handler = getattr(docs_mod.Docs, name)
            # the routes touch only the user's own docs, so every user reaches them
            self.assertEqual(handler._ui_route, {"path": path, "method": method, "admin_only": False})
            self.assertFalse(getattr(handler, "_is_tool", False))


class IndexTest(_Base):
    """a failed read of .docs.json never saves an empty index over the descriptions"""

    def _index_path(self):
        return os.path.join(DATA, "alice", "docs", docs_mod.INDEX_FILE)

    def _corrupt(self):
        with open(self._index_path(), "w", encoding="utf-8") as f:
            f.write("{not json")

    def _add_mine(self, docs):
        async def scenario():
            await docs._route_upload(body=_upload_body("brand.md", b"# Brand", "Mine"))
            await docs._route_settings(body={"auto_describe": False})
        run(_as("alice", scenario))

    def _listed(self, docs):
        async def scenario():
            return await docs._route_list(query={"folder": "user"})
        return run(_as("alice", scenario))

    def test_a_corrupt_index_is_restored_from_the_last_good_copy(self):
        docs = _make()
        self._add_mine(docs)
        self._corrupt()

        listed = self._listed(docs)
        self.assertEqual([d["description"] for d in listed["docs"]], ["Mine"])
        self.assertFalse(listed["auto_describe"])
        with open(self._index_path(), encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["files"]["brand.md"]["description"], "Mine")
        self.assertFalse(saved["auto_describe"])
        backups = [n for n in os.listdir(os.path.dirname(self._index_path())) if ".corrupt-" in n]
        self.assertEqual(len(backups), 1)

    def test_a_deleted_index_is_written_back_from_the_last_good_copy(self):
        docs = _make()
        self._add_mine(docs)
        os.remove(self._index_path())

        listed = self._listed(docs)
        self.assertEqual([d["description"] for d in listed["docs"]], ["Mine"])
        self.assertFalse(listed["auto_describe"])
        with open(self._index_path(), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["files"]["brand.md"]["description"], "Mine")

    def test_a_corrupt_index_after_a_restart_is_kept_aside(self):
        self._add_mine(_make())
        self._corrupt()

        listed = self._listed(_make())  # a fresh module has no last good copy
        self.assertEqual([d["name"] for d in listed["docs"]], ["brand.md"])
        folder = os.path.dirname(self._index_path())
        backups = [n for n in os.listdir(folder) if ".corrupt-" in n]
        self.assertEqual(len(backups), 1)
        with open(os.path.join(folder, backups[0]), encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")

    def test_an_index_that_cant_be_opened_is_never_overwritten(self):
        docs = _make()
        self._add_mine(docs)
        with open(self._index_path(), encoding="utf-8") as f:
            before = f.read()
        real_open = open

        def locked(path, *args, **kwargs):
            if str(path).endswith(docs_mod.INDEX_FILE):
                raise PermissionError("locked")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=locked):
            # with a last good copy the docs still list
            cached = self._listed(docs)
            # without one (a restart) the listing fails rather than starting over
            with self.assertRaises(PermissionError):
                self._listed(_make())

        self.assertEqual([d["description"] for d in cached["docs"]], ["Mine"])
        with open(self._index_path(), encoding="utf-8") as f:
            self.assertEqual(f.read(), before)


class BundledDocsTest(_Base):
    def test_list_and_read(self):
        docs = _make()
        root = run(docs._route_list(query={"folder": "openlumara", "subfolder": ""}))
        self.assertEqual(root, {"subfolders": ["sub"], "files": ["START_HERE.md", "openlumara_index.md"]})
        self.assertEqual(run(docs._route_list(query={"folder": "openlumara", "subfolder": "sub/deep"})),
                         {"subfolders": [], "files": ["sub/deep/a.txt"]})
        read = run(docs._route_read(query={"folder": "openlumara", "path": "START_HERE.md"}))
        self.assertEqual(read["content"], "# Start here")

    def test_folder_name_prefix_is_stripped_only_before_a_separator(self):
        docs = _make()
        self.assertEqual(run(docs.read("openlumara", "openlumara_index.md"))["content"], "index")
        self.assertEqual(run(docs.read("openlumara", "openlumara/START_HERE.md"))["content"], "# Start here")

    def test_nothing_outside_the_folders(self):
        docs = _make()
        for path in ("../secret.txt", "sub/../../secret.txt", "%2e%2e/secret.txt", "..%2fsecret.txt",
                     os.path.join(TMP, "docs", "secret.txt"), "sub/deep/../../../secret.txt"):
            self.assertTrue(failed(run(docs.read("openlumara", path))), path)
            self.assertTrue(failed(run(docs._route_read(query={"folder": "openlumara", "path": path}))), path)
            self.assertTrue(failed(run(_as("alice", lambda: docs.read("user", path)))), path)
        for sub in ("..", "../", "sub/../.."):
            self.assertTrue(failed(run(docs._route_list(query={"folder": "openlumara", "subfolder": sub}))), sub)
        # the index file is never served
        run(_as("alice", lambda: docs._route_upload(body=_upload_body("a.md", b"x", "d"))))
        self.assertTrue(failed(run(_as("alice", lambda: docs.read("user", docs_mod.INDEX_FILE)))))

    def test_unknown_folder_and_missing_arguments(self):
        docs = _make()
        self.assertTrue(failed(run(docs._route_list(query={"folder": "nope"}))))
        self.assertTrue(failed(run(docs._route_list(query={}))))
        self.assertTrue(failed(run(docs._route_read(query={"folder": "openlumara"}))))
        self.assertTrue(failed(run(docs.read("docs", "openlumara_index.md"))))


class ToolsTest(_Base):
    def test_list_user_docs(self):
        docs = _make()

        async def scenario():
            await docs._route_upload(body=_upload_body("brand.md", b"x", "Brand rules"))
            return await docs.list("user")

        self.assertEqual(run(_as("alice", scenario))["content"]["docs"],
                         [{"name": "brand.md", "description": "Brand rules", "kind": "file"}])

    def test_read_word_and_long_docs(self):
        docs = _make()
        long_text = "a" * (docs_mod.READ_CHUNK + 5)

        async def scenario():
            await docs._route_upload(body=_upload_body("guide.docx", _docx(["Fonts", "Use Montserrat"]), "d"))
            await docs._route_upload(body=_upload_body("long.txt", long_text.encode(), "d"))
            await docs._route_upload(body=_upload_body("logo.png", PNG, "d"))
            return (await docs.read("user", "guide.docx"), await docs.read("user", "long.txt"),
                    await docs.read("user", "long.txt", start=docs_mod.READ_CHUNK), await docs.read("user", "logo.png"))

        word, first, rest, image = run(_as("alice", scenario))
        self.assertEqual(word["content"], "Fonts\nUse Montserrat")
        self.assertIn(f"read on with start={docs_mod.READ_CHUNK}", first["content"])
        self.assertTrue(rest["content"].startswith("aaaaa\n\n["))
        self.assertIn("the end of the doc", rest["content"])
        self.assertTrue(failed(image))
        self.assertIn("docs_copy_to_chat", image["content"])

    def test_a_text_doc_mentioning_pdf_is_read_as_text(self):
        docs = _make()
        note = "# PDF notes" + chr(10) * 2 + "Every PDF starts with %PDF-1.7 in its header." + chr(10)

        async def scenario():
            await docs._route_upload(body=_upload_body("notes.md", note.encode(), "d"))
            return (await docs.read("user", "notes.md"),
                    await docs._route_read(query={"folder": "user", "path": "notes.md"}))

        read, viewer = run(_as("alice", scenario))
        self.assertEqual(read["content"], note)
        self.assertEqual((viewer["kind"], viewer["content"]), ("text", note))

    def test_describe_tool(self):
        docs = _make()

        async def scenario():
            await docs._route_upload(body=_upload_body("brand.md", b"x", "old"))
            await docs.describe("brand.md", "Use for anything visual")
            return (await docs._route_list(query={"folder": "user"}))["docs"][0]

        self.assertEqual(run(_as("alice", scenario))["description"], "Use for anything visual")

    def test_save_from_chat_and_copy_to_chat(self):
        coder = _FakeCoder()
        docs = _make(coder=coder)
        os.makedirs(os.path.join(TMP, "chat-files", "chat1"), exist_ok=True)
        with open(os.path.join(TMP, "chat-files", "chat1", "logo.png"), "wb") as f:
            f.write(PNG)

        async def scenario():
            token = _core.current_execution.set(_Execution("chat1"))
            try:
                saved = await docs.save_from_chat("logo.png", "Company logo")
                to_chat = await docs.copy_to_chat("logo.png")
                to_site = await docs.copy_to_chat("logo.png", site_folder="sites/raffle")
                missing = await docs.save_from_chat("nope.png")
            finally:
                _core.current_execution.reset(token)
            return saved, to_chat, to_site, missing

        saved, to_chat, to_site, missing = run(_as("alice", scenario))
        self.assertEqual(saved["content"]["name"], "logo.png")
        self.assertTrue(os.path.isfile(os.path.join(DATA, "alice", "docs", "logo.png")))
        self.assertEqual(coder.chat_files[("chat1", "logo.png")], PNG)
        self.assertEqual(to_chat["content"]["path"], "chat-files/chat1/logo.png")
        self.assertEqual(coder.site_media, [("coder", "sites/raffle", "logo.png", PNG, True)])
        self.assertEqual(to_site["content"]["path"], "media/logo.png")
        self.assertTrue(failed(missing))

    def test_save_from_coder_sandbox(self):
        """a file the AI wrote with the coder, outside the chat's files, can be saved too"""
        docs = _make(coder=_FakeCoder())
        os.makedirs(os.path.join(TMP, "sandbox", "notes"), exist_ok=True)
        with open(os.path.join(TMP, "sandbox", "notes", "plan.md"), "wb") as f:
            f.write(b"# Plan\n\nShip it.")

        async def scenario():
            token = _core.current_execution.set(_Execution("chat1"))
            try:
                not_in_chat = await docs.save_from_chat("notes/plan.md")
                saved = await docs.save_from_chat("notes/plan.md", "The plan", sandbox="coder")
                missing = await docs.save_from_chat("notes/nope.md", sandbox="coder")
                bad_box = await docs.save_from_chat("notes/plan.md", sandbox="elsewhere")
            finally:
                _core.current_execution.reset(token)
            # outside a chat (a scheduled task in another channel), a sandbox file still works
            no_chat = await docs.save_from_chat("notes/plan.md", sandbox="coder")
            return not_in_chat, saved, missing, bad_box, no_chat

        not_in_chat, saved, missing, bad_box, no_chat = run(_as("alice", scenario))
        self.assertTrue(failed(not_in_chat))
        self.assertIn("sandbox (coder)", not_in_chat["content"])
        self.assertEqual(saved["content"]["name"], "plan.md")
        with open(os.path.join(DATA, "alice", "docs", "plan.md"), "rb") as f:
            self.assertEqual(f.read(), b"# Plan\n\nShip it.")
        self.assertTrue(failed(missing))
        self.assertTrue(failed(bad_box))
        self.assertEqual(no_chat["content"]["name"], "plan-2.md")

    def test_save_text(self):
        """docs_save writes the AI's text straight into the user's docs, no coder needed"""
        _state["enabled"] = ["docs"]
        docs = _make()

        async def scenario():
            saved = await docs.save("Brand guide", "# Brand\n\nUse teal.", "Brand colors")
            txt = await docs.save("notes.txt", "plain notes")
            empty = await docs.save("x.md", "  \n")
            pdf = await docs.save("report.pdf", "not really a pdf")
            listed = (await docs._route_list(query={"folder": "user"}))["docs"]
            return saved, txt, empty, pdf, listed

        saved, txt, empty, pdf, listed = run(_as("alice", scenario))
        self.assertEqual(saved["content"]["name"], "Brand guide.md")
        self.assertEqual(saved["content"]["description"], "Brand colors")
        with open(os.path.join(DATA, "alice", "docs", "Brand guide.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "# Brand\n\nUse teal.")
        self.assertEqual(txt["content"]["name"], "notes.txt")
        self.assertTrue(failed(empty))
        self.assertTrue(failed(pdf))
        self.assertFalse(os.path.exists(os.path.join(DATA, "alice", "docs", "report.pdf")))
        self.assertEqual(sorted(d["name"] for d in listed), ["Brand guide.md", "notes.txt"])

    def test_coder_off(self):
        _state["enabled"] = ["docs"]
        docs = _make(coder=_FakeCoder())
        self.assertTrue(failed(run(_as("alice", lambda: docs.copy_to_chat("logo.png")))))
        self.assertTrue(failed(run(_as("alice", lambda: docs.save_from_chat("logo.png")))))
        self.assertTrue(failed(run(_as("alice", lambda: docs.save_from_chat("logo.png", sandbox="coder")))))

    def test_tools_are_marked(self):
        for name in ("get_topics", "list", "read", "describe", "save", "save_from_chat", "copy_to_chat"):
            self.assertTrue(getattr(docs_mod.Docs, name)._is_tool, name)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
