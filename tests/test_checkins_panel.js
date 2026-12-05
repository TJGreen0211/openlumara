// standalone: node tests/test_checkins_panel.js
// planned merged Check-ins panel: scheduler.js lists jobs and the Check-ins chats they
// report to, so unread results and old/orphan chats can be opened from the Jobs tab.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const sourcePath = path.join(__dirname, '..', 'modules', 'scheduler', 'webui',
    'assets', 'js', 'scheduler.js');

function makeJobs() {
    return [
        { id: 'j1', title: 'Standup', text: 'Standup', chat_id: 'chat-j1', repeats: true, kind: 'reminder' },
        { id: 'j2', title: 'Water', text: 'Water', chat_id: 'chat-j2', repeats: true,
            kind: 'reminder', paused: true },
    ];
}

function makeChats() {
    return [
        { id: 'chat-welcome', category: 'Check-ins', title: 'Welcome to Check-ins',
            metadata: { checkins_welcome: true, unread: true } },
        { id: 'chat-j1', category: 'Check-ins', title: 'Standup',
            metadata: { scheduled_job: 'j1', unread: true } },
        { id: 'chat-j2', category: 'Check-ins', title: 'Water',
            metadata: { scheduled_job: 'j2', unread: false } },
        { id: 'chat-orphan', category: 'Check-ins', title: 'Old job',
            metadata: { scheduled_job: 'deleted-job', unread: false } },
        { id: 'chat-plain', category: 'Check-ins', title: 'Old check-in', metadata: {} },
    ];
}

function paramsOf(url) {
    return new URLSearchParams(String(url).split('?')[1] || '');
}

function isCheckinsChatsUrl(url) {
    if (!String(url).startsWith('/api/chats?')) return false;
    const params = paramsOf(url);
    return params.get('category') === 'Check-ins'
        && params.get('offset') === '0'
        && params.get('limit') === '50';
}

function idsOf(value) {
    if (!Array.isArray(value)) return null;
    return value.map(item => (typeof item === 'string' ? item : item && item.id));
}

function makeEnv(options = {}) {
    let source;
    try {
        source = fs.readFileSync(sourcePath, 'utf8');
    } catch (e) {
        throw new Error(`cannot load ${path.relative(process.cwd(), sourcePath)}: ${e.message}`);
    }

    const jobs = makeJobs();
    const chats = makeChats();
    const fetched = [];
    const calls = [];
    const listeners = {};
    const values = new Map();
    const stores = {};

    function dataFor(url) {
        if (url === '/api/ext/scheduler/list') return jobs;
        if (url === '/api/schedule') {
            return { jobs, welcome: { available: true, enabled: true, chat_id: 'chat-welcome' } };
        }
        if (isCheckinsChatsUrl(url)) return { messages: chats, has_more: false };
        return {};
    }

    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, setImmediate,
        JSON, Math, Date, Map, Set, Object, Array, Number, String, Proxy, Reflect, Symbol,
        URL, URLSearchParams,
        document: {
            addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
            getElementById: () => null,
            querySelector: () => null,
            documentElement: { getAttribute: () => '' },
        },
        window: {
            addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
            confirm: () => true,
            innerWidth: 1280,
            innerHeight: 800,
        },
        localStorage: {
            getItem: key => (values.has(key) ? values.get(key) : null),
            setItem: (key, value) => { values.set(key, String(value)); },
            removeItem: key => { values.delete(key); },
        },
        simpleApiFetch: async (url) => {
            fetched.push(url);
            calls.push({ at: calls.length, kind: 'fetch', url });
            return dataFor(url);
        },
        fetch: async (url) => {
            fetched.push(url);
            calls.push({ at: calls.length, kind: 'fetch', url });
            return { ok: true, status: 200, json: async () => ({ success: true, data: dataFor(url) }) };
        },
        simpleApiPost: async (url, body) => {
            calls.push({ at: calls.length, kind: 'post', url, body });
            if (options.throwingPostUrl === url) {
                throw new Error(options.postErrorMessage || `post failed for ${url}`);
            }
            return {};
        },
    };

    context.Alpine = {
        store(name, value) {
            if (arguments.length === 2) stores[name] = value;
            return stores[name];
        },
        reactive: value => value,
        nextTick: async () => {},
    };

    stores.schedule = {
        jobs,
        welcome: { available: true, enabled: true, chat_id: 'chat-welcome' },
        openChat: async (job) => {
            calls.push({ at: calls.length, kind: 'schedule.openChat', job });
        },
        jobForChat: chat => jobs.find(job => job.id === chat.metadata?.scheduled_job) || null,
    };
    stores.ui = {
        isMobile: false,
        closeSidebar() {},
        openModal() {},
        closeModal() {},
    };

    vm.runInNewContext(
        `${source}\nthis.__PANEL = typeof SCHEDULER_PANEL !== "undefined" ? SCHEDULER_PANEL : undefined;`,
        context);

    const fire = type => (listeners[type] || []).forEach(fn => fn());
    fire('alpine:init');

    return {
        panel: context.__PANEL || stores.schedulerPanel,
        stores, jobs, chats, fetched, calls, listeners,
    };
}

function readCss(relativePath) {
    try {
        return fs.readFileSync(path.join(__dirname, '..', relativePath), 'utf8');
    } catch (e) {
        throw new Error(`cannot load ${relativePath}: ${e.message}`);
    }
}

