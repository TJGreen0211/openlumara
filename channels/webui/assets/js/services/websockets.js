let wsSocket = null;
let isWsConnected = false;
let wsReconnecting = false;
let wsReconnectTimer = null;
// exponential backoff for reconnects: a down server used to be hammered with
// a fresh connection attempt every second forever
let wsReconnectDelay = 1000;
const WS_RECONNECT_MAX_DELAY = 30000;

// a handshake that never completes (flaky mobile network) would otherwise sit in
// CONNECTING forever, and scheduleWsReconnect() refuses to run while it does
const WS_CONNECT_TIMEOUT = 10000;

// app-level heartbeat. browsers answer protocol pings without telling the page,
// and never time out a half-open socket themselves (iOS resuming a backgrounded
// tab is the classic case: readyState says OPEN but nothing ever arrives)
const WS_HEARTBEAT_INTERVAL = 25000;
const WS_PONG_TIMEOUT = 5000;
let wsHeartbeatTimer = null;
let wsPongTimer = null;
let wsPingId = 0;

// messages that must not be lost to a dropped connection (see queueSocketSend);
// sent in order as soon as the socket is open again
let sendQueue = [];

// handshakes that failed in a row: a reverse proxy can turn the server's 4001
// into a bare failure, so after a few we check whether the session is still valid
let wsFailedAttempts = 0;

// whether a connection has opened before (a later open is a reconnect)
let wsHasOpened = false;

async function connectWebSocket() {
    // a new connection attempt starts: re-arm the onclose/onerror guards
    wsReconnecting = false;
    clearTimeout(wsReconnectTimer);
    wsReconnectTimer = null;

    const wsProtocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';

    const pathname = `${window.location.pathname || '/'}`;
    const pathBase = pathname.endsWith('/') ? pathname.slice(0, -1) : pathname;
    const wsPath = `${pathBase === '' ? '' : pathBase}/ws`;
    const wsUrl = `${wsProtocol}//${window.location.host}${wsPath}`;

    try {
        wsSocket = new WebSocket(wsUrl);

        // store a global reference of it
        window.socket = wsSocket;
    } catch (e) {
        await scheduleWsReconnect();
        return;
    }

    const thisSocket = wsSocket;

    const connectTimer = setTimeout(() => {
        if (thisSocket === wsSocket && thisSocket.readyState === WebSocket.CONNECTING) {
            console.log('WebSocket handshake timed out');
            forceWsReconnect();
        }
    }, WS_CONNECT_TIMEOUT);

    wsSocket.onopen = async () => {
        clearTimeout(connectTimer);
        console.log('WebSocket connected');

        // the server is back from a restart this page asked for (Settings, after
        // switching a module or channel): reload, so the switched modules' pages
        // and assets load (upstream fe12bcfa). fork: only then, not after any
        // outage, which the stale-tab refresh toast handles without losing a draft
        if (wsHasOpened && Alpine.store('system').restarting) {
            window.location.reload();
            return;
        }

        Alpine.store('ui').connectionState = 'connected';
        isWsConnected = true;
        wsReconnecting = false;
        wsReconnectDelay = 1000;
        wsFailedAttempts = 0;
        startWsHeartbeat();
        flushSendQueue();

        // runs survive a dropped socket. the backend sends a snapshot for every
        // owned run on connect and answers an explicit resync after a reconnect;
        // neither may cancel runs in other chats.
        if (wsHasOpened) {
            Alpine.store('runs').beginReconcile();
            requestStreamResync();
            await Alpine.store("chat").reloadChat();
            // fork: a scheduled run may have asked for (or lost) the user's OK meanwhile.
            // never let it stop the rest of the reconnect (the reload after a restart)
            try {
                await Alpine.store('schedule')?.load();
            } catch (err) {
                console.warn('schedule reload after reconnect failed', err);
            }
            window.dispatchEvent(new CustomEvent('schedule-updated'));
        }
        wsHasOpened = true;
    };

    wsSocket.onmessage = async (event) => {
        try {
            const data = JSON.parse(event.data);
            if (data.type === 'pong') {
                clearTimeout(wsPongTimer);
                wsPongTimer = null;
                return;
            }
            enqueueWsMessage(data);
        } catch (e) {
            console.error('Error parsing WebSocket message:', e);
        }
    };

    wsSocket.onclose = async (event) => {
        clearTimeout(connectTimer);
        // a stale socket closing after a newer one was created must not
        // clobber the live reference or schedule a parallel connection
        if (thisSocket !== wsSocket) {
            return;
        }
        if (!wsReconnecting) {
            console.log('WebSocket disconnected:', event.code, event.reason);
            markWsDisconnected();

            if (event.code === 4001) {
                // logged out / session expired: retrying can never succeed
                window.location.href = '/login';
                return;
            }
            if (event.code === 1006 && ++wsFailedAttempts >= 3 && await sessionExpired()) {
                window.location.href = '/login';
                return;
            }

            await scheduleWsReconnect();
        }
    };

    wsSocket.onerror = async (error) => {
        if (!wsReconnecting) {
            console.error('WebSocket error:', error);
        }
    };
}

