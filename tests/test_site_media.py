"""
Self-contained unit test for per-user sandboxes and site media:
  - modules/coder/module.py: per-user sandbox scoping, saving/listing/deleting site media,
    placeholders (+ replacing them with reference rewriting), the URL import ssrf guard
  - channels/webui/channel.py: save_attachments_to_site() and the /api/site-media routes

Like test_html_preview.py, it injects a lightweight stand-in `core` module into
sys.modules (reusing the REAL core/functions.py sandbox_path) so the app is never
bootstrapped.

Run:  venv\\Scripts\\python tests\\test_site_media.py
"""
import base64
import contextvars
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)  # channel.py imports channels.webui.* (as upstream does)

try:
    from fastapi.testclient import TestClient
except ImportError:
    TestClient = None

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
SVG = b'<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg"></svg>'


class _FakeConfig:
    def __init__(self, values):
        self._values = dict(values)

    def get(self, key, default=None):
        return self._values.get(key, default)

    def set(self, key, value):
        self._values[key] = value


class _ModuleBase:
    def __init__(self):
        self.name = "under_test"
        self.config = _FakeConfig({})

    def result(self, data, success=True, images=None):
        result = {"success": success, "data": data}
        if images:
            # as core.module.Module.result: shown to the AI after the tool results
            result["_images"] = list(images)
        return result


def _command(*args, **kwargs):
    def decorator(fn):
        return fn
    return decorator


_core_mod = types.ModuleType("core")
_core_mod.debug = False
_core_mod.log = lambda category, msg: None
_core_mod.detail_error = lambda e: str(e)
_core_mod.get_path = lambda p: os.path.abspath(p)
_core_mod.current_user = contextvars.ContextVar("current_user", default=None)
_core_mod.data_root = tempfile.gettempdir()   # pointed at a temp dir by the data-folder tests


def _get_data_path(subpath=None, user=None):
    """mirrors core.get_data_path(): user=None reads the context, "" forces the global folder"""
    if user is None:
        user = _core_mod.current_user.get()
    path = os.path.join(_core_mod.data_root, user) if user else _core_mod.data_root
    os.makedirs(path, exist_ok=True)
    return _core_mod.sandbox_path(path, subpath) if subpath else path


_core_mod.get_data_path = _get_data_path

# the modules switched on in config.yml (utils.enabled_coder reads it)
_enabled_modules = ["coder"]


def _config_get(section, key=None, default=None):
    if (section, key) == ("modules", "enabled"):
        return list(_enabled_modules)
    return default


_core_mod.config = types.SimpleNamespace(get=_config_get)
sys.modules["core"] = _core_mod

_spec = importlib.util.spec_from_file_location(
    "ol_core_functions_media_test", os.path.join(ROOT, "core", "functions.py"))
_functions = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _functions
_spec.loader.exec_module(_functions)
_core_mod.sandbox_path = _functions.sandbox_path

_channel_mod = types.ModuleType("core.channel")
_channel_mod.Channel = type("Channel", (), {})
_core_mod.channel = _channel_mod

def _tool(func=None, bypass_timeout=False, approval=False, reason=""):
    """stand-in for core.module.tool (@core.module.tool marks AI tools)"""
    def decorator(f):
        f._is_tool = True
        f._bypass_timeout = bypass_timeout
        return f
    return decorator(func) if func is not None else decorator


_module_mod = types.ModuleType("core.module")
_module_mod.Module = _ModuleBase
_module_mod.command = _command
_module_mod.tool = _tool
_core_mod.module = _module_mod

_spec = importlib.util.spec_from_file_location(
    "ol_coder_media_test", os.path.join(ROOT, "modules", "coder", "module.py"))
coder_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(coder_mod)

_spec = importlib.util.spec_from_file_location(
    "ol_webui_media_test", os.path.join(ROOT, "channels", "webui", "channel.py"))
webui_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(webui_mod)


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _make_coder(tmp_dir, **extra):
    coder = coder_mod.Coder()
    coder.config = _FakeConfig({
        "sandbox_paths": [tmp_dir],
        "enable_builtin_templates": False,
        "per_user_sandboxes": True,
        "max_media_size_mb": 1,
        "global_line_limit": 1000,
        "folder_blacklist": ["venv", "__pycache__"],
        **extra,
    })
    return coder


class _TmpSandbox(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_media_test_")
        self.sb = os.path.basename(self.tmp.rstrip("/\\"))
        self.coder = _make_coder(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _as(self, user):
        token = _core_mod.current_user.set(user)
        self.addCleanup(_core_mod.current_user.reset, token)


class PerUserSandboxTest(_TmpSandbox):
    async def test_users_get_private_folders(self):
        self._as("alice")
        res = await self.coder.file_create(self.sb, "site/index.html", "<p>alice</p>")
        self.assertTrue(res["success"], res)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "users", "alice", "site", "index.html")))

        self._as("bob")
        res = await self.coder.file_read(self.sb, "site/index.html")
        self.assertFalse(res.get("success"), "bob must not see alice's file")

        # and traversal out of bob's folder into alice's is refused
        with self.assertRaises(Exception):
            await self.coder._get_sandbox_subpath(self.sb, "../alice/site/index.html")

    async def test_single_user_mode_uses_the_sandbox_root(self):
        await self.coder.file_create(self.sb, "index.html", "<p>hi</p>")
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "index.html")))

    async def test_setting_off_shares_the_sandbox(self):
        self.coder.config.set("per_user_sandboxes", False)
        self._as("alice")
        await self.coder.file_create(self.sb, "index.html", "<p>hi</p>")
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "index.html")))


