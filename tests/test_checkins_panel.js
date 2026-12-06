// standalone: node tests/test_checkins_panel.js
// planned merged Check-ins panel: scheduler.js lists jobs and the Check-ins chats they
// report to, so unread results and old/orphan chats can be opened from the Check-ins panel.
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
            updated: new Date().toISOString(),
            metadata: { checkins_welcome: true, unread: true } },
        { id: 'chat-j1', category: 'Check-ins', title: 'Standup',
            updated: new Date().toISOString(),
            metadata: { scheduled_job: 'j1', unread: true } },
        { id: 'chat-j2', category: 'Check-ins', title: 'Water',
            updated: new Date().toISOString(),
            metadata: { scheduled_job: 'j2', unread: false } },
        { id: 'chat-orphan', category: 'Check-ins', title: 'Old job',
            updated: new Date().toISOString(),
            metadata: { scheduled_job: 'deleted-job', unread: false } },
        { id: 'chat-plain', category: 'Check-ins', title: 'Old check-in',
            updated: new Date().toISOString(), metadata: {} },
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

    const jobs = options.jobs || makeJobs();
    const chats = options.chats || makeChats();
    const fetched = [];
    const calls = [];
    const listeners = {};
    const values = options.storage || new Map();
    const stores = {};

    function dataFor(url) {
        if (url === '/api/ext/scheduler/list') return jobs;
        if (url === '/api/schedule') {
            return { jobs, welcome: { available: true, enabled: true, chat_id: 'chat-welcome' } };
        }
        if (String(url).startsWith('/api/chats?') && paramsOf(url).get('category') === 'Check-ins') {
            const offset = Number(paramsOf(url).get('offset') || 0);
            const limit = Number(paramsOf(url).get('limit') || 50);
            return { messages: chats.slice(offset, offset + limit), has_more: offset + limit < chats.length };
        }
        return {};
    }

    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, setImmediate,
        JSON, Math, Date, Map, Set, Object, Array, Number, String, Proxy, Reflect, Symbol,
        URL, URLSearchParams,
        chatListGroup(updated) {
            return updated ? { key: 'today', label: 'TODAY' } : { key: 'undated', label: 'Undated' };
        },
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
    stores.chat = { selectedChat: options.selectedChat || null };

    vm.runInNewContext(
        `${source}\nthis.__PANEL = typeof SCHEDULER_PANEL !== "undefined" ? SCHEDULER_PANEL : undefined;`,
        context);

    const fire = type => (listeners[type] || []).forEach(fn => fn());
    fire('alpine:init');

    return {
        panel: context.__PANEL || stores.schedulerPanel,
        stores, jobs, chats, fetched, calls, listeners, fire, values,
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

test('a job whose chat is past the first page still gets its dot', async () => {
    // 120 old Check-ins chats come first; the job's unread chat is the 121st
    const chats = Array.from({ length: 120 }, (_, i) => ({
        id: `old-${i}`, category: 'Check-ins', title: `Old ${i}`, metadata: { scheduled_job: `gone-${i}` },
    }));
    chats.push({ id: 'chat-j1', category: 'Check-ins', title: 'Standup',
        metadata: { scheduled_job: 'j1', unread: true } });
    const { panel, jobs, fetched } = makeEnv({ chats });
    await panel.load();
    assert.equal(panel.chats.length, 121, 'every Check-ins chat is listed');
    assert.equal(new Set(panel.chats.map(c => c.id)).size, 121, 'no chat is listed twice');
    assert.equal(panel.unread(jobs[0]), true);
    assert.equal(fetched.filter(url => url.startsWith('/api/chats?')).length, 3);
});

test('the open chat shows no unread dot', async () => {
    const { panel, jobs } = makeEnv({ selectedChat: 'chat-j1' });
    await panel.load();
    assert.equal(panel.unread(jobs[0]), false, 'the chat being read has no dot');
});

test('a result arriving or being read elsewhere reloads the panel', async () => {
    const { panel, fetched, fire } = makeEnv();
    fire('chat-unread-updated');
    assert.equal(fetched.length, 0, 'a panel that was never shown does not load');
    await panel.load();
    fetched.length = 0;
    fire('chat-unread-updated');
    await new Promise(resolve => setImmediate(resolve));
    assert.ok(fetched.includes('/api/ext/scheduler/list'), `expected a reload; got ${JSON.stringify(fetched)}`);
});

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

test('jobDate() fills the Chats card date line from the next run', () => {
    const { panel } = makeEnv();
    assert.equal(panel.jobDate({ next_run_text: 'Fri 05 Dec, 09:30', schedule: 'weekdays at 09:30' }),
        'Fri 05 Dec, 09:30');
    assert.equal(panel.jobDate({ paused: true, last_run_text: 'Thu 04 Dec, 09:30', schedule: 'daily at 09:30' }),
        'Thu 04 Dec, 09:30');
    assert.equal(panel.jobDate({ schedule: 'every hour' }), 'every hour');
    assert.equal(panel.jobDate(null), 'No date known');
});

test('groups() puts Earlier chats under the same date headings as Chats', async () => {
    const { panel } = makeEnv();
    await panel.load();
    const groups = panel.groups();

    assert.ok(Array.isArray(groups) && groups.length > 0, 'groups() should return Earlier chat groups');
    assert.equal(groups[0].label, 'TODAY');
    assert.deepEqual([...idsOf(groups[0].chats)].sort(),
        ['chat-orphan', 'chat-plain', 'chat-welcome']);
});

test('date group collapse is a persisted view preference', () => {
    const { panel, values } = makeEnv();
    assert.equal(panel.isGroupCollapsed('today'), false);
    assert.equal(panel.toggleGroup('today'), true);
    assert.equal(panel.isGroupCollapsed('today'), true);
    assert.equal(JSON.parse(values.get('collapsedCheckinGroups')).today, true);

    const reloaded = makeEnv({ storage: values });
    assert.equal(reloaded.panel.isGroupCollapsed('today'), true);
    reloaded.panel.toggleGroup('today');
    assert.equal(reloaded.panel.isGroupCollapsed('today'), false);
});

test('check-ins cards use the Chats card markup and item menu', () => {
    const templatePath = path.join(__dirname, '..', 'modules', 'scheduler', 'webui',
        'templates', 'sidebars', 'check-ins.html');
    const template = fs.readFileSync(templatePath, 'utf8');
    const js = fs.readFileSync(sourcePath, 'utf8');

    for (const token of [
        'sidebar-list-card', 'title-row', 'class="date"', 'item-menu-btn',
        'unread-dot', 'Rename', 'Move to category', 'Delete', 'groups()', 'jobDate(job)',
        'sidebar-list-group-count', '@click="toggleGroup(group.key)"',
        'sidebar-list-group-chevron', 'x-show="!isGroupCollapsed(group.key)"'
    ]) {
        assert.ok(template.includes(token),
            `check-ins.html should use the Chats card markup: missing ${token}`);
    }
    for (const token of ['function checkinJobView', 'function checkinChatView', 'jobDate(job)', 'groups()']) {
        assert.ok(js.includes(token), `scheduler.js should provide ${token} for the card actions`);
    }
    assert.ok(!template.includes('sched-earlier-name'),
        'Earlier chats should use the Chats title markup, not the old name span');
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

test('shared card CSS reveals Check-ins item menus on touch devices and focus', () => {
    const css = readCss('channels/webui/assets/css/sidebar.css');
    const touchBlocks = [...css.matchAll(
        /@media[^{]*(?:hover\s*:\s*none|pointer\s*:\s*coarse|any-pointer\s*:\s*coarse)[^{]*\{([\s\S]*?)\n\}/gi)]
        .map(match => match[1]);
    assert.ok(touchBlocks.length > 0,
        'sidebar.css should include an @media (hover: none) or coarse-pointer touch fallback');
    assert.ok(touchBlocks.some(block =>
        /\.sidebar-list-card\s+\.item-actions[\s\S]*?opacity\s*:\s*1/i.test(block)),
        'shared card touch fallback should reveal .item-actions');
    assert.match(css,
        /\.sidebar-list-card:focus-within\s+\.item-actions[\s\S]*?opacity\s*:\s*1/i,
        'shared card should reveal .item-actions when focused by keyboard');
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