async function sessionExpired() {
    // true only for a definite 401; a network failure is not an expired session
    try {
        // tail=1: only the status matters, not the chat's whole history
        const response = await fetch('/api/chat/current?tail=1', { cache: 'no-store' });
        return response.status === 401;
    } catch (e) {
        return false;
    }
}

function queueSocketSend(data) {
    /*
     * like simpleSocketSend, but if the socket is down the message waits in
     * sendQueue and goes out on reconnect instead of being dropped (a meeting
     * transcript must survive the phone having locked its screen)
     */
    if (wsSocket && wsSocket.readyState === WebSocket.OPEN) {
        try {
            wsSocket.send(JSON.stringify(data));
            return true;
        } catch (e) {}
    }
    console.log(`WebSocket is down, queued '${data.type}' until it reconnects`);
    sendQueue.push(data);
    checkWsConnection();
    return false;
}

function flushSendQueue() {
    while (sendQueue.length && wsSocket && wsSocket.readyState === WebSocket.OPEN) {
        try {
            wsSocket.send(JSON.stringify(sendQueue[0]));
        } catch (e) {
            return;
        }
        sendQueue.shift();
    }
}

function markWsDisconnected() {
    stopWsHeartbeat();
    wsSocket = null;
    window.socket = null;
    isWsConnected = false;

    Alpine.store('ui').connectionState = 'disconnected';
    // runs keep going on the server; stream_resume restores each turn by run id
}

function forceWsReconnect() {
    /*
     * drop the current socket and reconnect right away. close() on a dead
     * socket starts a close handshake the server never answers, so onclose
     * can take a minute or more (Safari) - detach it instead of waiting
     */
    const old = wsSocket;
    if (old) {
        old.onopen = old.onmessage = old.onclose = old.onerror = null;
        try { old.close(); } catch (e) {}
        markWsDisconnected();
    }
    wsReconnectDelay = 1000;
    connectWebSocket();
}

function startWsHeartbeat() {
    stopWsHeartbeat();
    wsHeartbeatTimer = setInterval(() => {
        // background tabs get their timers throttled anyway; the wake
        // handlers below check the socket the moment the page is visible
        if (document.visibilityState === 'visible') {
            pingWs();
        }
    }, WS_HEARTBEAT_INTERVAL);
}

function stopWsHeartbeat() {
    clearInterval(wsHeartbeatTimer);
    clearTimeout(wsPongTimer);
    wsHeartbeatTimer = null;
    wsPongTimer = null;
}

function pingWs(timeout = WS_PONG_TIMEOUT) {
    if (!wsSocket || wsSocket.readyState !== WebSocket.OPEN || wsPongTimer) {
        return;
    }
    const id = ++wsPingId;
    try {
        wsSocket.send(JSON.stringify({ type: 'ping', id: id }));
    } catch (e) {
        forceWsReconnect();
        return;
    }
    wsPongTimer = setTimeout(() => {
        wsPongTimer = null;
        console.log('WebSocket heartbeat missed, reconnecting');
        forceWsReconnect();
    }, timeout);
}

