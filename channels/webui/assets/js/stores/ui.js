UI_STORE = {
    scrollThreshold: 50,
    errors: [],
    currentModal: null,
    // short non-blocking message (e.g. "couldn't delete: not connected"), see notify()
    notice: null,
    _noticeTimer: null,
    // 'connected' | 'disconnected' - drives the status row and More-button tint
    connectionState: 'disconnected',

    // filled once at startup from the user's memories (no model call)
    greetingName: '',
    _greetingLoaded: false,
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
    showCategories: true,
    showChatList: true,
    // number of mobile navigation states pushed onto history (0, 1 or 2)
    _navDepth: 0,

    expandReasoning: true,

    // true only for a blank chat that is ready for its first message.
    // drives the centered welcome layout; streaming, meetings, loading and
    // chats whose id has not arrived yet keep the normal bottom-composer layout.
    get isNewChat() {
        const chat = Alpine.store('chat');
        const runs = Alpine.store('runs');
        const meets = Alpine.store('meets');
        if (chat.selectedChat == null) { return false; }
        return chat.turnHistory?.length === 0 &&
            !chat.chatLoading &&
            !runs.isBusy(chat.selectedChat) &&
            !meets.active;
    },

    // "Good evening, TJ." - headline carries only the time and name.
    get welcomeTitle() {
        const now = new Date();
        const hour = now.getHours();
        const time = hour < 12 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening';
        const name = (this.greetingName || '').trim();
        return name ? `${time}, ${name}.` : `${time}.`;
    },

    // the rotating phrase moves to the subtitle, keeping the headline short.
    // keyed to the chat and UTC calendar day so it stays stable across re-renders
    get welcomeSubtitle() {
        const now = new Date();
        const day = Math.floor(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate()) / 86400000);
        const chatId = String(Alpine.store('chat')?.selectedChat ?? '');
        let hash = 0;
        for (let i = 0; i < chatId.length; i++) {
            hash = (hash * 31 + chatId.charCodeAt(i)) >>> 0;
        }
        return this.welcomePhrases[(day + hash) % this.welcomePhrases.length];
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

        // restore any open mobile navigation from history after a reload
        const navDepth = Number(history.state?.uiNavDepth) || 0;
        this._navDepth = this.isMobile ? navDepth : 0;
        this.showSidebar = this.isMobile ? navDepth > 0 : true;
        this.showCategories = this.isMobile ? history.state?.uiNav === 'categories' : true;
        this.showChatList = !this.showCategories;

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
            document.addEventListener(type, () => { this._lastGestureAt = Date.now(); },
                { capture: true, passive: true });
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
                this._keyboardCloseTimer = setTimeout(() => this._setComposerKeyboard(false), 320);
            }, 0);
        });
        window.addEventListener('popstate', (event) => {
            if (!this.isMobile) return;
            const depth = Number(event.state?.uiNavDepth) || 0;
            this._navDepth = depth;
            this.showSidebar = depth > 0;
            this.showCategories = event.state?.uiNav === 'categories';
            this.showChatList = depth > 0 && !this.showCategories;
        });

        this.expandReasoning = localStorage.getItem("expandReasoning") !== 'false';
    },

    _updateViewportHeight() {
        // a browser that ignores overlays-content may shrink innerHeight when
        // the keyboard opens; keep the resting height so the page never reflows
        this._layoutHeight = Math.max(this._layoutHeight, window.innerHeight);
        const layoutHeight = this._layoutHeight;
        document.documentElement.style.setProperty('--visual-viewport-height', `${layoutHeight}px`);

        // with overlays-content the layout stays put while the keyboard covers
        // part of it; lift the composer just enough to stay above that overlay
        let lift = 0;
        const input = document.getElementById('user-input');
        if (this.isMobile && this._composerKeyboardOpen && input) {
            const viewport = window.visualViewport;
            const visibleBottom = (viewport?.offsetTop || 0) +
                (viewport?.height || layoutHeight);
            const rootStyle = getComputedStyle(document.documentElement);
            const currentLift = parseFloat(rootStyle.getPropertyValue('--composer-lift')) || 0;
            const untransformedBottom = input.getBoundingClientRect().bottom - currentLift;
            lift = Math.min(0, Math.round(visibleBottom - untransformedBottom));
        }
        document.documentElement.style.setProperty('--composer-lift', `${lift}px`);

        if (!this.isMobile && this._composerKeyboardOpen) {
            this._setComposerKeyboard(false);
        }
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
        this.showChatList = true;
        this.showCategories = false;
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
    async toggleCategories() {
        this.showCategories = !this.showCategories;
    },
    async toggleChatList() {
        this.showChatList = !this.showChatList;
    },

    async toggleMobileSidebarView() {
        // toggles between the chat list and the categories list
        if (this.showChatList) {
            this._navDepth = 2;
            history.pushState({ uiNav: 'categories', uiNavDepth: 2 }, '');
            this.showChatList = false;
            this.showCategories = true;
        } else {
            await this.backFromCategories();
        }
    },

    async backFromCategories() {
        if (this._navDepth > 1) {
            history.back();  // popstate restores the chat-list view
            return;
        }
        this.showCategories = false;
        this.showChatList = true;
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

    notify(message, timeout = 6000) {
        clearTimeout(this._noticeTimer);
        this.notice = message;
        this._noticeTimer = setTimeout(() => { this.notice = null; }, timeout);
    },

    dismissNotice() {
        clearTimeout(this._noticeTimer);
        this.notice = null;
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

        Alpine.nextTick(() => {
            el.scrollTop = el.scrollHeight;
            this.shouldScroll = true;
        });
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
