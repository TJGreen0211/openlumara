/*
 * Meetings sidebar panel. Lists meeting-room chats in the Meetings category
 * and starts a new meeting. Logic is shared through the meetingPanel store.
 */
const MEETING_PANEL = {
    chats: [],
    loading: false,
    error: "",

    async refresh() {
        return await this.load();
    },

    async load() {
        if (this.loading) {
            return;
        }
        this.loading = true;
        this.error = "";
        try {
            const url = "/api/chats?offset=0&limit=50&category=Meetings";
            const data = await _meetingPanelFetchChats(url);
            const rows = Array.isArray(data.messages)
                ? data.messages
                : (Array.isArray(data.chats) ? data.chats : []);
            // the API filters the category; meeting rooms are further marked in metadata
            this.chats = rows.filter(chat => !!chat && !!chat.metadata && !!chat.metadata.meeting_room);
        } catch (e) {
            this.chats = [];
            this.error = _meetingPanelErrorText(e);
        } finally {
            this.loading = false;
        }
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

    async start() {
        await Alpine.store("meets").startMeeting();
        await this.load();
    }
};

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

function meetingPanelComponent() {
    return Alpine.store("meetingPanel");
}
