# Upstream parity

This fork tracks upstream OpenLumara (`Rose22/openlumara`, branch `main`) and is moving
back toward it. Read this before porting a feature, restructuring a file, or building
something upstream already has.

## The rule

**Copy upstream, don't reimplement.** When upstream has a feature, a structure or a
convention, bring its code over (file layout, names, CSS classes, store fields, function
names) and change only what this fork deliberately does differently (see "Keep ours"
below). Two different implementations of the same thing make every later sync a
hand-merge; the same files at the same paths turn it into an ordinary diff.

- Fetch upstream: `git remote add rose22 https://github.com/Rose22/openlumara.git` (once),
  then `git fetch rose22`.
- When you copy a file (or most of one), add a row to the ledger at the bottom: the
  path, the upstream commit it came from, and what this fork changed. Later,
  `git diff <that commit> rose22/main -- <path>` shows exactly what upstream changed
  since, so it can be brought over again.
- Keep this fork's changes to a copied file small and easy to find, so the next copy
  only has to redo them.
- Ideas from *other products* are a different matter: those are mapped onto
  OpenLumara's own UI and naming, never copied as they are.

## Where things stand

The last common commit is `5fbdc5dd` (2026-09-12). At the time of writing, upstream had
681 commits since then and this fork 108. A plain merge is not workable (more than 100
conflicts, plus upstream's restructure), so parity is reached step by step, foundations
first.

## Roadmap

Do these in order: each one is what the next builds on.

1. **Module and channel folder layout** (done). Upstream keeps every module in
   `modules/<name>/module.py` and every channel in `channels/<name>/channel.py`, and
   loads only folders. `core/modules.py` is upstream's file (see the ledger), and every
   module and channel was moved with `git mv`, so history and later diffs follow them.
   `user_modules/` and `user_channels/` need the same layout: a single `.py` file there
   is no longer loaded.
   Behaviour change that came with upstream's loader: disabling a module (or a disabled
   one at startup) uninstalls its pip packages *and* the packages they pulled in, unless
   an enabled module or `requirements.txt` still needs them. Package names with extras
   (`matrix-nio[e2e]`) are now understood, so those get uninstalled too; before, they
   were silently skipped. Run with `--disable_auto_installer` to turn installs off.
2. **The `@core.module.tool` decorator** (done). Only methods marked `@core.module.tool`
   are AI tools (`tool_loader.register_module` checks `_is_tool`); a module with public
   methods and no marked ones logs a warning. `bypass_timeout=True` skips the tool
   timeout (`core/toolcalls.py`). Every method that was a tool before was marked (116,
   checked by comparing the old and new rules on the loaded classes), including the
   fork's own tools that upstream doesn't have (`calendar_add_reminder`, `lists_index`,
   `memory_remember`/`update`/`forget`/`list`, `scheduler_list_jobs`/`pause_job`/
   `resume_job`, `characters_set_user_persona`, `coder_open_preview`/`media_*`, and all of
   `mail`, `config`, `host_shell`, `shell`). Modules in `user_modules/` need
   the decorator too.
3. **The WebUI extension system** (done). A module ships WebUI pieces from
   `<module>/webui/`: `templates/sidebars/*.html` (+ same-named `.svg`) become module sidebar tabs,
   `templates/modals/*.html` are included in the modal area, a template at the same path
   as a core template fills that template's `extension_slot(...)` regions through macros,
   `assets/css|js` are added to the page and served from `/ext-assets/<module>/`, and
   private methods marked `@webui.route("path")` (`channels/webui/api.py`) answer at
   `/api/ext/<module>/<path>`. `ui_extensions.py` and `api.py` are upstream's files; the
   two routes are upstream's `server.py` code, placed in `channel.py` until the WebUI
   backend is split. Fork changes (marked `fork:` in the code):
   - `admin_only` routes check this fork's admin role (`_system_authorize`), not
     upstream's `enable_admin_settings`.
   - `/api/ext/` writes need the CSRF token, like the fork's other write routes;
     `simpleApiPost` now sends it, so upstream panel JS works unchanged.
   - Routes run as the logged-in user for free: `auth_middleware` sets
     `core.current_user` for every request.
   - Module WebUI files count toward the asset hash (`_compute_cache_version`), so the
     stale-tab refresh fires when one changes. Fork assets use the same hash through
     `_versioned_ui_asset_urls()`: CSS/JS links carry `?v=<hash>`, the exact URLs go in
     the service-worker precache list, and `sw.js` serves versioned `/ext-assets/`
     cache-first. `setup_ui_extensions()` recomputes the hash and precache list after a
     runtime extension toggle. Covered by `tests/test_webui_extensions.py` and
     `tests/test_settings_save.py`.
   - The login page gets no module CSS: `/ext-assets/` needs a login (upstream links it
     anyway, and it fails to load).

   The slot calls are in the fork's templates at upstream's places (page, login, chat
   header/index/input/message buttons/turns/welcome, settings), except `sidebar.html`'s
   (`top`, `above_chat_list`, `top_of_chat_list`, `sidebar_bottom`, ...) and
   `tool_displays.html` (the fork has no such template). The sidebar slots and the tabs
   from `extension_sidebars()` arrive with step 4. Checked by rendering upstream's
   `webui_extension_example` module in the real app (not kept: it's a demo).
4. **Upstream's sidebar shell** (done). The rail this fork built is gone; the sidebar is
   upstream's markup, classes and store fields (`sidebar-shell`, `sidebar-tabbar`,
   `sidebar-tab`, `sidebar-tabbar-footer`, `$store.ui.sidebarTab`, `setSidebarTab`,
   `setSidebarCollapsed`, `startSidebarResize`/`resetSidebarWidth` with the whole-sidebar
   width (default 288, 220-560), the `.sidebar-resizer` next to `#sidebar` in
   `index.html`, `components/sidebar_swipe.js`), and module tabs come from
   `extension_sidebars()`. The sidebar slots (`top`, `above_chat_list`,
   `top_of_chat_list`, `sidebar_bottom`) are in place. Fork changes (marked `fork:`):
   - Chats (`''`) is the only core chat-list tab; there are no built-in Check-ins or
     Meetings tabs and `#chat-list` belongs only to Chats. Check-ins
     (`scheduler/check-ins`) and Meetings (`meetings/meetings`) are ordinary module tabs
      registered from `<module>/webui/templates/sidebars/`. Tab order is Chats, Check-ins,
      Meetings, Calendar, Email, Memories, Docs, Terminal (`shell/terminal`), Settings,
      with Settings in the footer.
     With the scheduler or meetings module (or its WebUI extension) off, its tab is
     absent and old chats remain search-only. `ui.followChatPanel` follows explicitly
     opened or reapplied chats only to tabs that are rendered; a reserved-category chat
     with its module off cannot select the missing tab, so from Chats the sidebar stays
     on Chats and the chat is search-only. Background reloads (`stream_complete`,
     `user_message_added`) pass `follow: false` and do not move the sidebar; explicit
     opens and manual reloads still follow module-backed tabs.
   - The tab list always shows (upstream hides it until a module adds a tab), so the
     shell's `init()` doesn't un-collapse the sidebar.
   - Settings shows for every user (upstream: only with `enable_admin_settings`); the
     phone's close button, the swipe script, `showSidebarPanel`, mobile chat rows and
     search results open/close through `ui.openSidebar`/`closeSidebar` (history, so the
     Android back gesture closes it). `_updateViewportHeight()` keeps the resting
     height while the composer keyboard is open and follows the real `innerHeight`
     once it closes, so desktop-to-mobile resize shrinks the layout.
   - The phone breakpoint in the copied CSS is this fork's (`max-width: 768px`);
     upstream also counts portrait tablets. `cycleSidebarTab` uses `notify` (the fork
     has no `toast`).
   - Kept from the fork: the chat list's contents (category menu, search, date
     headings, empty state and bottom actions) and the « collapse button.