class DataFolderSandboxTest(unittest.IsolatedAsyncioTestCase):
    """sandboxes given as a plain name live in the (per-user) data folder"""
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_datasandbox_test_")
        self.data = os.path.join(self.tmp, "data")
        self.legacy = os.path.join(self.tmp, "home", "coder")
        self._old_root = _core_mod.data_root
        _core_mod.data_root = self.data
        self.coder = _make_coder(self.tmp, sandbox_paths=["coder"])
        self.coder.legacy_sandbox_path = self.legacy

    def tearDown(self):
        _core_mod.data_root = self._old_root
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _as(self, user):
        token = _core_mod.current_user.set(user)
        self.addCleanup(_core_mod.current_user.reset, token)

    def _write(self, path, text="x"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    async def test_per_user_folders_in_the_data_folder(self):
        self._as("alice")
        res = await self.coder.file_create("coder", "site/index.html", "<p>alice</p>")
        self.assertTrue(res["success"], res)
        self.assertTrue(os.path.isfile(os.path.join(self.data, "alice", "coder", "coder", "site", "index.html")))

        self._as("bob")
        res = await self.coder.file_read("coder", "site/index.html")
        self.assertFalse(res.get("success"), "bob must not see alice's file")
        with self.assertRaises(Exception):
            await self.coder._get_sandbox_subpath("coder", "../../../alice/coder/coder/site/index.html")

    async def test_single_user_and_shared_mode_use_the_global_data_folder(self):
        await self.coder.file_create("coder", "a.html", "<p>a</p>")
        self.assertTrue(os.path.isfile(os.path.join(self.data, "coder", "coder", "a.html")))

        self.coder.config.set("per_user_sandboxes", False)
        self._as("alice")
        await self.coder.file_create("coder", "b.html", "<p>b</p>")
        self.assertTrue(os.path.isfile(os.path.join(self.data, "coder", "coder", "b.html")))
        self.assertFalse(os.path.exists(os.path.join(self.data, "alice", "coder")))

    async def test_migrates_each_users_legacy_folder_on_first_use(self):
        self._write(os.path.join(self.legacy, "users", "alice", "site", "index.html"), "alice")
        self._write(os.path.join(self.legacy, "users", "bob", "index.html"), "bob")

        self._as("alice")
        await self.coder._get_full_sandbox_path("coder")
        self.assertEqual(_read(os.path.join(self.data, "alice", "coder", "coder", "site", "index.html")), "alice")
        self.assertFalse(os.path.exists(os.path.join(self.legacy, "users", "alice")))
        # bob's files wait for bob
        self.assertTrue(os.path.isfile(os.path.join(self.legacy, "users", "bob", "index.html")))

        self._as("bob")
        await self.coder._get_full_sandbox_path("coder")
        self.assertEqual(_read(os.path.join(self.data, "bob", "coder", "coder", "index.html")), "bob")
        # the emptied legacy folders are removed
        self.assertFalse(os.path.exists(self.legacy))

    async def test_migrates_single_user_files_but_not_other_users(self):
        self._write(os.path.join(self.legacy, "index.html"), "root")
        self._write(os.path.join(self.legacy, "users", "alice", "index.html"), "alice")

        await self.coder._get_full_sandbox_path("coder")
        self.assertEqual(_read(os.path.join(self.data, "coder", "coder", "index.html")), "root")
        self.assertFalse(os.path.exists(os.path.join(self.data, "coder", "coder", "users")))
        self.assertTrue(os.path.isfile(os.path.join(self.legacy, "users", "alice", "index.html")))

    async def test_migration_never_overwrites(self):
        self._write(os.path.join(self.legacy, "users", "alice", "index.html"), "old")
        self._write(os.path.join(self.legacy, "users", "alice", "other.html"), "other")
        self._write(os.path.join(self.data, "alice", "coder", "coder", "index.html"), "new")

        self._as("alice")
        await self.coder._get_full_sandbox_path("coder")
        root = os.path.join(self.data, "alice", "coder", "coder")
        self.assertEqual(_read(os.path.join(root, "index.html")), "new")
        self.assertEqual(_read(os.path.join(root, "other.html")), "other")
        self.assertEqual(_read(os.path.join(self.legacy, "users", "alice", "index.html")), "old")

    async def test_absolute_sandboxes_are_not_migrated(self):
        self._write(os.path.join(self.legacy, "users", "alice", "index.html"), "alice")
        elsewhere = os.path.join(self.tmp, "projects", "coder")
        self.coder.config.set("sandbox_paths", [elsewhere])

        self._as("alice")
        root = await self.coder._get_full_sandbox_path("coder")
        self.assertEqual(root, os.path.join(elsewhere, "users", "alice"))
        self.assertTrue(os.path.isfile(os.path.join(self.legacy, "users", "alice", "index.html")))
        self.assertFalse(os.path.exists(os.path.join(self.data, "alice", "coder")))

    async def test_on_ready_replaces_the_old_default_path(self):
        self.coder.legacy_sandbox_path = "~/coder"
        self.coder.config.set("sandbox_paths", ["~/coder/", "/srv/projects"])
        await self.coder.on_ready()
        self.assertEqual(self.coder.config.get("sandbox_paths"), ["coder", "/srv/projects"])

    async def test_old_default_path_resolves_to_the_data_folder(self):
        # the old default is migrated, not used as-is, even if the config still says so
        self._write(os.path.join(self.legacy, "users", "alice", "index.html"), "alice")
        self.coder.legacy_sandbox_path = self.legacy
        self.coder.config.set("sandbox_paths", [self.legacy])

        self._as("alice")
        root = await self.coder._get_full_sandbox_path("coder")
        self.assertEqual(root, os.path.join(self.data, "alice", "coder", "coder"))
        self.assertEqual(_read(os.path.join(root, "index.html")), "alice")


class SiteMediaTest(_TmpSandbox):
    async def test_save_sniffs_type_and_never_overwrites(self):
        first = await self.coder._save_site_media(self.sb, "bakery", "My Logo!.PNG", PNG)
        self.assertEqual(first, {"name": "my-logo.png", "path": "media/my-logo.png"})

        # same name again -> unique name; extension follows the real type, not the filename
        second = await self.coder._save_site_media(self.sb, "bakery", "my logo.gif", PNG)
        self.assertEqual(second["name"], "my-logo-2.png")

        svg = await self.coder._save_site_media(self.sb, "", "icon.svg", SVG)
        self.assertEqual(svg["path"], "media/icon.svg")
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "media", "icon.svg")))

    async def test_save_refuses_non_media_and_oversized(self):
        with self.assertRaises(ValueError):
            await self.coder._save_site_media(self.sb, "bakery", "evil.png", b"<html><script>x</script></html>")
        with self.assertRaises(ValueError):
            await self.coder._save_site_media(self.sb, "bakery", "huge.png", PNG + b"\x00" * (1024 * 1024))
        with self.assertRaises(ValueError):
            await self.coder._save_site_media(self.sb, "bakery", "huge.pdf", b"%PDF" + b"\x00" * (1024 * 1024),
                                              any_type=True)

    async def test_any_type_keeps_a_safe_extension(self):
        pdf = await self.coder._save_site_media(self.sb, "bakery", "Menu Card.PDF", b"%PDF-1.4", any_type=True)
        self.assertEqual(pdf, {"name": "menu-card.pdf", "path": "media/menu-card.pdf"})
        # images and videos still get the extension of what they really are
        png = await self.coder._save_site_media(self.sb, "bakery", "photo.txt", PNG, any_type=True)
        self.assertEqual(png["name"], "photo.png")
        odd = await self.coder._save_site_media(self.sb, "bakery", "x.t@r.g$z!", b"data", any_type=True)
        self.assertEqual(odd["name"], "x-t-r.gz")
        bare = await self.coder._save_site_media(self.sb, "bakery", "README", b"data", any_type=True)
        self.assertEqual(bare["name"], "readme.bin")

        kinds = {i["name"]: i["kind"] for i in await self.coder._list_site_media(self.sb, "bakery")}
        self.assertEqual(kinds, {"menu-card.pdf": "pdf", "photo.png": "image", "x-t-r.gz": "file",
                                 "readme.bin": "file"})

    async def test_list_and_delete(self):
        await self.coder._save_site_media(self.sb, "bakery", "hero.jpg", JPEG)
        await self.coder.media_placeholder(self.sb, "bakery", "team 1", 400, 300)

        items = await self.coder._list_site_media(self.sb, "bakery")
        self.assertEqual([(i["name"], i["placeholder"]) for i in items],
                         [("hero.jpg", False), ("placeholder-team-1.svg", True)])

        await self.coder._delete_site_media(self.sb, "bakery", "hero.jpg")
        self.assertEqual(len(await self.coder._list_site_media(self.sb, "bakery")), 1)

        for bad in ("../index.html", "sub/hero.jpg", ".hidden", ""):
            with self.assertRaises(Exception):
                await self.coder._delete_site_media(self.sb, "bakery", bad)

    async def test_placeholder_replace_rewrites_references(self):
        res = await self.coder.media_placeholder(self.sb, "bakery", "Hero", 1200, 600, label="Hero <photo>")
        self.assertEqual(res["data"]["path"], "media/placeholder-hero.svg")
        svg = _read(os.path.join(self.tmp, "bakery", "media", "placeholder-hero.svg"))
        self.assertIn("Hero &lt;photo&gt;", svg)

        site = os.path.join(self.tmp, "bakery")
        os.makedirs(os.path.join(site, "blog"))
        with open(os.path.join(site, "index.html"), "w", encoding="utf-8") as f:
            f.write('<img src="media/placeholder-hero.svg">')
        with open(os.path.join(site, "blog", "post.html"), "w", encoding="utf-8") as f:
            f.write('<img src="../media/placeholder-hero.svg">')
        with open(os.path.join(site, "style.css"), "w", encoding="utf-8") as f:
            f.write("body { color: red; }")

        result = await self.coder._replace_site_placeholder(self.sb, "bakery", "placeholder-hero.svg",
                                                            "beach.jpg", JPEG)
        self.assertEqual(result["path"], "media/beach.jpg")
        self.assertEqual(sorted(result["files_updated"]), ["blog/post.html", "index.html"])
        self.assertIn('src="media/beach.jpg"', _read(os.path.join(site, "index.html")))
        self.assertIn('src="../media/beach.jpg"', _read(os.path.join(site, "blog", "post.html")))
        self.assertFalse(os.path.exists(os.path.join(site, "media", "placeholder-hero.svg")))

    async def test_url_import_refuses_private_addresses(self):
        for url in ("http://127.0.0.1/a.png", "http://localhost:3000/api/artifact/x", "http://10.0.0.5/a.png",
                    "http://169.254.169.254/latest/meta-data", "http://[::1]/a.png", "file:///etc/passwd",
                    "ftp://example.com/a.png"):
            res = await self.coder.media_import_url(self.sb, "bakery", url)
            self.assertFalse(res["success"], url)


