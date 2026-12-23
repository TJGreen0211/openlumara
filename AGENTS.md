# AGENTS.md

OpenLumara: local-first, modular Python AI agent framework. One app, `main.py`;
no app build step, no npm, no monorepo, no CI. `.kilo/package.json` is Kilo tooling only.

## Upstream parity (read first)

This fork tracks upstream `Rose22/openlumara` `main` (git remote `rose22`) and is moving
back toward it. **Copy upstream's code and structure instead of reimplementing** what it
already has, and change only what this fork deliberately does differently.
`UPSTREAM_PARITY.md` has the rule, the roadmap (folder layout -> `@core.module.tool` ->
WebUI extension system -> upstream's sidebar shell -> module panels for Check-ins,
Meetings, Calendar, Email, Memories and Docs), the list of deliberate differences to
keep, and a ledger of copied files with the upstream commit each came from. Add a ledger
row whenever you copy from upstream.

## Run and verify

- **Production runs on Linux**; development happens on Windows. Code that passes here must
  also be right on Linux: file names are case-sensitive there (`Foo.md` and `foo.md` are
  two files), `os.rename` silently replaces an existing file, and paths use `/`. Where
  behaviour differs, cover the Linux case in tests, not only what this box does.
- `run.bat` / `run.sh` create `venv`, install `requirements.txt`, then run `python main.py`.
  Linux gotcha: `run.sh` checks `.venv` but creates `venv`, so setup repeats every invocation;
  use `venv/bin/python main.py ...` directly after first setup.
- WebUI defaults: `http://127.0.0.1:3000`, `network_mode: local`, login off.
  Set `channels.settings.webui.require_login` for multi-user; admin bootstrap uses
  `webui.username/password` if present, otherwise admin/admin.
- Flags in `main.py`: `--cli`, `--tmp`, `--pure`, `--coder`, `--quiet`, `--debug`,
  `--insecure_tls`, `--disable_auto_installer`. `--tmp` stops chat, memory and job
  storage, but some writes still reach `data/`: a WebUI login updates `last_login` in
  `data/users.json`, and the detected timezone and each chat store's `current` pointer
  are rewritten. With login off, the global WebUI chat store's current chat is saved
  again too: its history file and `index.mp`, with its `updated` set to now (chats made
  during the run stay out of the index). It also logs in with the real `users.json`. Before a browser check,
  copy `config.yml` and note what is in `data/`. Settings like
  `--channels.settings.webui.port 3017` and `--channels.settings.webui.network_mode local`
  change the running config without editing `config.yml`. Enabling modules/channels can pip
  install/uninstall packages unless auto-install is disabled.
- `update.bat` / `update.sh` are end-user git auto-updaters, not dev commands.
- Browser QA: use `.kilo/skills/webui-verify`; ad hoc playwright-cli calls hang on this
  Windows box. That skill is gitignored local tooling, not part of the app.
- Lint: `venv\Scripts\python -m flake8 .` (`.flake8`, max line length 120).
  No formatter, typecheck, pre-commit, or CI.

## Config and data

- `config.yml` is gitignored and schema-synced on startup: missing keys are added,
  retired keys are pruned, and unchanged files are left alone (comments preserved).
  Retired settings are `core.config.RETIRED_KEYS`; startup also removes them from every
  user's `config.json` (`strip_retired_user_keys()`, and `load_user_config()` writes the
  cleaned file back). Tests: `tests/test_config_retired_keys.py`.
  Define defaults in code (`core.config.default_config` or a module/channel `settings`
  dict), never only by editing `config.yml`.
- A user's `config.json` that can't be read never gets a near-empty save over it.
  `load_user_config()` gives the last good copy, or `{}` and marks the user;
  `save_user_config()` writes atomically and raises `UserConfigError` when it saves nothing.
  A file that is bad JSON, not an object or not UTF-8 is moved aside first
  (`config.json.corrupt-<time>`, logged) and the save goes on. The save is refused under
  `--tmp`, when the file can't be opened, and when what is saved came from a read that
  failed. Settings routes report the refusal. Tests: `tests/test_user_config_save.py`.
- `main.py` runs `core.config.migrate_to_multiuser()` before modules/channels start;
  migration failure aborts startup.
- Never commit `config.yml`, `data/`, `data_backups/`, `user_modules/`, or `user_channels/`.
  Global data is `data/`; WebUI multi-user data is `data/{username}/`. Non-webui
  channels always use the global root.
- `core.current_user` is a ContextVar. Storage paths, config merges, and
  `Webui.context` key off it; `Context`/`Chat` pin paths at construction. Modules must
  use `self.user_storage(name, type, cache, storage_cls)` for user data; direct
  `StorageDict` bypasses per-user isolation.
- `core.storage.atomic_write` is the standard file-write path (temp + fsync +
  `os.replace`). Failed or corrupt loads keep the in-memory copy instead of clearing it.

## Multi-user: direction and known gaps (to fix later)

The production server has many users: every feature is multi-user, with no single-user
exceptions, including code copied from upstream (single-user by design: rewrite it per
user as part of the copy). Never call shared access acceptable "for one user".

Direction (this fork has moved away from the original single-user design): the admin
sets the instance up and most settings apply to every user. Regular users get only their
own data and a small set of personal preferences. Module and channel settings, and which
modules/channels are enabled, are admin-only, and more settings should move behind admin
over time. Don't add new per-user settings unless they are personal preferences.
User data is never shared between users: the only shared content is the bundled
OpenLumara docs (`docs/openlumara/`). Anything else that is shared is a leftover from
the per-user work; fix it when you come across it (the known ones are listed below).

Per user today (`data/{username}/`): chats, memories (`memory.db`), identity, lists,
notes, docs (`docs/`, with `.docs.json` holding descriptions and the user's AI-description switch),
calendar, connected iCloud or Outlook calendar, scheduler jobs, mail accounts/templates, greeting cache, detected
timezone, coder sandboxes (`per_user_sandboxes`, default on) including each chat's files, and config in
`PER_USER_KEYS` / `PER_USER_CORE_KEYS` (`core/config.py`).

Known gaps, highest priority first:

- **Machine-access tools are shared.** `file_manager` reaches the whole filesystem with
  no per-user root. `host_shell` is the host shell. `shell` runs one container
  (`openlumara_shell`) with one workspace for everyone, so users see each other's files.
- **MCP stdio servers run on the host.** Each user gets their own process, but it has
  OpenLumara's own access to the machine (the `stdio` setting is marked unsafe).
- **Non-WebUI channels have no user.** Telegram, Discord, Matrix, ntfy and CLI always use
  the global `data/` root, so their chats, memories and lists belong to no one. ntfy has
  one global topic, so a notification can't target one user.
- **Characters are global.** `modules/characters/module.py` builds its `StorageDict`s in
  `on_ready()` with no user set, so `data/characters.json`, the user profile and the
  active character are shared. The feature may be removed instead of fixed.
- New users are seeded once from global files by `user_storage()` (identity, lists,
  notes, mail templates). Never use it for secrets; `mail.py` builds its accounts store
  by hand for this reason.
- The global `stt_whisper_server_url` overrides per-user `api.voice_url`. That's fine
  under the admin-configures model, but it means the per-user field is mostly dead.

## Modules and channels

- Every module is a folder with an entry file, as upstream: `modules/<name>/module.py`,
  `channels/<name>/channel.py` (same for `user_modules/`, `user_channels/`). Single
  `.py` files are not loaded. No `__init__.py` in these folders: the loader in
  `core/modules.py` (copied from upstream) resolves `import modules.<name>` to the entry
  file, so other files in the folder import relatively. Auto-discovery lists the folders;
  no registration or imports elsewhere.
- The folder name is the module's name (`core.modules.get_name`); config keys and CLI arg
  groups derive from it. Only classes defined in the folder itself are discovered, so
  `import modules.http` in another module doesn't load `Http` twice.
- Assets a module needs (templates, Dockerfiles) live in its folder; build paths from
  `os.path.dirname(__file__)`.
- Class docstring is the description. `settings` defines the config schema:
  `type` (`select`, `text`, `long_text`, `boolean`, `number`, `object`, `list`),
  `options`, `min`/`max`/`step`, `depends`, `unsafe`. Upstream's module guide:
  `docs/openlumara/module_guide/modules.md` (upstream deleted the old dev docs; read the
  code).
- `dependencies = ["pip-pkg>=1.x"]` is extracted via AST without importing the file;
  install/uninstall runs on enable/disable, and at startup for disabled ones. Uninstalling
  also removes the packages they pulled in that no enabled module or `requirements.txt`
  needs (upstream's loader). Missing deps skip the module with a warning.
  Settings still describes such a module: `core.modules._static_schema_from_file()` reads
  the Module/Channel class's docstring and literal `settings` from the file (a computed
  setting is left out, not the rest), and the schema cache marks that entry `static` and
  reads the module properly once its packages are installed. A module or channel's
  schema-only settings are listed only under its own kind (`type` in
  `/api/settings/get_module_info`).
- AI tools are the methods marked `@core.module.tool` (copied from upstream); nothing else is
  registered, so a new tool without the decorator silently isn't one (a module with public
  methods and no marked ones logs a warning at startup). `@core.module.tool(bypass_timeout=True)`
  skips `core.tool_timeout`, also through `tools_call`. `@core.module.tool(approval=True,
  reason="add an event to your calendar")` (fork) marks a tool that changes something the user
  cares about: a scheduled run asks the user before it runs one (see Scheduled jobs). `reason`
  is a verb phrase that follows "Wants to". Flagged so far: the calendar's add/edit/delete,
  `mail_create_draft`, PDF writes, deletes in docs, lists, notes, mail templates and the
  coder, and MCP tools without `readOnlyHint` (`user_tools()` entries carry `approval` and
  `reason` too). `on_*` are event hooks; a command is never a tool.
  `Module.on_scheduled_result(owner, result)` (fork) hears every scheduled run that ends
  done, failed, skipped or waiting for the user's OK (`core.scheduler.announce()`): `result`
  has `run_id`, `job_id`, `title`, `status`, `chat_id` and `approval_id`, never the reply.
  Return `self.result(data, success=True)`. Async init belongs in `on_ready()`;
  `on_background()` is a persistent task only when its body is non-empty.
