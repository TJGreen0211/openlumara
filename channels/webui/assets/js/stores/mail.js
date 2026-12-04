/*
 * the settings modal's email tab: the logged-in user's connected email
 * accounts (modules/mail/module.py). gmail connects with "sign in with google" (once
 * an admin has set up the google client here) or an app password; outlook only
 * with "sign in with microsoft" (once an admin has set up the microsoft app).
 * passwords, tokens and client secrets never come back from the server
 */
const MAIL_STORE = {
    accounts: [],
    providers: [],
    loading: false,
    error: null,
    notice: null,

    // the connect form
    form: { provider: 'gmail', email: '', password: '', imap_host: '', imap_port: 993, username: '' },
    connecting: false,
    // account id -> 'testing' | 'ok' | error message
    testState: {},

    // sign in with google / microsoft
    googleSignin: false,      // the admin has set up the google client
    microsoftSignin: false,   // the admin has set up the microsoft app
    calendarWanted: false,    // the calendar module is on: outlook sign-ins can include the calendar
    signingIn: false,
    useAppPassword: false,    // gmail: show the app password steps instead of the google button
    _listening: false,

    // admin: the google client every user signs in through
    googleClient: { configured: false, client_id: '' },
    googleForm: { client_id: '', client_secret: '' },
    googleSaving: false,
    googleError: null,
    showGoogleSetup: false,

    // admin: the microsoft app every user signs in through
    microsoftClient: { configured: false, client_id: '', tenant: '' },
    microsoftForm: { client_id: '', client_secret: '', tenant: '' },
    microsoftSaving: false,
    microsoftError: null,
    showMicrosoftSetup: false,

    get isGmail() {
        return this.form.provider === 'gmail';
    },

    // outlook has no password form: sign in with microsoft only
    get isOutlook() {
        return this.form.provider === 'outlook';
    },

    get isAdmin() {
        return Alpine.store('settings').isAdmin;
    },

    // gmail shows the google button unless sign-in isn't set up or the user chose an app password
    get showGoogleButton() {
        return this.isGmail && this.googleSignin && !this.useAppPassword;
    },

    get canConnect() {
        const f = this.form;
        return !this.connecting && !this.isOutlook && f.email.trim() && f.password.trim()
            && (this.isGmail || f.imap_host.trim());
    },

    // the address google sends users back to; the admin registers it in google cloud
    get redirectUri() {
        return `${window.location.origin}/api/mail/google/callback`;
    },

    // the same for microsoft; the admin registers it in microsoft entra
    get microsoftRedirectUri() {
        return `${window.location.origin}/api/mail/microsoft/callback`;
    },

    // microsoft only returns users to https addresses (or localhost)
    get microsoftRedirectProblem() {
        const { protocol, hostname } = window.location;
        const local = hostname === 'localhost' || hostname === '127.0.0.1' || hostname === '[::1]';
        if (local || protocol === 'https:') return null;
        return 'Microsoft only accepts https addresses (or localhost). Open the app over https to set this up.';
    },

    // google only returns users to https addresses with a domain name (or localhost)
    get redirectUriProblem() {
        const { protocol, hostname } = window.location;
        const local = hostname === 'localhost' || hostname === '127.0.0.1' || hostname === '[::1]';
        if (local) return null;
        if (protocol !== 'https:') {
            return 'Google only accepts https addresses (or localhost). Open the app over https with a domain name to set this up.';
        }
        if (/^[\d.]+$/.test(hostname) || hostname.includes(':')) {
            return "Google doesn't accept IP addresses. Open the app through a domain name to set this up.";
        }
        return null;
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

    _apply(data) {
        this.accounts = data.accounts;
        this.providers = data.providers;
        this.googleSignin = !!data.google_signin;
        this.microsoftSignin = !!data.microsoft_signin;
        this.calendarWanted = !!data.calendar_wanted;
    },

    async load() {
        this.loading = this.accounts.length === 0;
        this.error = null;
        this._listen();
        try {
            this._apply(await simpleApiFetch('/api/mail/accounts'));
            if (this.isAdmin) {
                this.googleClient = await simpleApiFetch('/api/mail/google/client');
                this.googleForm.client_id = this.googleClient.client_id || '';
                this.microsoftClient = await simpleApiFetch('/api/mail/microsoft/client');
                this.microsoftForm.client_id = this.microsoftClient.client_id || '';
                this.microsoftForm.tenant = this.microsoftClient.tenant || '';
            }
        } catch (err) {
            this.error = err.message || String(err);
        }
        this.loading = false;
    },

    resetForm() {
        this.form = { provider: this.form.provider, email: '', password: '', imap_host: '', imap_port: 993, username: '' };
    },

    async connect() {
        if (!this.canConnect) return;
        this.connecting = true;
        this.error = null;
        this.notice = null;
        try {
            // the server logs in before saving, so this can take a few seconds
            this._apply(await this._send('POST', '/api/mail/accounts', this.form));
            this.notice = `Connected ${this.form.email.trim()}.`;
            this.resetForm();
        } catch (err) {
            this.error = err.message || String(err);
        }
        this.connecting = false;
    },

    async test(account) {
        this.testState = { ...this.testState, [account.id]: 'testing' };
        let state;
        try {
            await this._send('POST', `/api/mail/accounts/${encodeURIComponent(account.id)}/test`);
            state = 'ok';
        } catch (err) {
            state = err.message || String(err);
        }
        this.testState = { ...this.testState, [account.id]: state };
        // a failed google / microsoft renewal marks the account as needing a new sign-in
        if (state !== 'ok' && (account.auth === 'google' || account.auth === 'microsoft')) this.load();
    },

    async remove(account) {
        const what = account.auth === 'google' ? 'Its Google sign-in is deleted'
            : account.auth === 'microsoft' ? 'Its Microsoft sign-in is deleted'
            : 'Its saved password is deleted';
        if (!confirm(`Disconnect ${account.email}? ${what}. Your email itself isn't touched.`)) return;
        this.error = null;
        this.notice = null;
        try {
            this._apply(await this._send('DELETE', `/api/mail/accounts/${encodeURIComponent(account.id)}`));
        } catch (err) {
            this.error = err.message || String(err);
        }
    },

    // -- sign in with google / microsoft --
    // the page google or microsoft returns to reports back over a BroadcastChannel (google's pages can
    // cut the popup's link to this window, so window.opener isn't reliable) and postMessage
    _listen() {
        if (this._listening) return;
        this._listening = true;
        const onResult = async (data) => {
            if (!data || data.type !== 'mail-signin') return;
            this.signingIn = false;
            // reload first: load() clears the message
            await this.load();
            if (data.ok) {
                this.notice = data.message;
                this.error = null;
            } else {
                this.error = data.message;
                this.notice = null;
            }
        };
        try {
            new BroadcastChannel('ol-mail').onmessage = (event) => onResult(event.data);
        } catch (e) { /* old browsers: postMessage below, or the focus reload */ }
        window.addEventListener('message', (event) => {
            if (event.origin === window.location.origin) onResult(event.data);
        });
        // if the popup closes without reporting back, stop waiting when the user returns
        window.addEventListener('focus', () => {
            if (this.signingIn) setTimeout(() => { if (this.signingIn) { this.signingIn = false; this.load(); } }, 1500);
        });
    },

    signInWithGoogle(loginHint = '') {
        return this._signIn('google', loginHint);
    },

    signInWithMicrosoft(loginHint = '') {
        return this._signIn('microsoft', loginHint);
    },

    // an account whose sign-in expired: sign in again the same way
    signInAgain(account) {
        return this._signIn(account.auth, account.email);
    },

    async _signIn(provider, loginHint = '') {
        this.error = null;
        this.notice = null;
        // an installed app (PWA) signs in in its own window: a popup there opens a separate
        // browser that doesn't have this login session
        const standalone = window.matchMedia('(display-mode: standalone)').matches || navigator.standalone;
        // open the popup straight away, inside the click, or the browser blocks it
        const popup = standalone ? null : window.open('', `ol-${provider}-signin`, 'popup,width=520,height=700');
        this.signingIn = true;
        try {
            const { url } = await this._send('POST', `/api/mail/${provider}/start`, {
                origin: window.location.origin,
                mode: popup ? 'popup' : 'tab',
                login_hint: loginHint
            });
            if (popup) {
                popup.location.href = url;
            } else {
                window.location.href = url;
            }
        } catch (err) {
            if (popup) popup.close();
            this.signingIn = false;
            this.error = err.message || String(err);
        }
    },

    // -- admin: google client --
    async saveGoogleClient() {
        this.googleSaving = true;
        this.googleError = null;
        try {
            this.googleClient = await this._send('POST', '/api/mail/google/client', this.googleForm);
            this.googleForm.client_secret = '';
            this.showGoogleSetup = false;
            await this.load();
        } catch (err) {
            this.googleError = err.message || String(err);
        }
        this.googleSaving = false;
    },

    async removeGoogleClient() {
        if (!confirm('Turn off Sign in with Google? Accounts connected with it stop working until they reconnect.')) return;
        this.googleError = null;
        try {
            this.googleClient = await this._send('DELETE', '/api/mail/google/client');
            this.googleForm = { client_id: '', client_secret: '' };
            await this.load();
        } catch (err) {
            this.googleError = err.message || String(err);
        }
    },

    // -- admin: microsoft app --
    async saveMicrosoftClient() {
        this.microsoftSaving = true;
        this.microsoftError = null;
        try {
            this.microsoftClient = await this._send('POST', '/api/mail/microsoft/client', this.microsoftForm);
            this.microsoftForm.client_secret = '';
            this.showMicrosoftSetup = false;
            await this.load();
        } catch (err) {
            this.microsoftError = err.message || String(err);
        }
        this.microsoftSaving = false;
    },

    async removeMicrosoftClient() {
        if (!confirm('Turn off Sign in with Microsoft? Outlook accounts stop working until it is set up again.')) return;
        this.microsoftError = null;
        try {
            this.microsoftClient = await this._send('DELETE', '/api/mail/microsoft/client');
            this.microsoftForm = { client_id: '', client_secret: '', tenant: '' };
            await this.load();
        } catch (err) {
            this.microsoftError = err.message || String(err);
        }
    },

    copyRedirectUri(uri = null) {
        navigator.clipboard?.writeText(uri || this.redirectUri);
        this.notice = 'Copied the redirect address.';
    }
};
