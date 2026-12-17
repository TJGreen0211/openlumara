/*
 * fork: Web Push for Check-ins (modules/webpush). Follows the Check-ins notifications switch
 * (the core `notifications` store): while it's on and the browser allows notifications,
 * this browser has a push subscription saved for the logged-in user, so results reach it
 * with OpenLumara closed; turned off, the subscription is removed here and on the server.
 * The push and notificationclick handlers are core's (sw.js). routes: /api/ext/webpush/*
 */
const WEBPUSH_OWNER_KEY = 'webpush_owner';
// one sync at a time. kept out of the store: the effect below must not depend on it, or
// every sync ending would start another
const webpushSync = { running: null, again: false, wanted: false };

function webpushKeyBytes(base64url) {
    const padded = (base64url + '='.repeat((4 - base64url.length % 4) % 4)).replace(/-/g, '+').replace(/_/g, '/');
    const raw = atob(padded);
    return Uint8Array.from(raw, ch => ch.charCodeAt(0));
}

function webpushSameKey(subscription, publicKey) {
    const current = subscription?.options?.applicationServerKey;
    if (!current) return true;  // a browser that doesn't say: keep it
    const a = new Uint8Array(current);
    const b = webpushKeyBytes(publicKey);
    return a.length === b.length && a.every((byte, i) => byte === b[i]);
}

const WEBPUSH_STORE = {
    // this browser can take pushes (an installed app on iPhone and iPad)
    available: false,
    // this browser's subscription is saved for the user
    subscribed: false,
    error: null,

    init() {
        this.available = typeof navigator !== 'undefined' && 'serviceWorker' in navigator
            && typeof window !== 'undefined' && 'PushManager' in window && 'Notification' in window;
        if (!this.available) return;
        // follow the notifications switch and the browser's permission: only those two are
        // read here, and the sync starts outside the effect, so nothing else re-runs it
        Alpine.effect(() => {
            const notify = Alpine.store('notifications');
            const wanted = !!(notify?.enabled && notify?.permission === 'granted');
            setTimeout(() => this.sync(wanted));
        });
    },

    username() {
        return document.documentElement.getAttribute('data-user-username') || '';
    },

    // one sync at a time; a change meanwhile runs once more after it
    sync(wanted) {
        webpushSync.wanted = wanted;
        if (webpushSync.running) {
            webpushSync.again = true;
            return webpushSync.running;
        }
        webpushSync.running = (async () => {
            do {
                webpushSync.again = false;
                try {
                    await this._sync(webpushSync.wanted);
                    this.error = null;
                } catch (e) {
                    // not retried: the next change of the switch or permission tries again
                    this.error = e?.message || String(e);
                    console.warn('Web Push:', this.error);
                }
            } while (webpushSync.again);
            webpushSync.running = null;
        })();
        return webpushSync.running;
    },

    async _sync(wanted) {
        const registration = await navigator.serviceWorker.getRegistration();
        if (!registration) return;
        let subscription = await registration.pushManager.getSubscription();
        const owner = localStorage.getItem(WEBPUSH_OWNER_KEY);
        // made for another account on this browser: drop it, so that account's results
        // stop coming here (its push service then tells the server it's gone)
        if (subscription && owner !== null && owner !== this.username()) {
            await subscription.unsubscribe();
            subscription = null;
            localStorage.removeItem(WEBPUSH_OWNER_KEY);
        }
        if (!wanted) {
            if (subscription) {
                await simpleApiPost('/api/ext/webpush/remove', { endpoint: subscription.endpoint });
                await subscription.unsubscribe();
                localStorage.removeItem(WEBPUSH_OWNER_KEY);
            }
            this.subscribed = false;
            return;
        }
        const query = subscription ? `?endpoint=${encodeURIComponent(subscription.endpoint)}` : '';
        const status = await simpleApiFetch(`/api/ext/webpush/status${query}`);
        // the server's key changed: a subscription made with the old one can't be used
        if (subscription && !webpushSameKey(subscription, status.public_key)) {
            await subscription.unsubscribe();
            subscription = null;
        }
        if (!subscription) {
            subscription = await registration.pushManager.subscribe({
                userVisibleOnly: true, applicationServerKey: webpushKeyBytes(status.public_key),
            });
        } else if (status.subscribed) {
            this.subscribed = true;
            localStorage.setItem(WEBPUSH_OWNER_KEY, this.username());
            return;
        }
        await simpleApiPost('/api/ext/webpush/subscribe', {
            subscription: subscription.toJSON(), origin: window.location.origin,
        });
        localStorage.setItem(WEBPUSH_OWNER_KEY, this.username());
        this.subscribed = true;
    },
};

document.addEventListener('alpine:init', () => {
    Alpine.store('webpush', WEBPUSH_STORE);
});
