/* -- AI GENERATED CODE (Qwen3.8 Flash Next) :: 2026-10-13
   Check-ins sidebar panel + job modal logic. Talks to /api/ext/scheduler/. */
/* fork: jobs are the fork's (core/scheduler.py): reminders and tasks with a title, per
   user, in the owner's timezone. No channel select (a WebUI user's jobs report back in the
   WebUI). Added: pause / resume, run now, open the job's chat, per-job unread dots, an
   Earlier section for welcome and old Check-ins chats, the Check-ins welcome switch (the
   core `schedule` store), calendar reminders that can only be paused or deleted, and
   reloading when the schedule changes elsewhere (`schedule-updated`). */
const COLLAPSED_CHECKIN_GROUPS_KEY = "collapsedCheckinGroups";

function loadCollapsedCheckinGroups() {
    try {
        const saved = JSON.parse(localStorage.getItem(COLLAPSED_CHECKIN_GROUPS_KEY) || "{}");
        return saved && typeof saved === "object" && !Array.isArray(saved) ? saved : {};
    } catch (e) {
        return {};
    }
}

const SCHEDULER_PANEL = {
    jobs: [],
    chats: [],
    loading: false,
    loaded: false,
    error: "",
    editing: null,
    saving: false,
    // fork: Earlier's date groups fold independently of the Chats sidebar
    collapsedGroups: loadCollapsedCheckinGroups(),
    // fork: job id -> true while a request for it is in flight
    busy: {},
    form: {},

    // fork: the form's day choices (core.scheduler.parse_days reads these)
    dayOptions: [
        ["", "every day"], ["weekdays", "weekdays"], ["weekends", "weekends"],
        ["mon", "every Monday"], ["tue", "every Tuesday"], ["wed", "every Wednesday"],
        ["thu", "every Thursday"], ["fri", "every Friday"], ["sat", "every Saturday"], ["sun", "every Sunday"],
    ],

    async refresh(force = false) {
        if (force || !this.loaded) {
            await this.load();
        }
    },

    // fork: a load started while another runs supersedes it (latest wins)
    _seq: 0,

    async load() {
        const seq = ++this._seq;
        this.loading = !this.loaded;
        this.error = "";

        try {
            // fork: jobs plus the Check-ins chats they report to, for unread dots and Earlier
            const [jobs, chats] = await Promise.all([
                simpleApiFetch("/api/ext/scheduler/list"),
                _checkinPanelChats(),
            ]);
            if (seq !== this._seq) return;
            this.jobs = jobs || [];
            this.chats = chats;
            this.loaded = true;
        } catch (e) {
            if (seq === this._seq) this.error = this.errorText(e);
        } finally {
            if (seq === this._seq) this.loading = false;
        }
    },

    // fork: an unread dot for a job whose Check-ins chat has new results; the chat
    // that is open is being read, like the Earlier rows and Chats
    unread(job) {
        if (!job) return false;
        const open = Alpine.store("chat")?.selectedChat;
        return this.chats.some(chat => {
            if (!chat || !chat.metadata || !chat.metadata.unread) return false;
            if (open && chat.id === open) return false;
            return (!!job.chat_id && chat.id === job.chat_id)
                || (!!job.id && chat.metadata.scheduled_job === job.id);
        });
    },

    // fork: the welcome chat and old Check-ins chats with no active job behind them
    earlier() {
        const activeIds = new Set(this.jobs.map(job => job.id).filter(Boolean));
        const activeChats = new Set(this.jobs.map(job => job.chat_id).filter(Boolean));
        return this.chats.filter(chat => {
            if (!chat || !chat.id) return false;
            const meta = chat.metadata || {};
            return !activeIds.has(meta.scheduled_job) && !activeChats.has(chat.id);
        });
    },

    // fork: "Reminder" / "Task" / the module a job belongs to (a calendar reminder)
    kindLabel(job) {
        if (job.kind === "reminder") return "Reminder";
        if (job.kind === "task") return "Task";
        return job.handler ? job.handler.charAt(0).toUpperCase() + job.handler.slice(1) : "Job";
    },

    // fork: the date line on a job card, in the same place Chats puts formatDate(updated).
    // jobs don't have a chat timestamp, so show their next run (or last run when paused)
    jobDate(job) {
        if (!job) return "No date known";
        return job.next_run_text || job.last_run_text || job.schedule || "No date known";
    },

    // fork: "next: Fri 05 Dec, 09:30" / "paused"
    status(job) {
        if (job.paused) return "paused";
        return job.next_run_text ? `next: ${job.next_run_text}` : "";
    },

    // fork: Earlier chats use the Chats sidebar's date groups and card actions
    groups() {
        const groups = [];
        for (const chat of this.earlier()) {
            const { key, label } = _checkinPanelGroup(chat.updated);
            const last = groups[groups.length - 1];
            if (last && last.key === key) {
                last.chats.push(chat);
            } else {
                groups.push({ id: `${key}#${groups.length}`, key, label, chats: [chat] });
            }
        }
        return groups;
    },

    isGroupCollapsed(key) {
        return !!this.collapsedGroups[key];
    },

    toggleGroup(key) {
        const collapsed = !this.isGroupCollapsed(key);
        this.collapsedGroups = { ...this.collapsedGroups, [key]: collapsed };
        try {
            localStorage.setItem(COLLAPSED_CHECKIN_GROUPS_KEY, JSON.stringify(this.collapsedGroups));
        } catch (e) {
            // a full or blocked localStorage only loses the preference, not the toggle
        }
        return collapsed;
    },

    lastError(job) {
        const status = job.last_status || "";
        return status.startsWith("error") ? "last run failed: " + status.replace(/^error:\s*/, "") : "";
    },

    // fork: the day in the user's browser, for the date field
    today() {
        const d = new Date();
        return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    },

    // fork: a day choice the menu doesn't have (eg. "mon,thu" set by the AI)
    customDays() {
        const days = this.form.days || "";
        return this.dayOptions.some(([value]) => value === days) ? "" : days;
    },

    openCreate() {
        this.editing = { id: null, editable: true };
        this.form = {
            kind: "reminder", title: "", text: "", recurring: false,
            mode: "clock", duration: "1h", time: "09:00", date: this.today(), days: "",
        };
        this.error = "";
        Alpine.store("ui").openModal("scheduler_job");
    },

    openEdit(job) {
        // fork: the server sends the form's fields (local times, days as text)
        const f = job.form || {};
        this.editing = { id: job.id, editable: !!job.editable };
        this.form = {
            kind: job.kind,
            title: job.title || "",
            text: job.text || "",
            recurring: !!f.recurring,
            mode: f.mode || "clock",
            duration: f.duration || "1h",
            time: f.time || "09:00",
            date: f.date || "",
            days: f.days || "",
        };
        this.error = "";
        Alpine.store("ui").openModal("scheduler_job");
    },

    closeModal() {
        this.editing = null;
        this.error = "";
        Alpine.store("ui").closeModal();
    },

    payload() {
        const clock = this.form.mode === "clock";
        return {
            kind: this.form.kind,
            title: (this.form.title || "").trim(),
            text: (this.form.text || "").trim(),
            recurring: !!this.form.recurring,
            mode: this.form.mode,
            duration: this.form.mode === "relative" ? this.form.duration : "",
            time: clock ? this.form.time : "",
            date: clock && !this.form.recurring ? this.form.date : "",
            days: clock && this.form.recurring ? this.form.days : "",
        };
    },

    async save() {
        if (this.saving) return;

        if (!(this.form.text || "").trim()) {
            this.error = this.form.kind === "task" ? "say what the assistant should do" : "say what to remind you of";
            return;
        }

        this.saving = true;
        this.error = "";

        try {
            if (this.editing && this.editing.id) {
                await simpleApiPost("/api/ext/scheduler/update", Object.assign({ id: this.editing.id }, this.payload()));
            } else {
                await simpleApiPost("/api/ext/scheduler/create", this.payload());
            }

            await this.load();
            this.closeModal();
        } catch (e) {
            this.error = this.errorText(e);
        } finally {
            this.saving = false;
        }
    },

    async remove(job) {
        const name = job.title || job.text || "";
        const preview = name.substring(0, 60);
        if (!window.confirm(`Delete this job?\n\n"${preview}${name.length > 60 ? ".." : ""}"`)) return;

        await this._act(job, "/api/ext/scheduler/delete", { id: job.id });
    },

    // fork: pause / resume, run now
    async setPaused(job, paused) {
        await this._act(job, "/api/ext/scheduler/pause", { id: job.id, paused });
    },

    async runNow(job) {
        await this._act(job, "/api/ext/scheduler/run", { id: job.id });
    },

    async _act(job, url, body) {
        if (this.busy[job.id]) return;
        this.busy = { ...this.busy, [job.id]: true };
        this.error = "";
        let actionError = "";
        try {
            await simpleApiPost(url, body);
        } catch (e) {
            actionError = this.errorText(e);
            this.error = actionError;
        } finally {
            const { [job.id]: _, ...rest } = this.busy;
            this.busy = rest;
            // the job may have changed underneath us (ran, or was removed by the AI)
            await this.load();
            if (actionError) this.error = actionError;
        }
    },

    // fork: the chat a job reports to (a repeating job's own chat in Check-ins)
    async openChat(job) {
        if (!job || !job.chat_id) return;
        await Alpine.store("schedule").openChat(job);
        if (Alpine.store("ui").isMobile) Alpine.store("ui").closeSidebar();
        // opening may clear unread state: refresh the dots and Earlier rows
        await this.load();
    },

    // fork: an Earlier row is an old chat, so open it by chat id
    async openEarlier(chat) {
        await this.openChat({ chat_id: chat.id });
    },

    errorText(e) {
        if (e && typeof e === "object") return e.message || JSON.stringify(e);
        return String(e);
    }
};

