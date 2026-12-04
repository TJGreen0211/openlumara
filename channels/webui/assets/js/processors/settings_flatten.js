function flattenForBackend(categories) {
    const result = {};
    // paths of free-form dict fields (the key/value "object" editor). The backend deep-merges
    // the payload into the existing config, which can only add keys; these paths are replaced
    // wholesale instead so removed/renamed entries actually disappear.
    const replacePaths = [];

    for (const [catKey, category] of Object.entries(categories)) {
        if (!category.settings && !category.enabled && !category.disabled) continue;

        result[catKey] = {};

        // Handle modules/channels
        if (category.isModuleCategory) {
            if (category.enabled !== undefined) result[catKey].enabled = category.enabled;
            if (category.disabled !== undefined) result[catKey].disabled = category.disabled;

            if (category.settings) {
                result[catKey].settings = {};
                for (const [name, module] of Object.entries(category.settings)) {
                    if (module.value) {
                        result[catKey].settings[name] = flattenSettings(
                            module.value, [catKey, 'settings', name], replacePaths);
                    }
                }
            }
        } else {
            // Regular category - flatten all settings
            result[catKey] = flattenSettings(category.settings, [catKey], replacePaths);
        }
    }

    if (replacePaths.length) {
        result.replace_paths = replacePaths;
    }
    return result;
}

// The part of a flattenForBackend() payload that differs from the one built when the settings
// were loaded. Saving the whole payload wrote back every value as it was at load time, so a
// settings panel left open in another tab or device reverted changes made elsewhere since.
// Leaves, arrays (enabled/disabled lists) and free-form object fields (replace_paths) are
// compared whole; plain sections are walked so only changed keys are kept. Module/channel
// on/off lists go out as `toggles` ({modules: {enable: [...], disable: [...]}}), applied to the
// lists as they are on the server, so another panel's toggles aren't undone either.
const TOGGLE_SECTIONS = ['modules', 'user_modules', 'channels', 'user_channels'];

function diffForBackend(current, original) {
    const replacePaths = current.replace_paths || [];
    const samePath = (a, b) => a.length === b.length && a.every((key, i) => key === b[i]);
    const isReplacePath = path => replacePaths.some(p => samePath(p, path));
    const isSection = value => value !== null && typeof value === 'object' && !Array.isArray(value);

    const walk = (cur, orig, path) => {
        const out = {};
        for (const [key, value] of Object.entries(cur)) {
            if (path.length === 0 && (key === 'replace_paths' || key === 'toggles')) continue;
            const keyPath = [...path, key];
            const before = isSection(orig) ? orig[key] : undefined;
            if (isSection(value) && !isReplacePath(keyPath)) {
                const changed = walk(value, before, keyPath);
                if (Object.keys(changed).length) out[key] = changed;
            } else if (JSON.stringify(value ?? null) !== JSON.stringify(before ?? null)) {
                out[key] = value;
            }
        }
        return out;
    };

    const diff = walk(current, original, []);

    const toggles = {};
    for (const section of TOGGLE_SECTIONS) {
        const changed = diff[section];
        if (!changed || !('enabled' in changed || 'disabled' in changed)) continue;
        const was = (original[section] || {}).enabled || [];
        const now = (current[section] || {}).enabled || [];
        const enable = now.filter(name => !was.includes(name));
        const disable = was.filter(name => !now.includes(name));
        if (enable.length || disable.length) toggles[section] = { enable, disable };
        delete changed.enabled;
        delete changed.disabled;
        if (!Object.keys(changed).length) delete diff[section];
    }
    if (Object.keys(toggles).length) diff.toggles = toggles;

    const sent = replacePaths.filter(path => {
        let node = diff;
        for (const key of path) {
            if (!isSection(node) || !(key in node)) return false;
            node = node[key];
        }
        return true;
    });
    if (sent.length) diff.replace_paths = sent;
    return diff;
}

function flattenSettings(settings, path = [], replacePaths = []) {
    const result = {};
    for (const [key, setting] of Object.entries(settings || {})) {
        if (setting.type === 'object' && setting.settings) {
            result[key] = flattenSettings(setting.settings, [...path, key], replacePaths);
        } else {
            result[key] = setting.value;
            if (setting.type === 'object') {
                replacePaths.push([...path, key]);
            }
        }
    }
    return result;
}

