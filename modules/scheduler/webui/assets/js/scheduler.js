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

// fork: how many runs Recent shows before "show all"
const CHECKIN_RECENT_ROWS = 8;

// fork: the form's day chips, Monday first (core.scheduler.DAY_NAMES)
const CHECKIN_DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const CHECKIN_DAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

// fork: the job form's next-run preview: the latest request and its debounce timer
const checkinPreview = { seq: 0, timer: null };

// "" / "daily" / "weekdays" / "mon,wed,fri" -> [0, 2, 4] (as core.scheduler.parse_days)
function checkinDaySet(text) {
    const value = String(text || "").trim().toLowerCase();
    if (!value || ["daily", "every day", "everyday", "all"].includes(value)) return [0, 1, 2, 3, 4, 5, 6];
    if (value === "weekdays" || value === "weekday") return [0, 1, 2, 3, 4];
    if (value === "weekends" || value === "weekend") return [5, 6];
    const days = new Set();
    for (const part of value.split(/[\s,]+/)) {
        const index = CHECKIN_DAY_KEYS.indexOf(part.slice(0, 3));
        if (index >= 0) days.add(index);
    }
    return [...days].sort((a, b) => a - b);
}

// fork: a windowed job's run times for the preview: "Runs at 07:00, 09:00 ... 21:00. "
function checkinTimesText(times) {
    if (!Array.isArray(times) || !times.length) return "";
    const shown = times.length > 8 ? [...times.slice(0, 3), "…", ...times.slice(-2)] : times;
    return `Runs at ${shown.join(", ").replace(", …,", " …")}. `;
}

// [0, 2, 4] -> "mon,wed,fri" ("" is every day, as the module's _days_text)
function checkinDaysText(set) {
    const days = [...new Set(set || [])].sort((a, b) => a - b);
    if (days.length === 7) return "";
    if (days.join() === "0,1,2,3,4") return "weekdays";
    if (days.join() === "5,6") return "weekends";
    return days.map(index => CHECKIN_DAY_KEYS[index]).join(",");
}

