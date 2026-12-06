/*
 * Recording regression tests for modules/meetings/webui/assets/js/meets.js:
 * the meeting captures the microphone only, a double Stop only finishes once,
 * the recorder's final chunk is flushed before the mic is released, and a
 * failed start removes the empty meeting chat it just created.
 *
 * Run: node tests\test_meeting_recording.js
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const repo = path.resolve(__dirname, '..');
const code = fs.readFileSync(
    process.env.OL_MEETS_JS || path.join(repo, 'modules/meetings/webui/assets/js/meets.js'), 'utf8');

function makeEnv(options = {}) {
    const events = [];
    const calls = { getUserMedia: [], getDisplayMedia: [], posts: [], deleted: [] };
    let seq = 0;
    const stream = { getTracks: () => [{ stop: () => events.push('track-stop') }] };
    const stores = {
        runs: { isBusy: () => false },
        chat: {
            chat: { id: 'viewed-chat', metadata: {} },
            selectedChat: 'viewed-chat',
            newCategory: async () => 'new-meeting-chat',
            reloadCurrent: async () => {},
            reloadChats: async () => {},
            reloadCategories: async () => {},
        },
        // a regular user's settings: no channels or modules sections. the instance's
        // voice setup comes from system data
        settings: {
            settings: {
                api: { voice_enabled: true },
            },
        },
        system: {
            data: {
                stt_available: options.sttAvailable !== false,
                stt_diarize_meetings: options.diarize !== false,
            },
        },
        voice: {
            recording: false,
            _starting: false,
            transcribing: false,
            isSupported: () => true,
            primeAudio() {},
            _dropPrimedAudio() {},
            startRecording: async () => {
                events.push('voice-start');
                return options.voiceStart !== false;
            },
            stopMeetingRecording: async () => { events.push('voice-stop'); },
            meetingElapsedSec: () => 42,
            onSegmentCommitted: null,
            onGap: null,
        },
        speech: { stopPlayback() {} },
        ui: {},
    };
    class Recorder {
        constructor() { this.state = 'recording'; events.push('recorder-created'); }
        static isTypeSupported() { return true; }
        start() {}
        stop() {
            events.push('recorder-stop');
            if (this.ondataavailable) {
                this.ondataavailable({ data: { size: 1 } });
            }
            this.state = 'inactive';
            setTimeout(() => { if (this.onstop) { this.onstop(); } }, 0);
        }
    }
    const context = {
        window: { addEventListener() {} },
        document: {
            visibilityState: 'visible',
            addEventListener() {},
            removeEventListener() {},
            documentElement: { getAttribute: () => '' },
            querySelector: () => null,
            addEventListener() {},
        },
        localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        navigator: {
            mediaDevices: {
                getUserMedia: async (constraints) => {
                    calls.getUserMedia.push(constraints);
                    return stream;
                },
                getDisplayMedia: async () => {
                    calls.getDisplayMedia.push(true);
                    throw new Error('screen capture is not allowed in a meeting');
                },
            },
            wakeLock: { request: () => Promise.reject(new Error('no wake lock')) },
        },
        crypto: { randomUUID: () => `m-${++seq}` },
        MediaRecorder: Recorder,
        Blob: class {},
        FormData: class {},
        URL: { createObjectURL: () => 'blob:x', revokeObjectURL() {} },
        setTimeout,
        clearTimeout,
        setInterval: () => 1,
        clearInterval() {},
        console: { warn() {}, log() {}, error() {} },
        Date, JSON, Promise, Set, Map, Array, Object, String, Number, RegExp,
        Alpine: { store: name => stores[name] || {} },
        queueSocketSend() {},
        newRunId: () => `run-${++seq}`,
        CLIENT_ID: 'client-1',
        SESSION_ID: 'sid-1',
        simpleApiFetch: async () => ({}),
        simpleApiPost: async (url, body) => {
            calls.posts.push({ url, body });
            if (options.postError && url.indexOf(options.postError) !== -1) {
                throw new Error(options.postError);
            }
            return {};
        },
        fetch: async () => ({ json: async () => ({ success: true, data: {} }) }),
        CHAT_CACHE: { delete() {} },
        RecordingStore: {
            pruneMeetings: async () => {},
            saveFragment: async () => { events.push('recorder-data-stored'); },
            deleteMeeting: async (id) => { calls.deleted.push(id); },
            getMeeting: async () => null,
        },
    };
    vm.createContext(context);
    vm.runInContext(code, context);
    return {
        meets: vm.runInContext('MEETS_STORE', context),
        events, calls, stores, stream, Recorder,
    };
}

(async () => {
    {
        const { meets, calls, stream } = makeEnv();
        const acquired = await meets._acquireMeetingStream();
        assert.equal(acquired, stream);
        assert.equal(calls.getDisplayMedia.length, 0, 'meetings must never request screen or tab capture');
        assert.equal(calls.getUserMedia.length, 1);
        assert.equal(JSON.stringify(calls.getUserMedia[0]), JSON.stringify({
            audio: { echoCancellation: false, noiseSuppression: false },
        }), 'far-end room audio needs the mic with DSP off');
    }

    {
        const { meets, events } = makeEnv();
        meets.active = true;
        meets._stopping = true;
        await meets.stopMeeting();
        assert.equal(events.length, 0, 'the stop latch must block re-entry while a stop is in flight');
    }

    {
        const { meets, events } = makeEnv();
        meets.active = true;
        meets.meetingId = 'm-recorded';
        meets._stream = { getTracks: () => [{ stop: () => events.push('track-stop') }] };
        meets._makeRecorder();
        await Promise.all([meets.stopMeeting(), meets.stopMeeting()]);

        assert.equal(events.filter(e => e === 'voice-stop').length, 1, 'a double Stop must finish once');
        const stored = events.indexOf('recorder-data-stored');
        const voiceStopped = events.indexOf('voice-stop');
        const micStopped = events.indexOf('track-stop');
        assert.ok(stored !== -1 && stored < voiceStopped,
            `the final recorder chunk must land before the voice pipeline stops: ${events.join(',')}`);
        assert.ok(voiceStopped < micStopped,
            `the voice pipeline must drain before the mic tracks stop: ${events.join(',')}`);
    }

    {
        const { meets, calls } = makeEnv({ voiceStart: false });
        await meets.startMeeting();

        assert.ok(calls.posts.some(p => p.url === '/api/chat/delete/new-meeting-chat'),
            `a failed start must delete the empty chat it made: ${calls.posts.map(p => p.url).join(',')}`);
        assert.equal(meets.chatId, null);
        assert.equal(meets._madeChatId, null);
        assert.equal(meets.active, false);
    }

    {
        // the settings store holds no modules section for a regular user (and none at
        // all before Settings opens): the diarization switch must come from system data
        const on = makeEnv();
        assert.equal(on.meets._diarizeEnabled(), true,
            "a regular user's settings must not turn meeting diarization off");
        const off = makeEnv({ diarize: false });
        assert.equal(off.meets._diarizeEnabled(), false);
    }

    {
        // no speech server anywhere: start refuses before making a chat
        const { meets, calls } = makeEnv({ sttAvailable: false });
        await meets.startMeeting();
        assert.ok(!calls.posts.some(p => p.url === '/api/chat/new'), 'no chat without a speech server');
        assert.ok(/No transcription server/.test(meets.error || ''), `expected the server error, got ${meets.error}`);
    }

    console.log('meeting recording: ok');
})().catch(err => {
    console.error(err);
    process.exit(1);
});
