// diffForBackend (channels/webui/assets/js/processors/settings_flatten.js): a settings save
// sends only what changed since the panel loaded, so a panel left open elsewhere can't
// revert settings it didn't touch.
// Run: node tests\test_settings_diff.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('channels/webui/assets/js/processors/settings_flatten.js', 'utf8');
const context = {};
vm.runInNewContext(`${source}\nthis.diffForBackend = diffForBackend;`, context);
const diff = (current, original) => JSON.parse(JSON.stringify(context.diffForBackend(current, original)));

const loaded = () => ({
    modules: {
        enabled: ['identity', 'lists'],
        disabled: ['notes'],
        settings: {
            identity: { default_identity: null },
            lists: { pinned_lists_in_prompt: false, max_pinned_lists: 10 },
            http: { domain_whitelist: [], headers: { a: '1' } },
        },
    },
    api: { url: 'http://x', key: 'k' },
    replace_paths: [['modules', 'settings', 'http', 'headers']],
});

// nothing changed: nothing is sent, not even replace_paths
assert.deepEqual(diff(loaded(), loaded()), {});

// one module setting changed: only that key goes out, the stale rest of the panel stays home
let current = loaded();
current.modules.settings.lists.max_pinned_lists = 3;
assert.deepEqual(diff(current, loaded()), { modules: { settings: { lists: { max_pinned_lists: 3 } } } });

// null -> text, and a top-level core section
current = loaded();
current.modules.settings.identity.default_identity = 'You are TJ-GPT.';
current.api.url = 'http://y';
assert.deepEqual(diff(current, loaded()), {
    modules: { settings: { identity: { default_identity: 'You are TJ-GPT.' } } },
    api: { url: 'http://y' },
});

// a list field is sent whole when it changes
current = loaded();
current.modules.settings.http.domain_whitelist = ['example.com'];
assert.deepEqual(diff(current, loaded()), { modules: { settings: { http: { domain_whitelist: ['example.com'] } } } });

// module/channel on/off lists go out as toggles, never as whole lists
current = loaded();
current.modules.enabled = ['identity', 'notes'];
current.modules.disabled = ['lists'];
assert.deepEqual(diff(current, loaded()), { toggles: { modules: { enable: ['notes'], disable: ['lists'] } } });

// toggles and setting changes in the same section travel together
current = loaded();
current.modules.enabled = ['identity', 'lists', 'notes'];
current.modules.disabled = [];
current.modules.settings.lists.max_pinned_lists = 4;
assert.deepEqual(diff(current, loaded()), {
    modules: { settings: { lists: { max_pinned_lists: 4 } } },
    toggles: { modules: { enable: ['notes'], disable: [] } },
});

// the same names in another order are not a change
current = loaded();
current.modules.enabled = ['lists', 'identity'];
assert.deepEqual(diff(current, loaded()), {});

// a free-form object field is sent whole, with its replace path, so removed keys disappear
current = loaded();
current.modules.settings.http.headers = { b: '2' };
assert.deepEqual(diff(current, loaded()), {
    modules: { settings: { http: { headers: { b: '2' } } } },
    replace_paths: [['modules', 'settings', 'http', 'headers']],
});

// an unchanged object field is not replaced
current = loaded();
current.api.key = 'k2';
assert.equal(diff(current, loaded()).replace_paths, undefined);

// a section the original didn't have is sent in full
current = loaded();
current.modules.settings.scheduler = { checkins_welcome: true };
assert.deepEqual(diff(current, loaded()), { modules: { settings: { scheduler: { checkins_welcome: true } } } });

// false/0/"" are real changes, not "missing"
current = loaded();
current.modules.settings.lists.pinned_lists_in_prompt = true;
const original = loaded();
original.modules.settings.lists.pinned_lists_in_prompt = true;
current.modules.settings.lists.pinned_lists_in_prompt = false;
assert.deepEqual(diff(current, original), { modules: { settings: { lists: { pinned_lists_in_prompt: false } } } });

console.log('test_settings_diff: all passed');
