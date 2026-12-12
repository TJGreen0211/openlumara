import asyncio
import base64
import binascii
import copy
import json
import mimetypes
import os
import re
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile

import core
import channels.webui.api as webui
import channels.webui.utils as webui_utils

# fork: this module is the fork's rewrite of upstream's docs module (UPSTREAM_PARITY.md).
# upstream reads admin-configured folders shared by every user; here every user has their
# own docs (data/{username}/docs/), and only the bundled OpenLumara docs are shared.
# the system prompt lists each doc's name and one-line description, never its contents.

# the docs that ship with OpenLumara: shared and read-only
BUNDLED_FOLDER = "openlumara"
BUNDLED_PATH = os.path.join("docs", "openlumara")
# the user's own docs: flat, in data/{username}/docs/ (data/docs/ without a user)
USER_FOLDER = "user"
USER_DATA_FOLDER = "docs"
# descriptions and the auto-describe switch, kept beside the files (hidden from listings)
INDEX_FILE = ".docs.json"

PROMPT_LIMIT = 30           # most docs listed in the system prompt
DESCRIPTION_LIMIT = 200     # characters of a description
READ_CHUNK = 30000          # characters docs_read returns at once
DESCRIBE_TEXT_LIMIT = 6000  # characters of a doc the AI sees when describing it
DESCRIBE_TIMEOUT = 120      # seconds before an AI description gives up
PREVIEW_LIMIT = 10 * 1024 * 1024  # largest image the panel previews inline
DOCX_XML_LIMIT = 64 * 1024 * 1024

IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp", "svg", "avif", "bmp", "ico"}
FONT_EXTENSIONS = {"ttf", "otf", "woff", "woff2"}
MARKDOWN_EXTENSIONS = {"md", "markdown"}

DESCRIBE_PROMPT = """\
Write a description of the document below for an assistant's list of reference files. \
The assistant only sees this description and decides from it whether to open the document, \
so say what the document contains and when to use it. \
One sentence, at most 25 words. Reply with the sentence only.

File name: {name}

<document>
{text}
</document>"""

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


