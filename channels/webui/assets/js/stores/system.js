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
        await simpleApiPost("/api/system/restart");
        this.restarting = false;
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
        // the values the chat UI reads (mic button, voice preview, speech mode)
        // so they work without loading the settings schema and TTS voice list.
        const settings = Alpine.store('settings');
        if (settings && !(settings.settings?.api && 'voice_enabled' in settings.settings.api)) {
            settings.settings = {
                api: {
                    voice_enabled: this.data.voice_enabled,
                    voice_output: this.data.voice_output,
                    voice_auto_stop: this.data.voice_auto_stop,
                },
                channels: { settings: { webui: {
                    tts_server_url: this.data.tts_server_url,
                    voice_preview_style: this.data.voice_preview_style,
                    stt_whisper_server_url: this.data.stt_whisper_server_url,
                } } },
                modules: { settings: { meetings: {
                    stt_diarize_meetings: this.data.stt_diarize_meetings,
                } } },
            };
        }
        this.loaded = true;
    }
}
