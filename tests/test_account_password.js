// USERS_STORE.changeOwnPassword posts the logged-in user's password change with CSRF.
// Run: node tests\test_account_password.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('channels/webui/assets/js/stores/users.js', 'utf8');
let posted = null;
const context = {
    document: {
        querySelector: () => ({ getAttribute: () => 'csrf-123' }),
        documentElement: { getAttribute: () => 'true' },
    },
    fetch: async (url, options) => {
        posted = { url, options };
        return { ok: true, json: async () => ({ success: true }) };
    },
    console,
};
vm.runInNewContext(`${source}\nthis.USERS_STORE = USERS_STORE;`, context);

(async () => {
    await context.USERS_STORE.changeOwnPassword('old secret', 'new secret');
    assert.equal(posted.url, '/api/me/password');
    assert.equal(posted.options.method, 'POST');
    assert.equal(posted.options.headers['X-CSRF-Token'], 'csrf-123');
    assert.deepEqual(JSON.parse(posted.options.body), {
        current_password: 'old secret',
        new_password: 'new secret',
    });
    console.log('test_account_password: all passed');
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
