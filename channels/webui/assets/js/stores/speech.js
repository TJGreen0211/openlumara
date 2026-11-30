/*
 * reading replies aloud (text-to-speech)
 *
 * - "button": a speaker button on each assistant reply reads it on demand
 * - "auto": additionally, a reply to a message you sent by voice (dictated, not
 *   edited afterwards) is read out as soon as it finishes
 *
 * the server turns a reply into a "plan": the text cleaned for speech (no code,
 * tables, markdown symbols or urls) split into runs of one language. each run is
 * streamed from the TTS server as raw PCM and scheduled on the audio clock as it
 * arrives, every block starting exactly where the previous one ends - so playback
 * starts after the first generated chunk (well under a second) and has no gaps as
 * long as the server generates faster than real time. when it doesn't (a fast
 * voice_output_speed outruns the TTS model), playback that runs dry waits for a
 * couple of seconds of audio before going on: a few short pauses instead of a
 * stutter every half second.
 *
 * playback goes through a Web Audio context that is unlocked during a user
 * gesture (sending, the mic button, the speaker button). that's what lets an
 * auto-spoken reply play later, with no gesture of its own, on mobile too.
 */
const SPEECH_STORE = {
    playingKey: null,        // what is being read: a turn index, or null
    playingChat: null,       // the chat that turn index belongs to
    loading: false,          // waiting for the first piece's audio
    error: null,

    _ctx: null,              // the playback AudioContext
    _sources: new Set(),     // scheduled blocks not yet finished
    _cursor: 0,              // audio-clock time where the next block starts
    _begun: false,           // this reading has scheduled audio (so running dry is a stall)
    _reader: null,           // the stream being read (cancelled by stop())
    _abort: null,            // AbortController of the reading in progress (aborted by stopPlayback)
    _gen: 0,                 // bumps on every start/stop; stale loops check it and bail
    _autoRuns: {},           // run id -> { chatId, turnsAtSend } for dictated sends
    _autoQueue: [],          // completed runs whose chat was not visible yet

    init() {
        let shownChat;
        // a reply whose chat is not visible waits here until that chat is shown (and
        // until no recording is running, so the reply isn't recorded); switching chats
        // stops a reply being read from the chat left behind
        Alpine.effect(() => {
            const chatId = Alpine.store("chat").selectedChat;
            const capturing = this._capturing();
            if (shownChat !== undefined && chatId !== shownChat) {
                // outside the effect, so stopPlayback's reads don't become its dependencies
                setTimeout(() => {
                    if (this.playingKey !== null && this.playingChat !== Alpine.store("chat").selectedChat) {
                        this.stopPlayback();
                    }
                }, 0);
            }
            shownChat = chatId;
            if (!capturing) {
                this._flushAutoQueue(chatId);
            }
        });
    },

    // a dictation or meeting is recording: reading aloud now would end up in it
    _capturing() {
        try {
            const voice = Alpine.store("voice");
            const meets = Alpine.store("meets");
            return !!((voice && (voice.recording || voice._starting)) || (meets && (meets.active || meets._starting)));
        } catch (err) {
            return false;
        }
    },

    /* --------------------------- settings ----------------------------- */
    mode() {
        const s = Alpine.store("settings").settings || {};
        const webui = s.channels && s.channels.settings && s.channels.settings.webui;
        if (!webui || !String(webui.tts_server_url || "").trim()) {
            return "off";
        }
        return (s.api && s.api.voice_output) || "button";
    },

    available() {
        return this.mode() !== "off";
    },

    /* ------------------------ hooks from other stores ------------------ */
    // called from chat.send(), inside the send click / keypress
    noteSend(byVoice, chatId, runId) {
        // silence what is being read now, but keep auto-reads queued for other
        // chats: sending in chat B must not drop chat A's pending reply
        this.stopPlayback();
        this.unlock();
        if (byVoice && chatId && runId && this.mode() === "auto") {
            const chat = Alpine.store("chat");
            const turns = chat.turnsForChat ? chat.turnsForChat(chatId) : (chat.turnHistory || []);
            // only a reply newer than this counts (a failed send must not read the previous one)
            this._autoRuns[runId] = { chatId, turnsAtSend: turns.length };
        }
    },

    // called from stream_complete / error for the one run that finished
    runFinished(runId, chatId) {
        const pending = this._autoRuns[runId];
        if (!pending) { return; }
        delete this._autoRuns[runId];
        // never read a reply over a different chat's conversation (or into a recording:
        // the queue is flushed once the recording ends)
        if (chatId === Alpine.store("chat").selectedChat && !this._capturing()) {
            setTimeout(() => this._speakLatestReply(pending), 400);
        } else {
            this._autoQueue.push(pending);
        }
    },

    _flushAutoQueue(chatId) {
        if (this._capturing()) {
            return;
        }
        while (chatId) {
            const i = this._autoQueue.findIndex(entry => entry.chatId === chatId);
            if (i < 0) { return; }
            const entry = this._autoQueue.splice(i, 1)[0];
            setTimeout(() => this._speakLatestReply(entry), 400);
        }
    },

    // a gesture is happening: make sure playback is allowed later
    unlock() {
        try {
            if (!this._ctx) {
                const Ctx = window.AudioContext || window.webkitAudioContext;
                this._ctx = new Ctx();
            }
            if (this._ctx.state === "suspended") {
                this._ctx.resume().catch(() => {});
            }
        } catch (err) {
            this._ctx = null;
        }
        return this._ctx;
    },

    /* ----------------------------- playback ---------------------------- */
    // turn indexes repeat across chats, so a key only matches in the chat it was read from
    isPlaying(key) {
        return this.playingKey === key && this.playingChat === Alpine.store("chat").selectedChat;
    },

    // the speaker button: read this reply, or stop it if it's the one playing
    toggleTurn(turnIndex) {
        if (this.isPlaying(turnIndex)) {
            this.stopPlayback();
            return;
        }
        if (this._capturing()) {
            // speak() refuses while recording (the reply would end up in the
            // recording); say so instead of the button silently doing nothing
            Alpine.store("ui").notify("Read aloud is paused while recording. It works again once the recording stops.");
            return;
        }
        this.unlock();
        this.speakTurn(turnIndex);
    },

    speakTurn(turnIndex, chatId = Alpine.store("chat").selectedChat) {
        const chat = Alpine.store("chat");
        const turns = chat.turnsForChat ? chat.turnsForChat(chatId) : (chat.turnHistory || []);
        const turn = turns[turnIndex];
        const msg = turn && turn.messages && turn.messages[turn.messages.length - 1];
        const text = msg && typeof msg.content === "string" ? msg.content : "";
        if (text.trim()) {
            this.speak(text, turnIndex, chatId);
        }
    },

    _speakLatestReply(entry) {
        const chat = Alpine.store("chat");
        if (chat.selectedChat !== entry.chatId || this._capturing()) {
            // the user switched again (or started recording) before the delayed read fired
            this._autoQueue.push(entry);
            return;
        }
        const turns = chat.turnsForChat ? chat.turnsForChat(entry.chatId) : (chat.turnHistory || []);
        const i = turns.length - 1;
        if (i >= entry.turnsAtSend && turns[i].role === "assistant") {
            this.speakTurn(i, entry.chatId);
        }
    },

    // a little audio is queued before the first block plays, so network jitter
    // between chunks doesn't turn into gaps
    LEAD_SEC: 0.15,
    // incoming bytes are scheduled in blocks of at least this much audio
    BLOCK_SEC: 0.1,
    // after playback runs dry mid-reply, this much audio is gathered before it resumes
    REBUFFER_SEC: 2.0,

    async speak(text, key, chatId = Alpine.store("chat").selectedChat) {
        // never play into a running dictation / meeting recording
        if (this._capturing()) {
            return;
        }
        // stopPlayback, not stop(): auto-reads queued for other chats must survive
        this.stopPlayback();
        const gen = ++this._gen;
        const abort = typeof AbortController === "function" ? new AbortController() : null;
        this._abort = abort;
        this.playingKey = key;
        this.playingChat = chatId;
        this.loading = true;
        this.error = null;
        const ctx = this.unlock();
        try {
            if (!ctx) {
                throw new Error("audio playback is not available in this browser");
            }
            const plan = await simpleApiPost("/api/voice/speech_plan", { text });
            const pieces = (plan && plan.pieces) || [];
            // pieces are streamed one after another; the next request starts as soon as
            // the previous one has been generated, while its audio is still playing
            for (const piece of pieces) {
                if (gen !== this._gen) {
                    return;
                }
                await this._streamPiece(piece, gen, abort ? abort.signal : undefined);
            }
            await this._drained(gen);
        } catch (err) {
            if (gen === this._gen) {
                this.error = `Couldn't read the reply aloud: ${err.message || err}`;
                console.warn(this.error);
            }
        } finally {
            if (gen === this._gen) {
                this.playingKey = null;
                this.playingChat = null;
                this.loading = false;
                this._reader = null;
                this._abort = null;
            }
        }
    },

    async _streamPiece(piece, gen, signal) {
        const resp = await fetch("/api/voice/speak", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text: piece.text, language: piece.language }),
            signal
        });
        // stopped (or replaced by another reading) while the request was in flight:
        // release the response instead of reading it into the new reading's state
        if (gen !== this._gen) {
            try { if (resp.body) { resp.body.cancel(); } } catch (e) {}
            return;
        }
        const type = resp.headers.get("content-type") || "";
        if (!resp.ok || type.indexOf("audio") === -1 || !resp.body) {
            let detail = `HTTP ${resp.status}`;
            try {
                const raw = await resp.json();
                detail = raw.data || detail;
            } catch (e) {}
            throw new Error(detail);
        }
        const rate = parseInt(resp.headers.get("x-sample-rate") || "24000", 10);
        const reader = resp.body.getReader();
        this._reader = reader;

        const blockBytes = Math.max(2, Math.round(rate * this.BLOCK_SEC) * 2);
        const rebufferBytes = Math.round(rate * this.REBUFFER_SEC) * 2;
        let pending = new Uint8Array(0);
        const flush = (all) => {
            // ran dry mid-reply: the server is slower than playback, so gather a cushion
            // first rather than playing each block the moment it arrives
            const dry = this._begun && this._ctx && this._cursor - this._ctx.currentTime <= 0.02;
            if (!all && dry && pending.length < rebufferBytes) {
                return;
            }
            // whole 16-bit samples only; an odd trailing byte waits for the next read
            const usable = all ? pending.length - (pending.length % 2) : Math.floor(pending.length / blockBytes) * blockBytes;
            if (usable <= 0) {
                return;
            }
            this._schedule(pending.subarray(0, usable), rate, gen);
            pending = pending.slice(usable);
        };
        try {
            while (true) {
                const { done, value } = await reader.read();
                if (gen !== this._gen) {
                    try { reader.cancel(); } catch (e) {}
                    return;
                }
                if (done) {
                    break;
                }
                if (value && value.length) {
                    const joined = new Uint8Array(pending.length + value.length);
                    joined.set(pending);
                    joined.set(value, pending.length);
                    pending = joined;
                    flush(false);
                }
            }
            flush(true);
        } finally {
            if (this._reader === reader) {
                this._reader = null;
            }
        }
    },

    // little-endian 16-bit PCM -> an AudioBuffer scheduled right after the previous one
    _schedule(bytes, rate, gen) {
        if (gen !== this._gen || !this._ctx) {
            return;
        }
        const ctx = this._ctx;
        const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
        const n = bytes.byteLength / 2;
        const buffer = ctx.createBuffer(1, n, rate);
        const data = buffer.getChannelData(0);
        for (let i = 0; i < n; i++) {
            data[i] = view.getInt16(i * 2, true) / 32768;
        }
        // starting fresh, or after the stream fell behind: begin a short lead from now
        const start = Math.max(this._cursor, ctx.currentTime + (this._sources.size ? 0.02 : this.LEAD_SEC));
        const source = ctx.createBufferSource();
        source.buffer = buffer;
        source.connect(ctx.destination);
        source.onended = () => this._sources.delete(source);
        this._sources.add(source);
        source.start(start);
        this._cursor = start + buffer.duration;
        this._begun = true;
        this.loading = false;
    },

    // resolves once everything scheduled has played (or playback was stopped)
    _drained(gen) {
        return new Promise((resolve) => {
            const check = () => {
                if (gen !== this._gen || !this._ctx || this._ctx.currentTime >= this._cursor) {
                    resolve();
                    return;
                }
                setTimeout(check, Math.min(500, Math.max(50, (this._cursor - this._ctx.currentTime) * 1000)));
            };
            check();
        });
    },

    stop() {
        this.stopPlayback();
        this._autoRuns = {};
        this._autoQueue = [];
    },

    stopPlayback() {
        this._gen++;
        // stop downloading (which also frees the TTS server) and silence what's queued
        if (this._abort) {
            try { this._abort.abort(); } catch (e) {}
            this._abort = null;
        }
        if (this._reader) {
            try { this._reader.cancel(); } catch (e) {}
            this._reader = null;
        }
        for (const source of this._sources) {
            try { source.stop(); } catch (e) {}
        }
        this._sources.clear();
        this._cursor = 0;
        this._begun = false;
        this.playingKey = null;
        this.playingChat = null;
        this.loading = false;
    }
};
