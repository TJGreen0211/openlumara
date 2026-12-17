const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const runsSource = fs.readFileSync('channels/webui/assets/js/stores/runs.js', 'utf8');
const chatSource = fs.readFileSync('channels/webui/assets/js/stores/chat.js', 'utf8');
const wsSource = fs.readFileSync('channels/webui/assets/js/services/websockets.js', 'utf8');

const plain = value => JSON.parse(JSON.stringify(value));

function makeEnv() {
    const sent = [];
    const fetched = [];
    const recordings = [];
    const stores = {};
    let reactiveCalls = 0;
    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, setInterval, clearInterval,
        Promise, JSON, Math, Date, Map, Set, Object, Array, Number, String,
        document: {
            documentElement: { getAttribute: () => 'sid-test' },
            addEventListener() {}, visibilityState: 'visible', getElementById: () => null
        },
        window: {
            addEventListener() {},
            dispatchEvent(event) { recordings.push(['event', event.type]); },
            location: { protocol: 'http:', pathname: '/', host: 'localhost' },
            socket: { readyState: 1, send() {} }
        },
        WebSocket: { OPEN: 1, CONNECTING: 0, CLOSING: 2, CLOSED: 3 },
        navigator: {},
        CLIENT_ID: 'client-test',
        CustomEvent: class { constructor(type, init = {}) { this.type = type; this.detail = init.detail; } },
        AudioManager: { play() {}, playProcessingSound() {}, stopProcessingSound() {} },
        alert() {},
        requestAnimationFrame: cb => setTimeout(cb, 0),
        forceWsReconnect() { recordings.push(['reconnect']); },
        simpleSocketSend: async (data) => { sent.push(data); return true; },
        simpleApiFetch: async (url) => {
            fetched.push(url);
            if (url.startsWith('/api/chats/summary?')) {
                return { messages: [], has_more: false, categories: [], category_counts: {}, unread_counts: {} };
            }
            if (url.startsWith('/api/chats?')) { return { messages: [], has_more: false }; }
            if (url === '/api/chats/categories') { return []; }
            if (url === '/api/chats/category_counts') { return {}; }
            const match = url.match(/^\/api\/chat\/(.+)$/);
            const id = match ? decodeURIComponent(match[1]) : 'chat-a';
            return { id, category: 'general', token_usage: 0, turn_history: [] };
        },
        simpleApiPost: async () => ({})
    };
    context.Alpine = {
        store: name => stores[name],
        raw: value => value,
        reactive: value => { reactiveCalls++; return value; },
        nextTick: async () => {},
        effect() {}
    };
    stores.ui = {
        selectedChat: null,
        async scrollToBottom() {}, async forceScrollToBottom() {}, async scrollToTurn() {}
    };
    stores.notifications = { send(...args) { recordings.push(['notify', ...args]); }, maybeRequestPermission() {} };
    stores.artifact = {
        finalize(id) { recordings.push(['finalize', id]); },
        cancelRun(id) { recordings.push(['cancelArtifact', id]); },
        recordToolCall() {}, restoreFromHistory() {}, attachTarget: null
    };
    stores.speech = {
        noteSend() {}, runFinished(id, chatId) { recordings.push(['speech', id, chatId]); }
    };
    stores.system = { logs: [], async loadData() {}, check() {} };
    stores.update = { check() {} };
    stores.meets = { attendeesOpen: false, active: false };
    stores.voice = { isDictated: () => false };
    stores.upload = {
        byChat: {},
        get files() { return this.byChat[stores.chat?.selectedChat] || []; },
        filesFor(chatId) { return this.byChat[chatId] || []; },
        restoreFiles(chatId, files) { this.byChat[chatId] = [...(this.byChat[chatId] || []), ...files]; },
        clear(chatId) { delete this.byChat[chatId]; },
        readFileAsBase64: async () => ''
    };
    stores.settings = { settings: {} };

    vm.runInNewContext(
        `${runsSource}\n${chatSource}\n${wsSource}\n` +
        'this.RUNS_STORE = RUNS_STORE; this.CHAT_STORE = CHAT_STORE;' +
        'this.handleWebSocketMessage = handleWebSocketMessage;' +
        'this.requestStreamResync = requestStreamResync;',
        context
    );
    stores.runs = context.RUNS_STORE;
    stores.chat = context.CHAT_STORE;
    stores.chat.selectedChat = 'chat-a';

    const handle = (type, extra = {}) => context.handleWebSocketMessage({ type, ...extra });
    return { context, stores, runs: stores.runs, chat: stores.chat, sent, fetched, recordings, handle,
        reactiveCalls: () => reactiveCalls };
}

