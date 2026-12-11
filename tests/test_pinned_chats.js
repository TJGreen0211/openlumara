// standalone: node tests/test_pinned_chats.js
// Pinned chats: the Chats panel shows the selected category's pinned chats in a Pinned
// section above the date headings, in their own order, and never twice. The order changes
// by drag and drop or the row menu's Move up / Move down.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const assetDir = path.join(__dirname, '..', 'channels', 'webui', 'assets', 'js');
const chatSource = fs.readFileSync(path.join(assetDir, 'stores', 'chat.js'), 'utf8');
const formatSource = fs.readFileSync(path.join(assetDir, 'utils', 'format.js'), 'utf8');
const uploadSource = fs.readFileSync(path.join(assetDir, 'stores', 'upload.js'), 'utf8');
const sidebarSource = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'templates', 'sidebar.html'), 'utf8');
const indexSource = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'templates', 'index.html'), 'utf8');

const today = new Date().toISOString().slice(0, 19);
// values made inside the vm context have its own Array/Object prototypes
const plain = value => JSON.parse(JSON.stringify(value));

function makeEnv(summary, { failReloads = false } = {}) {
    const fetched = [];
    const posted = [];
    const stores = {};
    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
        Promise, JSON, Math, Date, Map, Set, Intl,
        Object, Array, Number, String, Boolean, RegExp, performance,
        document: { getElementById: () => null, querySelector: () => null, querySelectorAll: () => [] },
        window: { innerWidth: 1280, innerHeight: 800, addEventListener() {}, dispatchEvent() {} },
        CustomEvent: class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } },
        localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        CLIENT_ID: 'client-test',
        simpleApiFetch: async (url) => {
            fetched.push(url);
            if (failReloads) { throw new Error('offline'); }
            if (url.startsWith('/api/chats/summary?') || url.startsWith('/api/chats?')) {
                return typeof summary === 'function' ? summary() : summary;
            }
            return null;
        },
        simpleApiPost: async (url, body) => { posted.push([url, body]); return true; },
    };
    context.Alpine = { store: name => stores[name], reactive: v => v, raw: v => v, nextTick: async () => {} };
    stores.ui = { loadGreetingName() {}, shouldScroll: true };
    stores.runs = { activeRunIds: () => [], isBusy: () => false };
    vm.runInNewContext(`${formatSource}\n${chatSource}\n${uploadSource}\n`
        + 'this.CHAT_STORE = CHAT_STORE; this.UPLOAD_STORE = UPLOAD_STORE;', context);
    stores.chat = context.CHAT_STORE;
    stores.upload = context.UPLOAD_STORE;
    stores.chat.selectedCategory = 'general';
    return { chat: stores.chat, upload: stores.upload, window: context.window, fetched, posted };
}

const chat = (id, extra = {}) => ({ id, title: `Chat ${id}`, category: 'general', updated: today, ...extra });

const failures = [];
async function check(name, fn) {
    try {
        await fn();
        console.log(`ok - ${name}`);
    } catch (err) {
        failures.push(name);
        console.log(`not ok - ${name}\n  ${err.stack}`);
    }
}

