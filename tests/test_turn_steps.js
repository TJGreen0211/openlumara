// standalone: node tests/test_turn_steps.js
// Context compression in a reply (channels/webui/assets/js/processors/turn_steps.js):
// a handoff summary is a collapsed step, never the answer, whether it comes from
// history (_metadata.summary, set by core/turns.py) or a stream (type 'summary').
// Copy and read aloud take the answer, not a summary after it.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(
    path.join(__dirname, '..', 'channels', 'webui', 'assets', 'js', 'processors', 'turn_steps.js'), 'utf8');
const context = { Object, Set };
vm.createContext(context);
vm.runInContext(source, context);
const { groupTurnSteps, stepsSummary, stepsActivity, turnReplyMessage } = context;

let failures = 0;
function test(name, fn) {
    try {
        fn();
        console.log(`ok - ${name}`);
    } catch (err) {
        failures++;
        console.log(`not ok - ${name}`);
        console.log(err);
    }
}

// [...] copies the vm context's array into this realm, for deepEqual
const kinds = (segments) => [...segments.map(s => s.kind === 'steps' ? s.items.map(i => i.kind).join('+') : 'content')];

test('a summary after the answer is a steps row, not content', () => {
    const answer = { role: 'assistant', content: 'here is the plan' };
    const summary = { role: 'assistant', content: 'STATE: plan delivered', _metadata: { summary: true } };
    const segments = groupTurnSteps([answer, { _metadata: { signal: 'SUMMARIZATION_CUTOFF' } }, summary]);
    assert.deepEqual(kinds(segments), ['content', 'summary']);
    assert.equal(stepsSummary(segments[1].items).label, 'Compressed the context');
});

test('a summary mid-reply joins the tool steps around it', () => {
    const tools = { role: 'assistant', content: '', tool_calls: [{ id: 't1', function: { name: 'web_search' } }] };
    const summary = { role: 'assistant', content: 'STATE: searching', _metadata: { summary: true } };
    const more = { role: 'assistant', content: '', tool_calls: [{ id: 't2', function: { name: 'web_search' } }] };
    const segments = groupTurnSteps([tools, summary, more, { role: 'assistant', content: 'answer' }]);
    assert.deepEqual(kinds(segments), ['tools+summary+tools', 'content']);
    assert.equal(stepsSummary(segments[0].items).label, 'Used 2 tools · Compressed the context');
});

test('a streamed summary segment is a step', () => {
    const segments = groupTurnSteps([
        { type: 'tool_calls', tool_calls: [{ id: 't1', function: { name: 'web_search' }, response: 'r' }] },
        { type: 'summary', role: 'assistant', content: 'STATE' },
    ], true);
    assert.deepEqual(kinds(segments), ['tools+summary']);
    assert.equal(segments[0].live, true);
});

test('the live row says it is compressing', () => {
    const items = [{ kind: 'tools', message: { tool_calls: [{ id: 't1', function: { name: 'web_search' }, response: 'r' }] } }];
    assert.equal(stepsActivity(items, 'compressing'), 'Compressing the context');
    assert.equal(stepsActivity(items, 'processing_tools'), 'Working');
});

test('copy and read aloud take the answer, not the summary after it', () => {
    const turn = {
        role: 'assistant',
        messages: [
            { role: 'assistant', content: 'here is the plan' },
            { _metadata: { signal: 'SUMMARIZATION_CUTOFF' } },
            { role: 'assistant', content: 'STATE', _metadata: { summary: true } },
        ],
    };
    assert.equal(turnReplyMessage(turn).content, 'here is the plan');
    assert.equal(turnReplyMessage({ messages: [{ role: 'assistant', content: 'STATE', _metadata: { summary: true } }] }), null);
});

if (failures) {
    console.log(`${failures} failed`);
    process.exit(1);
}
console.log('all passed');
