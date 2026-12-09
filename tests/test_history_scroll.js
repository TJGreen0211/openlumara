// standalone: node tests/test_history_scroll.js
// Scrolling up a long chat renders (or fetches) older turns above the view. The turn
// the user is looking at must stay where it is: older turns are measured at their real
// height before content-visibility can skip them, and the view is put back by that
// turn, not by the distance from the bottom.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const webui = path.join(__dirname, '..', 'channels', 'webui');
const chatSource = fs.readFileSync(path.join(webui, 'assets', 'js', 'stores', 'chat.js'), 'utf8');
const layoutOnceSource = fs.readFileSync(path.join(webui, 'assets', 'js', 'directives', 'layout_once.js'), 'utf8');
const cvCss = fs.readFileSync(path.join(webui, 'assets', 'css', 'base', 'content_visibility.css'), 'utf8');
const chatTemplate = fs.readFileSync(path.join(webui, 'templates', 'chat', 'index.html'), 'utf8');

// a #messages scroller laid out from a list of turn heights; turns before
// renderStart are display:none (0 tall), as in templates/chat/index.html
function fakeLayout({ clientHeight = 600 } = {}) {
    const layout = {
        turns: [],          // { key, height }
        renderStart: 0,
        below: 0,           // a streaming reply under the turns
        scrollWrites: 0,
    };
    let top = 0;
    const heightOf = i => (i >= layout.renderStart ? layout.turns[i].height : 0);
    const offsetOf = (i) => {
        let y = 0;
        for (let j = 0; j < i; j++) { y += heightOf(j); }
        return y;
    };
    const el = {
        clientHeight,
        get scrollHeight() { return offsetOf(layout.turns.length) + layout.below; },
        get scrollTop() { return top; },
        set scrollTop(value) {
            layout.scrollWrites++;
            top = Math.max(0, Math.min(value, this.scrollHeight - this.clientHeight));
        },
        getBoundingClientRect: () => ({ top: 0, bottom: clientHeight, height: clientHeight }),
        // a turn's node follows its turn (keyed x-for), wherever turns are added
        querySelectorAll: selector => (selector === '.turn' ? layout.turns.map(turn => ({
            get isConnected() { return layout.turns.includes(turn); },
            dataset: { turnKey: String(turn.key) },
            getBoundingClientRect: () => {
                const i = layout.turns.indexOf(turn);
                const y = offsetOf(i) - top;
                return { top: y, bottom: y + heightOf(i), height: heightOf(i) };
            },
        })) : []),
    };
    layout.el = el;
    // where a turn sits in the view, by key
    layout.viewOffset = key => {
        const i = layout.turns.findIndex(t => t.key === key);
        return offsetOf(i) - top;
    };
    // move the view without counting it as a restore
    layout.scrollTo = (value) => { el.scrollTop = value; layout.scrollWrites = 0; };
    return layout;
}

function makeEnv(layout, { onRender = () => {}, fetchImpl = null } = {}) {
    const stores = {};
    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
        Promise, JSON, Math, Date, Map, Set, Object, Array, Number, String, Boolean, RegExp,
        performance,
        document: {
            getElementById: id => (id === 'messages' ? layout.el : null),
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener() {},
        },
        window: { addEventListener() {}, dispatchEvent() {} },
        localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        requestAnimationFrame: cb => setTimeout(cb, 0),
        simpleApiFetch: fetchImpl || (async () => null),
        simpleApiPost: async () => null,
        CLIENT_ID: 'client-test',
    };
    context.Alpine = {
        store: name => stores[name],
        reactive: value => value,
        raw: value => value,
        // Alpine renders the store's changes before nextTick resolves
        nextTick: async () => { onRender(stores.chat); },
    };
    stores.ui = { shouldScroll: false };
    stores.artifact = { restoreFromHistory() {} };
    vm.runInNewContext(`${chatSource}\nthis.CHAT_STORE = CHAT_STORE;`, context);
    stores.chat = context.CHAT_STORE;
    return { chat: stores.chat, ui: stores.ui, chatState: context.chatState };
}

// 50 turns on hand, the newest 30 rendered, the view near the top of what's rendered
function pagedChat(layout, options = {}) {
    for (let i = 0; i < 50; i++) { layout.turns.push({ key: i, height: 150 + (i * 37) % 200 }); }
    const env = makeEnv(layout, {
        ...options,
        onRender: (chat) => {
            layout.renderStart = chat.renderStart;
            options.onRender?.(chat);
        },
    });
    env.chat.selectedChat = 'c1';
    env.chat.turnHistory = layout.turns.map(t => ({ first_message_index: t.key, role: 'user', messages: [] }));
    env.chat.renderStart = 20;
    layout.renderStart = 20;
    env.chat._historyPaging = true;
    layout.scrollTo(130);
    return env;
}

const tests = [];
const test = (name, fn) => tests.push([name, fn]);