- A module's tools that belong to one user (the MCP servers they connected) come from
  `Module.user_tools()` (fork hook): `{name: {"tool", "call", "description", "group"}}` for
  `core.current_user`, names starting with the module's name. `ToolLoader.entry()` finds a
  catalog tool or one of these, and `tools_load` (by module, or by `group`), `tools_call`,
  direct calls in `core/toolcalls.py` and `/tools` all go through it. It runs on every
  lookup: no network there. Never put per-user tools in the shared `catalog`.
- Slash commands use `@core.module.command("name", help=...)`.
- Channels implement `async def run()` and deliver via `self.send()`,
  `self.send_stream()`, `self.announce()`. Each channel owns its context/chat.
- Log with `core.log(category, message)` / `self.log(...)`. Core and channels are
  async-first (asyncio).

## WebUI

- The WebUI backend follows upstream's split: `channels/webui/server.py` builds the FastAPI
  app (middleware, sessions, static files) and registers groups from `channels/webui/routes/`.
  Route bodies live in `routes/pages.py`, `chats.py`, `settings.py`, `libraries.py`,
  `system.py`, `themes.py`, `pwa.py`, `ws.py`, and the fork-only `ext.py`, `meetings.py`,
  `schedule.py`, `voice.py`, `artifact.py`, `site_media.py`. Shared helpers are in
  `channels/webui/utils.py`, `security.py` (fork-only auth/CSRF), `chat_ops.py`,
  `chat_listing.py`, `settings_structure.py` and `ws_manager.py`. `channels/webui/channel.py`
  keeps the `Webui` class and a lazy `create_fastapi()` wrapper for compatibility; its deps
  are auto-installed with the channel. Frontend is Alpine.js + vanilla JS, no bundler.
- `root()` auto-includes CSS, JS, utils, and stores from `channels/webui/assets/`;
  new stores must still be registered with `Alpine.store(...)` in `assets/js/init.js`.
  New partial templates must be included from a parent template manually.
- `Webui._compute_cache_version()` hashes served files. That hash drives `?v=` asset
  URLs, the service-worker cache name, and `/api/system/version` for the stale-tab
  refresh toast. Extension CSS/JS use the same hash through `_versioned_ui_asset_urls()`;
  those exact `?v=` URLs are in the service-worker precache list, and `sw.js` serves
  versioned `/ext-assets/` cache-first. `setup_ui_extensions()` recomputes the hash and
  precache list after a runtime module/WebUI-extension toggle. Restart the server after
  asset edits; do not hand-bump versions.
- Do not weaken `websocket_origin_allowed()`: WebSocket handshakes bypass CORS, so a
  foreign origin could otherwise drive the agent. Covered by `tests/test_ws_origin_guard.py`.
- Modules extend the WebUI from `<module>/webui/` (upstream's extension system,
  `channels/webui/ui_extensions.py` + `api.py`; details in UPSTREAM_PARITY.md step 3):
  `templates/` mirrors core template paths and fills their `{{ extension_slot("name") }}`
  regions with same-named macros, `templates/modals/*.html` and
  `templates/sidebars/*.html` are discovered, `assets/css|js` load on the page from
  `/ext-assets/<module>/`, and `@webui.route("path", method=..., admin_only=...)` on a
  private method answers at `/api/ext/<module>/<path>` as the logged-in user. Keep
  `extension_slot` calls at upstream's places when editing core templates. Module
  routes that write need the CSRF token (`simpleApiPost` sends it). Tests:
  `tests/test_webui_extensions.py`.
- Module panels are the `webui/` folders for scheduler (Check-ins), meetings, calendar,
  mail (Email), memory and docs, with the fork's changes marked `fork:`. Chats is the
  only core chat-list tab; Check-ins (`scheduler/check-ins`) and Meetings
  (`meetings/meetings`) are module tabs, not built-in tabs. Tab order is Chats,
  Check-ins, Meetings, Calendar, Email, Memories, Docs, Terminal, Settings, with Settings in
  the footer. With the scheduler or meetings module (or its WebUI extension) off, its tab
  is absent and its category is listed in the Chats menu instead. Their routes are the
  fork's, under upstream's route names where applicable, calling the fork's per-user
  code; none are `admin_only`. They replaced Settings > Memories, Calendar and
  Schedule; don't add those back as Settings sections. Route tests:
  `tests/test_memory_module.py`, `tests/test_scheduler.py` (calendar and Check-ins),
  `tests/test_docs_module.py`,
  `tests/test_mail_panel_routes.py` and `tests/test_webui_extensions.py` (tabs).