function checkWsConnection() {
    /*
     * the page came back (tab shown, restored from the back/forward cache, or
     * the network returned). don't wait out a backed-off reconnect timer that
     * may also have been frozen while the page was hidden
     */
    wsReconnectDelay = 1000;
    if (!wsSocket || wsSocket.readyState === WebSocket.CLOSED || wsSocket.readyState === WebSocket.CLOSING) {
        forceWsReconnect();
    } else if (wsSocket.readyState === WebSocket.OPEN) {
        // probably fine, but a resumed iOS page can hold a half-open socket
        pingWs(3000);
    }
    // CONNECTING: the handshake timeout covers it
}

document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
        checkWsConnection();
    }
});
window.addEventListener('pageshow', (event) => {
    if (event.persisted) {
        checkWsConnection();
    }
});
window.addEventListener('online', checkWsConnection);

async function scheduleWsReconnect() {
    // guard against onclose/onerror of the same socket stacking attempts;
    // cleared at the start of the next connectWebSocket()
    if (wsReconnecting) {
        return;
    }
    // a live connection already exists (an older socket's onclose must not
    // spawn a second one alongside it)
    if (window.socket && (window.socket.readyState === WebSocket.OPEN || window.socket.readyState === WebSocket.CONNECTING)) {
        return;
    }
    wsReconnecting = true;

    const delay = wsReconnectDelay;
    wsReconnectDelay = Math.min(wsReconnectDelay * 2, WS_RECONNECT_MAX_DELAY);

    console.log(`attempting to reconnect to websocket in ${delay}ms..`);
    wsReconnectTimer = setTimeout(function () {
        connectWebSocket();
    }, delay);
}

/*
 * events for one chat run one at a time, in arrival order. a slow reload in
 * chat A must not hold up a stream event in chat B, so each chat has its own
 * chain; events without a chat id (ready, log, shutdown) use the global chain.
 */
const WS_HANDLER_TIMEOUT = 15000;

function enqueueWsMessage(data) {
    Alpine.store('runs').enqueue(data.chat_id || null, () => {
        let timer;
        const timeout = new Promise((resolve) => {
            timer = setTimeout(() => {
                console.warn(`WebSocket handler for '${data.type}' is taking too long, moving on`);
                resolve();
            }, WS_HANDLER_TIMEOUT);
        });
        const handled = handleWebSocketMessage(data).catch((e) => {
            console.error(`Error handling WebSocket message '${data.type}':`, e);
        });
        return Promise.race([handled, timeout]).finally(() => clearTimeout(timer));
    });
}

