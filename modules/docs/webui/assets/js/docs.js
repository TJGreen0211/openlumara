/* -- AI GENERATED CODE (Qwen3.8 Flash Next) :: 2026-10-13
   docs sidebar browser + viewer modal logic. Talks to /api/ext/docs/.
   the tree is kept flat (rows with a depth) so alpine can render it with
   a single x-for; children are lazy-loaded on first expand and cached.
   the "user" folder is the user's own docs: a flat list with
   descriptions, uploads, rename, download and delete. The bundled,
   read-only tree is labelled "TJ-GPT" and keeps the id "openlumara". */
const DOCS_USER_FOLDER = "user";
// how often, and how many times, the list is reloaded while the AI writes descriptions
const DOCS_PENDING_POLL_MS = 3000;
const DOCS_PENDING_POLL_MAX = 60;

function docsEmptyViewer(open = false, folder = "", path = "") {
    // pdf is a blob: URL for the browser's own PDF viewer, revoked when the viewer closes
    return { open, folder, path, html: "", image: "", pdf: "", binary: false, error: "" };
}

function docsBase64ToBlob(data, mime) {
    const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0));
    return new Blob([bytes], { type: mime });
}

const DOCS_PANEL = {
    folders: [],
    folder: "",
    rows: [],
    expanded: {},
    children: {},
    rootEntries: null,
    loading: false,
    loaded: false,
    error: "",
    viewer: docsEmptyViewer(),
    // counts viewer opens, so a slow read can't fill a viewer opened after it
    _viewerToken: 0,

    // the user's own docs
    docs: [],
    autoDescribe: true,
    maxFileSizeMb: 15,
    staged: [],
    uploading: false,
    editing: null,
    editText: "",
    renaming: null,
    renameText: "",
    _pollTimer: null,
    _pollCount: 0,

    isUserFolder() {
        return this.folder === DOCS_USER_FOLDER;
    },

    async refresh(force = false) {
        if (!this.folders.length || force) {
            await this.loadFolders();
        }

        if (this.folder && (force || !this.loaded)) {
            await this.loadRoot();
        }
    },

    async loadFolders() {
        try {
            this.folders = await simpleApiFetch("/api/ext/docs/folders") || [];
        } catch (e) {
            this.folders = [];
        }

        if (!this.folders.some(f => f.id === this.folder)) {
            this.folder = this.folders.length ? this.folders[0].id : "";
            this.loaded = false;
        }
    },

    async onFolderChange() {
        this.expanded = {};
        this.children = {};
        this.rootEntries = null;
        this.rows = [];
        this.loaded = false;
        this.error = "";
        this.editing = null;
        this.renaming = null;

        if (this.folder) {
            await this.loadRoot();
        }
    },

    async loadRoot() {
        if (this.isUserFolder()) {
            return this.loadUserDocs();
        }

        this.loading = true;
        this.error = "";

        try {
            const data = await simpleApiFetch(`/api/ext/docs/list?folder=${encodeURIComponent(this.folder)}&subfolder=`);
            this.rootEntries = this.toEntries(data);
            this.loaded = true;
            this.rebuild();
        } catch (e) {
            this.error = this.errorText(e);
            this.rootEntries = [];
            this.rebuild();
        } finally {
            this.loading = false;
        }
    },

    // ---- the user's own docs ----

    async loadUserDocs(fromPoll = false, keepError = false) {
        if (!fromPoll) {
            this.loading = true;
            if (!keepError) this.error = "";
        }

        try {
            const data = await simpleApiFetch(`/api/ext/docs/list?folder=${DOCS_USER_FOLDER}`);
            this.docs = data.docs || [];
            this.autoDescribe = data.auto_describe !== false;
            this.maxFileSizeMb = data.max_file_size_mb || this.maxFileSizeMb;
            this.loaded = true;
        } catch (e) {
            this.error = this.errorText(e);
        } finally {
            this.loading = false;
        }

        this.pollWhilePending(fromPoll);
    },

    reloadAfterAction() {
        // the list after an add, rename, delete or description change: an error the
        // action showed stays in the footer
        return this.loadUserDocs(false, true);
    },

    pollWhilePending(fromPoll) {
        // descriptions the AI is still writing: reload until they're done
        clearTimeout(this._pollTimer);
        this._pollTimer = null;
        if (!fromPoll) this._pollCount = 0;
        if (!this.docs.some(d => d.pending) || this._pollCount >= DOCS_PENDING_POLL_MAX) return;
        this._pollCount += 1;
        this._pollTimer = setTimeout(() => {
            if (this.isUserFolder()) this.loadUserDocs(true);
        }, DOCS_PENDING_POLL_MS);
    },

    stageFiles(event) {
        const input = event.target;
        const files = Array.from(input.files || []);
        input.value = "";
        this.error = "";

        const tooBig = files.filter(f => f.size > this.maxFileSizeMb * 1024 * 1024);
        if (tooBig.length) {
            this.error = `Docs can be at most ${this.maxFileSizeMb}MB: ${tooBig.map(f => f.name).join(", ")}`;
        }
        for (const file of files) {
            if (!tooBig.includes(file)) {
                this.staged.push({ file: file, name: file.name, description: "" });
            }
        }
    },

    cancelStaged() {
        this.staged = [];
    },

    readAsBase64(file) {
        return new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => {
                const result = String(reader.result || "");
                resolve(result.slice(result.indexOf(",") + 1));
            };
            reader.onerror = () => reject(reader.error || new Error(`Couldn't read ${file.name}`));
            reader.readAsDataURL(file);
        });
    },

    async uploadStaged() {
        if (this.uploading || !this.staged.length) return;
        this.uploading = true;
        this.error = "";
        const failed = [];

        for (const item of this.staged) {
            try {
                const data = await this.readAsBase64(item.file);
                await simpleApiPost("/api/ext/docs/upload", {
                    name: item.name,
                    data: data,
                    description: (item.description || "").trim(),
                });
            } catch (e) {
                failed.push(item);
                this.error = `${item.name}: ${this.errorText(e)}`;
            }
        }

        // keep what failed, so it can be tried again
        this.staged = failed;
        this.uploading = false;
        await this.reloadAfterAction();
    },

    startEdit(doc) {
        this.renaming = null;
        this.editing = doc.name;
        this.editText = doc.pending ? "" : (doc.description || "");
    },

    async saveDescription(doc) {
        const text = this.editText.trim();
        if (!text) return;
        // a failed save keeps the box open with what was typed
        if (await this.post("describe", { name: doc.name, description: text })) {
            this.editing = null;
        }
        await this.reloadAfterAction();
    },

    async describeWithAi(doc) {
        if (await this.post("describe", { name: doc.name, ai: true })) {
            this.editing = null;
        }
        await this.reloadAfterAction();
    },

    startRename(doc) {
        this.editing = null;
        this.renaming = doc.name;
        this.renameText = doc.name;
    },

    async saveRename(doc) {
        const text = this.renameText.trim();
        if (!text || text === doc.name) {
            this.renaming = null;
            return;
        }
        if (await this.post("rename", { name: doc.name, new_name: text })) {
            this.renaming = null;
        }
        await this.reloadAfterAction();
    },

    async remove(doc) {
        if (!window.confirm(`Delete ${doc.name}? The AI can't use it after that.`)) return;
        await this.post("delete", { name: doc.name });
        await this.reloadAfterAction();
    },

    async setAutoDescribe(on) {
        const previous = this.autoDescribe;
        this.autoDescribe = on;
        if (!(await this.post("settings", { auto_describe: on }))) {
            this.autoDescribe = previous;
        }
    },

    async download(doc) {
        this.error = "";
        try {
            const data = await simpleApiFetch(`/api/ext/docs/download?name=${encodeURIComponent(doc.name)}`);
            const url = URL.createObjectURL(docsBase64ToBlob(data.data, data.mime));
            const link = document.createElement("a");
            link.href = url;
            link.download = data.name;
            document.body.appendChild(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (e) {
            this.error = this.errorText(e);
        }
    },

    async post(route, body) {
        // returns whether it worked; the error shows in the panel's footer
        this.error = "";
        try {
            await simpleApiPost(`/api/ext/docs/${route}`, body);
            return true;
        } catch (e) {
            this.error = this.errorText(e);
            return false;
        }
    },

    openUserDoc(doc) {
        this.openFile({ path: doc.name });
    },

    openFromCard(event, doc) {
        // like the chat cards, a click anywhere on a doc card opens it; the action buttons and
        // the rename/description forms keep their clicks. checked by where the click came from,
        // not with @click.stop: a Cancel click closes its form, and Alpine removes the form, and
        // the stop listener with it, while the click is still on its way up to the card
        const target = event && event.target;
        if (target && target.closest && target.closest(".docs-actions, .docs-inline-form")) return;
        if (this.renaming === doc.name || this.editing === doc.name) return;
        this.openUserDoc(doc);
    },

    // ---- the bundled tree ----

    toEntries(data) {
        const nameOf = (p) => p.split("/").filter(Boolean).pop() || p;

        const dirs = (data.subfolders || []).map(p => ({ path: p, name: nameOf(p), dir: true }));
        const files = (data.files || []).map(p => ({ path: p, name: nameOf(p), dir: false }));

        return dirs.concat(files);
    },

    rebuild() {
        const out = [];

        const walk = (entries, depth) => {
            for (const entry of entries) {
                out.push({ path: entry.path, name: entry.name, dir: entry.dir, depth: depth });

                if (entry.dir && this.expanded[entry.path] && this.children[entry.path]) {
                    walk(this.children[entry.path], depth + 1);
                }
            }
        };

        walk(this.rootEntries || [], 0);
        this.rows = out;
    },

    async toggle(row) {
        if (this.children[row.path] == null) {
            this.loading = true;
            try {
                const data = await simpleApiFetch(`/api/ext/docs/list?folder=${encodeURIComponent(this.folder)}&subfolder=${encodeURIComponent(row.path)}`);
                this.children[row.path] = this.toEntries(data);
            } catch (e) {
                this.error = this.errorText(e);
                this.children[row.path] = [];
            } finally {
                this.loading = false;
            }
        }

        if (this.expanded[row.path]) {
            delete this.expanded[row.path];
        } else {
            this.expanded[row.path] = true;
        }

        this.rebuild();
    },

    // ---- the viewer ----

    async openFile(row) {
        this.releasePdf();
        const token = ++this._viewerToken;
        this.viewer = docsEmptyViewer(true, this.folder, row.path);
        Alpine.store("ui").openModal("doc_viewer");

        try {
            const data = await simpleApiFetch(`/api/ext/docs/read?folder=${encodeURIComponent(this.folder)}&path=${encodeURIComponent(row.path)}`);
            if (token !== this._viewerToken) return;  // closed, or another doc opened
            if (data.kind === "pdf") {
                // the PDF itself, in the browser's viewer: layout, colours and images included
                this.viewer.pdf = URL.createObjectURL(docsBase64ToBlob(data.data, "application/pdf"));
            } else if (data.kind === "image") {
                this.viewer.image = data.data_url;
            } else if (data.kind === "binary") {
                this.viewer.binary = true;
            } else {
                this.viewer.html = this.render(data.content || "", data.markdown !== false);
            }
        } catch (e) {
            if (token === this._viewerToken) this.viewer.error = this.errorText(e);
        }
    },

    releasePdf() {
        if (this.viewer.pdf) URL.revokeObjectURL(this.viewer.pdf);
    },

    render(content, markdown = true) {
        // marked + DOMPurify ship with the core webui; fall back to a
        // <pre> if either is absent. text pulled out of PDFs and Word
        // documents isn't markdown, so it's shown as it is
        if (markdown && typeof marked !== "undefined" && marked.parse && typeof DOMPurify !== "undefined") {
            try {
                return DOMPurify.sanitize(marked.parse(content));
            } catch (e) { /* fall through */ }
        }

        const escaped = content
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;");
        return `<pre class="docs-plain">${escaped}</pre>`;
    },

    closeViewer() {
        this.releasePdf();
        this._viewerToken += 1;
        this.viewer = docsEmptyViewer();
        Alpine.store("ui").closeModal();
    },

    errorText(e) {
        if (e && typeof e === "object") return e.message || JSON.stringify(e);
        return String(e);
    }
};

document.addEventListener("alpine:init", () => {
    Alpine.store("docsPanel", DOCS_PANEL);
});

// -- AI GENERATED CODE (Qwen3.8 Flash Next) :: 2026-10-13
// fresh Proxy per mount (see shell.js shellTermComponent for why x-data
// must never receive the store object directly)
function docsPanelComponent() {
    const target = {};
    const src = () => Alpine.store("docsPanel") || DOCS_PANEL;

    return new Proxy(target, {
        get(t, key) {
            if (key === Symbol.unscopables) return undefined;
            if (key in t) return t[key];
            const val = src()[key];
            return typeof val === "function" ? val.bind(src()) : val;
        },
        set(t, key, value) {
            if (key in t) {
                t[key] = value;
                return true;
            }
            src()[key] = value;
            return true;
        },
        has(t, key) {
            return key in t || key in src();
        },
        ownKeys() {
            return [...new Set([...Reflect.ownKeys(target), ...Object.keys(src())])];
        },
        getOwnPropertyDescriptor(t, key) {
            if (key in t) return Reflect.getOwnPropertyDescriptor(t, key);
            if (key in src()) {
                return { value: src()[key], enumerable: true, configurable: true, writable: true };
            }
            return undefined;
        },
    });
}