test('the turn in view stays put when older turns render above it', async () => {
    const layout = fakeLayout();
    const { chat } = pagedChat(layout);
    const before = layout.viewOffset(20);

    await chat.renderOlderTurns();

    assert.equal(layout.renderStart, 0);
    assert.equal(layout.viewOffset(20), before);
});

test('a reply growing below while older turns render does not move the view', async () => {
    // the old restore kept the distance from the bottom, so growth below threw the view down
    const layout = fakeLayout();
    const { chat } = pagedChat(layout, { onRender: () => { layout.below += 500; } });
    const before = layout.viewOffset(20);

    await chat.renderOlderTurns();

    assert.equal(layout.viewOffset(20), before);
});

test('the view is left alone when the browser already anchored it', async () => {
    // Chrome and Firefox keep the view in place themselves; writing scrollTop again
    // would cut an in-flight fling short
    const layout = fakeLayout();
    let anchoredTop = null;
    const { chat } = pagedChat(layout, {
        onRender: () => {
            // what scroll anchoring does: shift scrollTop by the height added above
            let added = 0;
            for (let i = 0; i < 20; i++) { added += layout.turns[i].height; }
            layout.scrollTo(130 + added);
            anchoredTop = layout.el.scrollTop;
        },
    });

    await chat.renderOlderTurns();

    assert.equal(layout.scrollWrites, 0);
    assert.equal(layout.el.scrollTop, anchoredTop);
});

test('a jump to the bottom during the render stays at the bottom', async () => {
    const layout = fakeLayout();
    const { chat, ui } = pagedChat(layout, { onRender: () => { ui.shouldScroll = true; } });

    await chat.renderOlderTurns();

    assert.equal(layout.el.scrollTop, layout.el.scrollHeight - layout.el.clientHeight);
});

test('turns fetched from the server appear above without moving the view', async () => {
    const layout = fakeLayout();
    for (let i = 20; i < 40; i++) { layout.turns.push({ key: i, height: 200 }); }
    const older = Array.from({ length: 20 }, (_, i) => ({ key: i, height: 120 + i * 11 }));
    const env = makeEnv(layout, {
        fetchImpl: async (url) => {
            assert.match(url, /\/api\/chat\/c1\/turns\?before=20&limit=20/);
            return { turns: older.map(t => ({ first_message_index: t.key, role: 'user', messages: [] })), turn_offset: 0 };
        },
        onRender: () => { layout.turns = [...older, ...layout.turns.filter(t => t.key >= 20)]; },
    });
    const { chat, chatState } = env;
    chat.selectedChat = 'c1';
    chat.turnHistory = layout.turns.map(t => ({ first_message_index: t.key, role: 'user', messages: [] }));
    chat.renderStart = 0;
    chatState('c1').turnOffset = 20;
    chat._historyPaging = true;
    layout.scrollTo(90);
    const before = layout.viewOffset(20);

    await chat.renderOlderTurns();

    assert.equal(chat.turnHistory.length, 40);
    assert.equal(layout.viewOffset(20), before);
});


test('a reply is laid out once at its real size before content-visibility may skip it', () => {
    // the template marks every history reply, the CSS lays a marked one out, and the
    // directive unmarks it once it has had a real size
    assert.match(chatTemplate, /class="message assistant cv-measure" x-init="layoutOnce\(\$el\)"/);
    assert.match(cvCss, /\.turn \.message\.assistant\.cv-measure\s*\{\s*content-visibility:\s*visible;/);

    const observers = [];
    const frames = [];
    const context = {
        ResizeObserver: class {
            constructor(cb) { this.cb = cb; this.connected = true; observers.push(this); }
            observe() {}
            disconnect() { this.connected = false; }
        },
        requestAnimationFrame: cb => frames.push(cb),
    };
    vm.runInNewContext(`${layoutOnceSource}\nthis.layoutOnce = layoutOnce;`, context);
    const classes = new Set(['message', 'assistant', 'cv-measure']);
    context.layoutOnce({ classList: { remove: name => classes.delete(name) } });
    const [observer] = observers;

    // a hidden chat reports no size: still waiting
    observer.cb([{ contentRect: { height: 0 } }]);
    assert.equal(frames.length, 0);
    assert.ok(observer.connected);

    // laid out: the class goes in the next frame, after the size is remembered
    observer.cb([{ contentRect: { height: 240 } }]);
    assert.ok(!observer.connected);
    assert.ok(classes.has('cv-measure'));
    frames.shift()();
    assert.ok(!classes.has('cv-measure'));
});

(async () => {
    let failed = 0;
    for (const [name, fn] of tests) {
        try {
            await fn();
            console.log(`ok - ${name}`);
        } catch (e) {
            failed++;
            console.log(`FAIL - ${name}\n${e.stack}`);
        }
    }
    if (failed) { process.exit(1); }
})();