async function handleWebSocketMessage(data) {
    const runs = Alpine.store("runs");
    const chat = Alpine.store("chat");
    const ui = Alpine.store('ui');
    const chatId = data.chat_id || null;
    const runId = data.run_id || null;
    const visible = !!chatId && chatId === chat.selectedChat;

    if (data.type != 'token' && data.type != "turn_stream" && data.type != "turn_delta") {
        console.log(data);
    }

    switch (data.type) {
        case "sync_state":
            // legacy no-op; the backend now sends whole turn segments
            break;

        case "resync_complete": {
            resyncRequested = false;
            const reconcileToken = runs.currentReconcileToken();
            // the stream_resume snapshots before this ack are queued on their own
            // chats' chains; let them land first or their runs get retired
            await runs.whenChatsIdle();
            // runs the server no longer owns are gone: drop their pending previews
            // (waiting for the chat chains above makes a false retirement unlikely)
            // a reconnect during the wait must not let this stale ack retire runs
            // owned by the newer socket
            for (const retired of runs.finishReconcile(reconcileToken)) {
                Alpine.store('artifact').cancelRun(retired);
            }
            break;
        }

        case "run_queued": {
            const run = runs.queue(runId, chatId, data.position);
            chat._clearSendAck(runId, chatId);
            if (run && visible) { await scrollForMessage(run, ui); }
            break;
        }

        case "run_started":
            runs.start(runId, chatId);
            break;

        case "run_cancelled": {
            const existing = runs.get(runId, chatId);
            const wasQueued = existing?.state === 'queued';
            const run = runs.cancel(runId, chatId, data.reason);
            chat._clearSendAck(runId, chatId);
            Alpine.store('artifact').cancelRun(runId);
            // a queued run never reached the backend: give its text and files back
            if (wasQueued && run) { chat.restoreRunInput(run); }
            await chat.reloadChat(chatId);
            if (visible) { await ui.forceScrollToBottom(); }
            break;
        }

        case "command_result": {
            // commands are their own turn, not a run: never touch another run's
            // state or a global "streaming" flag here
            chat._clearSendAck(runId, chatId);
            runs.finish(runId, chatId);
            chat.addCommandTurn(chatId, data);
            await Promise.all([chat.reloadChat(chatId), chat.reloadChats()]);
            setTimeout(() => chat.expireCommandTurn(chatId, runId), 1500);
            if (visible) { await ui.scrollToBottom(); }
            break;
        }

        case "stream_resume": {
            // a reconnecting tab receives one snapshot per owned run; older
            // servers may send the whole set as a `runs` array instead
            const entries = Array.isArray(data.runs) ? data.runs : [{
                run_id: runId, chat_id: chatId, status: data.status || data.state,
            }];
            const touched = runs.upsertResume(entries);
            resyncRequested = false;
            const ids = new Set();
            for (const run of touched) {
                chat._clearSendAck(run.run_id, run.chat_id);
                ids.add(run.chat_id);
                if (!Array.isArray(data.runs) && data.turn) {
                    const turn = runs.ensureTurn(run);
                    turn.messages = data.turn.messages?.length ? data.turn.messages : [];
                    turn.first_message_index = data.turn.first_message_index;
                    run.cutoffIndex = data.index ?? null;
                    run.state = data.state || run.state;
                }
            }
            await Promise.all([...ids].map(id => chat.reloadChat(id)));
            if (visible) { await ui.scrollToBottom(); }
            break;
        }

        case "user_message_added": {
            chat._clearSendAck(runId, chatId);
            const run = runs.ack(runId, chatId);
            // history at/after this index belongs to the live bubble: without the
            // cutoff, a reload mid-run (switching back to this chat, a /command,
            // a push) shows the run's tool steps twice
            const index = data.index ?? data.message?.index;
            if (run && typeof index === 'number') { run.cutoffIndex = index; }
            await chat.reloadChat(chatId, { follow: false });
            // its attachments were saved into the chat's files: refresh a files tab already loaded
            Alpine.store('artifact')?.refreshFiles?.(chatId, { load: false });
            // the history shows the message now: drop the stand-in shown while compressing
            if (run) { run.userMessageAdded = true; }
            if (visible) { await scrollForMessage(run, ui); }
            break;
        }

        case "user_message_confirmed": {
            chat._clearSendAck(runId, chatId);
            const run = runs.get(runId, chatId) || runs.create(runId, chatId, 'message_received');
            if (run) {
                runs.setState(runId, chatId, 'message_received');
                runs.ack(runId, chatId);
                if (typeof data.index === 'number') { run.cutoffIndex = data.index; }
            }
            break;
        }

        case "turn_stream": {
            const run = runs.appendSegment(runId, chatId, data.turn);
            if (!run) { break; }
            await afterTurnUpdate(run, chat, ui);
            break;
        }

        case "turn_delta": {
            const result = runs.applyDelta(runId, chatId, data);
            if (!result || !result.run) { break; }
            if (result.resync) {
                // we missed an update (a snapshot raced ahead): ask for a fresh one
                requestStreamResync();
                break;
            }
            await afterTurnUpdate(result.run, chat, ui);
            break;
        }

        case "token": {
            const token = data.content || {};
            const run = runs.get(runId, chatId);

            // content/reasoning text arrives through turn_stream / turn_delta
            switch (token.type) {
                case "error":
                    await chat.reloadChat(chatId);
                    break;
                case "compressing":
                    // the chat is being summarized; before the user's message is added
                    // the token carries its text, for a tab that didn't send it
                    if (run) {
                        runs.setState(runId, chatId, 'compressing');
                        runs.ack(runId, chatId);
                        if (!run.user_input && typeof token.content === 'string') { run.user_input = token.content; }
                    }
                    break;
                case "tool":
                    if (run) { runs.setState(runId, chatId, 'processing_tools'); }
                    if (visible) { AudioManager.playProcessingSound(); }
                    break;
                case "prompt_progress":
                    if (run) {
                        if (run.state !== 'processing_tools') {
                            runs.setState(runId, chatId, 'processing');
                        }
                        run.processing = token.content || {};
                    }
                    if (visible) { AudioManager.playProcessingSound(); }
                    break;
                case "token_usage":
                    chat.setTokenUsage(chatId, token.content);
                    if (run) { run.currentTokenUsage = token.content; }
                    break;
                case "tool_call_delta":
                    if (run) {
                        runs.setState(runId, chatId, 'calling_tools');
                        run.processing = {};
                    }
                    break;
                case "tool_calls":
                    if (run) { runs.setState(runId, chatId, 'calling_tools'); }
                    break;
            }

            if (visible) { await ui.scrollToBottom(); }
            break;
        }

        case "token_usage": {
            const usage = data.content ?? data.usage ?? data.tokens ?? 0;
            chat.setTokenUsage(chatId, usage);
            const run = runs.get(runId, chatId);
            if (run) { run.currentTokenUsage = usage; }
            break;
        }

        case "push": {
            // a push can belong to a chat the user isn't looking at. it must
            // land in that chat's history instead of the visible one's
            const target = chatId || chat.selectedChat;
            chat.addPushTurn(target, data.content);
            await chat.reloadChat(target);
            console.log(data.content);
            await AudioManager.play('response_start');
            // fork: a scheduled reminder's notification comes with its scheduled_result
            // (title and status, never the text)
            if (!data.content?._metadata?.scheduled) {
                await Alpine.store('notifications').send(data.content?.content || String(data.content || ''));
            }
            // nobody here asked for it: follow it only if already at the bottom
            if (target === chat.selectedChat) { await ui.scrollToBottom(); }
            break;
        }

        case "scheduled_result":
            // fork: a scheduled job's result or approval request: toast and notification
            await Alpine.store('notifications').scheduledResult(data);
            break;

        case "schedule_updated":
            await Alpine.store('schedule').load();
            // the scheduler module's Check-ins panel listens for this
            window.dispatchEvent(new CustomEvent('schedule-updated'));
            break;

        case "log":
            Alpine.store('system').logs.push(data);
            break;

        case "ready": {
            const sys = Alpine.store("system");
            sys.running = true;
            sys.restarting = false;
            // Consume the first `ready` explicitly. init.js already started
            // the data load and version check, so just wait for that in-flight
            // load if it has not finished. Every later `ready` is a reconnect
            // or restart and must refresh both.
            const firstReady = !sys.readySeen;
            sys.readySeen = true;
            if (firstReady) {
                if (sys._loadPromise) { await sys._loadPromise; }
                else if (!sys.loaded) { await sys.loadData(); }
            } else {
                await sys.loadData();
                Alpine.store('update').check();
            }
            break;
        }

        // the restart this page asked for failed: the server never went down, so no
        // reconnect will clear the overlay
        case "restart_failed": {
            const sys = Alpine.store("system");
            sys.restarting = false;
            sys.message = data.message || "The server couldn't restart.";
            Alpine.store('ui').notify(sys.message, 12000);
            break;
        }

        case "shutdown": {
            const sys = Alpine.store("system");
            if (!sys.restarting) {
                sys.message = "Server is down! Trying to reconnect..";
                sys.running = false;
            }
            break;
        }

        case "sync": {
            // an edit/delete/regenerate reset only the run it belongs to
            const run = runs.get(runId, chatId);
            if (run) {
                run.turn = { role: 'assistant', messages: [] };
                run.cutoffIndex = data.index ?? null;
            }
            await chat.reloadChat(chatId);
            // an edit can attach files to the chat: refresh a files tab already loaded
            Alpine.store('artifact')?.refreshFiles?.(chatId, { load: false });
            if (visible) {
                if (ui.scrollToTurnIndex) {
                    await ui.scrollToTurn(ui.scrollToTurnIndex);
                } else {
                    await ui.scrollToBottom();
                }
            }
            break;
        }

        case "chat_switched":
            // this tab's own switch echoing back: it's already showing it
            if (data.origin && data.origin === CLIENT_ID) { break; }
            await chat.followSwitch(data.id);
            break;

        case "chat_metadata_updated":
            // this tab's own rename/move/delete echoing back: it already updated itself
            if (data.origin && data.origin === CLIENT_ID) { break; }
            // a chat was renamed, moved or deleted in another tab or on another device
            if (data.deleted || data.title !== undefined || data.category !== undefined) {
                window.dispatchEvent(new CustomEvent('chats-changed', { detail: { id: data.id } }));
            }
            if (data.deleted) {
                chat.forgetChat(data.id);
                // the open chat is gone: show the one the backend is on now
                if (data.id === chat.selectedChat) { await chat.reloadCurrent(); }
                await chat.reloadChats();
                break;
            }
            // a scheduled result arrived (or was seen), or a job made its own chat
            if (data.unread !== undefined || data.created) {
                await chat.reloadCategories();
                // fork: the Check-ins panel's unread dots and Earlier rows
                window.dispatchEvent(new CustomEvent('chat-unread-updated', { detail: { id: data.id } }));
            }
            // already looking at it: it's seen
            if (data.unread === true && data.id && data.id === chat.selectedChat && document.visibilityState === 'visible') {
                await markChatSeen(data.id);
            }
            if (data.id && data.id !== chat.selectedChat) {
                await chat.reloadChats();
                break;
            }
            if (data.title) { chat.chat.title = data.title; }
            if (data.category) { chat.chat.category = data.category; }
            if (data.tags) { chat.chat.tags = data.tags; }
            if (data.metadata) { chat.chat.metadata = data.metadata; }
            await chat.reloadChats();
            break;

        case "error": {
            const before = runs.get(runId, chatId);
            // the server refused the message before taking it (queued, or rejected
            // outright, e.g. an upload over the size cap): its text/files go back
            // (a server-queued run is acked, but it never ran: its text isn't in
            // the history either, so it is given back too)
            const neverTaken = before && (before.state === 'queued'
                || (!before.acked && before.state === 'message_sending'));
            const run = runs.fail(runId, chatId, data.error || data.content);
            Alpine.store('artifact').cancelRun(runId);
            chat._clearSendAck(runId, chatId);
            if (neverTaken && run) { chat.restoreRunInput(run); }
            const message = data.error || data.content || 'Unknown error';
            Alpine.store('notifications').send(message);
            alert(message);
            if (chatId) { await chat.reloadChat(chatId); }
            Alpine.store('speech').runFinished(runId, chatId);
            break;
        }

        case "stream_complete": {
            // only this run is done. another run in the same or another chat
            // keeps its active id and its composer state untouched.
            const existing = runs.get(runId, chatId);
            resyncRequested = false;
            responseSounds.delete(runId);
            chat._clearSendAck(runId, chatId);
            AudioManager.play("completion");
            // following the reply now: still following it once it's saved
            const stick = visible && ui.shouldScroll;

            // the live bubble stays until the saved reply arrives and they swap in
            // one render. retiring the run first emptied the bottom of the chat for
            // the length of the fetch, which clamped the scroll up to the user's
            // message, and nothing scrolled back down when the reply reappeared
            let finished = false;
            const finish = () => {
                if (!finished) { finished = true; runs.finish(runId, chatId); }
            };
            const [landed] = await Promise.all([
                chat.reloadChat(chatId, { beforeShow: finish, follow: false }), chat.reloadChats()
            ]);
            if (!landed) {
                // a newer reload superseded this one (and may have been cut off at
                // the live run): retire it and load the final history
                finish();
                await chat.reloadChat(chatId, { follow: false });
            }
            if (stick && chatId === chat.selectedChat) {
                await ui.forceScrollToBottom();
                // markdown/highlighting can still grow the last reply a frame later
                requestAnimationFrame(() => { if (ui.shouldScroll) { ui.scrollToBottom(); } });
            }

            // file writes have landed: open a preview recorded during this run
            Alpine.store('artifact').finalize(runId);
            if (existing?.state !== 'cancelled') {
                Alpine.store('speech').runFinished(runId, chatId);
            }
            break;
        }
    }
}

