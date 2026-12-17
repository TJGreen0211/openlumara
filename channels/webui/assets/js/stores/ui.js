// fork: module-backed tabs that list chats. Chats is the only core tab; Check-ins and
// Meetings come from the scheduler and meetings modules' sidebars and list their own
// reserved categories (SIDEBAR_PANEL_CATEGORIES in stores/chat.js).
// tab id -> the chat store's panel
const SIDEBAR_CHAT_TABS = {
    '': 'chats',
    'scheduler/check-ins': 'checkins',
    'meetings/meetings': 'meetings',
};
// panel -> its tab id (the reverse of SIDEBAR_CHAT_TABS)
const CHAT_PANEL_TABS = { chats: '', checkins: 'scheduler/check-ins', meetings: 'meetings/meetings' };
// saved tabs from before Check-ins and Meetings became module panels
const LEGACY_SIDEBAR_TABS = {
    checkins: 'scheduler/check-ins',
    meetings: 'meetings/meetings',
    'scheduler/jobs': 'scheduler/check-ins',
};
function initialSidebarTab() {
    const saved = localStorage.getItem('sidebarTab') || '';
    const tab = LEGACY_SIDEBAR_TABS[saved] ?? saved;
    if (tab !== saved) { localStorage.setItem('sidebarTab', tab); }
    return tab;
}

