/*
 * fork: the Calendar tab's account modal (modals/calendar_account.html; it was the settings
 * modal's calendar tab): the logged-in user's connected calendar, iCloud or Outlook.
 * reminders the assistant makes go in the calendar picked here, with an alert. outlook
 * uses an account connected in Settings > Email (sign in with microsoft). the iCloud
 * password never comes back from the server. routes: /api/ext/calendar/account/*
 */
const CALENDAR_STORE = {
    account: null,
    // outlook accounts from the email tab: [{id, email, calendar, needs_signin}]
    outlook: { signin: false, accounts: [] },
    loaded: false,
    loading: false,
    error: null,
    notice: null,

    form: { username: '', password: '' },
    connecting: false,
    choosing: false,
    // null | 'testing' | 'ok' | error message
    testState: null,

    get canConnect() {
        return !this.connecting && this.form.username.trim() && this.form.password.trim();
    },

    get isOutlook() {
        return this.account?.provider === 'outlook';
    },

    // show the outlook choice when it's set up, or the user already has an outlook account
    get outlookShown() {
        return this.outlook.signin || this.outlook.accounts.length > 0;
    },

    async _send(method, url, body = null) {
        const response = await fetch(url, {
            method,
            headers: {
                'Content-Type': 'application/json',
                'X-CSRF-Token': document.documentElement.getAttribute('data-csrf-token') || ''
            },
            body: body === null ? null : JSON.stringify(body)
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok || !data.success) {
            throw new Error(data.data || 'Request failed');
        }
        return data.data;
    },

    _apply(view) {
        this.account = view.account;
        this.outlook = view.outlook || { signin: false, accounts: [] };
    },

    async load() {
        this.loading = !this.loaded;
        this.error = null;
        this.notice = null;
        this.testState = null;
        try {
            this._apply(await simpleApiFetch('/api/ext/calendar/account'));
            this.loaded = true;
        } catch (err) {
            this.error = err.message || String(err);
        }
        this.loading = false;
    },

    async connect() {
        if (!this.canConnect) return;
        this.connecting = true;
        this.error = null;
        this.notice = null;
        try {
            // the server signs in and lists the calendars before saving: a few seconds
            this._apply(await this._send('POST', '/api/ext/calendar/account/icloud', this.form));
            this.notice = `Connected. Reminders go in "${this.account.calendar_name}".`;
            this.form = { username: '', password: '' };
        } catch (err) {
            this.error = err.message || String(err);
        }
        this.connecting = false;
    },

    async connectOutlook(outlookAccount) {
        this.connecting = true;
        this.error = null;
        this.notice = null;
        try {
            this._apply(await this._send('POST', '/api/ext/calendar/account/outlook', { account_id: outlookAccount.id }));
            this.notice = `Connected. Reminders go in "${this.account.calendar_name}".`;
        } catch (err) {
            this.error = err.message || String(err);
        }
        this.connecting = false;
    },

    async choose(id) {
        if (!this.account || id === this.account.calendar_id) return;
        this.choosing = true;
        this.error = null;
        this.notice = null;
        try {
            this._apply(await this._send('POST', '/api/ext/calendar/account/calendar', { id }));
            this.notice = `Reminders now go in "${this.account.calendar_name}".`;
        } catch (err) {
            this.error = err.message || String(err);
        }
        this.choosing = false;
    },

    async test() {
        this.testState = 'testing';
        this.error = null;
        this.notice = null;
        try {
            this._apply(await this._send('POST', '/api/ext/calendar/account/test'));
            this.testState = 'ok';
        } catch (err) {
            this.testState = err.message || String(err);
            // a refreshed calendar list was still saved
            try { this._apply(await simpleApiFetch('/api/ext/calendar/account')); } catch (e) { /* keep */ }
        }
    },

    async disconnect() {
        const message = this.isOutlook
            ? 'Stop putting reminders in Outlook? Your Outlook account stays connected in Email. Reminders already in your calendar stay there.'
            : 'Disconnect iCloud? Its saved password is deleted. Reminders already in your calendar stay there.';
        if (!confirm(message)) return;
        this.error = null;
        this.notice = null;
        this.testState = null;
        try {
            this._apply(await this._send('POST', '/api/ext/calendar/account/disconnect'));
        } catch (err) {
            this.error = err.message || String(err);
        }
    },
};

document.addEventListener('alpine:init', () => {
    Alpine.store('calendar', CALENDAR_STORE);
});
