// Restarting from Settings (switching a module or channel on or off):
// - system.restart() treats the request dying with the server as expected (upstream fe12bcfa);
//   the page used to show "JSON.parse: unexpected character" from the server's plain-text 500
// - the page reloads once the socket opens again after a restart it asked for, so the
//   switched modules' pages and assets load; any other reconnect doesn't reload
// Run: node tests\test_restart_reload.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const systemSource = fs.readFileSync('channels/webui/assets/js/stores/system.js', 'utf8');
const wsSource = fs.readFileSync('channels/webui/assets/js/services/websockets.js', 'utf8');

function makeSystem({ post, socketState }) {
    const context = {
        console: { log() {}, warn() {}, error() {} },
        window: { socket: socketState === undefined ? null : { readyState: socketState } },
        WebSocket: { OPEN: 1, CLOSED: 3 },
        simpleApiPost: post,
        simpleApiFetch: async () => ({}),
        localStorage: { getItem: () => null, setItem() {} },
        Alpine: { store: () => ({}) },
    };
    vm.runInNewContext(`${systemSource}\nthis.SYSTEM_STORE = SYSTEM_STORE;`, context);
    return context.SYSTEM_STORE;
}

function makeSockets(stores) {
    const sockets = [];
    const reloads = [];
    class FakeSocket {
        constructor() { this.readyState = 0; sockets.push(this); }
        send() {}
        close() {}
    }
    FakeSocket.OPEN = 1; FakeSocket.CONNECTING = 0; FakeSocket.CLOSING = 2; FakeSocket.CLOSED = 3;
    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, setInterval, clearInterval, Promise, JSON, Date, Math,
        document: { addEventListener() {}, visibilityState: 'visible', documentElement: { getAttribute: () => '' } },
        window: {
            addEventListener() {}, dispatchEvent() {},
            location: { protocol: 'http:', pathname: '/', host: 'localhost', reload() { reloads.push(1); } },
        },
        navigator: {},
        WebSocket: FakeSocket,
        CustomEvent: class { constructor(type) { this.type = type; } },
        fetch: async () => ({ ok: true, status: 200 }),
        simpleSocketSend: async () => true,
        Alpine: { store: name => stores[name] },
    };
    vm.runInNewContext(`${wsSource}\nthis.connectWebSocket = connectWebSocket;`, context);
    return { context, sockets, reloads };
}

(async () => {

// the request dies with the server (a plain-text 500, or no answer): the overlay stays up
{
    const system = makeSystem({
        post: async () => { throw new SyntaxError('JSON.parse: unexpected character at line 1 column 1'); },
        socketState: 3,
    });
    await system.restart('Restarting the server to apply your changes..');
    assert.equal(system.restarting, true);
    assert.equal(system.message, 'Restarting the server to apply your changes..');
}

// the request failed but the server is still up: a real failure, shown
{
    const system = makeSystem({ post: async () => { throw 'Unauthorized'; }, socketState: 1 });
    await system.restart();
    assert.equal(system.restarting, false);
    assert.equal(system.message, 'Unauthorized');
}

// the server answered: it goes down next, so the overlay stays up for the reconnect
{
    const system = makeSystem({ post: async () => ({}), socketState: 1 });
    await system.restart();
    assert.equal(system.restarting, true);
}

// a reconnect after a restart this page asked for reloads it; the first open and other
// reconnects don't
{
    const stores = {
        system: { restarting: false },
        ui: {},
        runs: { beginReconcile() {} },
        chat: { async reloadChat() {} },
        // a reconnect reloads the user's scheduled jobs and approvals; failing to doesn't
        // stop the reload after a restart
        schedule: { loads: 0, async load() { this.loads++; throw new Error('offline'); } },
    };
    const { context, sockets, reloads } = makeSockets(stores);

    context.connectWebSocket();
    sockets[0].readyState = 1;
    await sockets[0].onopen();
    assert.equal(reloads.length, 0, 'the first open is page load, not a restart');
    assert.equal(stores.schedule.loads, 0);

    // a plain reconnect (network blip, or a restart from elsewhere): no reload
    context.connectWebSocket();
    sockets[1].readyState = 1;
    await sockets[1].onopen();
    assert.equal(reloads.length, 0);
    assert.equal(stores.schedule.loads, 1);

    stores.system.restarting = true;
    context.connectWebSocket();
    sockets[2].readyState = 1;
    await sockets[2].onopen();
    assert.equal(reloads.length, 1);
}

// the restart failed after the server answered: it never went down, so no reconnect will come.
// the server says so over the socket, which takes the overlay down and shows why
{
    const notices = [];
    const stores = {
        system: { restarting: true, message: 'Restarting server..' },
        ui: { notify(message) { notices.push(message); } },
        // messages are handled through the runs store's queue: run them straight away
        runs: { beginReconcile() {}, enqueue(chatId, handle) { return handle(); } },
        chat: { async reloadChat() {}, selectedChat: null },
    };
    const { context, sockets, reloads } = makeSockets(stores);
    context.connectWebSocket();
    sockets[0].readyState = 1;
    await sockets[0].onopen();
    await sockets[0].onmessage({
        data: JSON.stringify({ type: 'restart_failed', message: "The server couldn't restart: boom" }),
    });
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.equal(stores.system.restarting, false);
    assert.equal(stores.system.message, "The server couldn't restart: boom");
    assert.deepEqual(notices, ["The server couldn't restart: boom"]);
    assert.equal(reloads.length, 0);
}

console.log('restart reload: ok');
// the socket heartbeat's interval would keep node running
process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
