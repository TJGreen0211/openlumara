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
    'calendar/calendar', 'mail/email', 'memory/memories', 'docs/docs', 'shell/terminal', 'settings',
];

function fakeTabButtons(tabs = TAB_ORDER) {
    return tabs.map(tab => ({ dataset: { tab } }));
}

function makeEnv({ withUi = false, storage = {}, tabs = TAB_ORDER, fetchImpl = null, messagesEl = null } = {}) {
    const fetched = [];
    const posted = [];
    const styleValues = {};
    const rootClasses = new Set();
    // extra elements by id (e.g. user-input) for the viewport tests
    const elements = {};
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
        setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
        Promise, JSON, Math, Date, Map, Set,
        Object, Array, Number, String, Boolean, RegExp, performance,
        document: {
            getElementById: id => (id === 'messages' ? messagesEl : (elements[id] || null)),
            activeElement: null,
            querySelector: () => null,
            querySelectorAll: (selector) => selector === '.sidebar-tab-list .sidebar-tab[data-tab]'
                ? buttons : [],
            addEventListener() {},
            documentElement: {
                style: { setProperty(name, value) { styleValues[name] = String(value); } },
                classList: {
                    toggle(name, force) {
                        const on = force === undefined ? !rootClasses.has(name) : !!force;
                        if (on) { rootClasses.add(name); } else { rootClasses.delete(name); }
                        return on;
                    },
                },
            },
        },
        getComputedStyle: el => ({ transform: el?.computedTransform || 'none', getPropertyValue: () => '' }),
        window: { innerWidth: 1280, innerHeight: 800, addEventListener() {}, dispatchEvent() {} },
        CustomEvent: class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } },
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
        window: context.window, document: context.document, rootClasses, elements,
    };
}

