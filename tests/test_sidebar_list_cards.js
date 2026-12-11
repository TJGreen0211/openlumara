// standalone: node tests/test_sidebar_list_cards.js
// Chats cards define the shared card look in core CSS. List panels opt in with
// `sidebar-list-card`, the user's doc cards included; the bundled docs tree keeps its own rows.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const ROOT = path.join(__dirname, '..');
const SHARED_CLASS = 'sidebar-list-card';

function read(relativePath) {
    return fs.readFileSync(path.join(ROOT, ...relativePath.split('/')), 'utf8');
}

function classTokens(value) {
    return value.trim().split(/\s+/).filter(Boolean);
}

function staticClassAttributes(source) {
    return [...source.matchAll(/\bclass\s*=\s*"([^"]*)"/g)].map(match => match[1]);
}

function assertCardClasses(relativePath, cardClass, label) {
    const source = read(relativePath);
    const classes = staticClassAttributes(source)
        .filter(value => classTokens(value).includes(cardClass));

    assert.ok(classes.length > 0,
        `${label}: no ${cardClass} card element found in ${relativePath}`);
    classes.forEach((value, index) => {
        assert.ok(classTokens(value).includes(SHARED_CLASS),
            `${label}: ${cardClass} card ${index + 1} in ${relativePath} is missing ${SHARED_CLASS} (class="${value}")`);
    });
}

function cssRulesMatching(source, selectorPattern) {
    return [...source.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
        .filter(match => selectorPattern.test(match[1]))
        .map(match => match[2]);
}

function escapeRegExp(value) {
    return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function hasDeclaration(block, property, value) {
    return new RegExp(`(?:^|;)\\s*${property}\\s*:\\s*${escapeRegExp(value)}\\s*(?=;|$)`, 'm').test(block);
}

function assertRowCardDirection(relativePath, selector, label) {
    const css = read(relativePath);
    const pattern = new RegExp('(?:^|[\\s,>+~])' + escapeRegExp(selector) + '(?=$|[\\s,>+~:{])');
    const blocks = cssRulesMatching(css, pattern);

    assert.ok(blocks.length > 0,
        label + ': no CSS rule for ' + selector + ' in ' + relativePath);
    assert.ok(blocks.some(block => hasDeclaration(block, 'flex-direction', 'row')),
        label + ': ' + selector + ' in ' + relativePath + ' is missing flex-direction: row;');
}

const tests = [];
function test(name, fn) {
    tests.push({ name, fn });
}

test('sidebar.css defines the shared Chats card appearance', () => {
    const css = read('channels/webui/assets/css/sidebar.css');
    const selector = /(?:^|[\s,>+~])\.sidebar-list-card(?=$|[\s,>+~:{])/;
    const blocks = cssRulesMatching(css, selector);

    assert.ok(blocks.length > 0,
        `sidebar.css: no CSS rule mentions .${SHARED_CLASS}`);

    const declarations = blocks.join('\n');
    const expected = [
        ['padding', '10px 12px'],
        ['background', 'var(--bg-tertiary)'],
        ['border', '1px solid transparent'],
        ['border-radius', 'var(--radius-sm)'],
        ['flex-shrink', '0'],
    ];
    expected.forEach(([property, value]) => {
        assert.ok(hasDeclaration(declarations, property, value),
            `sidebar.css: .${SHARED_CLASS} is missing ${property}: ${value};`);
    });
    assert.ok(css.includes('.sidebar-list-card.chat-card > div'),
        'sidebar.css: the column child rule should be scoped to chat-like cards');
    assert.ok(!/\.sidebar-list-card\s*>\s*div\s*\{/.test(css),
        'sidebar.css: the bare child rule would stack Calendar and Memories rows');
});

test('Check-ins cards use Chats markup with a date and item menu', () => {
    const template = 'modules/scheduler/webui/templates/sidebars/check-ins.html';
    const source = read(template);
    assertCardClasses(template, 'sched-card', 'Check-ins job card');
    assertCardClasses(template, 'sched-earlier-row', 'Check-ins Earlier row');
    for (const token of ['chat-card', 'title-row', 'class="date"', 'item-menu-btn',
        'Rename', 'Move to category', 'Delete', 'groups()', 'jobDate(job)']) {
        assert.ok(source.includes(token),
            `Check-ins sidebar: expected Chats card markup, missing ${token}`);
    }
    assert.ok(!source.includes('sched-earlier-name'),
        'Check-ins Earlier rows should use the Chats title markup, not the old name span');
});

test('Meetings chat rows use the shared Chats card markup', () => {
    const source = read('modules/meetings/webui/templates/sidebars/meetings.html');
    for (const token of ['sidebar-list-card', 'chat-card', 'title-row', 'class="date"', 'item-menu-btn']) {
        assert.ok(source.includes(token),
            `Meetings sidebar: expected Chats card markup, missing ${token}`);
    }
});

test('Calendar event cards use the shared card class', () => {
    assertCardClasses('modules/calendar/webui/templates/sidebars/calendar.html',
        'cal-card', 'Calendar event card');
});

test('Email message cards use the shared card class', () => {
    assertCardClasses('modules/mail/webui/templates/sidebars/email.html',
        'email-card', 'Email message card');
});

test('Memory cards use the shared card class', () => {
    assertCardClasses('modules/memory/webui/templates/sidebars/memories.html',
        'mem-card', 'Memory card');
});

test('Calendar event cards keep row direction in module CSS', () => {
    assertRowCardDirection('modules/calendar/webui/assets/css/calendar.css',
        '.cal-panel .cal-card', 'Calendar event card');
});

test('Docs: the user\'s doc cards use the shared class, the bundled tree keeps its rows', () => {
    // fork: "My docs" is a card list like the other panels; the bundled docs stay a file tree
    const template = 'modules/docs/webui/templates/sidebars/docs.html';
    const source = read(template);

    const cards = source.match(/<article\b[^>]*\bdocs-card\b[^>]*>/g) || [];
    assert.equal(cards.length, 1, `${template}: expected one docs-card element`);
    assert.ok(classTokens(cards[0].match(/class="([^"]*)"/)[1]).includes(SHARED_CLASS),
        `${template}: docs cards must use ${SHARED_CLASS}`);

    const treeStart = source.indexOf('class="docs-tree"');
    assert.ok(treeStart >= 0, `${template}: expected the docs file tree to be present`);
    assert.ok(!source.slice(treeStart).includes(SHARED_CLASS),
        `${template}: docs file-tree rows must not use ${SHARED_CLASS}`);
});

(async () => {
    let failed = 0;
    for (const { name, fn } of tests) {
        try {
            fn();
            console.log(`ok - ${name}`);
        } catch (err) {
            failed += 1;
            console.error(`FAIL - ${name}\n  ${err && err.message ? err.message : String(err)}`);
        }
    }
    console.log(`${tests.length - failed}/${tests.length} passed`);
    if (failed) process.exitCode = 1;
})();