function assertTouchActionStyles(relativePath, actionClass) {
    const css = readCss(relativePath);
    const touchMedia = css.match(
        /@media[^{]*(?:hover\s*:\s*none|pointer\s*:\s*coarse|any-pointer\s*:\s*coarse)[^{]*\{([\s\S]*?)\n\}/i);
    assert.ok(touchMedia,
        `${relativePath} should include an @media (hover: none) or coarse-pointer touch fallback`);
    assert.match(touchMedia[1],
        new RegExp(`${actionClass}[\\s\\S]*?(?:opacity\\s*:\\s*1|visibility\\s*:\\s*visible|display\\s*:\\s*(?:flex|inline-flex|grid|block))`, 'i'),
        `${relativePath} touch fallback should reveal ${actionClass}`);
    assert.match(css, /:focus-within|:focus-visible/i,
        `${relativePath} should include a :focus-within or :focus-visible fallback for hover actions`);
}

const tests = [];
function test(name, fn) { tests.push({ name, fn }); }

test('registers schedulerPanel store on alpine:init', () => {
    const { panel, stores, listeners } = makeEnv();
    assert.ok((listeners['alpine:init'] || []).length > 0,
        'scheduler.js should register a listener for alpine:init');
    assert.ok(panel, 'SCHEDULER_PANEL should be defined');
    assert.equal(stores.schedulerPanel, panel,
        'alpine:init should register SCHEDULER_PANEL as schedulerPanel');
});

test('load() fetches jobs and the Check-ins chat list', async () => {
    const { panel, fetched } = makeEnv();
    await panel.load();

    assert.ok(fetched.includes('/api/ext/scheduler/list'),
        `load() should fetch /api/ext/scheduler/list; got ${JSON.stringify(fetched)}`);
    assert.ok(fetched.some(isCheckinsChatsUrl),
        `load() should fetch /api/chats with offset=0, limit=50 and category=Check-ins; got ${JSON.stringify(fetched)}`);
    assert.equal(panel.jobs.length, 2, 'load() should keep the job list');
});

test('unread(job) tracks unread Check-ins chats', async () => {
    const { panel, jobs } = makeEnv();
    await panel.load();
    assert.equal(typeof panel.unread, 'function', 'SCHEDULER_PANEL.unread should be a function');

    assert.equal(panel.unread(jobs[0]), true,
        'a job whose Check-ins chat has metadata.unread should be unread');
    assert.equal(panel.unread(jobs[1]), false,
        'a job whose Check-ins chat has no unread flag should not be unread');
    assert.equal(panel.unread({ id: 'j3', chat_id: 'missing' }), false,
        'a job without a matching Check-ins chat should not be unread');
});

test('earlier lists welcome and orphan chats but not active job chats', async () => {
    const { panel } = makeEnv();
    await panel.load();
    const earlier = typeof panel.earlier === 'function' ? panel.earlier() : panel.earlier;
    const ids = idsOf(earlier);

    assert.ok(ids, `SCHEDULER_PANEL.earlier should be an array of chats; got ${String(earlier)}`);
    assert.deepEqual([...ids].sort(), ['chat-orphan', 'chat-plain', 'chat-welcome'],
        'earlier should hold the welcome chat and chats without an active job');
    assert.ok(!ids.includes('chat-j1') && !ids.includes('chat-j2'),
        'earlier should exclude chats already represented by active jobs');
});

test('openChat(job) delegates to the schedule store and refreshes the panel', async () => {
    const { panel, calls } = makeEnv();
    const job = makeJobs()[0];
    await panel.openChat(job);

    const delegation = calls.find(call => call.kind === 'schedule.openChat');
    assert.ok(delegation, 'openChat(job) should call Alpine.store("schedule").openChat(job)');
    assert.equal(delegation.job, job, 'openChat should pass the same job to the schedule store');

    const refresh = calls.find(call => call.kind === 'fetch' && call.at > delegation.at
        && (call.url === '/api/ext/scheduler/list' || isCheckinsChatsUrl(call.url)));
    assert.ok(refresh,
        `openChat(job) should refresh panel state afterwards; calls: ${JSON.stringify(calls.map(c => c.kind))}`);
});

test('_act() preserves action errors after the panel refresh', async () => {
    const message = 'delete service unavailable';
    const { panel, jobs, calls } = makeEnv({
        throwingPostUrl: '/api/ext/scheduler/delete',
        postErrorMessage: message,
    });
    await panel.remove(jobs[0]);

    assert.ok(calls.some(call => call.kind === 'post' && call.url === '/api/ext/scheduler/delete'),
        'remove(job) should post the delete action');
    assert.ok(calls.some(call => call.kind === 'fetch' && isCheckinsChatsUrl(call.url)),
        'remove(job) should refresh the Check-ins panel state');
    assert.ok((panel.error || '').includes(message),
        `_act() should preserve the action error through load(); got ${JSON.stringify(panel.error)}`);
});

test('scheduler.css reveals job actions on touch devices and focus fallback', () => {
    assertTouchActionStyles(path.join('modules', 'scheduler', 'webui', 'assets', 'css', 'scheduler.css'),
        'sched-actions');
});

test('calendar.css reveals event actions on touch devices and focus fallback', () => {
    assertTouchActionStyles(path.join('modules', 'calendar', 'webui', 'assets', 'css', 'calendar.css'),
        'cal-actions');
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
