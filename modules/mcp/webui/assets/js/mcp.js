/*
 * fork: Settings > Connections (templates/modals/settings/index.html), the one page for MCP
 * servers. Each user connects their own account on a row: a browser sign-in (OAuth) or a
 * key, tried against the service before it's saved. A key goes in and never comes back out:
 * the server only says whether one is saved. Admins also add servers (paste the address,
 * Check works out how people connect), change or remove them, and hide built-in ones, on the
 * same page. routes: /api/ext/mcp/*. sign-in works like the email page's: a popup (a tab in
 * an installed app) whose last page reports back over a BroadcastChannel and postMessage
 */
const MCP_DEFAULT_KEY_HEADER = 'Authorization: Bearer {key}';

const MCP_CONNECTIONS_STORE = {
    servers: [],
    readOnly: true,
    loaded: false,
    loading: false,
    error: null,
    notice: null,
    // server name -> the key being typed
    keys: {},
    // server name -> 'saving' | 'testing' | 'removing' | 'signing-in' | 'changing' while a request runs
    busy: {},
    // server name -> what's open on its row: 'key' (the key form) or 'tools' (its tool list)
    open: {},
    // admins: the routes behind it refuse everyone else, and then these stay empty
    admin: false,
    problems: [],
    hidden: [],
    added: {},
    // admins: the add/change form, or null
    form: null,

    _errorText(err) {
        if (!err) return 'Request failed';
        if (typeof err === 'string') return err;
        return err.message || err.content || String(err);
    },

    _apply(view) {
        if (!view) return;
        if (view.servers) this.servers = view.servers;
        if ('read_only' in view) this.readOnly = !!view.read_only;
        if (view.admin) this._applyAdmin(view.admin);
    },

    _applyAdmin(view) {
        this.problems = view.problems || [];
        this.hidden = view.hidden || [];
        this.added = view.added || {};
    },

    _setBusy(name, state) {
        const busy = { ...this.busy };
        if (state) busy[name] = state; else delete busy[name];
        this.busy = busy;
    },

    // -- what a row shows --
    label(server) {
        return server.label || server.name;
    },

    initial(server) {
        return (this.label(server).match(/[A-Za-z0-9]/) || ['?'])[0].toUpperCase();
    },

    description(server) {
        if (server.description) return server.description;
        return server.kind === 'program' ? 'Runs on this server' : server.where;
    },

    _attention(server) {
        return !!(server.signin_expired && !server.has_key);
    },

    groups() {
        const groups = { attention: [], connected: [], available: [] };
        for (const server of this.servers) {
            if (this._attention(server)) groups.attention.push(server);
            else if (server.usable) groups.connected.push(server);
            else groups.available.push(server);
        }
        return [
            { id: 'attention', title: 'Needs attention', servers: groups.attention },
            { id: 'connected', title: 'Connected', servers: groups.connected },
            { id: 'available', title: 'Available', servers: groups.available },
        ].filter(group => group.servers.length);
    },

    status(server) {
        if (this._attention(server)) return 'Your sign-in ran out. Reconnect to keep using it.';
        if (!server.usable) {
            if (server.signin && server.needs_key) return 'Sign in with your account, or use a key';
            if (server.signin) return 'Sign in with your account';
            return server.needs_key ? 'Needs your own key' : '';
        }
        const parts = [server.signed_in ? 'Signed in' : server.has_key ? 'Connected with your key'
            : 'No sign-in needed'];
        if (server.tools) {
            parts.push(`${server.tools} tool${server.tools === 1 ? '' : 's'}`);
        } else if (!server.error) {
            parts.push(server.listed_at ? 'no tools it can use' : 'not checked yet');
        }
        if (this.readOnly && server.tools) parts.push('read only');
        return parts.join(' · ');
    },

    primary(server) {
        const name = server.name;
        if (this.busy[name] === 'signing-in') return { label: 'Waiting for sign-in…', run: () => {} };
        if (this.open[name] === 'key') return null;
        if (this._attention(server) && server.signin) {
            return { label: 'Reconnect', run: () => this.signIn(server) };
        }
        if (server.needs_account && !server.usable) {
            return { label: 'Connect', run: () => (server.signin ? this.signIn(server) : this.openKey(server)) };
        }
        return null;
    },

    offersKeyInstead(server) {
        return !!(server.signin && server.needs_key && !server.has_key && !server.signed_in
            && this.open[server.name] !== 'key' && this.busy[server.name] !== 'signing-in');
    },

    menuItems(server) {
        const items = [];
        if (server.usable) items.push({ label: 'Test connection', run: () => this.test(server) });
        if (server.usable && (server.tool_names || []).length) {
            const shown = this.open[server.name] === 'tools';
            items.push({ label: shown ? 'Hide tools' : 'Show tools', run: () => this._toggle(server.name, 'tools') });
        }
        if (server.has_key) items.push({ label: 'Replace key', run: () => this.openKey(server) });
        if (server.has_key || server.signed_in || server.signin_expired) {
            items.push({ label: 'Disconnect', run: () => this.remove(server), danger: true });
        }
        if (this.admin) {
            const divider = items.length > 0;
            if (server.kind === 'built-in') {
                items.push({ label: 'Hide from everyone', run: () => this.setHidden(server, true), divider });
            } else if (server.kind === 'added') {
                items.push({ label: 'Edit', run: () => this.openEdit(server), divider });
                items.push({ label: 'Remove for everyone', run: () => this.deleteServer(server), danger: true });
            } else if (server.kind === 'program') {
                items.push({ label: 'Set up in Modules > MCP', disabled: true, divider });
            }
        }
        return items;
    },

    _toggle(name, what) {
        this.open = { ...this.open, [name]: this.open[name] === what ? null : what };
    },

    openKey(server) {
        this.open = { ...this.open, [server.name]: 'key' };
    },

    close(name) {
        this.open = { ...this.open, [name]: null };
        this.keys = { ...this.keys, [name]: '' };
    },

    // -- loading and each user's own account --
    async load() {
        this.loading = !this.loaded;
        this.error = null;
        this.notice = null;
        // only an admin's page asks (with login off, everyone counts as one); the route checks again
        const html = document.documentElement;
        const mayAdmin = html.getAttribute('data-login-enabled') !== 'true'
            || html.getAttribute('data-user-role') === 'admin';
        const admin = mayAdmin ? simpleApiFetch('/api/ext/mcp/admin').then(view => view, () => null)
            : Promise.resolve(null);
        try {
            this._apply(await simpleApiFetch('/api/ext/mcp/servers'));
            this.loaded = true;
        } catch (err) {
            this.error = this._errorText(err);
        }
        const adminView = await admin;
        this.admin = !!adminView;
        this._applyAdmin(adminView || {});
        this.loading = false;
    },

    async _post(name, state, route, body) {
        if (this.busy[name]) return null;
        this._setBusy(name, state);
        this.error = null;
        this.notice = null;
        try {
            const view = await simpleApiPost(`/api/ext/mcp/${route}`, body);
            this._apply(view);
            return view || {};
        } catch (err) {
            const server = this.servers.find(s => s.name === name);
            this.error = `${server ? this.label(server) : name}: ${this._errorText(err)}`;
            return null;
        } finally {
            this._setBusy(name, null);
        }
    },

    async saveKey(name) {
        const key = (this.keys[name] || '').trim();
        if (!key) return;
        if (await this._post(name, 'saving', 'key', { server: name, key })) {
            this.close(name);
            const server = this.servers.find(s => s.name === name);
            this.notice = `${server ? this.label(server) : name}: connected.`;
        }
    },

    async test(server) {
        if (await this._post(server.name, 'testing', 'test', { server: server.name })) {
            const now = this.servers.find(s => s.name === server.name);
            if (now && !now.error) this.notice = `${this.label(server)}: the connection works.`;
        }
    },

    async remove(server) {
        const label = this.label(server);
        if (!confirm(`Disconnect ${label}? The assistant can't use ${label} for you until you connect it again.`)) {
            return;
        }
        if (await this._post(server.name, 'removing', 'remove', { server: server.name })) {
            this.close(server.name);
            this.notice = `${label}: disconnected.`;
        }
    },

    // -- admins: the instance's servers --
    _emptyForm(mode) {
        return {
            mode, name: null, original: {}, url: '', label: '', description: '', auth: 'signin',
            transport: 'http', key_header: MCP_DEFAULT_KEY_HEADER, key_help: '', key_url: '',
            checked: false, busy: null, found: null, error: null,
        };
    },

    openAdd() {
        this.form = this._emptyForm('add');
    },

    openEdit(server) {
        const saved = this.added[server.name];
        if (!saved) return;
        this.form = {
            ...this._emptyForm('edit'),
            ...Object.fromEntries(Object.entries(saved).filter(([, value]) => value !== null)),
            name: server.name, original: { ...saved }, checked: true,
        };
        this.form.key_header = saved.key_header || MCP_DEFAULT_KEY_HEADER;
    },

    cancelForm() {
        this.form = null;
    },

    urlChanged() {
        if (!this.form) return;
        this.form.found = null;
        this.form.error = null;
        if (this.form.mode === 'add') this.form.checked = false;
    },

    moved() {
        return !!(this.form && this.form.mode === 'edit' && this.form.url.trim() !== (this.form.original.url || ''));
    },

    submitLabel() {
        if (!this.form) return '';
        if (this.form.mode === 'edit') return 'Save';
        return this.form.auth === 'signin' ? 'Add and sign in' : 'Add';
    },

    async probe() {
        const form = this.form;
        if (!form || form.busy || !form.url.trim()) return;
        form.busy = 'checking';
        form.error = null;
        form.found = null;
        try {
            const found = await simpleApiPost('/api/ext/mcp/probe', { url: form.url.trim() });
            form.transport = found.transport || 'http';
            form.auth = found.auth || 'key';
            if (!form.label.trim()) form.label = found.label || '';
            form.found = found.auth === 'none'
                ? `It works without signing in${found.tools != null ? ` · ${found.tools} tool${found.tools === 1 ? '' : 's'}` : ''}.`
                : found.auth === 'signin'
                    ? 'People sign in with their own account on it.'
                    : 'It needs a key: each person adds their own.';
            form.checked = true;
        } catch (err) {
            form.error = this._errorText(err);
        } finally {
            form.busy = null;
        }
    },

    async submitForm() {
        const form = this.form;
        if (!form || form.busy || !form.checked) return;
        const body = {
            url: form.url.trim(), label: form.label.trim(), description: form.description.trim(),
            auth: form.auth, transport: form.transport, key_header: form.key_header.trim(),
            key_help: form.key_help.trim(), key_url: form.key_url.trim(),
        };
        if (form.mode === 'edit') body.server = form.name;
        // adding one people sign in to signs the admin in straight away: open the popup now,
        // inside the click, or the browser blocks it
        const popup = form.mode === 'add' && form.auth === 'signin' ? this._popup('new') : undefined;
        form.busy = 'saving';
        form.error = null;
        try {
            const view = await simpleApiPost(`/api/ext/mcp/${form.mode === 'edit' ? 'edit' : 'add'}`, body);
            this._apply(view);
            this.form = null;
            this.error = null;
            const server = this.servers.find(s => s.name === (view.added || form.name));
            const label = server ? this.label(server) : body.label;
            this.notice = view.added ? `${label}: added for everyone.` : `${label}: saved.`;
            if (view.added && server && form.auth === 'signin') {
                await this.signIn(server, popup);
            } else if (view.added && server && form.auth === 'key') {
                if (popup) popup.close();
                this.openKey(server);
            }
        } catch (err) {
            if (popup) popup.close();
            form.error = this._errorText(err);
        } finally {
            form.busy = null;
        }
    },

    async setHidden(service, hidden) {
        const label = this.label(service);
        if (hidden && !confirm(`Hide ${label} from everyone? The assistant stops offering it. Anyone who connected `
            + `it stays connected, and it comes back as it was if you show it again.`)) {
            return;
        }
        if (await this._post(service.name, 'changing', 'hide', { server: service.name, hidden })) {
            this.notice = hidden ? `${label}: hidden from everyone.` : `${label}: shown to everyone.`;
        }
    },

    async deleteServer(server) {
        const label = this.label(server);
        if (!confirm(`Remove ${label} for everyone? Everyone who connected it is disconnected, and their `
            + `sign-ins and keys for it are deleted.`)) {
            return;
        }
        if (await this._post(server.name, 'changing', 'delete', { server: server.name })) {
            if (this.form && this.form.name === server.name) this.form = null;
            this.notice = `${label}: removed.`;
        }
    },

    // -- browser sign-in --
    _listen() {
        if (this._listening) return;
        this._listening = true;
        const onResult = async (data) => {
            if (!data || data.type !== 'mcp-signin') return;
            this.busy = {};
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
            new BroadcastChannel('ol-mcp').onmessage = (event) => onResult(event.data);
        } catch (e) { /* old browsers: postMessage below, or the focus reload */ }
        window.addEventListener('message', (event) => {
            if (event.origin === window.location.origin) onResult(event.data);
        });
        // a popup closed without reporting back: stop waiting once the user is back here
        window.addEventListener('focus', () => {
            if (!Object.values(this.busy).includes('signing-in')) return;
            setTimeout(() => {
                if (!Object.values(this.busy).includes('signing-in')) return;
                this.busy = {};
                this.load();
            }, 1500);
        });
    },

    // a popup for the sign-in, or null for a tab: an installed app (PWA) signs in in its own
    // window, since a popup there opens a separate browser that doesn't have this login
    _popup(name) {
        const standalone = window.matchMedia('(display-mode: standalone)').matches || navigator.standalone;
        return standalone ? null : window.open('', `ol-mcp-${name}-signin`, 'popup,width=520,height=700');
    },

    async signIn(server, popup) {
        const name = server.name;
        if (this.busy[name] === 'signing-in') return;
        this._listen();
        this.error = null;
        // open the popup straight away, inside the click, or the browser blocks it
        if (popup === undefined) popup = this._popup(name);
        this._setBusy(name, 'signing-in');
        try {
            const { url } = await simpleApiPost('/api/ext/mcp/signin', {
                server: name,
                origin: window.location.origin,
                mode: popup ? 'popup' : 'tab',
            });
            if (popup) {
                popup.location.href = url;
            } else {
                window.location.href = url;
            }
        } catch (err) {
            if (popup) popup.close();
            this._setBusy(name, null);
            this.notice = null;
            this.error = `${this.label(server)}: ${this._errorText(err)}`;
        }
    },
};

document.addEventListener('alpine:init', () => {
    Alpine.store('mcpConnections', MCP_CONNECTIONS_STORE);
});
