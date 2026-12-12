/* -- AI GENERATED CODE (Qwen3.8 Flash Next) :: (2026-10-13)
   memory sidebar panel logic. The plain global object is registered as the
   Alpine store memoryPanel, shared by the sidebar and edit modal through
   memoryPanelComponent(). Talks to /api/ext/memory/. */
const MEMORY_PANEL = {
    tab: "pinned",
    query: "",
    tags: [],
    selectedTag: "",
    pinned: [],
    results: [],
    loadingPinned: false,
    loadingResults: false,
    loadedPinned: false,
    loadedTags: false,
    searchTimer: null,
    error: "",
    editing: null,
    editContent: "",
    editTags: "",
    savingEdit: false,
    // fork: categories (this fork's tags), adding, undo after forgetting, the model note
    categories: [],
    editCategory: "",
    newContent: "",
    adding: false,
    forgotten: null,
    forgottenTimer: null,
    modelNote: "",

    async refresh(force = false) {
        await this.loadStatus(); // fork
        if (!this.loadedTags) {
            await this.loadTags();
        }

        if (force || !this.loadedPinned) {
            await this.loadPinned();
        }

        if (this.tab === "search") {
            await this.runSearch();
        }
    },

    async loadPinned() {
        this.loadingPinned = true;
        this.error = "";

        try {
            const params = new URLSearchParams();
            if (this.selectedTag) {
                params.set("tag", this.selectedTag);
            }

            const url = "/api/ext/memory/list_pinned" + (params.toString() ? "?" + params.toString() : "");
            this.pinned = await simpleApiFetch(url) || [];
            this.loadedPinned = true;
        } catch (e) {
            this.error = this.errorText(e);
        } finally {
            this.loadingPinned = false;
        }
    },

    onSearchInput() {
        if (this.searchTimer) {
            clearTimeout(this.searchTimer);
        }

        this.searchTimer = setTimeout(async () => {
            await this.loadTags();
            await this.runSearch();
        }, 250);
    },

    async runSearch() {
        const q = this.query.trim();

        // fork: with nothing typed the search tab lists every memory (the settings list it
        // replaces did), so there's no early return for an empty query

        this.loadingResults = true;
        this.error = "";

        try {
            if (q.length >= 2) {
                const params = new URLSearchParams({ q: q, limit: "30" });
                if (this.selectedTag) {
                    params.set("tag", this.selectedTag);
                }

                this.results = await simpleApiFetch(`/api/ext/memory/search?${params.toString()}`) || [];
            } else {
                const params = new URLSearchParams({ limit: "1000" }); // fork: all of them, as settings did
                if (this.selectedTag) {
                    params.set("tag", this.selectedTag);
                }

                this.results = await simpleApiFetch(`/api/ext/memory/list?${params.toString()}`) || [];
            }
        } catch (e) {
            this.error = this.errorText(e);
            this.results = [];
        } finally {
            this.loadingResults = false;
        }
    },

    async togglePin(item) {
        const wasPinned = item.pinned;
        item.pinned = !wasPinned;
        this.error = "";

        try {
            const endpoint = wasPinned ? "unpin" : "pin";
            await simpleApiPost(`/api/ext/memory/${endpoint}`, { id: item.id });
            this.refreshGreeting(); // fork

            await this.loadTags();
            await this.loadPinned();

            if (this.tab === "search") {
                await this.runSearch();
            }
        } catch (e) {
            item.pinned = wasPinned;
            this.error = this.errorText(e);
        }
    },

    async loadTags() {
        try {
            const params = new URLSearchParams();
            params.set("tab", this.tab === "pinned" ? "pinned" : "search");

            const q = this.query.trim();
            if (this.tab === "search" && q.length >= 2) {
                params.set("q", q);
            }

            this.tags = await simpleApiFetch(`/api/ext/memory/tags?${params.toString()}`) || [];
            this.loadedTags = true;

            if (this.selectedTag && !this.tags.includes(this.selectedTag)) {
                this.selectedTag = "";
            }
        } catch (e) {
            this.tags = [];
            this.loadedTags = false;
        }
    },

    openEdit(item) {
        const tags = Array.isArray(item.tags) ? item.tags : [];
        this.editing = {
            id: item.id,
            content: item.content || "",
            tags: tags,
            pinned: !!item.pinned,
            date_created: item.date_created || "",
        };
        this.editContent = item.content || "";
        this.editTags = tags.join(", ");
        this.editCategory = item.category || tags[0] || "fact"; // fork
        this.savingEdit = false;
        this.error = "";
        Alpine.store("ui").openModal("memory_edit");
    },

    closeEdit() {
        this.editing = null;
        this.editContent = "";
        this.editTags = "";
        this.savingEdit = false;
        this.error = "";
        Alpine.store("ui").closeModal();
    },

    async saveEdit() {
        if (!this.editing || this.savingEdit) {
            return;
        }

        const content = this.editContent.trim();
        if (!content) {
            this.error = "memory content cannot be empty";
            return;
        }

        this.savingEdit = true;
        this.error = "";

        try {
            // fork: a category instead of free-form tags
            await simpleApiPost("/api/ext/memory/update", {
                id: this.editing.id,
                content: content,
                category: this.editCategory
            });
            this.refreshGreeting();

            await this.loadTags();
            await this.loadPinned();

            if (this.tab === "search") {
                await this.runSearch();
            }

            this.closeEdit();
        } catch (e) {
            this.error = this.errorText(e);
        } finally {
            this.savingEdit = false;
        }
    },

    async onTabChange(tab) {
        this.tab = tab;

        await this.loadTags();

        if (tab === "pinned") {
            await this.loadPinned();
        } else {
            await this.runSearch();
        }
    },

    async onTagChange() {
        if (this.tab === "pinned") {
            await this.loadPinned();
        } else {
            await this.runSearch();
        }
    },

    async confirmDelete(item) {
        // fork: forgetting can be undone (the undo bar), so no confirmation
        await this.deleteMemory(item);
    },

    async deleteMemory(item) {
        this.error = "";

        try {
            await simpleApiPost("/api/ext/memory/delete", { id: item.id });
            // fork: offer undo for a few seconds
            this.forgotten = item;
            clearTimeout(this.forgottenTimer);
            this.forgottenTimer = setTimeout(() => { this.forgotten = null; }, 8000);
            this.refreshGreeting();

            await this.loadTags();
            await this.loadPinned();

            if (this.tab === "search") {
                await this.runSearch();
            }
        } catch (e) {
            this.error = this.errorText(e);
        }
    },

    // fork: bring back the last forgotten memory
    async undoDelete() {
        const item = this.forgotten;
        if (!item) {
            return;
        }

        this.forgotten = null;
        clearTimeout(this.forgottenTimer);
        this.error = "";

        try {
            await simpleApiPost("/api/ext/memory/restore", { id: item.id });
            this.refreshGreeting();
            await this.reloadLists();
        } catch (e) {
            this.error = this.errorText(e);
        }
    },

    // fork: put back what the nightly tidy-up merged, replaced or reworded into this memory
    async undoTidy(item) {
        this.error = "";
        // a memory the tidy-up wrote itself goes away (with any edit or pin made since);
        // one it only merged others into stays as it is
        if (item.source === "consolidation" && !window.confirm(
            `Put back the memories this was made from?\n\n"${item.content}" will be removed.`)) return;

        try {
            await simpleApiPost("/api/ext/memory/undo_tidy", { id: item.id });
            this.refreshGreeting();
            await this.reloadLists();
        } catch (e) {
            this.error = this.errorText(e);
        }
    },

    // fork: remember something from the panel
    async addMemory() {
        const content = this.newContent.trim();
        if (!content || this.adding) {
            return;
        }

        this.adding = true;
        this.error = "";

        try {
            await simpleApiPost("/api/ext/memory/add", { content: content });
            this.newContent = "";
            this.refreshGreeting();
            await this.reloadLists();
        } catch (e) {
            this.error = this.errorText(e);
        } finally {
            this.adding = false;
        }
    },

    // fork: categories, and a note while matching by meaning is unavailable
    async loadStatus() {
        try {
            const status = await simpleApiFetch("/api/ext/memory/status");
            this.categories = status.categories || [];
            this.modelNote = status.model_note || "";
        } catch (e) {
            this.modelNote = "";
        }
    },

    // fork: the tags, pinned list and search results after a change
    async reloadLists() {
        await this.loadTags();
        await this.loadPinned();

        if (this.tab === "search") {
            await this.runSearch();
        }
    },

    // fork: the new-chat greeting uses the user's name from their memories
    refreshGreeting() {
        Alpine.store("ui")?.loadGreetingName?.(true);
    },

    // fork: who saved a memory (the store's source)
    sourceLabel(item) {
        const labels = {
            user: "added by you", tool: "saved by the AI", extraction: "learned from a chat",
            consolidation: "tidied up overnight",
        };
        return labels[item && item.source] || "";
    },

    // fork: "15 Dec 2026" for a memory's event day (an ISO date, read as a local day)
    eventLabel(item) {
        const value = item && item.event_at;
        if (!value) {
            return "";
        }
        const date = new Date(`${value}T00:00:00`);
        if (Number.isNaN(date.getTime())) {
            return value;
        }
        return date.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
    },

    formatDate(value) {
        if (!value) {
            return "";
        }

        const date = new Date(value);
        if (Number.isNaN(date.getTime())) {
            return String(value);
        }

        return date.toLocaleDateString();
    },

    errorText(e) {
        if (e && typeof e === "object") {
            return e.message || JSON.stringify(e);
        }
        return String(e);
    }
};

document.addEventListener("alpine:init", () => {
    Alpine.store("memoryPanel", MEMORY_PANEL);
});

function memoryPanelComponent() {
    return Alpine.store("memoryPanel") || MEMORY_PANEL;
}