document.addEventListener("alpine:init", () => {
    Alpine.store("schedulerPanel", SCHEDULER_PANEL);
});

// fork: every Check-ins chat, page by page: a job's chat past the first page still
// gets its unread dot. the category holds one chat per repeating job plus the
// welcome and old job chats, so this stays small; the cap only guards a runaway
const CHECKIN_PANEL_PAGE = 50;
const CHECKIN_PANEL_MAX_PAGES = 20;

async function _checkinPanelChats() {
    const chats = [];
    const seen = new Set();
    for (let page = 0; page < CHECKIN_PANEL_MAX_PAGES; page++) {
        const listed = await simpleApiFetch(
            `/api/chats?offset=${chats.length}&limit=${CHECKIN_PANEL_PAGE}&category=Check-ins`);
        const rows = Array.isArray(listed) ? listed : ((listed && listed.messages) || []);
        // a chat that moved up a page between requests is listed once
        for (const chat of rows) {
            if (chat && chat.id && !seen.has(chat.id)) {
                seen.add(chat.id);
                chats.push(chat);
            }
        }
        if (Array.isArray(listed) || !listed || !listed.has_more || !rows.length) break;
    }
    return chats;
}

// fork: the AI (or another tab) changed the schedule: the core sends schedule_updated
window.addEventListener("schedule-updated", () => {
    const panel = Alpine.store("schedulerPanel");
    if (panel && panel.loaded) panel.load();
});

