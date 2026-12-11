const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync(
    'channels/webui/assets/js/stores/artifact.js',
    'utf8'
);

function makeStore({ chatFiles = {} } = {}) {
    const values = new Map();
    let selectedChat = 'chat-1';
    const fetched = [];
    const context = {
        Alpine: { store: () => ({ get selectedChat() { return selectedChat; } }) },
        localStorage: {
            getItem: key => values.get(key) ?? null,
            setItem: (key, value) => values.set(key, value)
        },
        URLSearchParams,
        document: { getElementById: () => null },
        simpleApiFetch: async url => {
            fetched.push(url);
            const params = new URLSearchParams(url.split('?')[1]);
            // /api/chat-files
            if (url.startsWith('/api/chat-files?')) {
                const chatId = params.get('chat_id');
                return { sandbox: 'coder', folder: `chat-files/${chatId}`, files: chatFiles[chatId] || [] };
            }
            // /api/artifact-token
            return { token: `T(${params.get('folder')})` };
        }
    };
    vm.runInNewContext(`${source}\nthis.artifactStore = ARTIFACT_STORE;`, context);
    const store = context.artifactStore;
    store.init();
    return { store, values, fetched, selectChat: id => { selectedChat = id; } };
}

const call = (name, sandbox, path, id) => ({
    id,
    function: { name, arguments: JSON.stringify({ sandbox, path, content: '<html></html>' }) }
});
const history = (...calls) => [{ role: 'assistant', messages: [{ role: 'assistant', tool_calls: calls }] }];
const plain = value => JSON.parse(JSON.stringify(value));
const settle = () => new Promise(resolve => setImmediate(resolve));