(async () => {

await check('the sidebar asks for pages without pinned chats', async () => {
    const env = makeEnv({ messages: [], pinned: [], has_more: false, categories: ['general'] });
    await env.chat.reloadChats();
    assert.ok(env.fetched.every(url => url.includes('exclude_pinned=1')), env.fetched.join('\n'));
});

await check('pinned chats are a Pinned group above the date headings', async () => {
    const env = makeEnv({
        messages: [chat('a'), chat('b')],
        pinned: [chat('p2', { pinned: 0 }), chat('p1', { pinned: 1 }), chat('w', { category: 'work', pinned: 2 })],
        has_more: false, categories: ['general', 'work'],
    });
    await env.chat.reloadChats();
    const groups = env.chat.chatGroups();
    assert.equal(groups[0].key, 'pinned');
    assert.equal(groups[0].label, 'Pinned');
    assert.deepEqual(plain(groups[0].chats.map(c => c.id)), ['p2', 'p1'], 'own order, own category only');
    assert.deepEqual(plain(groups.slice(1).flatMap(g => g.chats.map(c => c.id))), ['a', 'b']);
});

await check('a pinned chat is never listed twice', async () => {
    const env = makeEnv({
        messages: [chat('a'), chat('p', { pinned: 0 })],
        pinned: [chat('p', { pinned: 0 })], has_more: false, categories: ['general'],
    });
    await env.chat.reloadChats();
    const ids = env.chat.chatGroups().flatMap(g => g.chats.map(c => c.id));
    assert.deepEqual(plain(ids), ['p', 'a']);
});

await check('a search filters the Pinned group too, and no matches hides it', async () => {
    const env = makeEnv({
        messages: [chat('a')], pinned: [chat('p', { title: 'Taxes', pinned: 0 })],
        has_more: false, categories: ['general'],
    });
    await env.chat.reloadChats();
    assert.equal(env.chat.chatGroups('tax')[0].key, 'pinned');
    assert.ok(!env.chat.chatGroups('chat a').some(g => g.key === 'pinned'));
});

await check('the open chat is found when it is pinned', async () => {
    const env = makeEnv({ messages: [], pinned: [chat('p', { pinned: 0 })], has_more: true, categories: ['general'] });
    await env.chat.reloadChats();
    assert.equal(env.chat.listedChat('p').id, 'p');
    // ensureChatVisible must not page through every chat looking for it
    env.fetched.length = 0;
    await env.chat.ensureChatVisible('p');
    assert.equal(env.fetched.length, 0);
});

await check('pinning shows the chat at the end of the Pinned group at once', async () => {
    let pinned = [chat('p', { pinned: 0 })];
    const env = makeEnv(() => ({ messages: [chat('a')], pinned, has_more: false, categories: ['general'] }));
    await env.chat.reloadChats();
    const pinning = env.chat.setPinned('a', true);
    assert.deepEqual(plain(env.chat.chatGroups()[0].chats.map(c => c.id)), ['p', 'a'], 'optimistic');
    pinned = [chat('p', { pinned: 0 }), chat('a', { pinned: 1 })];
    await pinning;
    assert.deepEqual(plain(env.posted[0]), ['/api/chat/pin/a', { pinned: true }]);
});

await check('unpinning takes it out of the Pinned group', async () => {
    const env = makeEnv({ messages: [], pinned: [chat('p', { pinned: 0 })], has_more: false, categories: ['general'] });
    await env.chat.reloadChats();
    const unpinning = env.chat.setPinned('p', false);
    assert.equal(env.chat.pinnedChats.length, 0);
    await unpinning;
    assert.deepEqual(plain(env.posted[0]), ['/api/chat/pin/p', { pinned: false }]);
});

await check('Move up / Move down swap neighbours and stop at the ends', async () => {
    const env = makeEnv({
        messages: [], has_more: false, categories: ['general'],
        pinned: [chat('x', { pinned: 0 }), chat('y', { pinned: 1 }), chat('z', { pinned: 2 })],
    });
    await env.chat.reloadChats();
    assert.equal(env.chat.canMovePinned('x', -1), false);
    assert.equal(env.chat.canMovePinned('z', 1), false);
    assert.equal(env.chat.canMovePinned('y', -1), true);
    await env.chat.movePinned('z', -1);
    assert.deepEqual(plain(env.posted[0]), ['/api/chats/pinned/order', { ids: ['x', 'z', 'y'] }]);
    assert.equal(await env.chat.movePinned('x', -1), false, 'nothing above the first');
    assert.equal(env.posted.length, 1);
});

await check('dropping a dragged pinned chat puts it before or after the target', async () => {
    const env = makeEnv({
        messages: [], has_more: false, categories: ['general'],
        pinned: [chat('x', { pinned: 0 }), chat('y', { pinned: 1 }), chat('z', { pinned: 2 })],
    });
    await env.chat.reloadChats();
    const rect = { top: 0, height: 40 };
    const over = (id, clientY) => env.chat.pinnedDragOver(
        { preventDefault() {}, clientY, currentTarget: { getBoundingClientRect: () => rect } }, id);

    env.chat.startChatDrag({ dataTransfer: { setData() {} } }, { id: 'z', pinned: 2 });
    over('x', 10);
    assert.deepEqual(plain(env.chat.pinnedDrag),
        { id: 'z', over: 'x', after: false, pinning: false });
    const drop = env.chat.dropPinned({ preventDefault() {} });
    assert.deepEqual(plain(env.chat.chatGroups()[0].chats.map(c => c.id)), ['z', 'x', 'y'], 'reordered at once');
    await drop;
    assert.deepEqual(plain(env.posted[0]), ['/api/chats/pinned/order', { ids: ['z', 'x', 'y'] }]);
    assert.equal(env.chat.pinnedDrag.id, null);

    env.chat.startChatDrag(null, { id: 'x', pinned: 1 });
    over('y', 30);
    await env.chat.dropPinned({ preventDefault() {} });
    assert.deepEqual(plain(env.posted[1]), ['/api/chats/pinned/order', { ids: ['y', 'x', 'z'] }]);
});

await check('a drop that changes nothing posts nothing', async () => {
    const env = makeEnv({
        messages: [], has_more: false, categories: ['general'],
        pinned: [chat('x', { pinned: 0 }), chat('y', { pinned: 1 })],
    });
    await env.chat.reloadChats();
    env.chat.startChatDrag(null, { id: 'x', pinned: 0 });
    env.chat.pinnedDragOver({ preventDefault() {}, clientY: 5,
        currentTarget: { getBoundingClientRect: () => ({ top: 0, height: 40 }) } }, 'y');
    await env.chat.dropPinned({ preventDefault() {} });
    assert.equal(env.posted.length, 0);
});

await check('a chat dropped anywhere but a pinned row stays unpinned', async () => {
    const env = makeEnv({ messages: [chat('a')], pinned: [], has_more: false, categories: ['general'] });
    await env.chat.reloadChats();
    env.chat.startChatDrag(null, env.chat.listedChat('a'));
    let prevented = false;
    env.chat.pinnedDragOver({ preventDefault() { prevented = true; } }, 'a');
    assert.equal(prevented, false, 'an unpinned row is no drop target');
    assert.equal(await env.chat.dropPinned({ preventDefault() {} }), false);
    assert.equal(env.posted.length, 0);
});

await check('dropping a chat on a pinned row pins it there', async () => {
    const env = makeEnv({
        messages: [chat('a')], has_more: false, categories: ['general'],
        pinned: [chat('x', { pinned: 0 }), chat('y', { pinned: 1 })],
    });
    await env.chat.reloadChats();
    env.chat.startChatDrag(null, env.chat.listedChat('a'));
    env.chat.pinnedDragOver({ preventDefault() {}, clientY: 30,
        currentTarget: { getBoundingClientRect: () => ({ top: 0, height: 40 }) } }, 'x');
    await env.chat.dropPinned({ preventDefault() {} });
    assert.deepEqual(plain(env.posted[1]), ['/api/chats/pinned/order', { ids: ['x', 'a', 'y'] }]);
});

await check('the template wires pinning, ordering and dragging', () => {
    for (const token of [
        "$store.chat.setPinned(chat.id, !$store.chat.isPinned(chat))",
        '$store.chat.movePinned(chat.id, -1)',
        '$store.chat.movePinned(chat.id, 1)',
        '$store.chat.startChatDrag($event, chat)',
        'class="action-btn item-pin-btn"',
        '@click.stop="$store.chat.setPinned(chat.id, !$store.chat.isPinned(chat))"',
        'class="chat-pin-badge"',
        '$store.chat.pinnedDragOver($event, chat.id)',
        '$store.chat.dropPinned($event)',
        '$store.chat.endPinnedDrag()',
        ":draggable=\"!query && !renaming && $store.chat.canDragChats() ? 'true' : 'false'\"",
    ]) {
        assert.ok(sidebarSource.includes(token), `sidebar.html is missing ${token}`);
    }
    assert.ok(!sidebarSource.includes('pin-drop-zone'), 'no "Drop to pin" zone in the list');
    // the chat window passes the event, so dragOver can tell a chat row from a file
    for (const token of [
        '@dragenter.prevent="$store.upload.dragEnter($event)"',
        '@dragover.prevent="$store.upload.dragOver($event)"',
    ]) {
        assert.ok(indexSource.includes(token), `index.html is missing ${token}`);
    }
});

await check('unpinning lists the chat under its date at once', async () => {
    const env = makeEnv({
        messages: [chat('new', { updated: '2026-12-11T10:00:00' }), chat('old', { updated: '2026-12-01T10:00:00' })],
        pinned: [chat('p', { pinned: 0, updated: '2026-12-05T10:00:00' })], has_more: false, categories: ['general'],
    });
    await env.chat.reloadChats();
    const unpinning = env.chat.setPinned('p', false);
    // before the request or the reload has landed
    assert.deepEqual(plain(env.chat.visibleChats.map(c => c.id)), ['new', 'p', 'old'], 'in date order');
    assert.equal(env.chat.isPinned(env.chat.listedChat('p')), false);
    await unpinning;
});

await check('a failed reload after a pin change never rejects', async () => {
    const env = makeEnv(null, { failReloads: true });
    env.chat.pinnedChats = [chat('p', { pinned: 0 })];
    assert.equal(await env.chat.setPinned('p', false), true, 'the pin change itself went through');
    env.chat.pinnedChats = [chat('x', { pinned: 0 }), chat('y', { pinned: 1 })];
    assert.equal(await env.chat.reorderPinned(['y', 'x']), true);
});

await check('date sections keep their ids when the Pinned section comes and goes', async () => {
    const env = makeEnv({ messages: [chat('a')], pinned: [], has_more: false, categories: ['general'] });
    await env.chat.reloadChats();
    const before = env.chat.chatGroups().map(g => g.id);
    env.chat.pinnedChats = [chat('p', { pinned: 0 })];
    const after = env.chat.chatGroups().map(g => g.id);
    assert.deepEqual(plain(after), ['pinned', ...before]);
});

await check('rows are draggable only with a mouse or pen', async () => {
    const env = makeEnv({ messages: [], pinned: [], has_more: false, categories: ['general'] });
    assert.equal(env.chat.canDragChats(), false, 'no matchMedia: no dragging');
    env.window.matchMedia = query => ({ matches: query === '(hover: hover) and (pointer: fine)' });
    assert.equal(env.chat.canDragChats(), true);
    env.window.matchMedia = () => ({ matches: false });
    assert.equal(env.chat.canDragChats(), false, 'touch: the pin button and Move up/down instead');
});

await check('a chat row dragged over the chat window is no upload', async () => {
    const env = makeEnv({ messages: [], pinned: [], has_more: false, categories: ['general'] });
    let prevented = false;
    const fileDrag = { dataTransfer: { types: ['Files'] }, preventDefault() { prevented = true; } };
    env.upload.dragEnter(fileDrag);
    assert.equal(env.upload.isDragging, true, 'a file drag shows the overlay');
    env.upload.dragOver(fileDrag);
    assert.ok(prevented);
    env.upload.dragCount = 0;

    env.chat.startChatDrag(null, chat('a'));
    env.upload.dragEnter({ dataTransfer: { types: ['text/plain'] } });
    assert.equal(env.upload.isDragging, false, 'no drop overlay for a chat row');
    env.chat.endPinnedDrag();
    // the chat window used to call dragOver() with no event, which threw
    env.upload.dragOver(undefined);
});

if (failures.length) {
    console.log(`\n${failures.length} failing pinned chat check${failures.length === 1 ? '' : 's'}`);
    process.exitCode = 1;
} else {
    console.log('pinned chats: ok');
}

})().catch((err) => { console.error(err); process.exit(1); });
