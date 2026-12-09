/*
 * concurrent run state
 *
 * one WebUI tab can have several chats generating at once. a run is the unit of
 * state: stream events carry both a run_id and a chat_id, and only the matching
 * run is updated. the per-chat lists are just indexes into runs, so a finished
 * run in one chat cannot unlock another chat's composer or stop button.
 *
 * handler chains are also per chat: a reload waiting on a slow HTTP request in
 * chat A must not hold up events for chat B.
 */
const SESSION_ID = (typeof document === 'undefined'
    ? ''
    : (document.documentElement?.getAttribute?.('data-csrf-token') || ''));

function newRunId() {
    const part = Math.random().toString(36).slice(2) + Date.now().toString(36);
    return `run-${part}`;
}

const RUNS_STORE = {
    runs: {},
    byChat: {},
    _chains: new Map(),
    _resyncRequested: false,
    _finished: [],
    _reconcileToken: 0,
    _reconcileTimer: null,

    _state(chatId) {
        if (!this.byChat[chatId]) {
            this.byChat[chatId] = { active: [], queued: [] };
        }
        return this.byChat[chatId];
    },

    get(runId, chatId = null) {
        if (!runId) { return null; }
        const run = this.runs[runId];
        if (!run) { return null; }
        if (chatId != null && run.chat_id !== chatId) { return null; }
        return run;
    },

    // streams that arrive after a reconnect may name a run this tab never saw
    getOrCreate(runId, chatId, state = 'streaming') {
        if (!runId || !chatId) { return null; }
        const run = this.get(runId, chatId);
        if (run) {
            if (this._isTerminal(run.state)) {
                run.state = state;
                this._move(run, state);
                this._revive(run);
            }
            return run;
        }
        // an id claimed by another chat is not ours to render
        if (this.runs[runId]) { return null; }
        return this.create(runId, chatId, state);
    },

    create(runId, chatId, state = 'queued') {
        if (!runId || !chatId || this.runs[runId]) { return null; }
        const run = {
            run_id: runId,
            chat_id: chatId,
            state,
            status: state,
            position: null,
            turn: { role: 'assistant', messages: [] },
            cutoffIndex: null,
            processing: {},
            userMsg: null,
            user_input: '',
            currentTokenUsage: 0,
            renderStart: 0,
            reloadSeq: 0,
            editingMessageIndex: null,
            editContent: '',
            editAttached: [],
            isCommand: false,
            acked: false,
            reason: null
        };
        this.runs[runId] = run;
        this._move(run, state);
        return run;
    },

    // called from the send gesture before the socket payload goes out
    beginSend({ run_id: runId, chat_id: chatId, content = '' }) {
        if (!runId || !chatId || this.runs[runId]) { return null; }
        const state = this.isBusy(chatId) ? 'queued' : 'message_sending';
        const run = this.create(runId, chatId, state);
        if (run) {
            run.user_input = content;
        }
        return run;
    },

    _move(run, state) {
        const chatState = this._state(run.chat_id);
        chatState.active = chatState.active.filter(id => id !== run.run_id);
        chatState.queued = chatState.queued.filter(id => id !== run.run_id);
        if (state === 'queued') {
            chatState.queued.push(run.run_id);
        } else if (state && state !== 'idle') {
            chatState.active.push(run.run_id);
        }
    },

    queue(runId, chatId, position = null) {
        const run = this.getOrCreate(runId, chatId, 'queued');
        if (!run) { return null; }
        run.state = 'queued';
        run.status = 'queued';
        run.position = position;
        // run_queued comes from the server: it has the message. a run that is only
        // 'queued' locally (sent while the chat was busy) stays unacked until then
        run.acked = true;
        this._move(run, 'queued');
        return run;
    },

    start(runId, chatId) {
        const run = this.getOrCreate(runId, chatId, 'message_received');
        if (!run) { return null; }
        if (['thinking', 'streaming', 'processing', 'processing_tools', 'calling_tools', 'compressing'].includes(run.state)) {
            return run;
        }
        run.state = 'message_received';
        run.status = 'running';
        run.position = null;
        this._move(run, 'active');
        return run;
    },

    setState(runId, chatId, state) {
        const run = this.getOrCreate(runId, chatId, state);
        if (!run) { return null; }
        run.state = state;
        run.status = state === 'queued' ? 'queued' : 'running';
        this._move(run, state);
        return run;
    },

    ack(runId, chatId) {
        const run = this.get(runId, chatId);
        if (run) {
            run.acked = true;
            // the message is in the history now: its File objects are never
            // needed again, so don't keep (possibly large) blobs alive
            run.attachments = null;
        }
        return run;
    },

    ensureTurn(run) {
        if (!run.turn || !Array.isArray(run.turn.messages)) {
            run.turn = { role: 'assistant', messages: [] };
        }
        return run.turn;
    },

    appendSegment(runId, chatId, segment) {
        const run = this.getOrCreate(runId, chatId, 'streaming');
        if (!run || !segment) { return null; }
        const turn = this.ensureTurn(run);
        const last = turn.messages[turn.messages.length - 1];
        const update = last && last.type === segment.type && last.tool_call_id === segment.tool_call_id;
        if (update) {
            // the backend sends the full accumulated segment on every chunk
            turn.messages[turn.messages.length - 1] = segment;
        } else {
            turn.messages.push(segment);
        }
        if (segment.type === 'content' || segment.type === 'reasoning') {
            run.state = segment.type === 'content' ? 'streaming' : 'thinking';
            this._move(run, 'active');
        } else if (segment.type === 'summary') {
            // fork: compressed mid-reply; the next request goes out, as after a tool result
            run.state = 'processing_tools';
            this._move(run, 'active');
        }
        return run;
    },

    applyDelta(runId, chatId, { key, offset = 0, append = '' } = {}) {
        const run = this.getOrCreate(runId, chatId, 'streaming');
        if (!run) { return null; }
        const turn = this.ensureTurn(run);
        const segment = turn.messages[turn.messages.length - 1];
        if (!segment) { return null; }
        const current = segment[key] || '';
        if (current.length < offset) {
            // we missed a chunk: ask the backend for a snapshot
            return { run, resync: true };
        }
        if (current.length < offset + append.length) {
            segment[key] = current.slice(0, offset) + append;
        }
        return { run, resync: false };
    },

    _isTerminal(state) {
        return state === 'complete' || state === 'cancelled' || state === 'error';
    },

    // a retired run came back (a reconnect resumed it): it is live again, so it
    // must not be pruned as a finished one
    _revive(run) {
        this._finished = this._finished.filter(id => id !== run.run_id);
    },

    _retire(run, state) {
        if (!run) { return null; }
        const chatState = this._state(run.chat_id);
        chatState.active = chatState.active.filter(id => id !== run.run_id);
        chatState.queued = chatState.queued.filter(id => id !== run.run_id);
        run.state = state;
        run.status = state;
        if (!this._finished.includes(run.run_id)) {
            this._finished.push(run.run_id);
        }
        while (this._finished.length > 100) {
            const old = this._finished.shift();
            // only ever prune a run that is still finished
            if (this._isTerminal(this.runs[old]?.state)) { delete this.runs[old]; }
        }
        return run;
    },

    finish(runId, chatId) {
        const run = this._retire(this.get(runId, chatId), 'complete');
        if (run) { run.attachments = null; }
        return run;
    },

    cancel(runId, chatId, reason = null) {
        const run = this._retire(this.get(runId, chatId), 'cancelled');
        if (run) { run.reason = reason; }
        return run;
    },

    fail(runId, chatId, reason = null) {
        const run = this._retire(this.get(runId, chatId), 'error');
        if (run) { run.reason = reason; }
        return run;
    },

    activeForChat(chatId) {
        const chatState = this._state(chatId);
        const id = chatState.active[0] || chatState.queued[0];
        return id ? this.runs[id] || null : null;
    },

    activeRunIds(chatId) {
        return [...this._state(chatId).active].filter(id => !!this.runs[id]);
    },

    queuedRunIds(chatId) {
        return [...this._state(chatId).queued].filter(id => !!this.runs[id]);
    },

    stateForChat(chatId) {
        const chatState = this._state(chatId);
        const active = chatState.active.find(id => !!this.runs[id]);
        if (active) { return this.runs[active].state; }
        if (chatState.queued.some(id => !!this.runs[id])) { return 'queued'; }
        return 'idle';
    },

    isBusy(chatId) {
        return this.stateForChat(chatId) !== 'idle';
    },

    hasQueued(chatId) {
        return this.queuedRunIds(chatId).length > 0;
    },

    // the stop button and typed /stop both resolve their target from a chat id
    stopTarget(chatId) {
        const run = this.activeForChat(chatId);
        if (!run) { return null; }
        return { run_id: run.run_id, chat_id: chatId, state: run.state };
    },

    // stream_resume only carries identity + status; the chat's history is
    // reloaded separately by the caller
    upsertResume(entries) {
        const touched = [];
        for (const item of Array.isArray(entries) ? entries : []) {
            if (!item?.run_id || !item?.chat_id) { continue; }
            const state = item.status === 'queued' || item.status === 'pending' ? 'queued' : 'streaming';
            let run = this.get(item.run_id, item.chat_id);
            if (!run) {
                // null when the id already belongs to another chat
                run = this.create(item.run_id, item.chat_id, state);
            } else {
                run.resumeStatus = item.status;
                if (this._isTerminal(run.state) || (state === 'streaming' && run.state !== 'streaming')) {
                    if (this._isTerminal(run.state)) { this._revive(run); }
                    run.state = state;
                    run.status = item.status || state;
                    this._move(run, state);
                }
            }
            if (!run) { continue; }
            run._reconcileToken = null;
            // the server has it, so it was received even if the ack got lost
            run.acked = true;
            touched.push(run);
        }
        return touched;
    },

    // a reconnecting tab starts with every local live run marked stale; each
    // stream_resume marks its run seen, and resync_complete retires the rest
    beginReconcile() {
        const token = ++this._reconcileToken;
        for (const run of Object.values(this.runs)) {
            if (!['complete', 'cancelled', 'error'].includes(run.state)) {
                run._reconcileToken = token;
            }
        }
        if (this._reconcileTimer) { clearTimeout(this._reconcileTimer); }
        // fallback for a server that never sends resync_complete
        this._reconcileTimer = setTimeout(async () => {
            this._reconcileTimer = null;
            await this.whenChatsIdle();
            this.finishReconcile(token);
        }, 1500);
    },

    // callers waiting on chat chains must capture the token before awaiting:
    // a newer reconnect can increment it while they wait
    currentReconcileToken() {
        return this._reconcileToken;
    },

    // wait for every per-chat handler chain queued so far: stream_resume events
    // sit behind a chat's slow reload, and reconciling before they ran would
    // retire runs the server still owns (they flicker idle, then come back)
    async whenChatsIdle() {
        const pending = [...this._chains.entries()]
            .filter(([key]) => key !== 'global')
            .map(([, chain]) => chain);
        await Promise.all(pending);
    },

    finishReconcile(token = this._reconcileToken) {
        if (token !== this._reconcileToken) { return []; }
        // one reconcile per reconnect: resync_complete and the fallback timer
        // must not both retire (and restore input) for the same token
        this._reconcileToken++;
        if (this._reconcileTimer) { clearTimeout(this._reconcileTimer); this._reconcileTimer = null; }
        const retired = [];
        for (const run of Object.values(this.runs)) {
            if (run._reconcileToken === token) {
                const neverTaken = !run.acked && ['message_sending', 'queued'].includes(run.state);
                this._retire(run, 'cancelled');
                retired.push(run.run_id);
                // the server never saw this send (it went into the dead socket):
                // put the message back instead of letting it vanish
                if (neverTaken) {
                    const chat = Alpine.store('chat');
                    chat._clearSendAck(run.run_id, run.chat_id);
                    chat.restoreRunInput(run);
                }
            }
        }
        return retired;
    },

    // per-chat websocket chains: a slow reload in one chat never blocks another
    enqueue(chatId, fn) {
        const key = chatId || 'global';
        const previous = this._chains.get(key) || Promise.resolve();
        const next = previous.then(() => fn(), () => fn());
        const tracked = next.catch((e) => {
            console.error('WebSocket handler failed:', e);
        });
        this._chains.set(key, tracked);
        return tracked;
    },

    whenIdle(chatId) {
        return this._chains.get(chatId || 'global') || Promise.resolve();
    },

    clearChat(chatId) {
        const chatState = this._state(chatId);
        for (const id of [...chatState.active, ...chatState.queued]) {
            delete this.runs[id];
        }
        chatState.active = [];
        chatState.queued = [];
    }
};
