// standalone: node tests/test_docs_panel.js
// Docs sidebar panel: modules/docs/webui/assets/js/docs.js
// an action's error stays in the footer after the list reload that follows it.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const sourcePath = path.join(__dirname, '..', 'modules', 'docs', 'webui', 'assets', 'js', 'docs.js');

function makePanel({ post, docs = [] } = {}) {
    const source = fs.readFileSync(sourcePath, 'utf8');
    const stores = {};
    const listeners = {};
    const posts = [];

    const context = {
        console: { log() {}, warn() {}, error() {} },
        JSON, Math, Date, Map, Set, Object, Array, Number, String, Promise, Error,
        setTimeout: () => 0,
        clearTimeout: () => {},
        window: { confirm: () => true },
        document: {
            addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
        },
        simpleApiFetch: async () => ({ docs, auto_describe: true, max_file_size_mb: 15 }),
        simpleApiPost: async (url, body) => {
            posts.push({ url, body });
            if (post) return post(url, body);
            return {};
        },
    };
    context.Alpine = {
        store(name, value) {
            if (arguments.length === 2) stores[name] = value;
            return stores[name];
        },
    };

    vm.runInNewContext(`${source}\nthis.__PANEL = DOCS_PANEL;`, context);
    const panel = context.__PANEL;
    panel.folder = 'user';
    return { panel, posts };
}

const tests = [];
const test = (name, fn) => tests.push({ name, fn });

const refuse = message => async () => { throw message; };
const doc = { name: 'brand.md', description: 'Mine', kind: 'file', pending: false };

test('a failed rename keeps its error after the reload', async () => {
    const { panel } = makePanel({ post: refuse("There is already a doc named 'other.md'"), docs: [doc] });
    panel.startRename(doc);
    panel.renameText = 'other.md';
    await panel.saveRename(doc);
    assert.match(panel.error, /already a doc named 'other\.md'/);
    assert.equal(panel.renaming, 'brand.md', 'the rename box stays open');
});

test('a failed delete keeps its error after the reload', async () => {
    const { panel } = makePanel({ post: refuse('There is no doc named \'brand.md\''), docs: [doc] });
    await panel.remove(doc);
    assert.match(panel.error, /no doc named/);
});

test('a failed description save keeps its error after the reload', async () => {
    const { panel } = makePanel({ post: refuse('Invalid doc name'), docs: [doc] });
    panel.startEdit(doc);
    panel.editText = 'New text';
    await panel.saveDescription(doc);
    assert.match(panel.error, /Invalid doc name/);
    // the box stays open with what was typed
    assert.equal(panel.editing, 'brand.md');
    assert.equal(panel.editText, 'New text');

    await panel.describeWithAi(doc);
    assert.match(panel.error, /Invalid doc name/);
    assert.equal(panel.editing, 'brand.md');
    assert.equal(panel.editText, 'New text');
});

test('a description that saves closes the box', async () => {
    const { panel } = makePanel({ docs: [doc] });
    panel.startEdit(doc);
    panel.editText = 'New text';
    await panel.saveDescription(doc);
    assert.equal(panel.editing, null);

    panel.startEdit(doc);
    await panel.describeWithAi(doc);
    assert.equal(panel.editing, null);
});

test('a failed upload keeps its error and the file stays staged', async () => {
    const { panel } = makePanel({ post: refuse('Docs can be at most 15MB') });
    panel.readAsBase64 = async () => 'eA==';
    panel.staged = [{ file: {}, name: 'big.pdf', description: '' }];
    await panel.uploadStaged();
    assert.match(panel.error, /big\.pdf: .*at most 15MB/);
    assert.equal(panel.staged.length, 1);
});

test('an action that works clears an earlier error', async () => {
    const { panel } = makePanel({ docs: [doc] });
    panel.error = 'an old error';
    await panel.remove(doc);
    assert.equal(panel.error, '');
});

test('opening the list on its own still clears an old error', async () => {
    const { panel } = makePanel({ docs: [doc] });
    panel.error = 'an old error';
    await panel.loadUserDocs();
    assert.equal(panel.error, '');
});

(async () => {
    let failures = 0;
    for (const { name, fn } of tests) {
        try {
            await fn();
            console.log(`ok - ${name}`);
        } catch (e) {
            failures += 1;
            console.log(`not ok - ${name}\n  ${e && e.stack || e}`);
        }
    }
    console.log(`${tests.length - failures}/${tests.length} passed`);
    process.exit(failures ? 1 : 0);
})();
