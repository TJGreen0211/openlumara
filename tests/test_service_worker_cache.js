// standalone: node tests/test_service_worker_cache.js
// channels/webui/sw.js must only cache real copies of files. With login on, an expired
// session turns an /ext-assets/ request into a redirect to the login page, which arrives
// as a 200; cached under a versioned url and served cache-first, it would break the
// module's CSS/JS until the next deploy.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ORIGIN = 'http://127.0.0.1:3000';
const template = fs.readFileSync(path.join(__dirname, '..', 'channels', 'webui', 'sw.js'), 'utf8');
const source = template
    .replace(/\{\{VERSION\}\}/g, 'test')
    .replace('{{FILE_LIST}}', "'/ext-assets/mod/css/a.css?v=1', '/assets/js/b.js?v=1'");

function makeWorker(respond) {
    const listeners = {};
    const put = [];
    const cache = {
        put: async (key) => { put.push(typeof key === 'string' ? key : key.url); },
        match: async () => undefined,
    };
    const context = {
        console: { log() {}, error() {} },
        URL, Promise, Response: { error: () => ({ error: true }) },
        self: {
            location: { origin: ORIGIN },
            addEventListener: (type, fn) => { listeners[type] = fn; },
            skipWaiting() {},
            clients: { claim: async () => {} },
        },
        caches: {
            open: async () => cache,
            match: async () => undefined,
            keys: async () => [],
            delete: async () => true,
        },
        fetch: async (request) => respond(typeof request === 'string' ? request : request.url),
    };
    vm.runInNewContext(source, context);
    return { listeners, put };
}

function reply({ ok = true, redirected = false } = {}) {
    const response = { ok, redirected, status: ok ? 200 : 404 };
    response.clone = () => ({ ...response });
    return response;
}

async function fire(listeners, url) {
    let responded = null;
    listeners.fetch({
        request: { method: 'GET', url },
        respondWith: (promise) => { responded = promise; },
    });
    await responded;
    await new Promise(resolve => setImmediate(resolve));
}

const tests = [];
function test(name, fn) { tests.push({ name, fn }); }

test('a versioned module asset redirected to the login page is not cached', async () => {
    const { listeners, put } = makeWorker(() => reply({ redirected: true }));
    await fire(listeners, `${ORIGIN}/ext-assets/mod/css/a.css?v=1`);
    assert.deepEqual(put, []);
});

test('a versioned module asset is cached when it really arrives', async () => {
    const { listeners, put } = makeWorker(() => reply());
    await fire(listeners, `${ORIGIN}/ext-assets/mod/css/a.css?v=1`);
    assert.deepEqual(put, [`${ORIGIN}/ext-assets/mod/css/a.css?v=1`]);
});

test('an unversioned asset redirected to the login page is not kept offline', async () => {
    const { listeners, put } = makeWorker(() => reply({ redirected: true }));
    await fire(listeners, `${ORIGIN}/assets/css/c.css`);
    assert.deepEqual(put, []);
});

test('install skips files that came back as the login page', async () => {
    const { listeners, put } = makeWorker((url) => reply({ redirected: url.startsWith('/ext-assets/') }));
    let installing = null;
    listeners.install({ waitUntil: (promise) => { installing = promise; } });
    await installing;
    assert.ok(!put.some(url => url.startsWith('/ext-assets/')), `cached: ${JSON.stringify(put)}`);
    assert.ok(put.includes('/assets/js/b.js?v=1'));
});

(async () => {
    let failed = 0;
    for (const { name, fn } of tests) {
        try {
            await fn();
            console.log(`ok - ${name}`);
        } catch (err) {
            failed += 1;
            console.error(`FAIL - ${name}\n  ${err && err.message ? err.message : String(err)}`);
        }
    }
    console.log(`${tests.length - failed}/${tests.length} passed`);
    if (failed) process.exitCode = 1;
})();
