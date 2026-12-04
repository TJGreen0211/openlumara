// standalone: node tests/test_command_suggestions.js
// the slash command suggestions (channels/webui/assets/js/stores/commands.js)
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'assets', 'js', 'stores', 'commands.js'), 'utf8');

const chat = { user_input: '' };
const context = {
    console,
    requestAnimationFrame: (fn) => fn(),
    simpleApiFetch: async () => ({ prefix: '/', commands: [] }),
    Alpine: { store: (name) => (name === 'chat' ? chat : null) },
};
vm.createContext(context);
vm.runInContext(`${source}\nthis.store = COMMANDS_STORE;`, context);
const store = context.store;

store.loaded = true;
store.list = [
    { usage: '/new', name: 'new', description: 'starts a new session', group: 'core' },
    { usage: '/chat', name: 'chat', description: 'show details', group: 'core' },
    { usage: '/chat rename <name>', name: 'chat', description: 'renames', group: 'core' },
    { usage: '/chats <page number>', name: 'chats', description: 'list', group: 'core' },
    { usage: '/remind <text>', name: 'remind', description: 'reminder', group: 'scheduler' },
];
const typed = (text) => { chat.user_input = text; store.update(text); return [...store.matches].map(c => c.usage); };
const key = (name, extra = {}) => {
    const event = { key: name, shiftKey: false, isComposing: false, preventDefault() {}, stopPropagation() {}, ...extra };
    return store.onKeydown(event, null);
};

// not a command: closed
assert.deepStrictEqual(typed('hello'), []);
assert.strictEqual(store.open, false);

// the prefix alone lists everything (up to the cap)
assert.strictEqual(typed('/').length, 5);

// prefix matches first, then names containing the word
assert.deepStrictEqual(typed('/cha'), ['/chat', '/chat rename <name>', '/chats <page number>']);
assert.deepStrictEqual(typed('/min'), ['/remind <text>']);

// a placeholder is cut off, with a space for the argument
assert.strictEqual(store.completion(store.list[2]), '/chat rename ');
assert.strictEqual(store.completion(store.list[0]), '/new');

// Tab fills in the picked one
typed('/chat r');
assert.ok(key('Tab'));
assert.strictEqual(chat.user_input, '/chat rename ');
assert.strictEqual(store.open, false);

// Down then Enter picks the second
typed('/cha');
key('ArrowDown');
assert.strictEqual(store.selected, 1);
assert.ok(store.takesEnter({ shiftKey: false }));
assert.ok(key('Enter'));
assert.strictEqual(chat.user_input, '/chat rename ');

// a command typed in full: Enter sends as usual
typed('/chat');
assert.strictEqual(store.open, true);
assert.strictEqual(store.takesEnter({ shiftKey: false }), false);
assert.strictEqual(key('Enter'), false);

// exactly a command with no other match: nothing to suggest
assert.deepStrictEqual(typed('/new'), []);

// Escape closes it until the text changes
typed('/c');
assert.ok(key('Escape'));
assert.strictEqual(store.open, false);
store.update('/c');
assert.strictEqual(store.open, false);
typed('/ch');
assert.strictEqual(store.open, true);

// arguments past the command: closed
assert.deepStrictEqual(typed('/chat rename my chat'), []);

console.log('command suggestions: ok');