// fork: a result arrived in a Check-ins chat, or one was read or made elsewhere
window.addEventListener("chat-unread-updated", () => {
    const panel = Alpine.store("schedulerPanel");
    if (panel && panel.loaded) panel.load();
});

// fork: a chat was made, renamed, moved or deleted in another tab or on another device
window.addEventListener("chats-changed", () => {
    const panel = Alpine.store("schedulerPanel");
    if (panel && panel.loaded) panel.load();
});

// -- AI GENERATED CODE (Qwen3.8 Flash Next) :: 2026-10-13
// fresh Proxy per mount (see shell.js shellTermComponent for why x-data
// must never receive the store object directly)
function schedulerPanelComponent() {
    const target = {};
    const src = () => Alpine.store("schedulerPanel") || SCHEDULER_PANEL;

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

function _checkinPanelGroup(updated) {
    if (typeof chatListGroup === "function") {
        return chatListGroup(updated);
    }
    return { key: "undated", label: "Undated" };
}

// fork: item-menu state shared by Check-in job cards and Earlier chat cards. The
// menu is teleported to <body>, so its position comes from the card's kebab button.
function checkinJobView(job) {
    return {
        menuOpen: false,
        menuPos: { top: 0, left: 0 },
        toggleMenu() {
            if (!this.menuOpen) this.positionMenu();
            this.menuOpen = !this.menuOpen;
        },
        closeMenu() {
            this.menuOpen = false;
        },
        positionMenu() {
            const rect = this.$refs.menuBtn?.getBoundingClientRect();
            if (!rect) return;
            const width = 210;
            const height = this.$refs.chatMenu?.offsetHeight ||
                (this.menuView === "categories" ? 280 : 210);
            let top = rect.bottom + 6;
            if (top + height > window.innerHeight - 8) {
                top = Math.max(8, rect.top - height - 6);
            }
            this.menuPos = {
                top: top,
                left: Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8))
            };
        },
        openEdit() {
            this.closeMenu();
            Alpine.store("schedulerPanel").openEdit(job);
        },
        async openChat() {
            this.closeMenu();
            await Alpine.store("schedulerPanel").openChat(job);
        },
        async setPaused(paused) {
            this.closeMenu();
            await Alpine.store("schedulerPanel").setPaused(job, paused);
        },
        async runNow() {
            this.closeMenu();
            await Alpine.store("schedulerPanel").runNow(job);
        },
        async remove() {
            this.closeMenu();
            await Alpine.store("schedulerPanel").remove(job);
        }
    };
}

