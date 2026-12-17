// standalone: node tests/test_checkins_welcome.js
// The Check-ins welcome chat (channels/webui/assets/js/stores/schedule.js): turning the
// switch off deletes the chat, so it asks first; deleting the chat dismisses it, and the
// store follows at once so its "open" link never opens a chat that's gone.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'assets', 'js', 'stores', 'schedule.js'), 'utf8');

function makeEnv({ confirmAnswer = true, failUrl = null } = {}) {
    const requests = [];
    const events = [];
    const confirms = [];
    let welcome = { available: true, enabled: true, chat_id: 'chat-welcome' };
    const stores = {
        chat: {
            selectedChat: 'chat-other',
            reloadChats: async () => {},
            reloadCurrent: async () => {},
        },
    };
    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, Promise, JSON, Object, Array, Error,
        CustomEvent: class { constructor(type) { this.type = type; } },
        window: {
            confirm: (text) => { confirms.push(text); return confirmAnswer; },
            dispatchEvent: (event) => { events.push(event.type); },
        },
        document: { documentElement: { getAttribute: () => 'csrf' } },
        CHAT_CACHE: { delete() {} },
        fetch: async (url, options = {}) => {
            const body = options.body ? JSON.parse(options.body) : null;
            requests.push({ url, method: options.method || 'GET', body });
            if (failUrl && url === failUrl) {
                return { ok: false, json: async () => ({ success: false, data: 'pausing failed: disk full' }) };
            }
            if (url === '/api/schedule/welcome') {
                if (body && body.enabled === false) {
                    welcome = { ...welcome, enabled: false, chat_id: null };
                } else if (body && Object.keys(body).length === 0) {
                    // the server sees the chat is gone and dismisses it
                    welcome = { ...welcome, enabled: false, chat_id: null };
                }
            }
            return { ok: true, json: async () => ({ success: true, data: { jobs: [], welcome } }) };
        },
    };
    context.Alpine = { store: name => stores[name] };
    vm.runInNewContext(`${source}\nthis.SCHEDULE_STORE = SCHEDULE_STORE;`, context);
    const schedule = context.SCHEDULE_STORE;
    schedule.welcome = { ...welcome };
    return { schedule, requests, events, confirms };
}

const tests = [];
function test(name, fn) { tests.push({ name, fn }); }

test("a strip action's error survives the reload that follows it", async () => {
    const job = { id: 'job1', title: 'Inbox' };
    const { schedule, requests } = makeEnv({ failUrl: '/api/schedule/job1/pause' });
    await schedule.setPaused(job, true);
    assert.ok(requests.some(r => r.url === '/api/schedule'), 'the strip reloads the jobs');
    assert.equal(schedule.error, 'pausing failed: disk full');
});

test('turning the welcome switch off asks before deleting the chat', async () => {
    const { schedule, requests, confirms } = makeEnv({ confirmAnswer: false });
    const changed = await schedule.setWelcome(false);
    assert.equal(confirms.length, 1, 'the switch asks first');
    assert.equal(changed, false, 'the caller puts the checkbox back');
    assert.equal(requests.length, 0, 'a cancelled switch deletes nothing');
    assert.equal(schedule.welcome.chat_id, 'chat-welcome');
});

test('a confirmed switch deletes the chat and refreshes the Check-ins panel', async () => {
    const { schedule, requests, events } = makeEnv();
    const changed = await schedule.setWelcome(false);
    assert.equal(changed, true);
    assert.deepEqual(requests.map(r => r.body), [{ enabled: false }]);
    assert.equal(schedule.welcome.chat_id, null);
    assert.ok(events.includes('schedule-updated'), 'the panel reloads its Earlier list');
});

test('turning it back on does not ask', async () => {
    const { schedule, confirms } = makeEnv();
    schedule.welcome = { available: true, enabled: false, chat_id: null };
    assert.equal(await schedule.setWelcome(true), true);
    assert.equal(confirms.length, 0);
});

test('deleting the welcome chat dismisses it at once', async () => {
    const { schedule, requests } = makeEnv();
    await schedule.chatDeleted('chat-welcome');
    assert.deepEqual(requests.map(r => [r.url, r.body]), [['/api/schedule/welcome', {}]]);
    assert.equal(schedule.welcome.chat_id, null, 'no "open" link to a deleted chat');
    assert.equal(schedule.welcome.enabled, false, 'the switch shows it is off');
});

test('deleting another chat leaves the welcome alone', async () => {
    const { schedule, requests } = makeEnv();
    await schedule.chatDeleted('chat-other');
    assert.equal(requests.length, 0);
    assert.equal(schedule.welcome.chat_id, 'chat-welcome');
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