class SaveAttachmentsTest(_TmpSandbox):
    async def test_media_attachments_land_in_the_site(self):
        note = await webui_mod.save_attachments_to_site(
            self.coder, {"sandbox": self.sb, "folder": "bakery"},
            [("logo.png", PNG), ("notes.pdf", b"%PDF-1.4 ..."), ("team.jpg", JPEG)])
        self.assertIn("logo.png → media/logo.png", note)
        self.assertIn("team.jpg → media/team.jpg", note)
        self.assertNotIn("notes.pdf", note)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "bakery", "media", "logo.png")))

    async def test_no_site_or_no_media_means_no_note(self):
        self.assertIsNone(await webui_mod.save_attachments_to_site(self.coder, None, [("a.png", PNG)]))
        self.assertIsNone(await webui_mod.save_attachments_to_site(
            self.coder, {"sandbox": self.sb, "folder": "x"}, [("a.txt", b"hello")]))
        self.assertIsNone(await webui_mod.save_attachments_to_site(
            None, {"sandbox": self.sb, "folder": "x"}, [("a.png", PNG)]))


def _text_pdf(text):
    """a one-page pdf showing text in helvetica, built by hand (no pdf library needed)"""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def _docx(*paragraphs, body=None):
    import io
    import zipfile
    if body is None:
        body = "".join(f'<w:p><w:r><w:t xml:space="preserve">{p}</w:t></w:r></w:p>' for p in paragraphs)
    xml = ('<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
           ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
           f"<w:body>{body}</w:body></w:document>")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", xml)
    return buffer.getvalue()