let resyncRequested = false;
const responseSounds = new Set();

// a result that landed in the open chat while this tab was in the background
// is seen once the user comes back to it
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible' || typeof Alpine === 'undefined') { return; }
    const chat = Alpine.store('chat');
    const open = chat?.listedChat?.(chat.selectedChat);
    if (open?.metadata?.unread) { markChatSeen(open.id); }
});

async function markChatSeen(chatId) {
    try {
        await fetch(`/api/chat/seen/${encodeURIComponent(chatId)}`, {
            method: 'POST',
            headers: { 'X-CSRF-Token': document.documentElement.getAttribute('data-csrf-token') || '' }
        });
    } catch (e) {
        console.warn('could not mark the chat as seen:', e);
    }
}

async function scrollForMessage(run, ui) {
    // this tab's own send jumps to the bottom; a message from another tab or
    // device (or a meeting segment) only follows along if the user is already
    // there, so reading older messages isn't interrupted. only chat.send()
    // records user_input on a run, so its presence means "sent from this tab"
    if (run?.user_input) {
        await ui.forceScrollToBottom();
    } else {
        await ui.scrollToBottom();
    }
}

function requestStreamResync() {
    // one outstanding request at a time; a resume snapshot clears it
    if (resyncRequested) {
        return;
    }
    resyncRequested = true;
    simpleSocketSend({ type: 'resync' }).then((sent) => {
        if (!sent) {
            resyncRequested = false;
        }
    });
}

