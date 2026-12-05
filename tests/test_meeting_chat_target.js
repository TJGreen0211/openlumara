/*
 * Meeting chat-target tests for modules/meetings/webui/assets/js/meets.js:
 * transcript and notes are queued against the meeting chat id even when the
 * user is viewing another chat, and notes do not start while that chat is busy.
 *
 * Run: node tests\test_meeting_chat_target.js
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const repo = path.resolve(__dirname, '..');
const code = fs.readFileSync(path.join(repo, 'modules/meetings/webui/assets/js/meets.js'), 'utf8');

function makeEnv(busy = false) {
    const sent = [];
    let seq = 0;
    const stores = {
        runs: { isBusy: () => busy },
        chat: { chat: { id: 'viewed-chat', metadata: {} }, selectedChat: 'viewed-chat' },
        settings: { settings: {} },
        voice: { recording: false, isSupported: () => true },
        speech: { stopPlayback() {} },
        ui: {},
    };
    const context = {
        window: { addEventListener() {} },
        document: { documentElement: { getAttribute: () => '' }, querySelector: () => null, addEventListener() {} },
        localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        navigator: {},
        setTimeout,
        clearTimeout,
        console: { warn() {}, log() {}, error() {} },
        Date,
        JSON,
        Promise,
        Set,
        Map,
        Array,
        Object,
        String,
        Number,
        RegExp,
        Alpine: { store: name => stores[name] || {} },
        queueSocketSend: message => sent.push(message),
        newRunId: () => `run-${++seq}`,
        CLIENT_ID: 'client-1',
        SESSION_ID: 'sid-1',
        simpleApiPost: () => Promise.resolve(),
        simpleApiFetch: () => Promise.resolve({}),
        RecordingStore: { getMeeting: () => Promise.resolve(null) },
    };
    vm.createContext(context);
    vm.runInContext(code, context);
    return { meets: vm.runInContext('MEETS_STORE', context), sent, stores };
}

(async () => {
    {
        const { meets, sent } = makeEnv(false);
        meets.chatId = 'meeting-chat';
        meets.title = 'QA Planning';
        meets.segments = [
            { tsSec: 0, text: 'Hello team.' },
            { tsSec: 5, text: 'Ship on Friday.' }
        ];
        meets.durationSec = 42;
        meets.wordCount = 5;
        await meets._sendTranscript();

        assert.equal(sent.length, 1);
        assert.equal(sent[0].type, 'user_message');
        assert.equal(sent[0].chat_id, 'meeting-chat');
        assert.notEqual(sent[0].chat_id, 'viewed-chat');
        assert.match(sent[0].content, /<transcript>/);
        assert.match(sent[0].content, /Ship on Friday/);
        assert.equal(sent[0].run_id, 'run-1');
        assert.equal(sent[0].client_id, 'client-1');
        assert.equal(sent[0].sid, 'sid-1');
    }

    {
        const { meets, sent } = makeEnv(false);
        meets.chatId = 'meeting-chat';
        meets._notesLabelled = false;
        meets.attendees = '';
        await meets.generateNotes();
        assert.equal(sent.length, 1);
        assert.equal(sent[0].chat_id, 'meeting-chat');
        assert.match(sent[0].content, /meeting notes again/);
    }

    {
        const { meets, sent, stores } = makeEnv(true);
        meets.chatId = 'meeting-chat';
        await meets.generateNotes();
        assert.equal(sent.length, 0, 'busy meeting chats must not get a second run');
    }

    {
        // the user opens another chat while the meeting chat is being created: the
        // meeting must use the id the server created, not the chat on screen
        const { meets, stores } = makeEnv(false);
        stores.chat.newCategory = async () => {
            stores.chat.chat = { id: 'chat-the-user-clicked', metadata: {} };
            stores.chat.selectedChat = 'chat-the-user-clicked';
            return 'new-meeting-chat';
        };
        meets.title = 'Meeting';
        await meets._createMeetingChat();
        assert.equal(meets.chatId, 'new-meeting-chat');
    }

    {
        // no id back from the server: fail the start rather than fall back to the viewed chat
        const { meets, stores } = makeEnv(false);
        stores.chat.newCategory = async () => undefined;
        await assert.rejects(() => meets._createMeetingChat());
        assert.equal(meets.chatId, null);
    }

    console.log('meeting chat target: ok');
})().catch(err => {
    console.error(err);
    process.exit(1);
});
