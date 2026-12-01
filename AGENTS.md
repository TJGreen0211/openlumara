# AGENTS.md

OpenLumara: local-first, modular Python AI agent framework. One app, `main.py`;
no app build step, no npm, no monorepo, no CI. `.kilo/package.json` is Kilo tooling only.

## Run and verify

- `run.bat` / `run.sh` create `venv`, install `requirements.txt`, then run `python main.py`.
  Linux gotcha: `run.sh` checks `.venv` but creates `venv`, so setup repeats every invocation;
  use `venv/bin/python main.py ...` directly after first setup.
- WebUI defaults: `http://127.0.0.1:3000`, `network_mode: local`, login off.
  Set `channels.settings.webui.require_login` for multi-user; admin bootstrap uses
  `webui.username/password` if present, otherwise admin/admin.
- Flags in `main.py`: `--cli`, `--tmp`, `--pure`, `--coder`, `--quiet`, `--debug`,
  `--insecure_tls`, `--disable_auto_installer`. Enabling modules/channels can pip
  install/uninstall packages unless auto-install is disabled.
- `update.bat` / `update.sh` are end-user git auto-updaters, not dev commands.
- Browser QA: use `.kilo/skills/webui-verify`; ad hoc playwright-cli calls hang on this
  Windows box. That skill is gitignored local tooling, not part of the app.
- Lint: `venv\Scripts\python -m flake8 .` (`.flake8`, max line length 120).
  No formatter, typecheck, pre-commit, or CI.

## Config and data

- `config.yml` is gitignored and schema-synced on startup: missing keys are added,
  retired keys are pruned, and unchanged files are left alone (comments preserved).
  Define defaults in code (`core.config.default_config` or a module/channel `settings`
  dict), never only by editing `config.yml`.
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

## Modules and channels

- Auto-discovery scans `modules/`, `channels/`, `user_modules/`, `user_channels/`
  with pkgutil; no registration or imports elsewhere.
- Class name must map exactly to the snake_case filename (`ExampleModule` ->
  `example_module.py`). Config keys and CLI arg groups derive from it.
- Class docstring is the description. `settings` defines the config schema:
  `type` (`select`, `text`, `long_text`, `boolean`, `number`, `object`, `list`),
  `options`, `min`/`max`/`step`, `depends`, `unsafe`. Full example:
  `openlumara_docs/dev_docs/core/module.md`.
- `dependencies = ["pip-pkg>=1.x"]` is extracted via AST without importing the file;
  install/uninstall runs on enable/disable. Missing deps skip the module with a warning.
- Public methods are AI tools; `on_*` are event hooks, `_private` methods are hidden.
  Return `self.result(data, success=True)`. Async init belongs in `on_ready()`;
  `on_background()` is a persistent task only when its body is non-empty.
- Slash commands use `@core.module.command("name", help=...)`.
- Channels implement `async def run()` and deliver via `self.send()`,
  `self.send_stream()`, `self.announce()`. Each channel owns its context/chat.
- Log with `core.log(category, message)` / `self.log(...)`. Core and channels are
  async-first (asyncio).

## WebUI

- `channels/webui.py` is FastAPI + uvicorn + Jinja2 + WebSockets; its deps are
  auto-installed with the channel. Frontend is Alpine.js + vanilla JS, no bundler.
- `root()` auto-includes CSS, JS, utils, and stores from `channels/webui/assets/`;
  new stores must still be registered with `Alpine.store(...)` in `assets/js/init.js`.
  New partial templates must be included from a parent template manually.
- `Webui._compute_cache_version()` hashes served files. That hash drives `?v=` asset
  URLs, the service-worker cache name, and `/api/system/version` for the stale-tab
  refresh toast. Restart the server after asset edits; do not hand-bump versions.
- Do not weaken `websocket_origin_allowed()`: WebSocket handshakes bypass CORS, so a
  foreign origin could otherwise drive the agent. Covered by `tests/test_ws_origin_guard.py`.
- `openlumara_docs/dev_docs/channels/webui_frontend.md` documents the old pre-rewrite
  frontend; trust the code.

## Tests

- stdlib `unittest`; run each Python test file in its own process, e.g.
  `venv\Scripts\python tests\test_stt.py`. Do not use `unittest discover`: files inject
  fake `core` modules into `sys.modules` at import time and collide across files.
- JS tests are standalone and not discovered by unittest:
  `node tests\test_artifact_store.js`.
- `tests/test_diarization_host.py` is intended to boot `diarization_host/` in mock mode
  (`DIARIZE_MOCK=1`, no GPU/ffmpeg/models), but both that host and
  `core/diarization.py` are absent in this checkout; proxy/host tests fail at import.
- `tests/test_diarization_merge.js` is stale: it expects a removed
  `olDiagAssignSpeakers` helper. Current speaker labels come from the speech server.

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
- Meeting mode (`js/stores/meets.js`) records the microphone only (`getUserMedia`); never
  add `getDisplayMedia` / screen sharing, it is not wanted. Its mic DSP keeps
  `echoCancellation` and `noiseSuppression` off for far-end room audio.
- Meeting diarization is server-side (`diarize=true` / meeting sessions), not in-process;
  no PyTorch is added to the core.

## Style and process

- PRs go to the `dev` branch upstream; fully or predominantly AI-generated PRs are
  not accepted (see `CONTRIBUTING.md`). AI is assistive only.
- Architecture docs under `openlumara_docs/dev_docs/` are guides; executable code wins
  when they disagree.
