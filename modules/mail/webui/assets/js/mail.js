/* Email sidebar panel + message modal. Talks to /api/ext/mail/.
   Email bodies are untrusted text and are only ever rendered with x-text. */
const MAIL_PANEL = {
    accounts: [],
    // fork: the address shown, "" for all accounts, null until the first load picks one
    account: null,
    messages: [],
    notice: "",
    loading: false,
    loaded: false,
    error: "",
    query: "",
    unreadOnly: false,
    days: 14,
    limit: 15,
    viewer: { open: false, loading: false, error: "", email: null },

    async refresh(force = false) {
        if (this.loading) return;
        this.loading = true;
        this.error = "";
        try {
            await this.loadAccounts(force);
            await this.loadRecent(force);
        } catch (e) {
            this.error = this.errorText(e);
        } finally {
            this.loading = false;
        }
    },

    async loadAccounts(force = false) {
        if (this.accounts.length && !force) return;
        const data = await simpleApiFetch("/api/ext/mail/accounts") || {};
        this.accounts = Array.isArray(data.accounts) ? data.accounts : [];
        const addresses = this.accounts.map(acct => acct.email).filter(Boolean);
        // "all accounts" is a choice too: keep it across refreshes
        if (this.account === null || (this.account !== "" && !addresses.includes(this.account))) {
            this.account = addresses[0] || "";
        }
    },

    async loadRecent(force = false) {
        if (this.loaded && !force) return;
        if (this.accounts.length === 0) {
            this.messages = [];
            this.notice = "";
            this.loaded = true;
            return;
        }
        const params = new URLSearchParams({
            days: String(this.days),
            limit: String(this.limit)
        });
        if (this.query.trim()) params.set("query", this.query.trim());
        if (this.unreadOnly) params.set("unread_only", "1");
        if (this.account) params.set("account", this.account);

        const data = await simpleApiFetch(`/api/ext/mail/recent?${params.toString()}`) || {};
        this.notice = data.notice || "";
        const groups = Array.isArray(data.accounts) ? data.accounts : [];
        this.messages = groups.flatMap(group =>
            (Array.isArray(group.emails) ? group.emails : []).map(msg => ({
                ...msg,
                mailAccount: msg.account || group.account || ""
            }))
        );

        const failures = groups.filter(group => group.error)
            .map(group => `${group.account || "account"}: ${group.error}`);
        if (failures.length) this.error = failures.join(" ");
        this.loaded = true;
    },

    async setAccount(account) {
        if (account && typeof account === "object") account = account.target ? account.target.value : account.email;
        this.account = account || "";
        this.messages = [];
        this.loaded = false;
        this.error = "";
        this.loading = true;
        try {
            await this.loadRecent(true);
        } catch (e) {
            this.error = this.errorText(e);
        } finally {
            this.loading = false;
        }
    },

    async open(message) {
        if (!message || !message.id) {
            this.error = "That message has no id; refresh the list and try again.";
            return;
        }

        this.viewer = { open: true, loading: true, error: "", email: { ...message } };
        Alpine.store("ui").openModal("email_message");

        try {
            const data = await simpleApiFetch(`/api/ext/mail/message?id=${encodeURIComponent(message.id)}`) || {};
            if (data.email) this.viewer.email = data.email;
            if (data.notice) this.notice = data.notice;
        } catch (e) {
            this.viewer.error = this.errorText(e);
        } finally {
            this.viewer.loading = false;
        }
    },

    close() {
        this.viewer = { open: false, loading: false, error: "", email: null };
        Alpine.store("ui").closeModal();
    },

    formatDate(value) {
        if (!value) return "";
        const date = new Date(value);
        if (Number.isNaN(date.getTime())) return String(value);
        const today = new Date();
        const sameDay = date.getFullYear() === today.getFullYear()
            && date.getMonth() === today.getMonth()
            && date.getDate() === today.getDate();
        const time = date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
        return sameDay ? time : date.toLocaleDateString([], { month: "short", day: "numeric" });
    },

    errorText(e) {
        if (e && typeof e === "object") {
            if (e.message) return e.message;
            if (e.error) return e.error;
            if (Array.isArray(e.accounts)) {
                const failures = e.accounts
                    .filter(entry => entry && entry.error)
                    .map(entry => `${entry.account || "account"}: ${entry.error}`);
                if (failures.length) return failures.join(" ");
            }
            return JSON.stringify(e);
        }
        return String(e || "");
    }
};

document.addEventListener("alpine:init", () => {
    Alpine.store("mailPanel", MAIL_PANEL);
});

function mailPanelComponent() {
    return Alpine.store("mailPanel");
}