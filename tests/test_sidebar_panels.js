// standalone: node tests/test_sidebar_panels.js
// the sidebar's built-in tabs (channels/webui/assets/js/stores/chat.js and ui.js): Chats
// lists General and the user's own categories, Check-ins and Meetings their own
// category; the tab ($store.ui.sidebarTab, upstream's shell) and the chat store's panel
// follow each other, and a module's tab is left alone
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const chatSource = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'assets', 'js', 'stores', 'chat.js'), 'utf8');
const uiSource = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'assets', 'js', 'stores', 'ui.js'), 'utf8');

function makeEnv({ withUi = false, storage = {} } = {}) {
    const fetched = [];
    const posted = [];
    const chats = {
        'chat-w': { id: 'chat-w', category: 'work', turn_history: [] },
        'chat-c': { id: 'chat-c', category: 'Check-ins', turn_history: [], metadata: { scheduled_job: 'j1' } },
    };
    let current = 'chat-w';
    const stores = {};
    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, Promise, JSON, Math, Date, Map, Set, Object, Array, Number, String,
        document: { getElementById: () => null, querySelector: () => null },
        window: {},
        CLIENT_ID: 'client-test',
        requestAnimationFrame: cb => setTimeout(cb, 0),
        simpleApiFetch: async (url) => {
            fetched.push(url);
            if (url.startsWith('/api/chats?')) { return { messages: [], has_more: false }; }
            if (url === '/api/chats/categories') { return ['general', 'Check-ins', 'work']; }
            if (url === '/api/chats/category_counts') { return { general: 2, 'Check-ins': 1, work: 1 }; }
            if (url === '/api/chats/unread_counts') { return { 'Check-ins': 1, work: 2 }; }
            if (url.startsWith('/api/chat/current')) { return { ...chats[current] }; }
            const match = url.match(/^\/api\/chat\/(?:load\/)?([^?/]+)/);
            return match ? { ...chats[decodeURIComponent(match[1])] } : null;
        },
        simpleApiPost: async (url, body) => {
            posted.push([url, body]);
            if (url === '/api/chat/new') {
                chats['chat-new'] = { id: 'chat-new', category: body.category, turn_history: [] };
                current = 'chat-new';
            }
            return 'chat-new';
        },
    };
    context.Alpine = { store: name => stores[name], reactive: v => v, nextTick: async () => {} };
    stores.ui = { loadGreetingName() {}, shouldScroll: true, async forceScrollToBottom() {}, async scrollToBottom() {} };
    stores.runs = { activeRunIds: () => [], get: () => null, isBusy: () => false };
    stores.artifact = { restoreFromHistory() {} };
    let source = `${chatSource}\nthis.CHAT_STORE = CHAT_STORE;`;
    if (withUi) {
        // the real ui store (sidebar tab state) instead of the stub
        context.window = { innerWidth: 1280, innerHeight: 800 };
        context.localStorage = {
            getItem: (key) => (key in storage ? storage[key] : null),
            setItem: (key, value) => { storage[key] = String(value); },
            removeItem: (key) => { delete storage[key]; },
        };
        source += `\n${uiSource}\nthis.UI_STORE = UI_STORE;`;
    }
    vm.runInNewContext(source, context);
    stores.chat = context.CHAT_STORE;
    if (withUi) { stores.ui = context.UI_STORE; }
    return { chat: stores.chat, ui: stores.ui, storage, fetched, posted };
}

(async () => {

// the panel follows the selected category; the Chats panel remembers its category
{
    const { chat } = makeEnv();
    await chat.reloadCategories();
    assert.equal(chat.panel, 'chats');
    await chat.selectCategory('work');
    await chat.showPanel('checkins');
    assert.equal(chat.panel, 'checkins');
    assert.equal(chat.selectedCategory, 'Check-ins');
    await chat.showPanel('chats');
    assert.equal(chat.selectedCategory, 'work', 'Chats goes back to the category it showed');

    // the Chats menu offers General and the user's own categories only
    assert.deepEqual([...chat.chatCategories], ['general', 'work']);

    // unread results count toward the panel that lists them
    assert.equal(chat.panelUnread('checkins'), 1);
    assert.equal(chat.panelUnread('chats'), 2);
    assert.equal(chat.panelUnread('meetings'), 0);
}

// a Chats category that's gone (its last chat deleted) falls back to General
{
    const { chat } = makeEnv();
    await chat.reloadCategories();
    chat.selectedCategory = 'archive';
    await chat.showPanel('checkins');
    await chat.showPanel('chats');
    assert.equal(chat.selectedCategory, 'general');
}

// switching chats moves the sidebar to the chat's category; reloading the open
// chat leaves it on the panel the user went to
{
    const { chat } = makeEnv();
    await chat.loadChat('chat-c');
    assert.equal(chat.panel, 'checkins');
    await chat.showPanel('chats');
    assert.equal(chat.panel, 'chats');
    await chat.reloadChat('chat-c');
    assert.equal(chat.panel, 'chats', 'a reload must not pull the sidebar back to Check-ins');
    assert.equal(chat.selectedChat, 'chat-c');
}

// a new chat started while Check-ins is showing goes in the Chats panel's category
{
    const { chat, posted } = makeEnv();
    await chat.selectCategory('work');
    await chat.showPanel('checkins');
    await chat.newChat();
    assert.equal(posted.find(([url]) => url === '/api/chat/new')[1].category, 'work');
    assert.equal(chat.panel, 'chats');
    assert.equal(chat.selectedCategory, 'work');
}

// a built-in tab lists its category; clicking Chats goes back to the Chats category
{
    const { chat, ui, storage } = makeEnv({ withUi: true });
    await chat.reloadCategories();
    await chat.selectCategory('work');
    assert.equal(ui.sidebarTab, '');
    ui.setSidebarTab('checkins');
    await new Promise(r => setTimeout(r, 0));
    assert.equal(chat.selectedCategory, 'Check-ins');
    assert.equal(storage.sidebarTab, 'checkins');
    ui.setSidebarTab('');
    await new Promise(r => setTimeout(r, 0));
    assert.equal(chat.selectedCategory, 'work');
}

// switching to a chat moves the sidebar to its tab; a module's tab stays put
{
    const { chat, ui } = makeEnv({ withUi: true });
    await chat.loadChat('chat-c');
    assert.equal(ui.sidebarTab, 'checkins', 'a check-in chat shows the Check-ins tab');
    await chat.loadChat('chat-w');
    assert.equal(ui.sidebarTab, '');

    ui.setSidebarTab('calendar/agenda');
    await chat.loadChat('chat-c');
    assert.equal(ui.sidebarTab, 'calendar/agenda', 'a module tab is not pulled away');
    assert.equal(chat.panel, 'checkins');
    ui.setSidebarTab('checkins');
    assert.equal(ui.sidebarTab, 'checkins');
}

// choosing a tab unfolds a collapsed sidebar; both are restored from the last visit
{
    const { ui } = makeEnv({ withUi: true, storage: { sidebarCollapsed: 'true', sidebarTab: 'meetings' } });
    assert.equal(ui.sidebarCollapsed, true);
    assert.equal(ui.sidebarTab, 'meetings');
    ui.setSidebarTab('');
    assert.equal(ui.sidebarCollapsed, false);
}

console.log('sidebar panels: ok');

})().catch((err) => { console.error(err); process.exit(1); });
