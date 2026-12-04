/*
 * the settings modal's calendar tab: the logged-in user's connected iCloud
 * calendar (modules/calendar.py). reminders the assistant makes go in the
 * calendar picked here, with an alert. the password never comes back from the server
 */
const CALENDAR_STORE = {
    account: null,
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

    async load() {
        this.loading = this.account === null;
        this.error = null;
        this.notice = null;
        this.testState = null;
        try {
            this.account = (await simpleApiFetch('/api/calendar/account')).account;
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
            this.account = (await this._send('POST', '/api/calendar/account', this.form)).account;
            this.notice = `Connected. Reminders go in "${this.account.calendar_name}".`;
            this.form = { username: '', password: '' };
        } catch (err) {
            this.error = err.message || String(err);
        }
        this.connecting = false;
    },

    async choose(url) {
        if (!this.account || url === this.account.calendar_url) return;
        this.choosing = true;
        this.error = null;
        this.notice = null;
        try {
            this.account = (await this._send('POST', '/api/calendar/account/calendar', { url })).account;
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
            this.account = (await this._send('POST', '/api/calendar/account/test')).account;
            this.testState = 'ok';
        } catch (err) {
            this.testState = err.message || String(err);
            // a refreshed calendar list was still saved
            try { this.account = (await simpleApiFetch('/api/calendar/account')).account; } catch (e) { /* keep */ }
        }
    },

    async disconnect() {
        if (!confirm('Disconnect iCloud? Its saved password is deleted. Reminders already in your calendar stay there.')) return;
        this.error = null;
        this.notice = null;
        this.testState = null;
        try {
            this.account = (await this._send('DELETE', '/api/calendar/account')).account;
        } catch (err) {
            this.error = err.message || String(err);
        }
    },
};
