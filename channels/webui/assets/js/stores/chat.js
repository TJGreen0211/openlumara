// the last few chats as the server sent them, most recently shown last, so
// switching back to one shows it instantly while the fresh copy loads.
// kept outside the store so Alpine doesn't make it reactive
const CHAT_CACHE = new Map();
const CHAT_CACHE_SIZE = 8;

// a long chat renders only its newest turns at first; older ones render in
// batches when scrolled up to (each turn's markdown + highlighting is costly)
const INITIAL_RENDERED_TURNS = 30;
const OLDER_TURNS_BATCH = 20;
// the server also sends only that many newest turns; older ones are fetched a page
// at a time when scrolled up to (see _loadOlderTurns and _page_turns in webui.py)
const TAIL_QUERY = `tail=${INITIAL_RENDERED_TURNS}`;
// collapsed date headings in the sidebar; a personal view preference, like the
// sidebar tab and width, so it lives in this browser rather than the user's data
const COLLAPSED_CHAT_GROUPS_KEY = 'collapsedChatGroups';

function loadCollapsedChatGroups() {
    try {
        const saved = JSON.parse(localStorage.getItem(COLLAPSED_CHAT_GROUPS_KEY) || '{}');
        return saved && typeof saved === 'object' && !Array.isArray(saved) ? saved : {};
    } catch (e) {
        return {};
    }
}

function oldestTurnIndex(turns) {
    // message index the oldest turn shown starts at (command bubbles have string keys)
    const turn = (turns || []).find(t => typeof t.first_message_index === 'number');
    return turn ? turn.first_message_index : null;
}

function holdScrollPosition(el) {
    /*
     * call before older turns are added above the view; the returned function puts
     * the view back once they are rendered. it keeps the turn at the top of the view
     * where it was, rather than the distance from the bottom, so a reply growing
     * below doesn't move it. it sets the position outright, so it does nothing when
     * the browser's own scroll anchoring has already kept the turn in place (and an
     * in-flight fling isn't cut short)
     */
    const viewTop = () => el.getBoundingClientRect().top;
    const fromBottom = el.scrollHeight - el.scrollTop;
    const top = viewTop();
    let anchor = null;
    for (const turnEl of el.querySelectorAll('.turn')) {
        const rect = turnEl.getBoundingClientRect();
        if (rect.height > 0 && rect.bottom > top) {
            anchor = { el: turnEl, offset: rect.top - top };
            break;
        }
    }
    return () => {
        // the user may have jumped to the bottom while these were rendering;
        // restoring the old position would throw them back up
        if (Alpine.store('ui').shouldScroll) {
            el.scrollTop = el.scrollHeight;
            return;
        }
        if (anchor && anchor.el.isConnected && anchor.el.getBoundingClientRect().height > 0) {
            const shift = anchor.el.getBoundingClientRect().top - viewTop() - anchor.offset;
            if (Math.abs(shift) >= 1) { el.scrollTop += shift; }
        } else {
            el.scrollTop = el.scrollHeight - fromBottom;
        }
    };
}

// per-chat view state. switching chats only changes selectedChat; everything
// below stays with its own chat so a background run cannot clobber the view.
// it must be reactive: Alpine only tracks dependencies read through a proxy,
// so direct writes to a plain Map never repaint the chat/token bar/composer.
// store scripts load before Alpine's deferred script runs, so reactivity has
// to be promoted later from alpine:init (see activateReactivity below)
let CHAT_STATE = {};
let stateReactive = false;
const makeReactive = (value) => (stateReactive && typeof Alpine !== 'undefined' && Alpine.reactive)
    ? Alpine.reactive(value)
    : value;

function activateChatStateReactivity() {
    if (stateReactive || typeof Alpine === 'undefined' || !Alpine.reactive) { return; }
    stateReactive = true;
    for (const id of Object.keys(CHAT_STATE)) {
        CHAT_STATE[id] = Alpine.reactive(CHAT_STATE[id]);
    }
    CHAT_STATE = Alpine.reactive(CHAT_STATE);
}
const COMMAND_TURNS = new Map();

// where each chat was scrolled to when the user left it, so switching back to
// a cached chat lands where they were instead of at the previous chat's offset
const SCROLL_POSITIONS = new Map();

// built-in categories and the chats each one takes; their names (any capitalisation)
// can't be used for the user's own. channels/webui/channel.py category_allowed() enforces the
// same rules. names match core/scheduler.py CHECKINS_CATEGORY, core/chat.py MEETINGS_CATEGORY
const BUILT_IN_CATEGORIES = {
    'general': () => true,
    'Check-ins': m => !!(m?.scheduled_job || m?.checkins_welcome),
    'Meetings': m => !!m?.meeting_room,
};

// the sidebar panels that each show one built-in category; every other category is
// shown in the Chats panel, picked from its category menu. a panel only counts while
// its module's tab is rendered (_panelShown): with the scheduler or meetings module
// (or its WebUI extension) off, its category is listed in the Chats panel instead, so
// scheduled results and old meetings stay reachable
const SIDEBAR_PANEL_CATEGORIES = {
    checkins: 'Check-ins',
    meetings: 'Meetings',
};

function chatState(chatId) {
    if (!CHAT_STATE[chatId]) {
        CHAT_STATE[chatId] = makeReactive({
            chat: {},
            turnHistory: [],
            renderStart: 0,
            // turns older than turnHistory[0] that the server hasn't sent yet
            turnOffset: 0,
            loadingOlder: false,
            editingMessageIndex: null,
            editContent: '',
            editAttached: [],
            userInput: '',
            lastUserInput: '',
            currentTokenUsage: 0,
            reloadSeq: 0
        });
    }
    return CHAT_STATE[chatId];
}

// fork: no chat row being dragged. id: the dragged chat; over/after: the pinned row it
// would drop before or after; pinning: it isn't pinned yet
const NO_DRAG = { id: null, over: null, after: false, pinning: false };