5. **WebUI backend split** (done). Upstream's single WebUI app was split into the
   canonical layout: `channels/webui/server.py` builds FastAPI and registers route
   groups; shared helpers are `channels/webui/utils.py`, `chat_ops.py`,
   `chat_listing.py`, `settings_structure.py` and `ws_manager.py`; `security.py` is
   fork-only auth/CSRF. Route bodies live in `channels/webui/routes/*.py`:
   `pages.py`, `chats.py`, `settings.py`, `libraries.py`, `system.py`, `themes.py`,
   `pwa.py`, `ws.py`, plus the fork-only `ext.py`, `meetings.py`, `schedule.py`,
   `voice.py`, `artifact.py` and `site_media.py`. `channels/webui/channel.py` now
   keeps the `Webui` class and a lazy `create_fastapi()` wrapper for compatibility;
   route bodies are no longer defined there. Changes marked `fork:` keep multi-user
   auth, CSRF and `current_user`, chat paging, reserved categories, meetings and
   scheduler routes, settings diff/toggles and the content-hash asset version.
   Covered by `tests/test_webui_backend_split.py`.

After those:

- **Module panels** (done). Copy upstream's `modules/<name>/webui/` for calendar,
  scheduled jobs, memories and docs; copy only the `_route_*` methods' shape, never
  upstream's `module.py` whole. Upstream's routes read one global list per module (and
  the scheduler's run a second scheduler), so each route here calls the fork's existing
  functions, which hold the fork's fixes. Before each panel, add route-level tests (the
  fixes are tested at module level only). Shared prerequisites: copy upstream's
  `templates/svg/pencil.svg` (three panels include it; without it every page fails to
  render), and give `tests/test_scheduler.py` the repo root on `sys.path` once the
  calendar module imports `channels.webui.api`. Order: docs (done), memories (done), calendar (done),
  scheduled jobs (done). Upstream's `.modal` `height: fit-content` is in, so module modals size
  to their content; the shared `.modal-overlay` (click outside to close) is not, since it
  would close the fork's Settings modal with unsaved changes. Decisions (user, 2026-12-04):
  - The panels replace Settings > Memories and Settings > Schedule (keep settings
    uncluttered). What those sections do that upstream's panels don't must move into the
    panels: memories' add, undo after forget and the model-loading note; the Check-ins
    welcome switch; pause, run now and open chat for jobs. Text that points users to
    "Settings > Schedule" (`_welcome_text()`, the scheduler module docstring) changes with
    it.
  - Users see, create and edit their own jobs in the panel: routes are not `admin_only`
    (in this fork that would lock users out of their own jobs), scoped to
    `core.current_user`, and creation goes through `core/scheduler.py` (`build_when`,
    `add`) so `max_jobs_per_user`, `allow_recurring_jobs`, the owner's timezone and
    approval policy (`approval_policy`, formerly `blocked_modules`) still apply. A repeating job made in the panel gets its own
    Check-ins chat (`chat_id=None`). Calendar reminder jobs (`handler`) can be paused or
    deleted there, not edited. Upstream's tool cards (`chat/tool_displays.html`,
    `custom_tool_views/`) need upstream's tool-display core first; not part of this step.
  - Follow-up (user, 2026-12-05): Check-ins and Jobs are one scheduler module panel,
    `scheduler/check-ins`; the built-in Check-ins tab and the Jobs tab are gone. The
    panel shows job cards with unread dots and open-chat actions, an Earlier list for
    welcome and deleted-job chats, and the welcome switch at the bottom. Chats is the
    only core chat-list tab; explicitly opening or reapplying a chat follows its tab,
    including module-backed tabs that are rendered. Card actions stay visible on touch
    devices and keyboard focus, and action errors survive the post-action panel reload.
    Covered by `tests/test_checkins_panel.js` (including action errors, touch/focus
    actions and Earlier rows), `tests/test_sidebar_panels.js` and the additions to
    `tests/test_scheduler.py`.
  - Calendar: with an iCloud or Outlook calendar connected, the tab lists that calendar's
    own events, read live from the provider the way the Email tab reads mail (every
    calendar in the account; iCloud over a CalDAV `REPORT`, Outlook through Graph's
    `calendarView` via the mail module), merged with the events kept locally. Events made
    in the user's own calendar are read only; reminders OpenLumara made there show as the
    calendar has them now (moved, renamed or deleted on the phone) and stay editable. A
    calendar that can't be read is named in the tab instead of looking empty. The AI's
    system prompt, `read_calendar_range` and `/calendar` see the same events (correction,
    user, 2026-12-11: the panel had shown only OpenLumara's local copies, never the
    calendar's own events). "New event" keeps today's behaviour, going to the connected
    iCloud or Outlook calendar (`add_reminder`) and otherwise to a local event with a
    reminder; panel reminders arrive in a Check-ins chat. Updates go through `edit_event` (moves
    the reminder job, changes the remote copy); the panel must keep all-day events
    all-day (pass no time) and use the user's timezone for "today". Event actions stay
    visible without hover on touch devices and with keyboard focus. Drop upstream's
    "notify via" channel select (WebUI owners always get WebUI delivery). Never return
    account data beyond whitelisted fields. Settings > Calendar goes too, for the closest
    parity (upstream has no calendar settings section): connecting iCloud or Outlook moves
    into the calendar panel (a fork addition there, marked `fork:`).
  - Memories: keep this fork's store (upstream's is still a flat msgpack list; it added
    and then removed embeddings). The panel's tag filter becomes the category filter;
    routes go through `_panel_*` (per user, soft delete, re-embedding on edit, keyword
    fallback while the model loads).
  - Docs: followed upstream at first (its `docs/` folder replaced `openlumara_docs/`,
    and `core.sandbox_open` / `sandbox_listdir` were copied, keeping the fork's Windows
    case handling in `sandbox_path`). Since made per user: see "Keep ours".
