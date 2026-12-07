// A few Settings templates bind these labels even while the modal is hidden.
// The full maps arrive when Settings first opens; these placeholders keep
// Alpine from evaluating `categories.appearance.title` against undefined.
const SETTINGS_CATEGORY_PLACEHOLDERS = {
    appearance: { title: '', description: '' },
    audio: { title: '', description: '' },
};

SETTINGS_STORE = {
    // --- API State ---
    apiStatus: false,
    apiError: false,
    
    // --- Settings Data ---
    settings: {},
    originalCategories: JSON.parse(JSON.stringify(SETTINGS_CATEGORY_PLACEHOLDERS)),
    changedModuleSettings: new Set(),
    categories: JSON.parse(JSON.stringify(SETTINGS_CATEGORY_PLACEHOLDERS)),

    activeCategory: null,
    loading: false,
    
    // --- Feature Flags ---
    showUnsafe: false,
    
    // --- Model Cache ---
    cachedModels: null,
    modelsLoadError: null,
    moduleInfoCache: {},

    systemPrompt: '',
    
    // --- Computed Getters ---
    get hasChanges() {
        return JSON.stringify(this.categories) !== JSON.stringify(this.originalCategories);
    },

    // --- Role-based access (mirrors the backend's _require_admin/_system_authorize) ---
    // single-user mode (login disabled) has no roles, so everything is allowed there
    get userRole() {
        return document.documentElement.getAttribute('data-user-role') || 'user';
    },

    get isAdmin() {
        if (document.documentElement.getAttribute('data-login-enabled') !== 'true') {
            return true;
        }
        return this.userRole === 'admin';
    },

    get sortedCategories() {
        const systemData = Alpine.store('system').data;
        const mailAvailable = systemData?.mail_available;
        return Object.entries(this.categories)
            .filter(([cat]) => cat !== 'mail' || mailAvailable)
            .sort(([a, catA], [b, catB]) => (catA.order || 0) - (catB.order || 0));
    },

    get filteredSubItems() {
        return (cat) => {
            const catData = this.categories[cat];
            if (!catData || !catData.enabled) return [];
            return catData.enabled.filter(item => 
                this.showUnsafe || !catData.unsafeModules[item]
            );
        };
    },

    groupByCategory(catData, items) {
        // modules name a category on their class ("core", "life", ...): group them under
        // those headings, alphabetically, with uncategorised ones last as "Other". a list
        // with nothing categorised (channels, most user modules) gets one unlabelled group
        const moduleCategories = catData?.moduleCategories || {};
        const groups = new Map();
        for (const item of items) {
            const label = moduleCategories[item] ? formatLabel(moduleCategories[item]) : 'Other';
            if (!groups.has(label)) groups.set(label, []);
            groups.get(label).push(item);
        }
        const sorted = [...groups.entries()].sort(([a], [b]) => {
            if (a === 'Other') return 1;
            if (b === 'Other') return -1;
            return a.localeCompare(b);
        });
        const unlabelled = sorted.length === 1 && sorted[0][0] === 'Other';
        return sorted.map(([label, groupItems]) => ({ label: unlabelled ? '' : label, items: groupItems }));
    },

    get groupedSubItems() {
        return (cat) => this.groupByCategory(this.categories[cat], this.filteredSubItems(cat));
    },

    // --- Init & Load ---
    // load() runs when Settings first opens, not on page load: it fetches the
    // module schema, system prompt and TTS voice list, none of which the chat
    // needs. ui.openModal('settings') calls it before showing the modal.
    async load() {
        this.loading = true;
        this.error = null;

        try {
            // independent requests: fetch them together instead of one by one
            const moduleInfo = simpleApiFetch('/api/settings/get_module_info').catch((infoErr) => {
                console.warn('Failed to fetch module info:', infoErr);
                return this.moduleInfoCache;
            });
            const systemPrompt = this.loadSystemPrompt();
            const apiCheck = this.checkApiConnection();

            const rawSettings = await simpleApiFetch('/api/settings/load');
            this.settings = rawSettings;
            this.moduleInfoCache = await moduleInfo;

            // expose the session role to the rest of the frontend
            window.userRole = this.userRole;

            // non-admin users only get their own (per-user) settings; global
            // categories/toggles are filtered out here (the backend enforces it too)
            this.categories = buildSettingsStructure(rawSettings, this.moduleInfoCache, this.isAdmin);
            this.originalCategories = JSON.parse(JSON.stringify(this.categories));
            this.changedModuleSettings.clear();

            this.showUnsafe = this.settings.channels.settings.webui.show_unsafe_settings;

            await systemPrompt;

            await apiCheck;
        } catch (err) {
            console.error('Failed to load settings:', err);
            this.error = err.message || 'Failed to load settings';
        } finally {
            this.loading = false;
        }
    },

    // fork: the prompt preview needs a working API connection. without one (a fresh
    // install, or a just-saved URL that can't be reached) show why in the preview,
    // instead of failing the whole load or reporting a save that succeeded as failed
    async loadSystemPrompt() {
        try {
            this.systemPrompt = await simpleApiFetch("/api/chat/prompt");
        } catch (err) {
            const reason = (typeof err === 'string' ? err : err?.message) || 'unknown error';
            this.systemPrompt = `The system prompt can't be shown: ${reason}`;
        }
    },

    async checkApiConnection() {
        // get API connection status
        try {
            this.apiStatus = await simpleApiFetch("/api/check_connection");
        } catch (e) {
           this.apiStatus = false;
        }
    },

    async fetchModels() {
        console.log("fetching models..");

        this.loading = true;

        try {
            this.cachedModels = await simpleApiFetch('/api/models');
            this.modelsLoadError = null;
        } catch (err) {
            console.error('Failed to fetch models:', err);
            this.modelsLoadError = err || 'Failed to fetch models';
            this.cachedModels = null;
        }

        this.loading = false;
    },

    revertChanges() {
        // put back everything changed since the last load or save. copied into the existing
        // objects rather than swapping in a fresh copy: rows keep a reference to their
        // setting object (x-data="{ setting: ... }"), and would go on editing a stale one
        const restore = (target, source) => {
            for (const key of Object.keys(target)) {
                if (!(key in source)) delete target[key];
            }
            for (const [key, value] of Object.entries(source)) {
                const isObject = (v) => v && typeof v === 'object' && !Array.isArray(v);
                if (isObject(value) && isObject(target[key])) {
                    restore(target[key], value);
                } else {
                    target[key] = value && typeof value === 'object' ? JSON.parse(JSON.stringify(value)) : value;
                }
            }
        };
        restore(this.categories, this.originalCategories);
        this.changedModuleSettings.clear();
        this.error = null;
    },

    async saveSettings() {
        // localStorage-only preference: persist it whether or not the server save runs
        localStorage.setItem('expandReasoning', Alpine.store('ui').expandReasoning);

        // Only POST when something in the modal actually changed, and only the changed
        // values (diffForBackend): everything else in the modal is as it was when it opened,
        // and sending it back would revert changes made meanwhile via /config set,
        // /module enable, another tab or another device.
        if (!this.hasChanges && this.changedModuleSettings.size === 0) {
            return true;
        }

        this.loading = true;
        this.error = null;

        console.log("saving settings to server..");

        try {
            const backendData = flattenForBackend(this.categories);
            const payload = diffForBackend(backendData, flattenForBackend(this.originalCategories));
            payload.changed_modules = Array.from(this.changedModuleSettings);

            await simpleApiPost('/api/settings/save', payload);
            // request-only metadata, not config
            delete backendData.replace_paths;

            // restart server if enabled modules/channels changed
            // (optional chaining: non-admin categories like channels are filtered out of the structure)
            const changed = (a, b) => JSON.stringify(a ?? null) !== JSON.stringify(b ?? null);
            if (
                changed(this.categories.modules?.enabled, this.originalCategories.modules?.enabled)
                || changed(this.categories.user_modules?.enabled, this.originalCategories.user_modules?.enabled)
                || changed(this.categories.channels?.enabled, this.originalCategories.channels?.enabled)
                || changed(this.categories.user_channels?.enabled, this.originalCategories.user_channels?.enabled)
            ) {
                console.log("restarting server..");
                this.settings = backendData;
                this.originalCategories = JSON.parse(JSON.stringify(this.categories));
                this.changedModuleSettings.clear();

                await Alpine.store('system').restart("Restarting the server to apply your changes..");
                return true;
            }

            // Reconnect API if API settings changed
            else if (
                (JSON.stringify(this.categories.api) !== JSON.stringify(this.originalCategories.api))
            ) {
                try {
                    console.log("reconnecting API");
                    await simpleApiPost('/api/reconnect', {});
                    this.apiError = null;
                } catch (reconnectErr) {
                    this.apiError = reconnectErr;
                    console.warn('Reconnect failed:', reconnectErr);
                }
            }

            this.settings = backendData;
            this.originalCategories = JSON.parse(JSON.stringify(this.categories));

            this.changedModuleSettings.clear();

            // re-fetch system prompt
            await this.loadSystemPrompt();
            // the chat UI reads the instance's voice setup from system data: refresh it so
            // a changed speech server or diarization switch applies without a page reload
            Alpine.store('system')?.loadData?.()?.catch?.(() => {});
            return true;
        } catch (err) {
            // simpleApiPost throws the server's message as a plain string
            this.error = (typeof err === 'string' ? err : err?.message) || 'Failed to save settings';
            return false;
        } finally {
            this.loading = false;
        }
    },

    // the unified module/channel list: admins see everything (enabled + disabled,
    // toggles included); regular users only see the enabled items (no toggles)
    filterUnifiedList(catData) {
        if (!catData) return [];
        if (this.isAdmin) {
            return [...catData.enabled, ...catData.disabled];
        }
        return [...catData.enabled];
    },

    groupedUnifiedList(catData) {
        // the module list page, under the same category headings as the sidebar
        const visible = this.filterUnifiedList(catData)
            .filter(item => this.showUnsafe || !catData.unsafeModules[item]);
        return this.groupByCategory(catData, visible);
    },

    toggleEnabled(category, itemName) {
        const cat = this.categories[category];
        if (!cat) return;

        const isEnabled = cat.enabled.includes(itemName);
        
        if (isEnabled) {
            // Disable: remove from enabled, add to disabled
            cat.enabled = cat.enabled.filter(item => item !== itemName);
            cat.disabled.push(itemName);
        } else {
            // Enable: remove from disabled, add to enabled
            cat.disabled = cat.disabled.filter(item => item !== itemName);
            cat.enabled.push(itemName);
        }
        
        // Sort for consistency
        cat.enabled.sort();
        cat.disabled.sort();
    },

}
