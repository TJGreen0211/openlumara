"""
Unit tests for modules/pdf/module.py: writing a PDF from Markdown-style text,
pdf_info, building a PDF from pages of others (pdf_assemble) and filling in a
form, with paths resolved through a stand-in coder.

Uses a lightweight stand-in `core` module so the app is never bootstrapped.
The create test needs fpdf2 (the module's dependency) and is skipped without it.

Run:  venv\\Scripts\\python tests\\test_pdf_module.py
"""
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

from pypdf import PdfReader  # noqa: E402  (a core requirement)

try:
    import fpdf  # noqa: F401
except ImportError:
    fpdf = None


class _FakeConfig(dict):
    def get(self, key, default=None):
        return dict.get(self, key, default)

    def set(self, key, value):
        self[key] = value


class _ModuleBase:
    def result(self, data, success=True):
        return {"success": success, "data": data}

    def log(self, *args):
        pass


_core = types.ModuleType("core")
_core.module = types.SimpleNamespace(Module=_ModuleBase, tool=lambda f=None, **_: f if f is not None else (lambda g: g))
# the modules switched on in config.yml; any other setting reads as True
_enabled_modules = ["coder"]


def _config_get(section, key=None, default=None):
    if (section, key) == ("modules", "enabled"):
        return list(_enabled_modules)
    return True


_core.config = types.SimpleNamespace(get=_config_get)
sys.modules["core"] = _core

# the real atomic_write, which the module writes with
_storage_spec = importlib.util.spec_from_file_location("ol_pdf_test_storage", os.path.join(ROOT, "core", "storage.py"))
_core.storage = importlib.util.module_from_spec(_storage_spec)
_storage_spec.loader.exec_module(_core.storage)

_spec = importlib.util.spec_from_file_location("ol_pdf_module_test", os.path.join(ROOT, "modules", "pdf", "module.py"))
pdf_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pdf_mod)


def _pdf(objects):
    """a pdf from numbered object bodies (object 1 is the catalog)"""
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


def _pages_pdf(*texts):
    """one page per text, each showing that text"""
    count = len(texts)
    page_ids = [3 + i * 2 for i in range(count)]
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{' '.join(f'{i} 0 R' for i in page_ids)}] /Count {count} >>".encode(),
    ]
    font_id = 3 + count * 2
    for i, text in enumerate(texts):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {page_ids[i] + 1} 0 R "
                       f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode())
        objects.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    return _pdf(objects)


def _form_pdf():
    """one page with a text field 'name' and a checkbox 'agree'"""
    return _pdf([
        b"<< /Type /Catalog /Pages 2 0 R /AcroForm << /Fields [4 0 R 5 0 R] /DA (/Helv 0 Tf 0 g) "
        b"/DR << /Font << /Helv 7 0 R >> >> >> >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Annots [4 0 R 5 0 R] >>",
        b"<< /Type /Annot /Subtype /Widget /FT /Tx /T (name) /Rect [72 700 300 720] /P 3 0 R "
        b"/DA (/Helv 12 Tf 0 g) /V () >>",
        b"<< /Type /Annot /Subtype /Widget /FT /Btn /T (agree) /Rect [72 650 90 668] /P 3 0 R "
        b"/V /Off /AS /Off /AP << /N << /Yes 6 0 R /Off 6 0 R >> >> >>",
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 18 18] /Length 0 >>\nstream\n\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ])


class _Coder:
    def __init__(self, root):
        self.root = root
        self.config = _FakeConfig()

    async def _get_sandbox_subpath(self, sandbox, path):
        return os.path.join(self.root, sandbox, path)


class PdfModuleTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_pdf_test_")
        os.makedirs(os.path.join(self.tmp, "sb"))
        self.coder = _Coder(self.tmp)
        self.pdf = pdf_mod.Pdf()
        self.pdf.config = _FakeConfig({"page_size": "A4", "font_path": ""})
        self.pdf.manager = types.SimpleNamespace(modules={"coder": self.coder})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _put(self, name, data):
        with open(os.path.join(self.tmp, "sb", name), "wb") as f:
            f.write(data)

    def _reader(self, name):
        with open(os.path.join(self.tmp, "sb", name), "rb") as f:
            return PdfReader(io.BytesIO(f.read()))

    @unittest.skipIf(fpdf is None, "fpdf2 not installed")
    async def test_create_writes_markdown_as_pdf(self):
        content = ("# Offer\nDear **Sam**, here is the *revised* offer.\n\n- one\n  - nested\n1. first\n\n"
                   "| Item | Price |\n|---|---|\n| Desk | 120 |\n\n```\ncode\n```\n> quoted\n\n---\nThe end")
        result = await self.pdf.create("sb", "out/offer.pdf", content, title="Offer")
        self.assertTrue(result["success"], result)
        reader = self._reader("out/offer.pdf")
        text = reader.pages[0].extract_text()
        for expected in ("Offer", "Sam", "revised", "nested", "Desk", "120", "code", "quoted", "The end"):
            self.assertIn(expected, text)
        self.assertNotIn("**", text)
        self.assertEqual(reader.metadata.get("/Title"), "Offer")

        again = await self.pdf.create("sb", "out/offer.pdf", "x")
        self.assertFalse(again["success"])
        self.assertIn("already exists", again["data"])
        self.assertTrue((await self.pdf.create("sb", "out/offer.pdf", "x", overwrite=True))["success"])
        self.assertFalse((await self.pdf.create("sb", "out/offer.txt", "x"))["success"])

    async def test_writes_are_refused_in_read_only_mode_and_without_the_coder(self):
        self._put("a.pdf", _pages_pdf("A"))
        self.coder.config.set("read-only", True)
        result = await self.pdf.assemble("sb", "b.pdf", [{"path": "a.pdf"}])
        self.assertFalse(result["success"])
        self.assertIn("read-only", result["data"])

        self.pdf.manager.modules = {}
        self.assertIn("coder module", (await self.pdf.info("sb", "a.pdf"))["data"])

    async def test_a_coder_switched_off_is_not_used(self):
        # a module switched off stays loaded until a restart
        self._put("a.pdf", _pages_pdf("A"))
        _enabled_modules.remove("coder")
        self.addCleanup(_enabled_modules.append, "coder")
        self.assertIn("coder module", (await self.pdf.info("sb", "a.pdf"))["data"])
        result = await self.pdf.assemble("sb", "b.pdf", [{"path": "a.pdf"}])
        self.assertIn("coder module", result["data"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "sb", "b.pdf")))

    async def test_assemble_parses_each_file_once(self):
        self._put("abc.pdf", _pages_pdf("Alpha", "Bravo", "Charlie"))
        loads = []
        original = self.pdf._load

        def counting(full, path):
            loads.append(path)
            return original(full, path)
        self.pdf._load = counting
        result = await self.pdf.assemble("sb", "out.pdf", [{"path": "abc.pdf", "pages": "3"},
                                                           {"path": "abc.pdf", "pages": "1"}])
        self.assertTrue(result["success"], result)
        self.assertEqual(loads, ["abc.pdf"])

    async def test_info(self):
        self._put("three.pdf", _pages_pdf("A", "B", "C"))
        info = (await self.pdf.info("sb", "three.pdf"))["data"]
        self.assertEqual(info["pages"], 3)
        self.assertEqual(info["page_sizes"], ["216x279mm (3 pages)"])
        self.assertEqual(info["form_fields"], [])
        self.assertFalse((await self.pdf.info("sb", "missing.pdf"))["success"])

    async def test_assemble_reorders_rotates_and_merges(self):
        self._put("abc.pdf", _pages_pdf("Alpha", "Bravo", "Charlie"))
        self._put("x.pdf", _pages_pdf("Xray"))
        result = await self.pdf.assemble("sb", "out.pdf", [
            {"path": "abc.pdf", "pages": "3,1"},
            {"path": "x.pdf", "rotate": 90},
            {"path": "abc.pdf", "pages": "2-"},
        ])
        self.assertTrue(result["success"], result)
        reader = self._reader("out.pdf")
        texts = [page.extract_text() for page in reader.pages]
        self.assertEqual(texts, ["Charlie", "Alpha", "Xray", "Bravo", "Charlie"])
        self.assertEqual(reader.pages[2].rotation, 90)

        for parts, message in (([{"path": "abc.pdf", "pages": "4"}], "outside"),
                               ([{"path": "abc.pdf", "pages": "x"}], "Can't read"),
                               ([{"path": "abc.pdf", "rotate": 45}], "multiple of 90"),
                               ([], "at least one"),
                               ([{"pages": "1"}], "path")):
            result = await self.pdf.assemble("sb", "bad.pdf", parts)
            self.assertFalse(result["success"])
            self.assertIn(message, result["data"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "sb", "bad.pdf")))

    async def test_assemble_can_replace_its_own_input(self):
        self._put("abc.pdf", _pages_pdf("Alpha", "Bravo", "Charlie"))
        result = await self.pdf.assemble("sb", "abc.pdf", [{"path": "abc.pdf", "pages": "1,3"}], overwrite=True)
        self.assertTrue(result["success"], result)
        self.assertEqual([p.extract_text() for p in self._reader("abc.pdf").pages], ["Alpha", "Charlie"])

    async def test_fill_form(self):
        self._put("form.pdf", _form_pdf())
        fields = {f["name"]: f for f in (await self.pdf.info("sb", "form.pdf"))["data"]["form_fields"]}
        self.assertEqual(fields["name"]["type"], "text")
        self.assertEqual(fields["agree"]["type"], "checkbox or radio")
        self.assertIn("/Yes", fields["agree"]["values"])

        result = await self.pdf.fill_form("sb", "form.pdf", "filled.pdf", {"name": "Sam Lee", "agree": True})
        self.assertTrue(result["success"], result)
        filled = self._reader("filled.pdf").get_fields()
        self.assertEqual(filled["name"].get("/V"), "Sam Lee")
        self.assertEqual(filled["agree"].get("/V"), "/Yes")

        unknown = await self.pdf.fill_form("sb", "form.pdf", "x.pdf", {"nope": "1"})
        self.assertFalse(unknown["success"])
        self.assertIn("nope", unknown["data"])
        self._put("plain.pdf", _pages_pdf("A"))
        self.assertIn("no form fields", (await self.pdf.fill_form("sb", "plain.pdf", "y.pdf", {"a": 1}))["data"])

    def test_page_ranges(self):
        pages = self.pdf._page_numbers
        self.assertEqual(pages(None, 3), [0, 1, 2])
        self.assertEqual(pages("all", 2), [0, 1])
        self.assertEqual(pages(" 2-3, 1 ", 3), [1, 2, 0])
        self.assertEqual(pages("2-", 4), [1, 2, 3])
        for bad in ("0", "3-2", "5", "a-b"):
            with self.assertRaises(ValueError):
                pages(bad, 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