- **Meetings as a module** (done; `modules/meetings/`), built on the extension
  system. Upstream has no meetings feature, so nothing was copied; this is the fork's
  own code at upstream's module layout. Moved: `meets.js` (now a module script that
  registers its store on `alpine:init`), `recording-store.js`, `meet_attendees.html`,
  the header new-meeting button inside meeting rooms and the live bar/completion card
  (both in upstream's `extension_slot` regions), their CSS, and the JSON session routes
  (`session/start`, `session/finish`, `session/discard`, with the id in the body because
  `/api/ext/` routes match exact paths).
  The module is on by default. Meetings is now the module panel `meetings/meetings`,
  with Start meeting and a list of past meeting chats; Start is disabled while
  `api.voice_enabled` is off, and the module docstring points to the panel. The global
  "Record a meeting" header button was removed, while the room header keeps its
  "Start new meeting" button. This reverses the earlier 2026-12-04 decision that the
  Meetings tab stay in core: there is no built-in Meetings tab. With the module or its
  WebUI extension off, the tab is absent and existing meeting chats are search-only.
  Decisions (user, 2026-12-04, amended 2026-12-05): the two audio-upload routes
  (`/api/meeting/diarize`, `/api/meeting/session/{id}/audio`) stay in core, since
  `/api/ext/` takes JSON only and changing that would fork upstream's route code. The
  pieces with no extension slot stay in core, shown only while the module is on:
  "Convert to meeting room", the mic lock while recording, and the meeting divider.
  `MEETINGS_CATEGORY`, `category_allowed` and `MEETING_CUTOFF` remain unchanged in core
  as reserved storage categories/rules. Core code that reads the meets store uses a safe
  getter (`ui.meetingActive`) or is gated by `meetings_enabled`, which checks the enabled
  module list and the module's WebUI extension flag; all meeting routes use the same
  effective state. It works when the module is off and no store exists.
  Session ownership lives in
  `core.stt` next to the sessions, so the core multipart upload and the module's JSON
  routes use the same guard. `stt_diarize_meetings` moved from
  `channels.settings.webui` to `modules.settings.meetings`; `core.config.move_setting_keys()`
  moves old values before the schema sync prunes them. Regression tests for the stop
  latch, recorder flush before mic release, mic-only capture, failed-start chat cleanup
  and session ownership were added before the move.
- **Email panel** (done): accounts and recent messages, opening a message in a modal.
  Panels are always a list in the sidebar column, with modals for anything bigger.
  Upstream has no mail panel at `c1f5a135` or on any local upstream ref, so nothing was
  copied and no ledger row is needed. Added `modules/mail/webui/` with the sidebar panel
  `templates/sidebars/email.html` + `email.svg`, the modal
  `templates/modals/email_message.html`, the JS store `mailPanel` in `assets/js/mail.js`
  (registered on `alpine:init`), and `assets/css/email.css`. Routes are fork code at
  `GET /api/ext/mail/accounts`, `GET /api/ext/mail/recent` and
  `GET /api/ext/mail/message`. Decisions (user, 2026-12-05): Settings > Email remains for
  account setup and OAuth; the panel lists accounts and recent messages and opens a
  message modal. `mailPanel.errorText()` formats a total-failure `{accounts: [...]}`
  payload as `account: error` entries instead of raw JSON. The routes use the fork's
  per-user mail helpers and are gated on the effective mail module / WebUI extension
  state. No secrets are returned. Route tests were added in
  `tests/test_mail_panel_routes.py`; `tests/test_mail_panel.js` covers the panel store
  and error text.
- **Sidebar panels** (done, fork code; user, 2026-12-05). Check-ins (`scheduler/check-ins`)
  and Meetings (`meetings/meetings`) replace the former built-in tabs and the Jobs tab;
  Chats is the only core chat-list tab. These panels use the extension system copied in
  steps 3 and 4, so no upstream ledger row is needed. Regression tests:
  `tests/test_sidebar_panels.js`, `tests/test_webui_extensions.py`,
  `tests/test_scheduler.py`, `tests/test_settings_save.py`,
  `tests/test_checkins_panel.js`, `tests/test_meetings_panel.js` and
  `tests/test_mail_panel.js`. Review fixes (2026-12-05): with its module off, Check-ins
  or Meetings is listed in the Chats menu instead of becoming search-only. Meetings
  lists every chat in its category, paged. Check-ins reads every page and reloads
  when unread state changes. Background reloads and page load don't move the sidebar
  off a module tab. See AGENTS.md "WebUI" and "Scheduled jobs" for the details.

Later, decide when the time comes:

- Upstream's chats refactor on its `dev` branch (connections with their own selected
  chat, switching chats while streaming). It's still changing; wait until it lands in
  `main`.
