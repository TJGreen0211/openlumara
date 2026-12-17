// fork: scheduled results in the WebUI: the in-app toast, the browser notification
// (tag = run id, the job's title and status only) and the Check-ins panel's control.
// node tests\test_scheduled_notifications.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const notifySource = fs.readFileSync('channels/webui/assets/js/stores/notify.js', 'utf8');
const uiSource = fs.readFileSync('channels/webui/assets/js/stores/ui.js', 'utf8');
const panelTemplate = fs.readFileSync('modules/scheduler/webui/templates/sidebars/check-ins.html', 'utf8');
const noticeTemplate = fs.readFileSync('channels/webui/templates/chat/index.html', 'utf8');

function makeEnv(options = {}) {
    const shown = [];       // browser notifications
    const swShown = [];     // through the service worker
    const notices = [];     // in-app toasts
    const opened = [];
    const stored = {};
    const stores = {};
    const document = {
        visibilityState: options.visibility || 'visible',
        hasFocus: () => options.focused !== undefined ? options.focused : true,
        addEventListener() {}
    };
    class FakeNotification {
        constructor(title, opts) {
            if (options.noConstructor) throw new TypeError('Illegal constructor');
            this.title = title;
            this.options = opts;
            this.closed = false;
            shown.push(this);
        }
        close() { this.closed = true; }
        static async requestPermission() { return options.answer || 'granted'; }
    }
    FakeNotification.permission = options.permission || 'granted';
    const navigator = {
        userAgent: options.userAgent || 'Mozilla/5.0 (X11; Linux x86_64)',
        platform: options.platform || 'Linux x86_64',
        maxTouchPoints: options.touch || 0,
        serviceWorker: {
            async getRegistration() {
                return { async showNotification(title, opts) { swShown.push({ title, options: opts }); } };
            }
        }
    };
    const window = {
        focus() {},
        matchMedia: () => ({ matches: !!options.standalone })
    };
    if (!options.unsupported) window.Notification = FakeNotification;
    const context = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout, clearTimeout, Promise, String, JSON,
        window, document, navigator,
        localStorage: {
            getItem: key => (key in stored ? stored[key] : null),
            setItem: (key, value) => { stored[key] = String(value); }
        },
        Alpine: { store: name => stores[name] }
    };
    if (!options.unsupported) context.Notification = FakeNotification;
    stored.webui_notif_enabled = options.enabled === false ? 'false' : 'true';
    vm.runInNewContext(`${notifySource}\nthis.NOTIFY_STORE = NOTIFY_STORE;`, context);
    const store = context.NOTIFY_STORE;
    stores.notifications = store;
    stores.chat = { selectedChat: options.selectedChat || 'chat-open' };
    stores.ui = {
        isMobile: false,
        notify(message, timeout, action) { notices.push({ message, timeout, action }); },
        closeSidebar() {}
    };
    stores.schedule = { async openChat(job) { opened.push(job.chat_id); } };
    return { store, shown, swShown, notices, opened, stored, document, context };
}

const result = (extra = {}) => ({
    type: 'scheduled_result', run_id: 'run-1', job_id: 'job-1', title: 'Morning news',
    status: 'done', excerpt: 'Three stories about the harbour', chat_id: 'chat-other', ...extra
});

