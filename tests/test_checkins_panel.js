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
        if (url === '/api/ext/scheduler/runs') return options.runs || [];
        if (url === '/api/ext/scheduler/paused_all') return { paused_all: !!options.pausedAll };
        if (url === '/api/ext/scheduler/starters') {
            return { starters: options.starters || [], recurring_allowed: options.recurringAllowed !== false };
        }
        if (String(url).startsWith('/api/ext/scheduler/preview?')) {
            if (options.preview) return options.preview(paramsOf(url));
            return { next_run_text: 'Fri 04 Dec, 07:30', timezone: 'Europe/London', schedule: 'x' };
        }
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
            documentElement: {
                getAttribute: name => (name === 'data-checkins-category'
                    ? (options.category === undefined ? 'Check-ins' : options.category) : ''),
            },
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
            const data = dataFor(url);
            if (data && data.__error) throw data.__error;
            return data;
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
            if (options.postResult) return options.postResult(url, body);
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
        setWelcome: async (enabled) => {
            calls.push({ at: calls.length, kind: 'schedule.setWelcome', enabled });
            stores.schedule.welcome.enabled = !!enabled;
            return true;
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
    stores.runs = {
        isBusy: chatId => (options.busyChats || []).includes(chatId),
        activeRunIds: () => [],
    };
    stores.ui.openModal = (name) => { calls.push({ at: calls.length, kind: 'openModal', name }); };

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
        'sidebar-list-group-chevron', 'x-show="groupShowsChats(group)"', 'x-show="chatShownInGroup(group, chat)"'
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

test('the category comes from the server, not a hard-coded name', async () => {
    const js = fs.readFileSync(sourcePath, 'utf8');
    assert.ok(!/category=Check-ins/.test(js), 'scheduler.js should not hard-code the Check-ins category');
    const { panel, fetched } = makeEnv({ category: 'Daily' });
    await panel.load();
    assert.ok(fetched.some(url => String(url).includes('category=Daily')), JSON.stringify(fetched));
});

test('a new job defaults to the next whole hour with no date, so it is never in the past', () => {
    const { panel } = makeEnv();
    panel.openCreate();
    assert.equal(panel.form.date, '', 'the server picks the day');
    const next = new Date();
    next.setHours(next.getHours() + 1, 0, 0, 0);
    assert.equal(panel.form.time, `${String(next.getHours()).padStart(2, '0')}:00`);
    assert.equal(panel.payload().date, '');
});

test('runStatus() covers every status a job can be in', () => {
    const { panel } = makeEnv({ busyChats: ['busy-chat'] });
    const cases = [
        [{}, 'fresh', 'Not run yet', 'No results yet'],
        [{ chat_id: 'c' }, 'fresh', 'Not run yet', ''],
        [{ last_status: 'running' }, 'running', 'Running', ''],
        [{ chat_id: 'busy-chat', last_status: 'done' }, 'running', 'Running', ''],
        [{ last_status: 'still running' }, 'running', 'Still running', 'taking longer than usual'],
        [{ last_status: 'done', last_result: '2 urgent emails' }, 'done', 'Done', '2 urgent emails'],
        [{ last_status: 'quiet' }, 'quiet', 'Quiet', 'Nothing new'],
        [{ last_status: 'needs approval', last_result: 'http_get on shop.example.com' },
            'approval', 'Needs your OK', 'http_get on shop.example.com'],
        [{ last_status: "error: the model server didn't answer" }, 'error', 'Failed', "the model server didn't answer"],
        [{ last_status: 'skipped: missed at Tue 09:00' }, 'skipped', 'Skipped', 'missed at Tue 09:00'],
        [{ last_status: 'cancelled' }, 'quiet', 'Stopped', ''],
        [{ last_status: 'nothing new' }, 'done', 'Done', 'nothing new'],
    ];
    for (const [job, st, badge, detail] of cases) {
        const status = panel.runStatus(job);
        assert.deepEqual([status.st, status.badge, status.detail], [st, badge, detail], JSON.stringify(job));
    }
});

test('a waiting request shows what the call would touch on the card', () => {
    const { panel, stores } = makeEnv();
    const waiting = { tool: 'http_get', reason: 'send a web request', summary: '' };
    stores.schedule.pendingForJob = () => waiting;
    assert.equal(panel.runStatus({ id: 'j1' }).detail, 'Wants to send a web request: http_get');
    waiting.summary = 'Wants to send a web request: http_get https://shop.example.com/feed';
    const status = panel.runStatus({ id: 'j1' });
    assert.deepEqual([status.st, status.badge, status.detail],
        ['approval', 'Needs your OK', 'Wants to send a web request: http_get https://shop.example.com/feed']);
});

test('a card with no chat opens the job editor instead of doing nothing', async () => {
    const { panel, calls } = makeEnv();
    await panel.openCard({ id: 'j9', kind: 'task', title: 'New', editable: true, chat_id: null, form: {} });
    assert.ok(calls.some(call => call.kind === 'openModal' && call.name === 'scheduler_job'));
    assert.equal(panel.editing.id, 'j9');
    assert.ok(!calls.some(call => call.kind === 'schedule.openChat'));
    // a calendar reminder can't be edited here: nothing opens
    calls.length = 0;
    await panel.openCard({ id: 'cal', kind: 'handler', editable: false, chat_id: null });
    assert.equal(calls.length, 0);
    // a card with a chat opens the chat
    await panel.openCard(makeJobs()[0]);
    assert.ok(calls.some(call => call.kind === 'schedule.openChat'));
});

test('a folded Earlier group still shows the open chat and unread chats', async () => {
    const { panel } = makeEnv({ selectedChat: 'chat-plain' });
    await panel.load();
    const group = panel.groups()[0];
    panel.toggleGroup(group.key);
    const shown = [...group.chats.filter(chat => panel.chatShownInGroup(group, chat)).map(chat => chat.id)].sort();
    assert.deepEqual(shown, ['chat-plain', 'chat-welcome'], 'the open chat and the unread welcome stay');
    assert.equal(panel.groupShowsChats(group), true);
    panel.toggleGroup(group.key);
    assert.equal(group.chats.every(chat => panel.chatShownInGroup(group, chat)), true);
});

function makeRuns(count) {
    return Array.from({ length: count }, (_, i) => ({
        id: `run-${i}`, job_id: `job-${i}`, title: `Run ${i}`, time_text: '12:00',
        status: 'done', result: `result ${i}`, chat_id: `chat-${i}`, chat_exists: true,
    }));
}

test('Recent lists the runs, newest first, eight before "show more"', async () => {
    const runs = makeRuns(11);
    const { panel, fetched } = makeEnv({ runs });
    await panel.load();
    assert.ok(fetched.includes('/api/ext/scheduler/runs'));
    assert.equal(panel.runs.length, 11);
    assert.deepEqual([...panel.recent().map(r => r.id)], runs.slice(0, 8).map(r => r.id));
    assert.equal(panel.moreRecent(), 3);
    panel.showAllRecent = true;
    assert.equal(panel.recent().length, 11);
});

test('a Recent row opens its chat, unless that chat was deleted', async () => {
    const [kept, gone, none] = makeRuns(3);
    gone.chat_exists = false;
    none.chat_id = null;
    none.chat_exists = false;
    const { panel, calls } = makeEnv({ runs: [kept, gone, none] });
    await panel.load();
    assert.equal(panel.canOpenRun(kept), true);
    assert.equal(panel.canOpenRun(gone), false);
    assert.equal(panel.canOpenRun(none), false);
    await panel.openRun(gone);
    await panel.openRun(none);
    assert.ok(!calls.some(call => call.kind === 'schedule.openChat'), 'a deleted chat is not opened');
    await panel.openRun(kept);
    const opened = calls.filter(call => call.kind === 'schedule.openChat');
    assert.equal(opened.length, 1);
    assert.equal(opened[0].job.chat_id, kept.chat_id);
});

test('Recent rows show the same status pill as the cards', () => {
    const { panel } = makeEnv();
    const cases = [
        [{ status: 'done', result: '2 urgent' }, 'done', 'Done', '2 urgent'],
        [{ status: 'quiet' }, 'quiet', 'Quiet', 'Nothing new'],
        [{ status: 'running' }, 'running', 'Running', ''],
        [{ status: 'skipped: missed at Tue 09:00' }, 'skipped', 'Skipped', 'missed at Tue 09:00'],
        [{ status: 'error: no API', result: 'no API' }, 'error', 'Failed', 'no API'],
    ];
    for (const [run, st, badge, detail] of cases) {
        const status = panel.runRowStatus(run);
        assert.deepEqual([status.st, status.badge, status.detail], [st, badge, detail], JSON.stringify(run));
    }
});

test('paused jobs come last, under their own heading', async () => {
    const { panel } = makeEnv();
    await panel.load();
    assert.deepEqual([...panel.activeJobs().map(j => j.id)], ['j1']);
    assert.deepEqual([...panel.pausedJobs().map(j => j.id)], ['j2']);
    const template = readCss(path.join('modules', 'scheduler', 'webui', 'templates', 'sidebars', 'check-ins.html'));
    assert.match(template, /sched-section-title">Paused</);
    assert.match(template, /sched-section-title">Recent</);
    assert.match(template, /sched-recent-row sidebar-list-card chat-card/);
    assert.match(template, /class="sched-status"/);
    assert.ok(!template.includes('sched-detail'), 'the card shows the result line, not the instruction');
});

test('colours come from the theme', () => {
    const css = readCss(path.join('modules', 'scheduler', 'webui', 'assets', 'css', 'scheduler.css'));
    const template = readCss(path.join('modules', 'scheduler', 'webui', 'templates', 'sidebars', 'check-ins.html'));
    assert.ok(!/#0b0b10|#ff5f7a/i.test(css), 'no hard-coded text or error colours');
    assert.match(css, /\.sched-action\.primary[^}]*var\(--accent-contrast/);
    assert.ok(!/style="[^"]*(?:rgba|#[0-9a-f]{3,6})/i.test(template), 'no inline colours in check-ins.html');
    assert.match(css, /\.run-badge[^}]*var\(--info/);
    // every colour declared outside a var() fallback is a theme variable
    const bare = css.split('\n').filter(line => /(?:^|[\s:])#[0-9a-f]{3,6}\b/i.test(line) && !/var\(/.test(line));
    assert.deepEqual(bare, []);
});

// ---- phase 4: the job form and the empty panel ----
const modalTemplate = () => readCss(path.join('modules', 'scheduler', 'webui', 'templates', 'modals',
    'scheduler_job.html'));
const flush = () => new Promise(resolve => setTimeout(resolve, 0));

test('Once / Repeats is the first choice in the job form', () => {
    const template = modalTemplate();
    const choice = template.indexOf('sched-segmented');
    assert.ok(choice > 0, 'the form has the Once / Repeats switch');
    assert.ok(choice < template.indexOf('sched-job-kind'), 'it comes before the kind');
    assert.ok(choice < template.indexOf('sched-job-action'), 'and before the text');
    assert.ok(!template.includes('x-model="$store.schedulerPanel.form.recurring"'), 'no repeat checkbox at the end');
    assert.ok(!template.includes('id="sched-job-days" class="sched-input"'), 'no day select');
});

test('day chips pick any days: Mon + Wed + Fri', () => {
    const { panel } = makeEnv();
    panel.openCreate();
    panel.form.recurring = true;
    assert.equal(panel.form.daySet.length, 7, 'a new repeating job starts on every day');
    for (const day of [1, 3, 5, 6]) panel.toggleDay(day);   // leaves Mon, Wed, Fri
    assert.deepEqual([...panel.form.daySet], [0, 2, 4]);
    assert.equal(panel.payload().days, 'mon,wed,fri');
    assert.equal(panel.daysSummary(), 'Mon, Wed, Fri');
    for (const day of [0, 2, 4]) panel.toggleDay(day);
    assert.equal(panel.canSave(), false, 'no day: nothing to save');
    panel.form.text = 'Stretch';
    assert.equal(panel.canSave(), false);
    assert.match(panel.daysSummary(), /at least one day/);
    for (const day of [0, 1, 2, 3, 4]) panel.toggleDay(day);
    assert.equal(panel.payload().days, 'weekdays');
    assert.equal(panel.canSave(), true);
    // a one-off sends no days
    panel.form.recurring = false;
    assert.equal(panel.payload().days, '');
});

test('editing reads the saved days back into chips', () => {
    const { panel } = makeEnv();
    for (const [text, expected] of [['', [0, 1, 2, 3, 4, 5, 6]], ['weekdays', [0, 1, 2, 3, 4]],
        ['weekends', [5, 6]], ['mon,thu', [0, 3]]]) {
        panel.openEdit({ id: 'j9', kind: 'task', title: 'x', text: 'x', editable: true,
            form: { mode: 'clock', recurring: true, time: '07:30', days: text } });
        assert.deepEqual([...panel.form.daySet], expected, text);
        assert.equal(panel.payload().days, text, 'and sends the same text back');
    }
});

test('the preview asks the server for the form as it stands, and the latest answer wins', async () => {
    const answers = [];
    const { panel, fetched } = makeEnv({
        preview: params => {
            answers.push(params);
            return { next_run_text: `run ${answers.length}`, timezone: 'Europe/London', schedule: 's' };
        },
    });
    panel.openEdit({ id: 'j9', kind: 'task', title: 'x', text: 'x', editable: true,
        form: { mode: 'clock', recurring: true, time: '07:30', days: 'mon,wed,fri' } });
    const slow = panel.loadPreview();
    await panel.loadPreview();
    await slow;
    const urls = fetched.filter(url => url.startsWith('/api/ext/scheduler/preview?'));
    assert.equal(urls.length, 2);
    const params = answers[0];
    assert.equal(params.get('id'), 'j9');
    assert.equal(params.get('mode'), 'clock');
    assert.equal(params.get('recurring'), 'true');
    assert.equal(params.get('days'), 'mon,wed,fri');
    assert.equal(params.get('time'), '07:30');
    assert.equal(panel.preview.text, 'Next: run 2 (Europe/London)');
    assert.equal(panel.preview.error, '');
    // the key changes with any schedule field
    const key = panel.previewKey();
    panel.toggleDay(6);
    assert.notEqual(panel.previewKey(), key);
});

test('a schedule the server refuses shows its reason; no days asks nothing', async () => {
    const { panel, fetched } = makeEnv({ preview: () => ({ __error: 'That time has already passed.' }) });
    panel.openCreate();
    await panel.loadPreview();
    assert.equal(panel.preview.error, 'That time has already passed.');
    panel.form.recurring = true;
    panel.form.daySet = [];
    const before = fetched.length;
    await panel.loadPreview();
    assert.equal(panel.preview, null);
    assert.equal(fetched.length, before);
});

test('the preview waits for typing to stop, and closing the form drops it', async () => {
    const { panel, fetched } = makeEnv();
    panel.openCreate();
    panel.queuePreview();
    panel.queuePreview();
    panel.closeModal();
    await new Promise(resolve => setTimeout(resolve, 300));
    assert.equal(fetched.filter(url => url.startsWith('/api/ext/scheduler/preview?')).length, 0);
    assert.equal(panel.preview, null);
});

test('Save & run now saves the task, then runs it once', async () => {
    const { panel, calls } = makeEnv({
        postResult: url => (url === '/api/ext/scheduler/create' ? { id: 'new-job' } : {}),
    });
    panel.openCreate();
    Object.assign(panel.form, { kind: 'task', text: 'Check the news' });
    await panel.save({ runNow: true });
    const posts = calls.filter(c => c.kind === 'post').map(c => [c.url, c.body && c.body.id]);
    assert.deepEqual(posts, [['/api/ext/scheduler/create', undefined], ['/api/ext/scheduler/run', 'new-job']]);
    assert.equal(panel.editing, null, 'the form closes');
    const template = modalTemplate();
    assert.match(template, /save\(\{ runNow: true \}\)/);
    assert.match(template, /x-show="\$store\.schedulerPanel\.form\.kind === 'task'"[\s\S]{0,200}save &amp; run now/);
});

test('a run that fails to start leaves the saved job, and trying again makes no second one', async () => {
    const { panel, calls } = makeEnv({
        throwingPostUrl: '/api/ext/scheduler/run',
        postErrorMessage: 'busy',
        postResult: url => (url === '/api/ext/scheduler/create' ? { id: 'new-job' } : {}),
    });
    panel.openCreate();
    Object.assign(panel.form, { kind: 'task', text: 'Check the news' });
    await panel.save({ runNow: true });
    assert.equal(panel.error, 'busy');
    await panel.save({ runNow: true });
    const urls = calls.filter(c => c.kind === 'post').map(c => c.url);
    assert.deepEqual(urls, ['/api/ext/scheduler/create', '/api/ext/scheduler/run',
        '/api/ext/scheduler/update', '/api/ext/scheduler/run']);
});

test('an empty panel offers starter chips that open the form filled in', async () => {
    const starters = [
        { label: 'Inbox check', kind: 'task', title: 'Inbox check', text: "Check my email and tell me what's urgent.",
            recurring: true, mode: 'clock', time: '07:30', days: 'weekdays', date: '' },
    ];
    const { panel, fetched, calls } = makeEnv({ jobs: [], starters });
    await panel.load();
    await flush();
    assert.ok(fetched.includes('/api/ext/scheduler/starters'));
    assert.equal(panel.starters.length, 1);
    panel.openStarter(panel.starters[0]);
    assert.equal(panel.form.kind, 'task');
    assert.equal(panel.form.title, 'Inbox check');
    assert.equal(panel.form.recurring, true);
    assert.equal(panel.form.time, '07:30');
    assert.deepEqual([...panel.form.daySet], [0, 1, 2, 3, 4]);
    assert.ok(!calls.some(c => c.kind === 'post'), 'nothing is saved until Save');
    assert.ok(calls.some(c => c.kind === 'openModal' && c.name === 'scheduler_job'));

    const template = readCss(path.join('modules', 'scheduler', 'webui', 'templates', 'sidebars', 'check-ins.html'));
    assert.match(template, /@click="openStarter\(starter\)"/);
    assert.ok(!/sched-quick-add|<input[^>]*quick/i.test(template), 'no inline quick-add fields');
});

test('a starter can repeat every few hours, and a new job form offers the starters', async () => {
    const starters = [
        { label: 'Inbox watch', kind: 'task', title: 'Inbox watch', text: 'Check my email for anything new.',
            recurring: true, mode: 'relative', duration: '3h', time: '', days: '', date: '' },
    ];
    const { panel } = makeEnv({ jobs: [], starters });
    await panel.loadStarters();
    panel.openStarter(panel.starters[0]);
    assert.equal(panel.form.mode, 'relative');
    assert.equal(panel.form.duration, '3h');
    assert.equal(panel.form.recurring, true);
    // the New job form shows them too (not while editing), each filling the form in
    const modal = readCss(path.join('modules', 'scheduler', 'webui', 'templates', 'modals', 'scheduler_job.html'));
    assert.match(modal, /x-show="!\$store\.schedulerPanel\.editing\.id && \$store\.schedulerPanel\.starters\.length"/);
    assert.match(modal, /@click="\$store\.schedulerPanel\.openStarter\(starter\)"/);
});

test('pause repeating check-ins: one switch, shown while there is something to pause', async () => {
    const repeating = [{ id: 'j1', kind: 'task', title: 'Inbox', repeats: true, editable: true, paused: false }];
    const oneOff = [{ id: 'j2', kind: 'reminder', title: 'Dentist', repeats: false, editable: true, paused: false }];
    // the server keeps what was posted: the reload after the switch reads it back
    const options = { jobs: repeating };
    options.postResult = (url, body) => {
        options.pausedAll = !!body.paused;
        return { paused_all: options.pausedAll };
    };
    const { panel, calls } = makeEnv(options);
    await panel.load();
    assert.equal(panel.pausedAll, false);
    assert.equal(panel.showPauseAll(), true);
    await panel.setPausedAll(true);
    const post = calls.filter(c => c.kind === 'post').pop();
    assert.equal(post.url, '/api/ext/scheduler/pause_all');
    assert.deepEqual(JSON.parse(JSON.stringify(post.body)), { paused: true });
    assert.equal(panel.pausedAll, true);
    // the panel reloads: the paused jobs show as paused
    assert.ok(calls.filter(c => c.kind === 'fetch' && c.url === '/api/ext/scheduler/list').length >= 2);

    // only one-offs and it's off: nothing to pause, so no switch; on, it stays to turn off
    const quiet = makeEnv({ jobs: oneOff });
    await quiet.panel.load();
    assert.equal(quiet.panel.showPauseAll(), false);
    const on = makeEnv({ jobs: oneOff, pausedAll: true });
    await on.panel.load();
    assert.equal(on.panel.pausedAll, true);
    assert.equal(on.panel.showPauseAll(), true);

    // a failure says so and leaves the switch as it was
    const failing = makeEnv({ jobs: repeating, throwingPostUrl: '/api/ext/scheduler/pause_all',
        postErrorMessage: 'nope' });
    await failing.panel.load();
    await failing.panel.setPausedAll(true);
    assert.equal(failing.panel.pausedAll, false);
    assert.ok(failing.panel.error);
    assert.equal(failing.panel.pausingAll, false);

    const template = readCss(path.join('modules', 'scheduler', 'webui', 'templates', 'sidebars', 'check-ins.html'));
    assert.match(template, /x-show="showPauseAll\(\)"/);
    assert.match(template, /One-off reminders still run/);
});

test('Check-ins options live in the header menu, not the footer', () => {
    const template = readCss(path.join('modules', 'scheduler', 'webui', 'templates',
        'sidebars', 'check-ins.html'));
    const css = readCss(path.join('modules', 'scheduler', 'webui', 'assets', 'css', 'scheduler.css'));

    assert.match(template, /x-ref="panelMenuBtn"/);
    assert.match(template, /id="sched-panel-menu"/);
    assert.match(template, /role="switch"/);
    assert.match(template, /Turn on notifications/);
    assert.match(template, /Turn off notifications/);
    assert.match(template, /Pause repeating check-ins/);
    assert.match(template, /Show welcome chat in Check-ins/);
    assert.match(template, /Open welcome chat/);
    assert.ok(!template.includes('class="sched-notify"'), 'no notification footer row');
    assert.ok(!template.includes('class="sched-pause-all"'), 'no pause footer row');
    assert.ok(!template.includes('class="sched-welcome"'), 'no welcome footer row');
    assert.ok(!/>\s*turn off\s*</i.test(template), 'no lowercase "turn off" link');
    assert.ok(!/>\s*open\s*</i.test(template), 'no lowercase "open" link');
    assert.match(css, /\.sched-state-chip/);
    assert.match(css, /\.sched-panel-menu/);
});

test('the header menu opens near its button and toggles shut', () => {
    const { panel } = makeEnv();
    panel.$refs = {
        panelMenuBtn: { getBoundingClientRect: () => ({ bottom: 30, right: 250 }) },
    };
    panel.openPanelMenu();
    assert.equal(panel.headerMenuOpen, true);
    assert.equal(panel.headerMenuPos.top, 36);
    assert.equal(panel.headerMenuPos.left, 8);
    panel.togglePanelMenu();
    assert.equal(panel.headerMenuOpen, false);
});

test('notification state has explicit menu copy and one action button', async () => {
    const { panel, stores } = makeEnv();
    let action = '';
    stores.notifications = {
        state: () => 'on',
        setEnabled: (on) => { action = `set:${on}`; },
        turnOn: async () => { action = 'turnOn'; },
    };

    assert.equal(panel.notificationsState(), 'on');
    assert.equal(panel.notificationsNeedAttention(), false);
    assert.equal(panel.notificationsLabel(), 'Notifications are on');
    panel.headerMenuOpen = true;
    await panel.toggleNotifications();
    assert.equal(action, 'set:false');
    assert.equal(panel.headerMenuOpen, false, 'the permission prompt starts from a closed menu');

    stores.notifications.state = () => 'blocked';
    assert.equal(panel.notificationsChip(), 'Notifications blocked');
    assert.equal(panel.notificationsLabel(), 'Notifications are blocked');
    assert.match(panel.notificationsHint(), /browser settings/);
});

test('the welcome switch delegates to the schedule store and restores a failed change', async () => {
    const { panel, calls, stores } = makeEnv();
    const target = { checked: false };
    await panel.changeWelcome({ target });

    assert.ok(calls.some(call => call.kind === 'schedule.setWelcome' && call.enabled === false));
    assert.equal(target.checked, false);

    stores.schedule.setWelcome = async () => false;
    stores.schedule.welcome.enabled = true;
    const failed = { checked: false };
    await panel.changeWelcome({ target: failed });
    assert.equal(failed.checked, true);
});

test('a panel with jobs fetches no starters', async () => {
    const { panel, fetched } = makeEnv();
    await panel.load();
    await flush();
    assert.ok(!fetched.includes('/api/ext/scheduler/starters'));
});

test('set hours: every 2 hours from 07:00 to 21:00 on weekdays is one job', async () => {
    const answers = [];
    const { panel } = makeEnv({
        preview: params => {
            answers.push(params);
            return { next_run_text: 'Fri 04 Dec, 07:00', timezone: 'Europe/London', schedule: 's',
                times: ['07:00', '09:00', '11:00', '13:00', '15:00', '17:00', '19:00', '21:00'] };
        },
    });
    panel.openCreate();
    Object.assign(panel.form, { kind: 'task', text: 'Check my inbox', recurring: true, mode: 'relative',
        duration: '2h' });
    assert.equal(panel.usesDays(), false, 'no day chips without set hours');
    assert.equal(panel.payload().window, false);
    const before = panel.previewKey();
    panel.form.windowOn = true;
    assert.notEqual(panel.previewKey(), before, 'the switch changes the preview');
    assert.equal(panel.usesDays(), true, 'set hours pick their days');
    for (const day of [5, 6]) panel.toggleDay(day);
    const body = panel.payload();
    assert.deepEqual([body.window, body.from, body.until, body.days, body.duration],
        [true, '07:00', '21:00', 'weekdays', '2h']);
    await panel.loadPreview();
    const params = answers[0];
    assert.deepEqual([params.get('window'), params.get('from'), params.get('until'), params.get('days')],
        ['true', '07:00', '21:00', 'weekdays']);
    assert.equal(panel.preview.text, 'Runs at 07:00, 09:00, 11:00, 13:00, 15:00, 17:00, 19:00, 21:00. '
        + 'Next: Fri 04 Dec, 07:00 (Europe/London)');
    // both ends are needed
    panel.form.until = '';
    assert.equal(panel.canSave(), false);
    await panel.loadPreview();
    assert.equal(panel.preview, null, 'nothing to preview without an end');
    // a one-off never sends hours
    panel.form.until = '21:00';
    panel.form.recurring = false;
    assert.equal(panel.payload().window, false);
    assert.equal(panel.payload().days, '');

    const modal = modalTemplate();
    assert.match(modal, /x-model="\$store\.schedulerPanel\.form\.windowOn"/);
    assert.match(modal, /id="sched-job-from"[\s\S]{0,600}id="sched-job-until"/);
    assert.match(modal, /x-show="\$store\.schedulerPanel\.usesDays\(\)"/);
});

test('editing reads set hours back, and a long day shortens the run times', async () => {
    const times = Array.from({ length: 15 }, (_, i) => `${String(7 + i).padStart(2, '0')}:00`);
    const { panel } = makeEnv({ preview: () => ({ next_run_text: 'x', timezone: 'UTC', schedule: 's', times }) });
    panel.openEdit({ id: 'j9', kind: 'task', title: 'x', text: 'x', editable: true,
        form: { mode: 'relative', recurring: true, duration: '1h', days: 'mon,thu', window: true,
            from: '07:00', until: '21:00' } });
    assert.equal(panel.form.windowOn, true);
    assert.deepEqual([panel.form.from, panel.form.until], ['07:00', '21:00']);
    assert.deepEqual([...panel.form.daySet], [0, 3]);
    await panel.loadPreview();
    assert.equal(panel.preview.text, 'Runs at 07:00, 08:00, 09:00 … 20:00, 21:00. Next: x (UTC)');
    // a starter with set hours fills them in
    panel.openStarter({ label: 'Inbox watch', kind: 'task', text: 'x', recurring: true, mode: 'relative',
        duration: '3h', days: '', window: true, from: '08:00', until: '20:00' });
    assert.deepEqual([panel.form.windowOn, panel.form.from, panel.form.until], [true, '08:00', '20:00']);
});

test('with repeating jobs turned off, Repeats stays off', async () => {
    const { panel } = makeEnv({ jobs: [], recurringAllowed: false,
        starters: [{ label: 'Weekly news', kind: 'task', text: 'x', recurring: true, time: '09:00', days: 'mon' }] });
    await panel.loadStarters();
    panel.openCreate();
    panel.setRecurring(true);
    assert.equal(panel.form.recurring, false);
    panel.openStarter(panel.starters[0]);
    assert.equal(panel.form.recurring, false);
    // a job that already repeats can still be edited
    panel.openEdit({ id: 'j9', kind: 'task', title: 'x', text: 'x', editable: true,
        form: { mode: 'clock', recurring: true, time: '07:30', days: '' } });
    panel.setRecurring(true);
    assert.equal(panel.form.recurring, true);
});

test('the job form scrolls with Save visible and stacks fields on mobile', () => {
    const css = readCss(path.join('modules', 'scheduler', 'webui', 'assets', 'css', 'scheduler.css'));
    const modal = css.match(/\.sched-job-modal\s*\{([\s\S]*?)\}/);
    const body = css.match(/\.sched-job-modal \.sched-job-body\s*\{([\s\S]*?)\}/);
    const footer = css.match(/\.sched-job-footer\s*\{([\s\S]*?)\}/);
    const mobile = css.match(/@media \(max-width:\s*768px\)\s*\{([\s\S]*?)\n\}/);

    assert.ok(modal && /display:\s*flex/.test(modal[1])
        && /flex-direction:\s*column/.test(modal[1]),
    'the modal should lay its header and scrollable body out in a column');
    assert.ok(body && /min-height:\s*0/.test(body[1]) && /overflow-y:\s*auto/.test(body[1]),
        'the form body should scroll instead of pushing fields below the viewport');
    assert.ok(footer && /position:\s*sticky/.test(footer[1]) && /bottom:\s*0/.test(footer[1]),
        'the error and Save actions should stay together while the form scrolls');
    assert.ok(mobile && /\.sched-job-modal \.sched-field-row\s*\{[\s\S]*?flex-direction:\s*column/.test(mobile[1]),
        'paired fields should stack on a phone');
    assert.match(mobile[1], /\.sched-job-modal \.sched-input[\s\S]*?font-size:\s*16px/,
        'time and date fields should not zoom the page on iOS');

    const template = modalTemplate();
    const footerStart = template.indexOf('class="sched-job-footer"');
    const errorStart = template.indexOf('class="sched-footer"', footerStart);
    const actionsStart = template.indexOf('class="sched-job-actions"', footerStart);
    assert.ok(footerStart !== -1 && errorStart > footerStart && actionsStart > errorStart,
        'a save error and the Save actions should share one sticky footer');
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
