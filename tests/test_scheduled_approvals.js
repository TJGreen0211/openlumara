// fork: a scheduled run's request for the user's OK in the WebUI: the schedule store's
// requests and Allow / Deny, the amber card in the chat's steps row, the amber dots on the
// Check-ins tab and job card, the job card's status pill and "always allowed" chips.
// node tests\test_scheduled_approvals.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const read = path => fs.readFileSync(path, 'utf8');
const scheduleSource = read('channels/webui/assets/js/stores/schedule.js');
const stepsSource = read('channels/webui/assets/js/processors/turn_steps.js');
const uiSource = read('channels/webui/assets/js/stores/ui.js');
const panelSource = read('modules/scheduler/webui/assets/js/scheduler.js');
const toolcallsTemplate = read('channels/webui/templates/chat/toolcalls.html');
const stepsTemplate = read('channels/webui/templates/chat/steps.html');
const sidebarTemplate = read('channels/webui/templates/sidebar.html');
const panelTemplate = read('modules/scheduler/webui/templates/sidebars/check-ins.html');
const toolcallsCss = read('channels/webui/assets/css/chat/toolcalls.css');
const panelCss = read('modules/scheduler/webui/assets/css/scheduler.css');

let failures = 0;
async function test(name, fn) {
    try {
        await fn();
        console.log(`ok - ${name}`);
    } catch (err) {
        failures++;
        console.log(`not ok - ${name}`);
        console.log(err);
    }
}

const pending = (extra = {}) => ({
    id: 'a1', job_id: 'j1', title: 'Feed', tool: 'http_get', module: 'http', reason: 'send a web request',
    args: { url: 'https://example.com/feed' }, status: 'pending', standing_allowed: true,
    standing_label: 'http_get (GET example.com)', expires_text: 'Fri 04 Dec, 15:00', ...extra
});

function scheduleEnv(answer) {
    const posts = [];
    const events = [];
    let listed = { jobs: [], approvals: [pending()] };
    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, JSON, Error, encodeURIComponent,
        CustomEvent: class { constructor(type) { this.type = type; } },
        window: { dispatchEvent: event => events.push(event.type) },
        document: { documentElement: { getAttribute: () => 'csrf' } },
        Alpine: { store: () => null },
        fetch: async (url, options = {}) => {
            if (options.method === 'POST') {
                posts.push({ url, body: JSON.parse(options.body), csrf: options.headers['X-CSRF-Token'] });
                const reply = answer ? answer(url) : { success: true, data: listed };
                return { ok: true, json: async () => reply };
            }
            return { ok: true, json: async () => ({ success: true, data: listed }) };
        },
    };
    vm.runInNewContext(`${scheduleSource}\nthis.S = SCHEDULE_STORE;`, context);
    return { store: context.S, posts, events, setListed: value => { listed = value; } };
}

