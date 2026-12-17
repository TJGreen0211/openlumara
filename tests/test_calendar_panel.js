// standalone: node tests/test_calendar_panel.js
// Calendar sidebar panel: modules/calendar/webui/assets/js/calendar.js.
// The connected iCloud/Outlook calendar is read live: /api/ext/calendar/upcoming answers
// {events, errors}; events made in that calendar are read only, longer events say when
// they end, and one still going from an earlier day is listed under today.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..', 'modules', 'calendar', 'webui');
const source = fs.readFileSync(path.join(root, 'assets', 'js', 'calendar.js'), 'utf8');
const template = fs.readFileSync(path.join(root, 'templates', 'sidebars', 'calendar.html'), 'utf8');
const detailsTemplate = fs.readFileSync(
    path.join(root, 'templates', 'modals', 'calendar_event_details.html'), 'utf8');

function makePanel(reply) {
    const listeners = {};
    const stores = {};
    const fetched = [];
    const posted = [];
    const context = {
        console: { log() {}, warn() {}, error() {} },
        JSON, Math, Date, Object, Array, Number, String, URLSearchParams, Proxy, Reflect, Set, Symbol,
        document: { addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); } },
        simpleApiFetch: async url => { fetched.push(url); return typeof reply === 'function' ? reply(url) : reply; },
        simpleApiPost: async (url, body) => { posted.push([url, body]); return {}; },
        window: { confirm: () => true },
    };
    context.Alpine = {
        store(name, value) {
            if (arguments.length === 2) stores[name] = value;
            return stores[name];
        },
    };
    vm.runInNewContext(`${source}\nthis.__PANEL = CALENDAR_PANEL;`, context);
    (listeners['alpine:init'] || []).forEach(fn => fn());
    stores.ui = {
        opened: null,
        closed: 0,
        openModal(name) { this.opened = name; },
        closeModal() { this.opened = null; this.closed += 1; },
    };
    stores.calendar = { load: async () => {} };
    return { panel: context.__PANEL, fetched, posted, stores };
}