- Coder and git panels: they reach the host machine, and those tools are shared
  between users here (see "Known gaps" in AGENTS.md). The shell terminal panel is
  copied with the shell module; its commands go through the sandboxed run() path.
- Upstream's search box that creates chats, and its Today / This week / Older tabs: this
  fork uses date headings instead.

## Keep ours

These are deliberate. Don't replace them with upstream's version during a sync; bring
upstream changes in around them.

- Multi-user: login, per-user data (`data/{username}/`), admin-only module and channel
  settings, the admin-configures-everything direction (AGENTS.md).
- Settings saves that post only what changed (`diffForBackend`, `toggles`).
- The scheduler engine in core (`core/scheduler.py`), Check-ins, and per-chat delivery.
- Mail: Gmail over IMAP, Outlook over Microsoft Graph; the iCloud and Outlook calendar.
- Speech to text and meetings (remote speech server, meeting rooms, diarization).
- The `http` module's guard against reaching local addresses (`modules/http`).
- Chat history paging (`tail` / `from` / `/turns`), date headings in the chat list, the
  `/` command popup, message timestamps.
- Pinned chats: a Pinned section above the date headings in the Chats panel, in the
  user's own order (`pinned` on each chat, `/api/chat/pin/*`, `/api/chats/pinned/order`,
  `exclude_pinned` on the list routes). Upstream has no pinning.
- `memory` in `core.modules.nonagentic`; the SQLite memory module.
- `only_preserve_reasoning_for_current_agentic_loop` finds the running loop from the
  messages being sent (`strip_earlier_loop_reasoning()`, after the newest user message)
  instead of upstream's `agentic_loop_start` marker, which per-run executions reset, so
  the running loop lost its reasoning too.
- No `api.max_messages` and no `evict_block`: the setting is retired (`RETIRED_KEYS`). It
  counted tool calls and results, and cutting by count (one at a time, or upstream's blocks
  of 32) breaks the server's prompt cache; `max_context` and compression bound the context.
- Dependency installs report whether pip succeeded, and the base dependencies come from
  `requirements.txt` (upstream uses `pyproject.toml` and uv).
