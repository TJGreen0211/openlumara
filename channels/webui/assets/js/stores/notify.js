/*
 * notif.js — Browser push notifications
 * Uses the Web Notifications API to alert the user of new messages
 * when the browser tab is not in focus.
 */

const NOTIFY_STORE = {
    permission: "default",       // default | granted | denied
    enabled: false,              // user toggle

    async init() {
        // Read permission state
        if ("Notification" in window) {
            this.permission = Notification.permission;
        }

        // Check for stored preference
        try {
            const saved = localStorage.getItem("webui_notif_enabled");
            if (saved === "true") this.enabled = true;
        } catch {}

        // Listen for permission changes (user may grant later)
        if ("Notification" in window) {
            Notification.onpermissionchange = () => {
                this.permission = Notification.permission;
            };
            // fork: a change in the browser's site settings shows once the user is back
            document.addEventListener("visibilitychange", () => {
                if (document.visibilityState === "visible") this.permission = Notification.permission;
            });
        }

        // the permission prompt is deliberately not shown here: prompting on page
        // load is jarring and browsers penalize it. chat.send() asks on the
        // user's first message instead (see maybeRequestPermission)
    },

    maybeRequestPermission() {
        // ask once, from a user gesture, and only if the user hasn't decided yet
        if (!("Notification" in window) || this.permission !== "default") return;
        this.requestPermission();
    },

    async requestPermission() {
        if (!("Notification" in window)) {
            console.warn("Browser does not support notifications.");
            return false;
        }

        if (this.permission === "granted") return true;
        if (this.permission === "denied") {
            console.warn("Notification permission was denied.");
            return false;
        }

        try {
            this.permission = await Notification.requestPermission();
            if (this.permission === "granted") {
                localStorage.setItem("webui_notif_enabled", "true");
                this.enabled = true;
            }
            return this.permission === "granted";
        } catch (err) {
            console.error("Failed to request notification permission:", err);
            return false;
        }
    },

    // fork: the Check-ins panel's notification control
    supported() {
        return typeof window !== "undefined" && "Notification" in window;
    },

    // iPhone/iPad Safari (including iPadOS asking for the desktop site)
    isIOS() {
        const nav = typeof navigator !== "undefined" ? navigator : {};
        return /iPad|iPhone|iPod/.test(nav.userAgent || "")
            || (nav.platform === "MacIntel" && nav.maxTouchPoints > 1);
    },

    // running as an app added to the Home Screen
    standalone() {
        try {
            return window.matchMedia?.("(display-mode: standalone)")?.matches || navigator.standalone === true;
        } catch {
            return false;
        }
    },

    // unsupported | blocked | ask | on | off
    state() {
        if (!this.supported()) return "unsupported";
        if (this.permission === "denied") return "blocked";
        if (this.permission !== "granted") return "ask";
        return this.enabled ? "on" : "off";
    },

    // a click in the panel: the permission prompt needs this user gesture
    async turnOn() {
        if (this.permission === "granted") {
            this.setEnabled(true);
            return true;
        }
        return await this.requestPermission();
    },

    setEnabled(on) {
        this.enabled = !!on;
        try { localStorage.setItem("webui_notif_enabled", on ? "true" : "false"); } catch {}
    },

    statusText(status) {
        if (status === "needs approval") return "Needs your OK";
        if (status === "expired") return "Nobody answered in time: it didn't run";
        if (status === "error" || String(status || "").startsWith("error")) return "Failed";
        return "New result";
    },

    // the chat is on screen in this tab: the user sees the result land
    chatOnScreen(chatId) {
        return !!chatId && document.visibilityState === "visible"
            && Alpine.store("chat")?.selectedChat === chatId;
    },

    // a scheduled job's result (or approval request) landed in one of the user's chats:
    // a toast in this tab with the start of the result, and a browser notification with
    // the job's title and status only (never the result: it shows on the lock screen)
    async scheduledResult(data) {
        if (!data || this.chatOnScreen(data.chat_id)) return;
        const approval = data.status === "needs approval";
        const title = data.title || "Check-in";
        let text;
        if (approval) text = `${title} needs your OK`;
        else if (data.status === "expired") text = `${title}: nobody answered in time, so it didn't run`;
        else if (data.status === "error") text = `${title} failed`;
        else text = data.excerpt ? `${title}: ${data.excerpt}` : `${title}: new result`;
        const open = async () => {
            if (!data.chat_id) return;
            await Alpine.store("schedule").openChat({ chat_id: data.chat_id });
            const ui = Alpine.store("ui");
            if (ui.isMobile) ui.closeSidebar();
        };
        if (document.visibilityState === "visible") {
            Alpine.store("ui").notify(text, 10000, data.chat_id ? { label: approval ? "Review" : "Open", run: open } : null);
        }
        // the toast is enough while the user is in this tab
        if (document.visibilityState === "visible" && document.hasFocus?.()) return;
        await this.show(title, this.statusText(data.status), data.run_id, open, undefined, data.chat_id);
    },

    // fork: a notification shown by the service worker (Web Push) was clicked. Only the
    // user's own chats open: the chat routes refuse anyone else's
    async openChatFromNotification(chatId) {
        if (!chatId || typeof chatId !== "string") return;
        try {
            await Alpine.store("schedule").openChat({ chat_id: chatId });
            const ui = Alpine.store("ui");
            if (ui.isMobile) ui.closeSidebar();
        } catch (err) {
            console.warn("couldn't open the notification's chat:", err);
        }
    },

    // a browser notification. Android's Chrome has no Notification constructor for
    // pages, only the service worker's showNotification: its click handler (sw.js)
    // opens data.chat_id, so chatId goes in the options
    async show(title, body, tag, onClick, icon = "/favicon.ico", chatId = "") {
        if (!this.enabled || this.permission !== "granted") return false;
        const options = { body, icon, badge: icon, tag: tag || "openlumara", requireInteraction: false,
                          data: { chat_id: typeof chatId === "string" ? chatId : "" } };
        try {
            const notification = new Notification(title, options);
            notification.onclick = () => {
                window.focus();
                notification.close();
                onClick?.();
            };
            return true;
        } catch {
            try {
                const registration = await navigator.serviceWorker?.getRegistration?.();
                if (!registration) return false;
                await registration.showNotification(title, options);
                return true;
            } catch (err) {
                console.error("Failed to show notification:", err);
                return false;
            }
        }
    },

    async send(body, icon = "/favicon.ico") {
        if (!this.enabled) return false;
        if (this.permission !== "granted") return false;

        try {
            new Notification("OpenLumara", {
                body: body,
                icon: icon,
                badge: icon,
                tag: "openlumara",
                requireInteraction: false
            });
        } catch (err) {
            console.error("Failed to show notification:", err);
        }
    }
};
