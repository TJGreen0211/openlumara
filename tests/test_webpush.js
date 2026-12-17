// fork: Web Push in the browser. The webpush module's store follows the Check-ins
// notifications switch (subscribe, keep, remove; a subscription made for another account or
// with an old server key is replaced), and core's sw.js shows a push (title and status only,
// tagged, not over a focused tab except in Apple's browsers) and opens its chat on a click.
// node tests\test_webpush.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const storeSource = fs.readFileSync('modules/webpush/webui/assets/js/webpush.js', 'utf8');
const swSource = fs.readFileSync('channels/webui/sw.js', 'utf8');

let failures = 0;
async function test(name, fn) {
    try {
        await fn();
        console.log(`ok - ${name}`);
    } catch (err) {
        failures++;
        console.log(`not ok - ${name}`);
        console.log(err);
    }
}

const SERVER_KEY = Buffer.from([4, ...Array(64).fill(7)]).toString('base64url');
// objects made inside the vm have its prototypes: compare plain copies
const plain = (value) => JSON.parse(JSON.stringify(value));
const OLD_KEY = Buffer.from([4, ...Array(64).fill(9)]).toString('base64url');

function storeEnv(options = {}) {
    const posts = [];
    const fetched = [];
    const stored = new Map(Object.entries(options.stored || {}));
    let current = options.subscription === undefined ? null : options.subscription;
    const made = [];
    const makeSub = (endpoint, key) => ({
        endpoint,
        options: { applicationServerKey: key ? Uint8Array.from(Buffer.from(key, 'base64url')).buffer : null },
        unsubscribed: false,
        async unsubscribe() { this.unsubscribed = true; current = null; return true; },
        toJSON() { return { endpoint, keys: { p256dh: 'p', auth: 'a' } }; },
    });
    if (options.subscription) current = makeSub(options.subscription.endpoint, options.subscription.key);
    const first = current;
    const registration = {
        pushManager: {
            async getSubscription() { return current; },
            async subscribe(opts) {
                made.push(opts);
                current = makeSub(`https://fcm.googleapis.com/fcm/send/new${made.length}`, SERVER_KEY);
                return current;
            },
        },
    };
    const context = {
        console: { log() {}, warn() {}, error() {} },
        atob: s => Buffer.from(s, 'base64').toString('binary'),
        Uint8Array, Promise, encodeURIComponent, String,
        navigator: { serviceWorker: { async getRegistration() { return registration; } } },
        window: { PushManager: function () {}, Notification: function () {}, location: { origin: 'https://ol.example' } },
        document: {
            addEventListener() {},
            documentElement: { getAttribute: name => (name === 'data-user-username' ? (options.user || 'alice') : '') },
        },
        localStorage: {
            getItem: k => (stored.has(k) ? stored.get(k) : null),
            setItem: (k, v) => stored.set(k, String(v)),
            removeItem: k => stored.delete(k),
        },
        simpleApiFetch: async (url) => {
            fetched.push(url);
            return { public_key: SERVER_KEY, subscribed: !!options.serverHasIt, devices: 1 };
        },
        simpleApiPost: async (url, body) => { posts.push({ url, body }); return {}; },
        Alpine: { effect() {}, store() { return null; } },
    };
    vm.runInNewContext(`${storeSource}\nthis.S = WEBPUSH_STORE;`, context);
    return { store: context.S, posts, fetched, stored, made, first, current: () => current };
}