function checkinChatView(chat) {
    return {
        ...checkinJobView(null),
        renaming: false,
        renameValue: "",
        menuView: "actions",
        toggleMenu() {
            if (!this.menuOpen) {
                this.menuView = "actions";
                this.positionMenu();
            }
            this.menuOpen = !this.menuOpen;
        },
        closeMenu() {
            this.menuOpen = false;
            this.menuView = "actions";
        },
        showCategories() {
            this.menuView = "categories";
            this.$nextTick(() => this.positionMenu());
        },
        showActions() {
            this.menuView = "actions";
            this.$nextTick(() => this.positionMenu());
        },
        async moveTo(category) {
            this.closeMenu();
            await Alpine.store("chat").requestMove(chat.id, category, chat.category);
            await Alpine.store("schedulerPanel").load();
        },
        async deleteChat() {
            this.closeMenu();
            await Alpine.store("chat").deleteChat(chat.id);
            await Alpine.store("schedulerPanel").load();
        },
        startRename() {
            this.closeMenu();
            this.renaming = true;
            this.renameValue = chat.title || "";
            // the input is behind x-if, so $refs can't see it from here
            this.$nextTick(() => {
                const input = document.querySelector(`#checkin-chat-${chat.id} .rename-input`);
                input?.focus();
                input?.select();
            });
        },
        async saveRename() {
            const title = (this.renameValue || "").trim();
            this.renaming = false;
            if (!title) return;
            await Alpine.store("chat").renameChat(chat.id, title);
            await Alpine.store("schedulerPanel").load();
        }
    };
}