(async () => {
await test('the store finds requests by id and by job', async () => {
    const { store } = scheduleEnv();
    await store.load();
    assert.equal(store.approvalById('a1').tool, 'http_get');
    assert.equal(store.approvalById(undefined), null);
    assert.equal(store.pendingForJob('j1').id, 'a1');
    assert.equal(store.pendingForJob('j2'), null);
    assert.equal(store.isWaiting('a1'), true);
    assert.equal(store.hasPendingApprovals(), true);
    store._apply({ jobs: [], approvals: [pending({ status: 'approved' })] });
    assert.equal(store.isWaiting('a1'), false);
    assert.equal(store.hasPendingApprovals(), false);
    assert.equal(store.pendingForJob('j1'), null);
});

await test('allow sends the box only when ticked, deny never does', async () => {
    const env = scheduleEnv();
    await env.store.load();
    await env.store.decide(env.store.approvalById('a1'), 'allow');
    assert.deepEqual(env.posts[0], { url: '/api/schedule/approvals/a1', body: { decision: 'allow', always: false },
                                     csrf: 'csrf' });
    env.store.always = { a1: true };
    await env.store.decide(env.store.approvalById('a1'), 'allow');
    assert.equal(env.posts[1].body.always, true);
    await env.store.decide(env.store.approvalById('a1'), 'deny');
    assert.deepEqual(env.posts[2].body, { decision: 'deny', always: false });
    assert.ok(env.events.includes('schedule-updated'));
});

await test('a refused answer is shown on the card after the reload', async () => {
    const env = scheduleEnv(() => ({ success: false, data: 'That request has expired.' }));
    await env.store.load();
    env.setListed({ jobs: [], approvals: [pending({ status: 'expired' })] });
    await env.store.decide(env.store.approvalById('a1'), 'allow');
    assert.equal(env.store.decisionErrors.a1, 'That request has expired.');
    assert.equal(env.store.approvalById('a1').status, 'expired');
    assert.equal(env.store.deciding.a1, undefined);
});

await test('one answer at a time per request', async () => {
    const env = scheduleEnv();
    await env.store.load();
    env.store.deciding = { a1: true };
    await env.store.decide(env.store.approvalById('a1'), 'allow');
    assert.equal(env.posts.length, 0);
});

await test('status and outcome words', () => {
    const { store } = scheduleEnv();
    assert.equal(store.approvalStatusText(pending()), 'needs your OK');
    assert.equal(store.approvalStatusText(pending({ status: 'denied' })), 'declined');
    assert.equal(store.approvalStatusText(null), 'asked for your OK');
    assert.match(store.approvalOutcomeText(pending({ status: 'approved', standing: 'http_get (GET example.com)' })),
                 /always allow http_get \(GET example\.com\) for this job/);
    assert.match(store.approvalOutcomeText(pending({ status: 'expired' })), /didn't run/);
    assert.match(store.approvalOutcomeText(pending({ status: 'cancelled' })), /paused or deleted/);
    assert.equal(store.approvalOutcomeText(pending()), '');
});

await test('a steps row with a waiting call says so', () => {
    const context = { Object, Set };
    vm.createContext(context);
    vm.runInContext(stepsSource, context);
    const items = [{ kind: 'reasoning', message: {} },
                   { kind: 'tools', message: { tool_calls: [{ id: 'x' }, { id: 'y', approval: 'a1' }] } }];
    assert.equal(context.stepsWaiting(items, id => id === 'a1'), true);
    assert.equal(context.stepsWaiting(items, () => false), false);
    assert.equal(context.stepsWaiting([{ kind: 'tools', message: { tool_calls: [{ id: 'x' }] } }], () => true), false);
    assert.match(stepsTemplate, /waiting \? 'Needs your OK'/);
    assert.match(stepsTemplate, /collapsed = !\(waiting \|\|/);
    assert.match(stepsTemplate, /\$watch\('waiting', \(now\) => \{ if \(now\) collapsed = false \}\)/);
});

await test('the Check-ins tab gets the amber dot, or Chats while Check-ins is a category there', () => {
    const stores = {};
    const context = {
        setTimeout, clearTimeout, console, Alpine: { store: name => stores[name] },
        window: { innerWidth: 1200, innerHeight: 800, addEventListener() {} },
        document: { addEventListener() {}, documentElement: { style: { setProperty() {} } } },
        localStorage: { getItem: () => null, setItem() {} }
    };
    vm.runInNewContext(`${uiSource}\nthis.UI = UI_STORE;`, context);
    const ui = context.UI;
    let waiting = true;
    stores.schedule = { hasPendingApprovals: () => waiting };
    let tabs = ['', 'scheduler/check-ins'];
    ui.sidebarTabs = () => tabs;
    assert.equal(ui.approvalDot('scheduler/check-ins'), true);
    assert.equal(ui.approvalDot(''), false);
    assert.equal(ui.approvalDot('meetings/meetings'), false);
    tabs = [''];
    assert.equal(ui.approvalDot(''), true);
    waiting = false;
    assert.equal(ui.approvalDot('scheduler/check-ins'), false);
    assert.equal(ui.approvalDot(''), false);
    assert.match(sidebarTemplate, /'important': \$store\.ui\.approvalDot\('{{ panel\.module }}\/{{ panel\.name }}'\)/);
    assert.match(sidebarTemplate, /'important': \$store\.ui\.approvalDot\(''\)/);
});

await test('a job card shows the request, and how a request ended', () => {
    const stores = {};
    const context = {
        console: { log() {}, warn() {}, error() {} }, setTimeout, clearTimeout,
        JSON, Math, Date, Map, Set, Object, Array, Number, String,
        document: { addEventListener() {}, documentElement: { getAttribute: () => 'Check-ins' } },
        window: { addEventListener() {}, innerWidth: 1280, innerHeight: 800 },
        localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        Alpine: { store: name => stores[name] },
    };
    vm.runInNewContext(`${panelSource}\nthis.P = SCHEDULER_PANEL;`, context);
    const panel = context.P;
    stores.runs = { isBusy: () => false };
    stores.schedule = { pendingForJob: id => (id === 'j1' ? pending() : null) };
    const job = { id: 'j1', chat_id: 'c1', last_status: 'done', last_result: 'fine' };
    assert.deepEqual({ ...panel.runStatus(job) },
                     { st: 'approval', badge: 'Needs your OK', detail: 'Wants to send a web request: http_get' });
    assert.equal(panel.runStatus({ ...job, id: 'j2' }).st, 'done');
    assert.equal(panel.statusInfo('approved', '').badge, 'Allowed');
    assert.equal(panel.statusInfo('denied', '').badge, 'Declined');
    assert.deepEqual({ ...panel.statusInfo('expired', '') },
                     { st: 'skipped', badge: 'Expired', detail: 'Nobody answered in time' });
    assert.equal(panel.statusInfo('needs approval', 'Wants to x').st, 'approval');
});

await test('the card template: the whole call, Allow / Deny, an unticked box, the decision', () => {
    assert.match(toolcallsTemplate, /\$store\.schedule\.approvalById\(tool\.approval\)/);
    assert.match(toolcallsTemplate, /'needs-approval': approval\?\.status === 'pending'/);
    // the request arrives after the card renders: a waiting one opens the card then
    assert.match(toolcallsTemplate, /x-effect="if \(approval\?\.status === 'pending'\) collapsed = false"/);
    assert.match(toolcallsTemplate, /\$store\.schedule\.decide\(approval, 'allow'\)/);
    assert.match(toolcallsTemplate, /\$store\.schedule\.decide\(approval, 'deny'\)/);
    // the box starts unticked: it reads the store, which starts empty
    assert.match(toolcallsTemplate, /:checked="!!\$store\.schedule\.always\[approval\.id\]"/);
    assert.doesNotMatch(toolcallsTemplate, /type="checkbox"[^>]* checked[ >]/);
    assert.match(toolcallsTemplate, /x-show="approval\.standing_allowed"/);
    // long values fold behind "show all" and are never cut
    assert.match(toolcallsTemplate, /'show all'/);
    assert.doesNotMatch(toolcallsTemplate, /text\.slice\(|substring\(/);
    assert.match(toolcallsTemplate, /approvalOutcomeText\(approval\)/);
    assert.match(toolcallsTemplate, /decisionErrors\[approval\.id\]/);
    // no Stop on a parked run
    assert.doesNotMatch(toolcallsTemplate, /stopGeneration/);
    // amber comes from the theme
    assert.match(toolcallsCss, /\.tool-call-card\.needs-approval \{\s*border-color: var\(--important-border\)/);
    assert.match(toolcallsCss, /&\.approval-pending \{\s*background: var\(--important-bg\);\s*color: var\(--important\)/);
});

await test('the job card: amber dot instead of the accent one, and always-allowed chips', () => {
    assert.match(panelTemplate, /class="unread-dot important" x-show="\$store\.schedulerPanel\.pendingApproval\(job\)"/);
    assert.match(panelTemplate, /x-show="!\$store\.schedulerPanel\.pendingApproval\(job\) && unread\(job\)"/);
    assert.match(panelTemplate, /\$store\.schedulerPanel\.revokeStanding\(job, label\)/);
    assert.match(panelCss, /\.sched-panel \.unread-dot\.important \{\s*background: var\(--important\)/);
});

if (failures) {
    console.log(`${failures} failed`);
    process.exit(1);
}
console.log('scheduled approvals: ok');
})().catch(e => { console.error(e); process.exit(1); });