(async () => {

// a result for a chat that isn't open: a toast with the excerpt and an Open button
{
    const env = makeEnv();
    await env.store.init();
    await env.store.scheduledResult(result());
    assert.equal(env.notices.length, 1);
    assert.match(env.notices[0].message, /Morning news: Three stories about the harbour/);
    assert.equal(env.notices[0].action.label, 'Open');
    await env.notices[0].action.run();
    assert.deepEqual(env.opened, ['chat-other']);
    // the user is in this tab: the toast is enough
    assert.equal(env.shown.length, 0);
}

// the chat is open and on screen: neither a toast nor a notification
{
    const env = makeEnv({ focused: false });
    await env.store.init();
    await env.store.scheduledResult(result({ chat_id: 'chat-open' }));
    assert.equal(env.notices.length, 0);
    assert.equal(env.shown.length, 0);
}

// the chat is open but the tab is hidden: the notification is sent
{
    const env = makeEnv({ visibility: 'hidden', focused: false });
    await env.store.init();
    await env.store.scheduledResult(result({ chat_id: 'chat-open' }));
    assert.equal(env.notices.length, 0, 'no toast in a hidden tab');
    assert.equal(env.shown.length, 1);
}

// the browser notification: tag = run id, title and status, never the excerpt
{
    const env = makeEnv({ visibility: 'hidden', focused: false });
    await env.store.init();
    await env.store.scheduledResult(result());
    const [n] = env.shown;
    assert.equal(n.title, 'Morning news');
    assert.equal(n.options.tag, 'run-1');
    assert.equal(n.options.body, 'New result');
    assert.ok(!JSON.stringify(n.options).includes('harbour'), 'the excerpt never reaches the notification');
    n.onclick();
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.ok(n.closed);
    assert.deepEqual(env.opened, ['chat-other']);
}

// a visible tab without focus (another window in front) shows both
{
    const env = makeEnv({ focused: false });
    await env.store.init();
    await env.store.scheduledResult(result());
    assert.equal(env.notices.length, 1);
    assert.equal(env.shown.length, 1);
}

// failures and approval requests say so; the approval toast says Review
{
    const env = makeEnv({ focused: false });
    await env.store.init();
    await env.store.scheduledResult(result({ run_id: 'run-2', status: 'error', excerpt: 'HTTP 500 from the API' }));
    await env.store.scheduledResult(result({ run_id: 'run-3', status: 'needs approval', excerpt: '' }));
    assert.equal(env.shown[0].options.body, 'Failed');
    assert.equal(env.shown[1].options.body, 'Needs your OK');
    assert.ok(!JSON.stringify(env.shown[0].options).includes('HTTP 500'));
    assert.equal(env.notices[0].message, 'Morning news failed');
    assert.equal(env.notices[1].message, 'Morning news needs your OK');
    assert.equal(env.notices[1].action.label, 'Review');
    // a request nobody answered: said as such, on the run that asked (same tag)
    await env.store.scheduledResult(result({ run_id: 'run-3', status: 'expired', excerpt: 'The request expired' }));
    assert.equal(env.shown[2].options.body, "Nobody answered in time: it didn't run");
    assert.equal(env.shown[2].options.tag, 'run-3');
    assert.equal(env.notices[2].message, "Morning news: nobody answered in time, so it didn't run");
}

// turned off, or permission not granted: no browser notification (the toast stays)
{
    const off = makeEnv({ enabled: false, focused: false });
    await off.store.init();
    await off.store.scheduledResult(result());
    assert.equal(off.shown.length, 0);
    assert.equal(off.notices.length, 1);
    const denied = makeEnv({ permission: 'denied', focused: false });
    await denied.store.init();
    await denied.store.scheduledResult(result());
    assert.equal(denied.shown.length, 0);
}

// Android's Chrome has no page Notification constructor: the service worker shows it
{
    const env = makeEnv({ noConstructor: true, visibility: 'hidden', focused: false });
    await env.store.init();
    await env.store.scheduledResult(result());
    assert.equal(env.swShown.length, 1);
    assert.equal(env.swShown[0].options.tag, 'run-1');
    assert.equal(env.swShown[0].options.body, 'New result');
    // its click (sw.js notificationclick) opens the result's chat
    assert.equal(env.swShown[0].options.data.chat_id, result().chat_id);
}

// the panel control's states
{
    const ask = makeEnv({ permission: 'default', enabled: false });
    await ask.store.init();
    assert.equal(ask.store.state(), 'ask');
    assert.equal(await ask.store.turnOn(), true);
    assert.equal(ask.store.state(), 'on');
    assert.equal(ask.stored.webui_notif_enabled, 'true');
    ask.store.setEnabled(false);
    assert.equal(ask.store.state(), 'off');
    assert.equal(ask.stored.webui_notif_enabled, 'false');
    await ask.store.turnOn();
    assert.equal(ask.store.state(), 'on', 'already granted: turning on asks nothing');

    const blocked = makeEnv({ permission: 'denied' });
    await blocked.store.init();
    assert.equal(blocked.store.state(), 'blocked');
    const refused = makeEnv({ permission: 'default', answer: 'denied', enabled: false });
    await refused.store.init();
    assert.equal(await refused.store.turnOn(), false);
    assert.equal(refused.store.state(), 'blocked');

    const none = makeEnv({ unsupported: true });
    await none.store.init();
    assert.equal(none.store.state(), 'unsupported');
    assert.equal(none.store.isIOS(), false);
    const iphone = makeEnv({ unsupported: true, userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)' });
    assert.equal(iphone.store.isIOS(), true);
    assert.equal(iphone.store.standalone(), false);
    const ipad = makeEnv({ unsupported: true, platform: 'MacIntel', touch: 5 });
    assert.equal(ipad.store.isIOS(), true);
    const homeScreen = makeEnv({ standalone: true });
    assert.equal(homeScreen.store.standalone(), true);
}

// the panel asks from a click and explains each state, including iOS's Home Screen rule
{
    assert.match(panelTemplate, /@click="await \$store\.notifications\.turnOn\(\)"/);
    assert.match(panelTemplate, /ns === 'blocked'/);
    assert.match(panelTemplate, /added to the Home Screen/);
    assert.match(panelTemplate, /This browser can't show notifications/);
}

// the toast's action button: runs once and closes the toast
{
    const stores = {};
    const context = {
        setTimeout, clearTimeout, console, Alpine: { store: name => stores[name] },
        window: { innerWidth: 1200, innerHeight: 800, addEventListener() {} },
        document: { addEventListener() {}, documentElement: { style: { setProperty() {} } } },
        localStorage: { getItem: () => null, setItem() {} }
    };
    vm.runInNewContext(`${uiSource}\nthis.UI = UI_STORE;`, context);
    const ui = context.UI;
    assert.ok(ui, 'ui store object is exposed');
    let ran = 0;
    ui.notify('Morning news: three stories', 10000, { label: 'Open', run: async () => { ran++; } });
    assert.equal(ui.noticeAction.label, 'Open');
    await ui.runNoticeAction();
    assert.equal(ran, 1);
    assert.equal(ui.notice, null);
    assert.equal(ui.noticeAction, null);
    ui.notify('plain notice');
    assert.equal(ui.noticeAction, null, 'a plain notice has no action');
    ui.dismissNotice();
    assert.match(noticeTemplate, /\$store\.ui\.runNoticeAction\(\)/);
}

console.log('scheduled notifications: ok');
})().catch(e => { console.error(e); process.exit(1); });
