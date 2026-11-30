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

