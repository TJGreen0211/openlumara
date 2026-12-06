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
                    tts_server_url: 'http://tts.test', voice_preview_style: 'strip',
                    stt_whisper_server_url: 'http://speech.test/v1/audio/transcriptions',
                    stt_diarize_meetings: true,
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
    return { fetched, count, stores, system: stores.system, update: stores.update,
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
        assert.equal(
            env.stores.settings.settings.channels.settings.webui.stt_whisper_server_url,
            'http://speech.test/v1/audio/transcriptions',
            'meetings need the STT URL before Settings opens');
        assert.equal(
            env.stores.settings.settings.modules.settings.meetings.stt_diarize_meetings, true,
            'meeting diarization flag must be available before Settings opens');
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
})().catch(err => { console.error(err); process.exitCode = 1; });