- Left out on purpose, because each acts for every user at once: upstream's
  `/api/input_history` routes (one global list of what everyone typed; this WebUI
  doesn't call them) and `chat_ops.op_chat_switch`, `op_chat_delete` and
  `op_chat_rename` (the global context, broadcast to every user's clients). The
  fork-only `/api/settings/model` route is removed too: it let any user change the
  instance's model and called methods that don't exist. A per-user input history
  would use `user_storage()`.
- `utils.trusted_client_ip()` takes the last `X-Forwarded-For` entry, which the local
  proxy added. Upstream takes the first, which the client controls, so the login rate
  limit could be dodged (`tests/test_client_ip.py`).
- `init.js` wraps every store's `init()` to run once (`initOnce`): `Alpine.store()`
  already calls it on registration, and upstream's `init.js` calls several again.
- `sw.js` never caches a redirected response (`cacheable()`), and `server.py` sends
  `no-store` for a failed `/assets` or `/ext-assets` request instead of the
  year-long `immutable` header (`tests/test_service_worker_cache.js`).
- `ui_extensions.py` caches extension discovery but reads each module's settings on
  every render, so saved settings show without a restart.
- Compression additions upstream doesn't have (`core/context.py`): `compress()` keeps the
  newest turns word for word (`core.context_compression_keep_turns`, the cutoff's
  `keep` count read by `apply_cutoff()`). Long tool results from earlier turns are
  sent shortened, except the newest 3 (`core.shorten_old_tool_results`,
  `shortened_tool_results()`), and `measured_tokens()` corrects for that. The
  `on_before_compress` module hook runs first, and the memory module learns from the
  chat there (`extract_before_compress`).
- The artifacts panel (fork-only: `templates/chat/preview_panel.html`, `stores/artifact.js`,
  `routes/artifact.py`, `routes/site_media.py`) with its Preview, Site files and Chat files tabs.
  Every WebUI chat attachment is also saved into the coder's `chat-files/<chat id>`
  folder (the coder's `save_chat_files` setting), where the AI's file tools reach it.
  `coder_file_read` returns PDF and Word text, and `coder_view_image` shows the AI an image
  file. That uses a core hook upstream doesn't have: `Module.result(images=...)`,
  kept on the tool message's `_metadata.images` (`core/toolcalls.py`) and sent after the
  run of tool results as a user message (`core/context.py` `with_tool_images()`), since
  APIs only take images in user messages. The `pdf` module writes and edits PDFs.
  Upstream has no per-chat file store. Its `on_upload` hook replaces a file's message
  block and has no chat id, so it can't carry this.
- Docs are per user (`modules/docs/`). Upstream's docs module reads folders the admin
  lists in its `folders` setting, which every user shares. Here each user has their own
  docs in `data/{username}/docs/`, uploaded and managed in the Docs tab (`My docs`).
  Only the bundled OpenLumara docs (`docs/openlumara/`) are shared, read-only, and the
  `folders` setting is gone. The system prompt lists each doc's name and one-line
  description, never its contents; the AI reads a doc with `docs_read` when a task
  matches. A doc added without a description gets one from the AI unless the user
  switches that off; if the AI fails, the doc's first line is used. Docs reads PDF and
  Word text itself, and `docs_save_from_chat` / `docs_copy_to_chat` move files between
  a chat's files and the user's docs through the coder (`tests/test_docs_module.py`).
- The bundled docs say TJ-GPT where upstream's say OpenLumara (the text of
  `docs/openlumara/**/*.md`, the Docs tab's folder label, and the docs module's prompt
  and tool descriptions). The folder path and the `openlumara` folder id stay upstream's.
  Redo the rename when copying newer docs from upstream.
- The MCP module is per user (`modules/mcp/`). Upstream connects one global set of
  servers at startup and puts their tools in the catalog every user shares, so every user
  would reach a server with the same account. Here every server is on one page, Settings >
  Connections: GitHub, Linear and monday.com are listed for everyone unless an admin hides
  one, admins add other servers there (an address check works out how people connect:
  `data/mcp_servers.json`, no secrets), and only programs run on the host stay a module
  setting (`stdio`, `[name] NAME=value command`, with `{token}` where a user's key goes).
  Upstream's `http`/`SSE` lists are gone. Each user adds their own key on the same page
  (`data/{username}/mcp_accounts.json`, built by hand, never seeded, and only sent where it
  was saved for), and each user gets their own connection, opened on first use and closed when
  idle, and their own stored tool list (`mcp_tools.json`). The tools reach the tool loader
  through a fork core hook, `Module.user_tools()`, which `tools_load` (by module or by a
  group such as `mcp_github`), `tools_call`, direct calls and `/tools` read for the current
  user (`tool_loader.entry()`). Only tools a server marks read only are offered while the
  admin's `read_only` is on (default). MCP results are outside content for the memory
  module. A key is tried before it's saved and only sent over https or to this machine
  (`tests/test_mcp_module.py`, `tests/test_tool_bridge.py` `UserToolsTest`). Instead of a
  key, a user can sign in in the browser (OAuth) to a server that allows it (Linear and
  monday.com built in, or one added as "they sign in"): the sign-in and its tokens are that user's
  alone, in the same file. Upstream has no sign-in at all.
- `token_threshold` adds no warning while `model.automatically_compress_context` is on:
  compression is automatic and invisible, so the AI must not tell the user to `/compress`.
  Upstream needs no check because its 0.7 compression threshold comes before the 0.8
  warning; the fork's 0.9 doesn't.

## Ledger: files copied from upstream

| Path | Upstream commit | This fork's changes |
|---|---|---|
| `core/modules.py` | `c1f5a135` | `nonagentic` includes `memory`; `_install_deps` returns whether pip succeeded and `install_module_deps` passes that on; `_get_base_dependencies` reads `requirements.txt` |
| `core/config.py` `_discover_available_names()` | `c1f5a135` | none (only this function; the rest of the file is the fork's) |
| Folder layout of `modules/*`, `channels/*` | `c1f5a135` | the fork's own module and channel code, at upstream's paths |
| `core/module.py` `tool()` | `c1f5a135` | none (only this function) |
| `core/tool_loader.py` `register_module()`, `_warn_missed_tools()` | `c1f5a135` | both skip properties before `getattr` (marked `fork:`): upstream reads every attribute, which here would run per-user store getters such as calendar `_account_store` and mail `_accounts` with no user set. The fork's `unregister_module` also clears the active tools (kept) |
| `core/toolcalls.py` `_bypass_timeout` check | `c1f5a135` | none (only the `wait_for` branch) |
| `channels/webui/ui_extensions.py` | `c1f5a135` | none |
| `channels/webui/api.py` | `c1f5a135` | none |
| `channels/webui/channel.py` `/ext-assets/` and `/api/ext/` routes (`_ui_api_lookup`, `ext_api`) | `c1f5a135` (`channels/webui/server.py`) | `admin_only` uses `_system_authorize`; CSRF check on writes; `api_result` instead of `utils.api_result` (all marked `fork:`) |
| `extension_slot` / `extension_modals` calls in `channels/webui/templates/` | `c1f5a135` | placed in the fork's own templates at upstream's spots; the welcome screen keeps the fork's greeting when no module fills it |
| `channels/webui/templates/sidebar.html` shell (`.sidebar-shell` x-data, tab bar, module panel loop) | `c1f5a135` | only Chats is a core tab; Check-ins and Meetings come from module panels; Settings for everyone; phone close/chat-row/search opens use `closeSidebar`; no un-collapse in `init()`. The `#chat-list` inside is the fork's |
| `channels/webui/templates/index.html` `#sidebar` bindings and `.sidebar-resizer` | `c1f5a135` | shown under `enable_sidebar` only (upstream also needs `enable_floating_sidebar_button`) |
| `channels/webui/assets/css/sidebar.css` up to `/* list of chats */` | `c1f5a135` | phone media query is `(max-width: 768px)`; a fork block after it keeps the tab list always shown. The `#chat-list` rules after it are the fork's |
| `channels/webui/assets/js/stores/ui.js` sidebar fields and methods (`sidebarWidth`, `sidebarTab`, `startSidebarResize`, `resetSidebarWidth`, `setSidebarCollapsed`, `sidebarTabs`, `setSidebarTab`, `showSidebarPanel`, `cycleSidebarTab`) | `c1f5a135` | `setSidebarTab` handles module tabs; `followChatPanel` follows opened/reapplied chats only to rendered tabs; background reloads pass `follow: false`; `_updateViewportHeight` tracks the closed-keyboard viewport; `showSidebarPanel` uses `openSidebar`; `notify` for `toast`. The rest of the store is the fork's |
| `channels/webui/assets/js/components/sidebar_swipe.js` | `c1f5a135` | `setOpen` goes through `openSidebar`/`closeSidebar` |
| `core/functions.py` `sandbox_open()`, `sandbox_listdir()` (and `import errno`) | `c1f5a135` | none (only these functions; `sandbox_path` keeps the fork's Windows case-insensitive prefix check) |
| `modules/docs/module.py` | `c1f5a135` | rewritten for per-user docs (see "Keep ours"): no `folders` setting, `user` and `openlumara` folders, descriptions in the prompt, upload/describe/rename/delete routes, PDF and Word text, the copy tools. Upstream's tool and route names are kept |
| `modules/docs/webui/` | `c1f5a135` | the panel's "My docs" list (upload with descriptions, rename, download, delete, the AI-description switch); the viewer shows images. The OpenLumara tree is upstream's |
| `docs/` (replaces the fork's `openlumara_docs/`) | `c1f5a135` | none. `core/config.py` `RENAMED_SETTING_VALUES` moves configs that name `openlumara_docs` to `docs` |
| `channels/webui/templates/svg/pencil.svg` | `c1f5a135` | none |
| `channels/webui/assets/css/modals/modals.css` `.modal` `height: fit-content` | `c1f5a135` | `.global-search-modal.modal` keeps `height: auto` (`global_search.css`, fork) |
| `modules/memory/webui/` | `c1f5a135` | marked `fork:`: a memory's one tag is its category (the routes send `tags: [category]`), so the filter picks a category and the edit modal has a category select instead of a tags field; forget has undo (`restore` route) instead of "cannot be undone"; an add box (`add` route); the model note (`status` route); the search tab lists every memory while nothing is typed; changes refresh the greeting name. The routes are the fork's (`modules/memory/module.py`, calling `_panel_*`), with upstream's names and item shape |
| `modules/calendar/webui/` (`calendar.js`, `calendar.css`, `sidebars/calendar.html`, `modals/calendar_event.html`) | `c1f5a135` | marked `fork:`: the list is the connected iCloud/Outlook calendar's own events read live plus the local ones (`upcoming` answers `{events, errors}` instead of upstream's bare list, `fresh=1` from the refresh button); events made in the user's calendar have no edit/delete actions (`editable: false`); a line under the title with the end time, location and calendar name; an event still going from an earlier day is listed under today (`day`) as "ongoing"; an event is past once it ends. "New event" goes to the connected iCloud or Outlook calendar, otherwise a local event with a reminder in a Check-ins chat; no "notify via" select; all-day events stay all-day (empty time) and count as upcoming until the day ends; a provider badge on remote events; a connected-calendar line that opens the account modal. `refresh` loads the account instead of channels. The routes are the fork's (`modules/calendar/module.py`: `upcoming` calling `_calendar_events`, `create`, `update`, `delete` with upstream's names, calling `_new_event`/`_edit_event`/`add_reminder`; `account*` calling `_panel_*`) |
| `modules/calendar/webui/assets/js/calendar_account.js`, `templates/modals/calendar_account.html` | fork | the fork's Settings > Calendar store and template, moved into the module (no upstream counterpart); URLs are `/api/ext/calendar/account*` |
| `modules/scheduler/webui/` (`scheduler.js`, `scheduler.css`, `sidebars/check-ins.html`, `sidebars/check-ins.svg`, `modals/scheduler_job.html`) | `c1f5a135` | marked `fork:`: the Check-ins panel is `scheduler/check-ins`, with job cards (unread dots, open-chat actions), an Earlier list for welcome/deleted-job chats and the welcome switch at the bottom; jobs are the fork's (reminder or task, a title, per user, the owner's timezone); no channel select; the form adds kind, title, a date for one-offs and days (`parse_days` names) for repeating jobs, filled in from the server's `form`; a job keeps its kind; calendar reminders can't be edited; pause / resume, run now, reloads on the `schedule-updated` event. Not copied: `chat/tool_displays.html`, `custom_tool_views/` (need upstream's tool-display core). The routes are the fork's (`modules/scheduler/module.py`: `list`, `create`, `update`, `delete` with upstream's names, plus `pause`, `run`; through `core/scheduler.py`, not `admin_only`) |
| `channels/webui/server.py` | `c1f5a135` | App builder only: `app.state.channel`, fork auth/`current_user` middleware, session secret, selective gzip, content-hash asset headers, static mount, then `register(app, channel)` for each route group |
| `channels/webui/utils.py` | `c1f5a135` | Upstream helpers plus fork attachment helpers moved from `channel.py` (`upload_size_error`, `decode_upload_files`, `save_attachments_to_site`) and the `api_result` compatibility alias |
| `channels/webui/chat_ops.py` | `c1f5a135` | `category_allowed()` keeps the fork's reserved Check-ins and Meetings categories |
| `channels/webui/chat_listing.py` | `c1f5a135` | Fork `tail`/`from`/`/turns` paging helpers moved from `channel.py`; date headings, search projection and the current-chat helper kept |
| `channels/webui/settings_structure.py` | `c1f5a135` | Fork save helpers replace/toggle settings so writes post only diffed values; per-user config merge stays in the route |
| `channels/webui/ws_manager.py` | `c1f5a135` | Replaced by the fork's run queue, per-connection outboxes and `current_user` scoping from `channel.py`; origin guard, run ids and fork message cases kept |
| `channels/webui/routes/pages.py` | `c1f5a135` | Upstream page/login/logout shape with fork login, per-user context, admin checks and asset hash (`?v=`) |
| `channels/webui/routes/chats.py` | `c1f5a135` | Fork per-user contexts, `tail`/`from`/`/turns` paging, reserved categories, search/date headings and meeting-room metadata paths |
| `channels/webui/routes/settings.py` | `c1f5a135` | Fork per-user config merge, admin role checks, CSRF, settings diff/toggles, re-read before save and detected timezone; upstream-style aliases added |
| `channels/webui/routes/system.py` | `c1f5a135` | Only routes this fork registers; fork per-user command list, role checks and restart behaviour |
| `channels/webui/routes/themes.py` | `c1f5a135` | Fork themes folder and test-friendly channel lookup; optional upstream user-theme and sidecar support kept |
| `channels/webui/routes/pwa.py` | `c1f5a135` | Uses the channel's computed asset version and precache list instead of upstream's mtime scan |
| `channels/webui/routes/ws.py` | `c1f5a135` | Fork origin guard, signed session/CSRF sid, per-frame `current_user`, run ids and message cases; shared helpers moved out of `channel.py` |
| `modules/host_shell/module.py` | `c1f5a135` | Renamed from the fork's `unsafe_shell`; config ids are migrated in `core/config.py` |
| `modules/skills/module.py` | `c1f5a135` | Wrapped long descriptions/comments for flake8; disk scan runs in a thread; `/skill` accepts multi-word names |
| `modules/shell/module.py`, `modules/shell/webui/`, `modules/shell/Dockerfile` | `c1f5a135` | Fork defaults (`internet_access: true`, `~/sandbox`), read-only Dockerfile mount and the fork's Dockerfile are kept; container passthrough and upstream's unused tool-display files are not copied; run route is not `admin_only` because `shell_run` is already available to module users; prompt return, Windows UID/GID fallback and early gVisor init are fork fixes |
| `core/context.py` `is_over_threshold()`, `get_latest_summary()`, `compress()` and the pinned handoff summary; `core/config.py` `model.automatically_compress_context`, `model.context_compression_threshold`; the auto-compress calls in `core/messages.py` `add()` and `core/toolcalls.py` `process()`; `core/commands.py` `cmd_compress` | `c1f5a135` | The threshold defaults to 0.9 (upstream 0.7). The active request is the incoming message (the `add()` hook passes it) or the newest user message with no final reply after it: upstream quotes the newest user message even when it was answered, and the model then summarized that request as still pending. No `push_stream` in the fork, so `compress()` asks for the summary in one `API.send` (no tools) and it appears once added. The guard is per chat id (one context runs several chats). It keeps the fork's `token_usage` reset for `token_threshold`, and stores an estimate with no mark after compressing (upstream stores 0). Without an API measurement, `is_over_threshold()` estimates the untrimmed context (`get(trim=False)`); upstream estimates the trimmed one. The summary is pinned through `apply_cutoff()` (`_metadata.summary`) and `_trim_start()`, and there is no `max_messages` (retired; see Keep ours). The `add()` hook runs outside `_append_lock` and only for the history the run sends from. The `user_message` token carries the message's real index so the WebUI run cutoff skips the summary. No context pill: the send button's context ring tooltip shows the threshold. `send_stream()` sends a `compressing` token before a message whose adding compresses the chat, and `process()` sends `compressing` and then the summary as a `summary` segment (upstream streams the summary into the chat as a reply). The WebUI shows the message and a "Compressing the context…" line while it waits, and shows summaries as a collapsed step (`core/turns.py` marks the message after a cutoff `_metadata.summary`); copy and read aloud skip them |
| API token measurement: `core/api.py` reports `prompt_tokens`; `core/context.py` `record_api_usage()` with `token_usage_mark`, and `get_total_tokens()` as the measurement plus an estimate of messages added since; the recording calls in `core/channel.py` `send_stream()` and `core/toolcalls.py` `process()` | `c1f5a135` | The fork's chat-entry lookup (the run's chat, not `Chat.current`) and `Chat.set_token_usage()`, since `set()` refuses a key older chats lack. `measured_tokens()` is split out so `is_over_threshold()` and the WebUI chat load use the same number. `send_stream()` reports the size again after the reply is added, so the context ring matches the next compression check. No `get_size()` cache |
| `core/context.py`: no stripping of earlier messages' images and audio | `d4a17af4` | none. The fork had kept the old code, which stripped them from all but the last message, so an image posted in chat was lost as soon as the AI made a tool call |
| `core/chat.py` `get_system_prompt()` (the frozen system prompt; the builder stays `core/manager.py` `get_system_prompt()`), its use in `core/context.py` `_prepare()` and `core/commands.py` `cmd_prompt`, the reset in `compress()` | `3bfb1004`, `1b30248b` | A snapshot per chat as upstream's, but built again at a turn's first request (`new_turn=True` from `Channel._send_preprocess`, never mid-loop) for a new day, saved settings or a module toggle (`refresh_system_prompts()`), a different character, or a change the user made outside the chat (`refresh_user_system_prompts()`: module panel writes, the Check-ins strip, `memory_forget`): chats here last for weeks (Check-ins) and the prompt lists the calendar. Kept per chat id (`_system_prompts`, at most 32), since one `Chat` object serves all of a user's chats and runs in several at once; upstream keeps one string. A switch to the chat doesn't rebuild it (upstream's does): a run may still be going in it. `/clear`, a deleted chat and compression drop it. The scheduler's prompt leaves out next run times, which move on their own, and the calendar's falls back to its last good read. `tools_load` also takes the old `module_name` argument that older chats show. The end prompt is not moved to `Chat` |
| `core/tool_loader.py` tool bridge: `tools_load(module_names)` returning schemas, `tools_call`, `_preflight_args()` and its helpers, `refresh`-only tools list; `core/toolcalls.py` meta-tool dispatch; `core/turns.py` showing a `tools_call` call as the tool it runs; the removal of per-chat loaded modules (`Chat.get/set_loaded_modules`, `restore_chat_tools`) | `b50f25d7`, `31b4d960`, `d54582e3`, `b581b080`, `79d9743c`, `b897e62a` | The fork keeps a tool set per run (`reset_for_new_chat()`, execution-backed) instead of upstream's one `refresh()` list, so a scheduled run leaves out its blocked modules; both meta tools and direct calls refuse those (`call_rejection()`). A bridged tool keeps its own `bypass_timeout` (`bridge_target()`): upstream times every `tools_call` out. A tool called by name without the bridge runs instead of "load it first". Tools stay `strict: True` with the fork's richer schemas (`_schema_for_annotation`), and the tool dict cache (`05279056`) is not copied. Unwrapping is shared module-level helpers (`bridged_call`, `called_tool_name`, `display_tool_call`) rather than upstream's turns-only `_bridge_from_args`; the fork's `turns.py` returns display copies with the call's name and arguments replaced (its WebUI parses arguments in JS), and the memory module's outside-content check uses `called_tool_name()`. `/tools load` explains that nothing needs loading. `dynamic_tool_loading` stays on by default (upstream: off). Fixes to upstream's code: `display_tool_call()` reads streamed arguments without `json_repair` (upstream repairs the whole call on every token, ~80 ms a token on a 37 KB file write) and keeps them invalid JSON until complete (upstream shows a repaired guess, which would let `artifact.js` take a half-streamed path); `bridged_call()` reads the name exactly as `tools_call` does (stripped, JSON-decoded), so the outside-content check can't disagree with what ran; `_coerce_arg()` takes only 0/1 as a bool and no bool as text (upstream: `2` -> `True`, `True` -> `"True"`) and decodes a list or object sent JSON-encoded; `_simple_annotation()` coerces `Optional[X]`; `params` is parsed as exact JSON before `json_repair`, an object encoded twice is decoded, and a missing name is refused instead of looking up `'None'`. Module prompts take their tools line from `tools_hint()`, which says to use `tools_call` and is left out for preloaded modules |
| `modules/mcp/module.py` | `0d0b5c98` | rewritten per user (see "Keep ours"): GitHub, Linear and monday.com built in and listed for everyone, servers admins add, change, remove or hide in Settings > Connections (`data/mcp_servers.json`, `/api/ext/mcp/probe|add|edit|delete|hide|admin`), and programs from the `stdio` setting with `[name]`, environment variables and `{token}` (upstream's `http`/`SSE` lists dropped); each user's key, connection and tool list; tools through `user_tools()` instead of `setattr` and catalog injection; `read_only`, `call_timeout` and `idle_minutes` settings; images through `Module.result(images=...)`; long results cut at 100,000 characters; the HTTP status of a refused key; Settings > Connections (`webui/`, `/api/ext/mcp/*`, a fork `mobile_buttons` slot in the settings modal); `/mcp` shows the user's own servers; browser sign-in (OAuth) per user with the SDK's `OAuthClientProvider` (`_SignInAuth`, `/api/ext/mcp/signin` and `callback`). Kept: the transports, server naming, `_flatten_error`, result formatting |
| `channels/webui/assets/js/stores/system.js` `restart()`; the reload in `channels/webui/assets/js/services/websockets.js` `onopen` | `fe12bcfa` | The page reloads only after a restart it asked for (`system.restarting`), not after any outage or a `shutdown` broadcast: the fork's stale-tab refresh toast covers those without reloading over a draft. `/api/system/restart` answers before it restarts (upstream restarts inside the request, which then dies as a plain-text 500) |
| `channels/webui/server.py` `auth_middleware`: the `sw_paths` let through without a login (`sw.js`, `manifest.json`, the icons, `favicon.ico`) | `1c1b0848` | Only that line: the rest of the middleware stays the fork's (`require_login`, not upstream's `auth_enforced`). Needed for Web Push: the browser fetches the manifest without cookies, so with login on the app couldn't be installed (iOS sends push only to an installed app), and a notification loads its icon |
