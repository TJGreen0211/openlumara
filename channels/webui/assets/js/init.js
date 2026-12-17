marked.setOptions({
    breaks: true,
    gfm: true
});

// a code block without a language tag gets auto-detected, which tries every
// registered language in turn. limit that guess to the common ones; blocks
// tagged with any other bundled language still highlight normally
hljs.configure({
    languages: ['python', 'javascript', 'typescript', 'bash', 'json', 'xml', 'css', 'sql', 'yaml', 'cpp']
});

// fork: Alpine.store(name, store) already runs store.init() when it registers the
// store, and this file then calls (and awaits) several of them again in the order
// it needs. running twice added listeners and timers twice and raced two Check-ins
// welcome requests. after this, init() runs once; later calls get the same promise
function initOnce(store) {
    if (!store || typeof store.init !== 'function' || store.init.__once) { return store; }
    const init = store.init;
    let started = null;
    // an async wrapper still runs init's synchronous start right away, as before
    store.init = function () {
        if (!started) { started = (async () => init.call(this))(); }
        return started;
    };
    store.init.__once = true;
    return store;
}

/*
 * initializes Alpine and registers all the necessary stuff
 */
document.addEventListener('alpine:init', async () => {
    [
        SYSTEM_STORE, UI_STORE, SETTINGS_STORE, CHAT_STORE, RUNS_STORE, THEME_STORE,
        AUDIO_STORE, UPLOAD_STORE, VOICE_STORE, SPEECH_STORE, ARTIFACT_STORE, MAIL_STORE,
        SCHEDULE_STORE, COMMANDS_STORE, UPDATE_STORE, NOTIFY_STORE,
        typeof USERS_STORE !== 'undefined' ? USERS_STORE : null,
    ].forEach(initOnce);

    // these are all defined in js/stores/
    Alpine.store("system", SYSTEM_STORE);
    Alpine.store("ui", UI_STORE);
    Alpine.store("settings", SETTINGS_STORE);
    // store scripts load before Alpine: promote per-chat state now that the
    // reactive primitive exists, otherwise x-for never sees history updates
    CHAT_STORE.activateReactivity?.();
    Alpine.store("chat", CHAT_STORE);
    Alpine.store('runs', RUNS_STORE);
    Alpine.store('theme', THEME_STORE);
    Alpine.store('audio', AUDIO_STORE);
    Alpine.store('upload', UPLOAD_STORE);
    Alpine.store('voice', VOICE_STORE);
    Alpine.store('speech', SPEECH_STORE);
    Alpine.store('artifact', ARTIFACT_STORE);
    Alpine.store('mail', MAIL_STORE);
    Alpine.store('schedule', SCHEDULE_STORE);
    Alpine.store('commands', COMMANDS_STORE);
    Alpine.store('update', UPDATE_STORE);
    Alpine.store('update').init();
    if (typeof USERS_STORE !== 'undefined') {
        Alpine.store('users', USERS_STORE);
    }

    // start the browser notification system
    Alpine.store('notifications', NOTIFY_STORE);
    await Alpine.store('notifications').init();

    // defined in directives/
    Alpine.directive('auto-scroll', autoScroll);
    Alpine.directive('copy-code', copyCode);

    // chat copies should be plain text (js/services/plain_copy.js)
    registerPlainCopy();

    // restore the per-chat preview map *before* the websocket connects, so an
    // in-flight stream can't persist a new entry that init() would then
    // overwrite with the stale saved map
    Alpine.store('artifact').init();

    // check if we're on a phone (the layout needs this before anything else)
    await Alpine.store('ui').init();

    // the chat is what the user is waiting for, so it's requested first and
    // nothing waits on anything else: these used to run one after another,
    // about a dozen round trips before the chat was even asked for
    await Promise.allSettled([
        // fetch current chat
        Alpine.store('chat').load(),
        connectWebSocket(),
        // report the user's timezone (per-user) so the AI reflects it, not the server's
        reportDetectedTimezone(),
        // fetch any relevant system data (logs, max context, and the public
        // voice flags the chat UI needs before Settings has been opened)
        Alpine.store('system').loadData(),
        // pull the user's name from memory once for the new-chat greeting
        Alpine.store('ui').loadGreetingName(),
        // initialize users store (sets isAdmin flag)
        Alpine.store('users')?.init(),
        // scheduled jobs (for the strip on a repeating job's chat), and the
        // Check-ins welcome chat for anyone who should have one
        Alpine.store('schedule').init(),
    ]);

    // register the service worker
    if ('serviceWorker' in navigator) {
        // updateViaCache: 'none' forces the browser to refetch /sw.js from the
        // network on every update check, so a stale cached service worker can
        // never keep serving stale precached CSS/JS after a deploy
        navigator.serviceWorker.register('/sw.js', { updateViaCache: 'none' });
        // fork: a notification the service worker showed (Web Push) was clicked while
        // this tab was open: it focused this tab, and the chat opens here
        navigator.serviceWorker.addEventListener('message', (event) => {
            if (event.data?.type === 'notification-click') {
                Alpine.store('notifications').openChatFromNotification(event.data.chat_id);
            }
        });
    }
    // fork: or it opened this page for one of the user's chats (/?open_chat=<id>)
    const openChat = new URLSearchParams(window.location.search).get('open_chat');
    if (openChat) {
        history.replaceState(null, '', window.location.pathname);
        await Alpine.store('notifications').openChatFromNotification(openChat);
    }

    // do the initial scroll to bottom
    requestAnimationFrame(() => {
        Alpine.store('ui').forceScrollToBottom();
    });

    await registerKeyboardShortcuts();

    // auto-close sidebar on resizing to below desktop size (mobile size)
    // window.addEventListener('resize', () => {
    //     if (window.innerWidth < 768 && Alpine.store('ui').sidebarOpen) {
    //         Alpine.store('ui').sidebarOpen = false;
    //     }
    //     else if (window.innerWidth > 768 && !Alpine.store('ui').sidebarOpen) {
    //         Alpine.store('ui').sidebarOpen = true;
    //     }
    // });
});
