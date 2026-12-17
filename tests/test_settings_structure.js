// buildSettingsStructure (channels/webui/assets/js/processors/settings_structure.js):
// after an update, a new schema field must render even before config.yml has its key.
// Run: node tests\test_settings_structure.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const format = fs.readFileSync('channels/webui/assets/js/utils/format.js', 'utf8');
const source = fs.readFileSync('channels/webui/assets/js/processors/settings_structure.js', 'utf8');
const context = {};
vm.runInNewContext(
    `${format}\n${source}\nthis.buildSettingsStructure = buildSettingsStructure;`,
    context,
);
const build = (data, moduleInfo = {}, coreSections = {}) => JSON.parse(JSON.stringify(
    context.buildSettingsStructure(data, { ...coreSections, ...moduleInfo }, true),
));

const categoryList = build({}, {}, {});
assert.equal(categoryList.account, undefined, 'Account is a bottom link, not a category');

const sidebar = fs.readFileSync('channels/webui/templates/modals/settings/sidebar.html', 'utf8');
const mobile = fs.readFileSync('channels/webui/templates/modals/settings/index.html', 'utf8');
assert.ok(sidebar.indexOf("switchCategory('account')") > sidebar.indexOf('extension_slot("buttons")'));
assert.ok(sidebar.indexOf("switchCategory('account')") > sidebar.indexOf('Restart Server'));
assert.ok(mobile.indexOf("switchCategory('account')") > mobile.indexOf('extension_slot("mobile_buttons")'));

const core = build(
    { api: { url: 'http://example.test/v1' } },
    {},
    { api: { settings_schema: {
        url: { type: 'url', default: '', description: 'API URL' },
        key: { type: 'text', default: '', description: 'A newly added key' },
    } } },
).api.settings;
assert.deepEqual(Object.keys(core), ['url', 'key']);
assert.equal(core.url.value, 'http://example.test/v1');
assert.equal(core.key.value, '');
assert.equal(core.key.description, 'A newly added key');

const moduleFields = build(
    { modules: { enabled: [], disabled: ['mcp'], settings: {} } },
    { mcp: { description: 'MCP', type: 'module', settings_schema: {
        http: { type: 'list', default: [], description: 'Servers' },
        read_only: { type: 'boolean', default: true },
        advanced: { headers: { type: 'array', default: [] } },
    } } },
).modules.settings.mcp.value;
assert.deepEqual(Object.keys(moduleFields), ['http', 'read_only', 'advanced']);
assert.deepEqual(moduleFields.http.value, []);
assert.equal(moduleFields.read_only.value, true);
assert.deepEqual(moduleFields.advanced.settings.headers.value, []);

// a schema-only item is listed only under its own kind: module info also holds channels and
// the core sections, which must not turn up on the modules page (or the reverse)
const mixed = build(
    {
        modules: { enabled: [], disabled: [], settings: {} },
        channels: { enabled: [], disabled: [], settings: {} },
    },
    {
        mcp: { type: 'module', settings_schema: { read_only: { type: 'boolean', default: true } } },
        telegram: { type: 'channel', settings_schema: { token: { type: 'text', default: '' } } },
        mine: { type: 'user_module', settings_schema: { x: { type: 'text', default: '' } } },
    },
    { api: { settings_schema: { url: { type: 'url', default: '' } } } },
);
assert.deepEqual(Object.keys(mixed.modules.settings), ['mcp']);
assert.deepEqual(Object.keys(mixed.channels.settings), ['telegram']);

// a non-admin sees only their per-user "core" keys: schema-only fields must not bring the
// instance-wide ones back
const coreSchema = { core: { settings_schema: {
    cmd_prefix: { type: 'text', default: '/' },
    tool_timeout: { type: 'number', default: 10 },
    auto_resume_chats: { type: 'boolean', default: true },
    data_folder: { type: 'text', default: 'data' },
    context_compression_keep_turns: { type: 'number', default: 2 },
} } };
const userCore = JSON.parse(JSON.stringify(context.buildSettingsStructure(
    { core: { cmd_prefix: '/', data_folder: 'data' } }, coreSchema, false))).core.settings;
assert.deepEqual(Object.keys(userCore).sort(), ['auto_resume_chats', 'cmd_prefix', 'tool_timeout']);
const adminCore = JSON.parse(JSON.stringify(context.buildSettingsStructure(
    { core: { cmd_prefix: '/', data_folder: 'data' } }, coreSchema, true))).core.settings;
assert.ok('data_folder' in adminCore && 'context_compression_keep_turns' in adminCore);

console.log('test_settings_structure: all passed');
