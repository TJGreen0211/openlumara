/*
 * tells an open tab when the server is serving newer WebUI files than the
 * version it loaded. the hash comes from the same content hash that drives
 * sw.js, so a restart after an update is all it takes to trigger the notice.
 */
UPDATE_STORE = {
    available: false,
    serverVersion: null,
    dismissedVersion: null,
    _timer: null,
    _checkSeq: 0,
    _inFlight: null,
    _lastCheckAt: 0,

    async check() {
        // init() and the websocket's `ready` event ask at the same time; one
        // request is enough for both.
        if (this._inFlight) { return this._inFlight; }
        // `ready` can arrive a moment after init()'s check has finished, so
        // overlapping promises alone are not enough. A short window also keeps
        // a reconnect during startup from rechecking a version we just read.
        const now = Date.now();
        if (this._lastCheckAt && now - this._lastCheckAt < 2000) { return; }
        this._lastCheckAt = now;
        const seq = ++this._checkSeq;
        this._inFlight = (async () => {
            try {
                const { version } = await simpleApiFetch('/api/system/version');
                if (seq !== this._checkSeq) return;
                this.serverVersion = version;
                const pageVersion = document.documentElement.dataset.assetVersion;
                if (version === pageVersion) {
                    this.dismissedVersion = null;
                }
                this.available = version !== pageVersion && version !== this.dismissedVersion;
            } catch (_) {
                // the backend may be restarting; the next ready/poll will retry. a failed
                // check doesn't count, so the reconnect right after a restart still asks
                if (seq === this._checkSeq) this._lastCheckAt = 0;
            }
        })().finally(() => { this._inFlight = null; });
        return this._inFlight;
    },

    dismiss() {
        this.dismissedVersion = this.serverVersion;
        this.available = false;
    },

    refresh() {
        window.location.reload();
    },

    init() {
        this.check();
        this._timer = setInterval(() => {
            if (!document.hidden) this.check();
        }, 10 * 60 * 1000);
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden) this.check();
        });
    }
};