async function afterTurnUpdate(run, chat, ui) {
    const runs = Alpine.store('runs');
    const visible = run.chat_id === chat.selectedChat;
    if (visible) { await ui.scrollToBottom(); }

    const current_segment = run.turn.messages[run.turn.messages.length - 1];
    if (!current_segment) { return; }

    switch (current_segment.type) {
        case "reasoning":
            runs.setState(run.run_id, run.chat_id, 'thinking');
            run.processing = {};
            if (visible) {
                AudioManager.stopProcessingSound();
                AudioManager.play("token");
                if (!responseSounds.has(run.run_id)) {
                    AudioManager.play("response_start");
                    responseSounds.add(run.run_id);
                }
            }
            break;
        case "content":
            runs.setState(run.run_id, run.chat_id, 'streaming');
            run.processing = {};
            if (visible) {
                AudioManager.stopProcessingSound();
                AudioManager.play("token");
                if (!responseSounds.has(run.run_id)) {
                    AudioManager.play("response_start");
                    responseSounds.add(run.run_id);
                }
            }
            break;
    }

    if (current_segment.is_cmd) {
        await chat.reloadChats();
    }

    // file tools stream before their writes land: record the site against this
    // run, then open/refresh it only when stream_complete finalizes that run
    if (current_segment.type === 'tool_calls' && Array.isArray(current_segment.tool_calls)) {
        current_segment.tool_calls.forEach((tc, i) => {
            Alpine.store('artifact').recordToolCall(
                tc, tc.id || `${run.run_id}:${run.turn.messages.length}:${i}`,
                run.run_id, run.chat_id
            );
        });
    }
}
