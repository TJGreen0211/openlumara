import asyncio
import io
import os

import regex

import core


class Pdf(core.module.Module):
    """Lets your AI make and change PDF files in the coder's sandboxes, such as the files attached in a chat: write a new PDF from text, pull out, reorder, rotate or remove pages, merge PDFs, and fill in forms. Needs the coder module. The AI reads a PDF's text with the coder's file_read."""  # noqa: E501

    category = "utilities"

    dependencies = ["fpdf2>=2.7"]

    settings = {
        "page_size": {
            "type": "select",
            "options": ["A4", "Letter", "Legal", "A5"],
            "default": "A4",
            "description": "Paper size of the PDFs the AI writes."
        },
        "font_path": {
            "type": "text",
            "default": "",
            "description": ("A TrueType font (.ttf) for the PDFs the AI writes. Leave empty to use a system font "
                            "(Arial, DejaVu Sans or Liberation Sans). Without one, PDFs use Helvetica, which only "
                            "has Western European letters.")
        }
    }

    # (regular, bold, italic, bold italic); the first set whose regular file exists is used
    system_fonts = [
        ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf",
         "C:/Windows/Fonts/ariali.ttf", "C:/Windows/Fonts/arialbi.ttf"),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
         "/usr/share/fonts/truetype/dejavu/DejaVuSans-BoldOblique.ttf"),
        ("/usr/share/fonts/TTF/DejaVuSans.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
         "/usr/share/fonts/TTF/DejaVuSans-Oblique.ttf", "/usr/share/fonts/TTF/DejaVuSans-BoldOblique.ttf"),
        ("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-Italic.ttf",
         "/usr/share/fonts/truetype/liberation/LiberationSans-BoldItalic.ttf"),
        ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
         "/System/Library/Fonts/Supplemental/Arial Italic.ttf",
         "/System/Library/Fonts/Supplemental/Arial Bold Italic.ttf"),
        ("/Library/Fonts/Arial.ttf", "/Library/Fonts/Arial Bold.ttf",
         "/Library/Fonts/Arial Italic.ttf", "/Library/Fonts/Arial Bold Italic.ttf"),
    ]

    # what helvetica can't show, swapped for what it can
    latin1_swaps = {
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
        "\u2026": "...", "\u2022": "-", "\u00a0": " ", "\u2192": "->", "\u2190": "<-", "\u2212": "-",
    }

    async def on_system_prompt(self):
        if core.config.get("model", "dynamic_tool_loading", default=True):
            return " ".join(filter(None, (
                "Use the pdf tools to write a PDF or change one (pages, merging, forms).",
                core.tool_loader.tools_hint("pdf"))))
        return None

    # -----------------
    # helper functions
    # -----------------
    def _coder(self):
        """
        the coder module, which keeps the files, while it's on. a module switched off
        stays loaded until a restart, so being loaded isn't enough
        """
        coder = (getattr(self.manager, "modules", None) or {}).get("coder")
        if coder is None or "coder" not in (core.config.get("modules", "enabled", []) or []):
            raise ValueError("The pdf tools need the coder module, which keeps the files")
        return coder

    async def _path(self, sandbox: str, path: str):
        """resolves a sandbox path through the coder, which keeps it inside the (per-user) sandbox"""
        return await self._coder()._get_sandbox_subpath(sandbox, path)

    async def _source(self, sandbox: str, path: str):
        """the full path of an existing pdf to read"""
        full = await self._path(sandbox, path)
        if not os.path.isfile(full):
            raise FileNotFoundError(f"{path} does not exist")
        return full

    async def _output_path(self, sandbox: str, path: str, overwrite: bool):
        if self._coder().config.get("read-only"):
            raise ValueError("The coder is in read-only mode, so no files can be written")
        if not str(path).lower().endswith(".pdf"):
            raise ValueError("The output path must end in .pdf")
        full = await self._path(sandbox, path)
        if os.path.exists(full) and not overwrite:
            raise ValueError(f"{path} already exists. Pick a new name, or pass overwrite=true to replace it")
        return full

    def _write(self, full: str, data: bytes):
        # atomic_write's temp file is a hidden, unique sibling, so a failed write
        # leaves nothing the Files tab would list
        os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
        core.storage.atomic_write(full, data, binary=True)

    # the pdf work below (parsing, page changes, writing) is blocking: the tools run
    # it in a worker thread, after resolving their paths

    def _load(self, full: str, path: str):
        """reads the whole file first, so writing the result over it can't break the read"""
        from pypdf import PdfReader

        with open(full, "rb") as f:
            reader = PdfReader(io.BytesIO(f.read()))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                raise ValueError(f"{path} is password protected")
        return reader

    def _page_numbers(self, spec, count: int):
        """'1-3, 5, 8-' (1-based, '8-' runs to the end) to 0-based indexes, in the order given"""
        if spec in (None, "", "all"):
            return list(range(count))
        indexes = []
        for part in str(spec).replace(" ", "").split(","):
            if not part:
                continue
            match = regex.fullmatch(r"(\d+)(?:-(\d*))?", part)
            if not match:
                raise ValueError(f"Can't read the page range '{part}'. Use something like 1-3,5,8-")
            start = int(match.group(1))
            end = start if match.group(2) is None else (int(match.group(2)) if match.group(2) else count)
            if start < 1 or end > count or start > end:
                raise ValueError(f"Pages {part} are outside 1-{count}")
            indexes.extend(range(start - 1, end))
        return indexes

    def _fonts(self):
        """the font files to use: the setting, then the system fonts, else None (helvetica)"""
        configured = (self.config.get("font_path") or "").strip()
        if configured:
            configured = os.path.expanduser(configured)
            if os.path.isfile(configured):
                return (configured, None, None, None)
            self.log("pdf", f"font_path {configured} doesn't exist; using a system font")
        for fonts in self.system_fonts:
            if os.path.isfile(fonts[0]):
                return fonts
        return None

    def _runs(self, text: str):
        """splits a line into (text, style) runs for **bold**, *italic* and ***both***"""
        runs = []
        for part in regex.split(r"(\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|(?<![\w*])\*[^*\s][^*]*\*(?![\w*]))", text):
            if not part:
                continue
            if part.startswith("***") and part.endswith("***") and len(part) > 6:
                runs.append((part[3:-3], "BI"))
            elif part.startswith("**") and part.endswith("**") and len(part) > 4:
                runs.append((part[2:-2], "B"))
            elif part.startswith("*") and part.endswith("*") and len(part) > 2:
                runs.append((part[1:-1], "I"))
            else:
                runs.append((part, ""))
        return runs

    def _render(self, content: str, title: str = None):
        """turns Markdown-style text into PDF bytes"""
        from fpdf import FPDF

        pdf = FPDF(format=self.config.get("page_size") or "A4")
        pdf.set_auto_page_break(True, margin=18)
        pdf.set_margins(18, 18, 18)
        if title:
            pdf.set_title(title)

        fonts = self._fonts()
        if fonts:
            family = "body"
            regular = fonts[0]
            for style, file in zip(("", "B", "I", "BI"), fonts):
                pdf.add_font(family, style=style, fname=file if file and os.path.isfile(file) else regular)
            clean = lambda s: s  # noqa: E731
        else:
            family = "helvetica"
            clean = lambda s: "".join(self.latin1_swaps.get(c, c) for c in s).encode(  # noqa: E731
                "latin-1", "replace").decode("latin-1")
        bullet = "\u2022" if fonts else "-"

        pdf.add_page()
        base = 11

        def paragraph(text, size=base, style="", indent=0.0, marker=None, after=2.0):
            height = size * 0.5
            left = pdf.l_margin
            marker_width = 6 if marker else 0
            pdf.set_left_margin(left + indent + marker_width)
            pdf.set_x(left + indent)
            if marker:
                pdf.set_font(family, style="", size=size)
                pdf.cell(marker_width, height, clean(marker))
            for run, run_style in self._runs(text):
                combined = "".join(sorted(set(style + run_style), key="BI".index))
                pdf.set_font(family, style=combined, size=size)
                pdf.write(height, clean(run))
            pdf.ln(height + after)
            pdf.set_left_margin(left)

        def table(rows):
            pdf.set_font(family, size=base - 1)
            with pdf.table(text_align="LEFT", line_height=(base - 1) * 0.5 + 1) as tbl:
                for cells in rows:
                    row = tbl.row()
                    for cell in cells:
                        row.cell(clean(regex.sub(r"\*+", "", cell)))
            pdf.ln(3)

        def code_block(code):
            # courier is a built-in font: latin-1 only, whatever the body font is
            text = "".join(self.latin1_swaps.get(c, c) for c in "\n".join(code))
            pdf.set_font("courier", size=base - 2)
            pdf.multi_cell(0, (base - 2) * 0.5, text.encode("latin-1", "replace").decode("latin-1"))
            pdf.ln(3)

        lines = content.replace("\r\n", "\n").split("\n")
        pending = []   # lines of the paragraph being built
        rows = []      # rows of the table being built
        in_code = False
        code_lines = []

        def flush():
            if pending:
                paragraph(" ".join(line.strip() for line in pending))
                pending.clear()
            if rows:
                table([list(r) for r in rows])
                rows.clear()

        for line in lines:
            stripped = line.strip()

            if stripped.startswith("```"):
                if in_code:
                    code_block(code_lines)
                    code_lines = []
                else:
                    flush()
                in_code = not in_code
                continue
            if in_code:
                code_lines.append(line)
                continue

            if stripped.startswith("|") and stripped.endswith("|"):
                if pending:
                    paragraph(" ".join(p.strip() for p in pending))
                    pending.clear()
                cells = [c.strip() for c in stripped.strip("|").split("|")]
                if not all(regex.fullmatch(r":?-{2,}:?", c) for c in cells):
                    rows.append(cells)
                continue

            heading = regex.match(r"(#{1,6})\s+(.*)", stripped)
            bullet_match = regex.match(r"(\s*)[-*+]\s+(.*)", line)
            number_match = regex.match(r"(\s*)(\d+)[.)]\s+(.*)", line)

            if not stripped:
                flush()
            elif heading:
                flush()
                level = len(heading.group(1))
                size = {1: 20, 2: 16, 3: 13}.get(level, 12)
                pdf.ln(2 if level > 1 else 0)
                paragraph(heading.group(2), size=size, style="B", after=3)
            elif regex.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
                flush()
                y = pdf.get_y() + 1
                pdf.line(pdf.l_margin, y, pdf.w - pdf.r_margin, y)
                pdf.ln(4)
            elif bullet_match:
                flush()
                level = len(bullet_match.group(1).replace("\t", "    ")) // 2
                paragraph(bullet_match.group(2), indent=4 + level * 6, marker=bullet, after=1)
            elif number_match:
                flush()
                level = len(number_match.group(1).replace("\t", "    ")) // 2
                paragraph(number_match.group(3), indent=4 + level * 6, marker=f"{number_match.group(2)}.", after=1)
            elif stripped.startswith(">"):
                flush()
                paragraph(stripped.lstrip("> "), style="I", indent=6)
            else:
                if rows:
                    flush()
                pending.append(line)

        if in_code and code_lines:
            code_block(code_lines)
        flush()

        return bytes(pdf.output())

    # ------
    # tools
    # ------
    @core.module.tool
    async def info(self, sandbox: str, path: str):
        """Shows a PDF's page count, page sizes, title and author, and its form fields (name, type, current
        value and the values a field takes). Read the PDF's text with coder_file_read."""
        try:
            full = await self._source(sandbox, path)
            return self.result(await asyncio.to_thread(self._info, full, path))
        except Exception as e:
            return self.result(str(e), success=False)

    def _info(self, full: str, path: str):
        reader = self._load(full, path)
        sizes = []
        for page in reader.pages:
            box = page.mediabox
            size = f"{round(float(box.width) / 72 * 25.4)}x{round(float(box.height) / 72 * 25.4)}mm"
            if not sizes or sizes[-1][0] != size:
                sizes.append([size, 1])
            else:
                sizes[-1][1] += 1

        fields = []
        for name, field in (reader.get_fields() or {}).items():
            kind = {"/Tx": "text", "/Btn": "checkbox or radio", "/Ch": "choice", "/Sig": "signature"}.get(
                field.get("/FT"), str(field.get("/FT") or "unknown"))
            entry = {"name": name, "type": kind, "value": str(field.get("/V")) if field.get("/V") is not None else None}
            options = field.get("/_States_") or field.get("/Opt")
            if options:
                entry["values"] = [str(o[0] if isinstance(o, list) else o) for o in options]
            fields.append(entry)

        metadata = reader.metadata or {}
        return {
            "pages": len(reader.pages),
            "page_sizes": [f"{size} ({count} page{'s' if count != 1 else ''})" for size, count in sizes],
            "title": metadata.get("/Title"),
            "author": metadata.get("/Author"),
            "form_fields": fields,
        }

    @core.module.tool(approval=True, reason="write a PDF file")
    async def create(self, sandbox: str, path: str, content: str, title: str = None, overwrite: bool = False):
        """Writes a new PDF from Markdown-style text: # headings, paragraphs (separated by a blank line),
        - bullet and 1. numbered lists (indent 2 spaces per level), **bold**, *italic*, > quotes, ---
        lines, | pipe | tables | and ``` code blocks. To change the wording of an existing PDF, read it
        with coder_file_read, then write the revised text to a new path with this tool (e.g.
        report-edited.pdf next to report.pdf). Never overwrites a file unless overwrite is true."""
        try:
            full = await self._output_path(sandbox, path, overwrite)
            data = await asyncio.to_thread(self._render, content, title)
            await asyncio.to_thread(self._write, full, data)
        except Exception as e:
            return self.result(str(e), success=False)
        return self.result(f"Wrote {path}")

    @core.module.tool(approval=True, reason="write a PDF file")
    async def assemble(self, sandbox: str, output_path: str, parts: list, overwrite: bool = False):
        """Builds a new PDF from pages of existing ones. parts is a list of
        {"path": "a.pdf", "pages": "1-3,5,8-", "rotate": 90}: pages (1-based, in the order you want them;
        "8-" runs to the end; leave it out for every page) and rotate (clockwise, a multiple of 90) are
        optional. This pulls out, reorders, removes (leave a page out), rotates and merges pages."""
        try:
            full = await self._output_path(sandbox, output_path, overwrite)
            if not parts:
                raise ValueError("Give at least one part")
            sources = []
            for part in parts:
                if not isinstance(part, dict) or not part.get("path"):
                    raise ValueError('Each part needs a "path"')
                rotate = int(part.get("rotate") or 0)
                if rotate % 90:
                    raise ValueError("rotate must be a multiple of 90")
                sources.append((await self._source(sandbox, part["path"]), part["path"], part.get("pages"), rotate))
            count = await asyncio.to_thread(self._assemble, sources, full)
        except Exception as e:
            return self.result(str(e), success=False)
        return self.result(f"Wrote {output_path} ({count} pages)")

    def _assemble(self, sources: list, full: str):
        """sources: [(full path, path, pages, rotate)]. returns the page count"""
        from pypdf import PdfWriter

        writer = PdfWriter()
        readers = {}   # a file named in several parts is parsed once
        for source, path, pages, rotate in sources:
            if source not in readers:
                readers[source] = self._load(source, path)
            reader = readers[source]
            for index in self._page_numbers(pages, len(reader.pages)):
                page = writer.add_page(reader.pages[index])
                if rotate:
                    page.rotate(rotate)
        buffer = io.BytesIO()
        writer.write(buffer)
        self._write(full, buffer.getvalue())
        return len(writer.pages)

    @core.module.tool(approval=True, reason="write a filled-in PDF file")
    async def fill_form(self, sandbox: str, path: str, output_path: str, fields: dict, overwrite: bool = False):
        """Fills in a PDF form and saves it to output_path. fields maps field names (see pdf_info) to values;
        for a checkbox or radio button use one of the values pdf_info lists for it (e.g. "/Yes", or "/Off"
        to clear it)."""
        try:
            full = await self._output_path(sandbox, output_path, overwrite)
            source = await self._source(sandbox, path)
            await asyncio.to_thread(self._fill_form, source, path, fields, full)
        except Exception as e:
            return self.result(str(e), success=False)
        return self.result(f"Filled {len(fields)} field{'s' if len(fields) != 1 else ''} and wrote {output_path}")

    def _fill_form(self, source: str, path: str, fields: dict, full: str):
        from pypdf import PdfWriter
        from pypdf.generic import NameObject

        reader = self._load(source, path)
        known = reader.get_fields() or {}
        if not known:
            raise ValueError(f"{path} has no form fields")
        unknown = [name for name in fields if name not in known]
        if unknown:
            raise ValueError(f"No such fields: {', '.join(unknown)}. Use pdf_info to list them")

        values = {}
        for name, value in fields.items():
            if isinstance(value, bool):
                value = "/Yes" if value else "/Off"
            values[name] = NameObject(value) if isinstance(value, str) and value.startswith("/") else str(value)

        writer = PdfWriter(clone_from=reader)
        writer.set_need_appearances_writer(True)
        for page in writer.pages:
            writer.update_page_form_field_values(page, values, auto_regenerate=False)
        buffer = io.BytesIO()
        writer.write(buffer)
        self._write(full, buffer.getvalue())
