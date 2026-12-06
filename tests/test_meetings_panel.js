// standalone: node tests/test_meetings_panel.js
// planned Meetings sidebar panel: modules/meetings/webui/assets/js/meeting-panel.js
// lists every chat in the Meetings category (older meetings have no meeting_room
// flag), pages past 50, opens them, and starts a meeting from the panel.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const sourcePath = path.join(__dirname, '..', 'modules', 'meetings', 'webui',
    'assets', 'js', 'meeting-panel.js');

function makeChats() {
    return [
        { id: 'meeting-1', category: 'Meetings', title: 'Standup',
            updated: new Date().toISOString(), metadata: { meeting_room: true } },
        { id: 'meeting-2', category: 'Meetings', title: 'Review',
            updated: new Date().toISOString(), metadata: { meeting_room: true } },
        { id: 'plain-1', category: 'Meetings', title: 'Not a room', metadata: {} },
        { id: 'checkin-room', category: 'Check-ins', title: 'Wrong category',
            metadata: { meeting_room: true } },
    ];
}

function paramsOf(url) {
    return new URLSearchParams(String(url).split('?')[1] || '');
}

function isMeetingsChatsUrl(url) {
    if (!String(url).startsWith('/api/chats?')) return false;
    const params = paramsOf(url);
    return params.get('category') === 'Meetings'
        && params.get('offset') === '0'
        && params.get('limit') === '50';
}

function listFrom(panel) {
    if (!panel) return null;
    for (const key of ['chats', 'meetings', 'rooms']) {
        if (Array.isArray(panel[key])) return panel[key];
    }
    return null;
}

function idsOf(value) {
    if (!Array.isArray(value)) return null;
    return value.map(item => (typeof item === 'string' ? item : item && item.id));
}

