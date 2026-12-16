// mirrors PER_USER_CORE_KEYS in core/config.py - the only "core" settings
// that are stored per-user; everything else in "core" is instance-wide
const PER_USER_CORE_KEYS = ["auto_resume_chats", "cmd_prefix", "tool_timeout"];

function isToggleList(data) {
    if (typeof data !== 'object' || data === null) return false;
    return Array.isArray(data.enabled) && Array.isArray(data.disabled);
}

function detectFieldType(value, key = '') {
    // special keys that should be displayed in a special way
    switch (key) {
        case "model.name":                  return "model_select"
        case "api.url":                     return "api_url"
        case "api.key":                     return "api_key"
        case "model.reasoning_effort":      return "reasoning_effort_slider"
    }

    // standard types
    if (value === null || value === undefined) return 'text';
    else if (typeof value === 'boolean') return 'boolean';
    else if (typeof value === 'number' && !key.toLowerCase().endsWith('id')) return 'number';
    else if (Array.isArray(value)) return 'array';
    else if (typeof value === 'string') {
        if (value.match(/^https?:\/\//)) return 'url';
        else if (value.includes('\n')) return 'textarea';
        else return 'text';
    } else {
        return 'text';
    }
}

const SCHEMA_METADATA_KEYS = ['type', 'default', 'description', 'options', 'min', 'max', 'step', 'depends', 'unsafe'];

function schemaDefault(schema) {
    // placeholder for a schema field that isn't in config.yml yet
    if (!schema || typeof schema !== 'object' || Array.isArray(schema)) return schema;
    if (Object.prototype.hasOwnProperty.call(schema, 'default')) return schema.default;
    if (Object.prototype.hasOwnProperty.call(schema, 'type')) return undefined;
    const value = {};
    for (const [key, child] of Object.entries(schema)) {
        if (!SCHEMA_METADATA_KEYS.includes(key)) value[key] = schemaDefault(child);
    }
    return value;
}

// the kind /api/settings/get_module_info gives each category's items
const MODULE_CATEGORY_KINDS = {
    modules: 'module', user_modules: 'user_module',
    channels: 'channel', user_channels: 'user_channel'
};

function buildSettingsStructure(originalData, moduleInfo = {}, isAdmin = true) {
    const categories = {};
    let order = 0;

    categories.appearance = {
        title: 'Appearance',
        description: 'Theme and interface customization',
        order: order++,
        isThemeCategory: true
    };
    categories.audio = {
        title: 'Audio',
        description: 'Audio settings',
        order: order++,
        isThemeCategory: true
    };
    // only listed while the mail module is loaded (see SETTINGS_STORE.sortedCategories)
    categories.mail = {
        title: 'Email',
        description: 'Email accounts the assistant can read and save drafts to',
        order: 98,
        isThemeCategory: true
    };
    categories.system_prompt = {
        title: 'System Prompt',
        description: 'See the current system prompt',
        order: 100,
        isThemeCategory: true
    };
    if (isAdmin) {
        categories.system_logs = {
            title: 'System Logs',
            description: 'Peek into the great unknown',
            order: 999,
            isThemeCategory: true
        };
    }

    for (let [topKey, topValue] of Object.entries(originalData)) {
        if (topKey.toLowerCase() === 'theme' || topKey.toLowerCase() === 'theme_mode') {
            continue;
        }

        // global instance categories: only admins can manage channels and modules
        if (!isAdmin && ['channels', 'user_channels', 'modules', 'user_modules'].includes(topKey)) {
            continue;
        }

        // for non-admins, the "core" section only exposes the per-user keys
        // (the rest of "core" is instance-wide and would be ignored by the backend)
        if (!isAdmin && topKey === 'core' && topValue && typeof topValue === 'object') {
            const filtered = {};
            for (const key of Object.keys(topValue)) {
                if (PER_USER_CORE_KEYS.includes(key)) {
                    filtered[key] = topValue[key];
                }
            }
            topValue = filtered;
        }

        const category = {
            title: formatLabel(topKey),
            description: `Configure ${formatLabel(topKey).toLowerCase()}`,
            order: order++
        };

        if (topKey === 'modules' || topKey === 'user_modules' || 
            topKey === 'channels' || topKey === 'user_channels') {
            category.isModuleCategory = true;
            category.enabled = topValue.enabled || [];
            category.disabled = topValue.disabled || [];
            
            const descriptions = {};
            const unsafeModules = {};
            const moduleCategories = {};
            for (const [itemName, info] of Object.entries(moduleInfo)) {
                if (info.description) descriptions[itemName] = info.description;
                if (info.unsafe) unsafeModules[itemName] = true;
                if (info.category) moduleCategories[itemName] = info.category;
            }
            category.descriptions = descriptions;
            category.unsafeModules = unsafeModules;
            category.moduleCategories = moduleCategories;

            category.settings = {};
            if (topValue.settings && typeof topValue.settings === 'object') {
                // only this category's kind: moduleInfo also holds the other kinds and the
                // core sections, and a schema-only name isn't in this category's values
                const kind = MODULE_CATEGORY_KINDS[topKey];
                const schemaNames = Object.entries(moduleInfo)
                    .filter(([, info]) => info.type === kind
                        && info.settings_schema && Object.keys(info.settings_schema).length)
                    .map(([name]) => name);
                const names = [...new Set([...Object.keys(topValue.settings), ...schemaNames])];
                for (const itemName of names) {
                    const itemSettings = topValue.settings[itemName];
                    const itemInfo = moduleInfo[itemName] || {};
                    const itemSchema = itemInfo.settings_schema || {};
                    if (!itemSettings && !Object.keys(itemSchema).length) continue;
                    category.settings[itemName] = {
                        title: formatLabel(itemName),
                        description: itemInfo.description || '',
                        unsafe: itemInfo.unsafe || false,
                        value: buildFieldSettings(itemSettings, itemSchema, itemName)
                    };
                }
            }
        } else {
            // For core config sections (api, model, core, etc.), use the schema from moduleInfo
            let sectionSchema = (moduleInfo[topKey] && moduleInfo[topKey].settings_schema) || {};
            // schema-only fields are rendered too, so a non-admin's "core" schema is cut to
            // the per-user keys as its values are above, or every instance-wide field shows
            if (!isAdmin && topKey === 'core') {
                sectionSchema = Object.fromEntries(
                    Object.entries(sectionSchema).filter(([key]) => PER_USER_CORE_KEYS.includes(key)));
            }
            category.settings = buildFieldSettings(topValue, sectionSchema, topKey);
        }

        categories[topKey] = category;
    }

    return categories;
}

function buildFieldSettings(obj, schema, prefix = '') {
    obj = (obj && typeof obj === 'object') ? obj : {};
    schema = (schema && typeof schema === 'object') ? schema : {};
    if (!Object.keys(obj).length && !Object.keys(schema).length) return {};

    const settings = {};

    // config.yml holds values, not the full set of fields: after an update a new
    // schema key may not be there yet. render schema-only fields with their default.
    const keys = [...new Set([...Object.keys(obj), ...Object.keys(schema)])];
    for (const key of keys) {
        const fullKey = prefix ? `${prefix}.${key}` : key;
        const fieldSchema = schema[key] || {};
        const value = Object.prototype.hasOwnProperty.call(obj, key) ? obj[key] : schemaDefault(fieldSchema);

        // Check if schema defines this field with metadata
        const hasSchemaDefinition = fieldSchema && (fieldSchema.type !== undefined || fieldSchema.default !== undefined || fieldSchema.description !== undefined);

        if (hasSchemaDefinition) {
            // Schema defines the field - use schema for metadata, value for current value
            const schemaValue = fieldSchema.default !== undefined ? fieldSchema.default : value;
            // a select whose stored value isn't one of its options (e.g. a voice the TTS server no
            // longer offers) shows the default option, which is what the backend falls back to,
            // instead of a blank dropdown
            let shownValue = value;
            const optionKeys = fieldSchema.type === 'select' ? Object.keys(fieldSchema.options || {}) : [];
            if (optionKeys.length && !optionKeys.includes(String(value))) {
                shownValue = optionKeys.includes(String(fieldSchema.default)) ? fieldSchema.default : optionKeys[0];
            }
            settings[key] = {
                title: formatLabel(key),
                type: fieldSchema.type === 'long_text' ? 'textarea' : (fieldSchema.type || detectFieldType(schemaValue, fullKey)),
                description: fieldSchema.description || null,
                unsafe: fieldSchema.unsafe || false,
                value: shownValue,
                options: fieldSchema.options || null,
                min: fieldSchema.min,
                max: fieldSchema.max,
                step: fieldSchema.step,
                depends: fieldSchema.depends || null
            };
        } else if (typeof value === 'object' && value !== null && !Array.isArray(value) && !isToggleList(value)) {
            // Nested object without schema definition - recurse
            settings[key] = {
                type: 'object',
                title: formatLabel(key),
                description: fieldSchema.description || null,
                depends: fieldSchema.depends || null,
                settings: buildFieldSettings(value, fieldSchema, fullKey)
            };
        } else if (isToggleList(value)) {
            settings[key] = {
                type: 'toggle_list',
                title: formatLabel(key),
                description: fieldSchema.description || null,
                value: value
            };
        } else if (Array.isArray(value)) {
            settings[key] = {
                type: 'array',
                title: formatLabel(key),
                description: fieldSchema.description || null,
                value: value
            };
        } else if (typeof value === 'object') {
            settings[key] = {
                type: 'object',
                title: formatLabel(key),
                description: fieldSchema.description || null,
                settings: buildFieldSettings(value, fieldSchema, fullKey)
            };
        } else {
            // Primitive value without schema definition
            settings[key] = {
                title: formatLabel(key),
                type: detectFieldType(value, fullKey),
                description: fieldSchema.description || null,
                unsafe: fieldSchema.unsafe || false,
                depends: fieldSchema.depends || null,
                value: value,
                options: fieldSchema.options || null,
                min: fieldSchema.min,
                max: fieldSchema.max,
                step: fieldSchema.step
            };
        }
    }

    return settings;
}
