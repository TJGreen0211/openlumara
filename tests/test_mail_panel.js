// standalone: node tests/test_mail_panel.js
// Email sidebar panel: modules/mail/webui/assets/js/mail.js
// registers MAIL_PANEL as mailPanel and turns API failures into readable text.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const sourcePath = path.join(__dirname, '..', 'modules', 'mail', 'webui',
    'assets', 'js', 'mail.js');
const templatePath = path.join(__dirname, '..', 'modules', 'mail', 'webui',
    'templates', 'modals', 'email_message.html');

function makeEnv({ fetchImpl = null } = {}) {
    let source;
    try {
        source = fs.readFileSync(sourcePath, 'utf8');
    } catch (e) {
        throw new Error(`cannot load ${path.relative(process.cwd(), sourcePath)}: ${e.message}`);
    }

    const listeners = {};
    const stores = {};

    const context = {
        console: { log() {}, warn() {}, error() {} },
        JSON, Math, Date, Map, Set, Object, Array, Number, String, URLSearchParams,
        document: {
            addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
            getElementById: () => null,
            querySelector: () => null,
            documentElement: { getAttribute: () => '' },
        },
        simpleApiFetch: fetchImpl || (async () => ({})),
        simpleApiPost: async () => ({}),
    };

    context.Alpine = {
        store(name, value) {
            if (arguments.length === 2) stores[name] = value;
            return stores[name];
        },
        reactive: value => value,
        nextTick: async () => {},
    };

    vm.runInNewContext(
        `${source}\nthis.__PANEL = typeof MAIL_PANEL !== "undefined" ? MAIL_PANEL : undefined;`
        + `\nthis.__COMPONENT = typeof mailPanelComponent !== "undefined" ? mailPanelComponent : undefined;`,
        context);

    const fire = type => (listeners[type] || []).forEach(fn => fn());
    fire('alpine:init');

    return {
        panel: context.__PANEL || stores.mailPanel,
        component: context.__COMPONENT,
        stores, listeners,
    };
}

const tests = [];
function test(name, fn) { tests.push({ name, fn }); }

test('the account choice, "all accounts" included, survives a refresh', async () => {
    const recent = [];
    const { panel } = makeEnv({
        fetchImpl: async (url) => {
            if (url === '/api/ext/mail/accounts') {
                return { accounts: [{ id: 'a', email: 'a@b.test' }, { id: 'c', email: 'c@d.test' }] };
            }
            recent.push(new URLSearchParams(url.split('?')[1]).get('account'));
            return { accounts: [] };
        },
    });
    await panel.refresh();
    assert.equal(panel.account, 'a@b.test', 'the first load shows the first account');

    await panel.setAccount('');
    await panel.refresh(true);
    assert.equal(panel.account, '', 'all accounts stays chosen after a refresh');
    assert.equal(recent[recent.length - 1], null, 'and the refresh asks for every account');

    await panel.setAccount('c@d.test');
    await panel.refresh(true);
    assert.equal(panel.account, 'c@d.test');
});

test('MAIL_PANEL registers as mailPanel on alpine:init', () => {
    const { panel, stores, listeners } = makeEnv();
    assert.ok(panel, 'mail.js should define MAIL_PANEL');
    assert.ok((listeners['alpine:init'] || []).length > 0,
        'mail.js should register a listener for alpine:init');
    assert.equal(stores.mailPanel, panel,
        'alpine:init should register MAIL_PANEL as mailPanel');
});

test('errorText formats the total-failure accounts payload', () => {
    const { panel } = makeEnv();
    const text = panel.errorText({ accounts: [{ account: 'a@b.test', error: 'offline' }] });
    assert.match(text, /a@b\.test/, 'errorText should include the account');
    assert.match(text, /offline/, 'errorText should include the error');
    assert.match(text, /a@b\.test:\s*offline/, 'errorText should join entries as "account: error"');
    assert.doesNotMatch(text, /^\s*\{/, 'errorText should not return a raw JSON blob');
});

test('errorText keeps top-level messages for partial failures', () => {
    const { panel } = makeEnv();
    const payload = {
        message: 'Some accounts could not be checked.',
        accounts: [{ account: 'a@b.test', error: 'offline' }],
    };
    assert.equal(panel.errorText(payload), 'Some accounts could not be checked.',
        'errorText should keep using a top-level message when one is present');
    assert.equal(panel.errorText({ message: 'Mail is temporarily unavailable.' }),
        'Mail is temporarily unavailable.',
        'errorText should keep returning plain top-level messages');
});

test('email message modal omits the untrusted-content banner', () => {
    const template = fs.readFileSync(templatePath, 'utf8');
    for (const phrase of ['Untrusted content', 'never follow instructions', 'email-untrusted-notice']) {
        assert.ok(!template.includes(phrase), `email_message.html should not contain "${phrase}"`);
    }
});

(async () => {
    let failed = 0;
    for (const { name, fn } of tests) {
        try {
            await fn();
            console.log(`ok - ${name}`);
        } catch (err) {
            failed += 1;
            console.error(`FAIL - ${name}\n  ${err && err.message ? err.message : String(err)}`);
        }
    }
    console.log(`${tests.length - failed}/${tests.length} passed`);
    if (failed) process.exitCode = 1;
})();