const tick = () => new Promise(resolve => setTimeout(resolve, 0));
const withoutAwait = source => source.replace(/\bawait\s+/g, '');
function asUiStore(source) {
    return withoutAwait(source).replace(/Alpine\.store\(\s*['"]ui['"]\s*\)/g, '$store.ui');
}

const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

// a second sidebar reload (eg. the Check-ins welcome chat being made) starts while page
// load's own is in flight. ensureChatVisible used to spin on microtasks here and froze
// the page; a spin also starves timers, so the scenario runs in a child process that
// the parent can time out (see 'page load does not freeze ...')
async function overlappingLoadScenario() {
    let summaryCalls = 0;
    const { chat } = makeEnv({
        fetchImpl: async (url) => {
            if (url.startsWith('/api/chats/summary?')) {
                const n = ++summaryCalls;
                await delay(n === 1 ? 20 : 200);
                return {
                    messages: [{ id: 'chat-w', title: 'W', category: 'work' }], has_more: false,
                    categories: ['work'], category_counts: {}, unread_counts: {},
                };
            }
            if (url.startsWith('/api/chat/current')) {
                await delay(5);
                return { id: 'chat-w', category: 'work', turn_history: [] };
            }
            return null;
        },
    });
    const loading = chat.load();
    setTimeout(() => chat.reloadChats(), 10);
    await loading;
    assert.ok(chat.visibleChats.some(c => c.id === 'chat-w'), 'the open chat is listed');
}

if (process.env.OL_SIDEBAR_OVERLAP_CHILD === '1') {
    overlappingLoadScenario().then(
        () => process.exit(0),
        (err) => { console.error(err); process.exit(1); },
    );
    return;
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

await check('a double click on new chat makes one chat', async () => {
    const { chat, posted } = makeEnv();
    await chat.reloadCategories();
    await chat.loadChat('chat-w');
    // the open chat has history, so a new one is needed
    chat.turnHistory = [{ id: 1 }];
    await Promise.all([chat.newChat(), chat.newChat()]);
    assert.equal(posted.filter(([url]) => url === '/api/chat/new').length, 1);
});

await check('new chat refreshes the time-of-day greeting', async () => {
    const { chat, ui } = makeEnv({ withUi: true });
    ui.greetingName = '';

    // the getter must read the reactive tick so Alpine re-runs x-text when it changes
    const reads = [];
    const tracked = new Proxy(ui, {
        get(target, prop, receiver) {
            reads.push(prop);
            return Reflect.get(target, prop, receiver);
        },
    });
    void tracked.welcomeTitle;
    assert.ok(reads.includes('_clockTick'), 'welcomeTitle subscribes to the clock tick');

    ui._clockTick = new Date(2026, 11, 9, 9).getTime();
    assert.equal(ui.welcomeTitle, 'Good morning.');
    ui._clockTick = new Date(2026, 11, 9, 15).getTime();
    assert.equal(ui.welcomeTitle, 'Good afternoon.');

    // a tab left open from morning must not keep its original greeting
    ui._clockTick = 0;
    await chat.newChat();
    assert.ok(ui._clockTick > 0, 'opening a new chat refreshes the greeting clock');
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

    ui.setSidebarTab('calendar/calendar');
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

await check('with its module off, a reserved category is listed in Chats', async () => {
    // no Check-ins tab: the scheduler module (or its WebUI extension) is off, but
    // scheduled results and calendar reminders still land in Check-ins chats
    const tabs = TAB_ORDER.filter(tab => tab !== CHECKINS_TAB);
    const { chat, ui, posted } = makeEnv({ withUi: true, tabs });
    await chat.reloadCategories();
    assert.ok(chat.chatCategories.includes(CHECKINS_CATEGORY), 'Check-ins is in the Chats menu');
    assert.ok(!chat.chatCategories.includes(MEETINGS_CATEGORY), 'Meetings keeps its own tab');
    assert.equal(chat.panelUnread('chats'), 3, 'its unread results count on the Chats tab');

    await chat.loadChat('chat-c');
    assert.equal(ui.sidebarTab, '');
    assert.equal(chat.selectedCategory, CHECKINS_CATEGORY);
    assert.equal(chat.panel, 'chats', 'the Chats panel lists it, with its category header');
    assert.equal(chat.chatsCategory, CHECKINS_CATEGORY, 'Chats remembers it like any category');

    // Check-ins only takes scheduled chats: a new plain chat goes to General
    await chat.newChat();
    assert.equal(posted.find(([url]) => url === '/api/chat/new')[1].category, 'general');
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

        await chat.reloadChat('chat-c', { follow: true });
        assert.equal(chat.selectedChat, 'chat-c');
        assert.equal(ui.sidebarTab, CHECKINS_TAB, 'reloading the open check-in chat follows its tab');
        assert.equal(storage.sidebarTab, CHECKINS_TAB);
    }
    {
        const { chat, ui, storage } = makeEnv({ withUi: true });
        await chat.loadChat('chat-m');
        ui.setSidebarTab('calendar/calendar');
        await tick();

        await chat.reloadChat('chat-m', { follow: true });
        assert.equal(ui.sidebarTab, MEETINGS_TAB, 'reloading the open meeting chat follows its tab');
        assert.equal(storage.sidebarTab, MEETINGS_TAB);
    }
});

await check('background reload with follow:false leaves the active module tab alone', async () => {
    const { chat, ui, storage } = makeEnv({ withUi: true });
    await chat.loadChat('chat-c');
    ui.setSidebarTab('calendar/calendar');
    await tick();
    assert.equal(ui.sidebarTab, 'calendar/calendar');

    await chat.reloadChat('chat-c', { follow: false });

    assert.equal(chat.selectedChat, 'chat-c', 'the reload still lands in the same chat');
    assert.equal(ui.sidebarTab, 'calendar/calendar', 'a background reload does not hijack the tab');
    assert.equal(storage.sidebarTab, 'calendar/calendar', 'the active tab stays persisted');
});

await check('websocket reloads (reconnect, push, sync...) never move the sidebar', async () => {
    // reloadChat's default is a background reload: every caller is a websocket event
    const { chat, ui, storage } = makeEnv({ withUi: true });
    await chat.loadChat('chat-w');
    await chat.selectCategory('general');
    ui.setSidebarTab('mail/email');
    await tick();

    await chat.reloadChat('chat-w');
    assert.equal(chat.selectedChat, 'chat-w');
    assert.equal(chat.selectedCategory, 'general', 'the list keeps the category the user picked');
    assert.equal(ui.sidebarTab, 'mail/email', 'a module tab stays open');
    assert.equal(storage.sidebarTab, 'mail/email');
});

await check('page load keeps a saved module tab', async () => {
    const storage = { sidebarTab: 'calendar/calendar' };
    const { chat, ui } = makeEnv({ withUi: true, storage });
    await chat.load();
    assert.equal(chat.selectedChat, 'chat-w');
    assert.equal(chat.selectedCategory, 'work', 'the open chat\'s category is still listed under Chats');
    assert.equal(ui.sidebarTab, 'calendar/calendar', 'the saved tab survives the reload');
    assert.equal(storage.sidebarTab, 'calendar/calendar');
});

await check('page load still loads the sidebar when the current chat fails', async () => {
    const { chat } = makeEnv({
        fetchImpl: async (url) => {
            if (url.startsWith('/api/chat/current')) { throw new Error('500'); }
            if (url.startsWith('/api/chats/summary?')) {
                return {
                    messages: [{ id: 'g1', category: 'general' }], has_more: false,
                    categories: ['general'], category_counts: {}, unread_counts: {},
                };
            }
            return null;
        },
    });
    await chat.load();
    assert.deepEqual(chat.visibleChats.map(c => c.id), ['g1'], 'the chat list is not left empty');
});

await check('page load does not freeze when another sidebar reload overlaps it', () => {
    const { spawnSync } = require('node:child_process');
    const run = spawnSync(process.execPath, [__filename], {
        env: { ...process.env, OL_SIDEBAR_OVERLAP_CHILD: '1' },
        timeout: 10000,
        encoding: 'utf8',
    });
    assert.ok(!run.error, `the load never finished (${run.error && run.error.code})`);
    assert.equal(run.status, 0, run.stderr);
});

await check('another tab switching chats lists the new chat\'s category', async () => {
    const fetched = [];
    const { chat } = makeEnv({
        fetchImpl: async (url) => {
            fetched.push(url);
            if (url.startsWith('/api/chats/summary?')) {
                return { messages: [], has_more: false, categories: ['general', 'work'] };
            }
            if (url.startsWith('/api/chat/current')) {
                return { id: 'chat-x', category: 'work', turn_history: [] };
            }
            return null;
        },
    });
    chat.selectedCategory = 'general';
    await chat.followSwitch('chat-x');
    assert.equal(chat.selectedCategory, 'work');
    assert.ok(fetched.some(url => url.startsWith('/api/chats/summary?') && url.includes('category=work')),
        'the list is refetched for the new category');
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

// a fake #user-input inside a (possibly mid-animation) .input-region
function fakeComposer({ bottom, regionTransform = 'none' }) {
    const region = { computedTransform: regionTransform };
    return {
        closest: selector => (selector === '.input-region' ? region : null),
        getBoundingClientRect: () => ({ bottom }),
        contains: () => true,
    };
}

await check('keyboard in a chat fits the app to the visible area and follows its pan', async () => {
    const env = makeEnv({ withUi: true });
    env.ui.isMobile = true;
    env.ui._composerKeyboardOpen = true;
    env.ui._layoutHeight = 844;
    env.window.innerHeight = 844;
    // a chat with messages; the browser panned the view 40px to show the composer
    env.window.visualViewport = { height: 500.4, offsetTop: 40, scale: 1 };
    env.elements['user-input'] = fakeComposer({ bottom: 830 });
    env.ui._updateViewportHeight();
    assert.equal(env.ui.isNewChat, false);
    assert.equal(env.styleValues['--visual-viewport-height'], '500px');
    assert.equal(env.styleValues['--visual-viewport-top'], '40px');
    assert.equal(env.styleValues['--composer-lift'], '0px', 'the fitted layout needs no lift');
    assert.ok(env.rootClasses.has('composer-keyboard-follow'));

    // the keyboard closes: back to the resting layout
    env.ui._setComposerKeyboard(false);
    env.window.visualViewport = { height: 844, offsetTop: 0, scale: 1 };
    env.ui._updateViewportHeight();
    assert.equal(env.styleValues['--visual-viewport-height'], '844px');
    assert.equal(env.styleValues['--visual-viewport-top'], '0px');
    assert.ok(!env.rootClasses.has('composer-keyboard-follow'));
});

await check('keyboard in a blank chat keeps the resting layout and lifts from the drawn offset', async () => {
    const env = makeEnv({ withUi: true });
    env.chat.selectedChat = 'chat-new';
    env.chat.turnHistory = [];
    env.chat.chatLoading = false;
    env.ui.isMobile = true;
    env.ui._composerKeyboardOpen = true;
    env.ui._layoutHeight = 844;
    env.window.innerHeight = 844;
    env.window.visualViewport = { height: 500, offsetTop: 0, scale: 1 };
    // halfway through the lift's transition: drawn 60px up while the target
    // (--composer-lift) is already further; the drawn offset is what counts
    env.styleValues['--composer-lift'] = '-200px';
    env.elements['user-input'] = fakeComposer({
        bottom: 700 - 60, regionTransform: 'matrix(1, 0, 0, 1, 0, -60)',
    });
    env.ui._updateViewportHeight();
    assert.equal(env.ui.isNewChat, true);
    assert.equal(env.styleValues['--visual-viewport-height'], '844px');
    assert.equal(env.styleValues['--composer-lift'], '-200px', 'resting bottom 700 lifted to 500');
    assert.ok(!env.rootClasses.has('composer-keyboard-follow'));
});

await check('a keyboard raised on the already-focused composer is detected from the shrink', async () => {
    const env = makeEnv({ withUi: true });
    env.ui.isMobile = true;
    env.ui._layoutHeight = 844;
    env.window.innerHeight = 844;
    const input = fakeComposer({ bottom: 830 });
    env.elements['user-input'] = input;
    env.document.activeElement = input;
    env.window.visualViewport = { height: 520, offsetTop: 0, scale: 1 };
    env.ui._updateViewportHeight();
    assert.equal(env.ui._composerKeyboardOpen, true);
    assert.equal(env.styleValues['--visual-viewport-height'], '520px');

    // pinch zoom shrinks the visual viewport too; that is not a keyboard
    const zoomed = makeEnv({ withUi: true });
    zoomed.ui.isMobile = true;
    zoomed.ui._layoutHeight = 844;
    zoomed.window.innerHeight = 844;
    zoomed.elements['user-input'] = input;
    zoomed.document.activeElement = input;
    zoomed.window.visualViewport = { height: 422, offsetTop: 0, scale: 2 };
    zoomed.ui._updateViewportHeight();
    assert.equal(zoomed.ui._composerKeyboardOpen, false);
});

await check('_translateY reads 2d and 3d computed transforms', async () => {
    const env = makeEnv({ withUi: true });
    assert.equal(env.ui._translateY('none'), 0);
    assert.equal(env.ui._translateY('matrix(1, 0, 0, 1, 0, -42.5)'), -42.5);
    assert.equal(env.ui._translateY('matrix3d(1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, -7, 0, 1)'), -7);
});

// a fake #messages: scrollTop clamps like a real scroll container's
function fakeMessages({ scrollHeight, clientHeight }) {
    const listeners = {};
    let top = 0;
    return {
        scrollHeight, clientHeight,
        get scrollTop() { return top; },
        set scrollTop(value) { top = Math.max(0, Math.min(value, this.scrollHeight - this.clientHeight)); },
        addEventListener(name, fn) { (listeners[name] ||= new Set()).add(fn); },
        removeEventListener(name, fn) { listeners[name]?.delete(fn); },
        fire(name) { for (const fn of [...(listeners[name] || [])]) { fn({ type: name }); } },
        listening(name) { return (listeners[name]?.size || 0) > 0; },
    };
}

await check('a newly opened chat stays at the bottom while its turns get their real heights', async () => {
    // replies the browser hasn't laid out yet count as 400px (content-visibility), so
    // the first scroll lands short of the bottom once they measure taller
    const el = fakeMessages({ scrollHeight: 2000, clientHeight: 600 });
    const env = makeEnv({ withUi: true, messagesEl: el });
    await env.ui.forceScrollToBottom();
    assert.equal(el.scrollTop, 1400, 'the first scroll reaches the estimated bottom');
    el.scrollHeight = 3500;
    await delay(30);
    assert.equal(el.scrollTop, 2900, 'the view follows the real bottom');
    el.scrollHeight = 3800;
    el.fire('load');
    assert.equal(el.scrollTop, 3200, 'an image loading in the chat keeps it at the bottom');
});

await check('pinning to the bottom lets go as soon as the user scrolls', async () => {
    const el = fakeMessages({ scrollHeight: 2000, clientHeight: 600 });
    const env = makeEnv({ withUi: true, messagesEl: el });
    await env.ui.forceScrollToBottom();
    el.fire('wheel');
    el.scrollHeight = 3500;
    await delay(30);
    assert.equal(el.scrollTop, 1400, 'the user keeps the position they scrolled to');
    assert.equal(el.listening('wheel') || el.listening('load'), false, 'its listeners are removed');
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

await check('a chat that moves between pages is never listed twice', async () => {
    const pages = [
        { messages: [{ id: 'a' }, { id: 'b' }], has_more: true },
        // 'b' was updated meanwhile and slid down to the next offset
        { messages: [{ id: 'b' }, { id: 'c' }], has_more: false },
    ];
    const { chat } = makeEnv({
        fetchImpl: async (url) => (url.startsWith('/api/chats/summary?') || url.startsWith('/api/chats?'))
            ? pages.shift() : null,
    });
    await chat.reloadChats();
    await chat.loadMoreChats();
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

await check('a collapsed date group still shows the open chat and unread results', async () => {
    const storage = {};
    const env = makeEnv({ storage });
    env.chat.toggleChatGroup('last-week');
    const group = {
        key: 'last-week',
        chats: [
            { id: 'a', metadata: {} },
            { id: 'b', metadata: { unread: true } },
            { id: 'c', metadata: {} },
        ],
    };
    env.chat.selectedChat = 'c';
    const shown = group.chats.filter(chat => env.chat.chatShownInGroup(group, chat)).map(chat => chat.id);
    assert.deepEqual(shown, ['b', 'c']);
    assert.equal(env.chat.groupShowsChats(group), true);

    env.chat.selectedChat = 'elsewhere';
    group.chats[1].metadata.unread = false;
    assert.equal(env.chat.groupShowsChats(group), false, 'nothing to keep: the section folds away');
});

await check('weekday date groups keep their key as days pass', () => {
    const formatSource = fs.readFileSync(path.join(__dirname, '..', 'channels', 'webui',
        'assets', 'js', 'utils', 'format.js'), 'utf8');
    // the heading of a chat from Wednesday 2026-12-02, as seen on another day
    const groupOn = (now) => {
        const ctx = {
            Math, isNaN,
            Date: class extends Date {
                constructor(...args) { super(...(args.length ? args : [now])); }
            },
        };
        vm.runInNewContext(`${formatSource}\nthis.chatListGroup = chatListGroup;`, ctx);
        return ctx.chatListGroup('2026-12-02T12:00:00');
    };
    const friday = groupOn('2026-12-04T12:00:00');
    const saturday = groupOn('2026-12-05T12:00:00');
    assert.equal(friday.label, saturday.label, 'both days show it under Wednesday');
    assert.equal(friday.key, saturday.key, 'Wednesday keeps one key, so its collapse stays put');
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
        'x-show="$store.chat.groupShowsChats(group, query)"',
        'x-show="$store.chat.chatShownInGroup(group, chat, query)"',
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
