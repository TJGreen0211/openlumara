// standalone: node tests/test_docs_panel.js
// Docs sidebar panel: modules/docs/webui/assets/js/docs.js
// an action's error stays in the footer after the list reload that follows it; a whole doc
// card opens the doc; PDFs open in the browser's own viewer.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const sourcePath = path.join(__dirname, '..', 'modules', 'docs', 'webui', 'assets', 'js', 'docs.js');
const templatePath = path.join(__dirname, '..', 'modules', 'docs', 'webui', 'templates', 'sidebars', 'docs.html');

function makePanel({ post, docs = [], read = null } = {}) {
    const source = fs.readFileSync(sourcePath, 'utf8');
    const stores = {};
    const listeners = {};
    const posts = [];
    const urls = { made: [], revoked: [] };

    const context = {
        console: { log() {}, warn() {}, error() {} },
        JSON, Math, Date, Map, Set, Object, Array, Number, String, Promise, Error, Uint8Array, Blob, atob,
        URL: {
            createObjectURL(blob) {
                const url = `blob:test/${urls.made.length + 1}`;
                urls.made.push({ url, blob });
                return url;
            },
            revokeObjectURL(url) { urls.revoked.push(url); },
        },
        setTimeout: () => 0,
        clearTimeout: () => {},
        window: { confirm: () => true },
        document: {
            addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
        },
        simpleApiFetch: async url => {
            if (url.startsWith('/api/ext/docs/read') && read) return read(url);
            return { docs, auto_describe: true, max_file_size_mb: 15 };
        },
        simpleApiPost: async (url, body) => {
            posts.push({ url, body });
            if (post) return post(url, body);
            return {};
        },
    };
    stores.ui = { openModal() {}, closeModal() {} };
    context.Alpine = {
        store(name, value) {
            if (arguments.length === 2) stores[name] = value;
            return stores[name];
        },
    };

    vm.runInNewContext(`${source}\nthis.__PANEL = DOCS_PANEL;`, context);
    const panel = context.__PANEL;
    panel.folder = 'user';
    return { panel, posts, urls };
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

test('a PDF opens as the file itself, and closing the viewer frees it', async () => {
    const pdf = Buffer.from('%PDF-1.7 test');
    const { panel, urls } = makePanel({
        docs: [doc],
        read: async () => ({ path: 'guide.pdf', kind: 'pdf', data: pdf.toString('base64') }),
    });
    await panel.openFile({ path: 'guide.pdf' });
    assert.equal(panel.viewer.pdf, 'blob:test/1');
    assert.equal(urls.made[0].blob.type, 'application/pdf');
    assert.deepEqual(Buffer.from(await urls.made[0].blob.arrayBuffer()), pdf);
    assert.equal(panel.viewer.html, '', 'no extracted text');

    await panel.openFile({ path: 'guide.pdf' });
    assert.deepEqual(urls.revoked, ['blob:test/1'], 'opening another doc frees the last PDF');
    panel.closeViewer();
    assert.deepEqual(urls.revoked, ['blob:test/1', 'blob:test/2']);
    assert.equal(panel.viewer.pdf, '');
});

test('a slow read never fills a viewer opened after it', async () => {
    let release;
    const slow = new Promise(resolve => { release = resolve; });
    let calls = 0;
    const { panel, urls } = makePanel({
        read: async () => {
            calls += 1;
            if (calls === 1) {
                await slow;
                return { kind: 'pdf', data: 'eA==' };
            }
            return { kind: 'text', content: 'second', markdown: false };
        },
    });
    const first = panel.openFile({ path: 'old.pdf' });
    await panel.openFile({ path: 'new.md' });
    release();
    await first;
    assert.equal(panel.viewer.path, 'new.md');
    assert.equal(panel.viewer.pdf, '');
    assert.match(panel.viewer.html, /second/);
    assert.equal(urls.made.length, 0, 'no blob made for the old read');
});

// a stand-in for a clicked element: closest() walks its own ancestors, as the DOM's does
// even after the element was removed from the page
function element(className, parent = null) {
    return {
        className, parent,
        closest(selector) {
            const wanted = selector.split(',').map(s => s.trim().replace(/^\./, ''));
            for (let el = this; el; el = el.parent) {
                if (el.className.split(/\s+/).some(c => wanted.includes(c))) return el;
            }
            return null;
        },
    };
}

test('a click anywhere on a doc card opens the doc, but not from its buttons or forms', () => {
    const { panel } = makePanel({ docs: [doc] });
    const opened = [];
    panel.openUserDoc = d => opened.push(d.name);
    const card = element('docs-card sidebar-list-card');
    const top = element('docs-card-top', card);

    panel.openFromCard({ target: element('docs-description', card) }, doc);
    panel.openFromCard({ target: element('docs-name', element('docs-card-name', top)) }, doc);
    assert.deepEqual(opened, ['brand.md', 'brand.md'], 'the description and the name both open it');

    panel.openFromCard({ target: element('docs-action icon', element('docs-actions', top)) }, doc);
    assert.equal(opened.length, 2, 'the action buttons keep their clicks');

    // Cancel has already closed the form (renaming is null again) and the form is off the
    // page, but the click still comes from inside it
    const form = element('docs-inline-form', null);
    panel.renaming = null;
    panel.openFromCard({ target: element('docs-action', element('docs-inline-actions', form)) }, doc);
    assert.equal(opened.length, 2, 'a Cancel click never opens the doc');

    panel.renaming = 'brand.md';
    panel.openFromCard({ target: element('docs-description', card) }, doc);
    assert.equal(opened.length, 2, 'not while the card holds a form');
});

test('the doc card template uses openFromCard and leaves the name button to it', () => {
    const source = fs.readFileSync(templatePath, 'utf8');
    const card = source.match(/<article\b[^>]*\bdocs-card\b[^>]*>/s);
    assert.ok(card, 'expected the docs-card element');
    assert.match(card[0], /@click="openFromCard\(\$event, doc\)"/);
    const name = source.match(/<button[^>]*class="docs-card-name"[^>]*>/);
    assert.ok(name && !/@click/.test(name[0]), 'the name button lets its click reach the card');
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