class Docs(core.module.Module):
    """Your own reference docs, available in every chat. Upload files in the Docs tab (guidelines, \
templates, logos, fonts...) and the AI sees each one's name and short description, and reads a doc \
when a task calls for it. Each user has their own docs. TJ-GPT's own documentation is included."""

    category = "core"

    settings = {
        "insert_system_prompt": {
            "description": (
                "Lists each user's docs in the system prompt, by name and one-line description, so the AI "
                "knows when to read one. Only the descriptions are added, never the docs themselves."
            ),
            "default": True
        },
        "max_file_size_mb": {
            "description": "Largest file (in MB) a user can add to their docs.",
            "default": 15,
            "min": 1,
            "max": 24
        }
    }

    async def on_ready(self):
        # (index path, doc id) of AI descriptions being written right now
        self._describing = set()
        self._tasks = set()
        self._index_locks = {}
        # the last index read or written per folder, kept when a later read fails
        self._index_cache = {}

        if self.config.get("insert_system_prompt"):
            self.disabled_tools.append("get_topics")

    # -------------------------
    #   folders
    # -------------------------

    def _bundled_path(self):
        return core.get_path(BUNDLED_PATH)

    def _user_path(self):
        """the current user's docs folder (global data/docs/ without a user)"""
        path = os.path.join(core.get_data_path(), USER_DATA_FOLDER)
        os.makedirs(path, exist_ok=True)
        return path

    def _folder_names(self):
        names = [USER_FOLDER]
        if os.path.isdir(self._bundled_path()):
            names.append(BUNDLED_FOLDER)
        return names

    def _strip_folder(self, folder: str, path: str):
        """the AI sometimes repeats the folder name in front of a path"""
        path = (path or "").replace("\\", "/")
        if path == folder:
            return ""
        if path.startswith(folder + "/"):
            return path[len(folder) + 1:]
        return path

    # -------------------------
    #   file kinds and text
    # -------------------------

    def _ext(self, name: str):
        return os.path.splitext(name)[1].lstrip(".").lower()

    def _kind(self, name: str):
        ext = self._ext(name)
        if ext in IMAGE_EXTENSIONS:
            return "image"
        if ext in FONT_EXTENSIONS:
            return "font"
        if ext == "pdf":
            return "pdf"
        if ext == "docx":
            return "word"
        return "file"

    def _extract_text(self, path: str):
        """a file's text: PDF and Word documents are extracted, anything else is read as utf-8.
        raises ValueError for files that aren't text (images, fonts...)"""
        if self._kind(path) in ("image", "font"):
            raise ValueError("This is not a text document")
        with open(path, "rb") as f:
            head = f.read(1024)
        # by extension or header only: a text doc that mentions "%PDF-" is still text
        if self._ext(path) == "pdf" or head.startswith(b"%PDF-"):
            return self._pdf_text(path)
        if head.startswith(b"PK") and self._ext(path) == "docx":
            return self._docx_text(path)
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except UnicodeDecodeError:
            raise ValueError("This file can't be read as text")

    def _pdf_text(self, path: str):
        from pypdf import PdfReader

        reader = PdfReader(path)
        texts = [(page.extract_text() or "").strip() for page in reader.pages]
        if not any(texts):
            return ""
        return "\n\n".join(f"--- page {number} of {len(texts)} ---\n{text}"
                           for number, text in enumerate(texts, start=1))

    def _docx_text(self, path: str):
        """the paragraphs of a Word document. text box paragraphs follow the paragraph they sit
        in; the Fallback copy Word keeps of each box is skipped, so nothing is read twice"""
        with zipfile.ZipFile(path) as archive:
            if archive.getinfo("word/document.xml").file_size > DOCX_XML_LIMIT:
                raise ValueError("This Word document is too large to read as text")
            root = ET.fromstring(archive.read("word/document.xml"))

        paragraphs = []

        def paragraph(element, out):
            parts, nested = [], []

            def collect(parent):
                for child in parent:
                    if child.tag == MC_FALLBACK:
                        continue
                    if child.tag == W_NS + "p":
                        paragraph(child, nested)
                        continue
                    if child.tag == W_NS + "t":
                        parts.append(child.text or "")
                    elif child.tag == W_NS + "tab":
                        parts.append("\t")
                    elif child.tag in (W_NS + "br", W_NS + "cr"):
                        parts.append("\n")
                    collect(child)

            collect(element)
            out.append("".join(parts))
            out.extend(nested)

        def walk(parent):
            for child in parent:
                if child.tag == MC_FALLBACK:
                    continue
                if child.tag == W_NS + "p":
                    paragraph(child, paragraphs)
                else:
                    walk(child)

        walk(root)
        return "\n".join(paragraphs)

    def _clip(self, text: str):
        text = " ".join((text or "").split())
        if len(text) > DESCRIPTION_LIMIT:
            text = text[:DESCRIPTION_LIMIT - 1].rstrip() + "…"
        return text

    def _fallback_description(self, path: str, name: str, text: str = None):
        """the description used when none was given and the AI doesn't write one:
        the doc's first heading or line, or what kind of file it is"""
        kind = self._kind(name)
        ext = self._ext(name).upper()
        if kind == "image":
            return f"{ext} image."
        if kind == "font":
            return f"{ext} font."
        if text is None:
            try:
                text = self._extract_text(path)
            except Exception:
                text = ""
        for line in text.splitlines():
            line = line.strip().lstrip("#").strip()
            if line and not line.startswith("--- page "):
                return self._clip(line)
        return f"{ext} file." if ext else "File."

    def _ai_text(self, reply: str):
        """the one-line description in an AI reply, or "" """
        reply = re.sub(r"<think>.*?</think>", "", reply or "", flags=re.DOTALL)
        for line in reply.splitlines():
            line = line.strip().strip('"\'“”').strip()
            if line:
                return self._clip(line)
        return ""

    # -------------------------
    #   the user's docs index
    # -------------------------

    def _lock(self, folder: str):
        lock = self._index_locks.get(folder)
        if lock is None:
            lock = self._index_locks[folder] = asyncio.Lock()
        return lock

    def _read_index(self, folder: str):
        """the folder's index. a failed read never gives an empty index that would be saved over
        the descriptions. a corrupt or deleted file is replaced by the last good copy, if there is
        one (a corrupt file is first moved aside, .docs.json.corrupt-<time>). a file that can't be
        opened right now (locked, no permission) gives the last good copy, or raises"""
        path = os.path.join(folder, INDEX_FILE)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("the index is not a JSON object")
        except FileNotFoundError:
            cached = self._index_cache.get(folder)
            if cached is None:
                data = {}
            else:
                self.log("docs", f"{path} is gone, writing back the last good copy")
                data = copy.deepcopy(cached)
                self._write_index(folder, data)
                return data
        except Exception as e:
            corrupt = isinstance(e, (ValueError, UnicodeDecodeError))
            cached = self._index_cache.get(folder)
            if not corrupt and cached is None:
                raise
            if corrupt:
                backup = f"{path}.corrupt-{int(time.time())}"
                os.replace(path, backup)
                self.log("docs", f"{path} was corrupt, moved it to {backup}: {core.detail_error(e)}")
            if cached is None:
                data = {}
            else:
                self.log("docs", f"could not read {path}, using the last good copy: {core.detail_error(e)}")
                data = copy.deepcopy(cached)
                if corrupt:
                    self._write_index(folder, data)
                return data
        if not isinstance(data.get("files"), dict):
            data["files"] = {}
        data.setdefault("auto_describe", True)
        self._index_cache[folder] = copy.deepcopy(data)
        return data

    def _write_index(self, folder: str, data: dict):
        core.storage.atomic_write(os.path.join(folder, INDEX_FILE), json.dumps(data, indent=2))
        self._index_cache[folder] = copy.deepcopy(data)

    def _file_names(self, folder: str):
        return sorted(
            entry for entry in os.listdir(folder)
            if not entry.startswith(".") and os.path.isfile(os.path.join(folder, entry))
        )

    async def _user_docs(self):
        """(folder, index, [doc...]) for the current user. index entries follow the files on disk:
        files added by hand get a fallback description, entries for removed files are dropped,
        and a description whose AI run was lost (a restart) falls back too"""
        folder = self._user_path()
        async with self._lock(folder):
            index = self._read_index(folder)
            names = await asyncio.to_thread(self._file_names, folder)
            entries = index["files"]
            changed = False

            for name in list(entries):
                if name not in names:
                    del entries[name]
                    changed = True

            for name in names:
                entry = entries.get(name)
                if not isinstance(entry, dict):
                    path = os.path.join(folder, name)
                    entries[name] = {
                        "id": uuid.uuid4().hex,
                        "description": await asyncio.to_thread(self._fallback_description, path, name),
                        "source": "auto",
                        "added": time.time(),
                    }
                    changed = True
                elif entry.get("pending") and (folder, entry.get("id")) not in self._describing:
                    entry.pop("pending", None)
                    entry["source"] = "auto"
                    changed = True

            if changed:
                self._write_index(folder, index)

        docs = []
        for name in names:
            entry = entries[name]
            try:
                size = os.path.getsize(os.path.join(folder, name))
            except OSError:
                size = 0
            docs.append({
                "name": name,
                "description": entry.get("description") or "",
                "source": entry.get("source", "auto"),
                "pending": bool(entry.get("pending")),
                "kind": self._kind(name),
                "size": size,
            })
        return folder, index, docs

    def _user_file(self, folder: str, name: str):
        """full path of one of the user's docs"""
        name = (name or "").replace("\\", "/")
        if not name or "/" in name or name.startswith(".") or name in ("..", "."):
            raise ValueError("Invalid doc name")
        path = core.sandbox_path(folder, name)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"There is no doc named '{name}'")
        return path

    def _safe_name(self, filename: str):
        """a file name that every filesystem takes, keeping the user's own name"""
        name = os.path.basename((filename or "").replace("\\", "/"))
        name = re.sub(r'[\x00-\x1f<>:"/\\|?*]+', "_", name).strip(" .")
        stem, ext = os.path.splitext(name)
        stem = stem.strip(" .") or "doc"
        reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
        if stem.split(".")[0].upper() in reserved:
            stem = f"_{stem}"
        return stem[:100] + ext[:16]

    def _write_new_file(self, folder: str, filename: str, data: bytes):
        """writes data under the first free name (name-2.ext...) and returns that name"""
        stem, ext = os.path.splitext(self._safe_name(filename))
        number = 1
        while True:
            name = f"{stem}{ext}" if number == 1 else f"{stem}-{number}{ext}"
            try:
                with open(os.path.join(folder, name), "xb") as f:
                    f.write(data)
                return name
            except FileExistsError:
                number += 1

    def _max_bytes(self):
        return int(self.config.get("max_file_size_mb") or 15) * 1024 * 1024

    async def _add_doc(self, filename: str, data: bytes, description: str = None):
        """adds a file to the current user's docs. without a description the AI writes one
        (if the user's auto-describe switch is on), else the first line is used"""
        if not data:
            raise ValueError("The file is empty")
        if len(data) > self._max_bytes():
            raise ValueError(f"Docs can be at most {self.config.get('max_file_size_mb')}MB")

        folder = self._user_path()
        name = await asyncio.to_thread(self._write_new_file, folder, filename, data)
        path = os.path.join(folder, name)
        description = self._clip(description or "")

        text = None
        if not description:
            try:
                text = await asyncio.to_thread(self._extract_text, path)
            except Exception:
                text = ""

        async with self._lock(folder):
            index = self._read_index(folder)
            entry = {"id": uuid.uuid4().hex, "added": time.time()}
            if description:
                entry.update(description=description, source="user")
            else:
                entry.update(description=self._fallback_description(path, name, text), source="auto")
                if index.get("auto_describe", True) and (text or "").strip():
                    entry["pending"] = True
            index["files"][name] = entry
            self._write_index(folder, index)

        if entry.get("pending"):
            self._start_describing(folder, name, entry["id"], text)
        return {"name": name, "description": entry["description"], "pending": bool(entry.get("pending"))}

    # -------------------------
    #   AI descriptions
    # -------------------------

    def _start_describing(self, folder: str, name: str, doc_id: str, text: str):
        """writes the description in the background; the doc is listed with its fallback until then"""
        self._describing.add((folder, doc_id))
        task = asyncio.create_task(self._describe_in_background(folder, name, doc_id, text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _describe_in_background(self, folder: str, name: str, doc_id: str, text: str):
        description = ""
        try:
            description = await asyncio.wait_for(self._ai_description(name, text), DESCRIBE_TIMEOUT)
        except Exception as e:
            self.log("docs", f"could not write a description for {name}, using its first line: {core.detail_error(e)}")
        finally:
            try:
                async with self._lock(folder):
                    index = self._read_index(folder)
                    # the doc may have been renamed or deleted meanwhile: find it by id
                    for entry in index["files"].values():
                        if isinstance(entry, dict) and entry.get("id") == doc_id:
                            entry.pop("pending", None)
                            # a description the user typed meanwhile wins
                            if description and entry.get("source") != "user":
                                entry["description"] = description
                                entry["source"] = "ai"
                            self._write_index(folder, index)
                            break
            except Exception as e:
                self.log("docs", f"could not save the description of {name}: {core.detail_error(e)}")
            finally:
                self._describing.discard((folder, doc_id))

    async def _ai_description(self, name: str, text: str):
        prompt = DESCRIBE_PROMPT.format(name=name, text=(text or "")[:DESCRIBE_TEXT_LIMIT])
        response = await self.manager.API.send(
            [{"role": "user", "content": prompt}],
            use_tools=False,
            temperature=0.2,
            # a one-line summary: thinking only adds time
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
        if isinstance(response, core.api.APIError):
            raise RuntimeError(f"the AI request failed: {response}")
        description = self._ai_text(response.get("content", "") if isinstance(response, dict) else "")
        if not description:
            raise RuntimeError("the AI wrote no description")
        return description

    async def _describe(self, name: str, description: str = None, ai: bool = False):
        """sets a doc's description. with ai, the AI writes a new one (in the background)"""
        folder = self._user_path()
        path = self._user_file(folder, name)
        description = self._clip(description or "")
        text = None
        if not description:
            try:
                text = await asyncio.to_thread(self._extract_text, path)
            except Exception:
                text = ""

        async with self._lock(folder):
            index = self._read_index(folder)
            entry = index["files"].get(name)
            if not isinstance(entry, dict):
                entry = index["files"][name] = {"id": uuid.uuid4().hex, "added": time.time()}
            entry.pop("pending", None)
            if description:
                entry.update(description=description, source="user")
            else:
                entry.update(description=self._fallback_description(path, name, text), source="auto")
                if ai and (text or "").strip():
                    # a fresh id, so a description still being written for the old text is dropped
                    entry["id"] = uuid.uuid4().hex
                    entry["pending"] = True
            self._write_index(folder, index)

        if entry.get("pending"):
            self._start_describing(folder, name, entry["id"], text)
        return {"name": name, "description": entry["description"], "pending": bool(entry.get("pending"))}

    # -------------------------
    #   system prompt
    # -------------------------

    async def on_system_prompt(self):
        # fork: lists the user's own docs by name and description only, never their contents
        if not self.config.get("insert_system_prompt"):
            return None

        lines = []
        try:
            _, _, docs = await self._user_docs()
        except Exception as e:
            self.log("docs", f"could not list the user's docs: {core.detail_error(e)}")
            docs = []

        if docs:
            lines.append("## The user's docs")
            lines.append(
                f'Reference files the user keeps for every chat. When a task matches a doc\'s description, '
                f'read it with docs_read("{USER_FOLDER}", <name>) before you start, and follow it. '
                f'Don\'t read docs the task doesn\'t need.'
            )
            for doc in docs[:PROMPT_LIMIT]:
                lines.append(f"- {doc['name']}: {doc['description']}")
            more = len(docs) - PROMPT_LIMIT
            if more > 0:
                lines.append(f'- and {more} more: list them all with docs_list("{USER_FOLDER}")')
            if any(doc["kind"] in ("image", "font") for doc in docs):
                lines.append("Put an image or font from these docs into a site or this chat's files "
                             "with docs_copy_to_chat.")

        lines.append("When the user asks to save something as a doc, save text with docs_save and an existing "
                     "file (a chat file or one made in the coder) with docs_save_from_chat.")
        if os.path.isdir(self._bundled_path()):
            lines.append(f'For questions about TJ-GPT itself, browse the "{BUNDLED_FOLDER}" docs folder with '
                         'docs_list and docs_read before answering.')

        if not lines:
            return None
        if core.config.get("model", "dynamic_tool_loading", default=True):
            lines.append('Load the docs tools with tools_load("docs").')
        return "\n".join(lines)

    # -------------------------
    #   reading
    # -------------------------

    def _bundled_listing(self, subfolder: str = None):
        root = self._bundled_path()
        subfolder = self._strip_folder(BUNDLED_FOLDER, subfolder)
        base_path = core.sandbox_path(root, subfolder or "")
        contents = core.sandbox_listdir(root, subfolder or "")
        prefix = f"{subfolder}/" if subfolder else ""
        dirs = sorted(f"{prefix}{d}" for d in contents if os.path.isdir(os.path.join(base_path, d)))
        files = sorted(f"{prefix}{f}" for f in contents if os.path.isfile(os.path.join(base_path, f)))
        return {"subfolders": dirs, "files": files}

    def _bundled_file(self, path: str):
        path = self._strip_folder(BUNDLED_FOLDER, path)
        if not path:
            raise ValueError("No doc path given")
        full = core.sandbox_path(self._bundled_path(), path)
        if not os.path.isfile(full):
            raise FileNotFoundError(f"There is no doc at '{path}'")
        return full

    async def _doc_path(self, folder: str, path: str):
        if folder == USER_FOLDER:
            return self._user_file(self._user_path(), self._strip_folder(USER_FOLDER, path))
        if folder == BUNDLED_FOLDER:
            return self._bundled_file(path)
        raise ValueError(f"There is no docs folder named '{folder}'. Folders: {', '.join(self._folder_names())}")

    # -------------------------
    #   AI tools
    # -------------------------

    @core.module.tool
    async def get_topics(self):
        """lists the docs folders: "user" (the user's own docs) and "openlumara" (TJ-GPT's documentation)"""
        return self.result(self._folder_names())

    @core.module.tool
    async def list(self, folder: str, subfolder: str = None):
        """lists docs. folder "user" gives every one of the user's docs with its description;
        folder "openlumara" gives one level of TJ-GPT's documentation (pass a subfolder to go deeper)"""
        try:
            if folder == USER_FOLDER:
                _, _, docs = await self._user_docs()
                return self.result({"docs": [{"name": d["name"], "description": d["description"], "kind": d["kind"]}
                                             for d in docs]})
            if folder == BUNDLED_FOLDER:
                listing = self._bundled_listing(subfolder)
                listing["instruction"] = ("You can call docs_list again with a subfolder to navigate deeper, "
                                          "or use docs_read to read a file.")
                return self.result(listing)
            return self.result(f"There is no docs folder named '{folder}'. Folders: {', '.join(self._folder_names())}",
                               success=False)
        except Exception as e:
            return self.result(str(e), success=False)

    @core.module.tool
    async def read(self, folder: str, path: str, start: int = 0):
        """reads a doc as text (PDF and Word documents included). folder is "user" for the user's
        docs (path is the doc's name) or "openlumara". long docs come in parts: pass start to read on"""
        try:
            full = await self._doc_path(folder, path)
            if self._kind(full) in ("image", "font"):
                return self.result(f"'{path}' is {'an image' if self._kind(full) == 'image' else 'a font'}, not text. "
                                   "Put it in a site or this chat's files with docs_copy_to_chat.", success=False)
            text = await asyncio.to_thread(self._extract_text, full)
        except Exception as e:
            return self.result(str(e), success=False)

        if not text.strip():
            return self.result(f"'{path}' has no text to read (a scanned PDF has only images of its pages).",
                               success=False)
        start = max(0, int(start or 0))
        end = start + READ_CHUNK
        part = text[start:end]
        if start == 0 and end >= len(text):
            return self.result(part)
        note = f"[characters {start}-{min(end, len(text))} of {len(text)}"
        note += f"; read on with start={end}]" if end < len(text) else "; the end of the doc]"
        return self.result(f"{part}\n\n{note}")

    @core.module.tool
    async def describe(self, name: str, description: str):
        """changes the description of one of the user's docs. Use it only when the user asks."""
        try:
            return self.result(await self._describe(name, description))
        except Exception as e:
            return self.result(str(e), success=False)

    def _coder(self):
        """the coder module while it's on, else None (the WebUI's own check)"""
        return webui_utils.enabled_coder(self)

    def _current_chat_id(self):
        execution = core.current_execution.get()
        return execution.chat_id if execution is not None and execution.active else None

    @core.module.tool
    async def save(self, name: str, content: str, description: str = None):
        """saves text you write as a new doc in the user's docs, so every chat can use it.
        Use it when the user asks to save or keep something as a doc (a guide, notes, a summary...).
        name is the file name, e.g. "brand-guide.md" (.md is added when it has none); content is the
        whole text, Markdown for a .md doc. Leave description empty to have one written.
        For a file that already exists (a PDF, an image, a file you made in the coder), use docs_save_from_chat"""
        # fork: lets the AI save what it wrote without a file in the coder sandbox first
        if not (content or "").strip():
            return self.result("There is no text to save.", success=False)
        name = os.path.basename((name or "").replace("\\", "/")).strip() or "doc"
        if not self._ext(name):
            name += ".md"
        if self._kind(name) != "file":
            return self.result(f"'{name}' isn't a text file name. Save text as .md or .txt, or make the file "
                               "in the coder sandbox and save it with docs_save_from_chat.", success=False)
        try:
            return self.result(await self._add_doc(name, content.encode("utf-8"), description))
        except Exception as e:
            return self.result(str(e), success=False)

    @core.module.tool
    async def save_from_chat(self, file: str, description: str = None, sandbox: str = None):
        """saves an existing file into the user's docs, so every chat can use it.
        Use it when the user asks to keep a file (e.g. "save this as my brand guide").
        file is its name in this chat's files, or with sandbox, its path in that coder sandbox
        (a file you wrote with the coder). Leave description empty to have one written"""
        # fork: sandbox reaches files the AI made in the coder, not only the chat's attachments
        coder = self._coder()
        chat_id = self._current_chat_id()
        if coder is None:
            return self.result("The coder module is off, so there are no files to save. "
                               "Save text with docs_save instead.", success=False)
        if not sandbox and not chat_id:
            return self.result("There are no chat files here: pass the coder sandbox the file is in.",
                               success=False)
        try:
            if sandbox:
                path = await coder._get_sandbox_subpath(sandbox, file)
                if not os.path.isfile(path):
                    raise FileNotFoundError(f"{file} is not in the {sandbox} sandbox")
            else:
                try:
                    path = await coder._chat_file_path(chat_id, file)
                except FileNotFoundError:
                    sandboxes = await coder._get_sandbox_paths()
                    raise FileNotFoundError(
                        f"{file} is not in this chat's files. For a file you made in the coder, pass its "
                        f"sandbox ({', '.join(sandboxes) or 'none set up'}) and its path in it.")
            data = await asyncio.to_thread(self._read_bytes, path)
            return self.result(await self._add_doc(os.path.basename(path), data, description))
        except Exception as e:
            return self.result(str(e), success=False)

    @core.module.tool
    async def copy_to_chat(self, name: str, site_folder: str = None, sandbox: str = None):
        """copies one of the user's docs (a logo, a font...) into this chat's files, or with site_folder
        into that site's media folder in the coder sandbox, so a page can use it. Returns its new path"""
        coder = self._coder()
        if coder is None:
            return self.result("The coder module is off, so there is nowhere to copy docs to.", success=False)
        try:
            path = self._user_file(self._user_path(), name)
            data = await asyncio.to_thread(self._read_bytes, path)
            if site_folder:
                sandboxes = await coder._get_sandbox_paths()
                if not sandboxes:
                    raise ValueError("The coder has no sandbox")
                saved = await coder._save_site_media(sandbox or sandboxes[0], site_folder, name, data, any_type=True)
                return self.result({"path": saved["path"],
                                    "note": f"Saved in the site's media folder; reference it as {saved['path']}."})
            chat_id = self._current_chat_id()
            if not chat_id:
                return self.result("There is no chat to copy to: pass a site_folder.", success=False)
            saved = await coder._save_chat_file(chat_id, name, data)
            return self.result({"sandbox": saved["sandbox"], "path": saved["path"]})
        except Exception as e:
            return self.result(str(e), success=False)

    # -------------------------
    #   WebUI routes
    # -------------------------
    # private methods are ignored by the tool loader; @webui.route exposes them under
    # /api/ext/docs/<path>, as the logged-in user. none are admin_only: they only touch
    # the user's own docs (or read the bundled ones)

    # file reads and base64 run in a worker thread: a doc can be 20MB of base64,
    # which would hold up every other request on the event loop

    def _read_bytes(self, path: str):
        with open(path, "rb") as f:
            return f.read()

    def _read_base64(self, path: str):
        return base64.b64encode(self._read_bytes(path)).decode("ascii")

    @webui.route("folders")
    async def _route_folders(self, body=None, query=None):
        """the panel's folder menu: the user's docs, then TJ-GPT's"""
        labels = {USER_FOLDER: "My docs", BUNDLED_FOLDER: "TJ-GPT"}
        return [{"id": name, "label": labels[name]} for name in self._folder_names()]

    @webui.route("list")
    async def _route_list(self, body=None, query=None):
        query = query or {}
        folder = query.get("folder", "")
        if folder == USER_FOLDER:
            _, index, docs = await self._user_docs()
            return {"docs": docs, "auto_describe": bool(index.get("auto_describe", True)),
                    "max_file_size_mb": self.config.get("max_file_size_mb")}
        if folder == BUNDLED_FOLDER:
            try:
                return self._bundled_listing(query.get("subfolder") or None)
            except Exception as e:
                return self.result(str(e), success=False)
        return self.result(f"folder '{folder}' does not exist", success=False)

    @webui.route("read")
    async def _route_read(self, body=None, query=None):
        """a doc for the viewer: text (PDF and Word extracted), an image, or neither"""
        query = query or {}
        folder, path = query.get("folder", ""), query.get("path", "")
        if not folder or not path:
            return self.result("folder and path are both required", success=False)
        try:
            full = await self._doc_path(folder, path)
        except Exception as e:
            return self.result(str(e), success=False)

        kind = self._kind(full)
        if kind == "image":
            if os.path.getsize(full) > PREVIEW_LIMIT:
                return {"path": path, "kind": "binary"}
            data = await asyncio.to_thread(self._read_base64, full)
            mime = mimetypes.guess_type(full)[0] or "application/octet-stream"
            return {"path": path, "kind": "image", "data_url": f"data:{mime};base64,{data}"}
        if kind == "pdf":
            # fork: the viewer shows the PDF itself, layout and all (the AI still reads its text).
            # a file bigger than an upload may be (added by hand) is offered as a download instead
            if os.path.getsize(full) > max(self._max_bytes(), PREVIEW_LIMIT):
                return {"path": path, "kind": "binary"}
            data = await asyncio.to_thread(self._read_base64, full)
            return {"path": path, "kind": "pdf", "data": data}
        try:
            text = await asyncio.to_thread(self._extract_text, full)
        except Exception:
            return {"path": path, "kind": "binary"}
        return {"path": path, "kind": "text", "content": text,
                "markdown": self._ext(full) in MARKDOWN_EXTENSIONS}

    @webui.route("download")
    async def _route_download(self, body=None, query=None):
        """one of the user's docs as base64, for the panel's download button"""
        try:
            path = self._user_file(self._user_path(), (query or {}).get("name", ""))
        except Exception as e:
            return self.result(str(e), success=False)
        data = await asyncio.to_thread(self._read_base64, path)
        return {"name": os.path.basename(path),
                "mime": mimetypes.guess_type(path)[0] or "application/octet-stream", "data": data}

    @webui.route("upload", method="POST")
    async def _route_upload(self, body=None, query=None):
        """{name, data (base64), description?}: adds a file to the user's docs"""
        body = body or {}
        encoded = body.get("data") or ""
        if not isinstance(encoded, str) or not encoded:
            return self.result("no file given", success=False)
        # base64 is 4/3 the size: refuse an oversized upload before decoding it
        if len(encoded) > self._max_bytes() * 4 // 3 + 4:
            return self.result(f"Docs can be at most {self.config.get('max_file_size_mb')}MB", success=False)
        if "," in encoded[:100] and encoded.startswith("data:"):
            encoded = encoded.split(",", 1)[1]
        try:
            data = await asyncio.to_thread(base64.b64decode, encoded, validate=True)
        except (binascii.Error, ValueError):
            return self.result("the file couldn't be read", success=False)
        try:
            return await self._add_doc(str(body.get("name") or "doc"), data, str(body.get("description") or ""))
        except Exception as e:
            return self.result(str(e), success=False)

    @webui.route("describe", method="POST")
    async def _route_describe(self, body=None, query=None):
        """{name, description?, ai?}: sets a description; empty with ai writes a new one"""
        body = body or {}
        try:
            return await self._describe(str(body.get("name") or ""), str(body.get("description") or ""),
                                        ai=bool(body.get("ai")))
        except Exception as e:
            return self.result(str(e), success=False)

    @webui.route("rename", method="POST")
    async def _route_rename(self, body=None, query=None):
        """{name, new_name}: renames a doc (its extension is kept when new_name has none)"""
        body = body or {}
        folder = self._user_path()
        try:
            old_path = self._user_file(folder, str(body.get("name") or ""))
            old_name = os.path.basename(old_path)
            if not str(body.get("new_name") or "").strip(" ."):
                return self.result("Give the doc a name", success=False)
            new_name = self._safe_name(str(body.get("new_name") or ""))
            if not os.path.splitext(new_name)[1]:
                new_name += os.path.splitext(old_name)[1]
            if new_name == old_name:
                return {"name": old_name}
            # sandbox_path checks the name, but its realpath gives back the case already on disk
            # (windows), which would make a case-only rename do nothing: use the name as typed
            new_path = os.path.join(os.path.dirname(core.sandbox_path(folder, new_name)), new_name)
            async with self._lock(folder):
                # a case-only rename on windows finds the old file under the new name; on linux
                # the new name can be another doc, which os.rename would silently replace
                if os.path.exists(new_path) and not self._same_file(old_path, new_path):
                    return self.result(f"There is already a doc named '{new_name}'", success=False)
                os.rename(old_path, new_path)
                index = self._read_index(folder)
                entry = index["files"].pop(old_name, None)
                if entry is not None:
                    index["files"][new_name] = entry
                self._write_index(folder, index)
            return {"name": new_name}
        except Exception as e:
            return self.result(str(e), success=False)

    def _same_file(self, a: str, b: str):
        try:
            return os.path.samefile(a, b)
        except OSError:
            return False

    @webui.route("delete", method="POST")
    async def _route_delete(self, body=None, query=None):
        """{name}: deletes a doc"""
        folder = self._user_path()
        try:
            path = self._user_file(folder, str((body or {}).get("name") or ""))
            name = os.path.basename(path)
            async with self._lock(folder):
                os.remove(path)
                index = self._read_index(folder)
                if index["files"].pop(name, None) is not None:
                    self._write_index(folder, index)
            return {"deleted": name}
        except Exception as e:
            return self.result(str(e), success=False)

    @webui.route("settings", method="POST")
    async def _route_settings(self, body=None, query=None):
        """{auto_describe}: the user's own switch for AI-written descriptions"""
        folder = self._user_path()
        async with self._lock(folder):
            index = self._read_index(folder)
            index["auto_describe"] = bool((body or {}).get("auto_describe"))
            self._write_index(folder, index)
        return {"auto_describe": index["auto_describe"]}