(async () => {

// run ids stay isolated per chat and duplicate ids are never enqueued twice
{
    const { runs, chat, handle, reactiveCalls } = makeEnv();
    chat.activateReactivity();
    assert.ok(reactiveCalls() > 0, 'per-chat state must be promoted through Alpine.reactive');
    const first = runs.beginSend({ run_id: 'run-1', chat_id: 'chat-a', content: 'hello' });
    const second = runs.beginSend({ run_id: 'run-2', chat_id: 'chat-a', content: 'again' });
    assert.equal(first.state, 'message_sending');
    assert.equal(second.state, 'queued');
    assert.deepEqual(plain(runs.queuedRunIds('chat-a')), ['run-2']);
    assert.equal(runs.beginSend({ run_id: 'run-1', chat_id: 'chat-a' }), null);

    await handle('run_queued', { run_id: 'run-1', chat_id: 'chat-a', position: 1 });
    assert.equal(runs.get('run-1').position, 1);
    assert.deepEqual(plain(runs.queuedRunIds('chat-a')), ['run-2', 'run-1']);
    await handle('run_started', { run_id: 'run-1', chat_id: 'chat-a' });
    assert.equal(runs.get('run-1').state, 'message_received');
    assert.deepEqual(plain(runs.activeRunIds('chat-a')), ['run-1']);
    assert.deepEqual(plain(runs.queuedRunIds('chat-a')), ['run-2']);

    // a foreign id must not be treated as this chat's run
    assert.equal(runs.get('run-2', 'chat-b'), null);
}

// one stream_complete finishes only its own run; the other chat stays busy
{
    const { runs, handle, recordings, chat } = makeEnv();
    runs.create('run-a', 'chat-a', 'message_received');
    runs.create('run-b', 'chat-b', 'message_received');
    await handle('turn_stream', {
        run_id: 'run-a', chat_id: 'chat-a', turn: { type: 'content', content: 'hi' }
    });
    assert.equal(runs.get('run-a').turn.messages[0].content, 'hi');
    assert.equal(runs.get('run-b').turn.messages.length, 0);

    await handle('stream_complete', { run_id: 'run-a', chat_id: 'chat-a', status: 'done' });
    assert.equal(runs.get('run-a').state, 'complete');
    assert.equal(runs.get('run-b').state, 'message_received');
    assert.equal(runs.isBusy('chat-b'), true);
    assert.deepEqual(plain(chat.turnsForChat('chat-b')), []);
    assert.ok(recordings.some(r => r[0] === 'finalize' && r[1] === 'run-a'));
}

// command results are turns, never runs and never a global unlock
{
    const { runs, handle, chat } = makeEnv();
    runs.create('run-a', 'chat-a', 'streaming');
    await handle('command_result', {
        run_id: 'cmd-1', chat_id: 'chat-b', command: '/hello', reply: 'world', is_cmd: true
    });
    const turn = chat.turnsForChat('chat-b').at(-1);
    assert.equal(turn.messages[0].content, 'world');
    assert.equal(turn.messages[0].is_cmd, true);
    assert.equal(runs.activeForChat('chat-b'), null);
    assert.equal(runs.isBusy('chat-a'), true);
}

// command results retire the local command run without touching other runs
{
    const { runs, handle } = makeEnv();
    runs.beginSend({ run_id: 'cmd-local', chat_id: 'chat-a', content: '/ping' });
    assert.equal(runs.isBusy('chat-a'), true);
    await handle('command_result', {
        run_id: 'cmd-local', chat_id: 'chat-a', command: '/ping', reply: 'pong!', is_cmd: true
    });
    assert.equal(runs.get('cmd-local').state, 'complete');
    assert.equal(runs.isBusy('chat-a'), false);
}

// pushes append to the chat that owns them, not the visible chat
{
    const { handle, chat } = makeEnv();
    await handle('push', { chat_id: 'chat-b', content: { role: 'assistant', content: 'reminder' } });
    assert.equal(chat.turnsForChat('chat-b').at(-1).messages[0].content, 'reminder');
    assert.equal(chat.turnsForChat('chat-a').length, 0);
}

// typed /stop resolves the active run by chat id and sends no chat message
{
    const { runs, chat, sent } = makeEnv();
    runs.beginSend({ run_id: 'run-a', chat_id: 'chat-a', content: 'first' });
    runs.create('run-b', 'chat-a', 'queued');
    runs.start('run-a', 'chat-a');
    await chat.send('/stop');
    const stop = sent.find(message => message.type === 'stop');
    assert.ok(stop);
    assert.deepEqual(plain(stop), { type: 'stop', run_id: 'run-a', chat_id: 'chat-a' });
    assert.equal(sent.some(message => message.type === 'user_message'), false);
    assert.equal(chat.user_input, '');
}

// reconnect snapshots upsert each run without touching other chats
{
    const { runs, handle, chat } = makeEnv();
    await handle('stream_resume', {
        runs: [
            { run_id: 'resume-a', chat_id: 'chat-a', status: 'running' },
            { run_id: 'resume-b', chat_id: 'chat-b', status: 'queued' }
        ]
    });
    assert.equal(runs.stateForChat('chat-a'), 'streaming');
    assert.equal(runs.stateForChat('chat-b'), 'queued');
    assert.deepEqual(plain(runs.queuedRunIds('chat-b')), ['resume-b']);

    // the implemented backend also sends one snapshot per run
    await handle('stream_resume', {
        run_id: 'resume-c', chat_id: 'chat-a', state: 'streaming', index: 7,
        turn: { messages: [{ type: 'content', content: 'partial' }] }
    });
    assert.equal(runs.get('resume-c').cutoffIndex, 7);
    assert.equal(runs.get('resume-c').turn.messages[0].content, 'partial');
    assert.equal(chat.selectedChat, 'chat-a');
}

// an explicit resync and a read-only reload by id do not move the view
{
    const { runs, handle, chat, sent, fetched } = makeEnv();
    runs.beginSend({ run_id: 'run-a', chat_id: 'chat-b', content: 'background' });
    await chat.reloadChat('chat-b');
    assert.equal(chat.selectedChat, 'chat-a');
    // the read carries a paging query (tail / from); the path is what matters
    assert.ok(fetched.some(url => url.split('?')[0] === '/api/chat/chat-b'));
    assert.ok(runs.isBusy('chat-b'));

    await handle('turn_stream', {
        run_id: 'run-a', chat_id: 'chat-b', turn: { type: 'content', content: 'short' }
    });
    handle('turn_delta', { run_id: 'run-a', chat_id: 'chat-b', key: 'content', offset: 10, append: 'x' });
    await new Promise(resolve => setImmediate(resolve));
    assert.ok(sent.some(message => message.type === 'resync'));
}

// handler chains are per chat: a slow reload for A cannot block B
{
    const { runs } = makeEnv();
    const order = [];
    const slow = runs.enqueue('chat-a', () => new Promise(resolve => setTimeout(resolve, 50)));
    const fast = runs.enqueue('chat-b', () => { order.push('b'); });
    await fast;
    assert.deepEqual(plain(order), ['b']);
    await slow;
}

// a queued run that started while the socket was down moves out of the queue
{
    const { runs, handle } = makeEnv();
    runs.create('queued-1', 'chat-a', 'queued');
    await handle('stream_resume', { run_id: 'queued-1', chat_id: 'chat-a', status: 'running' });
    assert.equal(runs.get('queued-1').state, 'streaming');
    assert.deepEqual(plain(runs.queuedRunIds('chat-a')), []);
    assert.deepEqual(plain(runs.activeRunIds('chat-a')), ['queued-1']);
}

// resync_complete retires local runs the server has forgotten
{
    const { runs, handle, recordings } = makeEnv();
    runs.create('ghost', 'chat-a', 'message_received');
    runs.create('live', 'chat-b', 'queued');
    runs.beginReconcile();
    await handle('stream_resume', { run_id: 'live', chat_id: 'chat-b', status: 'queued' });
    await handle('resync_complete');
    assert.equal(runs.get('ghost').state, 'cancelled');
    assert.equal(runs.get('live').state, 'queued');
    assert.ok(recordings.some(r => r[0] === 'cancelArtifact' && r[1] === 'ghost'));
}

// a message the server confirmed queuing is NOT given back on reconnect: it may
// have run and finished while the socket was down, so it's already in the chat
{
    const { runs, handle, chat } = makeEnv();
    runs.create('busy', 'chat-a', 'streaming');
    runs.beginSend({ run_id: 'second', chat_id: 'chat-a', content: 'follow-up' });
    await handle('run_queued', { run_id: 'second', chat_id: 'chat-a', position: 1 });
    runs.beginReconcile();
    await handle('resync_complete');
    assert.equal(runs.get('second').state, 'cancelled');
    assert.equal(chat.user_input, '');
}

// a server-queued message that then errors (never ran) is still given back
{
    const { runs, handle, chat } = makeEnv();
    runs.create('busy', 'chat-a', 'streaming');
    runs.beginSend({ run_id: 'q-err', chat_id: 'chat-a', content: 'retry me' });
    await handle('run_queued', { run_id: 'q-err', chat_id: 'chat-a', position: 1 });
    await handle('error', { error: 'Chat not found', run_id: 'q-err', chat_id: 'chat-a' });
    assert.equal(chat.user_input, 'retry me');
}

// attachments are dropped once the server has the message
{
    const { runs, handle } = makeEnv();
    const run = runs.beginSend({ run_id: 'with-file', chat_id: 'chat-a', content: 'pic' });
    run.attachments = [{ name: 'big.png' }];
    await handle('user_message_confirmed', { run_id: 'with-file', chat_id: 'chat-a', index: 0 });
    assert.equal(runs.get('with-file').attachments, null);
}

// cancelling an attachment-only queued send gives the files back too
{
    const { runs, handle, stores } = makeEnv();
    runs.create('busy', 'chat-a', 'streaming');
    const file = { name: 'only.png' };
    const run = runs.beginSend({ run_id: 'files-only', chat_id: 'chat-a', content: '' });
    run.attachments = [file];
    await handle('run_cancelled', { run_id: 'files-only', chat_id: 'chat-a', reason: 'stopped' });
    assert.equal(runs.get('files-only').state, 'cancelled');
    assert.deepEqual(stores.upload.filesFor('chat-a'), [file]);
}

// a send the server never saw (dead socket) gets its text back on reconcile, once
{
    const { runs, handle, chat } = makeEnv();
    runs.beginSend({ run_id: 'lost', chat_id: 'chat-a', content: 'my question' });
    runs.beginReconcile();
    await handle('resync_complete');
    assert.equal(runs.get('lost').state, 'cancelled');
    assert.equal(chat.user_input, 'my question');
    // a second terminal path (ack timer) must not duplicate it
    chat._checkSendAck('my question', 'lost', 'chat-a');
    assert.equal(chat.user_input, 'my question');
}

// reconcile waits for stream_resume events queued behind a slow chat chain
{
    const { runs, handle } = makeEnv();
    runs.create('slow-live', 'chat-b', 'streaming');
    runs.beginReconcile();
    runs.enqueue('chat-b', () => new Promise(resolve => setTimeout(resolve, 30)));
    runs.enqueue('chat-b', () => handle('stream_resume', { run_id: 'slow-live', chat_id: 'chat-b', status: 'running' }));
    await handle('resync_complete');
    assert.equal(runs.get('slow-live').state, 'streaming');
}

// a reconnect while resync_complete waits must not retire the newer socket's runs
{
    const { runs, handle } = makeEnv();
    runs.beginReconcile();
    let release;
    runs._chains.set('chat-a', new Promise(resolve => { release = resolve; }));
    const pending = handle('resync_complete');
    await new Promise(resolve => setTimeout(resolve, 0));
    runs.beginReconcile();
    const live = runs.create('new-live', 'chat-a', 'streaming');
    live._reconcileToken = runs._reconcileToken;
    release();
    await pending;
    assert.equal(runs.get('new-live').state, 'streaming');
    if (runs._reconcileTimer) {
        clearTimeout(runs._reconcileTimer);
        runs._reconcileTimer = null;
    }
}

// an unscoped error must not disarm other chats' send-ack timers; a scoped one
// rejected before the server took it gives the text and attachments back
{
    const { runs, handle, chat, stores } = makeEnv();
    chat._sendAckTimers['other'] = setTimeout(() => {}, 100000);
    await handle('error', { error: 'boom' });
    assert.ok(chat._sendAckTimers['other'], 'unscoped error cleared another run\'s ack timer');
    clearTimeout(chat._sendAckTimers['other']);

    const file = { name: 'big.bin' };
    const run = runs.beginSend({ run_id: 'too-big', chat_id: 'chat-a', content: 'see attached' });
    run.attachments = [file];
    await handle('error', { error: 'too large', run_id: 'too-big', chat_id: 'chat-a' });
    assert.equal(runs.get('too-big').state, 'error');
    assert.equal(runs.isBusy('chat-a'), false);
    assert.equal(chat.user_input, 'see attached');
    assert.deepEqual(stores.upload.filesFor('chat-a'), [file]);
}

// user_message_added / confirmed set the live run's history cutoff
{
    const { runs, handle } = makeEnv();
    runs.beginSend({ run_id: 'cut', chat_id: 'chat-a', content: 'x' });
    await handle('user_message_added', { run_id: 'cut', chat_id: 'chat-a', message: { index: 4 } });
    assert.equal(runs.get('cut').cutoffIndex, 4);
    await handle('user_message_confirmed', { run_id: 'cut', chat_id: 'chat-a', index: 5 });
    assert.equal(runs.get('cut').cutoffIndex, 5);
}

// a resume naming an id owned by another chat is skipped, not a crash
{
    const { runs } = makeEnv();
    runs.create('shared', 'chat-a', 'streaming');
    const touched = runs.upsertResume([{ run_id: 'shared', chat_id: 'chat-b', status: 'running' }]);
    assert.deepEqual(plain(touched), []);
}

// pruning finished runs never deletes one that was revived
{
    const { runs } = makeEnv();
    runs.create('revived', 'chat-a', 'streaming');
    runs.finish('revived', 'chat-a');
    runs.getOrCreate('revived', 'chat-a', 'streaming');
    for (let i = 0; i < 120; i++) {
        runs.create(`f${i}`, 'chat-b', 'streaming');
        runs.finish(`f${i}`, 'chat-b');
    }
    assert.ok(runs.get('revived'), 'live run was pruned');
    assert.equal(runs.get('f0'), null);
}

// temporary command bubbles can be retired after the reply has been shown
{
    const { chat, handle } = makeEnv();
    await handle('command_result', {
        run_id: 'cmd-expire', chat_id: 'chat-a', command: '/clear', reply: 'cleared', is_cmd: true
    });
    assert.ok(chat.turnsForChat('chat-a').some(t => t.first_message_index === 'cmd:cmd-expire'));
    chat.expireCommandTurn('chat-a', 'cmd-expire');
    assert.equal(chat.turnsForChat('chat-a').some(t => t.first_message_index === 'cmd:cmd-expire'), false);
}

// typed /stop leaves no text behind in the composer
{
    const { chat, runs, sent } = makeEnv();
    runs.beginSend({ run_id: 'run-stop', chat_id: 'chat-a', content: 'question' });
    runs.start('run-stop', 'chat-a');
    chat.user_input = '/stop';
    await chat.send('/stop');
    assert.equal(chat.user_input, '');
    assert.ok(sent.some(message => message.type === 'stop'));
    assert.equal(sent.some(message => message.type === 'user_message'), false);
}

// another tab or device made a chat: this one follows it and lists it, even when the
// sidebar already shows that chat's category
{
    const { chat, handle, fetched, recordings, context } = makeEnv();
    chat._setCategory('general', { followTab: false });
    chat.visibleChats = [{ id: 'chat-a', category: 'general' }];
    const fetch = context.simpleApiFetch;
    context.simpleApiFetch = async (url) => {
        if (url.startsWith('/api/chat/current')) {
            fetched.push(url);
            return { id: 'chat-new', category: 'general', token_usage: 0, turn_history: [] };
        }
        if (url.startsWith('/api/chats/summary?')) {
            fetched.push(url);
            return {
                messages: [{ id: 'chat-new', category: 'general' }, { id: 'chat-a', category: 'general' }],
                has_more: false, categories: ['general'], category_counts: {}, unread_counts: {},
            };
        }
        return fetch(url);
    };
    await handle('chat_switched', { id: 'chat-new', origin: 'other-tab' });
    assert.equal(chat.selectedChat, 'chat-new');
    assert.ok(fetched.some(url => url.startsWith('/api/chats/summary?')), 'the sidebar list is reloaded');
    assert.deepEqual(chat.visibleChats.map(c => c.id), ['chat-new', 'chat-a']);
    assert.ok(recordings.some(r => r[0] === 'event' && r[1] === 'chats-changed'), 'module panels hear of it');
}

// a chat deleted elsewhere leaves this tab's list, and the open one is replaced
{
    const { chat, handle, fetched } = makeEnv();
    await handle('chat_metadata_updated', { id: 'chat-b', deleted: true, origin: 'other-tab' });
    assert.equal(chat.selectedChat, 'chat-a', 'deleting another chat keeps this view');
    assert.ok(fetched.some(url => url.startsWith('/api/chats/summary?')), 'the list is reloaded');

    fetched.length = 0;
    await handle('chat_metadata_updated', { id: 'chat-a', deleted: true, origin: 'other-tab' });
    assert.ok(fetched.some(url => url.startsWith('/api/chat/current')), 'the open chat is replaced');
}

// a rename elsewhere updates the open chat's title; this tab's own echo is ignored
{
    const { chat, handle, fetched } = makeEnv();
    await handle('chat_metadata_updated', { id: 'chat-a', title: 'Renamed', origin: 'other-tab' });
    assert.equal(chat.chat.title, 'Renamed');
    fetched.length = 0;
    await handle('chat_metadata_updated', { id: 'chat-b', deleted: true, origin: 'client-test' });
    assert.deepEqual(fetched, [], 'its own change needs no reload');
}

// a scheduled reminder's push never notifies with its text: its scheduled_result does,
// with the title and status (other pushes still notify as before)
{
    const { handle, recordings, stores } = makeEnv();
    const results = [];
    stores.notifications.scheduledResult = data => { results.push(data); };
    await handle('push', { chat_id: 'chat-b', content: {
        role: 'assistant', content: 'Reminder: take the pills', _metadata: { scheduled: { job_id: 'j1' } } } });
    assert.ok(!recordings.some(r => r[0] === 'notify'), 'a scheduled push sends no notification of its own');
    await handle('push', { chat_id: 'chat-b', content: { role: 'assistant', content: 'module note' } });
    assert.ok(recordings.some(r => r[0] === 'notify' && r[1] === 'module note'), 'other pushes still notify');
    await handle('scheduled_result', { run_id: 'r1', chat_id: 'chat-b', title: 'Pills', status: 'done' });
    assert.equal(results.length, 1);
    assert.equal(results[0].run_id, 'r1');
}

console.log('run store: ok');
})().catch(e => { console.error(e); process.exit(1); });
