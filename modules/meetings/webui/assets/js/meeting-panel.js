/*
 * Meetings sidebar panel. Lists the chats in the Meetings category and starts
 * a new meeting. Logic is shared through the meetingPanel store.
 */
const MEETING_PANEL_PAGE = 50;
const COLLAPSED_MEETING_GROUPS_KEY = "collapsedMeetingGroups";

function loadCollapsedMeetingGroups() {
    try {
        const saved = JSON.parse(localStorage.getItem(COLLAPSED_MEETING_GROUPS_KEY) || "{}");
        return saved && typeof saved === "object" && !Array.isArray(saved) ? saved : {};
    } catch (e) {
        return {};
    }
}

const MEETING_PANEL = {
    chats: [],
    loading: false,
    loadingMore: false,
    hasMore: false,
    error: "",
    // fork: date groups fold independently of the Chats and Check-ins sidebars
    collapsedGroups: loadCollapsedMeetingGroups(),
    _seq: 0,

    async refresh() {
        return await this.load();
    },

    // fork: every chat in the Meetings category is listed. meeting rooms carry
    // metadata.meeting_room, but meetings recorded before that flag existed don't,
    // and the category only ever holds meetings: filtering on the flag hid them.
    // a load started while another runs supersedes it (latest wins), so a refresh
    // after starting a meeting is never dropped.
    async load() {
        const seq = ++this._seq;
        this.loading = true;
        this.loadingMore = false;
        this.error = "";
        try {
            const data = await _meetingPanelFetchChats(_meetingPanelUrl(0));
            if (seq !== this._seq) {
                return;
            }
            this.chats = _meetingPanelRows(data);
            this.hasMore = !!data.has_more;
        } catch (e) {
            if (seq !== this._seq) {
                return;
            }
            this.chats = [];
            this.hasMore = false;
            this.error = _meetingPanelErrorText(e);
        } finally {
            if (seq === this._seq) {
                this.loading = false;
            }
        }
    },

    // the next page, after the chats already listed
    async loadMore() {
        if (this.loading || this.loadingMore || !this.hasMore) {
            return;
        }
        const seq = this._seq;
        this.loadingMore = true;
        try {
            const data = await _meetingPanelFetchChats(_meetingPanelUrl(this.chats.length));
            if (seq !== this._seq) {
                return;
            }
            // a chat that moved up a page between requests is listed once
            const seen = new Set(this.chats.map(chat => chat.id));
            this.chats = this.chats.concat(_meetingPanelRows(data).filter(chat => !seen.has(chat.id)));
            this.hasMore = !!data.has_more;
        } catch (e) {
            if (seq === this._seq) {
                this.error = _meetingPanelErrorText(e);
            }
        } finally {
            if (seq === this._seq) {
                this.loadingMore = false;
            }
        }
    },

    async remove(chat) {
        if (!chat || !chat.id) {
            return;
        }
        await Alpine.store("chat").deleteChat(chat.id);
        await this.load();
    },

    async rename(chat, title) {
        if (!chat || !chat.id || !title) {
            return;
        }
        await Alpine.store("chat").renameChat(chat.id, title);
        await this.load();
    },

    async open(chat) {
        if (!chat || !chat.id) {
            return;
        }
        await Alpine.store("chat").loadChat(chat.id);
    },

    // same date groups the Chats sidebar uses, so meeting cards get the same
    // TODAY / YESTERDAY headers and relative date line
    groups() {
        const groups = [];
        for (const chat of this.chats) {
            const { key, label } = _meetingPanelGroup(chat.updated);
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
            localStorage.setItem(COLLAPSED_MEETING_GROUPS_KEY, JSON.stringify(this.collapsedGroups));
        } catch (e) {
            // a full or blocked localStorage only loses the preference, not the toggle
        }
        return collapsed;
    },

    async start() {
        await Alpine.store("meets").startMeeting();
        await this.load();
    }
};

function _meetingPanelUrl(offset) {
    return `/api/chats?offset=${offset}&limit=${MEETING_PANEL_PAGE}&category=Meetings`;
}

function _meetingPanelRows(data) {
    const rows = Array.isArray(data.messages)
        ? data.messages
        : (Array.isArray(data.chats) ? data.chats : []);
    return rows.filter(chat => !!chat && !!chat.id);
}

// simpleApiFetch already unwraps the API envelope in the WebUI; fall back to fetch
// when this file is loaded outside that page (tests, other embeds).
async function _meetingPanelFetchChats(url) {
    if (typeof simpleApiFetch === "function") {
        const result = await simpleApiFetch(url);
        if (result && result.success === false) {
            throw new Error(result.data || "Could not load meetings");
        }
        if (result && !Array.isArray(result.messages) && result.data && typeof result.data === "object") {
            return result.data;
        }
        return result || {};
    }
    const response = await fetch(url);
    const raw = await response.json();
    if (!response.ok || (raw && raw.success === false)) {
        throw new Error((raw && raw.data) || (raw && raw.error) || "Could not load meetings");
    }
    return (raw && raw.data) || raw || {};
}

function _meetingPanelErrorText(e) {
    if (e && typeof e === "object") {
        return e.message || e.error || String(e);
    }
    return String(e || "");
}

function _meetingPanelGroup(updated) {
    if (typeof chatListGroup === "function") {
        return chatListGroup(updated);
    }
    return { key: "today", label: "TODAY" };
}

document.addEventListener("alpine:init", () => {
    Alpine.store("meetingPanel", MEETING_PANEL);
});

// fork: a chat was made, renamed, moved or deleted in another tab or on another
// device. only a panel that has loaded before reloads (it loads when its tab opens)
window.addEventListener("chats-changed", () => {
    const panel = Alpine.store("meetingPanel");
    if (panel && panel._seq > 0) panel.load();
});

function meetingPanelComponent() {
    return Alpine.store("meetingPanel");
}
