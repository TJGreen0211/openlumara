// standalone: node tests/test_new_chat_layout.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const css = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'assets', 'css', 'chat', 'welcome.css'),
    'utf8');

function cssBlock(source, selector) {
    const start = source.indexOf(`${selector} {`);
    assert.notStrictEqual(start, -1, `missing ${selector} block`);
    const open = source.indexOf('{', start);
    let depth = 0;
    for (let i = open; i < source.length; i += 1) {
        if (source[i] === '{') { depth += 1; }
        if (source[i] === '}') {
            depth -= 1;
            if (depth === 0) { return source.slice(open + 1, i); }
        }
    }
    assert.fail(`unterminated ${selector} block`);
}

function rulesFor(source, selector) {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const pattern = new RegExp(`^\\s*${escaped}\\s*\\{([^{}]*)\\}`, 'gm');
    return [...source.matchAll(pattern)].map(match => match[1]).join('\n');
}

const emptyChat = cssBlock(css, '#chat-window.is-empty-chat');
const emptyRegion = rulesFor(emptyChat, '.input-region');
const emptyInput = rulesFor(emptyChat, '#input');
const mobile = cssBlock(css, '@media (max-width: 768px)');
const mobileRegion = rulesFor(mobile, '#chat-window.is-empty-chat .input-region');

assert.match(emptyRegion, /\border:\s*3\s*;/);
assert.match(emptyRegion, /\bmax-width:\s*680px\s*;/);
assert.match(emptyInput, /\bwidth:\s*100%\s*;/);
assert.doesNotMatch(emptyInput, /\border:\s*3\s*;/);
assert.doesNotMatch(emptyInput, /\bmax-width:\s*680px\s*;/);
assert.match(
    mobileRegion,
    /\bwidth:\s*calc\(100% - var\(--new-chat-gutter\) - var\(--new-chat-gutter\)\)\s*;/,
);
assert.match(mobileRegion, /transform:\s*translateY\(var\(--composer-lift, 0px\)\)\s*;/);
assert.doesNotMatch(mobile, /#chat-window\.is-empty-chat #input\s*\{/);

console.log('new-chat layout: ok');
