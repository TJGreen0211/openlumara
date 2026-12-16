SYSTEM_STORE = {
    data: {},
    logs: [],
    running: true,
    restarting: false,
    message: '',
    // consumed by the first websocket `ready`, independently of load timing
    readySeen: false,
    // true once the startup load has finished
    loaded: false,
    _loadPromise: null,

    async restart(message = 'Restarting server..') {
        this.message = message || "Restarting server..";
        this.restarting = true;

        try {
            await simpleApiPost("/api/system/restart");
        } catch (e) {
            // expected: the server dies while handling the request.
            // the websocket reconnect in services/websockets.js reloads
            // the page once the server is back, so keep the overlay up.
            if (window.socket && window.socket.readyState === WebSocket.OPEN) {
                // server survived the call: this was a real failure
                this.restarting = false;
                this.message = String(e);
                try { Alpine.store('ui').notify(`The server couldn't restart: ${e?.message || e}`, 12000); } catch (err) {}
            }
            return;
        }

        // request completed: the server is about to go down and the page
        // reloads itself on reconnect, so leave restarting=true here
    },

    async loadData() {
        if (this._loadPromise) { return this._loadPromise; }
        this._loadPromise = this._fetchData().finally(() => { this._loadPromise = null; });
        return this._loadPromise;
    },

    async _fetchData() {
        // logs are admin-only in multi-user mode, so fetch them separately
        // so that the rest of the system data still loads for regular users
        const [logs, data] = await Promise.allSettled([
            simpleApiFetch("/api/system/logs"),
            simpleApiFetch("/api/system/data"),
        ]);
        this.logs = logs.status === 'fulfilled' ? logs.value : [];
        if (data.status === 'rejected') { throw data.reason; }
        this.data = data.value;

        // Until Settings is opened, the full settings store is empty. Seed just
        // the user's own voice values the chat UI reads (mic button, speech mode)
        // so they work without loading the settings schema and TTS voice list.
        // The instance's voice setup (tts_available, stt_available,
        // voice_preview_style, stt_diarize_meetings) is read from this.data: a
        // regular user's settings have no channels/modules, so it can't live there.
        const settings = Alpine.store('settings');
        if (settings && !(settings.settings?.api && 'voice_enabled' in settings.settings.api)) {
            settings.settings = {
                api: {
                    voice_enabled: this.data.voice_enabled,
                    voice_output: this.data.voice_output,
                    voice_auto_stop: this.data.voice_auto_stop,
                },
            };
        }
        this.loaded = true;
    }
}