UI_STORE = {
    scrollThreshold: 50,
    errors: [],
    currentModal: null,
    // short non-blocking message (e.g. "couldn't delete: not connected"), see notify()
    notice: null,
    noticeAction: null,
    _noticeTimer: null,
    // 'connected' | 'disconnected' - drives the status row and More-button tint
    connectionState: 'disconnected',

    // filled once at startup from the user's memories (no model call)
    greetingName: '',
    _greetingLoaded: false,
    // Alpine only re-runs x-text when a reactive value changes. new Date() in the
    // greeting getters is not reactive, so a tab left open from morning would keep
    // saying "Good morning". Bump this to re-evaluate the time-of-day phrase.
    _clockTick: Date.now(),
    welcomePhrases: [
        'Welcome back.',
        'What can I help with?',
        'What’s next?',
        'Ready when you are.',
        'Where should we start?',
        'What\'s on your mind?',
        'Pick up where you left off.',
        'What do you want to tackle?',
    ],

    shouldScroll: true,
    scrollToTurnIndex: null,

    windowWidth: window.innerWidth,
    isMobile: false,
    _layoutHeight: window.innerHeight,
    _composerFocused: false,
    _composerKeyboardOpen: false,
    _keyboardCloseTimer: null,
    _lastGestureAt: 0,

    showSidebar: true,
    // number of mobile navigation states pushed onto history (0 or 1)
    _navDepth: 0,

    // the sidebar shell (copied from upstream): a tab bar and the active tab's panel.
    // collapsed leaves only the tab bar (desktop); the width is the whole sidebar's
    sidebarCollapsed: localStorage.getItem('sidebarCollapsed') === 'true',

    sidebarWidth: parseInt(localStorage.getItem('sidebarWidth')) || 288,
    sidebarResizing: false,

    sidebarTab: initialSidebarTab(),

    // the section Settings opens on, for a button that leads to one (see openSettings)
    settingsSection: null,

    expandReasoning: true,

    // the meetings module owns this store; with it off there is no store at all,
    // so the core mic lock and sidebar actions read this safe getter instead
    get meetingActive() {
        const meets = Alpine.store('meets');
        return !!(meets && meets.active);
    },

    // true only for a blank chat that is ready for its first message.
    // drives the centered welcome layout; streaming, meetings, loading and
    // chats whose id has not arrived yet keep the normal bottom-composer layout.
    get isNewChat() {
        const chat = Alpine.store('chat');
        const runs = Alpine.store('runs');
        // the ui store registers (and starts watching this) before chat and runs
        if (!chat || !runs || chat.selectedChat == null) { return false; }
        return chat.turnHistory?.length === 0 &&
            !chat.chatLoading &&
            !runs.isBusy(chat.selectedChat) &&
            !this.meetingActive;
    },

    // "Good evening, TJ." - headline carries only the time and name.
    get welcomeTitle() {
        const now = new Date(this._clockTick);
        const hour = now.getHours();
        const time = hour < 12 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening';
        const name = (this.greetingName || '').trim();
        return name ? `${time}, ${name}.` : `${time}.`;
    },

    // the rotating phrase moves to the subtitle, keeping the headline short.
    // keyed to the chat and UTC calendar day so it stays stable across re-renders
    get welcomeSubtitle() {
        const now = new Date(this._clockTick);
        const day = Math.floor(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate()) / 86400000);
        const chatId = String(Alpine.store('chat')?.selectedChat ?? '');
        let hash = 0;
        for (let i = 0; i < chatId.length; i++) {
            hash = (hash * 31 + chatId.charCodeAt(i)) >>> 0;
        }
        return this.welcomePhrases[(day + hash) % this.welcomePhrases.length];
    },

    _refreshClock() {
        this._clockTick = Date.now();
    },

    async loadGreetingName(force = false) {
        if (this._greetingLoaded && !force) return;
        this._greetingLoaded = true;
        try {
            const data = await simpleApiFetch('/api/greeting-name');
            this.greetingName = data?.name || '';
        } catch (err) {
            // memory is optional; the neutral greeting is the fallback
            this.greetingName = '';
        }
    },

    async init() {
        // check if this is a phone
        this.windowWidth = window.innerWidth;
        this.isMobile = window.innerWidth <= 768;

        this._refreshClock();
        setInterval(() => this._refreshClock(), 60_000);
        document.addEventListener('visibilitychange', () => {
            if (!document.hidden) this._refreshClock();
        });

        // restore any open mobile navigation from history after a reload
        const navDepth = Number(history.state?.uiNavDepth) || 0;
        this._navDepth = this.isMobile ? Math.min(navDepth, 1) : 0;
        this.showSidebar = this.isMobile ? navDepth > 0 : true;

        // track viewport height for the mobile layout; the keyboard collapse is
        // driven by the tap that focuses the composer, not by this resize
        this._updateViewportHeight();
        if (window.visualViewport) {
            window.visualViewport.addEventListener('resize', () => this._updateViewportHeight());
            window.visualViewport.addEventListener('scroll', () => this._updateViewportHeight());
        } else {
            window.addEventListener('resize', () => this._updateViewportHeight());
        }
        for (const type of ['pointerdown', 'touchstart', 'mousedown']) {
            document.addEventListener(type, (event) => {
                this._lastGestureAt = Date.now();
                // a tap on the focused composer raises the keyboard without a
                // focusin; collapse now, as the focusin below does
                const input = document.getElementById('user-input');
                if (this.isMobile && !this._composerKeyboardOpen && input &&
                    document.activeElement === input && input.contains(event.target)) {
                    this._setComposerKeyboard(true);
                    this._updateViewportHeight();
                }
            }, { capture: true, passive: true });
        }
        // sending the first message (or opening a blank chat) with the keyboard up
        // swaps the lifted blank-chat composer for the fitted layout, or back
        if (typeof Alpine.effect === 'function') {
            Alpine.effect(() => {
                void this.isNewChat;
                requestAnimationFrame(() => this._updateViewportHeight());
            });
        }
        window.addEventListener('orientationchange', () => {
            this._layoutHeight = window.innerHeight;
            this._updateViewportHeight();
        });
        document.addEventListener('focusin', (event) => {
            if (event.target?.id !== 'user-input') return;
            this._composerFocused = true;
            // collapse on the tap that raises the keyboard, before it resizes
            // the viewport, so the two movements never stack into a bounce
            if (this.isMobile && Date.now() - this._lastGestureAt < 1200) {
                this._setComposerKeyboard(true);
                this._updateViewportHeight();
            }
        });
        document.addEventListener('focusout', (event) => {
            if (event.target?.id !== 'user-input') return;
            setTimeout(() => {
                if (document.activeElement?.id === 'user-input') return;
                this._composerFocused = false;
                clearTimeout(this._keyboardCloseTimer);
                this._keyboardCloseTimer = setTimeout(() => {
                    this._setComposerKeyboard(false);
                    this._updateViewportHeight();
                }, 320);
            }, 0);
        });
        window.addEventListener('popstate', (event) => {
            if (!this.isMobile) return;
            const depth = Number(event.state?.uiNavDepth) || 0;
            this._navDepth = depth;
            this.showSidebar = depth > 0;
        });

        this.expandReasoning = localStorage.getItem("expandReasoning") !== 'false';
    },

    _updateViewportHeight() {
        const viewport = window.visualViewport;
        const input = document.getElementById('user-input');

        if (!this.isMobile && this._composerKeyboardOpen) {
            this._setComposerKeyboard(false);
        }

        // focusin only catches a keyboard raised by the tap that focuses the
        // composer. one raised on a composer that already had focus (Android's
        // back gesture hides the keyboard without blurring) arrives as a
        // viewport shrink instead; with the composer focused that is the keyboard.
        if (this.isMobile && !this._composerKeyboardOpen && input && viewport &&
            document.activeElement === input && (viewport.scale || 1) < 1.01 &&
            Math.max(this._layoutHeight, window.innerHeight) - viewport.height > 150) {
            this._setComposerKeyboard(true);
        }

        // while the keyboard is open, a browser that ignores overlays-content may
        // shrink innerHeight: keep the resting height so the page never reflows.
        // once it closes, track the real viewport so the layout shrinks back.
        this._layoutHeight = this._composerKeyboardOpen
            ? Math.max(this._layoutHeight, window.innerHeight)
            : window.innerHeight;
        const layoutHeight = this._layoutHeight;

        // the keyboard covers the bottom of the page (overlays-content, and iOS
        // always) and the browser pans the view to keep the composer in sight, so
        // a chat's bottom composer would float wherever the pan left it. outside
        // the blank chat, fit the app to the visible area and follow its pan.
        const keyboard = this.isMobile && this._composerKeyboardOpen;
        const follow = !!(keyboard && viewport && !this.isNewChat);
        const height = follow ? Math.round(viewport.height) : layoutHeight;
        const top = follow ? Math.max(0, Math.round(viewport.offsetTop || 0)) : 0;
        const root = document.documentElement;
        const messages = follow ? document.getElementById('messages') : null;
        const atBottom = !!messages &&
            messages.scrollHeight - messages.scrollTop - messages.clientHeight < this.scrollThreshold;
        root.style.setProperty('--visual-viewport-height', `${height}px`);
        root.style.setProperty('--visual-viewport-top', `${top}px`);
        root.classList.toggle('composer-keyboard-follow', follow);
        // the list just got shorter: keep the newest message above the composer
        if (atBottom) messages.scrollTop = messages.scrollHeight;

        // the blank chat keeps its resting layout, so its centred composer never
        // reflows; lift it just enough to stay above the keyboard instead
        let lift = 0;
        if (keyboard && !follow && input) {
            const visibleBottom = (viewport?.offsetTop || 0) +
                (viewport?.height || layoutHeight);
            // the lift animates (welcome.css), and the keyboard sends resizes
            // while it does: take the region's offset as drawn right now, not
            // the target in --composer-lift, or the composer settles off the keyboard
            const region = input.closest('.input-region') || input;
            const currentLift = this._translateY(getComputedStyle(region).transform);
            const untransformedBottom = input.getBoundingClientRect().bottom - currentLift;
            lift = Math.min(0, Math.round(visibleBottom - untransformedBottom));
        }
        root.style.setProperty('--composer-lift', `${lift}px`);
    },

    // the vertical offset of a computed transform ("none", matrix() or matrix3d())
    _translateY(transform) {
        const match = /^matrix(3d)?\(([^)]*)\)$/.exec(String(transform || '').trim());
        if (!match) return 0;
        const values = match[2].split(',').map(Number);
        const value = match[1] ? values[13] : values[5];
        return Number.isFinite(value) ? value : 0;
    },

    _setComposerKeyboard(open) {
        clearTimeout(this._keyboardCloseTimer);
        this._keyboardCloseTimer = null;
        this._composerKeyboardOpen = open;
        document.documentElement.classList.toggle('composer-keyboard', open);
    },

    async openSidebar() {
        if (this.isMobile && !this.showSidebar) {
            this._navDepth = 1;
            history.pushState({ uiNav: 'chatlist', uiNavDepth: 1 }, '');
        }
        this.showSidebar = true;
    },

    async closeSidebar() {
        if (!this.showSidebar) return;
        this.showSidebar = false;
        if (this.isMobile && this._navDepth > 0) {
            history.go(-this._navDepth);
            this._navDepth = 0;
        }
    },

    async toggleSidebar() {
        if (this.showSidebar) await this.closeSidebar();
        else await this.openSidebar();
    },

    startSidebarResize(e) {
        if (this._sidebarDrag) {
            e.preventDefault();
            return;
        }

        e.preventDefault();
        this.sidebarResizing = true;

        const startX = e.clientX;
        const startWidth = this.sidebarWidth;
        const pointerId = e.pointerId;
        const target = e.currentTarget || e.target;

        try {
            target.setPointerCapture(pointerId);
        } catch (err) {}

        const onMove = (ev) => {
            if (ev.pointerId !== undefined && ev.pointerId !== pointerId) return;
            this.sidebarWidth = Math.min(560, Math.max(220, startWidth + ev.clientX - startX));
        };

        let ended = false;
        const onEnd = (ev) => {
            if (ev && ev.pointerId !== undefined && ev.pointerId !== pointerId) return;
            if (ended) return;

            ended = true;
            this.sidebarResizing = false;
            this._sidebarDrag = null;
            localStorage.setItem('sidebarWidth', String(this.sidebarWidth));

            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onEnd);
            window.removeEventListener('pointercancel', onEnd);
            window.removeEventListener('blur', onEnd);
            if (target) target.removeEventListener('lostpointercapture', onEnd);

            try {
                if (target.hasPointerCapture(pointerId)) target.releasePointerCapture(pointerId);
            } catch (err) {}
        };

        this._sidebarDrag = { pointerId, cleanup: onEnd };

        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onEnd);
        window.addEventListener('pointercancel', onEnd);
        window.addEventListener('blur', onEnd);
        if (target) target.addEventListener('lostpointercapture', onEnd);
    },

    resetSidebarWidth() {
        if (this._sidebarDrag) this._sidebarDrag.cleanup();
        this.sidebarWidth = 288;
        localStorage.setItem('sidebarWidth', '288');
    },

    setSidebarCollapsed(collapsed) {
        this.sidebarCollapsed = Boolean(collapsed);
        localStorage.setItem('sidebarCollapsed', String(this.sidebarCollapsed));
    },

    sidebarTabs() {
        return [...document.querySelectorAll('.sidebar-tab-list .sidebar-tab[data-tab]')]
            .map(b => b.dataset.tab);
    },

    // whether the sidebar shows a chat list (Chats, Check-ins, Meetings) rather than a
    // module panel such as Calendar: page load only moves the tab from a chat list
    showsChatList() {
        return Object.hasOwn(SIDEBAR_CHAT_TABS, this.sidebarTab);
    },

    // the chat-list panel a module-backed tab lists, if any
    chatPanelForTab(tab) {
        return SIDEBAR_CHAT_TABS[tab] || null;
    },

    setSidebarTab(tab) {
        if (this.sidebarTab !== tab) {
            this.sidebarTab = tab;
            localStorage.setItem('sidebarTab', tab);
        }

        if (this.sidebarCollapsed) this.setSidebarCollapsed(false);

        // fork: a built-in tab lists its panel's category
        const panel = SIDEBAR_CHAT_TABS[tab];
        const chat = Alpine.store('chat');
        if (panel !== undefined && chat && chat.panel !== panel) chat.showPanel(panel);
    },

    // whether a chat-list panel's tab is rendered: Check-ins and Meetings are module
    // tabs, absent while their module (or its WebUI extension) is off
    // fork: a scheduled run waits for the user's OK: an amber dot on the Check-ins tab,
    // or on Chats while Check-ins is a category there (the scheduler's tab is off)
    approvalDot(tab) {
        if (!Alpine.store('schedule')?.hasPendingApprovals?.()) return false;
        if (tab === 'scheduler/check-ins') return true;
        return tab === '' && !this.hasChatPanel('checkins');
    },

    hasChatPanel(panel) {
        const tab = CHAT_PANEL_TABS[panel];
        return tab !== undefined && this.sidebarTabs().includes(tab);
    },

    // fork: switching chats moves the sidebar to the chat's built-in tab (the chat
    // store calls this when its category changes), unless a module's tab is showing
    followChatPanel(panel) {
        const tab = CHAT_PANEL_TABS[panel];
        // a module may be off: never select or persist a tab that isn't rendered
        if (tab === undefined || this.sidebarTab === tab || !this.hasChatPanel(panel)) return;
        this.sidebarTab = tab;
        localStorage.setItem('sidebarTab', tab);
    },

    showSidebarPanel() {
        if (this.showSidebar) return;

        // fork: opening goes through openSidebar, so the phone's back gesture closes it
        this.openSidebar();
    },

    cycleSidebarTab(direction) {
        const tabs = this.sidebarTabs();
        if (tabs.length < 2) { this.notify('No sidebar tabs to cycle through'); return; }  // fork: notify (upstream: toast)

        this.showSidebarPanel();

        const idx = tabs.indexOf(this.sidebarTab);
        if (idx === -1) {
            this.setSidebarTab(direction < 0 ? tabs[tabs.length - 1] : tabs[0]);
            return;
        }

        this.setSidebarTab(tabs[(idx + direction + tabs.length) % tabs.length]);
    },

    async openSettings(section = null) {
        // Settings opened on one section (eg. 'api'), for a button that leads there
        this.settingsSection = section;
        await this.openModal('settings');
    },

    async openModal(name) {
        if (this.currentModal === 'settings') {
            // auto-save the settings when switching to a different modal
            await Alpine.store('settings').saveSettings();
        }

        const reopeningSettings = name === 'settings' && this.currentModal !== 'settings';
        this.currentModal = name;

        /*
         * post-open actions
         */

        if (reopeningSettings) {
            // the config may have changed since the page loaded (/config set, /module
            // enable, another tab); reload so the modal edits — and later saves — the
            // current values instead of a stale snapshot
            await Alpine.store('settings').load();
        }

        if (name === 'logs') {
            // scroll down to the bottom
            await Alpine.nextTick();

            const el = document.getElementById('log-container');
            if (el) el.scrollTop = el.scrollHeight;
        }
    },
    async closeModal() {
        this.currentModal = null;
    },

    // action: optional {label, run} for a button beside the message (fork: "Open" on a
    // scheduled result)
    notify(message, timeout = 6000, action = null) {
        clearTimeout(this._noticeTimer);
        this.notice = message;
        this.noticeAction = action || null;
        this._noticeTimer = setTimeout(() => { this.notice = null; this.noticeAction = null; }, timeout);
    },

    dismissNotice() {
        clearTimeout(this._noticeTimer);
        this.notice = null;
        this.noticeAction = null;
    },

    async runNoticeAction() {
        const action = this.noticeAction;
        this.dismissNotice();
        await action?.run?.();
    },

    /*
     * Called from @scroll on the messages container.
     * Toggles shouldScroll based on whether the user is near the bottom.
     */
    onScroll(containerId = 'messages') {
        const el = document.getElementById(containerId);
        if (!el) return;

        const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
        const wasAtBottom = this.shouldScroll;

        if (distFromBottom < this.scrollThreshold) {
            this.shouldScroll = true;
        } else {
            this.shouldScroll = false;
        }
    },

    async scrollToBottom(containerId = 'messages') {
        if (!this.shouldScroll) return;

        const el = document.getElementById(containerId);
        if (!el) return;

        Alpine.nextTick(() => {
            el.scrollTop = el.scrollHeight;
        });
    },

    async forceScrollToBottom(containerId = 'messages') {
        const el = document.getElementById(containerId);
        if (!el) return;

        await Alpine.nextTick();
        el.scrollTop = el.scrollHeight;
        this.shouldScroll = true;
        this.pinToBottom(containerId);
    },

    /*
     * The first scroll after a chat is shown lands on estimated heights: an
     * assistant reply the browser hasn't laid out yet counts as 400px
     * (content-visibility, css/base/content_visibility.css), and images load
     * later. Once the real heights arrive the bottom moves further down while
     * scrollTop stays put, which leaves a freshly opened chat short of its end.
     * This keeps following the bottom for a moment, and stops as soon as the
     * user scrolls, touches or presses a key in the view, or the view is
     * pinned again.
     */
    pinToBottom(containerId = 'messages', duration = 1500) {
        const el = document.getElementById(containerId);
        if (!el) return;

        this._pinCancel?.();
        let active = true;
        const inputs = ['wheel', 'touchstart', 'pointerdown', 'keydown'];
        const stop = () => {
            if (!active) return;
            active = false;
            inputs.forEach(name => el.removeEventListener(name, stop, true));
            el.removeEventListener('load', follow, true);
            if (this._pinCancel === stop) this._pinCancel = null;
        };
        const follow = () => {
            if (!active || !this.shouldScroll) return;
            if (el.scrollHeight - el.scrollTop - el.clientHeight > 1) {
                el.scrollTop = el.scrollHeight;
            }
        };
        this._pinCancel = stop;
        inputs.forEach(name => el.addEventListener(name, stop, { capture: true, passive: true }));
        // image loads don't bubble, but they can be caught on the way down
        el.addEventListener('load', follow, true);

        const until = performance.now() + duration;
        const step = () => {
            if (!active) return;
            follow();
            if (performance.now() < until) {
                requestAnimationFrame(step);
            } else {
                stop();
            }
        };
        requestAnimationFrame(step);
    },

    /*
     * Used by the scroll-to-bottom button. Setting scrollTop alone doesn't
     * stop an in-flight flick, so the view would drift back up after the
     * jump. Two kinds of momentum need stopping:
     *  - browser-driven flings (touch, iOS/macOS): overflow is turned off for
     *    a few frames, long enough for the compositor to see it and drop it
     *  - OS-driven inertia (Windows precision touchpads), which arrives as a
     *    stream of synthetic wheel events: those are swallowed until the
     *    stream pauses, so a fresh, deliberate scroll still works
     */
    jumpToBottom(containerId = 'messages') {
        const el = document.getElementById(containerId);
        if (!el) return;

        const toBottom = () => {
            el.scrollTop = el.scrollHeight;
            this.shouldScroll = true;
        };

        el.style.overflowY = 'hidden';
        toBottom();

        let idleTimer = null;
        const release = () => {
            el.removeEventListener('wheel', swallow, { capture: true });
        };
        const swallow = (event) => {
            event.preventDefault();
            clearTimeout(idleTimer);
            idleTimer = setTimeout(release, 150);
        };
        el.addEventListener('wheel', swallow, { capture: true, passive: false });
        idleTimer = setTimeout(release, 150);

        setTimeout(() => {
            el.style.overflowY = '';
            // content may have grown (streaming) while overflow was off
            toBottom();
        }, 100);
    },

    async scrollToTurn(turnIndex) {
        if (turnIndex === null || turnIndex === undefined) return;

        Alpine.nextTick(() => {
            const el = document.querySelector(`[data-turn-index="${turnIndex}"]`);
            if (!el) return;

            const container = document.getElementById('messages');
            if (!container) return;

            // Calculate scroll position to center the element
            const containerRect = container.getBoundingClientRect();
            const elementRect = el.getBoundingClientRect();
            const offset = elementRect.top - containerRect.top - (containerRect.height / 2) + (elementRect.height / 2);
            container.scrollTop += offset;

            this.scrollToTurnIndex = null;
        });
    }
}