class ChatFilesTest(_TmpSandbox):
    async def test_save_keeps_the_name_and_never_overwrites(self):
        first = await self.coder._save_chat_file("abc123", "Q3 Report.pdf", b"%PDF-1")
        self.assertEqual(first, {"name": "Q3 Report.pdf", "path": "chat-files/abc123/Q3 Report.pdf",
                                 "sandbox": self.sb})
        # the same file again reuses its copy; a different one with the same name doesn't overwrite it
        self.assertEqual((await self.coder._save_chat_file("abc123", "Q3 Report.pdf", b"%PDF-1"))["name"],
                         "Q3 Report.pdf")
        self.assertEqual((await self.coder._save_chat_file("abc123", "Q3 Report.pdf", b"%PDF-2"))["name"],
                         "Q3 Report-2.pdf")
        self.assertEqual(_read(os.path.join(self.tmp, "chat-files", "abc123", "Q3 Report.pdf")), "%PDF-1")

    async def test_names_are_made_safe(self):
        cases = {"../../etc/passwd": "passwd", "a<b>:c.txt": "a_b_c.txt", "CON.txt": "_CON.txt",
                 ".env": "env", "": "file", "C:\\Users\\x\\notes.md": "notes.md"}
        for given, expected in cases.items():
            saved = await self.coder._save_chat_file("c1", given, given.encode() or b"x")
            self.assertEqual(saved["name"], expected, given)
        for bad in ("../x", "a/b", "", "x" * 65, None):
            with self.assertRaises(ValueError):
                await self.coder._save_chat_file(bad, "a.txt", b"x")

    async def test_list_read_and_delete(self):
        await self.coder._save_chat_file("c1", "old.csv", b"a,b\n1,2")
        os.utime(os.path.join(self.tmp, "chat-files", "c1", "old.csv"), (1, 1))
        await self.coder._save_chat_file("c1", "photo.png", PNG)
        os.makedirs(os.path.join(self.tmp, "chat-files", "c1", "out"))
        with open(os.path.join(self.tmp, "chat-files", "c1", "out", "summary.md"), "w") as f:
            f.write("# hi")
        with open(os.path.join(self.tmp, "chat-files", "c1", ".hidden"), "w") as f:
            f.write("x")

        listing = await self.coder._list_chat_files("c1")
        self.assertEqual((listing["sandbox"], listing["folder"]), (self.sb, "chat-files/c1"))
        names = [f["name"] for f in listing["files"]]
        self.assertEqual(sorted(names), ["old.csv", "out/summary.md", "photo.png"])
        self.assertEqual(names[-1], "old.csv")   # newest first
        kinds = {f["name"]: f["kind"] for f in listing["files"]}
        self.assertEqual(kinds, {"old.csv": "text", "out/summary.md": "text", "photo.png": "image"})
        self.assertEqual((await self.coder._list_chat_files("nothing-here"))["files"], [])

        # the AI reads them with its normal file tools
        read = await self.coder.file_read(self.sb, "chat-files/c1/old.csv")
        self.assertEqual(read["content"], "a,b\n1,2")

        await self.coder._delete_chat_file("c1", "out/summary.md")
        for bad in ("../c2/x.txt", "out/../old.csv", ".hidden", "", "missing.txt"):
            with self.assertRaises(Exception):
                await self.coder._delete_chat_file("c1", bad)

        await self.coder._delete_chat_files("c1")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "chat-files", "c1")))

    async def test_users_have_their_own_chat_files(self):
        self._as("alice")
        await self.coder._save_chat_file("c1", "a.txt", b"alice")
        self._as("bob")
        self.assertEqual((await self.coder._list_chat_files("c1"))["files"], [])

    async def test_file_read_extracts_pdf_and_word_text(self):
        folder = os.path.join(self.tmp, "chat-files", "c1")
        os.makedirs(folder)
        with open(os.path.join(folder, "invoice.pdf"), "wb") as f:
            f.write(_text_pdf("Total due 42 EUR"))
        with open(os.path.join(folder, "letter.docx"), "wb") as f:
            f.write(_docx("Dear Sam,", "Thanks &amp; regards"))
        with open(os.path.join(folder, "blob.bin"), "wb") as f:
            f.write(b"\xff\xfe\x00\x81" * 10)

        pdf = await self.coder.file_read(self.sb, "chat-files/c1/invoice.pdf")
        self.assertIn("--- page 1 of 1 ---", pdf["content"])
        self.assertIn("Total due 42 EUR", pdf["content"])
        docx = await self.coder.file_read(self.sb, "chat-files/c1/letter.docx")
        self.assertEqual(docx["content"], "Dear Sam,\nThanks & regards")
        binary = await self.coder.file_read(self.sb, "chat-files/c1/blob.bin")
        self.assertFalse(binary["success"])
        self.assertIn("can't be read as text", binary["data"])

    async def test_pdf_with_bytes_before_its_header_is_read(self):
        folder = os.path.join(self.tmp, "chat-files", "c1")
        os.makedirs(folder)
        with open(os.path.join(folder, "scan.pdf"), "wb") as f:
            f.write(b"\x00\xffjunk\r\n" + _text_pdf("Paid in full"))
        read = await self.coder.file_read(self.sb, "chat-files/c1/scan.pdf")
        self.assertIn("Paid in full", read["content"])

    async def test_word_text_boxes_are_read_once_and_keep_the_rest_of_the_paragraph(self):
        box = ('<w:txbxContent><w:p><w:r><w:t>Boxed</w:t></w:r></w:p></w:txbxContent>')
        body = (
            '<w:p><w:r><w:t>Before</w:t></w:r>'
            '<w:r><mc:AlternateContent>'
            f'<mc:Choice Requires="wps"><w:drawing>{box}</w:drawing></mc:Choice>'
            f'<mc:Fallback><w:pict>{box}</w:pict></mc:Fallback>'
            '</mc:AlternateContent></w:r>'
            '<w:r><w:tab/><w:t>Total: $500</w:t><w:br/><w:t>next line</w:t></w:r></w:p>'
            '<w:p/>'
            '<w:p><w:r><w:t>Tom &amp; Jerry</w:t></w:r></w:p>'
        )
        folder = os.path.join(self.tmp, "chat-files", "c1")
        os.makedirs(folder)
        with open(os.path.join(folder, "form.docx"), "wb") as f:
            f.write(_docx(body=body))
        read = await self.coder.file_read(self.sb, "chat-files/c1/form.docx")
        self.assertEqual(read["content"], "Before\tTotal: $500\nnext line\nBoxed\n\nTom & Jerry")

    async def test_system_prompt_lists_the_current_chats_files(self):
        await self.coder._save_chat_file("c1", "brief.pdf", b"%PDF-1")
        execution = types.SimpleNamespace(chat_id="c1", active=True)
        _core_mod.current_execution = contextvars.ContextVar("current_execution", default=None)
        self.addCleanup(delattr, _core_mod, "current_execution")

        self.assertIsNone(await self.coder._chat_files_prompt())   # no run
        token = _core_mod.current_execution.set(execution)
        self.addCleanup(_core_mod.current_execution.reset, token)
        prompt = await self.coder._chat_files_prompt()
        self.assertIn(f"sandbox '{self.sb}', folder 'chat-files/c1/': brief.pdf", prompt)
        self.assertIn("coder_view_image", prompt)
        self.assertIn("save the result as a new file", prompt)
        # read-only mode doesn't tell the AI to write files
        self.coder.config.set("read-only", True)
        self.assertNotIn("save the result", await self.coder._chat_files_prompt())
        self.coder.config.set("read-only", False)
        execution.chat_id = "empty"
        self.assertIsNone(await self.coder._chat_files_prompt())

    async def test_listing_counts_files_past_its_limit(self):
        for number in range(40):
            await self.coder._save_chat_file("c1", f"f{number}.txt", str(number).encode())
        listing = await self.coder._list_chat_files("c1", limit=10)
        self.assertEqual((len(listing["files"]), listing["total"]), (10, 40))

        execution = types.SimpleNamespace(chat_id="c1", active=True)
        _core_mod.current_execution = contextvars.ContextVar("current_execution", default=None)
        self.addCleanup(delattr, _core_mod, "current_execution")
        token = _core_mod.current_execution.set(execution)
        self.addCleanup(_core_mod.current_execution.reset, token)
        original = self.coder._list_chat_files

        async def limited(chat_id, limit=500):
            return await original(chat_id, limit=35)
        self.coder._list_chat_files = limited
        # 30 named, and the other 10 counted from the total, not the 35 listed
        self.assertIn("(and 10 more)", await self.coder._chat_files_prompt())

    def test_enabled_coder_needs_the_module_switched_on(self):
        channel = types.SimpleNamespace(manager=_FakeManager({"coder": self.coder}))
        self.assertIs(webui_mod.webui_utils.enabled_coder(channel), self.coder)
        _enabled_modules.remove("coder")
        self.addCleanup(_enabled_modules.append, "coder")
        # loaded, but turned off until a restart
        self.assertIsNone(webui_mod.webui_utils.enabled_coder(channel))
        self.assertIsNone(webui_mod.webui_utils.enabled_coder(types.SimpleNamespace()))

    async def test_attachments_are_saved_to_the_chat(self):
        note, location = await webui_mod.webui_utils.save_attachments_to_chat(
            self.coder, "c9", [("brief.pdf", b"%PDF-1"), ("empty.txt", b""), ("logo.png", PNG)])
        self.assertEqual(location, {"sandbox": self.sb, "folder": "chat-files/c9"})
        self.assertIn("chat-files/c9/brief.pdf, chat-files/c9/logo.png", note)
        self.assertNotIn("empty.txt", note)
        # an attached image is in the message itself: the note says so, so the AI
        # doesn't go to its file tools to see it
        self.assertIn("attached images are in this message", note)
        note, _ = await webui_mod.webui_utils.save_attachments_to_chat(self.coder, "c9", [("brief.pdf", b"%PDF-1")])
        self.assertNotIn("images", note)

        self.coder.config.set("save_chat_files", False)
        self.assertEqual(await webui_mod.webui_utils.save_attachments_to_chat(
            self.coder, "c9", [("a.txt", b"x")]), (None, None))
        self.assertEqual(await webui_mod.webui_utils.save_attachments_to_chat(
            None, "c9", [("a.txt", b"x")]), (None, None))

    async def test_view_image_shows_the_ai_an_image(self):
        await self.coder._save_chat_file("c1", "photo.png", PNG)
        result = await self.coder.view_image(self.sb, "chat-files/c1/photo.png")
        self.assertTrue(result["success"], result)
        self.assertNotIn("base64", result["data"])
        self.assertEqual(result["_images"], [{
            "name": "chat-files/c1/photo.png",
            "url": "data:image/png;base64," + base64.b64encode(PNG).decode()}])
        jpeg = await self.coder._save_chat_file("c1", "cam.jpeg", JPEG)
        self.assertTrue((await self.coder.view_image(self.sb, jpeg["path"]))["_images"][0]["url"]
                        .startswith("data:image/jpeg;base64,"))

    async def test_view_image_refusals(self):
        bmp = b"BM" + b"\x00" * 64
        files = {"logo.svg": SVG, "notes.txt": b"hello", "scan.bmp": bmp}
        for name, data in files.items():
            await self.coder._save_chat_file("c1", name, data)

        def refused(result, text):
            self.assertFalse(result["success"], result)
            self.assertNotIn("_images", result)
            self.assertIn(text, result["data"])

        refused(await self.coder.view_image(self.sb, "chat-files/c1/logo.svg"), "coder_file_read")
        refused(await self.coder.view_image(self.sb, "chat-files/c1/notes.txt"), "isn't an image")
        refused(await self.coder.view_image(self.sb, "chat-files/c1/scan.bmp"), "image/bmp")
        refused(await self.coder.view_image(self.sb, "chat-files/c1/missing.png"), "does not exist")
        refused(await self.coder.view_image(self.sb, "../outside.png"), "")

        await self.coder._save_chat_file("c1", "big.png", PNG)
        self.coder.view_image_max_mb = 0
        self.addCleanup(delattr, self.coder, "view_image_max_mb")
        refused(await self.coder.view_image(self.sb, "chat-files/c1/big.png"), "too large")

    async def test_reading_an_image_as_text_points_to_view_image(self):
        await self.coder._save_chat_file("c1", "photo.png", PNG)
        result = await self.coder.file_read(self.sb, "chat-files/c1/photo.png")
        self.assertFalse(result["success"])
        self.assertIn("coder_view_image", result["data"])

        prompt_listing = await self.coder._list_chat_files("c1")
        self.assertEqual([f["name"] for f in prompt_listing["files"]], ["photo.png"])

    async def test_view_image_result_reaches_the_ai(self):
        # coder -> toolcalls.split_tool_images -> context.with_tool_images: the whole path
        import importlib.util as util
        loaded = {}
        for name, rel in (("toolcalls", "core/toolcalls.py"), ("context", "core/context.py")):
            spec = util.spec_from_file_location(f"ol_{name}_media_test", os.path.join(ROOT, *rel.split("/")))
            loaded[name] = util.module_from_spec(spec)
            spec.loader.exec_module(loaded[name])

        await self.coder._save_chat_file("c1", "photo.png", PNG)
        response = await self.coder.view_image(self.sb, "chat-files/c1/photo.png")
        rest, images = loaded["toolcalls"].split_tool_images(response)
        tool = {"role": "tool", "tool_call_id": "v", "content": json.dumps(rest), "_metadata": {"images": images}}
        sent = loaded["context"].with_tool_images([{"role": "user", "content": "look"}, tool])
        self.assertEqual(sent[-1]["content"][1]["image_url"]["url"],
                         "data:image/png;base64," + base64.b64encode(PNG).decode())

    async def test_deleting_a_chat_deletes_its_files(self):
        await self.coder._save_chat_file("c1", "a.txt", b"x")
        channel = types.SimpleNamespace(manager=_FakeManager({"coder": self.coder}))
        await webui_mod.webui_utils.delete_chat_files(channel, "c1")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "chat-files", "c1")))
        # no coder (or a bare test channel) is fine
        await webui_mod.webui_utils.delete_chat_files(types.SimpleNamespace(), "c1")


