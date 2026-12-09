/*
 * reading replies aloud (text-to-speech)
 *
 * - "button": a speaker button on each assistant reply reads it on demand
 * - "auto": additionally, a chat can be put in "talk" mode, where every reply to a
 *   message you send is read out as soon as it finishes. it turns on when you send a
 *   message dictated with the mic (not edited afterwards) or tap a reply's speaker
 *   button - the latter is the way in on iPhone, where keyboard dictation can't be
 *   told apart from typing. it covers that one chat in this tab only (never saved)
 *   and turns off when you press stop on a reply being read, switch chats, reload,
 *   or send nothing for TALK_IDLE_MS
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
    _stale: false,           // _ctx may be broken: replace it at the next user gesture
    _bytesAt: 0,             // when the TTS stream last delivered audio (watchdog)
    _readingGen: 0,          // the _gen of the reading in progress (0: none)
    _sources: new Set(),     // scheduled blocks not yet finished
    _cursor: 0,              // audio-clock time where the next block starts
    _begun: false,           // this reading has scheduled audio (so running dry is a stall)
    _reader: null,           // the stream being read (cancelled by stop())
    _abort: null,            // AbortController of the reading in progress (aborted by stopPlayback)
    _gen: 0,                 // bumps on every start/stop; stale loops check it and bail
    _autoRuns: {},           // run id -> { chatId, turnsAtSend } for sends in talk mode
    _autoQueue: [],          // completed runs waiting for a recording to end
    _talkChat: null,         // the chat in talk mode (auto mode only), or null
    _talkTimer: null,        // ends talk mode after TALK_IDLE_MS without a send
    TALK_IDLE_MS: 10 * 60 * 1000,

    init() {
        let shownChat;
        let wasCapturing = false;
        // any tap or key repairs a playback context that broke since the last reading,
        // so an auto-read that arrives later (with no gesture of its own) can play.
        // a context playing right now is only resumed, never replaced. only in talk
        // mode (the one case where a reading starts without a tap) or while reading
        // (a tap revives a reading the phone interrupted): otherwise every reading
        // starts from its own tap, and claiming the audio output on every touch can
        // pause music playing in other apps
        const heal = () => {
            if (this._ctx && (this._talkChat !== null || this.playingKey !== null)) {
                this.unlock(this.playingKey === null, false);
            }
        };
        for (const type of ["pointerup", "touchend", "keydown"]) {
            document.addEventListener(type, heal, { capture: true, passive: true });
        }
        // a reply whose chat is not visible waits here until that chat is shown (and
        // until no recording is running, so the reply isn't recorded); switching chats
        // stops a reply being read from the chat left behind, and ends talk mode there
        Alpine.effect(() => {
            const chatId = Alpine.store("chat").selectedChat;
            const capturing = this._capturing();
            if (shownChat !== undefined && chatId !== shownChat) {
                // outside the effect, so stopPlayback's reads don't become its dependencies
                setTimeout(() => {
                    const shown = Alpine.store("chat").selectedChat;
                    if (this.playingKey !== null && this.playingChat !== shown) {
                        this.stopPlayback();
                    }
                    if (this._talkChat !== null && this._talkChat !== shown) {
                        this.endTalk();
                    }
                }, 0);
            }
            shownChat = chatId;
            // using the mic switches the phone's audio session (iOS), which can leave a
            // context made before it silent with its clock stopped: retire it
            if (wasCapturing && !capturing) {
                this._stale = true;
            }
            wasCapturing = capturing;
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
        // the instance's TTS server (admin-set): from system data, never the user's settings
        const system = Alpine.store("system");
        if (!(system && system.data && system.data.tts_available)) {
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
        // silence what is being read now (talk mode stays on: a new send isn't a stop)
        this.stopPlayback();
        // with read-aloud off nothing will ever play: don't claim the audio output
        if (this.mode() === "off") {
            return;
        }
        this.unlock();
        if (!chatId || !runId || this.mode() !== "auto") {
            return;
        }
        if (byVoice) {
            this._startTalk(chatId);
        }
        if (this._talkChat !== chatId) {
            return;
        }
        this._armTalkTimer();
        const chat = Alpine.store("chat");
        const turns = chat.turnsForChat ? chat.turnsForChat(chatId) : (chat.turnHistory || []);
        // only a reply newer than this counts (a failed send must not read the previous one)
        this._autoRuns[runId] = { chatId, turnsAtSend: turns.length };
    },

    // called from stream_complete / error for the one run that finished
    runFinished(runId, chatId) {
        const pending = this._autoRuns[runId];
        if (!pending) { return; }
        delete this._autoRuns[runId];
        // talk mode ended while the reply was generating: stay silent
        if (pending.chatId !== this._talkChat) { return; }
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

    /* ---------------------------- talk mode ---------------------------- */
    _startTalk(chatId) {
        if (!chatId || this.mode() !== "auto") {
            return;
        }
        if (this._talkChat !== chatId) {
            // only one chat talks at a time; the other one's pending reads go with it
            this.endTalk();
            this._talkChat = chatId;
        }
        this._armTalkTimer();
    },

    _armTalkTimer() {
        clearTimeout(this._talkTimer);
        this._talkTimer = setTimeout(() => this.endTalk(), this.TALK_IDLE_MS);
    },

    // the next reply stays silent. doesn't touch what is playing now (the callers that
    // want that silenced stop it themselves)
    endTalk() {
        clearTimeout(this._talkTimer);
        this._talkTimer = null;
        this._talkChat = null;
        this._autoRuns = {};
        this._autoQueue = [];
    },

    // a gesture is happening: make sure playback is allowed later. a missing, closed
    // or stale context is replaced - but only during a live gesture, since iOS won't
    // start a context made without one (outside a gesture the old one is resumed and
    // the watchdog in speak() reports it if that doesn't work). `renew` false: resume only.
    // `kick` false (the per-tap heal): play the old-iOS silent clip only when the
    // context is being replaced, not on every touch
    unlock(renew = true, kick = true) {
        try {
            const Ctx = window.AudioContext || window.webkitAudioContext;
            const activation = navigator.userActivation;
            const inGesture = activation ? activation.isActive : true;
            const broken = !this._ctx || this._ctx.state === "closed";
            const replace = broken || (renew && this._stale && inGesture);
            if (inGesture && (kick || replace)) {
                this._kickMediaSession();
            }
            if (replace) {
                if (this._ctx && this._ctx.state !== "closed") {
                    this._ctx.close().catch(() => {});
                }
                this._ctx = new Ctx();
                this._stale = false;
                this._sources.clear();
                this._cursor = 0;
                this._begun = false;
            }
            // "suspended", or "interrupted" (iOS, after a call / the mic / locking)
            if (this._ctx.state !== "running") {
                this._ctx.resume().catch(() => {});
            }
        } catch (err) {
            this._ctx = null;
        }
        return this._ctx;
    },

    /* -------------------------- iOS audio session ---------------------- */
    // reading uses the "ambient" session so music playing in other apps (Spotify,
    // Pandora...) keeps going under the voice. the alternatives stop that music:
    // "playback" routes like media and interrupts it, and "transient" does too
    // (iOS offers web pages no way to duck it). the trade-off: the ring/silent
    // switch mutes reading. tested audible in Safari and the installed app.
    // only while reading: the mic needs "auto" (play-and-record) back, and every
    // recording start calls stopPlayback() first, which restores it
    _setSessionType(type) {
        try {
            const session = navigator.audioSession;
            if (session && session.type !== type) {
                session.type = type;
            }
        } catch (err) {}
    },

    _readingSession() {
        this._setSessionType("ambient");
    },

    // iOS before 17 has no navigator.audioSession: playing an HTML media element
    // during the gesture is what promotes the page's session to "playback" there.
    // nowhere else: Android has no audioSession either, but doesn't need the clip,
    // and playing a media element there takes audio focus, pausing other apps' music
    _silentEl: null,
    _needsMediaKick() {
        if (navigator.audioSession) {
            return false;
        }
        const ua = navigator.userAgent || "";
        // iPadOS reports itself as a Mac; a touch screen gives it away
        return /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
    },
    _kickMediaSession() {
        if (!this._needsMediaKick()) {
            return;
        }
        try {
            if (!this._silentEl) {
                // 0.1 s of 8 kHz mono 16-bit silence as a WAV
                const n = 800;
                const buf = new ArrayBuffer(44 + n * 2);
                const v = new DataView(buf);
                const str = (o, s) => { for (let i = 0; i < s.length; i++) { v.setUint8(o + i, s.charCodeAt(i)); } };
                str(0, "RIFF"); v.setUint32(4, 36 + n * 2, true); str(8, "WAVE");
                str(12, "fmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
                v.setUint32(24, 8000, true); v.setUint32(28, 16000, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
                str(36, "data"); v.setUint32(40, n * 2, true);
                const el = document.createElement("audio");
                el.setAttribute("playsinline", "");
                el.setAttribute("x-webkit-airplay", "deny");
                el.preload = "auto";
                el.src = URL.createObjectURL(new Blob([buf], { type: "audio/wav" }));
                this._silentEl = el;
            }
            const p = this._silentEl.play();
            if (p && p.catch) { p.catch(() => {}); }
        } catch (err) {}
    },

    /* ----------------------------- playback ---------------------------- */
    // turn indexes repeat across chats, so a key only matches in the chat it was read from
    isPlaying(key) {
        return this.playingKey === key && this.playingChat === Alpine.store("chat").selectedChat;
    },

    // the speaker button: read this reply, or stop it if it's the one playing.
    // in auto mode, reading puts the chat in talk mode and stopping takes it out
    toggleTurn(turnIndex) {
        if (this.isPlaying(turnIndex)) {
            this.stopPlayback();
            this.endTalk();
            return;
        }
        if (this._capturing()) {
            // speak() refuses while recording (the reply would end up in the
            // recording); say so instead of the button silently doing nothing
            Alpine.store("ui").notify("Read aloud is paused while recording. It works again once the recording stops.");
            return;
        }
        this.unlock();
        this._startTalk(Alpine.store("chat").selectedChat);
        this.speakTurn(turnIndex);
    },

    speakTurn(turnIndex, chatId = Alpine.store("chat").selectedChat) {
        const chat = Alpine.store("chat");
        const turns = chat.turnsForChat ? chat.turnsForChat(chatId) : (chat.turnHistory || []);
        const turn = turns[turnIndex];
        // the answer, not a context summary that can follow it
        const msg = turn ? turnReplyMessage(turn) : null;
        const text = msg && typeof msg.content === "string" ? msg.content : "";
        if (text.trim()) {
            this.speak(text, turnIndex, chatId);
        }
    },

    _speakLatestReply(entry) {
        const chat = Alpine.store("chat");
        // talk mode ended during the short delay
        if (entry.chatId !== this._talkChat) {
            return;
        }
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
        this._readingSession();
        const ctx = this.unlock();
        try {
            if (!ctx) {
                throw new Error("audio playback is not available in this browser");
            }
            this._bytesAt = performance.now();
            this._readingGen = gen;
            this._watch(gen);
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
            if (this._readingGen === gen) {
                this._readingGen = 0;
            }
            if (gen === this._gen) {
                this.playingKey = null;
                this.playingChat = null;
                this.loading = false;
                this._reader = null;
                this._abort = null;
                this._setSessionType("auto");
            }
        }
    },

    // how long the audio clock may stand still with audio queued before the reading
    // is given up (it's resumed every tick before that)
    STALL_MS: 4000,
    // how long the TTS stream may send nothing while there's nothing left to play
    SILENT_STREAM_MS: 30000,

    // a reading must never hang in "speaking": a context whose clock doesn't move
    // (suspended, interrupted, or broken by the mic on iOS) or a stream that stops
    // delivering ends the reading with an error instead
    _watch(gen) {
        const TICK = 500;
        let lastTime = -1;
        let still = 0;
        const tick = () => {
            // stopped, replaced, or finished
            if (gen !== this._gen || this._readingGen !== gen) {
                return;
            }
            const ctx = this._ctx;
            if (!ctx || ctx.state === "closed") {
                this._stalled(gen, "the audio output was closed.");
                return;
            }
            const queued = this._begun && this._cursor > ctx.currentTime;
            if (queued && ctx.currentTime === lastTime) {
                still += TICK;
                ctx.resume().catch(() => {});
                if (still >= this.STALL_MS) {
                    this._stalled(gen, "the browser paused audio. Tap the speaker button on the reply to play it.");
                    return;
                }
            } else {
                still = 0;
            }
            lastTime = ctx.currentTime;
            if (!queued && performance.now() - this._bytesAt > this.SILENT_STREAM_MS) {
                this._stalled(gen, "the speech server stopped sending audio.");
                return;
            }
            setTimeout(tick, TICK);
        };
        setTimeout(tick, TICK);
    },

    _stalled(gen, why) {
        if (gen !== this._gen) {
            return;
        }
        // replaced at the next tap, so the next reading gets a working context
        this._stale = true;
        this.stopPlayback();
        this.error = `Couldn't read the reply aloud: ${why}`;
        console.warn(this.error);
        try { Alpine.store("ui").notify(this.error); } catch (e) {}
    },

    async _streamPiece(piece, gen, signal) {
        this._bytesAt = performance.now();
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
                    this._bytesAt = performance.now();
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

    // stream sample rate -> context sample rate, continuous across blocks. a buffer at
    // a rate other than the context's is resampled by the browser on its own, edges
    // included, so the seams between blocks click - audibly so when the ratio isn't
    // whole (24 kHz speech on a 44.1 kHz headphone output). linear interpolation that
    // carries its position and last sample over keeps the joins seamless
    _rs: null,
    _resample(x, inRate, outRate) {
        let rs = this._rs;
        if (!rs || rs.inRate !== inRate || rs.outRate !== outRate) {
            rs = this._rs = { inRate, outRate, step: inRate / outRate, pos: 0, prev: 0 };
        }
        const n = x.length;
        const out = new Float32Array(Math.ceil((n + 2) / rs.step) + 1);
        let k = 0;
        let pos = rs.pos;
        // pos is an input index; -1 is the previous block's last sample
        while (true) {
            const i = Math.floor(pos);
            if (i + 1 > n - 1) {
                break;
            }
            const a = i < 0 ? rs.prev : x[i];
            out[k++] = a + (x[i + 1] - a) * (pos - i);
            pos += rs.step;
        }
        rs.pos = pos - n;
        rs.prev = x[n - 1];
        return out.subarray(0, k);
    },

    // little-endian 16-bit PCM -> an AudioBuffer scheduled right after the previous one
    _cursorFrame: 0,         // _cursor in whole context frames, so blocks join sample-exactly
    _schedule(bytes, rate, gen) {
        if (gen !== this._gen || !this._ctx) {
            return;
        }
        const ctx = this._ctx;
        const sr = ctx.sampleRate;
        const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
        const n = bytes.byteLength / 2;
        if (!n) {
            return;
        }
        let samples = new Float32Array(n);
        for (let i = 0; i < n; i++) {
            samples[i] = view.getInt16(i * 2, true) / 32768;
        }
        if (rate !== sr) {
            samples = this._resample(samples, rate, sr);
            if (!samples.length) {
                return;
            }
        }
        const buffer = ctx.createBuffer(1, samples.length, sr);
        buffer.getChannelData(0).set(samples);
        // starting fresh, or after the stream fell behind: begin a short lead from now
        const earliest = Math.ceil((ctx.currentTime + (this._sources.size ? 0.02 : this.LEAD_SEC)) * sr);
        const startFrame = Math.max(this._cursor > 0 ? this._cursorFrame : 0, earliest);
        const source = ctx.createBufferSource();
        source.buffer = buffer;
        source.connect(ctx.destination);
        source.onended = () => this._sources.delete(source);
        this._sources.add(source);
        source.start(startFrame / sr);
        this._cursorFrame = startFrame + samples.length;
        this._cursor = this._cursorFrame / sr;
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
        this.endTalk();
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
        this._rs = null;
        this._begun = false;
        this.playingKey = null;
        this.playingChat = null;
        this.loading = false;
        this._setSessionType("auto");
    }
};
