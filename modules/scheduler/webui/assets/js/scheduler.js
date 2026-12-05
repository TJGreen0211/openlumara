/* -- AI GENERATED CODE (Qwen3.8 Flash Next) :: 2026-10-13
   Check-ins sidebar panel + job modal logic. Talks to /api/ext/scheduler/. */
/* fork: jobs are the fork's (core/scheduler.py): reminders and tasks with a title, per
   user, in the owner's timezone. No channel select (a WebUI user's jobs report back in the
   WebUI). Added: pause / resume, run now, open the job's chat, per-job unread dots, an
   Earlier section for welcome and old Check-ins chats, the Check-ins welcome switch (the
   core `schedule` store), calendar reminders that can only be paused or deleted, and
   reloading when the schedule changes elsewhere (`schedule-updated`). */
const SCHEDULER_PANEL = {
    jobs: [],
    chats: [],
    loading: false,
    loaded: false,
    error: "",
    editing: null,
    saving: false,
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

    async load() {
        this.loading = !this.loaded;
        this.error = "";

        try {
            // fork: jobs plus the Check-ins chats they report to, for unread dots and Earlier
            const [jobs, listed] = await Promise.all([
                simpleApiFetch("/api/ext/scheduler/list"),
                simpleApiFetch("/api/chats?offset=0&limit=50&category=Check-ins"),
            ]);
            this.jobs = jobs || [];
            this.chats = Array.isArray(listed) ? listed : ((listed && listed.messages) || []);
            this.loaded = true;
        } catch (e) {
            this.error = this.errorText(e);
        } finally {
            this.loading = false;
        }
    },

    // fork: an unread dot for a job whose Check-ins chat has new results
    unread(job) {
        if (!job) return false;
        return this.chats.some(chat => {
            if (!chat || !chat.metadata || !chat.metadata.unread) return false;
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

    // fork: "next: Fri 05 Dec, 09:30" / "paused"
    status(job) {
        if (job.paused) return "paused";
        return job.next_run_text ? `next: ${job.next_run_text}` : "";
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

// fork: the AI (or another tab) changed the schedule: the core sends schedule_updated
window.addEventListener("schedule-updated", () => {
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