class _FakeManager:
    def __init__(self, modules):
        self.modules = modules


class _FakeChats:
    def __init__(self, ids):
        self.ids = set(ids)

    def _find_index(self, chat_id):
        return 0 if chat_id in self.ids else None


class _FakeChannel:
    def __init__(self, tmp_dir, modules):
        self.name = "webui"
        self.config = _FakeConfig({"require_login": False, "login_lifetime": 30})
        self.assets_path = tmp_dir
        self.path = tmp_dir
        self.manager = _FakeManager(modules)
        # login is off, so routes use this context: its chats are c1 and c2
        self.context = types.SimpleNamespace(chat=_FakeChats({"c1", "c2"}))

    def log(self, *args, **kwargs):
        pass

    def _get_session_secret(self):
        return "test-session-secret"


@unittest.skipIf(TestClient is None, "fastapi/httpx not installed")
class SiteMediaRouteTest(_TmpSandbox):
    async def asyncSetUp(self):
        app = await webui_mod.create_fastapi(_FakeChannel(self.tmp, {"coder": self.coder}))
        self.client = TestClient(app)

    def test_upload_list_serve_delete(self):
        resp = self.client.post("/api/site-media/upload", data={"sandbox": self.sb, "folder": "bakery"},
                                files=[("files", ("hero.png", PNG, "image/png")),
                                       ("files", ("page.html", b"<html></html>", "text/html"))])
        body = resp.json()
        self.assertTrue(body["success"])
        # the media tab takes every kind of file
        self.assertEqual([s["name"] for s in body["data"]["saved"]], ["hero.png", "page.html"])
        self.assertEqual(body["data"]["errors"], [])

        items = self.client.get("/api/site-media", params={"sandbox": self.sb, "folder": "bakery"}).json()["data"]
        self.assertEqual([(i["name"], i["kind"]) for i in items], [("hero.png", "image"), ("page.html", "text")])

        # the preview iframe/thumbnails load it through the artifact route
        token = self.client.get("/api/artifact-token",
                                params={"sandbox": self.sb, "folder": "bakery"}).json()["data"]["token"]
        self.assertEqual(self.client.get(f"/api/artifact/{token}/{self.sb}/bakery/media/hero.png").status_code, 200)

        resp = self.client.post("/api/site-media/delete",
                                json={"sandbox": self.sb, "folder": "bakery", "name": "hero.png"})
        self.assertTrue(resp.json()["success"])

    def test_chat_files_upload_list_serve_delete(self):
        resp = self.client.post("/api/chat-files/upload", data={"chat_id": "c1"},
                                files=[("files", ("contract.pdf", _text_pdf("Signed"), "application/pdf")),
                                       ("files", ("page.html", b"<script>alert(1)</script>", "text/html")),
                                       ("files", ("notes.md", b"# notes", "text/markdown")),
                                       ("files", ("logo.svg", SVG, "image/svg+xml"))])
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertEqual(sorted(s["name"] for s in body["data"]["saved"]),
                         ["contract.pdf", "logo.svg", "notes.md", "page.html"])

        listing = self.client.get("/api/chat-files", params={"chat_id": "c1"}).json()["data"]
        self.assertEqual(listing["folder"], "chat-files/c1")
        self.assertEqual(len(listing["files"]), 4)

        def get(name, **params):
            return self.client.get("/api/chat-files/file", params={"chat_id": "c1", "name": name, **params})

        pdf = get("contract.pdf")
        self.assertEqual(pdf.headers["content-type"], "application/pdf")
        self.assertTrue(pdf.headers["content-disposition"].startswith("inline"))
        self.assertEqual(pdf.headers["x-content-type-options"], "nosniff")
        text = get("notes.md")
        self.assertEqual(text.headers["content-type"], "text/plain; charset=utf-8")
        self.assertIn("sandbox", text.headers["content-security-policy"])
        # nothing can run script in the app's origin: html shows as its source, svg is a download
        html = get("page.html")
        self.assertEqual(html.headers["content-type"], "text/plain; charset=utf-8")
        self.assertEqual(html.headers["x-content-type-options"], "nosniff")
        self.assertIn("sandbox", html.headers["content-security-policy"])
        svg = get("logo.svg")
        self.assertEqual(svg.headers["content-type"], "application/octet-stream")
        self.assertTrue(svg.headers["content-disposition"].startswith("attachment"))
        self.assertTrue(get("contract.pdf", download="1").headers["content-disposition"].startswith("attachment"))
        for bad in ("../c2/x", "missing.pdf", ""):
            self.assertEqual(get(bad).status_code, 404, bad)
        self.assertEqual(self.client.get("/api/chat-files/file",
                                         params={"chat_id": "../x", "name": "a"}).status_code, 404)

        resp = self.client.post("/api/chat-files/delete", json={"chat_id": "c1", "name": "page.html"})
        self.assertTrue(resp.json()["success"])
        self.assertEqual(get("page.html").status_code, 404)
        self.assertFalse(self.client.post("/api/chat-files/delete",
                                          json={"chat_id": "c1", "name": "../../x"}).json()["success"])

    def test_chat_files_need_one_of_the_users_chats(self):
        resp = self.client.post("/api/chat-files/upload", data={"chat_id": "gone"},
                                files=[("files", ("a.txt", b"x", "text/plain"))])
        self.assertEqual(resp.json(), {"success": False, "data": "Chat not found"})
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "chat-files", "gone")))

        # a folder left from before is out of reach too
        os.makedirs(os.path.join(self.tmp, "chat-files", "gone"))
        with open(os.path.join(self.tmp, "chat-files", "gone", "a.txt"), "w") as f:
            f.write("x")
        self.assertFalse(self.client.get("/api/chat-files", params={"chat_id": "gone"}).json()["success"])
        self.assertEqual(self.client.get("/api/chat-files/file",
                                         params={"chat_id": "gone", "name": "a.txt"}).status_code, 404)
        self.assertFalse(self.client.post("/api/chat-files/delete",
                                          json={"chat_id": "gone", "name": "a.txt"}).json()["success"])
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "chat-files", "gone", "a.txt")))

    def test_audio_and_video_have_set_types(self):
        self.client.post("/api/chat-files/upload", data={"chat_id": "c2"},
                         files=[("files", ("memo.m4a", b"audio", "audio/mp4")),
                                ("files", ("song.opus", b"audio", "audio/ogg")),
                                ("files", ("clip.mov", b"video", "video/quicktime"))])
        for name, expected in (("memo.m4a", "audio/mp4"), ("song.opus", "audio/ogg"),
                               ("clip.mov", "video/quicktime")):
            resp = self.client.get("/api/chat-files/file", params={"chat_id": "c2", "name": name})
            self.assertEqual(resp.headers["content-type"], expected, name)
            self.assertTrue(resp.headers["content-disposition"].startswith("inline"), name)

    def test_the_browser_keeps_no_copy(self):
        self.client.post("/api/chat-files/upload", data={"chat_id": "c1"},
                         files=[("files", ("photo.png", PNG, "image/png"))])
        for params in ({}, {"download": "1"}):
            resp = self.client.get("/api/chat-files/file", params={"chat_id": "c1", "name": "photo.png", **params})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers["cache-control"], "no-store")

    def test_routes_are_off_with_the_coder_switched_off(self):
        _enabled_modules.remove("coder")
        self.addCleanup(_enabled_modules.append, "coder")
        self.assertFalse(self.client.get("/api/chat-files", params={"chat_id": "c1"}).json()["success"])
        self.assertFalse(self.client.post("/api/chat-files/upload", data={"chat_id": "c1"},
                                          files=[("files", ("a.txt", b"x", "text/plain"))]).json()["success"])

    def test_import_blocks_localhost(self):
        resp = self.client.post("/api/site-media/import",
                                json={"sandbox": self.sb, "folder": "bakery", "url": "http://127.0.0.1:3000/x.png"})
        self.assertFalse(resp.json()["success"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