const SCHEDULER_PANEL = {
    jobs: [],
    chats: [],
    // fork: the last runs, newest first (Recent)
    runs: [],
    showAllRecent: false,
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

    dayLabels: CHECKIN_DAY_LABELS,
    // fork: when the form's schedule would next run ({text, error}), before Save
    preview: null,
    // fork: the empty panel's starter chips (the welcome chat's examples), and whether
    // this server lets jobs repeat
    starters: [],
    recurringAllowed: true,
    _startersLoaded: false,
    // fork: "Pause repeating check-ins" (every repeating job, for a holiday)
    pausedAll: false,
    pausingAll: false,
    // fork: Check-ins options live in a header popover; the footer stays for errors
    headerMenuOpen: false,
    headerMenuPos: { top: 0, left: 0 },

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
            const [jobs, chats, runs, pausedAll] = await Promise.all([
                simpleApiFetch("/api/ext/scheduler/list"),
                _checkinPanelChats(),
                simpleApiFetch("/api/ext/scheduler/runs"),
                simpleApiFetch("/api/ext/scheduler/paused_all").catch(() => null),
            ]);
            if (seq !== this._seq) return;
            this.jobs = jobs || [];
            this.chats = chats;
            this.runs = Array.isArray(runs) ? runs : [];
            if (pausedAll) this.pausedAll = !!pausedAll.paused_all;
            this.loaded = true;
            if (!this.jobs.length) this.loadStarters();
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

    // fork: as in Chats, a folded group still shows the open chat and unread chats
    chatShownInGroup(group, chat) {
        if (!this.isGroupCollapsed(group.key)) return true;
        const open = Alpine.store("chat")?.selectedChat;
        return (!!open && chat.id === open) || !!chat.metadata?.unread;
    },

    groupShowsChats(group) {
        return group.chats.some(chat => this.chatShownInGroup(group, chat));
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

    // fork: a job's last run as { st, badge, detail }: st picks the pill's colour
    // (done, quiet, error, skipped, approval, running, fresh), badge is its label and
    // detail the line after it. A run in progress counts even before the server says so
    runStatus(job) {
        if (!job) return { st: "fresh", badge: "Not run yet", detail: "" };
        const runs = Alpine.store("runs");
        if (job.chat_id && runs && typeof runs.isBusy === "function" && runs.isBusy(job.chat_id)) {
            return { st: "running", badge: "Running", detail: "" };
        }
        const waiting = this.pendingApproval(job);
        if (waiting) {
            const fallback = waiting.reason ? `Wants to ${waiting.reason}: ${waiting.tool}` : waiting.tool;
            return { st: "approval", badge: "Needs your OK", detail: waiting.summary || fallback };
        }
        if (!String(job.last_status || "").trim()) {
            return { st: "fresh", badge: "Not run yet", detail: job.chat_id ? "" : "No results yet" };
        }
        return this.statusInfo(job.last_status, job.last_result);
    },

    // fork: a Recent row's status, the same way
    runRowStatus(run) {
        return this.statusInfo(run && run.status, run && run.result);
    },

    statusInfo(lastStatus, lastResult) {
        const status = String(lastStatus || "").trim();
        const rest = status.replace(/^[^:]*:\s*/, "");
        const result = lastResult || "";
        if (!status) return { st: "fresh", badge: "Not run yet", detail: "" };
        if (status === "running") return { st: "running", badge: "Running", detail: "" };
        if (status === "still running") {
            return { st: "running", badge: "Still running", detail: "taking longer than usual" };
        }
        if (status === "quiet") return { st: "quiet", badge: "Quiet", detail: result || "Nothing new" };
        if (status === "needs approval") return { st: "approval", badge: "Needs your OK", detail: result };
        // fork: how a request for the user's OK ended (the run carries on in a new run)
        if (status === "approved") return { st: "done", badge: "Allowed", detail: result };
        if (status === "denied") return { st: "quiet", badge: "Declined", detail: result };
        if (status === "expired") {
            return { st: "skipped", badge: "Expired", detail: result || "Nobody answered in time" };
        }
        if (status === "cancelled") return { st: "quiet", badge: "Stopped", detail: result };
        if (status.startsWith("error")) {
            return { st: "error", badge: "Failed", detail: status.includes(":") ? rest : (result || "") };
        }
        if (status.startsWith("skipped")) {
            return { st: "skipped", badge: "Skipped", detail: status.includes(":") ? rest : "" };
        }
        if (status === "done") return { st: "done", badge: "Done", detail: result };
        // a module's own words (a calendar handler's "nothing new"...)
        return { st: "done", badge: "Done", detail: result || status };
    },

    // fork: jobs that run, then paused ones under their own heading
    activeJobs() {
        return this.jobs.filter(job => !job.paused);
    },

    pausedJobs() {
        return this.jobs.filter(job => job.paused);
    },

    recent() {
        return this.showAllRecent ? this.runs : this.runs.slice(0, CHECKIN_RECENT_ROWS);
    },

    moreRecent() {
        return Math.max(0, this.runs.length - CHECKIN_RECENT_ROWS);
    },

    // fork: a Recent row opens its run's chat; one whose chat was deleted can't
    canOpenRun(run) {
        return !!(run && run.chat_id && run.chat_exists);
    },

    async openRun(run) {
        if (!this.canOpenRun(run)) return;
        await this.openChat({ chat_id: run.chat_id });
    },

    // fork: a card whose job has no chat yet (it hasn't run): clicking edits it, or for a
    // module's job (a calendar reminder) does nothing; the card says "No results yet"
    async openCard(job) {
        if (!job) return;
        if (job.chat_id) {
            await this.openChat(job);
            return;
        }
        if (job.editable) this.openEdit(job);
    },

    // fork: the day in the user's browser, for the date field
    today() {
        const d = new Date();
        return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    },

    // fork: a new job's time: the next whole hour. The date stays empty, so the server
    // picks the next time the clock shows it (a time already past today means tomorrow)
    nextHour() {
        const d = new Date();
        d.setHours(d.getHours() + 1, 0, 0, 0);
        return `${String(d.getHours()).padStart(2, "0")}:00`;
    },

    // fork: the starter chips and the Repeats switch's availability, once a page
    async loadStarters() {
        if (this._startersLoaded) return;
        this._startersLoaded = true;
        try {
            const answer = await simpleApiFetch("/api/ext/scheduler/starters");
            this.starters = Array.isArray(answer && answer.starters) ? answer.starters : [];
            this.recurringAllowed = !(answer && answer.recurring_allowed === false);
        } catch (e) {
            this._startersLoaded = false;
        }
    },

    // fork: day chips. A repeating job runs on the days picked (all seven: every day)
    dayOn(index) {
        return (this.form.daySet || []).includes(index);
    },

    toggleDay(index) {
        const set = new Set(this.form.daySet || []);
        if (set.has(index)) set.delete(index); else set.add(index);
        this.form.daySet = [...set].sort((a, b) => a - b);
    },

    daysSummary() {
        const days = this.form.daySet || [];
        if (!days.length) return "Pick at least one day.";
        const text = checkinDaysText(days);
        if (!text) return "Every day";
        if (text === "weekdays") return "Weekdays";
        if (text === "weekends") return "Weekends";
        return days.map(index => CHECKIN_DAY_LABELS[index]).join(", ");
    },

    // fork: the day chips apply to a repeating job at a time of day, or one with set hours
    usesDays() {
        const f = this.form || {};
        return !!f.recurring && (f.mode === "clock" || (f.mode === "relative" && !!f.windowOn));
    },

    // fork: set hours need both ends
    windowIncomplete() {
        const f = this.form || {};
        return !!f.recurring && f.mode === "relative" && !!f.windowOn && !(f.from && f.until);
    },

    // the form can be saved: something to do, a day for a job that picks days, both ends of set hours
    canSave() {
        if (this.saving || !(this.form.text || "").trim()) return false;
        if (this.usesDays() && !(this.form.daySet || []).length) return false;
        if (this.windowIncomplete()) return false;
        return true;
    },

    setRecurring(on) {
        if (on && !this.form.recurring && !this.recurringAllowed) return;
        this.form.recurring = !!on;
    },

    _blankForm() {
        return {
            kind: "reminder", title: "", text: "", recurring: false,
            mode: "clock", duration: "1h", time: this.nextHour(), date: "",
            daySet: checkinDaySet(""),
            windowOn: false, from: "07:00", until: "21:00",
        };
    },

    openCreate() {
        this.editing = { id: null, editable: true };
        this.form = this._blankForm();
        this.preview = null;
        this.error = "";
        this.loadStarters();
        Alpine.store("ui").openModal("scheduler_job");
    },

    // fork: a starter chip opens the form filled in; nothing is saved until Save
    openStarter(starter) {
        this.openCreate();
        if (!starter) return;
        Object.assign(this.form, {
            kind: starter.kind === "task" ? "task" : "reminder",
            title: starter.title || "",
            text: starter.text || "",
            recurring: !!starter.recurring && this.recurringAllowed,
            mode: starter.mode || "clock",
            duration: starter.duration || this.form.duration,
            time: starter.time || this.form.time,
            date: starter.date || "",
            daySet: checkinDaySet(starter.days || ""),
            windowOn: !!starter.window,
            from: starter.from || this.form.from,
            until: starter.until || this.form.until,
        });
    },

    // fork: the header popover is teleported so the scrolling panel cannot clip it
    openPanelMenu() {
        const btn = this.$refs?.panelMenuBtn;
        if (btn && typeof btn.getBoundingClientRect === "function") {
            const r = btn.getBoundingClientRect();
            const width = 244;
            this.headerMenuPos = {
                top: r.bottom + 6,
                left: Math.max(8, Math.min(r.right - width, window.innerWidth - width - 8)),
            };
        }
        this.headerMenuOpen = true;
    },

    togglePanelMenu() {
        if (this.headerMenuOpen) this.closePanelMenu();
        else this.openPanelMenu();
    },

    closePanelMenu() {
        this.headerMenuOpen = false;
    },

    notificationsState() {
        return Alpine.store("notifications")?.state?.() || "off";
    },

    notificationsLabel() {
        const state = this.notificationsState();
        if (state === "on") return "Notifications are on";
        if (state === "blocked") return "Notifications are blocked";
        if (state === "unsupported") return "Notifications are not available here";
        return "Notifications are off";
    },

    notificationsChip() {
        const state = this.notificationsState();
        if (state === "blocked") return "Notifications blocked";
        if (state === "unsupported") return "No notifications";
        return "Notifications off";
    },

    notificationsNeedAttention() {
        return this.notificationsState() !== "on";
    },

    notificationsHint() {
        const state = this.notificationsState();
        if (state === "on") {
            return Alpine.store("webpush")?.subscribed ? "Also when OpenLumara is closed." : "";
        }
        if (state === "blocked") return "Allow this site in your browser settings, then reload.";
        if (state === "unsupported") {
            const notes = Alpine.store("notifications");
            return (notes?.isIOS?.() && !notes?.standalone?.())
                ? "On iPhone and iPad, add OpenLumara to the Home Screen first."
                : "This browser cannot show notifications.";
        }
        return "Alerts show a check-in's name and status, never what it found.";
    },

    async toggleNotifications() {
        const notes = Alpine.store("notifications");
        this.closePanelMenu();
        if (!notes) return;
        if (this.notificationsState() === "on") notes.setEnabled(false);
        else await notes.turnOn();
    },

    async changePausedAll(event) {
        const target = event.target;
        const ok = await this.setPausedAll(target.checked);
        if (!ok) target.checked = this.pausedAll;
    },

    async changeWelcome(event) {
        const target = event.target;
        const schedule = Alpine.store("schedule");
        const ok = await schedule.setWelcome(target.checked);
        if (!ok) target.checked = schedule.welcome.enabled;
    },

    // fork: the switch shows while there's something to pause, or it's on
    showPauseAll() {
        return this.pausedAll || this.jobs.some(job => job.repeats && job.editable !== false);
    },

    // fork: pauses every repeating job (one-off reminders still run); off resumes only the
    // ones it paused
    async setPausedAll(on) {
        if (this.pausingAll) return false;
        this.pausingAll = true;
        this.error = "";
        try {
            const answer = await simpleApiPost("/api/ext/scheduler/pause_all", { paused: !!on });
            this.pausedAll = !!(answer && answer.paused_all);
            await this.load();
            return true;
        } catch (e) {
            this.error = this.errorText(e);
            return false;
        } finally {
            this.pausingAll = false;
        }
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
            daySet: checkinDaySet(f.days || ""),
            windowOn: !!f.window,
            from: f.from || "07:00",
            until: f.until || "21:00",
        };
        this.preview = null;
        this.error = "";
        this.loadStarters();
        Alpine.store("ui").openModal("scheduler_job");
    },

    closeModal() {
        this.editing = null;
        this.error = "";
        this.preview = null;
        clearTimeout(checkinPreview.timer);
        checkinPreview.seq++;
        Alpine.store("ui").closeModal();
    },

    // fork: the next run and timezone for the form as it stands (a GET: nothing is
    // saved). The modal's x-effect reads previewKey() and calls queuePreview() whenever a
    // schedule field changes; the latest request wins. The counter and timer live outside
    // the store, so the effect doesn't depend on what it writes
    previewKey() {
        const f = this.form || {};
        return JSON.stringify([this.editing && this.editing.id, f.mode, !!f.recurring, f.duration, f.time,
            f.date, f.daySet, !!f.windowOn, f.from, f.until]);
    },

    queuePreview() {
        if (!this.editing) return;
        const seq = ++checkinPreview.seq;
        clearTimeout(checkinPreview.timer);
        checkinPreview.timer = setTimeout(() => this.loadPreview(seq), 250);
    },

    async loadPreview(seq = ++checkinPreview.seq) {
        if (!this.editing) return;
        if ((this.usesDays() && !(this.form.daySet || []).length) || this.windowIncomplete()) {
            this.preview = null;
            return;
        }
        const p = this.payload();
        const query = new URLSearchParams({
            mode: p.mode, recurring: p.recurring ? "true" : "false",
            duration: p.duration, time: p.time, date: p.date, days: p.days,
        });
        if (p.window) {
            query.set("window", "true");
            query.set("from", p.from);
            query.set("until", p.until);
        }
        if (this.editing.id) query.set("id", this.editing.id);
        try {
            const answer = await simpleApiFetch(`/api/ext/scheduler/preview?${query}`);
            if (seq !== checkinPreview.seq) return;
            this.preview = {
                text: `${checkinTimesText(answer.times)}Next: ${answer.next_run_text} (${answer.timezone})`,
                schedule: answer.schedule || "", error: "",
            };
        } catch (e) {
            if (seq !== checkinPreview.seq) return;
            this.preview = { text: "", schedule: "", error: this.errorText(e) };
        }
    },

    payload() {
        const clock = this.form.mode === "clock";
        const windowed = this.form.mode === "relative" && !!this.form.recurring && !!this.form.windowOn;
        return {
            kind: this.form.kind,
            title: (this.form.title || "").trim(),
            text: (this.form.text || "").trim(),
            recurring: !!this.form.recurring,
            mode: this.form.mode,
            duration: this.form.mode === "relative" ? this.form.duration : "",
            time: clock ? this.form.time : "",
            date: clock && !this.form.recurring ? this.form.date : "",
            days: this.usesDays() ? checkinDaysText(this.form.daySet) : "",
            window: windowed,
            from: windowed ? this.form.from : "",
            until: windowed ? this.form.until : "",
        };
    },

    // fork: runNow (tasks: "Save & run now") also starts a run once it's saved, keeping
    // the schedule as it is
    async save({ runNow = false } = {}) {
        if (this.saving) return;

        if (!(this.form.text || "").trim()) {
            this.error = this.form.kind === "task" ? "say what the assistant should do" : "say what to remind you of";
            return;
        }
        if (this.usesDays() && !(this.form.daySet || []).length) {
            this.error = "pick at least one day";
            return;
        }
        if (this.windowIncomplete()) {
            this.error = "give the hours it runs between";
            return;
        }

        this.saving = true;
        this.error = "";

        try {
            let saved;
            if (this.editing && this.editing.id) {
                saved = await simpleApiPost("/api/ext/scheduler/update", Object.assign({ id: this.editing.id }, this.payload()));
            } else {
                saved = await simpleApiPost("/api/ext/scheduler/create", this.payload());
            }
            const id = (saved && saved.id) || (this.editing && this.editing.id);
            // saved: trying again (a run that couldn't start) must not make a second job
            if (id && this.editing && !this.editing.id) this.editing = { ...this.editing, id };
            if (runNow && id) await simpleApiPost("/api/ext/scheduler/run", { id });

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

    // fork: takes back an "always allow" given when answering one of the job's requests
    async revokeStanding(job, label) {
        await this._act(job, "/api/ext/scheduler/revoke_standing", { id: job.id, label });
    },

    // fork: the job's request waiting for the user's OK (the core schedule store has them)
    pendingApproval(job) {
        const schedule = Alpine.store("schedule");
        return job && schedule && typeof schedule.pendingForJob === "function"
            ? schedule.pendingForJob(job.id) : null;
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

// fork: the category's name comes from the server (core.scheduler.CHECKINS_CATEGORY,
// on <html data-checkins-category>)
function _checkinPanelCategory() {
    return document.documentElement.getAttribute("data-checkins-category") || "";
}

async function _checkinPanelChats() {
    const chats = [];
    const seen = new Set();
    const category = _checkinPanelCategory();
    if (!category) return chats;
    for (let page = 0; page < CHECKIN_PANEL_MAX_PAGES; page++) {
        const listed = await simpleApiFetch(
            `/api/chats?offset=${chats.length}&limit=${CHECKIN_PANEL_PAGE}&category=${encodeURIComponent(category)}`);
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
