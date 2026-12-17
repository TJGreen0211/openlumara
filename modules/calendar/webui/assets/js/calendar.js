/* -- AI GENERATED CODE (Qwen3.8 Flash Next) :: 2026-10-13
   calendar sidebar panel + event modal logic. Talks to /api/ext/calendar/. */
const CALENDAR_PANEL = {
    events: [],
    loading: false,
    loaded: false,
    error: "",
    days: 14,
    editing: null,
    // fork: a read-only details modal, like the Email panel's message viewer. The list
    // already has every field we show, so opening one needs no API call.
    viewer: { open: false, event: null },
    form: { title: "", date: "", time: "", notify: true, channel: "" },
    saving: false,

    async refresh(force = false) {
        if (force || !this.loaded) {
            // fork: the refresh button reads the connected calendar again
            await this.load(force);
        }
        // fork: no "notify via" channels (a WebUI user's reminders come to the WebUI), so
        // upstream's loadChannels() and its /channels route are left out; the connected
        // calendar instead, shown at the top of the tab
        await Alpine.store("calendar")?.load?.();
    },

    async load(fresh = false) {
        this.loading = true;
        this.error = "";

        try {
            // fork: {events, errors}: the connected iCloud/Outlook calendar is read live, and
            // one that couldn't be read is said so instead of looking empty
            const params = new URLSearchParams({ days: String(this.days) });
            if (fresh) params.set("fresh", "1");
            const data = await simpleApiFetch(`/api/ext/calendar/upcoming?${params.toString()}`) || {};
            this.events = Array.isArray(data) ? data : (Array.isArray(data.events) ? data.events : []);
            const errors = Array.isArray(data.errors) ? data.errors.filter(Boolean) : [];
            if (errors.length) this.error = errors.join(" ");
            this.loaded = true;
        } catch (e) {
            this.error = this.errorText(e);
        } finally {
            this.loading = false;
        }
    },

    groups() {
        const out = [];
        const byKey = {};

        for (const ev of this.events) {
            // fork: an event still going from an earlier day is listed under today (`day`)
            const key = ev.day || (ev.date || "").substring(0, 10);
            if (!byKey[key]) {
                byKey[key] = { key: key, label: this.dayLabel(key), items: [] };
                out.push(byKey[key]);
            }
            byKey[key].items.push(ev);
        }

        return out;
    },

    dayLabel(key) {
        const today = new Date();
        const todayKey = this.localDateKey(today);
        const tomorrow = new Date(today);
        tomorrow.setDate(tomorrow.getDate() + 1);

        if (key === todayKey) return "today";
        if (key === this.localDateKey(tomorrow)) return "tomorrow";

        const parts = key.split("-").map(Number);
        if (parts.length !== 3) return key;

        const date = new Date(parts[0], parts[1] - 1, parts[2]);
        return date.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
    },

    localDateKey(date) {
        const y = date.getFullYear();
        const m = String(date.getMonth() + 1).padStart(2, "0");
        const d = String(date.getDate()).padStart(2, "0");
        return `${y}-${m}-${d}`;
    },

    fmtTime(dateStr) {
        const parts = (dateStr || "").split("T");
        if (parts.length < 2) return "--:--";
        return parts[1].substring(0, 5);
    },

    isPast(ev) {
        // fork: an event is past once it ends; an all-day event lasts until the end of its
        // (last) day. `end` is set for events read from the connected calendar, and an
        // all-day event's end is the day after its last one
        const today = this.localDateKey(new Date());
        if (ev.all_day) {
            if (ev.end) return ev.end.substring(0, 10) <= today;
            return (ev.date || "").substring(0, 10) < today;
        }
        return new Date(ev.end || ev.date).getTime() < Date.now();
    },

    // fork: what the time column shows
    whenText(ev) {
        if (ev.all_day) return "all day";
        if (ev.day && ev.day !== (ev.date || "").substring(0, 10)) return "ongoing";
        return this.fmtTime(ev.date);
    },

    // fork: when a longer event ends ("until 10:30", "until Fri, Dec 18")
    untilText(ev) {
        if (!ev.end) return "";
        const startDay = (ev.date || "").substring(0, 10);
        if (ev.all_day) {
            const parts = ev.end.substring(0, 10).split("-").map(Number);
            if (parts.length !== 3) return "";
            const lastDay = this.localDateKey(new Date(parts[0], parts[1] - 1, parts[2] - 1));
            return lastDay > startDay ? `until ${this.dayLabel(lastDay)}` : "";
        }
        if (ev.end <= ev.date) return "";
        const endDay = ev.end.substring(0, 10);
        if (endDay === startDay) return `until ${this.fmtTime(ev.end)}`;
        return `until ${this.dayLabel(endDay)} ${this.fmtTime(ev.end)}`;
    },

    // fork: the line under the title: until when, where, and which of their calendars
    metaText(ev) {
        return [this.untilText(ev), ev.location, ev.calendar].filter(Boolean).join(" · ");
    },

    // fork: the details modal shows the whole date and title, not the card's short labels
    detailDate(value) {
        const key = (value || "").substring(0, 10);
        const parts = key.split("-").map(Number);
        if (parts.length !== 3 || parts.some(n => Number.isNaN(n))) return key;
        const date = new Date(parts[0], parts[1] - 1, parts[2]);
        return date.toLocaleDateString(undefined, {
            weekday: "short", month: "short", day: "numeric", year: "numeric"
        });
    },

    detailWhen(ev) {
        const time = ev.all_day ? "all day" : this.fmtTime(ev.date);
        return [this.detailDate(ev.date), time].filter(Boolean).join(" · ");
    },

    detailUntil(ev) {
        if (!ev.end) return "";
        const startDay = (ev.date || "").substring(0, 10);
        if (ev.all_day) {
            // an all-day event's end is exclusive: DTEND is the day after its last one
            const parts = ev.end.substring(0, 10).split("-").map(Number);
            if (parts.length !== 3) return "";
            const lastDay = this.localDateKey(new Date(parts[0], parts[1] - 1, parts[2] - 1));
            return lastDay > startDay ? this.detailDate(lastDay) : "";
        }
        if (ev.end <= ev.date) return "";
        const endDay = ev.end.substring(0, 10);
        const time = this.fmtTime(ev.end);
        if (endDay === startDay) return time;
        return [this.detailDate(endDay), time].filter(Boolean).join(" · ");
    },

    detailCalendar(ev) {
        return [ev.provider || (ev.calendar ? "iCloud" : ""), ev.calendar].filter(Boolean).join(" · ");
    },

    detailReminder(ev) {
        if (ev.provider) return `alerts in your ${ev.provider} calendar`;
        return ev.notify ? "OpenLumara reminder is on" : "no reminder";
    },

    // fork: the connected iCloud/Outlook calendar, if any ($store.calendar, calendar_account.js)
    connectedText() {
        const account = Alpine.store("calendar")?.account;
        if (!account) return "";
        const provider = account.provider === "outlook" ? "Outlook" : "iCloud";
        return `${provider}: ${account.calendar_name || account.username}`;
    },

    openAccount() {
        Alpine.store("ui").openModal("calendar_account");
    },

    openDetails(ev) {
        if (!ev) return;
        this.viewer = { open: true, event: { ...ev } };
        Alpine.store("ui").openModal("calendar_event_details");
    },

    closeDetails() {
        this.viewer = { open: false, event: null };
        Alpine.store("ui").closeModal();
    },

    // fork: a click anywhere on a card opens it, except on its edit/delete buttons. Like
    // the docs cards, check where the click came from rather than stopping it: an action
    // button's click belongs to that button.
    openFromCard(event, ev) {
        const target = event && event.target;
        if (target && target.closest && target.closest(".cal-actions")) return;
        this.openDetails(ev);
    },

    openFromKey(event, ev) {
        // only when the card itself has focus; Enter on an action button belongs to it
        if (event && event.target !== event.currentTarget) return;
        this.openDetails(ev);
    },

    openCreate() {
        const now = new Date();
        now.setMinutes(now.getMinutes() + 60);

        this.editing = { id: null, provider: null, all_day: false };
        this.form = {
            title: "",
            date: this.localDateKey(now),
            time: `${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")}`,
            notify: true,
            channel: "",
        };
        this.error = "";
        Alpine.store("ui").openModal("calendar_event");
    },

    openEdit(ev) {
        // fork: an event made in their own calendar is only shown here
        if (ev.editable === false) return;
        // fork: provider and all_day decide which fields the modal shows
        this.editing = { id: ev.id, provider: ev.provider || null, all_day: !!ev.all_day };
        this.form = {
            title: ev.title || "",
            date: (ev.date || "").substring(0, 10),
            time: ev.all_day ? "" : this.fmtTime(ev.date),
            notify: !!ev.notify,
            channel: ev.notify_channel || "",
        };
        this.error = "";
        Alpine.store("ui").openModal("calendar_event");
    },

    closeModal() {
        this.editing = null;
        this.error = "";
        Alpine.store("ui").closeModal();
    },

    async save() {
        if (this.saving) return;

        const title = this.form.title.trim();
        if (!title || !this.form.date) {
            this.error = "a title and a date are required";
            return;
        }

        this.saving = true;
        this.error = "";

        try {
            if (this.editing && this.editing.id) {
                await simpleApiPost("/api/ext/calendar/update", {
                    id: this.editing.id,
                    title: title,
                    date: this.form.date,
                    time: this.form.time, // fork: empty keeps an all-day reminder all-day
                    notify: this.form.notify,
                    notify_channel: this.form.channel || null,
                });
            } else {
                await simpleApiPost("/api/ext/calendar/create", {
                    title: title,
                    date: this.form.date,
                    time: this.form.time, // fork: empty makes an all-day reminder (connected calendar)
                    notify: this.form.notify,
                    notify_channel: this.form.channel || null,
                });
            }

            await this.load();
            this.closeModal();
        } catch (e) {
            this.error = this.errorText(e);
        } finally {
            this.saving = false;
        }
    },

    async remove(ev) {
        if (ev.editable === false) return;
        // fork: say when it's deleted from their own calendar too
        const where = ev.provider ? ` It's deleted from your ${ev.provider} calendar too.` : "";
        if (!window.confirm(`Delete event "${ev.title}"?${where}`)) return;

        this.error = "";
        try {
            await simpleApiPost("/api/ext/calendar/delete", { id: ev.id });
            await this.load();
        } catch (e) {
            this.error = this.errorText(e);
        }
    },

    errorText(e) {
        if (e && typeof e === "object") return e.message || JSON.stringify(e);
        return String(e);
    }
};

document.addEventListener("alpine:init", () => {
    Alpine.store("calendarPanel", CALENDAR_PANEL);
});

// -- AI GENERATED CODE (Qwen3.8 Flash Next) :: 2026-10-13
// fresh Proxy per mount (see shell.js shellTermComponent for why x-data
// must never receive the store object directly)
function calendarPanelComponent() {
    const target = {};
    const src = () => Alpine.store("calendarPanel") || CALENDAR_PANEL;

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
