// standalone: node tests/test_startup_requests.js
// Startup used to fetch system data, logs and the asset version twice (once in
// init.js and again on the websocket's `ready` event), and overlapping callers
// could each start their own request. These are deliberately cheap checks on
// the store functions rather than a full browser boot.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCES = [
    'channels/webui/assets/js/stores/system.js',
    'channels/webui/assets/js/stores/update.js',
    'channels/webui/assets/js/services/websockets.js',
].map(rel => fs.readFileSync(path.join(__dirname, '..', rel), 'utf8'));

function makeEnv({ dataGate = null } = {}) {
    const fetched = [];
    const stores = {};
    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, setInterval, clearInterval,
        Promise, JSON, Math, Date, Map, Set, Object, Array, Number, String, Boolean, RegExp,
        document: {
            documentElement: { dataset: { assetVersion: 'v1' }, getAttribute: () => null },
            addEventListener() {}, visibilityState: 'visible',
        },
        window: {
            location: { protocol: 'http:', pathname: '/', host: 'localhost' },
            addEventListener() {}, socket: { readyState: 1, send() {} },
        },
        WebSocket: { OPEN: 1, CONNECTING: 0, CLOSING: 2, CLOSED: 3 },
        navigator: {}, CLIENT_ID: 'client-test',
        AudioManager: { play() {}, playProcessingSound() {}, stopProcessingSound() {} },
        alert() {}, requestAnimationFrame: cb => setTimeout(cb, 0),
        forceWsReconnect() {}, simpleSocketSend: async () => true,
        simpleApiFetch: async (url) => {
            fetched.push(url);
            if (url === '/api/system/logs') { return []; }
            if (url === '/api/system/data') {
                if (dataGate) { await dataGate; }
                return {
                    voice_enabled: true, voice_output: 'button', voice_auto_stop: 3,
                    tts_available: true, voice_preview_style: 'strip',
                    stt_available: true, stt_diarize_meetings: true,
                };
            }
            if (url === '/api/system/version') { return { version: 'v1' }; }
            return null;
        },
        simpleApiPost: async () => ({}),
    };
    context.Alpine = {
        store: name => stores[name],
        raw: value => value, reactive: value => value,
        nextTick: async () => {}, effect() {},
    };

    vm.runInNewContext(
        SOURCES.join('\n') +
        '\nthis.SYSTEM_STORE = SYSTEM_STORE; this.UPDATE_STORE = UPDATE_STORE;' +
        'this.handleWebSocketMessage = handleWebSocketMessage;',
        context
    );
    stores.system = context.SYSTEM_STORE;
    stores.update = context.UPDATE_STORE;
    stores.runs = { activeRunIds: () => [], get: () => null, currentReconcileToken: () => 0 };
    stores.chat = { selectedChat: null };
    stores.ui = {};
    stores.settings = { settings: {} };

    const count = url => fetched.filter(item => item === url).length;
    return { fetched, count, stores, context, system: stores.system, update: stores.update,
        ready: () => context.handleWebSocketMessage({ type: 'ready' }) };
}

async function check(name, fn) {
    await fn();
    console.log('ok -', name);
}

