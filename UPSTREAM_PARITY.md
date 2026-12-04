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
   `mail`, `config`, `unsafe_shell`, `sandboxed_shell`). Modules in `user_modules/` need
   the decorator too.
3. **The WebUI extension system** (done). A module ships WebUI pieces from
   `<module>/webui/`: `templates/sidebars/*.html` (+ same-named `.svg`) become sidebar tabs,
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
     stale-tab refresh fires when one changes.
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
   - Built-in tabs `checkins` and `meetings` next to Chats (`''`), sharing `#chat-list`,
     with an unread dot (`.tab-dot`). `ui.setSidebarTab` shows their category through
     `chat.showPanel`, and `ui.followChatPanel` (called when the chat store's category
     changes) moves the sidebar to an opened chat's tab, unless a module tab is showing.
   - The tab list always shows (upstream hides it until a module adds a tab), so the
     shell's `init()` doesn't un-collapse the sidebar.
   - Settings shows for every user (upstream: only with `enable_admin_settings`); the
     phone's close button, the swipe script and `showSidebarPanel` open and close
     through `ui.openSidebar`/`closeSidebar` (history, so the back gesture closes it).
   - The phone breakpoint in the copied CSS is this fork's (`max-width: 768px`);
     upstream also counts portrait tablets. `cycleSidebarTab` uses `notify` (the fork
     has no `toast`).
   - Kept from the fork: the chat list's contents (category menu, search, date
     headings, per-tab empty states and bottom actions) and the « collapse button.

After those:

- **Module panels.** Copy upstream's panel templates, JS and CSS for calendar, scheduled
  jobs, memories and docs (`modules/<name>/webui/`). Write their routes against this
  fork's modules: data is per user, and the calendar talks to iCloud and Outlook.
- **Meetings as a module** (`modules/meetings/`), built on the extension system. Upstream
  has no meetings feature; the code now lives in `channels/webui.py`, `stores/meets.js`,
  `core/chat.py` and `core/stt.py`.
- **Calendar and email panels**: an agenda list and the event modal for the calendar;
  accounts and recent messages for email, opening a message in a modal. Panels are always
  a list in the sidebar column, with modals for anything bigger.

Later, decide when the time comes:

- Split `channels/webui.py` the way upstream split it (`server.py`, `routes/`,
  `chat_ops.py`, …). Large, but upstream's WebUI backend changes only apply once the
  files match. Do it after steps 1–3.
- Upstream's chats refactor on its `dev` branch (connections with their own selected
  chat, switching chats while streaming). It's still changing; wait until it lands in
  `main`.
- Coder, git and terminal panels: they reach the host machine, and those tools are
  shared between users here (see "Known gaps" in AGENTS.md).
- Upstream's search box that creates chats, and its Today / This week / Older tabs: this
  fork uses date headings instead.
- Upstream deleted `openlumara_docs/` (the docs module's built-in documentation). This
  fork keeps it; decide whether to follow when the docs module is next synced.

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
- `memory` in `core.modules.nonagentic`; the SQLite memory module.
- Dependency installs report whether pip succeeded, and the base dependencies come from
  `requirements.txt` (upstream uses `pyproject.toml` and uv).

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
| `channels/webui/templates/sidebar.html` shell (`.sidebar-shell` x-data, tab bar, module panel loop) | `c1f5a135` | built-in Check-ins/Meetings tabs with unread dots; Settings for everyone; close via `closeSidebar`; no un-collapse in `init()`. The `#chat-list` inside is the fork's |
| `channels/webui/templates/index.html` `#sidebar` bindings and `.sidebar-resizer` | `c1f5a135` | shown under `enable_sidebar` only (upstream also needs `enable_floating_sidebar_button`) |
| `channels/webui/assets/css/sidebar.css` up to `/* list of chats */` | `c1f5a135` | phone media query is `(max-width: 768px)`; a fork block after it (tab list always shown, `.tab-dot`). The `#chat-list` rules after it are the fork's |
| `channels/webui/assets/js/stores/ui.js` sidebar fields and methods (`sidebarWidth`, `sidebarTab`, `startSidebarResize`, `resetSidebarWidth`, `setSidebarCollapsed`, `sidebarTabs`, `setSidebarTab`, `showSidebarPanel`, `cycleSidebarTab`) | `c1f5a135` | `setSidebarTab` shows a built-in tab's category; `followChatPanel` added; `showSidebarPanel` uses `openSidebar`; `notify` for `toast`. The rest of the store is the fork's |
| `channels/webui/assets/js/components/sidebar_swipe.js` | `c1f5a135` | `setOpen` goes through `openSidebar`/`closeSidebar` |