CHAT_STORE = {
    activateReactivity() { activateChatStateReactivity(); },

    /*
     * alpine.js store for chat state
     */

    visibleChats: [],
    // fork: the selected category's pinned chats, in their order. the server sends them
    // apart from the pages (exclude_pinned), so one on a later page is still at the top
    pinnedChats: [],
    // the pinned row being dragged, and the row it would drop before or after
    pinnedDrag: { ...NO_DRAG },
    chatOffset: 0,
    chatLimit: 10,
    hasMoreChats: true,
    collapsedChatGroups: loadCollapsedChatGroups(),

    categories: [],
    chat: {},
    selectedChat: null,
    // the category whose chats the sidebar lists; Check-ins and Meetings have
    // their own panels, any other category shows in the Chats panel
    _selectedCategory: 'general',
    // the category the Chats panel last showed, to go back to from another panel
    chatsCategory: 'general',

    categoryCounts: {},
    // category -> chats in it with a scheduled result the user hasn't opened yet
    unreadCounts: {},

    // "moved to X · undo" toast shown after any chat category move
    moveToast: null,
    _moveToastTimer: null,

    get selectedCategory() { return this._selectedCategory; },
    set selectedCategory(value) { this._setCategory(value); },

    _setCategory(value, { followTab = true } = {}) {
        this._selectedCategory = value;
        if (!this.isPanelCategory(value)) { this.chatsCategory = value; }
        // the sidebar's tab follows (ui.followChatPanel), except on page load while
        // the user's saved tab is a module panel such as Calendar
        if (followTab) { Alpine.store('ui')?.followChatPanel?.(this.panel); }
    },

    // which sidebar panel lists the selected category: 'chats', 'checkins' or 'meetings'
    get panel() {
        for (const [panel, category] of Object.entries(SIDEBAR_PANEL_CATEGORIES)) {
            if (this.selectedCategory === category && this._panelShown(panel)) { return panel; }
        }
        return 'chats';
    },

    // whether a reserved category's panel exists: its module tab is rendered
    _panelShown(panel) {
        const ui = Alpine.store('ui');
        return typeof ui?.hasChatPanel !== 'function' || ui.hasChatPanel(panel);
    },

    isPanelCategory(category) {
        return Object.entries(SIDEBAR_PANEL_CATEGORIES)
            .some(([panel, name]) => name === category && this._panelShown(panel));
    },

    // the categories the Chats panel's menu offers (General and the user's own)
    get chatCategories() {
        const own = this.categories.filter(c => !this.isPanelCategory(c));
        return own.includes('general') ? own : ['general', ...own];
    },

    // a scheduled result the user hasn't opened yet, anywhere in a panel
    panelUnread(panel) {
        const counts = this.unreadCounts || {};
        if (panel !== 'chats') { return counts[SIDEBAR_PANEL_CATEGORIES[panel]] || 0; }
        return this.chatCategories.reduce((sum, c) => sum + (counts[c] || 0), 0);
    },

    async showPanel(panel) {
        // a sidebar tab (ui.setSidebarTab): lists that panel's chats. the open chat stays open
        if (panel === 'chats') {
            const back = this.chatCategories.includes(this.chatsCategory) ? this.chatsCategory : 'general';
            await this.selectCategory(back);
        } else {
            await this.selectCategory(SIDEBAR_PANEL_CATEGORIES[panel]);
        }
    },

    // a new chat goes in the Chats panel's category: Check-ins and Meetings only
    // take their own kind of chat (listed in Chats while their module is off), so
    // a plain chat falls back to General. a method so stale callers can't cache it
    newChatCategory() {
        const takesPlainChats = c => !BUILT_IN_CATEGORIES[c] || BUILT_IN_CATEGORIES[c]({});
        if (takesPlainChats(this.selectedCategory)) { return this.selectedCategory; }
        return takesPlainChats(this.chatsCategory) ? this.chatsCategory : 'general';
    },

    // visible-view aliases: the data itself lives in CHAT_STATE[selectedChat]
    get chat() { return chatState(this.selectedChat).chat; },
    set chat(value) { chatState(this.selectedChat).chat = value; },
    get turnHistory() { return chatState(this.selectedChat).turnHistory; },
    set turnHistory(value) { chatState(this.selectedChat).turnHistory = value; },
    get renderStart() { return chatState(this.selectedChat).renderStart; },
    set renderStart(value) { chatState(this.selectedChat).renderStart = value; },
    get turnOffset() { return chatState(this.selectedChat).turnOffset; },
    get editingMessageIndex() { return chatState(this.selectedChat).editingMessageIndex; },
    set editingMessageIndex(value) { chatState(this.selectedChat).editingMessageIndex = value; },
    get editContent() { return chatState(this.selectedChat).editContent; },
    set editContent(value) { chatState(this.selectedChat).editContent = value; },
    get editAttached() { return chatState(this.selectedChat).editAttached; },
    set editAttached(value) { chatState(this.selectedChat).editAttached = value; },
    get user_input() { return chatState(this.selectedChat).userInput; },
    set user_input(value) { chatState(this.selectedChat).userInput = value; },
    get last_user_input() { return chatState(this.selectedChat).lastUserInput; },
    set last_user_input(value) { chatState(this.selectedChat).lastUserInput = value; },
    get currentTokenUsage() { return chatState(this.selectedChat).currentTokenUsage; },
    set currentTokenUsage(value) { chatState(this.selectedChat).currentTokenUsage = value; },
    get _reloadSeq() { return chatState(this.selectedChat).reloadSeq; },
    set _reloadSeq(value) { chatState(this.selectedChat).reloadSeq = value; },

    _historyPaging: false,
    // a switch to a chat that isn't cached yet: shows the loading skeleton
    chatLoading: false,
    _switching: false,
    _loadSeq: 0,
    _chatsSeq: 0,
    // the sidebar and its scroll loader must never request the same page twice:
    // overlapping requests append the same chats and the list visibly repeats
    _chatsLoading: false,
    _loadingMoreChats: false,
    _sendAckTimers: {},

    async load() {
        // called by Alpine.init: the chat is what the user is waiting for, so
        // ask for it first. The sidebar is fetched once after _showChat has
        // settled the active category (the old flow often listed twice).
        let result = null;
        try {
            result = await simpleApiFetch(`/api/chat/current?${TAIL_QUERY}`);
        } catch (e) {
            // the sidebar must still load: without it the user sees no chats at all
            console.error('failed to load the current chat:', e);
        }

        if (result) {
            // a page load is not a switch: a saved module tab (Calendar, Email...) stays
            const followTab = Alpine.store('ui')?.showsChatList?.() ?? true;
            this._showChat(result, { followTab });
        }
        await this.reloadChats();

        // ensure the chat exists in the visible sidebar list before scrolling
        // (only possible when it belongs to the currently selected category)
        if (result && result.category === this.selectedCategory) {
            await this.ensureChatVisible(this.selectedChat);
        }
    },

    /* ----------------------
     * chat manipulation
     * ----------------------- */
    async loadChat(chatId) {
        if (!chatId || this.selectedChat === chatId) { return; }

        this._rememberScroll();

        // switching views never touches a run: the backend keeps generating in
        // the chat we leave behind and its badge/stop control follow the run id
        const seq = ++this._loadSeq;
        this._switching = true;

        const cached = CHAT_CACHE.get(chatId);
        if (cached) {
            this.selectedCategory = cached.category;
            this._showChat(cached);
        } else {
            // the sidebar entry has the title and category, so the header is right immediately
            const listed = this.listedChat(chatId);
            this.selectedChat = chatId;
            this.chat = listed ? { ...listed } : { id: chatId };
            if (listed) {
                this.selectedCategory = listed.category;
                this.currentTokenUsage = listed.token_usage;
            }
            this.turnHistory = [];
            this.renderStart = 0;
            this.chatLoading = true;
        }

        let result = null;
        try {
            result = await simpleApiFetch(`/api/chat/load/${encodeURIComponent(chatId)}?${this._historyQuery(chatId)}`, {
                headers: { 'X-Client-Id': CLIENT_ID }
            });
        } catch (e) {
            console.error('failed to load chat:', e);
        }

        if (seq !== this._loadSeq) { return; }
        this.chatLoading = false;
        this._switching = false;

        if (!result) { return; }
        this.selectedCategory = result.category;
        const view = result.id === this.selectedChat;
        this._showChat(result, { view });
        // the cached copy shown first may have been missing the newest turns
        if (view && cached && Alpine.store('ui').shouldScroll) { Alpine.store('ui').forceScrollToBottom(); }
    },

    async followSwitch(chatId) {
        /*
         * the backend already switched chats (another tab, a meeting
         * transcript...): show its current chat without asking it to switch.
         * going through loadChat here re-requested the switch, which
         * broadcast it again, so a few rapid clicks bounced every tab
         * between those chats forever
         */
        if (!chatId || this.selectedChat === chatId) { return; }
        // this tab's own switch is in flight and will land after this event
        if (this._switching) { return; }

        const seq = ++this._loadSeq;
        const result = await simpleApiFetch(`/api/chat/current?${TAIL_QUERY}`);
        if (!result || seq !== this._loadSeq) { return; }

        const moved = result.category !== this.selectedCategory;
        // a chat made in another tab or on another device isn't in this list yet
        const listed = !!this.listedChat(result.id);
        this.selectedCategory = result.category;
        this._showChat(result);
        // the list only holds the old category's chats: without this it reads "no chats"
        if (moved || !listed) {
            await this.reloadChats();
            window.dispatchEvent(new CustomEvent('chats-changed', { detail: { id: result.id } }));
        }
    },

    _supersedeLoads() {
        // the backend just switched chats on its own (new chat): a switch or
        // reload still in flight is stale and must not land
        this._loadSeq++;
        chatState(this.selectedChat).reloadSeq++;
        this._switching = false;
        this.chatLoading = false;
    },

    _historyQuery(chatId) {
        // a chat already on hand is reread from the oldest turn it shows, so the older
        // pages scrolled up to don't drop out; otherwise just its newest turns
        const state = chatState(chatId);
        const oldest = state.chat?.id === chatId ? oldestTurnIndex(state.turnHistory) : null;
        return oldest === null ? TAIL_QUERY : `from=${oldest}`;
    },

    _showChat(result, { view = true, follow = true, followTab = true } = {}) {
        /*
         * puts a chat payload from the server on screen. reloading the chat
         * that's already showing keeps every turn that didn't change as the
         * same object, so Alpine leaves its DOM (and rendered markdown) alone
         * and only new or edited turns render
         */
        const chatId = result.id;
        if (!chatId) { return; }
        const state = chatState(chatId);
        const sameChat = state.chat?.id === chatId && state.turnHistory.length > 0;
        // a cached chat coming back into view (its DOM still holds the old chat's offset)
        const returning = view && sameChat && this.selectedChat !== chatId;
        if (view && this.selectedChat !== chatId) { this._rememberScroll(); }
        let turns = [...(this._withoutActiveStream(chatId, result.turn_history) || [])];

        // command/push turns are appended immediately and must survive a later
        // history reload; their key never collides with a numeric message index
        // drop a local command/push bubble once the server history contains it
        const extras = (COMMAND_TURNS.get(chatId) || []).filter((turn) => {
            const text = turn.messages?.[0]?.content;
            return !turns.some(serverTurn => (serverTurn.messages || []).some(msg => msg.content === text));
        });
        const known = new Set(turns.map(t => t.first_message_index));
        turns = turns.concat(extras.filter(t => !known.has(t.first_message_index)));

        state.chat = result;
        state.currentTokenUsage = result.token_usage;
        state.turnOffset = result.turn_offset || 0;

        if (sameChat) {
            state.turnHistory = this._mergeTurns(turns, chatId);
            // a deleted turn can shrink the history below the rendered window
            state.renderStart = Math.min(state.renderStart, Math.max(0, turns.length - INITIAL_RENDERED_TURNS));
        } else {
            state.turnHistory = turns;
            state.renderStart = Math.max(0, turns.length - INITIAL_RENDERED_TURNS);
            if (view) { this._startHistoryPaging(); }
        }

        Alpine.store('artifact').restoreFromHistory(chatId, state.turnHistory, { partial: state.turnOffset > 0 });

        if (view) {
            this.selectedChat = chatId;
            // an explicit switch follows the chat's category, so a check-in or
            // meeting chat selects its module-backed sidebar tab; a background
            // reload (reloadChat's default) leaves the user's current panel alone
            if (follow) { this._setCategory(result.category, { followTab }); }
        }
        if (returning) { this._restoreScroll(chatId); }

        CHAT_CACHE.delete(result.id);
        CHAT_CACHE.set(result.id, result);
        if (CHAT_CACHE.size > CHAT_CACHE_SIZE) {
            CHAT_CACHE.delete(CHAT_CACHE.keys().next().value);
        }
    },

    _rememberScroll() {
        const chatId = this.selectedChat;
        const el = document.getElementById('messages');
        if (!chatId || !el || el.clientHeight === 0) { return; }
        // remember the turn at the top of the view and how far into it we were, not just a
        // pixel offset: turns off screen are skipped by the browser (content-visibility) and
        // measure at an estimated height, so the same scrollTop lands elsewhere next time
        const viewTop = el.getBoundingClientRect().top;
        let anchor = null;
        for (const turnEl of el.querySelectorAll('.turn[data-turn-key]')) {
            const rect = turnEl.getBoundingClientRect();
            if (rect.height > 0 && rect.bottom > viewTop) {
                anchor = { key: turnEl.dataset.turnKey, offset: viewTop - rect.top };
                break;
            }
        }
        SCROLL_POSITIONS.set(chatId, {
            top: el.scrollTop,
            anchor,
            atBottom: Alpine.store('ui').shouldScroll,
        });
    },

    async _restoreScroll(chatId) {
        const ui = Alpine.store('ui');
        const saved = SCROLL_POSITIONS.get(chatId);
        // let the swapped-in turns render before measuring/scrolling
        await Alpine.nextTick();
        await new Promise(resolve => requestAnimationFrame(resolve));
        if (this.selectedChat !== chatId) { return; }
        const el = document.getElementById('messages');
        if (!el) { return; }
        if (!saved || saved.atBottom) {
            el.scrollTop = el.scrollHeight;
            ui.shouldScroll = true;
            // the swapped-in turns are new DOM, measured at estimated heights at first
            ui.pinToBottom();
        } else {
            const turnEl = saved.anchor
                ? el.querySelector(`.turn[data-turn-key="${CSS.escape(saved.anchor.key)}"]`)
                : null;
            if (turnEl && turnEl.getBoundingClientRect().height > 0) {
                el.scrollTop += turnEl.getBoundingClientRect().top - el.getBoundingClientRect().top
                    + saved.anchor.offset;
            } else {
                el.scrollTop = saved.top;
            }
            ui.onScroll();
        }
    },

    _mergeTurns(incoming, chatId = this.selectedChat) {
        // turns are identified by their first message index; a delete or edit
        // shifts or changes them, which the content comparison catches
        const current = new Map();
        for (const turn of Alpine.raw(chatState(chatId).turnHistory)) {
            if (turn.first_message_index != null) {
                current.set(turn.first_message_index, turn);
            }
        }

        return incoming.map((turn) => {
            const existing = current.get(turn.first_message_index);
            return existing && JSON.stringify(existing) === JSON.stringify(turn) ? existing : turn;
        });
    },

    async _startHistoryPaging() {
        // paging stays off until the new chat is scrolled to the bottom: right
        // after it renders, the loader at the top is briefly in view
        const chatId = this.selectedChat;
        const seq = chatState(chatId).reloadSeq;
        this._historyPaging = false;

        const ui = Alpine.store('ui');
        await ui.forceScrollToBottom();
        await Alpine.nextTick();
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        if (seq !== chatState(chatId).reloadSeq || chatId !== this.selectedChat) { return; }

        this._historyPaging = true;

        // a chat whose newest turns don't fill the screen never scrolls, so
        // the loader would never come into view: fill the screen up front
        // (a hidden container measures 0 tall and would render everything)
        const el = document.getElementById('messages');
        while (el && el.clientHeight > 0 && (this.renderStart > 0 || this.turnOffset > 0)
               && el.scrollHeight <= el.clientHeight) {
            const before = this.turnHistory.length + this.renderStart;
            await this.renderOlderTurns();
            // a failed fetch changes nothing: stop instead of spinning
            if (this.turnHistory.length + this.renderStart === before && this.renderStart === 0) { break; }
            if (chatId !== this.selectedChat) { break; }
        }
    },

    async renderOlderTurns() {
        // called when the loader above the oldest rendered turn scrolls into view
        if (!this._historyPaging) { return; }
        if (this.renderStart <= 0) {
            // everything on hand is rendered: fetch the next page up from the server
            if (this.turnOffset > 0) { await this._loadOlderTurns(); }
            return;
        }

        const el = document.getElementById('messages');
        if (!el) { return; }

        // keep the turns the user is looking at in place while older ones appear above them
        const restore = holdScrollPosition(el);
        this.renderStart = Math.max(0, this.renderStart - OLDER_TURNS_BATCH);
        await Alpine.nextTick();
        restore();
    },

    async _loadOlderTurns() {
        const chatId = this.selectedChat;
        const state = chatState(chatId);
        const before = oldestTurnIndex(state.turnHistory);
        if (state.loadingOlder || before === null) { return; }
        state.loadingOlder = true;
        try {
            const result = await simpleApiFetch(
                `/api/chat/${encodeURIComponent(chatId)}/turns?before=${before}&limit=${OLDER_TURNS_BATCH}`);
            // a reload or delete meanwhile may have changed what the page starts with
            if (!result || !Array.isArray(result.turns) || oldestTurnIndex(state.turnHistory) !== before) { return; }

            const el = chatId === this.selectedChat ? document.getElementById('messages') : null;
            // keep the turns the user is looking at in place while older ones appear above them
            const restore = el ? holdScrollPosition(el) : null;
            state.turnHistory = [...result.turns, ...state.turnHistory];
            state.turnOffset = result.turn_offset || 0;
            Alpine.store('artifact').restoreFromHistory(chatId, result.turns, { partial: true });
            if (!restore) { return; }
            await Alpine.nextTick();
            restore();
        } catch (e) {
            console.warn('failed to load older turns:', e);
        } finally {
            state.loadingOlder = false;
        }
    },

    chatGroups(query = '') {
        // the sidebar's chats in the selected category that match the search, under date
        // headings (chatListGroup). the server sends them most recently updated first, so
        // a new heading starts wherever the group changes
        const needle = (query || '').toLowerCase();
        const matches = chat => chat.category === this.selectedCategory
            && (chat.title || '').toLowerCase().includes(needle);
        const groups = [];
        // fork: pinned chats come first, in their own order, and aren't repeated below
        const pinned = this.pinnedChats.filter(matches);
        if (pinned.length) {
            groups.push({ id: 'pinned', key: 'pinned', label: 'Pinned', pinned: true, chats: pinned });
        }
        const pinnedIds = new Set(this.pinnedChats.map(c => c.id));
        for (const chat of this.visibleChats) {
            if (!matches(chat) || pinnedIds.has(chat.id) || this.isPinned(chat)) continue;
            const { key, label } = chatListGroup(chat.updated);
            const last = groups[groups.length - 1];
            if (last && last.key === key) {
                last.chats.push(chat);
            } else {
                // id stays unique even if a group shows up twice (a list not yet resorted);
                // counted without the Pinned group, so pinning doesn't rebuild every section
                const n = groups.length - (pinned.length ? 1 : 0);
                groups.push({ id: `${key}#${n}`, key, label, chats: [chat] });
            }
        }
        return groups;
    },

    isChatGroupCollapsed(key, query = '') {
        // searches always show their matches, even inside a collapsed section
        return !query && !!this.collapsedChatGroups[key];
    },

    // a collapsed section still shows the open chat and chats with an unread result,
    // so neither is hidden from the list (the open chat's row is also scrolled to)
    chatShownInGroup(group, chat, query = '') {
        return !this.isChatGroupCollapsed(group.key, query)
            || chat.id === this.selectedChat || !!chat.metadata?.unread;
    },

    groupShowsChats(group, query = '') {
        return group.chats.some(chat => this.chatShownInGroup(group, chat, query));
    },

    toggleChatGroup(key) {
        const collapsed = !this.isChatGroupCollapsed(key);
        this.collapsedChatGroups = { ...this.collapsedChatGroups, [key]: collapsed };
        try {
            localStorage.setItem(COLLAPSED_CHAT_GROUPS_KEY, JSON.stringify(this.collapsedChatGroups));
        } catch (e) {
            // a full or blocked localStorage only loses the preference, not the toggle
        }
        return collapsed;
    },

    async reloadChats() {
        // fetch before swapping, so the list never blanks out (which also made
        // every sidebar item rebuild), and keep as many chats as were showing
        // so a sidebar scrolled down doesn't jump back to the top
        const seq = ++this._chatsSeq;
        this._chatsLoading = true;
        const limit = Math.max(this.chatLimit, this.chatOffset);
        try {
            let result;
            try {
                result = await this._fetchChatsSummary(0, limit);
            } catch (err) {
                // an older backend (or a rollback with newer cached assets)
                // has no summary endpoint: keep the UI usable with the
                // original list and metadata routes
                console.warn('chat summary unavailable; using legacy sidebar requests', err);
                result = null;
            }
            if (!result || seq !== this._chatsSeq) {
                if (seq !== this._chatsSeq) { return; }
                result = await this._fetchChatsPage(0, limit);
                await this.reloadCategories();
                if (seq !== this._chatsSeq) { return; }
            }

            this.visibleChats = result.messages;
            // an older backend (or the legacy fallback) sends no pinned list: nothing pinned
            this.pinnedChats = result.pinned || [];
            this.chatOffset = result.messages.length;
            this.hasMoreChats = result.has_more;
            // the summary carries the metadata that used to be three separate
            // requests, so the sidebar never waits for a second round trip
            this.categories = result.categories || this.categories;
            this.categoryCounts = result.category_counts || this.categoryCounts;
            this.unreadCounts = result.unread_counts || this.unreadCounts;
        } finally {
            // an older reload must not clear the flag for a newer one
            if (seq === this._chatsSeq) { this._chatsLoading = false; }
        }

        // ensure there are always more chats loaded than what fits in the current viewport
        await this.ensureMoreChats();
    },

    async ensureChatVisible(chatId) {
        // keep loading more chats until the target chat appears. a reload or page
        // already in flight makes loadMoreChats return at once: wait on a real timer
        // for it to land, since awaiting only microtasks never lets its reply in and
        // froze the page. stop when a page brings nothing new, or after a while
        const shown = () => !!this.listedChat(chatId);
        const deadline = Date.now() + 15000;
        while (!shown() && this.hasMoreChats && Date.now() < deadline) {
            if (this._chatsLoading || this._loadingMoreChats) {
                await new Promise(resolve => setTimeout(resolve, 50));
                continue;
            }
            const before = this.chatOffset;
            await this._fetchChats();
            if (this.chatOffset === before && !this._chatsLoading) { break; }
        }
    },

    async loadMoreChats() {
        if (!this.hasMoreChats || this._chatsLoading || this._loadingMoreChats) { return; }
        await this._fetchChats();
    },

    async ensureMoreChats(el) {
        /* 
         * makes sure there are always more chats loaded
         * than what the viewport can show,
         * so that x-intersect always works (because it needs to be out of view first)
         */
        const intersect_el = document.getElementById("chat-scroll-loader");
        if (!intersect_el) { return; }

        const rect = intersect_el.getBoundingClientRect();

        if (rect.top < window.innerHeight && rect.bottom > 0) {
            await this.loadMoreChats();
        }
    },

    async _fetchChats() {
        const seq = this._chatsSeq;
        const offset = this.chatOffset;
        this._loadingMoreChats = true;
        let landed = false;
        try {
            const result = await this._fetchChatsPage(offset, this.chatLimit);
            // a reload replaced the list meanwhile; this page would duplicate or misplace chats
            if (!result || seq !== this._chatsSeq || offset !== this.chatOffset) { return; }

            // the server orders by last update, so a chat touched since the last page
            // can come back again at the next offset: never list it twice
            const known = new Set(this.visibleChats.map(c => c.id));
            this.visibleChats.push(...result.messages.filter(c => !known.has(c.id)));
            this.chatOffset += result.messages.length;
            this.hasMoreChats = result.has_more;
            landed = result.messages.length > 0;
        } finally {
            this._loadingMoreChats = false;
        }
        // the scroll loader only fires when it comes into view: if it is still in view
        // (a short list, or a page this request had to drop), ask for the next page here
        if (landed || this._chatsSeq !== seq) { await this.ensureMoreChats(); }
    },

    async _fetchChatsPage(offset, limit) {
        const catParam = this.selectedCategory ? `&category=${encodeURIComponent(this.selectedCategory)}` : '';
        return await simpleApiFetch(`/api/chats?offset=${offset}&limit=${limit}${catParam}&exclude_pinned=1`);
    },

    async _fetchChatsSummary(offset, limit) {
        const catParam = this.selectedCategory ? `&category=${encodeURIComponent(this.selectedCategory)}` : '';
        return await simpleApiFetch(
            `/api/chats/summary?offset=${offset}&limit=${limit}${catParam}&exclude_pinned=1`);
    },

    // fork: the sidebar's entry for a chat, whether it's pinned or under a date heading
    listedChat(chatId) {
        return this.pinnedChats.find(c => c.id === chatId)
            || this.visibleChats.find(c => c.id === chatId);
    },

    isPinned(chat) {
        return chat?.pinned !== undefined && chat?.pinned !== null;
    },

    // the ids of the selected category's pinned chats, in the order they're shown
    _pinnedIds() {
        return this.pinnedChats.filter(c => c.category === this.selectedCategory).map(c => c.id);
    },

    // `order` (the category's pinned ids, this chat among them) pins it at that place
    // instead of the end: a chat dropped into the Pinned section
    async setPinned(chatId, pinned, order = null) {
        if (!chatId) return false;
        // show it at once; the reload below puts in the server's copy
        if (pinned) {
            const chat = this.listedChat(chatId) || (this.chat.id === chatId ? this.chat : null);
            if (chat && !this.isPinned(chat)) {
                const last = this.pinnedChats.reduce((n, c) => Math.max(n, c.pinned ?? -1), -1);
                this.pinnedChats = [...this.pinnedChats, { ...chat, pinned: last + 1 }];
                if (order) { this._orderPinned(order); }
            }
        } else {
            const chat = this.pinnedChats.find(c => c.id === chatId);
            this.pinnedChats = this.pinnedChats.filter(c => c.id !== chatId);
            // the pages leave pinned chats out: list it under its date heading now,
            // or it's gone from the sidebar until the reload lands
            if (chat && !this.visibleChats.some(c => c.id === chatId)) {
                const unpinned = { ...chat };
                delete unpinned.pinned;
                const at = this.visibleChats.findIndex(c => (c.updated || '') < (chat.updated || ''));
                this.visibleChats.splice(at === -1 ? this.visibleChats.length : at, 0, unpinned);
            }
        }
        let ok = true;
        try {
            await simpleApiPost(`/api/chat/pin/${encodeURIComponent(chatId)}`, { pinned });
            if (pinned && order) { await simpleApiPost('/api/chats/pinned/order', { ids: order }); }
        } catch (err) {
            console.warn('chat pin not changed:', err);
            ok = false;
        }
        await this._reloadAfterPin();
        return ok;
    },

    // a failed reload leaves the list as it is shown; it never rejects the click handler
    async _reloadAfterPin() {
        try {
            await this.reloadChats();
        } catch (err) {
            console.warn('chat list not reloaded:', err);
        }
    },

    // dragging needs a mouse or pen: on touch a long press would start a native drag
    // (pinning uses the pin button and Move up/down there)
    canDragChats() {
        return !!window.matchMedia?.('(hover: hover) and (pointer: fine)')?.matches;
    },

    canMovePinned(chatId, delta) {
        const ids = this._pinnedIds();
        const at = ids.indexOf(chatId);
        return at !== -1 && at + delta >= 0 && at + delta < ids.length;
    },

    // the row menu's Move up / Move down
    async movePinned(chatId, delta) {
        if (!this.canMovePinned(chatId, delta)) return false;
        const ids = this._pinnedIds();
        const at = ids.indexOf(chatId);
        [ids[at], ids[at + delta]] = [ids[at + delta], ids[at]];
        return await this.reorderPinned(ids);
    },

    // puts the listed pinned chats in this order in the sidebar, before the server has
    // it, so a moved row doesn't jump back while the request runs
    _orderPinned(ids) {
        const rank = new Map(ids.map((id, i) => [id, i]));
        const shown = this.pinnedChats.filter(c => rank.has(c.id))
            .sort((a, b) => rank.get(a.id) - rank.get(b.id))
            .map((c, i) => ({ ...c, pinned: i }));
        this.pinnedChats = [...shown, ...this.pinnedChats.filter(c => !rank.has(c.id))];
    },

    async reorderPinned(ids) {
        this._orderPinned(ids);
        let ok = true;
        try {
            await simpleApiPost('/api/chats/pinned/order', { ids });
        } catch (err) {
            console.warn('pinned order not saved:', err);
            ok = false;
        }
        await this._reloadAfterPin();
        return ok;
    },

    // drag and drop (desktop; touch uses the pin button and Move up/down): a pinned row
    // is dragged into order, and any other row dropped on a pinned one is pinned there
    startChatDrag(event, chat) {
        this.pinnedDrag = { ...NO_DRAG, id: chat.id, pinning: !this.isPinned(chat) };
        if (event?.dataTransfer) {
            event.dataTransfer.effectAllowed = 'move';
            // Firefox starts no drag without data
            event.dataTransfer.setData('text/plain', chat.id);
        }
    },

    pinnedDragOver(event, chatId) {
        const dragged = this.pinnedDrag.id;
        if (!dragged || !this._pinnedIds().includes(chatId)) return;
        event.preventDefault();
        if (event.dataTransfer) { event.dataTransfer.dropEffect = 'move'; }
        if (dragged === chatId) {
            this.pinnedDrag = { ...this.pinnedDrag, over: null, after: false };
            return;
        }
        const rect = event.currentTarget?.getBoundingClientRect?.();
        const after = rect ? event.clientY > rect.top + rect.height / 2 : false;
        if (this.pinnedDrag.over !== chatId || this.pinnedDrag.after !== after) {
            this.pinnedDrag = { ...this.pinnedDrag, over: chatId, after };
        }
    },

    async dropPinned(event) {
        event?.preventDefault?.();
        const { id, over, after, pinning } = this.pinnedDrag;
        this.endPinnedDrag();
        if (!id || !over || id === over) return false;
        const current = this._pinnedIds();
        const ids = current.filter(i => i !== id);
        const at = ids.indexOf(over);
        if (at === -1) return false;
        ids.splice(after ? at + 1 : at, 0, id);
        if (pinning) { return await this.setPinned(id, true, ids); }
        if (ids.join() === current.join()) return false;
        return await this.reorderPinned(ids);
    },

    endPinnedDrag() {
        this.pinnedDrag = { ...NO_DRAG };
    },

    // fork: a double click (or the shortcut pressed twice) makes one chat: a call while
    // another is in flight waits for that one instead of posting a second new chat
    async newChat() {
        if (this._newChatInFlight) { return this._newChatInFlight; }
        this._newChatInFlight = this._newChat().finally(() => { this._newChatInFlight = null; });
        return this._newChatInFlight;
    },

    async _newChat() {
        // the page may have been open since morning: refresh the greeting clock,
        // and the name in case memory changed since page load
        Alpine.store('ui')._refreshClock?.();
        Alpine.store('ui').loadGreetingName(true);
        // the open chat is already a blank one in this category: reuse it
        // instead of piling up empty "New chat" entries
        const category = this.newChatCategory();
        if (
            this.selectedChat &&
            this.turnHistory.length === 0 &&
            this.chat.category === category &&
            !this.chat.metadata?.meeting_room
        ) {
            // the list may be on another panel: show the chat's
            if (this.selectedCategory !== category) { await this.selectCategory(category); }
            document.getElementById('user-input')?.focus();
            return;
        }

        await simpleApiPost('/api/chat/new', { category });

        this._supersedeLoads();
        const result = await simpleApiFetch(`/api/chat/current?${TAIL_QUERY}`);
        if (!result) { return; }

        this.selectedCategory = result.category;
        this._showChat(result);

        // the chat itself was just fetched, so only the sidebar needs a refresh
        await this.reloadChats();
    },

    // returns the new chat's id: callers that must keep writing to this chat (a
    // meeting) use it, never the chat on screen, which the user may change meanwhile
    async newCategory(categoryName, metadata = null) {
        const newId = await simpleApiPost('/api/chat/new', { category: categoryName, metadata });

        this._supersedeLoads();
        const result = await simpleApiFetch(`/api/chat/current?${TAIL_QUERY}`);
        if (result) {
            this.selectedCategory = result.category;
            this._showChat(result);
            await this.reloadChats();
        }
        return newId;
    },

    async renameChat(chat_id, newTitle) {
        await simpleApiPost(`/api/chat/rename/${chat_id}`, {title: newTitle, chat_id});
        if (chat_id === this.selectedChat) {
            // keep the titlebar in sync with the sidebar
            this.chat.title = newTitle;
        }
        await this.reloadChats();
    },

    async deleteChat(chat_id) {
        if (!confirm("Are you sure you want to delete this chat?")) { return }

        await simpleApiPost(`/api/chat/delete/${chat_id}`);
        this.forgetChat(chat_id);

        // deleting the open chat makes the backend switch to another one;
        // follow it, or the view keeps showing the deleted chat while new
        // messages go to the backend's new current chat
        if (chat_id === this.selectedChat) {
            // the backend moved to another chat after the delete; only this
            // explicit view change may ask what the current chat is
            await this.reloadCurrent();
            this.currentTokenUsage = this.chat.token_usage;
        }

        await this.reloadChats();
        // fork: it may have been the Check-ins welcome chat
        await Alpine.store('schedule')?.chatDeleted?.(chat_id);
    },

    // a deleted chat (here, in another tab or on another device): never show it again
    // from the cache or come back to its old scroll position
    forgetChat(chatId) {
        if (!chatId) { return; }
        CHAT_CACHE.delete(chatId);
        SCROLL_POSITIONS.delete(chatId);
        COMMAND_TURNS.delete(chatId);
    },

    async moveChatToCategory(chatId, targetCategory) {
        if (chatId === null || targetCategory === null) return false;

        try {
            await simpleApiPost(`/api/chat/category/${chatId}`, { category: targetCategory });
        } catch (err) {
            // refused, eg. undoing the move of a plain chat that had been put in
            // Meetings before only meeting rooms could go there
            console.warn('chat not moved:', err);
            return false;
        }

        if (this.selectedChat === chatId) {
            this.selectedCategory = targetCategory;
            this.chat.category = targetCategory;
        }

        await this.reloadChats();
        // that was the last chat in the category being viewed (eg. the last meeting
        // moved out of Meetings): the category is gone, so follow the chat
        if (!this.categories.includes(this.selectedCategory)) {
            await this.selectCategory(targetCategory);
        }
        return true;
    },

    // entry point for the chat row's move menu
    async requestMove(chatId, targetCategory, fromCategory = null) {
        if (!chatId || !targetCategory) return false;

        const listed = this.listedChat(chatId);
        const source = fromCategory ?? listed?.category ?? (this.selectedChat === chatId ? this.chat.category : null);
        if (!source || source === targetCategory) return false;

        if (!await this.moveChatToCategory(chatId, targetCategory)) return false;
        this.showMoveToast(chatId, source, targetCategory);
        return true;
    },

    showMoveToast(chatId, fromCategory, toCategory) {
        clearTimeout(this._moveToastTimer);
        this.moveToast = { chatId, fromCategory, toCategory };
        this._moveToastTimer = setTimeout(() => { this.moveToast = null; }, 5000);
    },

    async undoMove() {
        const toast = this.moveToast;
        if (!toast) return;
        clearTimeout(this._moveToastTimer);
        this.moveToast = null;
        await this.moveChatToCategory(toast.chatId, toast.fromCategory);
    },

    categoryLabel(category) {
        return category === 'general' ? 'General' : category;
    },

    isBuiltIn(category) {
        return Object.hasOwn(BUILT_IN_CATEGORIES, category);
    },

    // a meeting can leave Meetings and come back, as long as it's still a meeting
    // room; a plain chat is never offered Meetings or Check-ins
    canMoveTo(chat, category) {
        if (!chat || category === chat.category) return false;
        const fits = BUILT_IN_CATEGORIES[category];
        return !this.isBuiltIn(category) || fits(chat.metadata);
    },

    // the move menu: a built-in category is offered to its own kind of chat even
    // while it's empty and gone from the sidebar, so the last meeting moved out of
    // Meetings can still go back. the chat's current category is listed (disabled)
    moveTargets(chat) {
        const own = this.categories.filter(c => !this.isBuiltIn(c));
        return [...Object.keys(BUILT_IN_CATEGORIES), ...own]
            .filter(c => c === chat.category || this.canMoveTo(chat, c));
    },

    isReservedName(name) {
        const wanted = (name || '').trim().toLowerCase();
        return Object.keys(BUILT_IN_CATEGORIES).some(c => c.toLowerCase() === wanted);
    },

    // beforeShow runs right before the fetched chat goes on screen (same tick), so a
    // caller can retire a live stream bubble exactly when its saved turn replaces it.
    // returns true if this reload was the one that landed
    // reloads come from the websocket (reconnect, push, sync, errors, finished runs):
    // by default they never move the sidebar; a caller that switches chats passes follow
    async reloadChat(chatId = this.selectedChat, { beforeShow = null, follow = false } = {}) {
        if (!chatId) {
            console.log("tried to reload a chat, but no chat id was given!");
            return false;
        }

        // overlapping reloads (a reconnect, a sync and a stream_complete can all
        // fire one) may resolve out of order on a slow network; only the most
        // recently started one for THIS chat may write
        const state = chatState(chatId);
        const seq = ++state.reloadSeq;

        // read-only by id: never moves the backend's current pointer, so a run
        // in this chat (or another one) keeps writing to the right history
        const result = await simpleApiFetch(`/api/chat/${encodeURIComponent(chatId)}?${this._historyQuery(chatId)}`);
        if (!result || seq !== state.reloadSeq || result.id !== chatId) { return false; }

        if (beforeShow) { beforeShow(); }
        // only a reload of the visible chat may change the visible category
        this._showChat(result, { view: chatId === this.selectedChat, follow });
        return true;
    },

    async reloadCurrent() {
        const result = await simpleApiFetch(`/api/chat/current?${TAIL_QUERY}`);
        if (!result) { return null; }
        this._supersedeLoads();
        this._showChat(result);
        return result;
    },

    _withoutActiveStream(chatId, turns) {
        // while a resumed stream is running, the backend history already holds
        // its intermediate (tool call) messages, which the live stream bubble shows
        if (!Array.isArray(turns)) { return turns; }
        const runs = Alpine.store('runs');
        const cutoffs = runs.activeRunIds(chatId)
            .map(id => runs.get(id, chatId)?.cutoffIndex)
            .filter(index => typeof index === 'number');
        if (!cutoffs.length) { return turns; }
        const cutoff = Math.min(...cutoffs);
        return turns.filter(t => t.first_message_index == null
            || typeof t.first_message_index !== 'number'
            || t.first_message_index <= cutoff);
    },

    turnsForChat(chatId) {
        return chatState(chatId).turnHistory;
    },

    setTokenUsage(chatId, usage) {
        if (!chatId) { return; }
        chatState(chatId).currentTokenUsage = Number(usage) || 0;
    },

    addCommandTurn(chatId, data) {
        if (!chatId) { return; }
        const key = `cmd:${data.run_id || newRunId()}`;
        const turn = {
            role: 'assistant',
            first_message_index: key,
            last_message_index: key,
            messages: [{
                role: 'assistant',
                content: String(data.reply ?? ''),
                is_cmd: !!data.is_cmd,
                command: data.command || ''
            }]
        };
        const extras = COMMAND_TURNS.get(chatId) || [];
        if (!extras.some(t => t.first_message_index === key)) {
            extras.push(turn);
            COMMAND_TURNS.set(chatId, extras);
        }
        const state = chatState(chatId);
        if (!state.turnHistory.some(t => t.first_message_index === key)) {
            state.turnHistory = [...state.turnHistory, turn];
        }
    },

    addPushTurn(chatId, content) {
        if (!chatId) { return; }
        const key = `push:${newRunId()}`;
        const message = typeof content === 'string' ? { role: 'assistant', content } : content;
        const turn = { role: 'assistant', first_message_index: key, last_message_index: key, messages: [message] };
        const extras = COMMAND_TURNS.get(chatId) || [];
        extras.push(turn);
        COMMAND_TURNS.set(chatId, extras);
        chatState(chatId).turnHistory = [...chatState(chatId).turnHistory, turn];
    },

    // temporary commands are not saved to history; drop their local bubble
    // once the reply has been on screen briefly
    expireCommandTurn(chatId, runId) {
        if (!chatId || !runId) { return; }
        const key = `cmd:${runId}`;
        COMMAND_TURNS.set(chatId, (COMMAND_TURNS.get(chatId) || [])
            .filter(turn => turn.first_message_index !== key));
        const state = chatState(chatId);
        if (state.turnHistory.some(turn => turn.first_message_index === key)) {
            state.turnHistory = state.turnHistory.filter(turn => turn.first_message_index !== key);
        }
    },

    restoreRunInput(run) {
        // a message the server never took: give its text and attachments back
        // to its own chat's composer. idempotent, so overlapping failure paths
        // (error event, ack timeout, reconnect reconcile) can't duplicate it
        if (!run?.chat_id || run._inputRestored) { return; }
        run._inputRestored = true;
        if (run.user_input) {
            const state = chatState(run.chat_id);
            state.userInput = state.userInput
                ? `${run.user_input}\n\n${state.userInput}`
                : run.user_input;
        }
        if (run.attachments?.length) {
            Alpine.store('upload').restoreFiles(run.chat_id, run.attachments);
        }
    },

    async reloadCategories() {
        const [categories, counts, unread] = await Promise.all([
            simpleApiFetch('/api/chats/categories'),
            simpleApiFetch('/api/chats/category_counts'),
            simpleApiFetch('/api/chats/unread_counts'),
        ]);
        this.categories = categories;
        this.categoryCounts = counts || {};
        this.unreadCounts = unread || {};
    },

    async selectCategory(category) {
        this.selectedCategory = category;
        await this.reloadChats();
    },

    async clearInput() {
        // store the last user input for use in things like placeholder message bubbles
        this.last_user_input = this.user_input;
        this.user_input = '';
    },

    usePrompt(text) {
        // used by the new-chat suggestion cards: prefill the composer and put
        // the caret at the end so the user can add their own details
        this.user_input = text;
        const input = document.getElementById('user-input');
        if (!input) { return; }
        input.style.height = '48px';
        input.focus();
        input.setSelectionRange(text.length, text.length);
    },

    focusComposer(input) {
        // kept in the store so x-effect stays a single Alpine expression
        if (Alpine.store('meets')?.attendeesOpen) {
            return;
        }
        Alpine.nextTick(() => input?.focus());
    },


    async send(text) {
        const chatId = this.selectedChat;
        const content = String(text ?? '');
        if (!chatId) { return; }

        // /stop is a transport message now: cancel the active run for THIS chat
        // without adding a chat message or queuing a new run
        if (/^\/stop(?:\s|$)/i.test(content.trim())) {
            await this.stopGeneration();
            await this.clearInput();
            return;
        }

        const runs = Alpine.store('runs');
        const runId = newRunId();
        const run = runs.beginSend({ run_id: runId, chat_id: chatId, content });
        if (!run) { return; }

        // stop any reply being read aloud; a message dictated with the mic (and not edited
        // since) puts the chat in talk mode, where replies are read out (voice_output auto).
        // still inside the send gesture, which also unlocks audio playback for later
        Alpine.store("speech").noteSend(Alpine.store("voice").isDictated(content), chatId, runId);

        // still inside the send click/keypress, so the browser allows the prompt.
        // not awaited: the message shouldn't wait on the user answering it
        Alpine.store('notifications').maybeRequestPermission();

        await this.clearInput();

        // handle any files the user may have attached
        const uploadStore = Alpine.store("upload");
        // this chat's attachments, captured now: the user may switch chats while they're read
        const attached = [...uploadStore.filesFor(chatId)];
        // kept on the run so a send the server rejects can give them back
        run.attachments = attached;

        let files = null;

        if (attached.length > 0) {
            try {
                files = await Promise.all(
                    attached.map(async (file) => ({
                        name: file.name,
                        data: await uploadStore.readFileAsBase64(file)
                    }))
                );
            } catch (err) {
                // a file couldn't be read: nothing was sent, so give the text and files back
                runs.cancel(runId, chatId, 'send_failed');
                this.restoreRunInput(run);
                runs.ack(runId, chatId);
                Alpine.store('ui').notify(`Couldn't attach a file: ${err?.message || err}`);
                return;
            }
        }

        AudioManager.play("send_message");

        /*
         * send the message to the backend - websockets will take it from here
         * the backend will now emit user_message_added to confirm the user message was received by the backend,
         * which the frontend (services/websockets.js) receives and then triggers reloadChat() on this chat store
         * so that the new user message shows up
         */
        const success = await simpleSocketSend({
            type: "user_message",
            content,
            files,
            chat_id: chatId,
            run_id: runId,
            client_id: CLIENT_ID,
            sid: SESSION_ID,
            // every attachment is saved into the chat's files (artifacts panel, Files
            // tab); image/video ones also into the site open in the panel, so the AI
            // can use them in the html
            site: files ? Alpine.store('artifact').attachTarget : null
        });

        if (!success) {
            // the websocket is gone; the payload would have been dropped
            // silently. put the message back so it isn't lost.
            runs.cancel(runId, chatId, 'send_failed');
            runs.ack(runId, chatId);
            const state = chatState(chatId);
            state.userInput = state.userInput ? `${content}\n\n${state.userInput}` : content;
            return;
        }

        // the backend confirms receipt with user_message_added. if that never
        // arrives the socket was half-dead (TCP gone but readyState still
        // OPEN), so restore the message and force a reconnect instead of
        // silently eating it.
        this._sendAckTimers[runId] = setTimeout(() => this._checkSendAck(content, runId, chatId), 10000);

        // only the files that went out: anything attached while they were read stays
        const remaining = uploadStore.filesFor(chatId).filter(f => !attached.includes(f));
        uploadStore.clear(chatId);
        uploadStore.restoreFiles(chatId, remaining);
    },

    async _sendStop(chatId, runId = null) {
        if (!chatId) { return false; }
        const target = runId
            ? { run_id: runId }
            : Alpine.store('runs').stopTarget(chatId);
        if (!target) { return false; }
        return await simpleSocketSend({ type: 'stop', run_id: target.run_id, chat_id: chatId });
    },

    stopGeneration(runId = null) {
        return this._sendStop(this.selectedChat, runId);
    },

    stopGenerationOnChat(chatId) {
        return this._sendStop(chatId);
    },

    _checkSendAck(text, runId, chatId) {
        delete this._sendAckTimers[runId];

        const run = Alpine.store('runs').get(runId, chatId);
        if (!run || run.acked || !['message_sending', 'queued', 'message_received'].includes(run.state)) {
            // the backend acknowledged, or the stream already resolved (a
            // reconnect that retired it unacked restored the input itself)
            return;
        }

        // no ack within the window: the send went into a dead socket.
        // restore the message (kept alongside any newer draft) and close the
        // socket so onclose reconnects.
        if (!run.user_input) { run.user_input = text; }
        this.restoreRunInput(run);
        Alpine.store('runs').cancel(runId, chatId, 'ack_timeout');
        // not socket.close(): on a dead socket that waits on a close handshake
        // that never comes, and nothing reconnects until it gives up
        forceWsReconnect();
    },

    _clearSendAck(runId = null, chatId = null) {
        // an event without a run id (an unscoped server error) must not disarm
        // every other chat's pending-send safety net
        if (!runId) { return; }
        clearTimeout(this._sendAckTimers[runId]);
        delete this._sendAckTimers[runId];
    },

    async transcribeVoice() {
        const voice = Alpine.store('voice');

        if (voice.recording) {
            // stops capture and commits the accumulated transcription into the input
            await voice.stopRecording();
        } else {
            // starts capture; live previews show in the caption strip, the input
            // field only receives the text once the session ends
            await voice.startRecording();
        }
    },

    /* ----------------------
     * message actions
     * ----------------------- */
    async copyMessage(turnIndex) {
      const turn = this.turnHistory[turnIndex];
      // a reply's answer (not a context summary after it), or the user's message
      const msg = turn?.role === 'assistant' ? turnReplyMessage(turn) : turn?.messages?.[turn.messages?.length - 1];
      if (!msg) return false;
      // return the promise so the caller's success checkmark only shows when
      // the clipboard write actually succeeded
      return navigator.clipboard.writeText(msg.content)
        .then(() => {
            return true;
        })
        .catch(err => {
            console.error('clipboard write failed:', err);
            return false;
        });
    },

    // message actions go over the socket; when it's down the payload would be
    // dropped silently, so say so instead of looking like nothing happened
    async _sendAction(payload, what) {
        const sent = await simpleSocketSend(payload);
        if (!sent) {
            Alpine.store('ui').notify(`Couldn't ${what}: not connected to the server. Try again in a moment.`);
            checkWsConnection();
        }
        return sent;
    },

    async deleteMessage(turnIndex) {
        const turn = this.turnHistory[turnIndex];
        if (!turn) return false;
        return this._sendAction({
            "type": "message_delete",
            "index": turn.first_message_index,
            "chat_id": this.selectedChat
        }, 'delete the message');
    },

    async regenerateMessage(turnIndex) {
        const turn = this.turnHistory[turnIndex];
        if (!turn) return false;
        return this._sendAction({
            "type": "message_regenerate",
            "index": turn.first_message_index,
            "chat_id": this.selectedChat
        }, 'regenerate the reply');
    },

    async clearChat() {
        const chatId = this.selectedChat;
        if (!chatId) return false;
        return this._sendAction({
            'type': 'user_message', 'content': '/clear', 'chat_id': chatId,
            'run_id': newRunId(), 'client_id': CLIENT_ID, 'sid': SESSION_ID
        }, 'clear the chat');
    },

    async startEdit(turnIndex) {
        const turn = this.turnHistory[turnIndex];
        const msg = turn?.messages?.[turn.messages?.length - 1]; // last message in the turn
        if (!msg) { return; }

        // older turns render as display:none wrappers until renderStart reaches
        // them, and x-autosize measures nothing while hidden: render the turn
        // first so the textarea mounts in a visible, measurable container
        if (turnIndex < this.renderStart) {
            this.renderStart = turnIndex;
            await Alpine.nextTick();
        }

        this.editingMessageIndex = msg.index;
        // multimodal messages store content as blocks; edit only the user's text block
        this.editContent = Array.isArray(msg.content)
            ? (msg.content.find((b, i) => b.type === 'text' && !msg._metadata?.filenames?.[i])?.text ?? '')
            : msg.content;
        // existing attachments (names only; new files carry raw File objects)
        this.editAttached = (msg._metadata?.filenames || []).filter(f => f).map(name => ({ name }));
        Alpine.store('ui').scrollToTurnIndex = turnIndex;
    },

    async cancelEdit() {
        this.editingMessageIndex = null;
        this.editContent = '';
        this.editAttached = [];
    },

    addEditFile(event) {
        for (const file of event.target.files) {
            if (!this.editAttached.some(e => e.name === file.name)) {
                this.editAttached.push({ name: file.name, file });
            }
        }
        event.target.value = "";
    },

    removeEditFile(name) {
        this.editAttached = this.editAttached.filter(e => e.name !== name);
    },

    async saveEdit(index) {
        // rebuild multimodal content: replace the user's text block, keep file blocks
        const msg = this.turnHistory.flatMap(t => t.messages || []).find(m => m.index === index);
        let content = this.editContent;
        let filenames = null;

        if (msg && Array.isArray(msg.content)) {
            const blocks = [];
            const names = [];
            let replacedText = false;
            msg.content.forEach((block, i) => {
                const fname = msg._metadata?.filenames?.[i];
                if (fname && !this.editAttached.some(e => e.name === fname)) { return; } // file removed
                if (block.type === 'text' && !fname && !replacedText) {
                    replacedText = true;
                    blocks.push({ ...block, text: this.editContent });
                } else {
                    blocks.push(block);
                }
                names.push(fname || '');
            });
            if (!replacedText && this.editContent) {
                blocks.unshift({ type: 'text', text: this.editContent });
                names.unshift('');
            }
            content = blocks;
            filenames = names;
        }

        // newly attached files (raw File objects) - converted to blocks by the backend
        const newFiles = this.editAttached.filter(e => e.file);
        let files = null;
        if (newFiles.length > 0) {
            const uploadStore = Alpine.store("upload");
            try {
                files = await Promise.all(newFiles.map(async (e) => ({
                    name: e.name,
                    data: await uploadStore.readFileAsBase64(e.file)
                })));
            } catch (err) {
                // keep the editor open so the user can drop the file and retry
                Alpine.store('ui').notify(`Couldn't attach a file: ${err?.message || err}`);
                return false;
            }
        }

        const sent = await this._sendAction({
            "type": "message_edit",
            "index": index,
            "content": content,
            "filenames": filenames,
            "files": files,
            "chat_id": this.selectedChat
        }, 'save the edit');
        if (!sent) {
            // keep the editor open with the user's text so they can retry
            return false;
        }

        this.editingMessageIndex = null;
        this.editContent = '';
        this.editAttached = [];

        // editing a user message re-runs the reply from it; the server handles
        // commands in order, so the regenerate sees the edited content.
        // assistant edits are just corrections and keep the history as-is
        if (msg?.role === 'user') {
            await this._sendAction({
                "type": "message_regenerate",
                "index": index,
                "chat_id": this.selectedChat
            }, 'regenerate the reply');
        }
        return true;
    },

    /* ----------------------
     * chat export
     * ----------------------- */
    async export() {
        try {
            // Get the export string from the backend
            // by id: the backend's "current" chat can belong to a run in another chat
            const exportStr = await simpleApiFetch(`/api/chat/export/${encodeURIComponent(this.selectedChat)}`);
            
            if (!exportStr) {
                throw new Error('Export returned empty data');
            }

            // Get chat title for filename
            const chatTitle = this.chat?.title || 'chat-export';
            const safeTitle = chatTitle.replace(/[\/\\:*?"<>|]/g, '_');
            const filename = `${safeTitle}.txt`;

            // Create blob and trigger download
            const blob = new Blob([exportStr], { type: 'text/plain' });
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
        } catch (err) {
            console.error('Export failed:', err);
            // Optional: show a toast/notification to the user
        }
    },

    /* ----------------------
     * global search
     * ----------------------- */
    async searchGlobal(query, searchInContent = true, category = null) {
        try {
            const result = await simpleApiPost('/api/chats/search', {
                query: query,
                search_in_content: searchInContent,
                category: category
            });
            
            const queryLower = (query || '').toLowerCase();

            // Priority sort:
            // 1. Chats whose title contains the query come first
            // 2. Within each group, sorted by updated descending (newest first)
            result.sort((a, b) => {
                const aMatches = (a.title || '').toLowerCase().includes(queryLower);
                const bMatches = (b.title || '').toLowerCase().includes(queryLower);

                // Primary: matching titles first
                if (aMatches && !bMatches) return -1;
                if (!aMatches && bMatches) return 1;

                // Secondary: both match or both don't → sort by date descending
                return (b.updated || '').localeCompare(a.updated || '');
            });

            return result;
        } catch (err) {
            console.error('Global search failed:', err);
            return [];
        }
    },

    async loadChatFromSearch(chatId) {
        await this.loadChat(chatId);
        Alpine.store('ui').closeModal();
        if (Alpine.store('ui').isMobile) {
            await Alpine.store('ui').closeSidebar();
        }
    },

    /* ----------------------
     * chat-specific getters
     * ----------------------- */
    get promptprogress() {
        // does the math for the prompt processing indicator over in components/promptprocess.html
        // the math was ported straight over from the old webUI because, well, it works, and it's clean code
        const run = Alpine.store('runs').activeForChat(this.selectedChat);
        const progressData = run?.processing || {};

        const cache = progressData.cache || 0;
        const processed = progressData.processed - cache;
        const total = progressData.total - cache;
        const percent = total > 0 ? Math.round((processed / total) * 100) : 0;
        const elapsed = progressData.time_ms / 1000;
        const remaining = (total - processed) > 0 ? (elapsed / processed) * (total - processed) : 0;

        return {
            cache,
            processed,
            total,
            percent,
            percent_str: `${percent}%`,
            elapsed: elapsed.toFixed(1),
            remaining,
            remaining_str: `(ETA: ${Math.ceil(remaining)}s)`
        };
    }
}