function makeEnv({ chats: chatList = null, delays = null, storage = null } = {}) {
    let source;
    try {
        source = fs.readFileSync(sourcePath, 'utf8');
    } catch (e) {
        throw new Error(`cannot load ${path.relative(process.cwd(), sourcePath)}: ${e.message}`);
    }

    const chats = chatList || makeChats();
    const fetched = [];
    const calls = [];
    const listeners = {};
    const values = storage || new Map();
    const stores = {};
    const started = [];
    const opened = [];

    function dataFor(url) {
        if (!String(url).startsWith('/api/chats?')) return {};
        const params = paramsOf(url);
        const visible = params.get('category') === 'Meetings'
            ? chats.filter(chat => chat.category === 'Meetings')
            : chats;
        const offset = Number(params.get('offset') || 0);
        const limit = Number(params.get('limit') || 50);
        return { messages: visible.slice(offset, offset + limit), has_more: offset + limit < visible.length };
    }

    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, setImmediate,
        JSON, Math, Date, Map, Set, Object, Array, Number, String, Proxy, Reflect, Symbol,
        URL, URLSearchParams,
        chatListGroup(updated) {
            return updated ? { key: 'today', label: 'TODAY' } : { key: 'unknown', label: 'UNKNOWN' };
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
            const data = dataFor(url);  // the data as it was when the request was made
            const wait = delays && delays.shift();
            if (wait) { await new Promise(resolve => setTimeout(resolve, wait)); }
            return data;
        },
        fetch: async (url) => {
            fetched.push(url);
            calls.push({ at: calls.length, kind: 'fetch', url });
            return { ok: true, status: 200, json: async () => ({ success: true, data: dataFor(url) }) };
        },
        simpleApiPost: async (url, body) => {
            calls.push({ at: calls.length, kind: 'post', url, body });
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

    stores.chat = {
        loadChat: async (id) => {
            opened.push(id);
            calls.push({ at: calls.length, kind: 'chat.loadChat', id });
        },
    };
    stores.meets = {
        startMeeting: async (...args) => {
            started.push(args);
            calls.push({ at: calls.length, kind: 'meets.startMeeting' });
        },
    };
    stores.ui = { isMobile: false, closeSidebar() {} };

    vm.runInNewContext(
        `${source}\nthis.__PANEL = typeof MEETING_PANEL !== "undefined" ? MEETING_PANEL : undefined;`
        + `\nthis.__COMPONENT = typeof meetingPanelComponent !== "undefined" ? meetingPanelComponent : undefined;`,
        context);

    const fire = type => (listeners[type] || []).forEach(fn => fn());
    fire('alpine:init');

    return {
        panel: context.__PANEL || stores.meetingPanel,
        component: context.__COMPONENT,
        stores, chats, fetched, calls, started, opened, listeners, values,
    };
}

const tests = [];
function test(name, fn) { tests.push({ name, fn }); }

test('defines MEETING_PANEL and registers meetingPanel on alpine:init', () => {
    const { panel, stores, listeners } = makeEnv();
    assert.ok(panel, 'meeting-panel.js should define MEETING_PANEL');
    assert.ok((listeners['alpine:init'] || []).length > 0,
        'meeting-panel.js should register a listener for alpine:init');
    assert.equal(stores.meetingPanel, panel,
        'alpine:init should register MEETING_PANEL as meetingPanel');
});

test('load() lists every chat in the Meetings category', async () => {
    const { panel, fetched } = makeEnv();
    await panel.load();

    assert.ok(fetched.some(isMeetingsChatsUrl),
        `load() should fetch /api/chats with offset=0, limit=50 and category=Meetings; got ${JSON.stringify(fetched)}`);
    const ids = idsOf(listFrom(panel));
    assert.ok(ids, 'load() should expose a list of meeting chats');
    // meetings recorded before the meeting_room flag existed have no metadata, but
    // the category only holds meetings: filtering on the flag hid them
    assert.deepEqual(ids.sort(), ['meeting-1', 'meeting-2', 'plain-1'],
        'load() should list Meetings chats with or without metadata.meeting_room');
});

function manyMeetings(n) {
    return Array.from({ length: n }, (_, i) => ({
        id: `m-${i}`, category: 'Meetings', title: `Meeting ${i}`, metadata: {},
        updated: new Date().toISOString(),
    }));
}

test('the list pages past 50 meetings without duplicates', async () => {
    const chats = manyMeetings(120);
    const { panel, fetched } = makeEnv({ chats });
    await panel.load();
    assert.equal(panel.chats.length, 50);
    assert.equal(panel.hasMore, true);

    await panel.loadMore();
    assert.ok(fetched.some(url => paramsOf(url).get('offset') === '50'),
        `loadMore() should ask for the next page; got ${JSON.stringify(fetched)}`);
    assert.equal(panel.chats.length, 100);

    // a meeting deleted elsewhere shifts the pages up: the overlap is listed once
    chats.splice(0, 1);
    await panel.loadMore();
    const ids = panel.chats.map(chat => chat.id);
    assert.equal(new Set(ids).size, ids.length, 'no meeting may be listed twice');
    assert.equal(ids.length, 119);
    assert.equal(panel.hasMore, false);
    await panel.loadMore();
    assert.equal(fetched.length, 3, 'no request once every page is in');
});

test('a load during another load is not dropped; the latest wins', async () => {
    // the first (slow) request still has the old list; the second sees a new meeting
    const chats = makeChats();
    const { panel } = makeEnv({ chats, delays: [40, 5] });
    const first = panel.load();
    chats.unshift({ id: 'meeting-new', category: 'Meetings', title: 'Just started', metadata: { meeting_room: true } });
    const second = panel.load();
    await Promise.all([first, second]);
    assert.ok(panel.chats.some(chat => chat.id === 'meeting-new'),
        'the refresh after starting a meeting must show the new meeting');
    assert.equal(panel.loading, false);
});

test('delete and rename wait for the change, then reload the list', async () => {
    const order = [];
    const { panel, stores, fetched } = makeEnv();
    stores.chat.deleteChat = async (id) => { await null; order.push(`delete ${id}`); };
    stores.chat.renameChat = async (id, title) => { await null; order.push(`rename ${id} ${title}`); };
    const before = fetched.length;
    await panel.remove({ id: 'meeting-1' });
    await panel.rename({ id: 'meeting-2' }, 'Retro');
    assert.deepEqual(order, ['delete meeting-1', 'rename meeting-2 Retro']);
    assert.equal(fetched.length - before, 2, 'each action reloads the panel after it finishes');
});

test('open(chat) loads the selected chat by id', async () => {
    const { panel, opened } = makeEnv();
    const chat = makeChats()[0];
    await panel.open(chat);
    assert.deepEqual(opened, [chat.id],
        'open(chat) should call Alpine.store("chat").loadChat(chat.id)');
});

test('start() starts a meeting and reloads the panel list', async () => {
    const { panel, fetched, started, calls } = makeEnv();
    await panel.load();
    fetched.length = 0;
    calls.length = 0;

    await panel.start();
    await new Promise(resolve => setImmediate(resolve));

    assert.equal(started.length, 1,
        'start() should call Alpine.store("meets").startMeeting() once');
    assert.deepEqual(started[0], [],
        'startMeeting should be called with no arguments');
    assert.ok(fetched.some(isMeetingsChatsUrl),
        `start() should reload the Meetings chat list; got ${JSON.stringify(fetched)}`);
});

test('meetingPanelComponent() returns the registered store', () => {
    const { component, panel, stores } = makeEnv();
    assert.equal(typeof component, 'function', 'meetingPanelComponent should be defined');
    const view = component();
    assert.ok(view, 'meetingPanelComponent() should return the store');
    assert.deepEqual(idsOf(listFrom(view)), idsOf(listFrom(panel)),
        'meetingPanelComponent() should expose the same list as MEETING_PANEL');

    try {
        view.__probe = 1;
        assert.equal(stores.meetingPanel.__probe, 1,
            'meetingPanelComponent() should return the store, not a detached copy');
    } finally {
        delete stores.meetingPanel.__probe;
    }
});

test('groups() builds the same date-grouped rows the Chats sidebar uses', async () => {
    const { panel } = makeEnv();
    await panel.load();

    const groups = panel.groups();
    assert.ok(Array.isArray(groups) && groups.length > 0, 'groups() should return chat groups');
    assert.equal(groups[0].label, 'TODAY');
    assert.equal(JSON.stringify(idsOf(groups[0].chats)),
        JSON.stringify(['meeting-1', 'meeting-2']));
    // plain-1 has no date, so it gets its own group after TODAY
    assert.equal(JSON.stringify(idsOf(groups[1].chats)), JSON.stringify(['plain-1']));
});

test('date group collapse is a persisted view preference', () => {
    const { panel, values } = makeEnv();
    assert.equal(panel.isGroupCollapsed('today'), false);
    assert.equal(panel.toggleGroup('today'), true);
    assert.equal(panel.isGroupCollapsed('today'), true);
    assert.equal(JSON.parse(values.get('collapsedMeetingGroups')).today, true);

    const reloaded = makeEnv({ storage: values });
    assert.equal(reloaded.panel.isGroupCollapsed('today'), true);
    reloaded.panel.toggleGroup('today');
    assert.equal(reloaded.panel.isGroupCollapsed('today'), false);
});

test('meeting cards use Chats markup with a date and item menu', () => {
    const templatePath = path.join(__dirname, '..', 'modules', 'meetings', 'webui',
        'templates', 'sidebars', 'meetings.html');
    const template = fs.readFileSync(templatePath, 'utf8');

    for (const token of [
        'sidebar-list-card', 'title-row', 'class="date"', 'item-menu-btn',
        'Rename', 'Move to category', 'Delete', 'groups()', 'sidebar-list-group-count',
        '@click="toggleGroup(group.key)"', 'sidebar-list-group-chevron',
        'x-show="!isGroupCollapsed(group.key)"'
    ]) {
        assert.ok(template.includes(token),
            `meetings.html should use the Chats card markup: missing ${token}`);
    }
    assert.ok(!template.includes('meeting-panel-chat-title'),
        'meeting cards should not use the old icon/title/arrow layout');
});

test('Start meeting button is disabled when voice input is off', () => {
    const templatePath = path.join(__dirname, '..', 'modules', 'meetings', 'webui',
        'templates', 'sidebars', 'meetings.html');
    let template;
    try {
        template = fs.readFileSync(templatePath, 'utf8');
    } catch (e) {
        throw new Error(`cannot load ${path.relative(process.cwd(), templatePath)}: ${e.message}`);
    }

    const button = template.match(/<button\b[^>]*class="meeting-panel-start"[^>]*>/);
    assert.ok(button, 'meetings.html should have a meeting-panel-start button');
    const disabled = button[0].match(/:disabled="([^"]*)"/);
    assert.ok(disabled, 'Start meeting button should have a :disabled expression');
    assert.match(disabled[1], /\$store\.settings\.settings\??\.api\??\.voice_enabled/,
        'Start meeting button should be disabled when settings.api.voice_enabled is off');
});

test('Meetings docstring points to the panel, not the chat header', () => {
    const modulePath = path.join(__dirname, '..', 'modules', 'meetings', 'module.py');
    let source;
    try {
        source = fs.readFileSync(modulePath, 'utf8');
    } catch (e) {
        throw new Error(`cannot load ${path.relative(process.cwd(), modulePath)}: ${e.message}`);
    }

    const doc = source.match(/class\s+Meetings\b[\s\S]*?"""([\s\S]*?)"""/);
    assert.ok(doc, 'modules/meetings/module.py should have a Meetings class docstring');
    assert.doesNotMatch(doc[1], /record button in the chat header|chat header/i,
        'Meetings docstring should not mention the chat header record button');
    assert.match(doc[1], /meetings\s+panel/i,
        'Meetings docstring should point users to the Meetings panel');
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