- The artifacts panel (the header's "Toggle artifacts" button; fork-only, core WebUI:
  `chat/preview_panel.html`, `stores/artifact.js`) has Preview and Site files tabs for a site
  the AI built and a Chat files tab for the chat's files (the store keeps the tab ids
  `media` and `files`). Name tabs by whose files they hold, the site's or the chat's: "Media"
  and "Files" read as the same thing. The button shows for a chat with a site or
  files; without a site only Files is shown, with no tab strip. The kebab menu's
  "Artifacts & files" entry (`openPanel()`, shown while the coder module is on:
  `artifacts_enabled` in `routes/pages.py`) opens it for any chat, even an empty one
  (`shownFor`; `visible` is what the page shows). Every WebUI attachment is
  saved into `chat-files/<chat id>` in the coder's first sandbox
  (`utils.save_attachments_to_chat`, the coder's `save_chat_files` setting). The message
  keeps `_metadata.chat_files` and an `attachment_note` listing the paths. The coder's
  system prompt lists the running chat's files. `coder_file_read` returns PDF and Word
  text; on an image it points to `coder_view_image`, which shows the AI a PNG, JPEG, GIF or
  WebP file (up to 20 MB) through the tool-image hook: `Module.result(images=[{"name", "url"}])`
  (a `data:image/` URL) -> `core/toolcalls.py` `split_tool_images()` keeps it on the tool
  message's `_metadata.images` -> `core/context.py` `with_tool_images()` sends it in a user
  message after that run of tool results (APIs only take images in user messages, and tool
  results must follow their call). The stored history gets no such message, and
  `core/turns.py` leaves the image data out of what the browser loads. Earlier messages keep
  their images (upstream `d4a17af4`): never strip them again, or an image posted in chat is
  lost at the AI's first tool call. A chat-attachment note tells the AI attached images are
  in the message itself. Tests: `tests/test_tool_images.py`. Deleting a chat deletes its folder (`utils.delete_chat_files`, all three delete
  paths). The chat-file routes and attachment saving take only one of the user's own chats
  (nothing would ever delete files saved under another id), and only while the coder module
  is on (`utils.enabled_coder`: a module switched off stays loaded until a restart). The `pdf` module (`fpdf2`, off by default) writes PDFs from Markdown-style text
  and builds, rotates, merges and form-fills them through coder paths. Files are served by
  `GET /api/chat-files/file`, session-authenticated and same-origin. So only PDFs, media
  (not SVG) and text (HTML as its source, `text/plain` + `nosniff` + a sandbox CSP) are
  shown inline; everything else is an `octet-stream` download. The Site files tab's upload
  takes every file type (`_save_site_media(any_type=True)`). Its URL import, placeholder
  replace and chat-attachment copies stay images/video only. Tests:
  `tests/test_site_media.py`, `tests/test_pdf_module.py`, `node tests\test_artifact_store.js`.
- Docs (`modules/docs/`, fork rewrite): each user's own reference files in
  `data/{username}/docs/`, managed in the Docs tab ("My docs": upload with an optional
  description, rename, download, delete), plus the shared read-only OpenLumara docs.
  A click anywhere on a doc card opens it in the viewer, like the chat cards; PDFs show
  as themselves (a `blob:` URL in an iframe, the browser's PDF viewer), not their text.
  The card decides by where the click came from (`openFromCard`), not `@click.stop`:
  a form's Cancel closes it, and Alpine removes the form and its stop listener while the
  click is still bubbling, so the card would get it.
  The system prompt lists each doc's name and one-line description only, never contents,
  capped at 30. A doc added without a description gets an AI-written one in the
  background (`_describe_in_background`) unless the user's switch is off; on any AI
  failure or a restart the first line or file kind stays. Tools: `docs_list`, `docs_read`
  (text, PDF, Word; long docs in parts), `docs_describe`, `docs_save` (text the AI writes,
  as `.md`/`.txt`; no coder needed), `docs_save_from_chat` (a chat file, or with `sandbox`
  any file in that coder sandbox) and `docs_copy_to_chat` (chat files or a site's media),
  the last two via the coder while it's on.
  There's no `folders` setting: admin-configured shared folders were a per-user miss.
  A failed read of `.docs.json` never saves an empty index over the descriptions: a corrupt
  or deleted file is replaced by the last good copy (a corrupt one is first moved aside,
  `.docs.json.corrupt-<time>`), and one that can't be opened gives the last good copy or
  an error. File reads and base64 in the docs routes run in a worker thread.
- Memory (`modules/memory/`, `core/memory_store.py`, schema version 7; upgrades run in
  `MemoryStore._migrate()` and are tested on frozen version-1 to -6 databases). Outside content
  is the tool results of `OUTSIDE_CONTENT_MODULES` (web_search, web_reader, http, mail,
  pdf, docs, file_manager) after the user's latest real message in the running chat (the
  run's `ExecutionContext` first, then the channel's chat; unreadable counts as outside).
  While there is some, `memory_remember` saves a plain, unpinned memory (instruction ->
  fact) with `untrusted` set, `memory_update` saves the new text as a separate untrusted
  memory and leaves the old one unchanged and current, and `memory_pin` refuses, as
  it does for any untrusted memory. Untrusted instructions never enter the core memories,
  and prompts label untrusted memories `unverified`. There is no approval queue. The
  Memories panel shows each memory's source and the flag; any panel edit or pin clears it.
  Health facts may be remembered, so add no sensitive-category filter.
  Extraction is told today's date in the user's timezone (`core.scheduler.user_timezone`),
  and its transcript has a `== Thursday 2026-12-03 ==` heading for each day the lines were
  said, and a calendar of the days around them (`day_calendar()`: the model got weekdays a
  day wrong when counting), so "next Tuesday" becomes a written-out date. A memory about one particular day
  keeps it as `event_at` (an ISO date; the extractor's `event_date`, or `memory_remember`'s);
  a date that isn't a real day is dropped and the memory kept. Prompts show it in the flags
  (`(event, 2026-12-15)`) and the Memories panel as a tag.
  History instead of overwriting: a changed fact becomes a new memory, and the old one is
  retired (`invalid_at`, `superseded_by`; `MemoryStore.supersede()` / `history()`). "Live"
  memories are neither deleted nor retired, and everything else (recall, core memories,
  search, lists, the panel, dedup, embeddings) sees only those; retired ones have no
  vector. Deleting, restoring or purging a memory takes its history with it; an old version
  (its id is shown in `memory_search(include_history=true)`) can be forgotten on its own,
  with the versions before it. Extraction's `update` op and `memory_update` (unless
  `correction=true`) retire; panel edits overwrite. A new version keeps the old one's
  `event_at` unless given one (`_replace(event_at="")` clears it). With outside content in
  the chat, `memory_update` that matches something already remembered saves nothing and says so.
  After each extraction request, new memories with a `topic` ("where the user lives") have
  older ones on that topic looked up (`_replace_older`, pinned and user-added ones
  excluded) and one more AI request says which ones they replace, or `rewritten` keeps
  only the part still true; code accepts only refs from the request and rewrites that
  `is_part_of()` the original (every name, a capitalised first word too, and every number
  from it). A rewrite's subject is the AI's only when it is the original's person or someone
  the original names (`rewrite_subject()`), otherwise unknown. The extractor keeps one fact per memory (names apart) and
  writes a change as the current state plus the change ("lives in Valencia, having moved
  there on ..."). `memory_search(include_history=true)` shows earlier versions.
  Each memory has a `subject` (`normalize_subject()`: "user", "mother", "partner marta";
  English, so languages match; NULL for older memories means unknown and matches any).
  Extraction ops give it and the extractor's related list shows "about mother". Only
  `subjects_match()` memories can be duplicates (0.94 when both subjects are known,
  0.96 otherwise) or replace each other: an `update` aimed at a memory about someone
  else becomes an add. Texts with different numbers are never duplicates (a changed
  date scores like a rewording). The panel tags memories about someone else.
  Conversation summaries ("episodes", `episodes` table, own FTS and `episodes_vec` on the same
  model): the extraction request also returns a 1-3 sentence `summary` of the chunk, saved
  with the time span of its new messages (the context message before a new stretch doesn't
  count). Talk in the same chat within `EPISODE_GAP_HOURS` (6) of one of the chat's episodes
  (any, not only the latest: an edited older message is re-read with its old times) extends
  it: the prompt gets the earlier summary and the reply replaces it. Secrets are
  blanked (`redact_secrets`). `_search_episodes()` is hybrid search within a date span.
  Deleting a chat deletes its episodes and extraction state (the memories stay) through
  the generic `Module.on_chat_deleted(chat_id)` hook, which `Chat.delete()` awaits.
  `memory_search_chats(query, after, before)` searches them (dates are the user's local
  days; no query lists the range, newest first). With a query it also quotes the best
  matching messages from the chat's file (`chats/*/history/<id>.json` in the user's data
  folder), each matching user message with the start of the reply to it. Chats extracted
  before summaries existed have none.
  Recall (memories shown next to each user message, `_recall_prompt()`) searches on the
  latest user message only. Blending in the two messages before it (plan step 8) was tried
  and taken out: one more follow-up question answered, but old-topic recall went from 0 to
  1.5 memories per topic-change message.
  Embeddings (`core/embeddings.py`): EmbeddingGemma-300M, the q4 ONNX export pinned to one
  revision, in-process, 768 dimensions, one model, no setting. A stored `embed_model` that
  differs rebuilds the vector indexes, and `_embed_missing()` re-embeds everything. Queries
  and stored text take the model card's task prompts, and the model pools itself
  (`sentence_embedding` output). q8 was rejected: ~1.3 GB resident against ~240 MB for q4.
  It needs onnxruntime 1.20+ (the memory module's dependency).
  Thresholds measured on it: duplicates above, the relevance gate at z 0.8, and the
  tidy-up's groups, supersede topic and rewrite floor at 0.85.
  More memories usually pass the relevance gate than are shown (6-14 for 5 on the eval),
  so `recall_order()` decides: z score, plus 0.5 for a keyword match, plus 0.2 per point of
  importance away from 3. Recency and `use_count` are deliberately not used: noise recalls
  raise `use_count`, so it would favour what gets recalled by accident. Core memories stay
  ordered by importance, then last update.
  Nightly tidy-up (consolidation): the module's own `on_background()` tick, never a scheduler
  job. Each user with a `memory.db` (and the global one) gets one pass in the two hours after
  the admin's `consolidate_hour` (default 3) in their timezone, at most once in 20 h, under
  the extraction lock, skipped in `--tmp` and while embeddings aren't ready. It looks at
  memories changed since the meta watermark `consolidated_through` (300 a night; store times
  come from `now_stamp()`, which never repeats or steps back, so a change right after the
  watermark counts) plus dated
  memories whose day has passed. Each one and its vector neighbours at 0.85+ form a group;
  lone memories are skipped unless their day has passed. That makes 30 groups a night, 10
  per AI request. The AI may only `merge`, `supersede` (by a newer memory) or `reword` (past
  tense for a day that has passed); it never adds facts. Code checks every op: refs from the
  request only (any other value in the reply counts as none), matching subjects, no
  unverified memory merged with a verified one or replacing one, no instruction merged with
  a fact, no two event days,
  every name and number kept and none added (`keeps_details()`), no secrets, what's left
  (new text, or a memory kept as it is) at 0.85+ to each memory it replaces, a supersede's
  two memories 0.85+ alike. Pinned and user-written memories are never retired or rewritten
  (in a merge they survive unchanged, only if they already say it all), and a merge worded
  exactly like one of its memories keeps that one. A reply that would leave more than max(2, a third of
  the memories shown) fewer memories is thrown away whole. Changes are history: new texts
  have source `consolidation`, retired ones `retired_by='consolidation'`. The Memories panel
  shows "tidied up overnight" and an "undo tidy-up" button (`/api/ext/memory/undo_tidy`,
  `MemoryStore.undo_consolidation()`). Undo soft-deletes a tidy-up's own memory (after a
  confirm in the panel; `restore()` can bring it back, edits and pin included) and restores
  what it replaced; on a surviving memory it restores only what the tidy-up retired into it.
  Memories put back are listed in meta `tidy_up_excluded` and never tidied again. Any
  failure (the AI unreachable, a reply in an unexpected shape) marks nothing done, and it
  tries again the next night (the night is the day the window began, so a window across
  midnight is one night). Owners are checked for a `memory.db` before each pass, so a user
  deleted meanwhile doesn't get their folder back.
- Check-ins and Calendar card actions stay visible on touch/coarse-pointer devices and
  with keyboard focus (`:focus-within`), rather than only on hover. A Check-ins action
  error survives the panel reload that follows the action.
- The mail module's Email panel lives in `modules/mail/webui/`: the `mail/email` sidebar
  panel (between Meetings and Memories) and a message modal with the `mailPanel` store,
  served by `GET /api/ext/mail/accounts`, `GET /api/ext/mail/recent` and
  `GET /api/ext/mail/message`. Settings > Email stays the place for account setup and
  OAuth; the panel reads and opens mail. `mailPanel.errorText()` formats a total-failure
  `{accounts: [...]}` payload as `account: error` entries instead of raw JSON; top-level
  messages are unchanged.
- The meetings module (`modules/meetings/`) uses the same extension system: its
  `chat/header.html` and `chat/index.html` fill upstream's `right` and `above_input_bar`
  slots, its `assets/js/meets.js` registers the `meets` store on `alpine:init`, and its
  JSON session routes live at `/api/ext/meetings/session/*`. The multipart audio routes
  stay in `channels/webui/routes/meetings.py`; session ownership is shared through
  `core.stt`. With the module or its WebUI extension off there is no `meets` store: core UI
  that touches it uses `ui.meetingActive` or a `meetings_enabled` template flag. That flag
  and all meeting routes check the same effective module/extension state.
  The global "Record a meeting" header button is removed; start a meeting from the
  Meetings module panel (`meetings/meetings`), which has Start meeting and a list of
  past meeting chats: every chat in the Meetings category, paged 50 at a time, including
  meetings from before the `meeting_room` flag existed (they have no metadata). A load
  started during another wins over it. Start is disabled while `api.voice_enabled` is
  off, and the module docstring points to that panel. This reverses the earlier
  2026-12-04 decision to keep a Meetings tab in core. The header's "Start new meeting"
  button inside a meeting room remains.
- Tests that load `channels/webui/channel.py` from its file, or a module with WebUI
  routes, need the repo root on `sys.path`: they import `channels.webui.*`, as upstream
  does.
- Alpine 3.15 treats `:disabled="undefined"` as disabled; coerce with `!!`.
- Alpine runs a store's `init()` when `Alpine.store()` registers it, and `init.js`
  calls several again in the order it needs. `initOnce` in `init.js` makes each run
  once: later calls get the first call's promise.
- The instance's voice setup is the same for every user. The chat UI reads it from
  `/api/system/data`: `tts_available`, `stt_available`, `voice_preview_style` and
  `stt_diarize_meetings`. Never read it from `$store.settings`: a non-admin's
  `/api/settings/load` has no `modules` and only `show_unsafe_settings` and
  `voice_preview_style` from `channels` (`_WEBUI_PUBLIC_KEYS`). Reading it there
  turned meeting diarization off for regular users. The speech server URLs never reach
  the browser; only whether they are set. `system.js` seeds only the user's own `api`
  voice values into the settings store, and a settings save reloads system data.
- Settings saves post only the values changed since the panel loaded (`diffForBackend` in
  `js/processors/settings_flatten.js`), and module/channel on/off changes as `toggles`
  (enable/disable names), never whole lists. `/api/settings/save` re-reads `config.yml`,
  refuses to save if it reads back without `modules`/`channels`, then deep-merges. Posting
  the whole snapshot let a panel open on another tab or device revert other settings.
  Covered by `tests/test_settings_diff.js` and `tests/test_settings_save.py`.
- Chat changes reach the user's other tabs and devices, as upstream's chat ops tell
  every client, but only that user's sockets. `/api/chat/new` sends `chat_switched`,
  rename and move send `chat_metadata_updated` with `title`/`category`, and delete
  sends it with `deleted`, plus `chat_switched` when the open chat was deleted. Each
  carries `origin` from the `X-Client-Id` header (`simpleApiPost` sends it), so the tab
  that made the change skips the echo. Other tabs reload their list and fire a
  `chats-changed` window event, which the Check-ins and Meetings panels reload on.
  Covered by `tests/test_chat_sync.py` and `tests/test_run_store.js`.

## Scheduled jobs

- The engine is core: `core/scheduler.py`, `manager.scheduler`, started after channels.
  `modules/scheduler/module.py` is only the AI tools and settings. Jobs live in
  `data/{owner}/scheduled_jobs.json` (owner None = global `data/`). Old `schedule.json`
  files from the previous scheduler are ignored.
- Kinds: `reminder` (text delivered as is, no AI), `task` (an AI run), `handler` (a
  registered Python callback, `scheduler.register(name, fn)`, for features like Check-ins).
  Times are the owner's timezone; missed repeating runs only run within
  `missed_run_grace_minutes`, missed one-offs always run.
- Active hours (fork): an `every` schedule may have `window: {from, to}` and `days`, so
  "every 2 hours from 07:00 to 21:00 on weekdays" is one job. It runs at `from` on each
  of `days`, then every interval up to and including `to`, and is quiet the rest of the
  day (`to` <= `from` ends the next day; `start` is unused). Intervals under a day only.
  The AI sets it with `from_time`/`until_time` (`scheduler_update_job` keeps a job's hours
  on a new interval; `from_time="off"` drops them); the job form has "only between set
  hours" under "every", with the day chips, and the preview lists the day's run times
  (`window_times()`). An interval with days but no hours is refused, not ignored.
- WebUI delivery: one-offs answer in the chat they were asked in; repeating jobs get
  their own chat in the "Check-ins" category (`core.scheduler.CHECKINS_CATEGORY`,
  `metadata.scheduled_job`). Tasks go through `start_stream`, so they are normal per-chat
  runs. Results set `metadata.unread`; opening the chat clears it. The strip on a job's
  chat and the welcome chat use core's `/api/schedule*` (they work with the module off).
- The scheduler module's Check-ins panel (`scheduler/check-ins`, `/api/ext/scheduler/*`)
  shows job cards with unread dots and open-chat actions, an Earlier list for welcome
  and deleted-job chats, and the welcome switch at the bottom. It adds, edits, pauses,
  runs and deletes the user's jobs through the engine, so `max_jobs_per_user`,
  `allow_recurring_jobs` and the owner's timezone apply. Jobs made there have
  `chat_id=None` (a Check-ins chat of their own); a one-off made repeating leaves the
  chat it was asked in. Saving without changing the schedule keeps its timing. A job
  keeps its kind; `handler` jobs (calendar reminders) can only be paused, run or deleted.
  The core sends `schedule_updated` over the websocket, and `websockets.js` passes it on
  as a `schedule-updated` window event for the panel. It also sends
  `chat-unread-updated` when a chat's unread state changes or a job makes a chat. The
  panel reloads on both, and each time its tab is shown. It lists every Check-ins chat
  (all pages), so a job's dot doesn't depend on its chat being among the newest. The
  open chat never shows a dot. Each card has one status line (`.sched-status` pill plus
  the result's first 140 characters); a card with no chat yet opens Edit. Recent lists
  the run log (`runs`), each entry opening its chat unless the chat was deleted. The form
  puts Once / Repeats first, picks days with chips, shows the next run before Save
  (`preview`, nothing saved) and has Save & run now for tasks. Starter chips (`starters`,
  the same examples as `_welcome_text()`) show in the empty panel and at the top of the New
  job form: a "Morning brief" (mail and/or calendar) and, with mail and repeating jobs on,
  an "Inbox watch" every 3 hours from 08:00 to 20:00 that stays quiet unless something
  needs the user. They
  are ordinary jobs, never a hidden proactive loop. "Pause repeating check-ins"
  (`pause_all` / `paused_all` routes, `Scheduler.pause_all()`, kept in `checkins.json`)
  pauses every repeating job (one-off reminders still run, module jobs are left alone) and
  turning it off resumes only the jobs it paused. The AI changes a job with
  `scheduler_update_job` (text, title, schedule; a new time keeps a repeating job's days,
  and a one-off made repeating gets its own chat), like the panel's Edit.
- Run log (fork): `data/{owner}/scheduled_runs.json` (`RUNS_FILE`, explicit path, last
  `MAX_RUNS` 30, not written under `--tmp`), one entry per run with its own ULID, `job_id`,
  title, time, status, chat id and excerpt. Statuses: running, still running, done,
  quiet, error, skipped, needs approval, approved, denied, expired, cancelled. A run that
  outlasts `RUN_WAIT_SECONDS` is "still running" and gets its real result from the run's
  `on_done` (`Scheduler.finish_run()`), also after a one-off was removed. Excerpts stay
  out of `on_system_prompt`.
- Quiet outcome: the task instruction tells the AI to reply exactly `NOTHING_NEW`
  (`QUIET_REPLY`) when nothing is worth the user's attention. The run is still written to
  the chat (as a note, `_metadata.quiet`) and the run log as `quiet`, but sets no unread
  dot and notifies nobody. Errors are never quiet.
- Notifications: a scheduled result reaches the WebUI as a `scheduled_result` websocket
  message (with the excerpt) for that user only. The page shows a `#ui-notice` toast with
  Open (Review for an approval) when the chat isn't on screen; only the toast may show the
  excerpt. Browser notifications and Web Push show the job title and status, never the
  excerpt (someone near the screen can read them), tagged with the run id so tabs replace
  each other. The Check-ins panel's notification control asks permission from a click and
  explains unsupported cases (iOS: only an app added to the Home Screen).
- Check-ins welcome: each WebUI user gets a "Welcome to Check-ins" chat on page load
  (`POST /api/schedule/welcome`, `Webui.checkins_welcome`), text from
  `modules/scheduler/module.py` `_welcome_text()` based on the enabled modules. State is
  `data/{owner}/checkins.json`; deleting the chat or the Check-ins panel's switch
  dismisses it for good (until switched back on). The switch asks before it deletes
  the chat. Deleting the welcome chat calls `schedule.chatDeleted()`, which makes the
  welcome request at once, so the switch shows off and "open" never opens a deleted
  chat. `checkins_welcome` holds a per-user lock, so two tabs loading at once make one
  welcome chat. Categories only exist while they have
  chats, so a new repeating job brings Check-ins back without the welcome. Admins can
  turn it off for everyone with the scheduler module's `checkins_welcome` setting.
- The WebUI sidebar is upstream's shell (`templates/sidebar.html`: `.sidebar-shell`, a
  `.sidebar-tabbar` of `.sidebar-tab`s with Settings at the bottom, and the active tab's
  panel; see UPSTREAM_PARITY.md step 4). Chats (`ui.sidebarTab === ''`) is the only core
  chat-list tab; Check-ins (`scheduler/check-ins`), Meetings (`meetings/meetings`),
  Calendar, Email, Memories, Docs and Terminal (`shell/terminal`) are module tabs from
  `<module>/webui/templates/sidebars/`. Tab order is Chats, Check-ins, Meetings,
  Calendar, Email, Memories, Docs, Terminal, Settings; Settings remains the footer. Chats lists
  General and the user's categories, picked from the menu at its top. A reserved
  category is a panel only while its tab is rendered (`chat._panelShown`,
  `ui.hasChatPanel`). With the scheduler or meetings module (or its WebUI extension)
  off, its tab is absent and Check-ins or Meetings is listed in the Chats menu like
  any category, with its own icon. Its unread results count on the Chats tab, and a
  new chat started there goes to General (`newChatCategory`). `ui.followChatPanel()`
  never selects a tab that isn't rendered. Explicit opens follow the chat's rendered
  tab. `reloadChat()` defaults to `follow: false`, because all its callers are
  websocket background reloads (reconnect, sync, `stream_complete`,
  `user_message_added`), so they leave the sidebar where the user put it. On page load
  the current chat moves the sidebar only while a chat list is showing
  (`ui.showsChatList()`), so a saved Calendar or Email tab stays. A failed
  `/api/chat/current` still loads the list.
  Pinned chats (fork-only) sit in a Pinned section above the date headings, showing
  the selected category's pins in the user's order. A chat's `pinned` field is its
  position (`Chat.set_pinned()`); unpinned chats have no such field. The Chats panel
  asks for pages with `exclude_pinned=1`, and `/api/chats/summary` sends the category's
  pinned chats whole, so a pin on a later page still shows. The Check-ins and Meetings
  panels ask without the flag. Each row's hover actions have a pin button next to the
  menu, and pinned rows keep a filled pin badge. On touch, only pinned rows show the
  button. The row menu also has Pin/Unpin and Move up/down. With a mouse or pen
  (`canDragChats()`; never on touch, where a long press would start a drag), pinned rows
  can be dragged into order, and any other row dropped on a pinned one is pinned at that
  spot. There is deliberately no "Drop to pin" zone: the user found it annoying, because
  it pushed the list down on every drag. The chat window's upload overlay ignores a
  dragged chat row. A pinned chat moved to another category goes last among that category's pins.
  `/api/chats?exclude_pinned=1` also returns `pinned`, so the sidebar's fallback when the
  summary fails keeps the pins. Routes: `/api/chat/pin/{id}` (body `{"pinned": bool}`)
  and `/api/chats/pinned/order`, both CSRF-checked. Look chats up with `listedChat()`,
  not `visibleChats`. Tests: `tests/test_pinned_chats.py`, `node tests\test_pinned_chats.js`.
  Date headings in Chats can be folded. A folded heading still shows the open chat and
  chats with an unread result (`chatShownInGroup`). Weekday headings are keyed by date
  (`day-<date>`), so a folded Wednesday stays folded on the following days.
  Check-ins and Meetings remain reserved storage categories: `core.chat.MEETINGS_CATEGORY`
  must match `MEETINGS_CATEGORY` in the meetings module's `webui/assets/js/meets.js`,
  and `category_allowed()` in `channels/webui/channel.py` plus `BUILT_IN_CATEGORIES` in
  `js/stores/chat.js` are unchanged. `MEETING_CUTOFF` is unchanged too. Reserved
  categories take only their own kind of chat: Meetings takes `meeting_room` chats,
  Check-ins takes `scheduled_job` and `checkins_welcome` chats. Their names, in any
  capitalisation, can't be used for a user's category. A chat can leave its reserved
  category and come back: the move menu offers it even while it's empty.
  Ending a meeting room makes it a plain chat that can't go back into Meetings.
  `/api/chats/categories/create` refuses any capitalisation of General, Check-ins or
  Meetings, and `/api/chat/category/*` refuses an empty name rather than reading it as
  General (`tests/test_chat_categories.py`). A double click on new chat makes one chat:
  a call while one is in flight waits for it.
  Meetings has no welcome chat. A meeting that fails to start deletes the empty chat it
  made (`meets.js` `_madeChatId`), and moving the last chat out of the category you're
  viewing follows the chat to its new category. Clicking the active tab folds the panel
  away on desktop (`ui.sidebarCollapsed`, leaving the 38px tab bar); `ui.sidebarWidth` is
  the whole sidebar's width, dragged from `.sidebar-resizer` (in `index.html`). Tab,
  collapse and width are kept in localStorage. On phones the tab bar sits at the top of
  the slide-over sidebar (`min(88vw, 360px)`; `responsive.css` lifts sidebar.css's 288px
  cap), and tabs that don't fit scroll, with a fade at the clipped edge
  (`more-before`/`more-after`); `components/sidebar_swipe.js` (upstream's) opens and closes it
  with an edge swipe. Mobile chat rows and global-search results also use
  `ui.closeSidebar()` instead of assigning `showSidebar`, so the Android back gesture
  closes the sidebar. `ui._updateViewportHeight()` holds the resting height while the
  composer keyboard is open but follows the current `innerHeight` once it closes, so a
  desktop-to-mobile resize shrinks the layout again.
- Approvals (fork, scheduled runs only): the scheduler's admin setting `approval_policy`
  (module -> `allow` / `ask` / `block`) replaced `blocked_modules`
  (`core.config.migrate_blocked_modules()` converts a saved list before the schema sync:
  the old default becomes the new default, an admin's own list becomes `block`). Default:
  `ask` for host_shell, shell, file_manager, http and scheduler; other modules `allow`,
  except tools flagged `approval=True`, which ask. Anything but exactly those three words
  (a typo, a wrong type) counts as `ask`, and a policy that isn't a map makes everything
  ask. `block` is admin-only and nothing overrides it: those modules are left out of
  `tools_load` and refused (`ExecutionContext.blocked_modules`, `call_rejection()`); `ask`
  tools stay offered, so the tools list doesn't change.
  One gate, `ToolLoader.decide_call()`, runs before execution in `core/toolcalls.py` and
  in `tools_call()` (after the argument check), on the inner tool, never on `tools_load`.
  It answers `allow` unless the run's `ExecutionContext.approvals` holds a
  `core.scheduler.RunPolicy`, which only scheduled runs (and their follow-ups) have:
  normal chats never ask, and no approval path may be added to them. A failing check asks.
  Only where someone can answer (`Channel.can_ask_approval(owner)`: the WebUI, for a user,
  or any job while login is off): elsewhere (Telegram, Discord, Matrix, ntfy, CLI, or a job
  with no user while login is on) the old rules apply, `ask` modules are turned off like
  `block` and flagged tools run, so nothing parks a request nobody can see.
  A call that asks parks the run (`Scheduler.park()`): it gets a tool result saying it is
  waiting for the user's OK and hasn't run, later calls in the same message say they weren't
  run, the run ends as `needs approval`, the request is saved in
  `data/{owner}/scheduled_approvals.json` (the whole call, a snapshot of the job), the
  owner's lock is released, the run count isn't raised and a one-off isn't deleted. It
  expires at the job's next run or after a day (`APPROVAL_TTL_SECONDS`), saying so in the
  chat with a dot (status `expired` on the asking run, so its notification replaces the
  "Needs your OK" one), and survives a restart. A run counted when the scheduler stopped
  waiting for it (`still running`) marks its request `counted`, so the chain never
  counts twice. Pausing or deleting the job cancels it. There is
  Allow and Deny only (`POST /api/schedule/approvals/{id}`, CSRF-checked, owner from the
  session, single use); the AI can never approve. Allow only records the decision and
  starts a follow-up run (new run id, no `next_run` change), whose first step runs the
  stored call inside that run's own `ExecutionContext`, before any model request; its
  result goes into the history as a tool call and result (so it stays outside content for
  memory). That first step is its own task: Stop and deleting the chat cancel it and wait,
  and the call still gets a "stopped" result. The request is marked `call_started` before
  the call and `call_done` after: after a restart a started call never runs again (its
  call, saved as `approved_call_id`, gets a result and the AI is told it may have run),
  and an allowed call that hadn't started runs only before the request's expiry. Deny starts a follow-up saying the user declined. The follow-up's own message
  is `_metadata.approval_followup`: the memory module doesn't count it as the user
  speaking, and the reasoning strip doesn't count it as a new loop.
  The chat shows the request as the tool-call card in the reply's steps (amber, "Needs your
  OK", the whole call with long values behind "show all", Allow/Deny, when it expires,
  then the decision). The Check-ins card and tab get an amber dot (`var(--important)`).
  On reconnect the page reloads `/api/schedule` (approvals included), since the parked run
  has ended. "Always allow for this job" (unticked by default, repeating jobs only, never
  shell, host_shell or file_manager) saves a standing approval on the job for one tool (for
  http, one method and host: `standing_scope()`); the card lists them with a revoke
  (`/api/ext/scheduler/revoke_standing`), and changing the job's instruction text drops
  them. The run log records approved, denied, expired, cancelled and standing use. Tests:
  `tests/test_scheduler.py` (`ApprovalTests`), `tests/test_tool_bridge.py`
  (`ApprovalGateTest`), `tests/test_schedule_approval_routes.py`,
  `node tests\test_scheduled_approvals.js`.
- Calendar reminders are one-off `calendar` handler jobs; the event keeps the job id in
  `reminder_job`. Edit/delete move or remove the job; on startup, events without one get
  one, and an event whose job was deleted in the Check-ins panel has its reminder turned
  off.
- iCloud calendar: each user connects their own Apple ID with an app-specific password
  in the sidebar's Calendar tab (its account modal, `/api/ext/calendar/account*`). It's
  stored by hand in `data/{owner}/calendar_accounts.json`, never seeded to new users.
  `calendar_add_reminder` writes the event over CalDAV: no time gives an all-day event
  with a 9 AM alert, a time gives a timed event alerting as it starts. The local copy
  keeps `remote` and `notify: False`, so there's no scheduler reminder and the phone
  alerts. Edit/delete change the iCloud copy too. Without a connected calendar the tool
  tells the AI to use a scheduled reminder. While a calendar (iCloud or Outlook) is
  connected, `calendar_add_event` writes there too, as `calendar_add_reminder` with a time
  (`_add_to_connected()`): the AI often picked it for "add an event", and the event stayed
  in the local calendar, never reaching the phone. Its `should_notify`/`notify_channel`
  only apply without one, and an Outlook calendar that can't be reached is an error, not
  a local event. `CalDavClient` uses `requests` (no new
  dependency) and only ever sends credentials to `https://*.icloud.com`.
- Outlook calendar: the alternative to iCloud (one connected calendar at a time; connecting
  one deletes the other's entry). It uses an Outlook account from Settings > Email: the
  calendar module calls `mail._microsoft_api()` / `_microsoft_accounts()` and never holds
  tokens. Graph can't alert partway through an all-day event, so a dayless reminder is a
  9:00 event shown as free. Remote events carry `remote.provider` (missing = iCloud).
- Reading the connected calendar: the Calendar tab, the system prompt, `read_calendar_range`
  and `/calendar` all go through `_calendar_events()`, which reads every calendar in the
  account live (iCloud: a CalDAV `REPORT` with a time range; Outlook: Graph's
  `calendarView` through the mail module) and merges the local events. Events made in the
  user's own calendar are read only (`editable: false`, no id in the prompt). A reminder
  made here is matched by its iCloud UID or Outlook id and shows as the calendar has it; one
  deleted there is hidden once its calendar was read. A calendar that can't be read is
  reported (`upcoming` answers `{events, errors}`), and the local copies still show. Reads
  are kept `REMOTE_CACHE_SECONDS` per user and range (one read in flight is shared), dropped
  when the user changes the calendar from here, and the tab's refresh sends `fresh=1`; the
  system prompt waits at most `PROMPT_WAIT_SECONDS`. iCloud is asked to expand repeating
  events (`<c:expand>`); when a server sends the rule instead, `ics_occurrences()` follows
  DAILY/WEEKLY/MONTHLY/YEARLY rules with INTERVAL, COUNT, UNTIL, BYDAY, BYMONTHDAY, BYMONTH,
  EXDATE, RDATE and moved occurrences, and shows only the first time of any other rule. No
  iCalendar library is used.

## Web Push

- `modules/webpush/` (fork, `pywebpush` dependency) sends Check-ins results to the user's
  devices with the app closed. Core has only the generic `push` and `notificationclick`
  handlers in `channels/webui/sw.js`; the module hears results through
  `on_scheduled_result` (done, failed, skipped, needs your OK, and expired, which replaces
  the OK request on the lock screen; the OK request is sent `Urgency: high`).
- The server's VAPID key pair is one global file, `data/webpush_vapid.json`, made on first
  use; only the public key reaches the browser, and an unreadable file is an error, never
  replaced (that would orphan every subscription). Each user's devices are
  `data/{username}/webpush_subscriptions.json`, built by hand, never `user_storage()`, at
  most 20 (the oldest goes).
- Routes `/api/ext/webpush/status|subscribe|remove|test`. A subscription is accepted only
  for a known push service over https on port 443 (FCM, Mozilla, Apple, Windows:
  `push_host_allowed()`), so the server never posts to an address a user chose. A 404 or
  410 from the push service removes the device; other failures log the host and the error
  type only, never the endpoint or the error text (it quotes the URL, which works as a
  credential). Devices are pushed at once (`asyncio.gather`).
- The payload is the job title and status, `tag` (the run id) and `chat_id`, never the
  result. The `contact` setting is the VAPID `sub` (mailto: or https:).
- `webpush.js` (the `webpush` store) follows the notifications switch and permission:
  on, it subscribes with the server's key (again if the key changed) and saves it; off,
  it removes it on the server and unsubscribes. A browser subscription saved by another
  user of the same browser (`localStorage` `webpush_owner`) is dropped first. Deleting a
  user forgets their devices.
- `sw.js` skips the notification while an app window is focused and visible (the page
  shows its own), except in Apple browsers, which require one for every push. A click
  focuses an open app tab and posts `notification-click` (the page opens the chat), or
  opens `/?open_chat=<id>`, which `init.js` opens and removes from the address bar.
  `sw.js`, `manifest.json`, the icons and `favicon.ico` need no login (upstream's
  `sw_paths`): the browser fetches the manifest without cookies, and iOS sends push only to
  an installed app (iOS 16.4+).
- Tests: `tests/test_webpush_module.py` (fake `pywebpush`, real keys),
  `node tests\test_webpush.js` (store and service worker),
  `node tests\test_scheduled_notifications.js` (toast and browser notifications). Checked
  live 2026-12-16 in Chromium against the real FCM service (subscribe, encrypted delivery,
  the worker's push event, `?open_chat=`); not yet on a phone, an installed iOS app or with
  the browser closed.

## MCP (GitHub, Linear, monday.com and other MCP servers)

- `modules/mcp/` is upstream's module rewritten per user (UPSTREAM_PARITY.md "Keep ours").
  Every server is on one page, Settings > Connections (`webui/templates/modals/settings/`, the
  `buttons`, `settings_page` and fork `mobile_buttons` slots; `$store.mcpConnections`). Rows are
  grouped Needs attention (a sign-in that ran out), Connected and Available, each with one
  Connect button (a sign-in popup, or the key form opening in place) and a `⋯` menu. GitHub,
  Linear and monday.com (`KNOWN_SERVICES`) are listed for everyone; an admin can hide one
  (users' keys and sign-ins stay). Admins add servers on the same page: paste the address,
  Check (`/api/ext/mcp/probe`) tries it without signing in and answers `none`, `signin` (a 401
  and a sign-in service with a registration endpoint, found from the server's protected-resource
  metadata) or `key`; then name it and add it (`add`; "Add and sign in" opens the popup inside
  the click). Added servers are in `data/mcp_servers.json` (global instance setup, no secrets:
  a key header holds `{token}`, shown as `{key}`), changed with `edit` and removed with
  `delete`; a new address or a removed server takes everyone's keys, sign-ins and tool lists
  for it (`_forget_everywhere`). Names never take a built-in's (hidden or not). These routes
  and `admin` are `admin_only`; the page asks `admin` only for an admin (`data-user-role`).
  Only programs run on the host stay a module setting (`stdio`: `[name] NAME=value command
  args`, `{token}` for each user's key). Users' routes: `/api/ext/mcp/servers|key|test|remove`.
  Keys are in `data/{owner}/mcp_accounts.json`, built by hand and never seeded; a key is tried
  (connect and list tools) before it's saved, never comes back out, is blanked from errors, and
  is only sent where it was saved for (`target`: the server's URL, or its program); a sign-in
  only to its URL. Keys only go over https or to a loopback host (`_remote_cfg`). Any change to
  the setup rebuilds the servers, closes changed connections and calls
  `core.chat.refresh_system_prompts()` (`_reconfigure`).
- Each user has their own connection per server (`_conns[(owner, server)]`, one task owning
  the SDK's anyio scopes, opened on first use, closed after `idle_minutes`, on user delete
  and on shutdown), and their own stored tool list (`mcp_tools.json`, keyed by the entry's
  `fingerprint`, so a changed entry hides the old list). `user_tools()` builds
  `mcp_<server>_<tool>` entries grouped as `mcp_<server>`; a call checks the entry's owner
  is the current user. A new connection lists the tools again in the background, and the
  system prompt build lists a usable server that has no list yet (waiting at most
  `PROMPT_WAIT_SECONDS`). The prompt never says a server can't be reached: that would be
  frozen into the chat's snapshot. A listing the same as the stored one writes nothing.
- `read_only` (default on) offers only tools with `readOnlyHint`. MCP results are outside
  content for the memory module (`OUTSIDE_CONTENT_MODULES`). Results over 100,000
  characters are cut; image blocks go through `Module.result(images=...)`.
- The SDK (`mcp>=2,<3`, `httpx2`) reports an HTTP 401 only as "Server returned an error
  response": a response hook on the HTTP client keeps the status (`conn["http_status"]`),
  so a refused key says so.
- Built-in services get their URL, `Authorization: Bearer {token}` and, for GitHub,
  `X-MCP-Toolsets: pull_requests,repos` plus `X-MCP-Readonly: true` while `read_only` is on.
  Each has a `description`, `key_help` and `key_url` (the key form's "Create a key on ..."
  link). Admins see setup problems on the page (`admin`'s `problems`); errors name a stdio entry
  by its place, never its text. An HTTP error shows what the service said (GitHub answers 400
  "Authorization header is badly formatted" for a key not shaped like a token, 401 for a wrong
  one); a 401 from a server set up as needing no sign-in says an admin can change that.
  Checked against the real GitHub and Linear servers with made-up keys (2026-12-15), not yet
  with real ones. The page was checked live 2026-12-15 as an admin and a regular user against
  local servers (adding a sign-in server signs the admin in from the popup; adding a key server
  opens the key form; hide, show and edit; a regular user sees no admin controls and none of
  the admin's connections, and connects their own key).
- Browser sign-in (OAuth, fork): a server set up for it (Linear and monday.com from
  `KNOWN_SERVICES` `signin`, or one added as "they sign in"; GitHub's server refuses
  self-registration, so it stays key-only) has Connect open the sign-in popup. `/api/ext/mcp/signin`
  runs the SDK's `OAuthClientProvider` (discovery, OpenLumara registering itself, PKCE) in a
  task that stops at the service's sign-in page and answers its address; the popup (a tab in
  an installed app) comes back to `/api/ext/mcp/callback`, which takes only a state started by
  the same logged-in user within `SIGNIN_TTL`, trades the code, lists the tools and only then
  saves `{"signin": {...}}` in the user's `mcp_accounts.json` (tokens, expiry, the client it
  registered as, the server URL, the return address, and the service's sign-in metadata). A key
  and a sign-in replace each other. The return address is the page's own origin and must be
  https (or loopback). Connections use `_SignInAuth`, which restores the expiry and metadata the
  SDK would otherwise lose at a restart (it refreshed at the MCP server's own origin, wrong for
  monday.com's `auth.monday.com`); a token that can't be refreshed marks the sign-in `expired`
  ("Reconnect") instead of starting a new one. The return page needs the extension-route
  pass-through for a ready-made response (`routes/ext.py`, fork). Checked live 2026-12-15 against
  a local OAuth service (sign-in in the popup, the real AI using it, refresh in place and after a
  restart, a second user seeing none of it) and the real Linear and monday.com sign-in pages,
  not yet with a real account.
- Tests: `tests/test_mcp_module.py` (fake SDK; `SetupTest` and `AdminTest` for the setup and the
  admin routes, `SignInTest` with a fake OAuth provider),
  `tests/test_tool_bridge.py` `UserToolsTest` (the core hook) and
  `tests/test_webui_extensions.py` `test_a_route_can_answer_with_a_page`.

## Mail

- `modules/mail/module.py`: Gmail and other mailboxes over IMAP; Outlook (`provider: outlook`,
  `auth: microsoft`) over Microsoft Graph only, with no password route. The admin's
  Entra app (client id, secret, optional tenant) is `data/mail_microsoft_client.json`,
  like the Google client; sign-in is auth code + PKCE via `/api/mail/microsoft/*`. It asks
  for `Calendars.ReadWrite` too when the calendar module is on; accounts keep their
  granted `scopes`. Outlook message ids are `{account}|outlook|{graph immutable id}`.
  Tokens only go to `login.microsoftonline.com` and `graph.microsoft.com`
  (`_microsoft_url`); tests replace `mail._microsoft_send`.
- The Email panel calls thin GET wrappers around `_panel_accounts`, `check_inbox` and
  `read_email`, never raw account, token or Graph helpers.
- A task's `last_status` is `error: ...` when the AI run fails (WebUI: the run entry's
  `error`; other channels: `send()` replies flagged `_error`).
- Stored times are always UTC (`_parse_time`): jobs are ordered by their `next_run` text.

## Tests

- `tests/test_mcp_module.py`: the MCP module, per-user keys, connections and tools.
- Check-ins approvals, results and push: `tests/test_scheduler.py` (run log, quiet runs,
  `ApprovalTests`), `tests/test_schedule_approval_routes.py`, `tests/test_tool_bridge.py`
  (`ApprovalGateTest`), `tests/test_webpush_module.py`, and the JS
  `node tests\test_scheduled_approvals.js`, `node tests\test_scheduled_notifications.js`,
  `node tests\test_webpush.js`.
- Module-panel route tests: `tests/test_memory_module.py`, `tests/test_scheduler.py`
  (calendar, Check-ins and its new panel cases), `tests/test_docs_module.py`,
  `tests/test_mail_panel_routes.py` and `tests/test_webui_extensions.py` (tabs).
- `tests/test_memory_store.py` and `tests/test_memory_module.py` open stores with
  `CONNECTION_PRAGMAS` swapped for a memory journal and no disk sync (the sync on every
  commit was most of their run time); one store test checks the real settings. A test
  that waits uses an event, with a long `wait_for` only as a hang guard, never a sleep.
- stdlib `unittest`; run each Python test file in its own process, e.g.
  `venv\Scripts\python tests\test_stt.py`. Do not use `unittest discover`: files inject
  fake `core` modules into `sys.modules` at import time and collide across files.
- Tests load a module from its folder (`modules/<name>/module.py`). With a fake `core`, the
  folder loader isn't installed, so `import modules.http` finds an empty namespace
  package: load it with a helper like `_load_module()` in `tests/test_web_modules.py`.
- JS tests are standalone and not discovered by unittest:
  `node tests\test_artifact_store.js`, `node tests\test_sidebar_panels.js`,
  `node tests\test_sidebar_list_cards.js` (panels share the Chats card class; the bundled
  docs tree doesn't), `node tests\test_checkins_panel.js`, `node tests\test_meetings_panel.js`,
  `node tests\test_mail_panel.js`, `node tests\test_docs_panel.js` (action errors survive the
  list reload, card clicks, the PDF viewer), `node tests\test_calendar_panel.js` (connected calendar's
  events, read only, ongoing events), `node tests\test_startup_requests.js`,
  `node tests\test_checkins_welcome.js`, `node tests\test_service_worker_cache.js`,
  `node tests\test_pinned_chats.js`, `node tests\test_turn_steps.js` (context summaries as steps) and
  `node tests\test_restart_reload.js` (restarting from Settings: the request dying with the server isn't an
  error, the page reloads once the server is back, and a failed restart sends
  `restart_failed`, which clears the overlay; `tests/test_restart_route.py` covers the route),
  `node tests\test_history_scroll.js` (older turns appearing above the view keep the
  turn in view in place; each reply is laid out once, `cv-measure` + `layoutOnce`,
  before `content-visibility: auto` may skip it).
  The sidebar suite covers rendered-tab following, background reloads, mobile close,
  viewport height, the single initial chat-summary request, the page-load freeze with
  overlapping reloads, module-off categories, folded date groups, the new-chat
  double click and keeping an opened chat at the bottom while its turns are measured
  (`ui.pinToBottom`). Check-ins covers unread dots across pages, the open chat, Earlier
  rows, touch/focus actions, action errors and reloads. The welcome test covers the
  switch's confirm and a deleted welcome chat. Meetings covers the full category list,
  paging, overlapping loads, the voice-off Start button and the docstring. Mail covers
  error text and keeping "all accounts". Startup covers deduped system/version fetches,
  voice values kept in system data, a failed version check and one `init()` per store.
  The service worker test covers never caching a redirect to the login page.
  Meeting regressions:
  `node tests\test_meeting_recording.js` (stop latch, recorder flush before mic release,
  mic-only capture, failed-start chat cleanup) and
  `venv\Scripts\python tests\test_meeting_session_owner.py` (per-user sessions).
- WebUI regression additions: `tests/test_settings_save.py` covers an extension toggle
  refreshing the asset version, `tests/test_webui_extensions.py` covers sidebar tab
  order, versioned extension URLs, precache entries and service-worker coverage, and
  `tests/test_webui_backend_split.py` covers the canonical file layout, route inventory,
  `register(app, channel)` groups and the lazy compatibility wrapper.
- `tests/test_diarization_host.py` is intended to boot `diarization_host/` in mock mode
  (`DIARIZE_MOCK=1`, no GPU/ffmpeg/models), but both that host and
  `core/diarization.py` are absent in this checkout; proxy/host tests fail at import.
- `tests/test_diarization_merge.js` is stale: it expects a removed
  `olDiagAssignSpeakers` helper. Current speaker labels come from the speech server.

## Prompt caching

- The inference server caches the prompt prefix, so anything that changes the start of a
  request makes it process the whole conversation again (measured on llama-server: one
  line added to the system prompt, or one tool added to `tools`, took reuse from ~6,200
  tokens to 0). Keep both stable within a chat.
- The system prompt is a snapshot per chat (`Chat.get_system_prompt()`, upstream
  `3bfb1004`), as the ChatGPT and Claude apps keep theirs for a conversation. It is built
  again only at a turn's first request (`new_turn=True`, passed only by
  `Channel._send_preprocess`), never mid-loop, and only when one of these changed since:
  the user's day (`Chat._today()`), saved settings or a module switched
  (`refresh_system_prompts()`, called by the WebUI settings routes and module toggles; a
  toggle changes the tools list anyway), the chat's character, or the user changing
  something outside the chat (`refresh_user_system_prompts(username)`: any write to a
  module panel route, `/api/ext/...`, and the Check-ins strip's `/api/schedule` actions,
  plus `memory_forget`). A rebuild that comes out the same costs the server nothing.
  Compression (once it worked; a failed one keeps it), `/clear` and deleting the chat drop it. What the AI changes itself
  (`docs_save`, `memory_remember`, a coder file) it already sees in the chat, so the
  snapshot catches up at the next day or compression; a rebuild between tool calls made the server process the whole
  conversation again on every call. Kept per chat id (one `Chat` serves all of a user's
  chats, and runs go on in several at once). Don't add other refresh calls. Keep module
  prompts stable: absolute dates, never "in 5 minutes" (upstream `817f85c4`), nothing
  that moves on its own (the scheduler lists jobs without their next run time), and no
  passing failures (the calendar's prompt falls back to its last good read,
  `_remote_events(stale_ok=True)`). Per-turn things go in `on_end_prompt()`. Check a
  caching change live by saving each request body and diffing consecutive ones (system
  message, `tools`, earlier messages): unit tests don't show it.
- The tools list never changes mid-chat (upstream's tool bridge, `b50f25d7` and after):
  with dynamic loading it is `tools_load`, `tools_call` and the preloaded modules' tools
  (`core.config.PRELOADED_MODULES`, docs included; `upgrade_default_values()` gives a saved
  list that is still the old default the new one). `tools_load(module_names)` returns
  schemas and adds nothing; the AI runs any enabled module's tool with
  `tools_call(name, params)`, `params` a JSON string, checked by `_preflight_args()`.
  Nothing is saved per chat. Fork changes: a bridged tool keeps its own
  `bypass_timeout` (`bridge_target()`), a tool called by name without the bridge still runs
  (`call_rejection()` refuses only unknown, disabled and blocked ones), and a scheduled
  run's blocked modules (`approval_policy` `block`) are refused by both meta tools, and its
  `ask` tools wait for the user's OK through `decide_call()`. The history keeps `tools_call` as
  the AI made it; anything that asks which tool ran uses `core.tool_loader.called_tool_name()`
  (the memory module's outside-content check does: a bridged `web_reader_read` result is
  outside content), and channels get `display_tool_call()` copies from `core/turns.py`
  and `display_call()`, so WebUI tool views see the real tool. `display_tool_call()` runs for every
  streamed token: it never uses `json_repair` on streamed arguments, and keeps them invalid JSON until
  they are complete (`artifact.js` takes only complete arguments). A module prompt's line about
  reaching its tools comes from `core.tool_loader.tools_hint(name)`.
  Tests: `tests/test_system_prompt_freeze.py`, `tests/test_tool_bridge.py`,
  `tests/test_config_retired_keys.py`.

## Reasoning in context

- `model.only_preserve_reasoning_for_current_agentic_loop` (on by default) takes the
  reasoning off tool-call messages before the newest user message and keeps it on the loop
  in progress (`strip_earlier_loop_reasoning()` in `core/context.py`). The boundary is
  found from the list being sent each time. Upstream keeps an `agentic_loop_start` marker
  set after each loop; here each run's execution reset it to -1, so `messages[:-1]` stripped
  the running loop's reasoning too. Don't bring the marker back. Many models skip thinking
  on easy steps after a tool result: a loop with reasoning only on its first step is the
  model, not a bug. A scheduled run's follow-up after the user's Allow or Deny
  (`_metadata.approval_followup`) isn't a boundary: the parked loop keeps its reasoning.
  Test: `tests/test_tool_bridge.py` `LoopReasoningTest`.

## Context compression

- Upstream's auto-compress (ledger in UPSTREAM_PARITY.md): once the untrimmed context
  passes `model.context_compression_threshold` (0.9 here, 0.7 upstream) of
  `api.max_context`, with `model.automatically_compress_context` on,
  `Context.compress()` adds a `SUMMARIZATION_CUTOFF` and a handoff summary. It runs in
  `Messages.add()` before a user message lands and in `toolcalls.process()` before each
  agentic-loop request; `/compress` calls the same method. Later summaries merge the
  previous one. The quoted active request is the incoming message (from `add()`), or
  the newest user message without a final reply; an answered one is never quoted, or
  the model summarizes it as still pending.
- A failed compression (fork; the AI unreachable, a blank summary, a request that can't
  fit, a stop) changes nothing: the chat, its system prompt snapshot and its measurement
  stay (`forget_system_prompt()` and the recount run only once the summary is in), so the
  server keeps its cache. Both automatic callers ask `Context.should_compress()` (the
  threshold, and not already failed in this turn): a failure is kept per chat as the turn
  it happened in (`_compress_failed`, `_turn_key()`: the index and text of the turn's user
  message, or of the one `add()` is about to add, passed as `pending`), so it is tried at
  most once per turn, and again at the next user message (or an edited one). Retrying
  before every request ran the `on_before_compress` hooks' AI requests at every
  agent-loop step. `/compress` always tries; a success clears the failure.
  `_compresses_before()` asks the same. The summary request fits with its prompt: its
  history is trimmed (`get(trim_mark="off", room=...)`) to leave room for the compress
  prompt (the previous summary and the active request are in it) and the reply
  (`SUMMARY_REPLY_SHARE`, a quarter of `api.max_context`, at most `api.max_output_tokens`,
  sent as the request's `max_completion_tokens`); it is sent without tools, so they take
  none (`with_tools=False`). When even that doesn't fit, nothing is sent and it counts as
  a failure. It fails the same way when the trim leaves none of the conversation
  (`get(report=...)`'s `history_kept` is 0, e.g. a long pasted request quoted in the
  prompt): a summary of nothing would cut the whole chat off. Tests: `tests/test_compress_token_usage.py` (`TestFailedCompression`,
  `TestSummaryRequestFits`).
- `apply_cutoff()` sends the summary as a user message marked `_metadata.summary`, and
  trimming never drops it. Without compression (off for a user, or failing), `get()`
  trims the oldest messages once the estimate passes `TRIM_AT_SHARE` (95%):
  `_fit_history()` cuts once down to `TRIM_TO_SHARE` (75%), at a turn's start, never past
  the question being answered (the start before that point instead, if it fits in 95% and
  the one after would keep under half of 75%: a long turn there would otherwise be lost
  whole), and keeps that start as the chat's `trim_from` (a history
  index; `_prepare()`'s `origins` map sent messages to it; a scheduled run's approval
  follow-up is never a cut). Later requests start there until the context is full again,
  so the server keeps its cache. Dropping the fewest that fit (`_trim_start`, now only the
  fallback for one turn too big for the context) moved the start at every tool call. Only
  the requests sent to the AI move or drop it (`get(trim_mark="move")`: the turn's first
  in `core/channel.py` and the agent loop's in `core/toolcalls.py`). `/history`,
  `/context`, `/status` and estimates only read it (the default `"read"`), and the
  summary request ignores it (`"off"`), so compression summarizes the dropped messages
  too, as far as they fit. The mark is used only while its message's fingerprint
  (`trim_check`: role, text and `_metadata.timestamp` as stored, other content parts by
  kind only; computed only for the message it checks or sets) still matches, since a
  delete can put another message at that index, and while the whole history is still
  over 75%. Otherwise it is dropped. `/clear` and compressing clear it. Results before it
  aren't sent, so `measured_tokens()` and `_shorten_batch()` don't count them as shortened.
  `measured_tokens()` does add an estimate of what the mark left out (`_trimmed_tokens()`),
  using the mark each measurement was taken with (`token_usage_trim`, like
  `token_usage_through`), so a mark moved since counts nothing twice. The estimate is kept
  per chat until the mark, the shortened results or a message's length before it changes.
  Compressing stores an estimate of the compressed context (`_estimated_tokens()`), never
  the old measurement. So the compression
  threshold, the context ring and `token_threshold`'s warning read the chat's size, not the
  75% a trim cut it to. The API's usage tokens reach channels as that size too
  (`core/channel.py`, `core/toolcalls.py`).
  Otherwise compression that failed once wouldn't be tried again for many turns, and with
  it off the warning would go quiet just as messages start being dropped. Tests: `tests/test_compress_token_usage.py` (`TestTrimMark`),
  `tests/test_chat_switch_hook.py` (`/clear`).
- No cap on the number of messages (fork): upstream's `api.max_messages` is retired
  (`RETIRED_KEYS`). It counted every entry, tool calls and results included, so a chat with
  tools passed 200 after about 17 questions, and its cut slid on every request: the server
  processed the whole chat again at each tool call (2026-12-22: 1-2 s replies became
  15-86 s). `max_context` and compression bound the context. Don't add a count cap back.
  Test: `tests/test_compress_token_usage.py` `test_no_cap_on_the_number_of_messages`.
- Fork additions (not upstream's):
  - Both settings below are in `core` (admin-only), not the per-user `model` section.
  - **Kept turns.** `compress()` keeps the newest `core.context_compression_keep_turns`
    turns (default 2) word for word, as many as fit in a quarter of `api.max_context`.
    A turn starts at a real user message. The oldest turn since the last cutoff is
    always summarized. The summary request covers only the older part
    (`get(history_end=...)`). The cutoff's `_metadata.keep` says how many messages
    before it `apply_cutoff()` puts back after the summary, and it never reaches past an
    earlier cutoff. An active request inside the kept turns isn't quoted.
  - **Shortened tool results.** With `core.shorten_old_tool_results` on, `_prepare()`
    sends long tool results (over 2,000 characters) as their first 1,000 characters
    plus a note. This applies only to results from turns before the newest real user
    message, and never to the newest 3 of those, so a task in progress keeps everything
    it read. Only results the AI is sent count (`context_ranges()`: after the last
    cutoff, or in its kept turns). The history keeps them whole. `measured_tokens()`
    corrects the API measurement for sent results shortened since it was taken.
    Shortening an earlier message costs the server's cache from that message on, so
    it happens in batches, as Anthropic's context editing does: only results before the
    chat's `shorten_through` mark are shortened, and `_shorten_batch()` moves the mark
    only at a turn's first request, once the context passes `SHORTEN_FROM_SHARE` (half)
    of `api.max_context` and the waiting results would save `SHORTEN_MIN_CHARS`. Each
    API measurement keeps the mark it was taken with (`token_usage_through`), so a batch
    comes off the measured size at once. The calendar's last-good fallback keeps events
    that overlap the range (one that began earlier and is still going on). Tests:
    `tests/test_compress_token_usage.py` (`TestShorteningBatches`).
  - **No /compress warning.** The `token_threshold` module adds its "warn the user, suggest
    `/compress`" prompt only while auto-compress is off (reading `measured_tokens()`, capped
    at 100%); with it on, compression is
    invisible (its 0.8 warning would otherwise fire before the 0.9 compression).
    Test: `tests/test_token_threshold.py`.
  - **Memory first.** `compress()` runs the `on_before_compress(chat_id, messages,
    metadata, cancel_token=...)` module hook and waits for it, and skips the summary if
    the run was stopped meanwhile. The memory module extracts from the chat there
    (`extract_before_compress`, under `auto_extract`). It passes the run's token to its
    AI requests and stops between chunks without marking the chat read. It skips the
    hook when an extraction is already running for that user. Tests:
    `tests/test_compress_token_usage.py`, `tests/test_memory_module.py`.
- Because the cutoff and summary can land before the user's message, `send_stream()`'s
  `user_message` token carries the message's index and the WebUI run takes it
  (`tests/test_webui_concurrent_runs.py`). Tests: `tests/test_compress_token_usage.py`,
  `tests/test_meeting_cutoff.py`.
- Size is upstream's API measurement: `core/api.py` reports `prompt_tokens`, and
  `record_api_usage()` stores it as the chat's `token_usage` with `token_usage_mark` (the
  message count it covered). `measured_tokens()` / `get_total_tokens()` add an estimate of
  later messages; mark 0 means an estimate, never a base. The threshold, the context ring
  (`token_usage` tokens and the chat-load payload) all read this, so the ring shows when
  compression will start. Write it with `Chat.set_token_usage()`.
- Display: `send_stream()` sends a `compressing` token before a message whose adding will
  compress (`_compresses_before()` mirrors the `add()` hook's checks), and the WebUI shows
  the message and "Compressing the context…" until it lands. Mid-reply, `process()` sends
  the size once tool results land (so the ring isn't a tool result behind the check),
  then `compressing` and a `summary` segment; the live reply shows the same line at its
  bottom, since an expanded steps row can push its header out of view. `core/turns.py` marks the message after a
  cutoff `_metadata.summary`, and `groupTurnSteps` shows summaries as a collapsed step,
  never as reply text; `turnReplyMessage()` keeps them out of copy and read aloud. Tests:
  `tests/test_turns_summary.py`, `node tests	est_turn_steps.js`.

## Audio and STT

- `core/stt.py` is remote-only: transcription goes to the speech server
  (`stt_whisper_server_url`, e.g. Parakeet or whisper.cpp) or, if unset, the main API's
  `/audio/transcriptions`. There is no on-device engine.
- `_server_url()` gives the global channel key
  `channels.settings.webui.stt_whisper_server_url` priority over per-user
  `api.voice_url`. A 501 usually means the wrong endpoint is being called.
- Dictation (`js/stores/voice.js`) transcribes the whole recording for the live caption
  and reuses that caption on stop when it covers everything said; meetings still
  commit VAD segments.
- Meeting mode is in `modules/meetings/webui/assets/js/meets.js` (a module script, store
  registered on `alpine:init`). It records the microphone only (`getUserMedia`); never
  add `getDisplayMedia` / screen sharing, it is not wanted. Its mic DSP keeps
  `echoCancellation` and `noiseSuppression` off for far-end room audio.
- Meeting diarization is server-side (`diarize=true` / meeting sessions), not in-process;
  no PyTorch is added to the core. `stt_diarize_meetings` is a meetings-module setting;
  `core.config.move_setting_keys()` migrates old `channels.settings.webui` values.
- Session start/finish/discard are JSON `/api/ext/meetings/*` routes; the multipart
  `/api/meeting/diarize` and `/api/meeting/session/{id}/audio` routes stay in the WebUI
  channel, both use `core.stt`'s owner registry, and all five are gated on the effective
  module/extension state. `core.config.move_setting_keys()` runs before schema sync so an
  old explicit diarization value survives the upgrade.

## Style and process

- PRs go to the `dev` branch upstream; fully or predominantly AI-generated PRs are
  not accepted (see `CONTRIBUTING.md`). AI is assistive only.