(async () => {
await test('turned on: this browser subscribes with the server key and is saved for the user', async () => {
    const env = storeEnv();
    await env.store._sync(true);
    assert.equal(env.made.length, 1);
    assert.equal(env.made[0].userVisibleOnly, true);
    assert.deepEqual([...env.made[0].applicationServerKey], [...Buffer.from(SERVER_KEY, 'base64url')]);
    assert.deepEqual(plain(env.posts), [{ url: '/api/ext/webpush/subscribe',
        body: { subscription: env.current().toJSON(), origin: 'https://ol.example' } }]);
    assert.equal(env.stored.get('webpush_owner'), 'alice');
    assert.equal(env.store.subscribed, true);
});

await test('a subscription the server already has is left alone', async () => {
    const env = storeEnv({ subscription: { endpoint: 'https://fcm.googleapis.com/fcm/send/e1', key: SERVER_KEY },
        serverHasIt: true, stored: { webpush_owner: 'alice' } });
    await env.store._sync(true);
    assert.equal(env.made.length, 0);
    assert.equal(env.posts.length, 0);
    assert.equal(env.fetched[0], '/api/ext/webpush/status?endpoint=https%3A%2F%2Ffcm.googleapis.com%2Ffcm%2Fsend%2Fe1');
    assert.equal(env.store.subscribed, true);
});

await test('one the server lost is saved again', async () => {
    const env = storeEnv({ subscription: { endpoint: 'https://fcm.googleapis.com/fcm/send/e1', key: SERVER_KEY },
        serverHasIt: false, stored: { webpush_owner: 'alice' } });
    await env.store._sync(true);
    assert.equal(env.made.length, 0);
    assert.equal(env.posts[0].url, '/api/ext/webpush/subscribe');
});

await test('turned off: removed on the server and in the browser', async () => {
    const env = storeEnv({ subscription: { endpoint: 'https://fcm.googleapis.com/fcm/send/e1', key: SERVER_KEY },
        stored: { webpush_owner: 'alice' } });
    await env.store._sync(false);
    assert.deepEqual(plain(env.posts), [{ url: '/api/ext/webpush/remove', body: { endpoint: 'https://fcm.googleapis.com/fcm/send/e1' } }]);
    assert.equal(env.first.unsubscribed, true);
    assert.equal(env.stored.has('webpush_owner'), false);
    assert.equal(env.store.subscribed, false);
});

await test("another account's subscription on this browser is replaced", async () => {
    const env = storeEnv({ user: 'bob', subscription: { endpoint: 'https://fcm.googleapis.com/fcm/send/alice', key: SERVER_KEY },
        serverHasIt: true, stored: { webpush_owner: 'alice' } });
    await env.store._sync(true);
    assert.equal(env.first.unsubscribed, true);
    assert.equal(env.made.length, 1);
    assert.equal(env.posts[0].url, '/api/ext/webpush/subscribe');
    assert.notEqual(env.posts[0].body.subscription.endpoint, 'https://fcm.googleapis.com/fcm/send/alice');
    assert.equal(env.stored.get('webpush_owner'), 'bob');
    // and turned off, bob's browser keeps nothing of alice's
    const off = storeEnv({ user: 'bob', subscription: { endpoint: 'https://fcm.googleapis.com/fcm/send/alice', key: SERVER_KEY },
        stored: { webpush_owner: 'alice' } });
    await off.store._sync(false);
    assert.equal(off.first.unsubscribed, true);
    assert.equal(off.posts.length, 0, "bob can't remove alice's server entry, and doesn't try");
});

await test('a subscription made with an old server key is replaced', async () => {
    const env = storeEnv({ subscription: { endpoint: 'https://fcm.googleapis.com/fcm/send/old', key: OLD_KEY },
        serverHasIt: true, stored: { webpush_owner: 'alice' } });
    await env.store._sync(true);
    assert.equal(env.first.unsubscribed, true);
    assert.equal(env.made.length, 1);
});

await test('syncs run one at a time, the latest wish last', async () => {
    const env = storeEnv();
    const calls = [];
    env.store._sync = async (wanted) => { calls.push(wanted); await new Promise(r => setTimeout(r, 5)); };
    const first = env.store.sync(true);
    env.store.sync(false);
    env.store.sync(true);
    await first;
    assert.deepEqual(calls, [true, true]);
});

await test('the switch is followed without the sync feeding back into it', async () => {
    // a real reactive effect re-runs when anything it read changes. here: the effect may
    // read only the notifications store, and must start the sync outside itself
    const env = storeEnv();
    const reads = [];
    let effect;
    const notify = new Proxy({ enabled: true, permission: 'granted' }, {
        get(target, key) { reads.push(key); return target[key]; },
    });
    const synced = [];
    const context = {
        console: { log() {}, warn() {}, error() {} }, setTimeout, Uint8Array, Promise, String, atob,
        navigator: { serviceWorker: {} },
        window: { PushManager: function () {}, Notification: function () {} },
        document: { addEventListener() {} },
        Alpine: { effect(fn) { effect = fn; }, store: () => notify },
    };
    vm.runInNewContext(`${storeSource}\nthis.S = WEBPUSH_STORE;`, context);
    const store = context.S;
    store.sync = (wanted) => { synced.push(wanted); };
    const tracked = new Proxy(store, { get(target, key) { reads.push(`store.${String(key)}`); return target[key]; } });
    store.init.call(tracked);
    reads.length = 0;
    effect();
    assert.deepEqual([...new Set(reads)].sort(), ['enabled', 'permission']);
    assert.deepEqual(synced, [], 'the sync starts outside the effect');
    await new Promise(r => setTimeout(r, 5));
    assert.deepEqual(synced, [true]);
    assert.equal(Object.keys(env.store).some(key => key.startsWith('_running')), false);
});

function swEnv(options = {}) {
    const listeners = {};
    const shown = [];
    const opened = [];
    const messages = [];
    const windows = (options.windows || []).map(w => ({
        ...w, async focus() { this.focused = true; }, postMessage(m) { messages.push(m); },
    }));
    const self = {
        location: { origin: 'https://ol.example' },
        navigator: { userAgent: options.agent || 'Mozilla/5.0 (Linux; Android 14) Chrome/130' },
        addEventListener(type, fn) { listeners[type] = fn; },
        skipWaiting() {},
        registration: { async showNotification(title, opts) { shown.push({ title, ...opts }); } },
        clients: {
            async matchAll() { return windows; },
            async openWindow(url) { opened.push(url); },
            claim: async () => {},
        },
    };
    const context = { self, console: { log() {}, error() {} }, URL, caches: {}, fetch: async () => ({}), Promise, String };
    vm.runInNewContext(swSource.replace('{{FILE_LIST}}', "'/x'").replace(/{{VERSION}}/g, 'v'), context);
    const fire = async (type, event) => {
        let waited;
        listeners[type]({ ...event, waitUntil(p) { waited = p; } });
        await waited;
    };
    return { fire, shown, opened, messages, windows };
}

const pushEvent = (payload) => ({ data: { json: () => payload } });

await test('a push shows the title and status, tagged with its run', async () => {
    const env = swEnv();
    await env.fire('push', pushEvent({ title: 'Inbox check', body: 'New result', tag: 'r1', chat_id: 'c1' }));
    assert.equal(env.shown.length, 1);
    assert.deepEqual(plain({ title: env.shown[0].title, body: env.shown[0].body, tag: env.shown[0].tag, data: env.shown[0].data }),
        { title: 'Inbox check', body: 'New result', tag: 'r1', data: { chat_id: 'c1' } });
});

await test('a focused tab shows its own toast instead, except in Apple browsers', async () => {
    const focused = [{ url: 'https://ol.example/', focused: true, visibilityState: 'visible' }];
    const chrome = swEnv({ windows: focused });
    await chrome.fire('push', pushEvent({ title: 'T', body: 'B' }));
    assert.equal(chrome.shown.length, 0);
    const safari = swEnv({ windows: focused,
        agent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1' });
    await safari.fire('push', pushEvent({ title: 'T', body: 'B' }));
    assert.equal(safari.shown.length, 1);
    // an unreadable payload still shows something
    const broken = swEnv();
    await broken.fire('push', { data: { json() { throw new Error('bad'); } } });
    assert.equal(broken.shown[0].title, 'OpenLumara');
});

await test("a click opens the chat in an open tab, or in a new one", async () => {
    const open = swEnv({ windows: [{ url: 'https://ol.example/', focused: false }] });
    let closed = false;
    await open.fire('notificationclick', { notification: { data: { chat_id: 'c1' }, close() { closed = true; } } });
    assert.equal(closed, true);
    assert.equal(open.windows[0].focused, true);
    assert.deepEqual(plain(open.messages), [{ type: 'notification-click', chat_id: 'c1' }]);
    const none = swEnv();
    await none.fire('notificationclick', { notification: { data: { chat_id: 'c 1' }, close() {} } });
    assert.deepEqual(none.opened, ['https://ol.example/?open_chat=c+1']);
    const other = swEnv({ windows: [{ url: 'https://elsewhere.example/', focused: false }] });
    await other.fire('notificationclick', { notification: { data: {}, close() {} } });
    assert.deepEqual(other.opened, ['https://ol.example/']);
});

if (failures) {
    console.log(`${failures} failed`);
    process.exit(1);
}
console.log('web push: ok');
})().catch(e => { console.error(e); process.exit(1); });
