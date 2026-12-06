// standalone: node tests/test_sidebar_panels.js
// Chats is the only core chat-list tab. Check-ins and Meetings are module-backed tabs
// (scheduler/check-ins, meetings/meetings) that still list reserved chat categories.
// Explicit chat opens follow the chat's tab, including those module tabs.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const chatSource = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'assets', 'js', 'stores', 'chat.js'), 'utf8');
const uiSource = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'assets', 'js', 'stores', 'ui.js'), 'utf8');
const sidebarSource = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'templates', 'sidebar.html'), 'utf8');

const CHECKINS_TAB = 'scheduler/check-ins';
const MEETINGS_TAB = 'meetings/meetings';
const CHECKINS_CATEGORY = 'Check-ins';
const MEETINGS_CATEGORY = 'Meetings';

// The tab bar is rendered server-side; this is the approved order its DOM must have.
const TAB_ORDER = [
    '', CHECKINS_TAB, MEETINGS_TAB,
    'calendar/calendar', 'mail/email', 'memory/memories', 'docs/docs', 'settings',
];

function fakeTabButtons(tabs = TAB_ORDER) {
    return tabs.map(tab => ({ dataset: { tab } }));
}

function makeEnv({ withUi = false, storage = {}, tabs = TAB_ORDER, fetchImpl = null } = {}) {
    const fetched = [];
    const posted = [];
    const styleValues = {};
    const buttons = fakeTabButtons(tabs);
    const chats = {
        'chat-w': { id: 'chat-w', category: 'work', turn_history: [] },
        'chat-c': {
            id: 'chat-c', category: CHECKINS_CATEGORY, turn_history: [],
            metadata: { scheduled_job: 'j1' },
        },
        'chat-m': {
            id: 'chat-m', category: MEETINGS_CATEGORY, turn_history: [],
            metadata: { meeting_room: true },
        },
        'chat-new': { id: 'chat-new', category: 'work', turn_history: [] },
    };
    let current = 'chat-w';
    const stores = {};
    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, Promise, JSON, Math, Date, Map, Set,
        Object, Array, Number, String, Boolean, RegExp,
        document: {
            getElementById: () => null,
            querySelector: () => null,
            querySelectorAll: (selector) => selector === '.sidebar-tab-list .sidebar-tab[data-tab]'
                ? buttons : [],
            addEventListener() {},
            documentElement: {
                style: { setProperty(name, value) { styleValues[name] = String(value); } },
                classList: { toggle() {} },
            },
        },
        window: { innerWidth: 1280, innerHeight: 800, addEventListener() {} },
        localStorage: {
            getItem: (key) => (key in storage ? storage[key] : null),
            setItem: (key, value) => { storage[key] = String(value); },
            removeItem: (key) => { delete storage[key]; },
        },
        CLIENT_ID: 'client-test',
        requestAnimationFrame: cb => setTimeout(cb, 0),
        simpleApiFetch: fetchImpl || (async (url) => {
            fetched.push(url);
            if (url.startsWith('/api/chats/summary?')) {
                return {
                    messages: [], has_more: false,
                    categories: ['general', 'work', CHECKINS_CATEGORY, MEETINGS_CATEGORY],
                    category_counts: { general: 2, 'Check-ins': 1, work: 1 },
                    unread_counts: { 'Check-ins': 1, work: 2 },
                };
            }
            if (url.startsWith('/api/chats?')) { return { messages: [], has_more: false }; }
            if (url === '/api/chats/categories') {
                return ['general', 'work', CHECKINS_CATEGORY, MEETINGS_CATEGORY];
            }
            if (url === '/api/chats/category_counts') {
                return { general: 2, 'Check-ins': 1, work: 1 };
            }
            if (url === '/api/chats/unread_counts') {
                return { 'Check-ins': 1, work: 2 };
            }
            if (url.startsWith('/api/chat/current')) { return { ...chats[current] }; }
            const match = url.match(/^\/api\/chat\/(?:load\/)?([^?/]+)/);
            return match ? { ...chats[decodeURIComponent(match[1])] } : null;
        }),
        simpleApiPost: async (url, body) => {
            posted.push([url, body]);
            if (url === '/api/chat/new') {
                chats['chat-new'] = { id: 'chat-new', category: body.category, turn_history: [] };
                current = 'chat-new';
            }
            return 'chat-new';
        },
    };
    context.Alpine = {
        store: name => stores[name],
        reactive: value => value,
        raw: value => value,
        nextTick: async () => {},
    };
    stores.ui = {
        loadGreetingName() {}, shouldScroll: true,
        async forceScrollToBottom() {}, async scrollToBottom() {},
    };
    stores.runs = { activeRunIds: () => [], get: () => null, isBusy: () => false };
    stores.artifact = { restoreFromHistory() {} };

    let source = `${chatSource}\nthis.CHAT_STORE = CHAT_STORE;`;
    if (withUi) {
        // the real ui store (sidebar tab state) instead of the stub
        source += `\n${uiSource}\nthis.UI_STORE = UI_STORE;`;
    }
    vm.runInNewContext(source, context);
    stores.chat = context.CHAT_STORE;
    if (withUi) { stores.ui = context.UI_STORE; }
    return {
        chat: stores.chat, ui: stores.ui, storage, fetched, posted, styleValues,
        window: context.window,
    };
}