(async () => {

// single site, restored from history: panel stays closed, persisted
{
    const { store, values } = makeStore();
    store.restoreFromHistory('chat-1', history(call('coder_file_create', 'project', 'site/index.html')));

    assert.equal(store.current.folder, 'site');
    assert.equal(store.currentPage, 'site/index.html');
    // file urls wait for the site's signed token, then carry it as a path prefix
    assert.equal(store.entryUrl, null);
    await settle();
    assert.equal(store.entryUrl, '/api/artifact/T(site)/project/site/index.html');
    assert.equal(store.open, false);
    assert.equal(values.has('openlumara_artifact'), true);
}

// separate prototypes become separate sites; pages of one site group together
{
    const { store } = makeStore();
    store.restoreFromHistory('chat-1', history(
        call('coder_file_create', 'coder', 'bakery/index.html'),
        call('coder_file_create', 'coder', 'bakery/about.html'),
        call('coder_file_create', 'coder', 'coder/bakery/blog/post.html'),  // sandbox-prefixed path
        call('coder_file_create', 'coder', 'portfolio/index.html'),
    ));

    assert.deepEqual(plain(store.sites.map(s => s.folder)), ['portfolio', 'bakery']);
    assert.equal(store.current.folder, 'portfolio');

    store.selectSite('coder:bakery');
    assert.deepEqual(plain(store.pages), ['bakery/index.html', 'bakery/about.html', 'bakery/blog/post.html']);
    assert.equal(store.currentPage, 'bakery/index.html');
    assert.equal(store.pageLabel('bakery/blog/post.html'), 'blog/post.html');

    store.selectPage('bakery/about.html');
    store.entryUrl;
    await settle();
    assert.equal(store.entryUrl, '/api/artifact/T(bakery)/coder/bakery/about.html');

    // a later history rebuild keeps the user's own pick
    store.restoreFromHistory('chat-1', history(
        call('coder_file_create', 'coder', 'bakery/index.html'),
        call('coder_file_create', 'coder', 'bakery/about.html'),
        call('coder_file_create', 'coder', 'portfolio/index.html'),
    ));
    assert.equal(store.current.folder, 'bakery');
    assert.equal(store.currentPage, 'bakery/about.html');
}

// a root index.html doesn't swallow other sites, and an opened entry above an
// existing site absorbs it
{
    const { store } = makeStore();
    store.restoreFromHistory('chat-1', history(
        call('coder_file_create', 'coder', 'index.html'),
        call('coder_file_create', 'coder', 'shop/blog/post.html'),
        call('coder_open_preview', 'coder', 'shop/index.html'),
    ));
    assert.deepEqual(plain(store.sites.map(s => s.folder)), ['shop', '']);
    assert.deepEqual(plain(store.current.pages), ['shop/blog/post.html', 'shop/index.html']);
    assert.equal(store.current.entry, 'shop/index.html');
}

// streaming: partial argument JSON is ignored, each call is handled once, and
// a manual close mid-stream isn't undone by the next chunk
{
    const { store } = makeStore();
    const partial = { id: 'a', function: { name: 'coder_file_create', arguments: '{"sandbox":"coder","path":"site/about.htm' } };
    store.recordToolCall(partial, 'a');
    assert.equal(store.current, null);

    const opened = call('coder_open_preview', 'coder', 'site/index.html', 'b');
    store.recordToolCall(opened, 'b');
    assert.equal(store.open, true);

    store.close();
    store.recordToolCall(opened, 'b');  // re-sent with the next chunk
    assert.equal(store.open, false);

    store.finalize();
    assert.equal(store.open, false);

    // file writes only open the panel once the stream completes
    store.recordToolCall(call('coder_file_edit', 'coder', 'site/index.html', 'c'), 'c');
    assert.equal(store.open, false);
    store.finalize();
    assert.equal(store.open, true);
}

// attachments target the active site unless the user opted out
{
    const { store } = makeStore();
    assert.equal(store.attachTarget, null);
    store.restoreFromHistory('chat-1', history(call('coder_file_create', 'coder', 'bakery/index.html')));
    assert.deepEqual(plain(store.attachTarget), { sandbox: 'coder', folder: 'bakery' });
    store.mediaUrl({ path: 'media/hero.jpg' });
    await settle();
    assert.equal(store.mediaUrl({ path: 'media/hero.jpg' }), '/api/artifact/T(bakery)/coder/bakery/media/hero.jpg');
    store.saveAttachments = false;
    assert.equal(store.attachTarget, null);
}

// pending previews are keyed by run, not by the globally visible chat
{
    const { store, selectChat } = makeStore();
    const visible = call('coder_file_create', 'coder', 'run-1/index.html', 'r1');
    const hidden = call('coder_file_create', 'coder', 'run-2/index.html', 'r2');
    store.recordToolCall(visible, 'r1', 'run-1', 'chat-1');
    store.recordToolCall(hidden, 'r2', 'run-2', 'chat-2');

    // finalizing a background run must not open a panel over the active chat
    store.finalize('run-2');
    assert.equal(store.open, false);
    assert.deepEqual(plain(Object.keys(store.pendingByRun)), ['run-1']);

    store.finalize('run-1');
    assert.equal(store.open, true);
    assert.deepEqual(plain(Object.keys(store.pendingByRun)), []);

    // a manual close still wins across the run boundary
    store.recordToolCall(hidden, 'r4', 'run-4', 'chat-2');
    store.close();
    selectChat('chat-2');
    store.finalize('run-4');
    assert.equal(store.open, false);
}

// stopped runs release their artifact state without opening a preview
{
    const { store } = makeStore();
    const callSite = call('coder_file_create', 'coder', 'cancelled/index.html', 'rx');
    store.recordToolCall(callSite, 'rx', 'run-x', 'chat-1');
    assert.ok(store.pendingByRun['run-x']);
    store.cancelRun('run-x');
    assert.equal(store.pendingByRun['run-x'], undefined);
    assert.equal(store._seenByRun.get('run-x'), undefined);
}

// a chat with attachments (no site) offers the panel with only the files tab
{
    const { store } = makeStore();
    assert.equal(store.available, false);
    store.restoreFromHistory('chat-1', [
        { role: 'user', messages: [{ role: 'user', content: [], _metadata: { chat_files: { sandbox: 'coder', folder: 'chat-files/chat-1' } } }] }
    ]);
    assert.equal(store.current, null);
    assert.equal(store.hasFiles, true);
    assert.equal(store.available, true);
    assert.equal(store.activeTab, 'files');
    assert.equal(store.siteLabel(store.current), 'Chat files');
    store.toggle();
    assert.equal(store.open, true);

    // a later full reload never forgets the files (they may sit in an older page)
    store.restoreFromHistory('chat-1', history(call('coder_file_read', 'coder', 'notes.txt')));
    assert.equal(store.hasFiles, true);
}

// with a site, the chosen tab is used; files are flagged by tool calls on the chat's folder
{
    const { store } = makeStore();
    store.restoreFromHistory('chat-1', history(call('coder_file_create', 'coder', 'site/index.html')));
    assert.equal(store.hasFiles, false);
    store.tab = 'media';
    assert.equal(store.activeTab, 'media');

    const pdfCall = {
        id: 'p',
        function: { name: 'pdf_assemble', arguments: JSON.stringify({ sandbox: 'coder', output_path: 'out.pdf', parts: [{ path: 'coder/chat-files/chat-1/a.pdf' }] }) }
    };
    assert.equal(store._touchesChatFiles(pdfCall, 'chat-1'), 'write');
    assert.equal(store._touchesChatFiles(pdfCall, 'chat-2'), null);
    assert.equal(store._touchesChatFiles(call('coder_file_read', 'coder', 'chat-files/chat-1/a.pdf'), 'chat-1'), 'read');
    assert.equal(store._touchesChatFiles({ function: { name: 'coder_file_create', arguments: '{"sandbox":"coder","path":"chat-files/chat-1/a' } }, 'chat-1'), null);

    store.restoreFromHistory('chat-1', history(call('coder_file_create', 'coder', 'site/index.html'),
        call('coder_file_read', 'coder', 'chat-files/chat-1/brief.pdf')));
    assert.equal(store.hasFiles, true);
    assert.equal(store.current.folder, 'site');
}

// a run that writes into the chat's files opens the files tab when it ends; reads don't
{
    const { store, fetched } = makeStore({ chatFiles: { 'chat-1': [{ name: 'brief-edited.pdf', kind: 'pdf', size: 10 }] } });
    store.recordToolCall(call('coder_file_read', 'coder', 'chat-files/chat-1/brief.pdf', 'r'), 'r', 'run-1', 'chat-1');
    store.finalize('run-1');
    assert.equal(store.open, false);
    assert.equal(store.hasFiles, true);

    const made = {
        id: 'w',
        function: { name: 'pdf_create', arguments: JSON.stringify({ sandbox: 'coder', path: 'chat-files/chat-1/brief-edited.pdf', content: 'x' }) }
    };
    store.recordToolCall(made, 'w', 'run-2', 'chat-1');
    assert.equal(store.open, false);
    store.finalize('run-2');
    assert.equal(store.open, true);
    assert.equal(store.activeTab, 'files');
    // the list is only fetched once the tab reads it
    assert.equal(fetched.filter(u => u.startsWith('/api/chat-files')).length, 0);
    assert.equal(store.chatFiles, null);
    await settle();
    assert.deepEqual(plain(store.chatFiles.files.map(f => f.name)), ['brief-edited.pdf']);
    assert.equal(store.chatFiles.folder, 'chat-files/chat-1');

    // a background refresh only touches lists already loaded
    await store.refreshFiles('chat-2', { load: false });
    assert.equal(fetched.filter(u => u.includes('chat_id=chat-2')).length, 0);
    await store.refreshFiles('chat-1', { load: false });
    assert.equal(fetched.filter(u => u.includes('chat_id=chat-1')).length, 2);
}

// deletes refresh a loaded list without opening the panel; so does a stopped run
{
    const { store, fetched } = makeStore({ chatFiles: { 'chat-1': [] } });
    const del = call('coder_file_delete', 'coder', 'chat-files/chat-1/old.pdf', 'd');
    assert.equal(store._touchesChatFiles(del, 'chat-1'), 'remove');
    assert.equal(store._touchesChatFiles(call('coder_folder_delete', 'coder', 'chat-files/chat-1/out'), 'chat-1'), 'remove');
    const placeholder = { function: { name: 'coder_media_placeholder', arguments: JSON.stringify({ sandbox: 'coder', site_folder: 'chat-files/chat-1', name: 'hero' }) } };
    assert.equal(store._touchesChatFiles(placeholder, 'chat-1'), 'write');

    await store.refreshFiles('chat-1');
    const count = () => fetched.filter(u => u.includes('chat_id=chat-1')).length;
    assert.equal(count(), 1);

    store.recordToolCall(del, 'd', 'run-4', 'chat-1');
    store.finalize('run-4');
    assert.equal(store.open, false);
    await settle();
    assert.equal(count(), 2);

    store.recordToolCall(call('coder_file_delete', 'coder', 'chat-files/chat-1/b.pdf', 'd2'), 'd2', 'run-5', 'chat-1');
    store.cancelRun('run-5');
    await settle();
    assert.equal(count(), 3);
}

// a site run wins over files: the panel opens on the preview
{
    const { store } = makeStore();
    store.recordToolCall(call('coder_file_create', 'coder', 'chat-files/chat-1/page.html', 's'), 's', 'run-3', 'chat-1');
    store.finalize('run-3');
    assert.equal(store.open, true);
    assert.equal(store.activeTab, 'preview');
    assert.equal(store.hasFiles, true);
}

// the files tab: urls, what it shows itself, and the shown file following the chat
{
    const { store, selectChat } = makeStore({ chatFiles: { 'chat-1': [{ name: 'a b.pdf', kind: 'pdf' }, { name: 'logo.svg', kind: 'image' }] } });
    const pdf = { name: 'a b.pdf', kind: 'pdf' };
    assert.equal(store.chatFileUrl(pdf), '/api/chat-files/file?chat_id=chat-1&name=a+b.pdf');
    assert.equal(store.chatFileUrl(pdf, { download: true }), '/api/chat-files/file?chat_id=chat-1&name=a+b.pdf&download=1');
    assert.equal(store.canPreview(pdf), true);
    assert.equal(store.canPreview({ name: 'logo.svg', kind: 'image' }), false);
    assert.equal(store.canPreview({ name: 'x.zip', kind: 'file' }), false);
    assert.equal(store.fileExtension({ name: 'out/report.docx' }), 'DOCX');
    assert.equal(store.fileExtension({ name: 'v1.2/README' }), 'FILE');
    assert.equal(store.formatSize(2048), '2.0 KB');

    await store.refreshFiles('chat-1');
    store.openChatFile(pdf);
    assert.equal(store.previewedFile.name, 'a b.pdf');
    selectChat('chat-2');
    assert.equal(store.previewedFile, null);
    selectChat('chat-1');
    store.closeFilePreview();
    assert.equal(store.previewedFile, null);
}

// the kebab menu opens the panel for any chat, even one with nothing in it yet
{
    const { store, selectChat, fetched } = makeStore();
    assert.equal(store.available, false);
    store.toggle();                       // the header button has nothing to open
    assert.equal(store.visible, false);

    store.openPanel();
    assert.equal(store.visible, true);
    assert.equal(store.activeTab, 'files');
    // the tab reading its list while the first load runs doesn't queue a second one
    assert.equal(store.chatFiles, null);
    await settle();
    await settle();
    assert.equal(fetched.filter(u => u.includes('chat_id=chat-1')).length, 1);

    // it belongs to that chat: another empty chat doesn't show it
    selectChat('chat-2');
    assert.equal(store.visible, false);
    selectChat('chat-1');
    assert.equal(store.visible, true);

    // the header button and the menu entry both close it
    store.toggle();
    assert.equal(store.visible, false);
    assert.equal(store.shownFor, null);
    store.openPanel();
    store.openPanel();
    assert.equal(store.visible, false);

    // no chat, nothing to open
    selectChat(null);
    store.openPanel();
    assert.equal(store.open, false);
}

console.log('artifact store: ok');
})().catch(e => { console.error(e); process.exit(1); });