function dayKey(offset) {
    const d = new Date();
    d.setDate(d.getDate() + offset);
    const pad = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

const results = [];
async function test(name, fn) {
    try {
        await fn();
        results.push(true);
        console.log(`ok   ${name}`);
    } catch (e) {
        results.push(false);
        console.log(`FAIL ${name}\n${e.stack}`);
    }
}

(async () => {
    const today = dayKey(0);
    const tomorrow = dayKey(1);

    await test('events and errors come from {events, errors}; refresh reads the calendar again', async () => {
        const events = [
            { id: 'a', title: 'Dentist', date: `${tomorrow}T10:00:00`, end: `${tomorrow}T11:00:00`,
              all_day: false, provider: 'iCloud', calendar: 'Home', editable: false, day: tomorrow },
        ];
        const { panel, fetched } = makePanel({ events, errors: ['Couldn\'t read your iCloud calendar "Work": x'] });
        await panel.refresh();
        assert.equal(panel.events.length, 1);
        assert.equal(panel.error, 'Couldn\'t read your iCloud calendar "Work": x');
        assert.equal(fetched[0], '/api/ext/calendar/upcoming?days=14');
        await panel.refresh(true);
        assert.equal(fetched[1], '/api/ext/calendar/upcoming?days=14&fresh=1');
    });

    await test('an older server answering a plain list still works', async () => {
        const { panel } = makePanel([{ id: 'a', title: 'x', date: `${today}T10:00:00` }]);
        await panel.load();
        assert.equal(panel.events.length, 1);
        assert.equal(panel.error, '');
    });

    await test('an event still going from an earlier day is grouped under today and says so', async () => {
        const { panel } = makePanel({});
        panel.events = [
            { id: 'trip', title: 'Trip', date: `${dayKey(-1)}T00:00:00`, end: `${dayKey(2)}T00:00:00`,
              all_day: true, day: today },
            { id: 'night', title: 'Night shift', date: `${dayKey(-1)}T22:00:00`, end: `${today}T06:00:00`,
              all_day: false, day: today },
        ];
        const groups = panel.groups();
        assert.deepEqual(JSON.parse(JSON.stringify(groups.map(g => [g.key, g.label, g.items.length]))), [[today, "today", 2]]);
        assert.equal(panel.whenText(panel.events[0]), 'all day');
        assert.equal(panel.whenText(panel.events[1]), 'ongoing');
        assert.equal(panel.untilText(panel.events[0]), 'until tomorrow');
        assert.equal(panel.untilText(panel.events[1]), 'until today 06:00');
    });

    await test('the line under the title: until when, where, which calendar', async () => {
        const { panel } = makePanel({});
        const ev = { title: 'Sync', date: `${tomorrow}T10:00:00`, end: `${tomorrow}T10:30:00`, all_day: false,
                     location: 'Teams', calendar: 'Work' };
        assert.equal(panel.metaText(ev), 'until 10:30 · Teams · Work');
        // a one-day all-day event and a local event without an end have nothing to add
        assert.equal(panel.metaText({ date: `${tomorrow}T00:00:00`, end: `${dayKey(2)}T00:00:00`, all_day: true }), '');
        assert.equal(panel.metaText({ date: `${tomorrow}T10:00:00`, end: null }), '');
    });

    await test('an event is past once it ends', async () => {
        const { panel } = makePanel({});
        assert.equal(panel.isPast({ all_day: true, date: `${dayKey(-1)}T00:00:00`, end: `${tomorrow}T00:00:00` }), false);
        assert.equal(panel.isPast({ all_day: true, date: `${dayKey(-2)}T00:00:00`, end: `${today}T00:00:00` }), true);
        assert.equal(panel.isPast({ all_day: true, date: `${dayKey(-1)}T00:00:00` }), true);
        assert.equal(panel.isPast({ all_day: false, date: '2000-01-01T10:00:00', end: '2999-01-01T10:00:00' }), false);
    });

    await test('a card click opens read-only event details; edit and delete keep their clicks', async () => {
        const { panel, stores } = makePanel({});
        const ev = {
            id: 'icloud:1', title: 'Dinner at The Misty Moon', date: `${today}T19:45:00`,
            end: `${today}T20:15:00`, all_day: false, location: 'Home', provider: 'iCloud',
            calendar: 'Home', notify: false, editable: false,
        };

        panel.openFromCard({ target: { closest: () => null } }, ev);
        assert.equal(stores.ui.opened, 'calendar_event_details');
        assert.equal(panel.viewer.open, true);
        assert.equal(panel.viewer.event.title, 'Dinner at The Misty Moon');
        assert.notEqual(panel.viewer.event, ev, 'the modal keeps its own copy of the event');

        panel.closeDetails();
        assert.equal(panel.viewer.open, false);
        assert.equal(panel.viewer.event, null);
        assert.equal(stores.ui.closed, 1);

        panel.openFromCard({ target: { closest: selector => selector === '.cal-actions' ? {} : null } }, ev);
        assert.equal(stores.ui.opened, null, 'a click on edit or delete does not open details');
        assert.equal(panel.viewer.event, null);
    });

    await test('a keyboard open works only when the card itself has focus', async () => {
        const { panel, stores } = makePanel({});
        const ev = { id: 'a', title: 'Dinner', date: `${today}T19:45:00` };
        const card = {};

        panel.openFromKey({ target: card, currentTarget: card }, ev);
        assert.equal(stores.ui.opened, 'calendar_event_details');
        panel.closeDetails();

        panel.openFromKey({ target: {}, currentTarget: card }, ev);
        assert.equal(stores.ui.opened, null, 'Enter on an action button stays with the button');
    });

    await test('the details modal shows full dates, the calendar and the reminder', async () => {
        const { panel } = makePanel({});
        const remote = {
            date: `${tomorrow}T19:45:00`, end: `${tomorrow}T20:15:00`, all_day: false,
            location: 'Home', provider: 'iCloud', calendar: 'Home', notify: false,
        };
        assert.match(panel.detailWhen(remote), /2026/, 'the full year is shown, not just "tomorrow"');
        assert.match(panel.detailWhen(remote), /19:45/);
        assert.equal(panel.detailUntil(remote), '20:15');
        assert.equal(panel.detailCalendar(remote), 'iCloud · Home');
        assert.equal(panel.detailReminder(remote), 'alerts in your iCloud calendar');

        const local = {
            date: `${tomorrow}T10:00:00`, end: `${dayKey(2)}T10:00:00`, all_day: false, notify: true,
        };
        assert.match(panel.detailUntil(local), /10:00/, 'an event ending on another day shows its end time');
        assert.match(panel.detailUntil(local), /2026/);
        assert.equal(panel.detailReminder(local), 'OpenLumara reminder is on');
        assert.equal(panel.detailReminder({ notify: false }), 'no reminder');

        const allDay = { date: `${today}T00:00:00`, end: `${dayKey(2)}T00:00:00`, all_day: true };
        assert.match(panel.detailWhen(allDay), /all day$/);
        assert.equal(panel.detailUntil(allDay), panel.detailDate(tomorrow),
            "an all-day event's exclusive end is shown as its last day");
    });

    await test('the card and details modal are wired with untrusted text rendered as text', () => {
        assert.match(template, /@click="openFromCard\(\$event, ev\)"/);
        assert.match(template, /role="button" tabindex="0"/);
        assert.match(template, /@keydown\.enter="openFromKey\(\$event, ev\)"/);
        assert.match(detailsTemplate, /currentModal === 'calendar_event_details'/);
        assert.match(detailsTemplate, /x-text="\$store\.calendarPanel\.viewer\.event\.title/);
        for (const helper of ['detailWhen', 'detailUntil', 'detailCalendar', 'detailReminder']) {
            assert.match(detailsTemplate, new RegExp(`${helper}\\(`), `${helper} should be shown in the modal`);
        }
        assert.doesNotMatch(detailsTemplate, /x-html/, 'event text must never be rendered as HTML');
    });

    await test('events made in their own calendar are not edited or deleted from here', async () => {
        const { panel, stores, posted } = makePanel({});
        panel.openEdit({ id: 'icloud:x', editable: false, title: 'x', date: `${today}T10:00:00` });
        assert.equal(stores.ui.opened, null);
        assert.equal(panel.editing, null);
        await panel.remove({ id: 'icloud:x', editable: false, title: 'x' });
        assert.deepEqual(posted, []);
        await panel.remove({ id: 'mine', title: 'x' });
        assert.deepEqual(posted.map(p => p[0]), ['/api/ext/calendar/delete']);
        panel.openEdit({ id: 'mine', editable: true, title: 'x', date: `${today}T10:00:00` });
        assert.equal(stores.ui.opened, 'calendar_event');
        assert.match(template, /class="cal-actions" x-show="ev\.editable !== false"/);
    });

    const failed = results.filter(ok => !ok).length;
    console.log(`${results.length - failed}/${results.length} passed`);
    process.exit(failed ? 1 : 0);
})();