(async () => {
    await check('overlapping system loads share one request', async () => {
        const env = makeEnv();
        await Promise.all([env.system.loadData(), env.system.loadData()]);
        assert.equal(env.count('/api/system/logs'), 1);
        assert.equal(env.count('/api/system/data'), 1);
        assert.equal(env.stores.settings.settings.api.voice_enabled, true,
            'chat UI flags must be available before Settings opens');
        // the instance's voice setup stays in system data: a regular user's settings
        // load has no channels/modules, so seeding it there was lost when Settings opened
        assert.equal(env.stores.settings.settings.channels, undefined);
        assert.equal(env.stores.settings.settings.modules, undefined);
        assert.equal(env.system.data.stt_available, true);
        assert.equal(env.system.data.stt_diarize_meetings, true);
    });

    await check('the first ready does not refetch startup data; a reconnect does', async () => {
        const env = makeEnv();
        // init() checks the version before the socket connects
        await env.update.check();
        await env.system.loadData();
        await env.ready();
        assert.equal(env.count('/api/system/data'), 1);
        assert.equal(env.count('/api/system/version'), 1);

        env.update._lastCheckAt = 0; // simulate a reconnect after the dedupe window
        await env.ready();
        assert.equal(env.count('/api/system/data'), 2);
        assert.equal(env.count('/api/system/version'), 2);
    });

    await check('startup version checks share one request', async () => {
        const env = makeEnv();
        await Promise.all([env.update.check(), env.update.check()]);
        await env.update.check();
        assert.equal(env.count('/api/system/version'), 1);
    });

    await check('a ready during startup still leaves the next reconnect as a refresh', async () => {
        let release;
        const gate = new Promise(resolve => { release = resolve; });
        const env = makeEnv({ dataGate: gate });
        await env.update.check();
        const load = env.system.loadData();
        const ready = env.ready(); // arrives while the startup request is in flight
        release();
        await Promise.all([load, ready]);
        assert.equal(env.count('/api/system/data'), 1);
        assert.equal(env.count('/api/system/version'), 1);

        env.update._lastCheckAt = 0; // simulate a reconnect after the dedupe window
        await env.ready();
        assert.equal(env.count('/api/system/data'), 2);
        assert.equal(env.count('/api/system/version'), 2);
    });

    await check('a failed version check does not hold off the next one', async () => {
        const env = makeEnv();
        const fetchVersion = env.context.simpleApiFetch;
        env.context.simpleApiFetch = async (url) => {
            if (url === '/api/system/version') { env.fetched.push(url); throw new Error('restarting'); }
            return fetchVersion(url);
        };
        await env.update.check();
        env.context.simpleApiFetch = fetchVersion;
        await env.update.check(); // the reconnect's `ready`, a moment later
        assert.equal(env.count('/api/system/version'), 2);
        assert.equal(env.update.serverVersion, 'v1');
    });

    await check('page load runs each store init() once', async () => {
        // the real init.js, with a stand-in Alpine that runs a store's init() when it is
        // registered, as Alpine.store() does
        const initSource = fs.readFileSync(path.join(__dirname, '..', 'channels', 'webui',
            'assets', 'js', 'init.js'), 'utf8');
        const runs = {};
        const store = (name, extra = {}) => ({
            ...extra,
            init() { runs[name] = (runs[name] || 0) + 1; return Promise.resolve(); },
        });
        const names = ['SYSTEM', 'UI', 'SETTINGS', 'RUNS', 'THEME', 'AUDIO', 'UPLOAD', 'VOICE',
            'SPEECH', 'ARTIFACT', 'MAIL', 'SCHEDULE', 'COMMANDS', 'UPDATE', 'NOTIFY', 'USERS'];
        const listeners = {};
        const registered = {};
        const context = {
            console: { log() {}, warn() {}, error() {} },
            Promise, setTimeout, Object, Array,
            marked: { setOptions() {} }, hljs: { configure() {} },
            document: { addEventListener(type, fn) { listeners[type] = fn; } },
            window: { addEventListener() {}, innerWidth: 1280, location: { search: '', pathname: '/' } },
            navigator: {},
            URLSearchParams,
            history: { replaceState() {} },
            requestAnimationFrame() {},
            connectWebSocket: async () => {}, reportDetectedTimezone: async () => {},
            registerPlainCopy() {}, autoScroll() {}, copyCode() {}, registerKeyboardShortcuts: async () => {},
            CHAT_STORE: { ...store('CHAT'), activateReactivity() {}, load: async () => {} },
            Alpine: {
                store(name, value) {
                    if (value === undefined) { return registered[name]; }
                    registered[name] = value;
                    if (Object.prototype.hasOwnProperty.call(value, 'init')) { value.init(); }
                    return value;
                },
                directive() {},
            },
        };
        for (const name of names) { context[`${name}_STORE`] = store(name); }
        context.SYSTEM_STORE.loadData = async () => {};
        context.UI_STORE.loadGreetingName = async () => {};
        vm.runInNewContext(initSource, context);
        await listeners['alpine:init']();
        for (const name of ['UI', 'ARTIFACT', 'SCHEDULE', 'UPDATE', 'NOTIFY', 'USERS']) {
            assert.equal(runs[name], 1, `${name}_STORE.init() ran ${runs[name]} times`);
        }
    });
})().catch(err => { console.error(err); process.exitCode = 1; });