const tick = () => new Promise(resolve => setTimeout(resolve, 0));
const withoutAwait = source => source.replace(/\bawait\s+/g, '');
function asUiStore(source) {
    return withoutAwait(source).replace(/Alpine\.store\(\s*['"]ui['"]\s*\)/g, '$store.ui');
}

const failures = [];

async function check(name, fn) {
    try {
        await fn();
        console.log(`ok   ${name}`);
    } catch (err) {
        failures.push({ name, err });
        console.log(`FAIL ${name}\n     ${err.message}`);
    }
}

(async () => {

await check('Chats menu excludes the reserved Check-ins and Meetings categories', async () => {
    const { chat } = makeEnv();
    await chat.reloadCategories();
    assert.deepEqual([...chat.chatCategories], ['general', 'work']);
    assert.ok(!chat.chatCategories.includes(CHECKINS_CATEGORY));
    assert.ok(!chat.chatCategories.includes(MEETINGS_CATEGORY));

    // unread results count toward the panel that lists them
    assert.equal(chat.panelUnread('checkins'), 1);
    assert.equal(chat.panelUnread('chats'), 2);
    assert.equal(chat.panelUnread('meetings'), 0);
});

await check('a Chats category that is gone falls back to General', async () => {
    const { chat } = makeEnv();
    await chat.reloadCategories();
    chat.selectedCategory = 'archive';
    await chat.showPanel('checkins');
    await chat.showPanel('chats');
    assert.equal(chat.selectedCategory, 'general');
});

await check('newChatCategory() never returns a reserved category', async () => {
    const { chat } = makeEnv();
    await chat.reloadCategories();
    chat.chatsCategory = 'work';
    assert.equal(typeof chat.newChatCategory, 'function', 'newChatCategory is callable');
    for (const category of [CHECKINS_CATEGORY, MEETINGS_CATEGORY]) {
        chat.selectedCategory = category;
        const chosen = chat.newChatCategory();
        assert.ok(
            ![CHECKINS_CATEGORY, MEETINGS_CATEGORY].includes(chosen),
            `new chat from ${category} must not use a reserved category`,
        );
    }
    chat.selectedCategory = 'work';
    assert.equal(chat.newChatCategory(), 'work');
});

await check('new chat started from the Check-ins tab uses the Chats category', async () => {
    const { chat, ui, posted } = makeEnv({ withUi: true });
    await chat.reloadCategories();
    await chat.selectCategory('work');
    ui.setSidebarTab(CHECKINS_TAB);
    await tick();
    await chat.newChat();
    assert.equal(posted.find(([url]) => url === '/api/chat/new')[1].category, 'work');
    assert.equal(chat.selectedCategory, 'work');
});

await check('module-backed chat tabs select their category and persist', async () => {
    const { chat, ui, storage } = makeEnv({ withUi: true });
    await chat.reloadCategories();
    await chat.selectCategory('work');
    assert.equal(ui.sidebarTab, '');

    ui.setSidebarTab(CHECKINS_TAB);
    await tick();
    assert.equal(chat.selectedCategory, CHECKINS_CATEGORY, 'Check-ins tab lists Check-ins');
    assert.equal(storage.sidebarTab, CHECKINS_TAB, 'Check-ins tab is persisted');

    ui.setSidebarTab(MEETINGS_TAB);
    await tick();
    assert.equal(chat.selectedCategory, MEETINGS_CATEGORY, 'Meetings tab lists Meetings');
    assert.equal(storage.sidebarTab, MEETINGS_TAB, 'Meetings tab is persisted');

    ui.setSidebarTab('');
    await tick();
    assert.equal(chat.selectedCategory, 'work', 'Chats returns to its remembered category');
});

await check('followChatPanel maps chat panels to module-backed tabs', async () => {
    const { ui, storage } = makeEnv({ withUi: true });

    ui.setSidebarTab('calendar/agenda');
    ui.followChatPanel('checkins');
    assert.equal(ui.sidebarTab, CHECKINS_TAB, 'Check-ins follows even from another module tab');
    assert.equal(storage.sidebarTab, CHECKINS_TAB);

    ui.setSidebarTab('mail/email');
    ui.followChatPanel('meetings');
    assert.equal(ui.sidebarTab, MEETINGS_TAB, 'Meetings follows even from another module tab');
    assert.equal(storage.sidebarTab, MEETINGS_TAB);

    ui.followChatPanel('chats');
    assert.equal(ui.sidebarTab, '');
    assert.equal(storage.sidebarTab, '');
});

await check('followChatPanel does not select a tab that is not in the DOM', async () => {
    {
        const { ui, storage } = makeEnv({ withUi: true, tabs: [''] });
        ui.followChatPanel('checkins');
        assert.equal(ui.sidebarTab, '', 'no Check-ins tab: stay on Chats');
        assert.notEqual(storage.sidebarTab, CHECKINS_TAB, 'no missing tab is persisted');
    }
    {
        const { chat, ui, storage } = makeEnv({ withUi: true, tabs: [''] });
        await chat.loadChat('chat-c');
        assert.equal(ui.sidebarTab, '', 'loading a check-in chat cannot select a missing tab');
        assert.notEqual(storage.sidebarTab, CHECKINS_TAB, 'loading it cannot persist a missing tab');
    }
});

await check('opening a chat follows its tab', async () => {
    const { chat, ui, storage } = makeEnv({ withUi: true });

    await chat.loadChat('chat-c');
    assert.equal(chat.selectedChat, 'chat-c');
    assert.equal(ui.sidebarTab, CHECKINS_TAB, 'a check-in chat opens the Check-ins tab');
    assert.equal(storage.sidebarTab, CHECKINS_TAB);

    await chat.loadChat('chat-m');
    assert.equal(ui.sidebarTab, MEETINGS_TAB, 'a meeting room opens the Meetings tab');
    assert.equal(storage.sidebarTab, MEETINGS_TAB);

    await chat.loadChat('chat-w');
    assert.equal(ui.sidebarTab, '');
});

await check('re-applying an open chat payload follows its tab', async () => {
    {
        const { chat, ui, storage } = makeEnv({ withUi: true });
        await chat.loadChat('chat-c');
        ui.setSidebarTab('');
        await tick();
        assert.equal(ui.sidebarTab, '');

        await chat.reloadChat('chat-c');
        assert.equal(chat.selectedChat, 'chat-c');
        assert.equal(ui.sidebarTab, CHECKINS_TAB, 'reloading the open check-in chat follows its tab');
        assert.equal(storage.sidebarTab, CHECKINS_TAB);
    }
    {
        const { chat, ui, storage } = makeEnv({ withUi: true });
        await chat.loadChat('chat-m');
        ui.setSidebarTab('calendar/agenda');
        await tick();

        await chat.reloadChat('chat-m');
        assert.equal(ui.sidebarTab, MEETINGS_TAB, 'reloading the open meeting chat follows its tab');
        assert.equal(storage.sidebarTab, MEETINGS_TAB);
    }
});

await check('background reload with follow:false leaves the active module tab alone', async () => {
    const { chat, ui, storage } = makeEnv({ withUi: true });
    await chat.loadChat('chat-c');
    ui.setSidebarTab('calendar/agenda');
    await tick();
    assert.equal(ui.sidebarTab, 'calendar/agenda');

    await chat.reloadChat('chat-c', { follow: false });

    assert.equal(chat.selectedChat, 'chat-c', 'the reload still lands in the same chat');
    assert.equal(ui.sidebarTab, 'calendar/agenda', 'a background reload does not hijack the tab');
    assert.equal(storage.sidebarTab, 'calendar/agenda', 'the active tab stays persisted');
});

await check('mobile chat-row close uses closeSidebar', async () => {
    const start = sidebarSource.indexOf('$store.chat.loadChat(chat.id)');
    assert.ok(start !== -1, 'chat-row click handler is present');
    const end = sidebarSource.indexOf('x-init=', start);
    assert.ok(end !== -1, 'chat-row handler boundary is present');
    const handler = asUiStore(sidebarSource.slice(start, end));
    assert.doesNotMatch(handler, /\$store\.ui\.showSidebar\s*=\s*false\b/,
        'chat row must not assign showSidebar directly');
    assert.match(handler, /\$store\.ui\.closeSidebar\(\)/,
        'chat row must close through the history-aware action');
});

await check('global-search chat open uses closeSidebar', async () => {
    const start = chatSource.indexOf('async loadChatFromSearch(');
    assert.ok(start !== -1, 'loadChatFromSearch is present');
    const end = chatSource.indexOf('\n    },', start);
    assert.ok(end !== -1, 'loadChatFromSearch boundary is present');
    const fn = asUiStore(chatSource.slice(start, end));
    assert.doesNotMatch(fn, /\$store\.ui\.showSidebar\s*=\s*false\b/,
        'global-search open must not assign showSidebar directly');
    assert.match(fn, /\$store\.ui\.closeSidebar\(\)/,
        'global-search open must close through the history-aware action');
});

await check('_updateViewportHeight shrinks when the viewport gets smaller without a keyboard', async () => {
    const env = makeEnv({ withUi: true });
    env.ui._layoutHeight = 900;
    env.window.innerHeight = 844;
    env.ui._updateViewportHeight();
    assert.equal(env.ui._layoutHeight, 844);
    assert.equal(env.styleValues['--visual-viewport-height'], '844px');
});

await check('_updateViewportHeight keeps the resting height while the composer keyboard is open', async () => {
    const env = makeEnv({ withUi: true });
    env.ui.isMobile = true;
    env.ui._composerKeyboardOpen = true;
    env.ui._layoutHeight = 900;
    env.window.innerHeight = 844;
    env.ui._updateViewportHeight();
    assert.equal(env.ui._layoutHeight, 900);
    assert.equal(env.styleValues['--visual-viewport-height'], '900px');
    assert.equal(env.ui._composerKeyboardOpen, true, 'keyboard state is preserved');
});

await check('legacy saved tabs migrate to module-backed ids', async () => {
    const legacy = [
        ['checkins', CHECKINS_TAB],
        ['meetings', MEETINGS_TAB],
        ['scheduler/jobs', CHECKINS_TAB],
    ];
    for (const [saved, expected] of legacy) {
        const { ui, storage } = makeEnv({ withUi: true, storage: { sidebarTab: saved } });
        assert.equal(ui.sidebarTab, expected, `${saved} migrates to ${expected}`);
        assert.equal(storage.sidebarTab, expected, `${saved} is written back as ${expected}`);
    }
});

await check('sidebarTabs reads the approved tab order from the DOM', async () => {
    // The order itself is rendered by the sidebar template; this fake DOM supplies
    // it so the store's DOM-order mapping is covered without rendering Jinja here.
    const { ui } = makeEnv({ withUi: true });
    assert.deepEqual([...ui.sidebarTabs()], TAB_ORDER);
});

await check('choosing a tab unfolds a collapsed sidebar', async () => {
    const { ui } = makeEnv({ withUi: true, storage: { sidebarCollapsed: 'true', sidebarTab: '' } });
    assert.equal(ui.sidebarCollapsed, true);
    assert.equal(ui.sidebarTab, '');
    ui.setSidebarTab(CHECKINS_TAB);
    assert.equal(ui.sidebarCollapsed, false);
});

await check('sidebar paging never appends the same page twice', async () => {
    const requests = [];
    const { chat } = makeEnv({
        fetchImpl: (url) => {
            const offset = Number(new URL(url, 'http://localhost').searchParams.get('offset'));
            let respond;
            const promise = new Promise(resolve => { respond = resolve; });
            requests.push({ offset, respond });
            return promise;
        },
    });

    const reload = chat.reloadChats();
    await tick();
    assert.deepEqual(requests.map(r => r.offset), [0]);

    // x-intersect can fire while the first page is still in flight
    const extra = chat.loadMoreChats();
    await tick();
    const reloadRequests = requests.length;
    for (const request of requests) {
        request.respond({ messages: [{ id: 'a' }, { id: 'b' }], has_more: true });
    }
    await Promise.all([reload, extra]);
    assert.equal(reloadRequests, 1, 'the scroll loader must not refetch page 0 during a reload');
    assert.deepEqual(chat.visibleChats.map(c => c.id), ['a', 'b']);

    // and two scroll events must not append the same next page twice either
    const first = chat.loadMoreChats();
    const second = chat.loadMoreChats();
    await tick();
    const moreRequests = requests.length;
    for (const request of requests.slice(1)) {
        request.respond({ messages: [{ id: 'c' }], has_more: false });
    }
    await Promise.all([first, second]);
    assert.deepEqual(moreRequests, 2, 'concurrent scroll events must share one page request');
    assert.deepEqual(chat.visibleChats.map(c => c.id), ['a', 'b', 'c']);
});

await check('initial load asks for the sidebar once, after the active category is known', async () => {
    const { chat, fetched } = makeEnv();
    await chat.load();

    const summaries = fetched.filter(url => url.startsWith('/api/chats/summary?'));
    assert.equal(summaries.length, 1, `expected one summary request; got ${JSON.stringify(fetched)}`);
    assert.match(summaries[0], /category=work/, 'the summary must use the open chat\'s category');
    assert.equal(fetched.filter(url => url === '/api/chats/categories').length, 0);
    assert.equal(fetched.filter(url => url === '/api/chats/category_counts').length, 0);
    assert.equal(fetched.filter(url => url === '/api/chats/unread_counts').length, 0);
    assert.deepEqual(chat.chatCategories, ['general', 'work']);
    assert.equal(chat.unreadCounts.work, 2);
});

await check('a sidebar refresh does not refetch summary metadata', async () => {
    const { chat, fetched } = makeEnv();
    await chat.reloadChats();
    assert.equal(fetched.filter(url => url === '/api/chats/categories').length, 0);
    assert.equal(fetched.filter(url => url === '/api/chats/category_counts').length, 0);
    assert.equal(fetched.filter(url => url === '/api/chats/unread_counts').length, 0);
});

await check('a missing summary endpoint falls back to the legacy sidebar requests', async () => {
    const { chat, fetched } = makeEnv({
        fetchImpl: async (url) => {
            fetched.push(url);
            if (url.startsWith('/api/chats/summary?')) { throw new Error('404'); }
            if (url.startsWith('/api/chats?')) {
                return { messages: [{ id: 'a', category: 'work' }], has_more: false };
            }
            if (url === '/api/chats/categories') { return ['general', 'work']; }
            if (url === '/api/chats/category_counts') { return { work: 1 }; }
            if (url === '/api/chats/unread_counts') { return { work: 1 }; }
            return null;
        },
    });
    await chat.reloadChats();
    assert.deepEqual(chat.visibleChats.map(c => c.id), ['a']);
    assert.deepEqual(chat.chatCategories, ['general', 'work']);
    assert.equal(chat.unreadCounts.work, 1);
});

await check('date group collapse is a persisted view preference', async () => {
    const storage = {};
    const env = makeEnv({ storage });
    assert.equal(env.chat.isChatGroupCollapsed('last-week'), false);
    assert.equal(env.chat.toggleChatGroup('last-week'), true);
    assert.equal(env.chat.isChatGroupCollapsed('last-week'), true);
    assert.equal(JSON.parse(storage.collapsedChatGroups)['last-week'], true);

    // a search still shows matches inside a collapsed section
    assert.equal(env.chat.isChatGroupCollapsed('last-week', 'two user'), false);

    const reloaded = makeEnv({ storage });
    assert.equal(reloaded.chat.isChatGroupCollapsed('last-week'), true);
    reloaded.chat.toggleChatGroup('last-week');
    assert.equal(reloaded.chat.isChatGroupCollapsed('last-week'), false);
});

await check('date group headers toggle their chat rows', () => {
    const start = sidebarSource.indexOf('<section class="chat-group"');
    const end = sidebarSource.indexOf('</section>', start);
    assert.notEqual(start, -1, 'chat group markup is present');
    assert.notEqual(end, -1, 'chat group markup ends');
    const section = sidebarSource.slice(start, end);
    for (const token of [
        'class="chat-group-label"',
        '@click="$store.chat.toggleChatGroup(group.key)"',
        'chat-group-chevron',
        'class="chat-group-count"',
        'x-show="!$store.chat.isChatGroupCollapsed(group.key, query)"',
    ]) {
        assert.ok(section.includes(token), `chat group is missing ${token}`);
    }
});

if (failures.length) {
    console.log(`\n${failures.length} failing sidebar panel check${failures.length === 1 ? '' : 's'}`);
    process.exitCode = 1;
} else {
    console.log('sidebar panels: ok');
}

})().catch((err) => { console.error(err); process.exit(1); });
