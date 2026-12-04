"""
OpenLumara WebUI - manual rewrite

This is daunting, but i'm rewriting the entire WebUI from the ground up, manually, with minimal AI-generated code, due to high amount of unpredictable bugs in the previous version, and sheer difficulty of maintaining it

The plan is to use FastAPI for the backend again, but manually written, and alpine.js for the frontend, since it's nice and lightweight and not React.

Let's get this WebUI up to the standards of the rest of openlumara, since it's become basically the primary way everyone uses it..

~ Rose22
"""

# openlumara core
import core

# system
import os
import json
import asyncio
import collections
import datetime
import hashlib
import html
import time
import uuid

# webui stuff
import fastapi, fastapi.templating, fastapi.staticfiles
import starlette, starlette.middleware.sessions, starlette.middleware.gzip
import itsdangerous
import uvicorn
import base64
import zoneinfo
import urllib.parse

# security libraries
import secrets

# webui extensions (module-provided templates, assets and api routes; copied from upstream)
import channels.webui.ui_extensions as ui_extensions

# --------------------
# Channel class
# --------------------
class Webui(core.channel.Channel, ui_extensions.UiExtensionsMixin):
    """A full-featured, modern webUI for OpenLumara, providing you with a privacy-friendly option that doesn't depend on any external chat providers"""
    version = 2.0

    dependencies = [
        "fastapi",
        "starlette>=1.0.1",
        "itsdangerous",
        "websockets",
        "jinja2",
        "uvicorn",
        "python-multipart",
        "bcrypt",
        "httpx"
    ]

    # these settings are taken straight from the previous webUI,
    # and currently, many of the settings don't do anything yet
    # but i plan to support these of course
    settings = {
        "network_mode": {
            "type": "select",
            "options": {
                "local": "Allows only the device OpenLumara is running on to access the WebUI (sets hostname to `localhost`)",
                "internet": "Allows any device to access the WebUI (sets hostname to `0.0.0.0`)",
                "custom": "Use the custom hostname defined below"
            },
            "default": "local"
        },
        "custom_host": {
            "default": None,
            "depends": {"network_mode": "custom"}
        },
        "port": {
            "description": "What port to run the WebUI on. Set this to 80 to be able to access it like a normal website, and anything else to access it on that port (for example http://yourdomain.org:3000)",
            "default": 3000
        },
        "allow_admin_commands": {
            "description": "Whether to allow /commands that control the openlumara server. Turn this off if you expose your openlumara instance to the internet without a login!",
            "default": True
        },
        "enable_chat_header": {
            "description": "Whether to enable the header at the top of a chat. Disabling this removes access to all graphical controls, and strips the interface down to a very basic chat. You might want this for public instances!",
            "default": True
        },
        "enable_title": {
            "default": True,
            "description": "Whether to show a fancy title in the header",
            "depends": "enable_chat_header"
        },
        "title": {
            "default": "TJ GPT",
            "depends": {"enable_chat_header": True, "enable_title": True}
        },
        "enable_chat_titlebar": {
            "description": "Whether to show the name of the chat below the header",
            "default": False
        },
        "enable_sidebar": {
            "description": "Whether to enable the sidebar at the left of the screen. Without it, you can\'t switch chats the graphical way, but you can still use commands like `/chat`!",
            "default": True
        },
        "show_unsafe_settings": {
            "description": "Whether to show unsafe settings. This setting has to be manually toggled via `/config` or by editing the config file, because if you want access to the unsafe features, you hopefully know what you're doing!",
            "default": False,
            "unsafe": True
        },
        "require_login": {
            "description": "Whether to protect the WebUI with a username and password. **Highly recommended if your webui is exposed to the internet!!**",
            "default": False
        },
        "login_lifetime": {
            "description": "How many days to stay logged in for",
            "default": 30,
            "depends": "require_login"
        },
        "stt_whisper_server_url": {
            "type": "text",
            "default": "",
            "description": "Full URL of the speech-to-text endpoint used for voice input and meetings: tj-server-tools (for example http://host:5003/v1/audio/transcriptions), a whisper.cpp server's /inference endpoint, or any OpenAI-style /audio/transcriptions URL. Leave empty to use the main API url's /audio/transcriptions instead."
        },
        "tts_server_url": {
            "default": "",
            "description": "Full URL of a text-to-speech endpoint that reads replies aloud (OpenAI-style /v1/audio/speech, for example tj-server-tools at http://host:5004/v1/audio/speech). Leave empty to turn reading aloud off for everyone. Each user picks off / button / auto in Settings -> Api -> voice_output."
        },
        "stt_diarize_meetings": {
            "default": False,
            "description": "Replace a meeting's live transcript with one labelled by speaker. The recording streams to the server above while the meeting runs (tj-server-tools meeting sessions, e.g. http://host:5003/v1/audio/transcriptions), so only the last few minutes are left to process when it stops; if streaming isn't available the whole recording is sent with diarize=true at the end. If both fail, the live transcript is used."
        },
        "voice_preview_style": {
            "type": "select",
            "options": {
                "strip": "What you've said so far shows in a caption strip above the input bar while you talk",
                "off": "No live caption while recording, just a timer; the text appears in the input when you stop"
            },
            "default": "strip",
            "description": "How voice input looks while recording. Either way the input field only "
                           "receives the text once you stop."
        }
    }

    async def on_ready(self):
        # paths
        self.path = core.get_path(os.path.join("channels", "webui"))
        self.template_path = os.path.join(self.path, "templates")
        self.assets_path = os.path.join(self.path, "assets")

        # fastapi-specific instances
        self.templates = fastapi.templating.Jinja2Templates(self.template_path)
        self.setup_ui_extensions()

        # aaand create it
        self.app = await create_fastapi(self)

        # determine network mode
        network_mode = self.config.get("network_mode")
        match network_mode:
            case "local":
                self.host = "127.0.0.1"
            case "internet":
                self.host = "0.0.0.0"
            case "custom":
                self.host = self.config.get("custom_host")
            case _:
                self.host = "127.0.0.1"

        self.port = self.config.get("port")
        self.url = f"http://{self.host}:{self.port}"

        # stores logs from channel.log() (the old list was re-sliced on every line)
        self.logs = collections.deque(maxlen=1000)

        # service worker data. computed once per server run: the old code
        # walked the entire webui folder on every /sw.js request
        self._sw_version = self._compute_cache_version()
        self._sw_assets = self._compute_sw_assets()

        self.login_attempts = {}

        # per-user context instances
        self.user_contexts = {}
        # context creation is awaited by HTTP and WS concurrently; cache the
        # task so two callers can't build duplicate per-user chats
        self._context_tasks = {}

        # user management
        self.user_manager = core.auth.UserManager(core.get_data_path())

        # initialize the websocket manager
        self.websocket_manager = WebSocketManager(self)

        # open schedule tabs and job strips refresh when a user's jobs change
        self.manager.scheduler.listeners.append(self._on_schedule_changed)

    async def _on_schedule_changed(self, owner):
        if getattr(self, "websocket_manager", None) is None:
            return
        await self.websocket_manager.broadcast({"type": "schedule_updated"}, username=owner)

    @property
    def context(self):
        """Return per-user context when current_user is set, otherwise default."""
        username = core.current_user.get()
        if username and username in self.user_contexts:
            return self.user_contexts[username]
        return self._default_context

    def _commands_authorized_for(self, username):
        """Whether this user may run admin /commands (restart, coder, debug...) from chat.

        single-user mode (login disabled) keeps the instance-wide
        allow_admin_commands switch. in multi-user mode, admin commands are
        gated by role: regular users must not be able to restart the server
        or change instance state, regardless of allow_admin_commands.
        """
        if not self.config.get("require_login", False):
            return self.config.get("allow_admin_commands")

        if not username:
            return False

        try:
            role = self.user_manager.get_user(username).get("role")
        except Exception:
            return False
        return role == "admin" and self.config.get("allow_admin_commands")

    def websocket_origin_allowed(self, websocket):
        """Reject cross-origin WebSocket handshakes.

        browsers do not apply CORS to WebSockets, so without this check any
        page the user visits could open ws://host:port/ws and drive the agent
        (including /commands) as if it were the WebUI. browsers always send
        Origin on WebSocket handshakes, so a missing Origin means a
        non-browser client and is allowed; a present Origin must be
        same-origin (Host / X-Forwarded-Host) or local.
        """
        origin = websocket.headers.get("origin")
        if not origin:
            return True
        try:
            origin_host = urllib.parse.urlsplit(origin).hostname
        except ValueError:
            return False
        if not origin_host:
            return False
        origin_host = origin_host.lower()
        if origin_host in ("localhost", "127.0.0.1", "::1"):
            return True
        allowed = set()
        for header in ("host", "x-forwarded-host"):
            value = websocket.headers.get(header)
            if value:
                host = urllib.parse.urlsplit(f"//{value}").hostname
                if host:
                    allowed.add(host.lower())
        if self.host and self.host not in ("0.0.0.0", "::"):
            allowed.add(self.host.lower())
        return origin_host in allowed

    def _get_session_secret(self):
        """Server-wide session signing secret, generated on first run.

        the previous code passed config.get("session_secret", "literal") to
        SessionMiddleware, but ConfigManager.get treats a trailing non-empty
        string as another key, not a default, so this returned None and
        starlette signed sessions with str(None) == "None" - anyone could
        forge an authenticated admin cookie. the secret now lives in the
        global data dir (user="" bypasses the per-user contextvar, sessions
        are server-wide), and deleting the file rotates it (logs everyone
        out).
        """
        data_path = core.get_data_path(user="")
        secret_file = os.path.join(data_path, "session_secret")
        try:
            with open(secret_file, "r", encoding="utf-8") as f:
                secret = f.read().strip()
            if secret:
                return secret
        except FileNotFoundError:
            pass
        secret = secrets.token_hex(32)
        try:
            # 0600: the signing key must not be readable by other local users,
            # or they can forge authenticated admin session cookies. chmod
            # also tightens a pre-existing file that was created world-readable
            fd = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(secret)
            os.chmod(secret_file, 0o600)
        except OSError as e:
            self.log("webui", f"Could not persist session secret, using an ephemeral one: {e}")
        return secret

    async def _get_user_context(self, username):
        """Get or create Context for a user."""
        context = self.user_contexts.get(username)
        if context is not None:
            return context
        task = self._context_tasks.get(username)
        if task is None or task.done():
            task = asyncio.create_task(self._create_user_context(username))
            self._context_tasks[username] = task
        try:
            return await asyncio.shield(task)
        finally:
            if task.done() and self._context_tasks.get(username) is task:
                self._context_tasks.pop(username, None)

    async def _create_user_context(self, username):
        """Async constructor for a per-user context."""
        context = core.context.Context(self, username=username)
        await context.chat.autoload()
        self.user_contexts[username] = context
        return context

    async def _discard_user_context(self, username):
        """Evict a context, including one still being created."""
        task = self._context_tasks.pop(username, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.user_contexts.pop(username, None)

    def should_defer_chat_switch(self, old_id):
        """Don't mine a chat's memory while its run is still writing to it."""
        manager = getattr(self, "websocket_manager", None)
        return bool(manager and manager.has_runs(core.current_user.get(), old_id))

    def defer_chat_switch(self, old_id, new_id, old_messages):
        manager = getattr(self, "websocket_manager", None)
        if manager:
            manager.defer_chat_switch(core.current_user.get(), old_id, new_id, old_messages)

    async def run(self):
        # on_log can be called from worker threads; it hands log lines to this loop
        self._loop = asyncio.get_running_loop()

        self.log("webui", f"Starting WebUI on {self.url}")

        # serve the app using uvicorn
        config = uvicorn.Config(
            self.app,
            host=self.host,
            port=self.port,

            # this makes it work in situations where https and http content are served mixed
            proxy_headers=True,
            forwarded_allow_ips = "127.0.0.1",

            # the 16MB default kills the whole websocket connection when a
            # websocket message (e.g. a chat send with several photos base64'd
            # inline) exceeds it, silently dropping every file in the message.
            # allow up to 128MB so multi-file uploads arrive intact.
            ws_max_size=128 * 1024 * 1024,

            # protocol pings find dead connections. the 20s default timeout is
            # tight for phones on mobile data; a stream keeps running across a
            # drop now anyway, so tolerating a slow pong costs nothing
            ws_ping_interval=20,
            ws_ping_timeout=30,

            # only log critical http errors
            log_level="error"
        )
        self.server = uvicorn.Server(config)

        await self.server.serve()

    def _compute_cache_version(self):
        # generate an sw.js cache version by hashing the *content* of every file
        # the webui serves (this file + assets + templates), because bumping
        # sw.js's version manually each time i update the webui is a total pain
        # and i don't want to deal with it

        # the old version was the latest file mtime, which never changed when a
        # deploy preserved timestamps (docker builds, rsync, some git checkouts).
        # with a cache-first service worker and version-less asset urls, that
        # meant phones kept serving the old cached CSS/JS forever after a deploy
        # (e.g. the pre-fix meeting/voice layout). a content hash changes
        # whenever the served files change, so the new service worker activates
        # and clears the stale cache

        hasher = hashlib.sha256()
        try:
            with open(__file__, "rb") as f:
                hasher.update(f.read())
        except (OSError, FileNotFoundError):
            pass

        webui_dir = core.get_path("channels/webui")
        for root, dirs, files in os.walk(webui_dir):
            for file in sorted(files):
                file_path = os.path.join(root, file)
                try:
                    rel_path = os.path.relpath(file_path, webui_dir).replace(os.sep, "/")
                    hasher.update(rel_path.encode("utf-8"))
                    with open(file_path, "rb") as f:
                        for chunk in iter(lambda: f.read(65536), b""):
                            hasher.update(chunk)
                except (OSError, FileNotFoundError):
                    # Skip files that can't be accessed
                    pass

        # webui files shipped by enabled modules (<module>/webui/), so editing one
        # also tells open tabs to refresh
        extension_dirs = list(self._ui_extension_dirs().items()) + list(self._ui_asset_dirs().items())
        for module_name, ext_dir in sorted(extension_dirs):
            for root, dirs, files in os.walk(ext_dir):
                dirs.sort()
                for file in sorted(files):
                    file_path = os.path.join(root, file)
                    try:
                        rel_path = os.path.relpath(file_path, ext_dir).replace(os.sep, "/")
                        hasher.update(f"ext:{module_name}:{rel_path}".encode("utf-8"))
                        with open(file_path, "rb") as f:
                            for chunk in iter(lambda: f.read(65536), b""):
                                hasher.update(chunk)
                    except OSError:
                        pass

        return "v" + hasher.hexdigest()[:16]

    def _compute_sw_assets(self):
        # list of assets to precache, relative to the /assets mount point.
        # (the old code scanned a nonexistent 'static/' folder, so the
        # service worker silently cached nothing)
        files_to_cache = []
        assets_dir = os.path.join(self.path, "assets")
        for subdir in ['js', 'css']:
            dir_path = os.path.join(assets_dir, subdir)
            if os.path.isdir(dir_path):
                for root, _, files in os.walk(dir_path):
                    for filename in files:
                        full_path = os.path.join(root, filename)
                        rel_path = os.path.relpath(full_path, assets_dir)
                        # the templates link assets as ?v=<content hash>, so the
                        # precache entries must carry the same query or the
                        # offline fallback would never match a request
                        files_to_cache.append('/assets/' + rel_path.replace(os.sep, '/') + '?v=' + self._sw_version)
        files_to_cache.sort()
        return files_to_cache

    async def on_push(self, message, username=None, chat_id=None):
        # deliver the push only to the user it belongs to (None = everyone).
        # username is captured at push() time and carried through the push queue,
        # because this handler runs in the push queue's own background task
        payload = {"type": "push", "content": message}
        if chat_id:
            payload["chat_id"] = chat_id
        await self.websocket_manager.broadcast(payload, username=username)

    async def push(self, message, username=None, chat_id=None):
        """persist the pushed message into the owning user's chat.

        without this override a push for a user whose context isn't currently
        cached (offline user, e.g. a calendar notification after a restart)
        would be persisted into the shared default chat instead of the user's
        own history - leaking their content into a file shared by everyone.
        """
        if not hasattr(self, "push_queue"):
            return False

        if username is None:
            username = core.current_user.get()

        uctx = None
        if username:
            try:
                if self.user_manager.get_user(username):
                    # pin the contextvar to the target user while resolving
                    # their context, so per-user storage paths are computed
                    # for the right owner (the caller's contextvar may belong
                    # to a different user or be unset)
                    token = core.current_user.set(username)
                    try:
                        uctx = await self._get_user_context(username)
                    finally:
                        core.current_user.reset(token)
            except Exception:
                uctx = None

        if uctx is None:
            uctx = self._default_context

        execution = core.context.get_execution(channel=self)
        if chat_id is None and execution is not None:
            chat_id = execution.chat_id

        if not isinstance(message, dict):
            message = {"role": "assistant", "content": str(message)}

        history = await uctx.chat.get_messages(chat_id) if chat_id else uctx.chat.messages
        if history is None:
            history = uctx.chat.messages
        await history.add(message)
        await self.push_queue.put((message, username, chat_id))

    # -- scheduled jobs (core.scheduler): results go into chats --
    # one-off jobs answer in the chat they were asked in; repeating ones get a chat
    # of their own (in "Check-ins", or the category a module asks for)
    async def _scheduled_uctx(self, owner):
        if owner and self.user_manager.get_user(owner):
            token = core.current_user.set(owner)
            try:
                return await self._get_user_context(owner)
            finally:
                core.current_user.reset(token)
        return self._default_context

    async def _scheduled_chat(self, job):
        """(user context, chat id) for a job's results, making the job's chat if needed"""
        owner = job.get("owner") or None
        uctx = await self._scheduled_uctx(owner)
        chat_id = job.get("chat_id")
        if chat_id and not job.get("new_chat") and uctx.chat._find_index(chat_id) is not None:
            return uctx, chat_id

        chat_id = await uctx.chat.create(
            category=job.get("category") or core.scheduler.CHECKINS_CATEGORY,
            title=job.get("title") or "Scheduled",
            metadata={"scheduled_job": job.get("id")},
        )
        if not job.get("new_chat"):
            self.manager.scheduler.set_chat(owner, job.get("id"), chat_id)
        # the sidebar shows the new chat (and its category) straight away
        await self.websocket_manager.broadcast(
            {"type": "chat_metadata_updated", "id": chat_id, "created": True}, username=owner)
        return uctx, chat_id

    async def _scheduled_unread(self, owner, uctx, chat_id):
        index = uctx.chat._find_index(chat_id)
        if index is None:
            return
        uctx.chat.update_metadata("unread", True, index=index)
        await uctx.chat.update_timestamp_for(chat_id)
        await self.websocket_manager.broadcast(
            {"type": "chat_metadata_updated", "id": chat_id, "unread": True}, username=owner)

    def _welcome_available(self):
        module = self.manager.modules.get("scheduler")
        return module is not None and bool(module.config.get("checkins_welcome", True))

    def welcome_view(self, owner, uctx):
        """the Settings > Schedule switch for the user's Check-ins welcome chat"""
        state = self.manager.scheduler.welcome_state(owner)
        chat_id = state.get("chat_id")
        if chat_id and uctx.chat._find_index(chat_id) is None:
            chat_id = None
        return {"available": self._welcome_available(), "enabled": not state.get("dismissed"), "chat_id": chat_id}

    async def checkins_welcome(self, owner, uctx, enable=None) -> bool:
        """makes sure the user has their Check-ins welcome chat, unless they deleted it or
        turned it off. enable=True/False is the switch in Settings > Schedule. returns
        whether a chat was made"""
        state = self.manager.scheduler.welcome_state(owner)
        chat_id = state.get("chat_id")
        exists = bool(chat_id) and uctx.chat._find_index(chat_id) is not None

        if enable is False:
            if exists:
                await self.websocket_manager.cancel_chat_runs(owner, chat_id)
                await uctx.chat.delete(chat_id)
            state.update({"chat_id": None, "dismissed": True})
            state.save()
            return False
        if enable is True:
            state["dismissed"] = False
        elif chat_id and not exists:
            # the user deleted it: it stays gone (new repeating jobs still fill Check-ins)
            state.update({"chat_id": None, "dismissed": True})
            state.save()
            return False

        if exists or state.get("dismissed") or not self._welcome_available():
            state.save()
            return False
        module = self.manager.modules["scheduler"]
        chat_id = await uctx.chat.create(
            category=core.scheduler.CHECKINS_CATEGORY, title="Welcome to Check-ins",
            metadata={"checkins_welcome": True, "unread": True})
        messages = await uctx.chat.get_messages(chat_id)
        await messages.add({"role": "assistant", "content": module._welcome_text()})
        state.update({"chat_id": chat_id, "dismissed": False})
        state.save()
        await self.websocket_manager.broadcast(
            {"type": "chat_metadata_updated", "id": chat_id, "created": True}, username=owner)
        return True

    async def scheduled_message(self, job: dict, text: str):
        owner = job.get("owner") or None
        uctx, chat_id = await self._scheduled_chat(job)
        await self.push({
            "role": "assistant",
            "content": text,
            "_metadata": {"scheduled": {"job_id": job.get("id"), "title": job.get("title")}},
        }, username=owner, chat_id=chat_id)
        await self._scheduled_unread(owner, uctx, chat_id)

    async def scheduled_task(self, job: dict, message: dict, blocked_modules: list) -> str:
        """queues the task like a message typed into the job's chat (so it streams to open
        tabs and gets the chat's running badge), then waits for it to finish"""
        owner = job.get("owner") or None
        uctx, chat_id = await self._scheduled_chat(job)
        finished = asyncio.get_running_loop().create_future()

        def on_done(entry):
            if finished.done():
                return
            if entry.get("error"):
                finished.set_result(f"error: {entry['error']}")
            else:
                finished.set_result(entry.get("final_status") or entry.get("status") or "done")

        run_id = await self.websocket_manager.start_stream(
            self, chat_id, message, ws_username=owner, blocked_modules=blocked_modules, on_done=on_done)
        if run_id is None:
            return "error: couldn't start the run"
        try:
            status = await asyncio.wait_for(asyncio.shield(finished), timeout=core.scheduler.RUN_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return "still running"
        await self._scheduled_unread(owner, uctx, chat_id)
        return "done" if status == "done" else str(status)

    def on_log(self, category, message):
        if not hasattr(self, 'websocket_manager'):
            # not initialized yet
            return False

        # Store log in buffer for history (the deque caps it at 1000 entries)
        self.logs.append({"category": category, "message": message})

        # Broadcast log messages: admin-only in multi-user mode (logs may
        # contain other users' content), to everyone in single-user mode.
        # queueing onto the connections' outboxes is synchronous, so no task
        # per log line is needed
        log_message = {
            "type": "log",
            "category": category,
            "message": message
        }
        admins_only = bool(self.config.get("require_login", False))
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        loop = getattr(self, "_loop", None)
        if running is not None and running is loop:
            self.websocket_manager.broadcast_nowait(log_message, admins_only=admins_only)
        elif loop is not None and not loop.is_closed():
            # logged from a worker thread: the outbox queues belong to the loop
            loop.call_soon_threadsafe(self.websocket_manager.broadcast_nowait, log_message, None, admins_only)

    async def on_shutdown(self):
        # broadcast first so clients know we're going away (and give the
        # outboxes a moment to actually send it)
        await self.websocket_manager.broadcast({"type": "shutdown"})
        await self.websocket_manager.drain(timeout=1.0)

        # stop every run before its user's files can be touched
        await self.websocket_manager.cancel_all_commands()
        await self.websocket_manager.cancel_all_runs()

        # flush any pending debounced message saves for every cached user
        # context (the base Channel._shutdown only flushes the default
        # context), so a restart within the debounce window of a user's
        # last message can't lose it
        for uctx in list(getattr(self, "user_contexts", {}).values()):
            try:
                await uctx.chat.flush_pending_saves()
            except Exception:
                pass

        # then properly stop uvicorn
        # this is a flag exposed by uvicorn itself, which causes it to start gracefully shutting down when set
        self.server.should_exit = True

        # wait for uvicorn to actually finish shutting down
        try:
            await asyncio.wait_for(self.server.shutdown(), timeout=5.0)
        except (AttributeError, asyncio.TimeoutError):
            # fallback: just give it a moment to release the socket
            await asyncio.sleep(0.5)

# -------------------
# Helper Functions
# -------------------
def serialize_for_json(obj):
    """Recursively converts non-serializable objects into plain dicts/lists."""
    if isinstance(obj, dict):
        return {k: serialize_for_json(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [serialize_for_json(x) for x in obj]
    elif hasattr(obj, 'to_dict'):
        return serialize_for_json(obj.to_dict())
    elif hasattr(obj, '__dict__'):
        return serialize_for_json(obj.__dict__)
    elif isinstance(obj, (str, int, float, bool, type(None))):
        return obj
    else:
        return str(obj)

def get_recursive_assets(assets_path, ext, skip: list = []):
    """Recursively list asset files with paths relative to server root."""
    files = []

    for root, dirs, filenames in os.walk(assets_path):
        # Skip files and directories marked for skipping
        filenames[:] = [f for f in filenames if os.path.basename(f) not in skip]
        dirs[:] = [d for d in dirs if d not in skip]

        for filename in filenames:
            if filename.endswith(f".{ext}"):
                full_path = os.path.join(root, filename)
                rel_path = os.path.relpath(full_path, assets_path)
                files.append(rel_path)

    return sorted(files)

# upload size caps, checked on the base64 strings BEFORE decoding. without a
# cap, one huge websocket message amplifies into many simultaneous copies
# (json.loads copy, decoded bytes, re-encoded block, storage dump, api dump,
# broadcast) and then lives in the chat history forever.
MAX_UPLOAD_FILE_B64 = 32 * 1024 * 1024    # per file, ~24MB raw
MAX_UPLOAD_TOTAL_B64 = 96 * 1024 * 1024   # per message, ~72MB raw

def upload_size_error(files_data):
    """Returns an error message if attached files exceed the size caps, else None."""
    if not files_data:
        return None

    for f in files_data:
        if len(f.get("data") or "") > MAX_UPLOAD_FILE_B64:
            return (f"File '{f.get('name')}' is too large. "
                    f"Each file must stay under {MAX_UPLOAD_FILE_B64 // 1048576}MB.")

    total = sum(len(f.get("data") or "") for f in files_data)
    if total > MAX_UPLOAD_TOTAL_B64:
        return (f"Attached files are too large together ({total // 1048576}MB). "
                f"One message is limited to {MAX_UPLOAD_TOTAL_B64 // 1048576}MB total.")

    return None

async def decode_upload_files(files_data):
    """Decodes uploaded files into an ordered list of (name, bytes) pairs.

    a list, not a dict, so files that share a name aren't silently dropped.
    decoding tens of megabytes of base64 runs in a thread, so it doesn't
    freeze the event loop (every other user's stream) while it works
    """
    def decode():
        return [(f["name"], base64.b64decode(f["data"])) for f in files_data]
    return await asyncio.to_thread(decode)

async def save_attachments_to_site(coder, site, files_list):
    """
    copies a message's image/video attachments into the site that's open in the
    preview panel, so the AI can reference them from the html (vision blocks
    alone give it nothing to link to, and are stripped from older messages).
    returns a note for the AI listing where they landed, or None.
    """
    if not coder or not isinstance(site, dict) or not files_list:
        return None
    sandbox = site.get("sandbox")
    folder = site.get("folder") or ""
    if not isinstance(sandbox, str) or not sandbox or not isinstance(folder, str):
        return None

    saved = []
    for filename, data in files_list:
        if not coder._sniff_media(data):
            continue  # documents, audio etc. are only for the AI to read
        try:
            result = await coder._save_site_media(sandbox, folder, filename, data)
        except Exception as e:
            core.log("webui", f"could not save attachment '{filename}' to site: {core.detail_error(e)}")
            continue
        saved.append(f"- {filename} → {result['path']}")

    if not saved:
        return None

    where = f"'{folder}'" if folder else "the sandbox root"
    return (f"[The attached media was saved into the site in {where} (sandbox '{sandbox}'). "
            f"Use these paths, relative to that folder:\n" + "\n".join(saved) + "]")

def inject_indexes_into_messages(lst: list):
    """speaks for itself lol"""
    return [{**dickt, 'index': index} for index, dickt in enumerate(lst)]

def inject_indexes_into_chat(chat):
    """injects indexes into a chat's messages"""
    # copy it so we dont mutate it when injecting indexes
    chat_copy = dict(chat)

    # insert indexes into the messages array
    # so that the UI can track them for things like
    # editing messages, regenerating, deleting, etc
    chat_copy["messages"] = inject_indexes_into_messages(chat["messages"])

    return chat_copy

class SelectiveGZipMiddleware:
    """gzips the page, assets and API JSON (a long chat's history shrinks ~5-8x).

    previewed site files and media are left alone: they're mostly images and
    video that are already compressed, and gzipping a ranged (206) video
    response breaks seeking. streamed speech is left alone too: gzip holds bytes
    back until it has enough to compress, which delays live audio"""

    SKIP_PREFIXES = ("/api/artifact/", "/api/site-media", "/icon-", "/favicon", "/api/voice/speak")

    def __init__(self, app):
        self.app = app
        self.gzip = starlette.middleware.gzip.GZipMiddleware(app, minimum_size=1000, compresslevel=6)

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] == "http"
            and not scope["path"].startswith(self.SKIP_PREFIXES)
            and not any(name == b"range" for name, _ in scope["headers"])
        ):
            return await self.gzip(scope, receive, send)
        return await self.app(scope, receive, send)

# -------------------
# FastAPI creator (contains routes and so on)
# -------------------
def api_result(obj = None, success: bool = True):
    if obj is None:
        result = {}
    else:
        result = obj

    return {"data": result, "success": success}


def category_allowed(category, metadata):
    """built-in categories only take their own kind of chat, and their names (any
    capitalisation) can't be used for the user's own. js/stores/chat.js
    BUILT_IN_CATEGORIES has the same rules"""
    metadata = metadata if isinstance(metadata, dict) else {}
    kinds = {
        "general": True,
        core.scheduler.CHECKINS_CATEGORY: bool(metadata.get("scheduled_job") or metadata.get("checkins_welcome")),
        core.chat.MEETINGS_CATEGORY: bool(metadata.get("meeting_room")),
    }
    for name, fits in kinds.items():
        if category.casefold() == name.casefold():
            return category == name and fits
    return True


def _parse_replace_paths(raw):
    """Validates the settings payload's `replace_paths`: a list of non-empty string-key lists."""
    if not isinstance(raw, list):
        return []
    return [
        list(p) for p in raw
        if isinstance(p, list) and p and all(isinstance(k, str) for k in p)
    ]


def _apply_replace_paths(target: dict, payload: dict, paths: list):
    """Overwrite (instead of deep-merging) each path that is present in payload.

    Settings saves deep-merge into the stored config, which can only add dict keys. Free-form
    dict fields (the key/value editor) need their removed or renamed keys to really go away,
    so the frontend lists them and they are replaced wholesale here."""
    for path in paths:
        src = payload
        for key in path:
            if not isinstance(src, dict) or key not in src:
                src = None
                break
            src = src[key]
        if not isinstance(src, dict):
            continue
        dst = target
        for key in path[:-1]:
            if not isinstance(dst.get(key), dict):
                dst[key] = {}
            else:
                dst[key] = dict(dst[key])
            dst = dst[key]
        dst[path[-1]] = dict(src)


# the sections whose enabled/disabled lists the settings panel toggles. toggles arrive as
# changes ({"enable": [...], "disable": [...]}), not whole lists: a whole list from a panel
# opened earlier would undo toggles made since in another tab or device
TOGGLE_SECTIONS = ("modules", "user_modules", "channels", "user_channels")

# a settings save merges into these; a config.yml that reads back without them is empty or
# cut short (being written by hand), and saving onto it would write little more than the change
REQUIRED_CONFIG_SECTIONS = ("modules", "channels")


def _apply_toggles(target: dict, raw):
    """Enables/disables modules and channels by name, against the lists as they are now."""
    if not isinstance(raw, dict):
        return
    for section, change in raw.items():
        if section not in TOGGLE_SECTIONS or not isinstance(change, dict):
            continue
        current = target.get(section) if isinstance(target.get(section), dict) else {}
        enabled = [n for n in current.get("enabled") or [] if isinstance(n, str)]
        disabled = [n for n in current.get("disabled") or [] if isinstance(n, str)]
        for names, add_to, remove_from in ((change.get("enable"), enabled, disabled),
                                           (change.get("disable"), disabled, enabled)):
            for name in names if isinstance(names, list) else []:
                if not isinstance(name, str):
                    continue
                if name in remove_from:
                    remove_from.remove(name)
                if name not in add_to:
                    add_to.append(name)
        target[section] = dict(current, enabled=enabled, disabled=disabled)


async def create_fastapi(channel):
    app = fastapi.FastAPI()

    # add authorization, cookies, and so on (middleware)
    # auth middleware for all routes
    @app.middleware("http")
    async def auth_middleware(request: fastapi.Request, call_next):
        # Skip auth check if login isn't required
        if not channel.config.get("require_login", False):
            return await call_next(request)

        # Skip auth for login page and assets
        if request.url.path in ["/login", "/logout"] or str(request.url.path).startswith("/assets/"):
            return await call_next(request)

        # previewed site files authenticate with a signed token in their url
        # instead: the preview iframe has an opaque origin, so requests the
        # page itself makes (images, css, links) never carry the session cookie
        if str(request.url.path).startswith("/api/artifact/"):
            return await call_next(request)

        # Check session for API and other routes
        if not request.session.get("authenticated", False):
            # For API requests, return 401
            if str(request.url.path).startswith("/api"):
                return fastapi.responses.JSONResponse(
                    status_code=401,
                    content={"detail": "Unauthorized"}
                )
            # For web routes, redirect to login
            if request.url.path != "/login":
                return fastapi.responses.RedirectResponse(url="/login", status_code=303)

        # Set user context for per-user data isolation
        username = request.session.get("username")
        role = request.session.get("role", "user")
        if username:
            core.current_user.set(username)
            request.state.username = username
            request.state.role = role

        return await call_next(request)

    session_lifetime_days = channel.config.get("login_lifetime")
    app.add_middleware(
        starlette.middleware.sessions.SessionMiddleware,
        secret_key=channel._get_session_secret(),
        max_age=session_lifetime_days * 86400
    )

    app.add_middleware(SelectiveGZipMiddleware)

    @app.middleware("http")
    async def asset_cache_headers(request: fastapi.Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/assets/"):
            if request.query_params.get("v"):
                # the templates link assets as ?v=<content hash of the webui>, so a
                # versioned url never changes content: let the browser keep it
                # instead of re-checking ~70 files on every page load
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                # unversioned (e.g. code themes swapped in at runtime): revalidate via etag
                response.headers["Cache-Control"] = "no-cache"
        return response

    # serve asset files (formerly /static) using fastAPI's mount()
    app.mount("/assets", fastapi.staticfiles.StaticFiles(directory=channel.assets_path), name="assets")

    # ------------------
    # Web pages
    # ------------------

    # main page
    @app.get("/")
    async def root(request: fastapi.Request):
        """The main page. This returns HTML, not JSON"""
        css_files = get_recursive_assets(os.path.join(channel.assets_path, "css"), "css", skip=["code-themes"])
        alpine_stores = os.listdir(os.path.join(channel.assets_path, "js", "stores"))
        js_utils = os.listdir(os.path.join(channel.assets_path, "js", "utils"))
        js_files = get_recursive_assets(os.path.join(channel.assets_path, "js"), "js", skip=["init.js", "stores", "libs", "utils"])

        return channel.templates.TemplateResponse(request, "index.html", {
            "version": channel.version,
            "config": channel.config,
            "asset_version": channel._sw_version,
            "css_files": css_files,
            "alpine_stores": alpine_stores,
            "js_utils": js_utils,
            "js_files": js_files,
            "ext_css_files": channel._ui_asset_urls("css"),
            "ext_js_files": channel._ui_asset_urls("js"),
            "login_enabled": channel.config.get("require_login"),
            # the sidebar gives these categories their own panels and icons
            "checkins_category": core.scheduler.CHECKINS_CATEGORY,
            "meetings_category": core.chat.MEETINGS_CATEGORY,
            # the Check-ins panel is offered while the scheduler is on
            "scheduler_enabled": "scheduler" in (getattr(channel.manager, "modules", None) or {}),
        })

    # ---- login
    # -- GET
    @app.get("/login")
    async def login_page(request: fastapi.Request):
        """Shows the login form."""
        if channel.config.get("require_login"):
            return channel.templates.TemplateResponse(request, "login.html", {
                "error": None, "asset_version": channel._sw_version})
        else:
            return fastapi.responses.RedirectResponse(url="/", status_code=303)

    # -- POST
    @app.post("/login")
    async def login_submit(request: fastapi.Request):
        """Handles login form submission."""

        # rate limit the request
        client_ip = request.client.host if request.client else "unknown"
        now = time.time()

        if client_ip in channel.login_attempts:
            # clean old attempts (older than 15 minutes)
            channel.login_attempts[client_ip] = [
                t for t in channel.login_attempts[client_ip] if now - t < 900
            ]

        # and now check if the credentials match
        form = await request.form()
        username = form.get("username")
        password = form.get("password")

        def _login_error(message, status_code=200):
            # re-render the form (keeping the typed username) instead of a bare
            # JSON body, which a browser form post shows as raw text
            return channel.templates.TemplateResponse(request, "login.html", {
                "error": message, "username": username or "",
                "asset_version": channel._sw_version,
            }, status_code=status_code)

        if len(channel.login_attempts.get(client_ip, ())) >= 5:
            oldest = min(channel.login_attempts[client_ip])
            minutes = max(1, -(-int(900 - (now - oldest)) // 60))  # ceil, in whole minutes
            return _login_error(
                f"Too many failed attempts. Try again in about {minutes} minute{'s' if minutes != 1 else ''}.",
                status_code=429)

        if not username or not password:
            return _login_error("Invalid credentials")

        auth_result = channel.user_manager.authenticate(username, password)
        if auth_result:
            channel.login_attempts[client_ip] = []
            request.session.clear()
            request.session["authenticated"] = True
            request.session["username"] = auth_result["username"]
            request.session["role"] = auth_result["role"]
            request.session["_csrf"] = secrets.token_hex(16)

            return fastapi.responses.RedirectResponse(url="/", status_code=303)

        # on failure, record the login attempt
        if client_ip not in channel.login_attempts:
            channel.login_attempts[client_ip] = []
        channel.login_attempts[client_ip].append(now)

        return _login_error("Invalid credentials")

    # ---- logout
    @app.get("/logout")
    async def logout(request: fastapi.Request):
        """Logs the user out by clearing their session."""
        username = request.session.get("username")
        sid = request.session.get("_csrf")
        request.session.clear()
        # an already-open socket was authenticated at handshake time and would
        # otherwise keep working after logout. only this session's sockets:
        # the user's other devices stay logged in
        if sid:
            await channel.websocket_manager.cancel_sid_commands(sid)
            await channel.websocket_manager.cancel_sid_runs(sid)
            await channel.websocket_manager.close_where(sid=sid, code=4001, reason="Logged out")
        if username:
            # keep the context while anything else of this user still uses it: another
            # device's open socket, a run, or a slash command. evicting it under them
            # made Webui.context fall back to the shared default context, so their
            # writes landed in the global chat
            ws_mgr = channel.websocket_manager
            in_use = (
                ws_mgr.user_runs.get(username)
                or any(u == username for _, u in ws_mgr.active_connections)
                or any(key[0] == username and not meta["task"].done()
                       for key, meta in list(ws_mgr.command_tasks.items()))
            )
            if not in_use:
                context = channel.user_contexts.get(username)
                if context is not None:
                    # debounced index/message saves would otherwise be lost, and the
                    # next login would rebuild the context from stale disk data
                    try:
                        await context.chat.flush_pending_saves()
                    except Exception as e:
                        channel.log(channel.name, f"Could not flush {username}'s chats on logout: {e}")
                await channel._discard_user_context(username)
        return fastapi.responses.RedirectResponse(url="/login", status_code=303)

    # ------------------
    # API routes (/api)
    # ------------------

    # reminder to self: docstrings show up in the autogenerated API docs (/docs), so they are essential

    async def _get_uctx(request):
        """Helper: get user context and username from request session."""
        username = request.session.get("username")
        if username:
            core.current_user.set(username)
            return await channel._get_user_context(username), username
        return channel.context, None

    def _current_chat_id(uctx):
        # chat.get() raises when no chat is loaded yet
        try:
            index = uctx.chat._current
            return uctx.chat.data[index].get("id") if index is not None else None
        except Exception:
            return None

    # --- chats
    # -- GET
    # a long chat isn't sent whole: the page asks for its newest turns (?tail=N), or for
    # everything from the oldest turn it already shows (?from=<message index>) when it
    # reloads, and pulls older turns in as it's scrolled up (/api/chat/{id}/turns).
    # with neither parameter the whole history is sent, as before
    def _page_turns(turns, request):
        params = request.query_params
        try:
            if params.get("from") is not None:
                start = int(params["from"])
                sliced = [turn for turn in turns if turn.get("first_message_index", 0) >= start]
            elif params.get("tail") is not None:
                sliced = turns[-max(1, int(params["tail"])):]
            else:
                sliced = turns
        except ValueError:
            sliced = turns
        return sliced, len(turns) - len(sliced)

    async def _with_turns(chat, uctx, chat_id, request):
        """adds a chat's grouped history (paged, see _page_turns) to its payload"""
        history = await uctx.chat.get_messages(chat_id)
        turns = await channel.group_messages(history) if history is not None else []
        chat["turn_history"], chat["turn_offset"] = _page_turns(turns, request)
        return chat

    @app.get("/api/chat/load/{chat_id}")
    async def chat_load(chat_id: str, request: fastapi.Request):
        """Loads a specific chat by its id"""
        uctx, username = await _get_uctx(request)
        try:
            success = await uctx.chat.load(chat_id)
        except Exception as e:
            return api_result(f"error while loading chat: {core.detail_error(e)}", success=False)

        if not success:
            index = uctx.chat._find_index(chat_id)
            chat = dict(uctx.chat.data[index]) if index is not None else {}
            return api_result(await _with_turns(chat, uctx, chat_id, request), success=True)

        # origin lets the tab that asked for the switch ignore its own echo
        await channel.websocket_manager.broadcast({
            "type": "chat_switched",
            "id": chat_id,
            "origin": request.headers.get("x-client-id"),
        }, username=username)

        # build the response from the target index: a background run still
        # owns the public Chat.current property until it finishes
        index = uctx.chat._find_index(chat_id)
        # opening a chat clears its unread dot (left by a scheduled result)
        if index is not None and (uctx.chat.data[index].get("metadata") or {}).get("unread"):
            uctx.chat.update_metadata("unread", False, index=index)
            await channel.websocket_manager.broadcast(
                {"type": "chat_metadata_updated", "id": chat_id, "unread": False}, username=username)
        chat = dict(uctx.chat.data[index]) if index is not None else {}
        return api_result(await _with_turns(chat, uctx, chat_id, request), success=True)

    @app.get("/api/chat/current")
    async def chat_get_current(request: fastapi.Request):
        """Gives you the currently loaded chat's data"""
        uctx, _ = await _get_uctx(request)

        try:
            index = uctx.chat._current
            chat = dict(uctx.chat.data[index]) if index is not None else None
            if chat is None:
                raise ValueError("No chat loaded")
        except Exception:
            # No chat loaded yet, create a new one
            await uctx.chat.new()
            chat = dict(uctx.chat.data[uctx.chat._current])

        return api_result(await _with_turns(chat, uctx, chat["id"], request))

    @app.get("/api/commands")
    async def list_commands(request: fastapi.Request):
        """the slash commands this user may run, for the suggestions shown while typing
        one: [{usage: "/chat rename <name>", name: "chat", description, group}]. a user
        who can't run admin commands only gets the public ones (Commands.PUBLIC_COMMANDS)"""
        _, username = await _get_uctx(request)
        prefix = (core.config.get("core") or {}).get("cmd_prefix", "/") or "/"
        authorized = channel._commands_authorized_for(username)
        public = core.commands.Commands.PUBLIC_COMMANDS
        listed, seen = [], set()
        for group, commands in core.commands.get_commands(channel.manager.modules).items():
            for usage, description in commands.items():
                # "" is a spacer in the /help listing
                if not usage or usage in seen or not usage.startswith(prefix):
                    continue
                name = usage[len(prefix):].split(" ", 1)[0]
                if not name or (not authorized and name not in public):
                    continue
                seen.add(usage)
                listed.append({"usage": usage, "name": name, "description": description or "", "group": group})
        return api_result({"prefix": prefix, "commands": listed})

    @app.get("/api/chat/export")
    async def chat_export(request: fastapi.Request):
        """Gives you the chat history as a human-readable string, which you can save to a file or do whatever else with"""
        uctx, _ = await _get_uctx(request)
        return api_result(await uctx.chat.export())

    @app.get("/api/chat/export/{chat_id}")
    async def chat_export_by_id(chat_id: str, request: fastapi.Request):
        """Exports one chat by id as a human-readable string (independent of the current chat)"""
        uctx, _ = await _get_uctx(request)
        try:
            return api_result(await uctx.chat.export(chat_id))
        except Exception as e:
            return api_result(core.detail_error(e), success=False)

    @app.get("/api/chats")
    async def get_chats(request: fastapi.Request):
        """Returns a list of all chats, with pagination"""
        uctx, _ = await _get_uctx(request)
        offset = int(request.query_params.get("offset", 0))
        limit = int(request.query_params.get("limit", 50))
        category = request.query_params.get("category", None)

        all_chats = uctx.chat.get_all()
        if category:
            all_chats = [c for c in all_chats if c.get("category") == category]

        paginated = all_chats[offset:offset + limit]
        has_more = offset + limit < len(all_chats)

        return api_result({"messages": paginated, "has_more": has_more}, success=True)

    @app.get("/api/chats/categories")
    async def get_chat_categories(request: fastapi.Request):
        """Returns a list of all existing chat categories"""
        uctx, _ = await _get_uctx(request)
        return api_result(uctx.chat.get_categories(), True)

    @app.get("/api/chats/category_counts")
    async def get_chat_category_counts(request: fastapi.Request):
        """Returns how many chats each category holds, as {category: count}"""
        uctx, _ = await _get_uctx(request)
        counts = {}
        for chat in uctx.chat.get_all():
            category = chat.get("category")
            counts[category] = counts.get(category, 0) + 1
        return api_result(counts, True)

    @app.post("/api/chats/search")
    async def search_chats(request: fastapi.Request):
        """Searches across all chats for messages matching a query"""
        uctx, _ = await _get_uctx(request)
        data = await request.json()
        query = data.get("query", "").strip()
        search_in_content = data.get("search_in_content", True)
        category = data.get("category")

        if not query:
            return api_result([])

        results = await uctx.chat.search(query)

        if category and category != 'general':
            results = [r for r in results if r.get('category') == category]
        elif category == 'general':
            results = [r for r in results if not r.get('category') or r.get('category') == 'general']

        return api_result(results)

    @app.get("/api/chat/prompt")
    async def get_prompt(request: fastapi.Request):
        uctx, _ = await _get_uctx(request)
        sysprompt = await uctx.get(system_prompt=True, end_prompt=False, history=False)
        if isinstance(sysprompt, core.api.APIError):
            return api_result(sysprompt, success=False)

        # no system prompt at all (--pure, every prompt module off): an empty list,
        # which used to 500 here and take the whole Settings modal down with it
        if not sysprompt:
            return api_result("")
        return api_result(sysprompt[-1].get("content"))

    # -- POST
    @app.post("/api/chat/new")
    async def chat_new(request: fastapi.Request):
        """Creates a new chat"""
        uctx, _ = await _get_uctx(request)
        category = "general"
        title = None
        metadata = None
        try:
            body = await request.json()
            if body:
                category = body.get("category", "general")
                title = body.get("title")
                metadata = body.get("metadata")
        except Exception:
            pass

        if not isinstance(category, str) or not category.strip():
            category = "general"
        if not category_allowed(category, metadata):
            return api_result(f"{category} is a built-in category for its own kind of chat", success=False)

        kwargs = {"category": category}
        if title:
            kwargs["title"] = title
        if isinstance(metadata, dict):
            kwargs["metadata"] = metadata

        return api_result(await uctx.chat.new(**kwargs))

    @app.post("/api/chat/rename/{chat_id}")
    async def chat_rename(chat_id: str, request: fastapi.Request):
        """Renames a chat by its ID"""
        uctx, _ = await _get_uctx(request)
        try:
            data = await request.json()
            new_title = data.get('title', '').strip()
            if not new_title:
                return api_result("Title cannot be empty", success=False)

            index = uctx.chat._find_index(chat_id)
            if index is None:
                return api_result("Chat not found", success=False)

            await uctx.chat.set("title", new_title, index=index)

            return api_result(success=True)
        except Exception as e:
            return api_result(str(e), success=False)

    @app.post("/api/chat/delete/{chat_id}")
    async def chat_delete(chat_id: str, request: fastapi.Request):
        """Deletes a chat by its ID"""
        uctx, username = await _get_uctx(request)
        # drop the pending hook before cancelling: a draining worker could
        # otherwise fire it while the chat is being removed
        channel.websocket_manager.deferred_switches.pop((username, chat_id), None)
        await channel.websocket_manager.cancel_chat_runs(username, chat_id)
        await uctx.chat.delete(chat_id)
        return api_result(success=True)

    @app.post("/api/chat/category/{chat_id}")
    async def chat_set_category(chat_id: str, request: fastapi.Request):
        """Changes the category of a chat by its ID"""
        uctx, _ = await _get_uctx(request)
        try:
            data = await request.json()
            new_category = data.get('category', 'general').strip()
            if not new_category:
                return api_result("Category cannot be empty", success=False)

            index = uctx.chat._find_index(chat_id)
            if index is None:
                return api_result("Chat not found", success=False)

            if not category_allowed(new_category, uctx.chat.get("metadata", index=index)):
                return api_result(f"That chat can't go in {new_category}", success=False)

            await uctx.chat.set("category", new_category, index=index)

            return api_result(success=True)
        except Exception as e:
            return api_result(str(e), success=False)

    @app.post("/api/chat/meeting_room/{chat_id}")
    async def chat_set_meeting_room(chat_id: str, request: fastapi.Request):
        """Marks or unmarks a chat as a meeting room (multiple meetings in one chat)"""
        uctx, username = await _get_uctx(request)
        try:
            data = await request.json()
            enabled = bool(data.get("enabled"))

            index = uctx.chat._find_index(chat_id)
            if index is None:
                return api_result("Chat not found", success=False)

            uctx.chat.update_metadata("meeting_room", enabled, index=index)

            await channel.websocket_manager.broadcast({
                "type": "chat_metadata_updated",
                "id": uctx.chat.data[index].get("id"),
                "metadata": uctx.chat.data[index].get("metadata"),
            }, username=username)

            return api_result(success=True)
        except Exception as e:
            return api_result(str(e), success=False)

    @app.post("/api/chat/meeting_attendees/{chat_id}")
    async def chat_set_meeting_attendees(chat_id: str, request: fastapi.Request):
        """Remembers who attends a meeting room, so its next meeting starts pre-filled"""
        uctx, username = await _get_uctx(request)
        try:
            data = await request.json()
            names = data.get("attendees") or []
            if not isinstance(names, list):
                return api_result("attendees must be a list of names", success=False)
            names = [str(n).strip()[:100] for n in names if str(n).strip()][:50]

            index = uctx.chat._find_index(chat_id)
            if index is None:
                return api_result("Chat not found", success=False)

            uctx.chat.update_metadata("meeting_attendees", names, index=index)

            await channel.websocket_manager.broadcast({
                "type": "chat_metadata_updated",
                "id": uctx.chat.data[index].get("id"),
                "metadata": uctx.chat.data[index].get("metadata"),
            }, username=username)

            return api_result(success=True)
        except Exception as e:
            return api_result(str(e), success=False)

    @app.post("/api/chat/meeting/boundary/{chat_id}")
    async def chat_meeting_boundary(chat_id: str, request: fastapi.Request):
        """Appends a meeting boundary marker to a chat, isolating the new meeting's
        context from previous meetings (no-op on an empty chat)"""
        uctx, username = await _get_uctx(request)
        try:
            try:
                data = await request.json()
            except Exception:
                data = {}

            index = uctx.chat._find_index(chat_id)
            if index is None:
                return api_result("Chat not found", success=False)

            # a meeting can start while another chat is being viewed: write
            # straight into the target chat's canonical history
            history = await uctx.chat.get_messages(chat_id)
            if history is None:
                return api_result("Chat not found", success=False)
            if not history:
                # first meeting in a fresh room needs no divider
                return api_result({"appended": False}, success=True)

            now = datetime.datetime.now()
            await history.add({
                "role": "user",
                "content": f"New meeting · {now.strftime('%Y-%m-%d %H:%M')}",
                "_metadata": {
                    "signal": "MEETING_CUTOFF",
                    "meeting": {
                        "startedAt": now.isoformat(),
                        "title": data.get("title") or "",
                    },
                },
            })

            return api_result({"appended": True}, success=True)
        except Exception as e:
            return api_result(str(e), success=False)

    # keep this catch-all after the specific /api/chat/* routes
    @app.get("/api/chat/{chat_id}")
    async def chat_read(chat_id: str, request: fastapi.Request):
        """Read a chat's history without changing the backend's viewed chat."""
        uctx, _ = await _get_uctx(request)
        index = uctx.chat._find_index(chat_id)
        if index is None:
            return api_result("Chat not found", success=False)
        chat = dict(uctx.chat.data[index])
        return api_result(await _with_turns(chat, uctx, chat_id, request), success=True)

    @app.get("/api/chat/{chat_id}/turns")
    async def chat_older_turns(chat_id: str, request: fastapi.Request, before: int, limit: int = 20):
        """The turns that start before message index `before`, at most `limit` of the newest
        of them: the next page up when a chat's history is scrolled. turn_offset is how many
        turns are still older than the page"""
        uctx, _ = await _get_uctx(request)
        if uctx.chat._find_index(chat_id) is None:
            return api_result("Chat not found", success=False)
        history = await uctx.chat.get_messages(chat_id)
        turns = await channel.group_messages(history) if history is not None else []
        older = [turn for turn in turns if turn.get("first_message_index", 0) < before]
        page = older[-max(1, min(limit, 200)):]
        return api_result({"turns": page, "turn_offset": len(older) - len(page)}, success=True)

    # --- Settings
    # -- GET
    @app.get("/api/settings/load")
    async def settings_load(request: fastapi.Request):
        """Returns the core's config object as a json object, merged with per-user config."""
        username = request.session.get("username")
        global_config = dict(core.config.config)
        if username:
            merged = core.config._merge_user_config_over(global_config, username)
            return api_result(merged)

        # No username: still fill in defaults for sections migrated to per-user config.
        merged = dict(global_config)
        for k, v in core.config.default_config.items():
            if k not in merged:
                merged[k] = v
        return api_result(merged)

    @app.get("/api/settings/get_module_info")
    async def get_module_info():
        """Returns the schemas (descriptions, settings schemas, etc) for all modules and core config sections"""
        module_info = {}

        # Add module/channel settings schemas
        for module_name, module_data in core.config.get_module_structure().items():
            metadata = module_data.get("metadata", {})
            settings_schema = module_data.get("settings", {})

            if module_name not in module_info.keys():
                module_info[module_name] = {
                    "description": metadata.get("doc", ""),
                    "unsafe": metadata.get("unsafe", False),
                    "category": metadata.get("category", ""),
                    "settings_schema": settings_schema
                }

        # Add core config sections settings schemas
        core_structure = core.config.get_core_settings_structure()
        for section_name, section_data in core_structure.items():
            if section_name not in module_info.keys():
                module_info[section_name] = {
                    "description": section_data.get("metadata", {}).get("doc", ""),
                    "unsafe": section_data.get("metadata", {}).get("unsafe", False),
                    "settings_schema": section_data.get("settings", {})
                }

        # the voice picker offers exactly the voices the TTS server advertises (GET /v1/voices),
        # so its options are only known at runtime. a copy, so the shared schema isn't changed
        voice_schema = module_info.get("api", {}).get("settings_schema", {}).get("voice_output_voice")
        if voice_schema is not None:
            voice_schema = module_info["api"]["settings_schema"]["voice_output_voice"] = dict(voice_schema)
            offered = await core.tts.fetch_voices()
            voice_schema["type"] = "select"
            voice_schema["options"] = {v["name"]: v["description"] for v in offered["voices"]}
            voice_schema["default"] = offered["default"]
            if not offered["voices"]:
                voice_schema["description"] += (" No voices are listed because the TTS server isn't set up"
                                                 " (tts_server_url) or can't be reached.")

        return api_result(module_info)

    @app.get("/api/check_connection")
    async def check_connection():
        """returns True if the backend is connected to the AI API, else False"""
        if channel.manager.API.connected:
            return api_result(True, success=True)
        else:
            return api_result("not connected", success=False)

    @app.get("/api/models")
    async def models_get():
        """Returns a list of all available AI models"""
        result = await channel.manager.API.list_models()
        if isinstance(result, core.api.APIError):
            return api_result(str(result), success=False)

        return api_result(result)

    @app.post("/api/voice/transcribe")
    async def voice_transcribe(request: fastapi.Request):
        """Transcribes recorded audio (16kHz mono WAV, in memory) using the configured STT engine, and returns the text."""
        body = await request.json()
        audio_b64 = body.get("audio_data", "")
        audio_format = body.get("format", "wav")

        if not audio_b64:
            return api_result("No audio data provided", success=False)

        # per-user voice settings: language + vocabulary hint
        language = core.config.get("api", "voice_language", default="en") or "auto"
        hotwords = core.config.get("api", "voice_hotwords", default="") or ""

        try:
            text = await core.stt.transcribe(
                base64.b64decode(audio_b64),
                language=language,
                prompt=hotwords or None,
                audio_format=audio_format
            )
        except core.stt.STTError as e:
            return api_result(str(e), success=False)
        except Exception as e:
            return api_result(f"Transcription failed: {core.detail_error(e)}", success=False)

        return api_result({"text": text}, success=True)

    # -- reading replies aloud (text-to-speech): the browser asks for a plan (the reply
    # cleaned for speech, split into pieces with their language), then fetches and plays
    # the pieces in order, so playback starts after the first piece

    @app.post("/api/voice/speech_plan")
    async def voice_speech_plan(request: fastapi.Request):
        if not core.tts.server_url():
            return api_result("Reading aloud is not configured (tts_server_url)", success=False)
        body = await request.json()
        text = str(body.get("text") or "")[:100_000]
        try:
            pieces = core.tts.plan(text)
        except Exception as e:
            return api_result(f"Could not prepare the text for speech: {core.detail_error(e)}", success=False)
        return api_result({"pieces": pieces}, success=True)

    @app.post("/api/voice/speak")
    async def voice_speak(request: fastapi.Request):
        """Streams one piece of the plan as raw 16-bit mono PCM (rate in X-Sample-Rate), passed
        through from the TTS server as it is generated, so the browser can start playing early."""
        body = await request.json()
        text = str(body.get("text") or "").strip()[:core.tts.MAX_PIECE_CHARS + 100]
        if not text:
            return api_result("No text to speak", success=False)
        try:
            sample_rate, chunks = await core.tts.open_speech(text, str(body.get("language") or ""))
        except core.tts.TTSError as e:
            return api_result(str(e), success=False)
        except Exception as e:
            return api_result(f"Speech failed: {core.detail_error(e)}", success=False)
        return fastapi.responses.StreamingResponse(
            chunks, media_type="audio/pcm",
            headers={"X-Sample-Rate": str(sample_rate), "Cache-Control": "no-store"}
        )

    @app.post("/api/meeting/diarize")
    async def meeting_diarize(request: fastapi.Request):
        """Transcribes a finished meeting recording with speaker labels.

        Multipart form with one `file` per recorder session, in order. Returns segments
        [{start, end, speaker, text}]."""
        if not channel.config.get("stt_diarize_meetings", False):
            return api_result("Meeting diarization is turned off (stt_diarize_meetings)", success=False)

        form = await request.form()
        try:
            parts = []
            for i, upload in enumerate(form.getlist("file")):
                if hasattr(upload, "read"):
                    parts.append((upload.filename or f"part{i}.webm", await upload.read(),
                                  upload.content_type or "application/octet-stream"))
        finally:
            await form.close()
        if not parts:
            return api_result("No audio uploaded", success=False)

        try:
            segments = await core.stt.transcribe_meeting(parts)
        except core.stt.STTError as e:
            return api_result(str(e), success=False)
        except Exception as e:
            return api_result(f"Diarization failed: {core.detail_error(e)}", success=False)

        return api_result({"segments": segments}, success=True)

    # meeting sessions: the browser streams each recorder chunk through here while the
    # meeting runs, so the speech server has transcribed all but the last window by the
    # time it stops. the server's session id stays tied to the user who opened it.
    meeting_owners = {}

    def _meeting_owner_ok(request, session_id):
        return session_id in meeting_owners and meeting_owners[session_id] == getattr(request.state, "username", None)

    @app.post("/api/meeting/session/start")
    async def meeting_session_start(request: fastapi.Request):
        if not channel.config.get("stt_diarize_meetings", False):
            return api_result("Meeting diarization is turned off (stt_diarize_meetings)", success=False)
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            max_speakers = int((body or {}).get("max_speakers") or 0)
        except (TypeError, ValueError):
            max_speakers = 0
        max_speakers = max_speakers if 2 <= max_speakers <= 32 else None
        try:
            session_id = await core.stt.meeting_session_start(max_speakers)
        except core.stt.STTError as e:
            return api_result(str(e), success=False)
        meeting_owners[session_id] = getattr(request.state, "username", None)
        return api_result({"id": session_id}, success=True)

    @app.post("/api/meeting/session/{session_id}/audio")
    async def meeting_session_audio(session_id: str, request: fastapi.Request):
        if not _meeting_owner_ok(request, session_id):
            return api_result("Unknown meeting session", success=False)
        form = await request.form()
        try:
            upload = form.get("file")
            part = int(form.get("part") or 1)
            seq = int(form["seq"]) if form.get("seq") not in (None, "") else None
            if not hasattr(upload, "read"):
                return api_result("No audio uploaded", success=False)
            data = await upload.read()
            name, ctype = upload.filename or "chunk.webm", upload.content_type or "application/octet-stream"
        except ValueError:
            return api_result("Invalid part or piece number", success=False)
        finally:
            await form.close()
        try:
            await core.stt.meeting_session_append(session_id, part, name, data, ctype, seq)
        except core.stt.STTError as e:
            return api_result(str(e), success=False)
        return api_result(True, success=True)

    @app.post("/api/meeting/session/{session_id}/finish")
    async def meeting_session_finish(session_id: str, request: fastapi.Request):
        if not _meeting_owner_ok(request, session_id):
            return api_result("Unknown meeting session", success=False)
        meeting_owners.pop(session_id, None)
        try:
            segments = await core.stt.meeting_session_finish(session_id)
        except core.stt.STTError as e:
            return api_result(str(e), success=False)
        except Exception as e:
            return api_result(f"Diarization failed: {core.detail_error(e)}", success=False)
        return api_result({"segments": segments}, success=True)

    @app.post("/api/meeting/session/{session_id}/discard")
    async def meeting_session_discard(session_id: str, request: fastapi.Request):
        if not _meeting_owner_ok(request, session_id):
            return api_result("Unknown meeting session", success=False)
        meeting_owners.pop(session_id, None)
        await core.stt.meeting_session_discard(session_id)
        return api_result(True, success=True)

    # -- POST
    @app.post("/api/settings/save")
    async def settings_save(request: fastapi.Request):
        """Saves config data to the backend. Separates per-user settings from global settings."""
        data = await request.json()

        changed_modules = list(data.get("changed_modules", []))
        data.pop("changed_modules", None)
        replace_paths = _parse_replace_paths(data.pop("replace_paths", None))
        toggles = data.pop("toggles", None)

        username = request.session.get("username")

        # merge into the config as it is on disk now (a no-op when unchanged), not an
        # in-memory copy that a hand edit or another writer may have moved past. the
        # payload is only the changed values, so if the file reads back empty or cut short,
        # saving would leave little else in config.yml: keep the copy in memory and refuse
        in_memory = dict(core.config.config)
        core.config.config.load()
        if not all(isinstance(core.config.config.get(s), dict) for s in REQUIRED_CONFIG_SECTIONS):
            core.config.config.load(in_memory)
            channel.log(channel.name, "settings save refused: config.yml reads back empty or incomplete")
            return api_result("config.yml couldn't be read (it looks empty or cut short), so nothing was "
                              "saved. Check the file and try again.", success=False)

        if username:
            # Separate per-user from global settings
            per_user_data = {}
            global_data = {}

            for key, value in data.items():
                if key in core.config.PER_USER_KEYS:
                    per_user_data[key] = value
                elif key == "core":
                    for ck, cv in (value if isinstance(value, dict) else {}).items():
                        if ck in core.config.PER_USER_CORE_KEYS:
                            per_user_data.setdefault("core", {})[ck] = cv
                        else:
                            global_data.setdefault("core", {})[ck] = cv
                else:
                    global_data[key] = value

            if per_user_data:
                user_cfg = core.config.load_user_config(username)
                user_cfg = core.config._deep_merge(user_cfg, per_user_data)
                _apply_replace_paths(user_cfg, per_user_data, replace_paths)
                core.config.save_user_config(username, user_cfg)

            # only admins can persist global (instance-wide) settings, which includes all
            # module settings; for non-admins, global_data is dropped (UX gating is in the
            # frontend too)
            if not _require_admin(request):
                global_data = {}
                toggles = None
                changed_modules = []

            if global_data or toggles:
                # merged, not replaced: the payload doesn't hold everything in config.yml (per-user
                # keys are split out above), and loading it as-is would wipe the rest
                merged = core.config._deep_merge(dict(core.config.config), global_data)
                _apply_replace_paths(merged, global_data, replace_paths)
                _apply_toggles(merged, toggles)
                core.config.config.load(merged)
                core.config.config.save()
        else:
            merged = core.config._deep_merge(dict(core.config.config), data)
            _apply_replace_paths(merged, data, replace_paths)
            _apply_toggles(merged, toggles)
            result = core.config.config.load(merged)
            core.config.config.save()
            if not result:
                return api_result(success=False)

        # Reload modules that had their settings changed
        if changed_modules:
            for module_name in changed_modules:
                try:
                    await channel.manager.reload_module(module_name)
                except Exception as e:
                    channel.log(channel.name, f"Error reloading module {module_name}: {core.detail_error(e)}")

        # reload all webui extensions
        channel.setup_ui_extensions()

        return api_result(success=True)

    @app.post("/api/settings/detected_timezone")
    async def set_detected_timezone(request: fastapi.Request):
        """Stores the browser-detected IANA timezone for the current user (per-user).

        The time module consults this only when the user hasn't set an explicit
        timezone override, so the AI's "current time" reflects the user's zone
        instead of the server's. An empty string clears the stored value."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        tz = (body.get("timezone") or "").strip()

        # empty is allowed (clears detection); otherwise it must resolve to a
        # real zone. validated via ZoneInfo() rather than available_timezones()
        # so convenience names browsers report (e.g. "UTC") are accepted, and so
        # the whole zone database isn't re-scanned on every request
        if tz:
            try:
                zoneinfo.ZoneInfo(tz)
            except Exception:
                return api_result("invalid timezone", success=False)

        path = core.get_data_path("detected_timezone")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(tz)

        return api_result(success=True)

    # --- User management (admin only)
    def _require_admin(request):
        """Check if user is admin, re-validating against user store."""
        username = request.session.get("username")
        if not username:
            return False
        user = channel.user_manager.get_user(username)
        if not user:
            return False
        return user.get("role") == "admin"

    def _system_authorize(request):
        """Gate for system-level endpoints (restart/reconnect/logs).
        multi-user mode (require_login) requires an admin; single-user mode
        has no role concept and keeps working as before"""
        if not channel.config.get("require_login", False):
            return True
        return _require_admin(request)

    def _verify_csrf(request):
        """Verify CSRF token using double submit cookie pattern."""
        session_csrf = request.session.get("_csrf")
        header_csrf = request.headers.get("x-csrf-token", "")
        if not session_csrf or not header_csrf:
            return False
        return secrets.compare_digest(session_csrf, header_csrf)

    # ------------------
    # WebUI extensions: module assets (/ext-assets/) and module api routes (/api/ext/).
    # copied from upstream channels/webui/server.py; this fork's changes are marked "fork:".
    # handlers run as the logged-in user (auth_middleware sets core.current_user)
    # ------------------
    # serve module-provided assets (<module>/webui/assets/) under /ext-assets/.
    @app.get("/ext-assets/{module_name}/{asset_path:path}")
    async def ext_module_assets(module_name: str, asset_path: str):
        module = channel.manager.modules.get(module_name)
        if module is not None and channel._ui_extension_enabled(module):
            mounts = getattr(module, "asset_mounts", None) or {}
            norm = str(asset_path).replace("\\", "/").lstrip("/")
            for prefix, root in mounts.items():
                prefix = str(prefix).strip("/").lower()
                root = os.path.expanduser(str(root)) if root else ""
                if not prefix or not root or not os.path.isdir(root):
                    continue
                if norm == prefix or norm.startswith(prefix + "/"):
                    rel = norm[len(prefix):].lstrip("/")
                    root_real = os.path.realpath(root)
                    full_path = os.path.realpath(os.path.join(root, rel))
                    if not full_path.startswith(root_real + os.sep) or not os.path.isfile(full_path):
                        raise fastapi.HTTPException(status_code=404, detail="Asset not found")
                    # -- AI GENERATED CODE (Qwen3.8 Flash Next) :: (11-10-2026) harness:openlumara
                    # no Cache-Control meant heuristic browser caching: an
                    # edited asset could stay stale in the webview long past
                    # a reload (the ?v= bump ritual). no-cache revalidates
                    # every use; FileResponse's ETag/Last-Modified answer
                    # with a cheap 304 while unchanged.
                    return fastapi.responses.FileResponse(
                        full_path, headers={"Cache-Control": "no-cache"})

        # default: <module>/webui/assets/
        module_dir = channel._ui_asset_dirs().get(module_name)
        if module_dir is None:
            raise fastapi.HTTPException(status_code=404, detail="Unknown module or no assets")

        module_root = os.path.realpath(module_dir)
        full_path = os.path.realpath(os.path.join(module_dir, asset_path))

        if not full_path.startswith(module_root + os.sep) or not os.path.isfile(full_path):
            raise fastapi.HTTPException(status_code=404, detail="Asset not found")

        # (see the asset_mounts branch above: no-cache forces revalidation,
        # so module assets never serve stale after an edit)
        return fastapi.responses.FileResponse(
            full_path, headers={"Cache-Control": "no-cache"})

    def _ui_api_lookup(module_name, route_path, method, request):
        """resolve /api/ext/<module>/<path> to a bound handler.
        returns (handler, None) on success or (None, reason) on miss."""
        module = channel.manager.modules.get(module_name)
        if module is None:
            return None, "unknown module"
        
        if not channel._ui_extension_enabled(module):
            return None, "webui extension disabled"
        
        wanted_path = str(route_path).strip("/").lower()
        route_exists = False
        for klass in type(module).__mro__:
            for attr_name, attr in vars(klass).items():
                meta = getattr(attr, "_ui_route", None)
                if not meta or meta["path"] != wanted_path:
                    continue
                route_exists = True
                if meta["method"] != method:
                    continue

                # fork: admin_only means this fork's admin role (upstream: enable_admin_settings)
                if meta.get("admin_only", True) and not _system_authorize(request):
                    return None, "admin-only"
                return getattr(module, attr_name), None
            
        if not route_exists:
            return None, "route not found"
        return None, f"route only accepts {'GET' if method != 'GET' else 'POST'}"

    @app.api_route("/api/ext/{module_name}/{route_path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def ext_api(module_name: str, route_path: str, request: fastapi.Request):
        """forwards to a module handler marked with the @webui.route decorator"""
        # fork: writes need the CSRF token, like the fork's other api routes (simpleApiPost sends it)
        if request.method != "GET" and channel.config.get("require_login", False) and not _verify_csrf(request):
            return fastapi.responses.JSONResponse(
                api_result("CSRF token missing or invalid", success=False), status_code=403)

        handler, reason = _ui_api_lookup(module_name, route_path, request.method, request)
        if handler is None:
            if reason == "admin-only":
                status = 403
            elif "accepts" in reason:
                status = 405
            else:
                status = 404
            return fastapi.responses.JSONResponse(api_result(reason, success=False), status_code=status)

        await channel._set_as_active_channel()

        body = None
        if request.method != "GET":
            try:
                body = await request.json()
            except Exception:
                body = None

        try:
            outcome = await handler(body=body, query=dict(request.query_params))
        except Exception as e:
            channel.log("webui", f"ext api error {module_name}/{route_path}: {core.detail_error(e)}")
            return api_result(core.detail_error(e), success=False)

        # unwrap the module-side self.result() convention into the api envelope
        if isinstance(outcome, dict) and "status" in outcome and "content" in outcome:
            return api_result(outcome["content"], outcome["status"] == "success")
        return api_result(outcome, True)

    @app.get("/api/users")
    async def api_list_users(request: fastapi.Request):
        """List all users (admin only)."""
        if not _require_admin(request):
            return api_result("Unauthorized", success=False)
        users = channel.user_manager.list_users()
        return api_result(users)

    @app.post("/api/users")
    async def api_create_user(request: fastapi.Request):
        """Create a new user (admin only)."""
        if not _require_admin(request):
            return api_result("Unauthorized", success=False)
        if not _verify_csrf(request):
            return api_result("CSRF token missing or invalid", success=False)
        data = await request.json()
        username = data.get("username", "").strip()
        password = data.get("password", "")
        role = data.get("role", "user")

        if not username or not password:
            return api_result("Username and password are required", success=False)

        if channel.user_manager.get_user(username):
            return api_result("User already exists", success=False)

        result = channel.user_manager.create_user(username, password, role)
        if result:
            # give the new user a working per-user config by inheriting the
            # creating admin's api/model sections (without them the user would
            # be stuck on the placeholder connection defaults)
            admin_username = request.session.get("username")
            if admin_username and not core.config.load_user_config(username):
                admin_cfg = core.config.load_user_config(admin_username)
                inherited = {key: admin_cfg[key] for key in ("api", "model") if key in admin_cfg}
                if inherited:
                    core.config.save_user_config(username, inherited)

            return api_result({"username": username, "role": role})
        return api_result("Failed to create user", success=False)

    @app.patch("/api/users/{username}")
    async def api_update_user(username: str, request: fastapi.Request):
        """Update user role or password (admin only)."""
        if not _require_admin(request):
            return api_result("Unauthorized", success=False)
        if not _verify_csrf(request):
            return api_result("CSRF token missing or invalid", success=False)
        data = await request.json()

        if "role" in data:
            new_role = data["role"]
            if new_role not in ("admin", "user"):
                return api_result("Invalid role", success=False)
            if not channel.user_manager.update_role(username, new_role):
                return api_result("Failed to update role", success=False)

        if "password" in data and data["password"]:
            if not channel.user_manager.change_password(username, data["password"]):
                return api_result("Failed to change password", success=False)

        return api_result(channel.user_manager.get_user(username))

    @app.delete("/api/users/{username}")
    async def api_delete_user(username: str, request: fastapi.Request):
        """Delete a user (admin only)."""
        if not _require_admin(request):
            return api_result("Unauthorized", success=False)
        if not _verify_csrf(request):
            return api_result("CSRF token missing or invalid", success=False)

        current_user = request.session.get("username")
        if current_user == username:
            return api_result("Cannot delete yourself", success=False)

        # quiesce the user before their data folder goes: disconnect them so no
        # new message can start mid-deletion, stop their stream, and write their
        # chat's pending (debounced) saves now rather than into a missing folder
        # later (written, not dropped: if the deletion fails, nothing is lost)
        await channel.websocket_manager.close_where(username=username, code=4001, reason="User deleted")
        channel.websocket_manager.purge_deferred(username)
        await channel.websocket_manager.cancel_user_commands(username)
        await channel.websocket_manager.cancel_user_runs(username)
        user_context = channel.user_contexts.get(username)
        if user_context is not None:
            await user_context.chat.flush_pending_saves()

        # then let modules stop per-user background work and close per-user files
        # (eg. memory's sqlite database): on windows an open file makes the
        # folder deletion fail halfway, after the account itself is already gone
        for module in channel.manager.modules.values():
            try:
                await module.on_before_user_delete(username)
            except Exception as e:
                channel.log("error", f"{module.name}: error in on_before_user_delete(): {core.detail_error(e)}")

        # delete_user() is synchronous, so nothing can run between the hooks above and the deletion
        if not channel.user_manager.delete_user(username):
            return api_result("Failed to delete user", success=False)

        # evict the cached per-user context so that a user recreated with the
        # same name can't inherit the deleted user's in-memory chat state (whose
        # storage paths point at the deleted data dir)
        await channel._discard_user_context(username)

        # their scheduled jobs went with their data folder
        channel.manager.scheduler.forget_owner(username)

        # drop each module's per-user in-memory state (per-user storage caches)
        for module in channel.manager.modules.values():
            try:
                await module.on_user_deleted(username)
            except Exception as e:
                channel.log("error", f"{module.name}: error in on_user_deleted(): {core.detail_error(e)}")
        # again: a client may have reconnected while the steps above were running
        await channel.websocket_manager.close_where(username=username, code=4001, reason="User deleted")

        return api_result(success=True)

    @app.post("/api/reconnect")
    async def reconnect(request: fastapi.Request):
        """Disconnects and then reconnects the API (admin only in multi-user mode)."""
        if not _system_authorize(request):
            return api_result("Unauthorized", success=False)
        result = await channel.manager.API.reconnect()
        if isinstance(result, core.api.APIError):
            return api_result(str(result), success=False)

        return api_result(success=True)

    # ----------------------------
    # Artifact (live site preview) API
    # ----------------------------
    # site files are served under /api/artifact/{token}/..., where the token is
    # signed and names the user + one site folder. the session cookie can't be
    # used: the preview iframe has an opaque origin (see the CSP below), so the
    # page's own requests for its images/css/pages are cross-site and the
    # SameSite=Lax cookie is never sent. relative urls inside the site keep the
    # token prefix for free. scoping it to the site means a hostile page that
    # leaks its own url exposes nothing beyond itself.
    artifact_signer = itsdangerous.URLSafeTimedSerializer(channel._get_session_secret(), salt="openlumara-artifact")

    @app.get("/api/artifact-token")
    async def artifact_token(request: fastapi.Request, sandbox: str, folder: str = ""):
        """issues the url token for one site (session-authenticated like every other /api route)"""
        username = request.session.get("username") if channel.config.get("require_login", False) else None
        folder = folder.replace("\\", "/").strip("/")
        return api_result({"token": artifact_signer.dumps({"u": username or "", "s": sandbox, "f": folder})})

    @app.get("/api/artifact/{token}/{sandbox}/{path:path}")
    async def artifact_file(token: str, sandbox: str, path: str):
        """serves a file from a coder sandbox so the in-app preview iframe can render it"""
        not_found = fastapi.responses.JSONResponse({"detail": "not found"}, status_code=404)
        coder = channel.manager.modules.get("coder")
        if not coder:
            return fastapi.responses.JSONResponse({"detail": "coder module not available"}, status_code=503)

        try:
            claims = artifact_signer.loads(token, max_age=channel.config.get("login_lifetime") * 86400)
        except itsdangerous.BadData:
            return not_found

        parts = path.replace("\\", "/").split("/")
        folder = claims.get("f", "")
        if claims.get("s") != sandbox or ".." in parts or (folder and not path.startswith(f"{folder}/")):
            return not_found

        username = claims.get("u") or None
        if channel.config.get("require_login", False):
            # a deleted account's tokens die with it
            if not username or not channel.user_manager.get_user(username):
                return not_found

        # this route skips the session middleware, so resolve the sandbox as the token's user
        user_token = core.current_user.set(username)
        try:
            full = await coder._get_sandbox_subpath(sandbox, path)   # already path-safe via core.sandbox_path
        except Exception:
            return not_found
        finally:
            core.current_user.reset(user_token)

        if not os.path.isfile(full):
            return fastapi.responses.JSONResponse({"detail": "not found"}, status_code=404)

        media = fastapi.responses.FileResponse(full)
        media.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        media.headers["Pragma"] = "no-cache"
        # served same-origin, so a hostile page the AI builds (e.g. from
        # prompt-injected content) could otherwise read the parent DOM, the
        # session cookie, and call the app API. the CSP sandbox gives the
        # document an opaque origin; allow-scripts/allow-modals keep normal
        # sites functional
        media.headers["Content-Security-Policy"] = "sandbox allow-scripts allow-modals"
        return media

    # ----------------------------
    # Site media API (the preview panel's media tab)
    # sites are addressed by sandbox + the folder holding their entry html.
    # everything resolves through the coder, so it's path-safe and per-user.
    # ----------------------------
    def _media_guard(request):
        """returns (coder, error_response)"""
        coder = channel.manager.modules.get("coder")
        if not coder:
            return None, api_result("coder module not available", success=False)
        if request.method != "GET" and channel.config.get("require_login", False) and not _verify_csrf(request):
            return None, api_result("CSRF token missing or invalid", success=False)
        return coder, None

    async def _read_upload(coder, upload):
        """reads an UploadFile, stopping one byte past the size cap instead of buffering an unbounded body"""
        max_bytes = (coder.config.get("max_media_size_mb") or 15) * 1024 * 1024
        data = await upload.read(max_bytes + 1)
        coder._check_media_size(data)
        return data

    @app.get("/api/site-media")
    async def site_media_list(request: fastapi.Request, sandbox: str, folder: str = ""):
        coder, error = _media_guard(request)
        if error:
            return error
        try:
            return api_result(await coder._list_site_media(sandbox, folder))
        except Exception as e:
            return api_result(str(e), success=False)

    @app.post("/api/site-media/upload")
    async def site_media_upload(request: fastapi.Request):
        coder, error = _media_guard(request)
        if error:
            return error

        form = await request.form()
        sandbox = form.get("sandbox") or ""
        folder = form.get("folder") or ""

        saved, errors = [], []
        try:
            for upload in form.getlist("files"):
                if not hasattr(upload, "read"):
                    continue
                try:
                    data = await _read_upload(coder, upload)
                    saved.append(await coder._save_site_media(sandbox, folder, upload.filename, data))
                except Exception as e:
                    errors.append(f"{upload.filename}: {e}")
        finally:
            await form.close()

        if errors and not saved:
            return api_result("\n".join(errors), success=False)
        return api_result({"saved": saved, "errors": errors})

    @app.post("/api/site-media/replace")
    async def site_media_replace(request: fastapi.Request):
        coder, error = _media_guard(request)
        if error:
            return error

        form = await request.form()
        try:
            upload = form.get("file")
            if not hasattr(upload, "read"):
                return api_result("No file was uploaded", success=False)
            data = await _read_upload(coder, upload)
            result = await coder._replace_site_placeholder(
                form.get("sandbox") or "", form.get("folder") or "", form.get("placeholder") or "",
                upload.filename, data)
        except Exception as e:
            return api_result(str(e), success=False)
        finally:
            await form.close()
        return api_result(result)

    @app.post("/api/site-media/import")
    async def site_media_import(request: fastapi.Request):
        coder, error = _media_guard(request)
        if error:
            return error

        body = await request.json()
        try:
            result = await coder._import_site_media(
                body.get("sandbox") or "", body.get("folder") or "", body.get("url") or "")
        except Exception as e:
            return api_result(str(e), success=False)
        return api_result(result)

    @app.post("/api/site-media/delete")
    async def site_media_delete(request: fastapi.Request):
        coder, error = _media_guard(request)
        if error:
            return error

        body = await request.json()
        try:
            await coder._delete_site_media(body.get("sandbox") or "", body.get("folder") or "", body.get("name") or "")
        except Exception as e:
            return api_result(str(e), success=False)
        return api_result(success=True)

    # ----------------------------
    # Memories API (the settings modal's memories tab)
    # always the logged-in user's own memories (the middleware sets current_user)
    # ----------------------------
    def _memory_guard(request):
        """returns (memory module, error_response)"""
        memory = channel.manager.modules.get("memory")
        if not memory:
            return None, api_result("memory module not available", success=False)
        if request.method != "GET" and channel.config.get("require_login", False) and not _verify_csrf(request):
            return None, api_result("CSRF token missing or invalid", success=False)
        return memory, None

    async def _memory_call(request, fn, *args, **kwargs):
        memory, error = _memory_guard(request)
        if error:
            return error
        try:
            return api_result(await getattr(memory, fn)(*args, **kwargs))
        except Exception as e:
            return api_result(str(e), success=False)

    @app.get("/api/memories")
    async def memories_list(request: fastapi.Request):
        """Lists the current user's memories"""
        return await _memory_call(request, "_panel_list")

    @app.get("/api/greeting-name")
    async def greeting_name(request: fastapi.Request):
        """Best name to use in the new-chat greeting, from the user's memories"""
        return await _memory_call(request, "_panel_greeting_name")

    @app.get("/api/memories/search")
    async def memories_search(request: fastapi.Request, q: str = ""):
        """Ids of the current user's memories that match q by keyword or meaning"""
        if not q.strip():
            return api_result([])
        return await _memory_call(request, "_panel_search", q.strip())

    @app.post("/api/memories")
    async def memories_add(request: fastapi.Request):
        """Adds a memory"""
        body = await request.json()
        content = str(body.get("content") or "").strip()
        if not content:
            return api_result("A memory can't be empty", success=False)
        return await _memory_call(request, "_panel_add", content, str(body.get("category") or "fact"))

    @app.patch("/api/memories/{memory_id}")
    async def memories_update(request: fastapi.Request, memory_id: str):
        """Changes a memory's content, category and/or pinned state"""
        body = await request.json()
        content = body.get("content")
        if content is not None and not str(content).strip():
            return api_result("A memory can't be empty", success=False)
        return await _memory_call(
            request, "_panel_update", memory_id,
            content=str(content).strip() if content is not None else None,
            category=body.get("category"),
            pinned=bool(body["pinned"]) if "pinned" in body else None)

    @app.delete("/api/memories/{memory_id}")
    async def memories_forget(request: fastapi.Request, memory_id: str):
        """Forgets a memory (it can be restored)"""
        return await _memory_call(request, "_panel_forget", memory_id)

    @app.post("/api/memories/{memory_id}/restore")
    async def memories_restore(request: fastapi.Request, memory_id: str):
        """Brings back a forgotten memory"""
        return await _memory_call(request, "_panel_restore", memory_id)

    # ----------------------------
    # Email accounts API (the settings modal's email tab)
    # always the logged-in user's own accounts (the middleware sets current_user);
    # passwords go in, never back out
    # ----------------------------
    async def _mail_call(request, fn, *args, **kwargs):
        mail = channel.manager.modules.get("mail")
        if not mail:
            return api_result("mail module not available", success=False)
        if request.method != "GET" and channel.config.get("require_login", False) and not _verify_csrf(request):
            return api_result("CSRF token missing or invalid", success=False)
        try:
            return api_result(await getattr(mail, fn)(*args, **kwargs))
        except Exception as e:
            return api_result(str(e), success=False)

    @app.get("/api/mail/accounts")
    async def mail_accounts(request: fastapi.Request):
        """Lists the current user's connected email accounts"""
        return await _mail_call(request, "_panel_accounts")

    @app.post("/api/mail/accounts")
    async def mail_add_account(request: fastapi.Request):
        """Connects an email account (logs in first, so only working accounts are saved)"""
        body = await request.json()
        return await _mail_call(
            request, "_panel_add_account",
            str(body.get("provider") or ""), str(body.get("email") or ""), str(body.get("password") or ""),
            imap_host=str(body.get("imap_host") or ""), imap_port=body.get("imap_port"),
            username=str(body.get("username") or ""))

    @app.post("/api/mail/accounts/{account_id}/test")
    async def mail_test_account(request: fastapi.Request, account_id: str):
        """Checks that a connected account can still log in"""
        return await _mail_call(request, "_panel_test_account", account_id)

    @app.delete("/api/mail/accounts/{account_id}")
    async def mail_remove_account(request: fastapi.Request, account_id: str):
        """Disconnects an email account and forgets its password"""
        return await _mail_call(request, "_panel_remove_account", account_id)

    # ----------------------------
    # The user's connected calendar (settings > calendar, modules/calendar/module.py)
    # always the current user's own; the password goes in, never back out
    # ----------------------------
    async def _calendar_call(request, fn, *args):
        calendar = channel.manager.modules.get("calendar")
        if not calendar:
            return api_result("calendar module not available", success=False)
        if request.method != "GET" and channel.config.get("require_login", False) and not _verify_csrf(request):
            return api_result("CSRF token missing or invalid", success=False)
        try:
            return api_result(await getattr(calendar, fn)(*args))
        except Exception as e:
            return api_result(str(e), success=False)

    @app.get("/api/calendar/account")
    async def calendar_account(request: fastapi.Request):
        """The current user's connected calendar (iCloud or Outlook), if any, and their Outlook accounts"""
        return await _calendar_call(request, "_panel_account")

    @app.post("/api/calendar/account/outlook")
    async def calendar_connect_outlook(request: fastapi.Request):
        """Puts reminders in the calendar of an Outlook account connected in Settings > Email"""
        body = await request.json()
        return await _calendar_call(request, "_panel_connect_outlook", str(body.get("account_id") or ""))

    @app.post("/api/calendar/account")
    async def calendar_connect(request: fastapi.Request):
        """Connects iCloud (signs in and lists the calendars first, so only a working account is saved)"""
        body = await request.json()
        return await _calendar_call(
            request, "_panel_connect", str(body.get("username") or ""), str(body.get("password") or ""))

    @app.post("/api/calendar/account/calendar")
    async def calendar_choose(request: fastapi.Request):
        """Picks which of the account's calendars reminders go in"""
        body = await request.json()
        return await _calendar_call(request, "_panel_choose_calendar", str(body.get("id") or body.get("url") or ""))

    @app.post("/api/calendar/account/test")
    async def calendar_test(request: fastapi.Request):
        """Reaches the connected calendar again and refreshes its list of calendars"""
        return await _calendar_call(request, "_panel_test")

    @app.delete("/api/calendar/account")
    async def calendar_disconnect(request: fastapi.Request):
        """Disconnects the calendar (an iCloud password is forgotten; an Outlook account stays in Email)"""
        return await _calendar_call(request, "_panel_disconnect")

    # ----------------------------
    # Scheduled jobs (settings > schedule, and the strip on a job's chat)
    # always the current user's own jobs (None in single-user mode)
    # ----------------------------
    def _schedule_list(owner, uctx=None):
        tz = core.scheduler.user_timezone(owner)
        result = {"jobs": [core.scheduler.job_view(job, tz) for job in channel.manager.scheduler.jobs(owner)]}
        if uctx is not None:
            result["welcome"] = channel.welcome_view(owner, uctx)
        return result

    async def _schedule_call(request, fn):
        if request.method != "GET" and channel.config.get("require_login", False) and not _verify_csrf(request):
            return api_result("CSRF token missing or invalid", success=False)
        uctx, _ = await _get_uctx(request)
        owner = core.current_user.get() or None
        try:
            await fn(owner)
            return api_result(_schedule_list(owner, uctx))
        except core.scheduler.ScheduleError as e:
            return api_result(str(e), success=False)

    @app.get("/api/schedule")
    async def schedule_list(request: fastapi.Request):
        """The current user's scheduled jobs"""
        uctx, _ = await _get_uctx(request)
        return api_result(_schedule_list(core.current_user.get() or None, uctx))

    @app.post("/api/schedule/welcome")
    async def schedule_welcome(request: fastapi.Request):
        """The Check-ins welcome chat: {} on page load makes it if the user should have it,
        {"enabled": true/false} is the switch in Settings > Schedule"""
        if channel.config.get("require_login", False) and not _verify_csrf(request):
            return api_result("CSRF token missing or invalid", success=False)
        uctx, _ = await _get_uctx(request)
        owner = core.current_user.get() or None
        body = await request.json() if await request.body() else {}
        enable = body.get("enabled") if isinstance(body, dict) else None
        created = await channel.checkins_welcome(owner, uctx, None if enable is None else bool(enable))
        result = _schedule_list(owner, uctx)
        result["created"] = created
        return api_result(result)

    @app.post("/api/schedule/{job_id}/pause")
    async def schedule_pause(request: fastapi.Request, job_id: str):
        """Pauses or resumes a job ({"paused": true/false})"""
        body = await request.json()

        async def act(owner):
            channel.manager.scheduler.pause(owner, job_id, bool(body.get("paused", True)))
        return await _schedule_call(request, act)

    @app.post("/api/schedule/{job_id}/run")
    async def schedule_run_now(request: fastapi.Request, job_id: str):
        """Runs a job now, without changing when it next runs"""
        async def act(owner):
            channel.manager.scheduler.run_now(owner, job_id)
        return await _schedule_call(request, act)

    @app.delete("/api/schedule/{job_id}")
    async def schedule_remove(request: fastapi.Request, job_id: str):
        """Deletes a job (its chat stays)"""
        async def act(owner):
            if not channel.manager.scheduler.remove(owner, job_id):
                raise core.scheduler.ScheduleError("That job doesn't exist any more.")
        return await _schedule_call(request, act)

    @app.post("/api/chat/seen/{chat_id}")
    async def chat_seen(request: fastapi.Request, chat_id: str):
        """Clears a chat's unread dot (a scheduled result arrived while it was open)"""
        if channel.config.get("require_login", False) and not _verify_csrf(request):
            return api_result("CSRF token missing or invalid", success=False)
        uctx, username = await _get_uctx(request)
        index = uctx.chat._find_index(chat_id)
        if index is None:
            return api_result("Chat not found", success=False)
        if (uctx.chat.data[index].get("metadata") or {}).get("unread"):
            uctx.chat.update_metadata("unread", False, index=index)
            await channel.websocket_manager.broadcast(
                {"type": "chat_metadata_updated", "id": chat_id, "unread": False}, username=username)
        return api_result(success=True)

    @app.get("/api/chats/unread_counts")
    async def chat_unread_counts(request: fastapi.Request):
        """How many unread chats (scheduled results not yet opened) each category has"""
        uctx, _ = await _get_uctx(request)
        counts = {}
        for chat in uctx.chat.get_all():
            if (chat.get("metadata") or {}).get("unread"):
                category = chat.get("category")
                counts[category] = counts.get(category, 0) + 1
        return api_result(counts)

    # sign in with google: the admin sets up one oauth client, every user signs in with it
    @app.get("/api/mail/google/client")
    async def mail_google_client(request: fastapi.Request):
        """The Google sign-in client's id and whether it's set up (admin only, never the secret)"""
        if not _system_authorize(request):
            return api_result("Only an admin can see this.", success=False)
        return await _mail_call(request, "_panel_google_client")

    @app.post("/api/mail/google/client")
    async def mail_set_google_client(request: fastapi.Request):
        """Saves the Google sign-in client (admin only)"""
        if not _system_authorize(request):
            return api_result("Only an admin can set up Google sign-in.", success=False)
        body = await request.json()
        return await _mail_call(
            request, "_panel_set_google_client",
            str(body.get("client_id") or ""), str(body.get("client_secret") or ""))

    @app.delete("/api/mail/google/client")
    async def mail_clear_google_client(request: fastapi.Request):
        """Removes the Google sign-in client (admin only)"""
        if not _system_authorize(request):
            return api_result("Only an admin can remove Google sign-in.", success=False)
        return await _mail_call(request, "_panel_clear_google_client")

    @app.post("/api/mail/google/start")
    async def mail_google_start(request: fastapi.Request):
        """The Google page that starts sign in with Google for the current user"""
        body = await request.json()
        return await _mail_call(
            request, "_panel_google_start",
            str(body.get("origin") or ""), mode=str(body.get("mode") or "popup"),
            login_hint=str(body.get("login_hint") or ""))

    @app.get("/api/mail/google/callback")
    async def mail_google_callback(request: fastapi.Request, state: str = "", code: str = "", error: str = ""):
        """Where Google sends the user back after sign in with Google. The state (bound to the
        user who started it, and single use) stands in for the CSRF token on this GET"""
        mail = channel.manager.modules.get("mail")
        mode = "popup"
        if not mail:
            ok, message = False, "The email module isn't running."
        else:
            mode = mail._google_signin_mode(state)
            try:
                address = await mail._panel_google_finish(state, code=code, error=error)
                ok, message = True, f"Connected {address}."
            except Exception as e:
                ok, message = False, str(e)
        return _mail_signin_page(ok, message, mode)

    # sign in with microsoft (outlook): the same shape as google's
    @app.get("/api/mail/microsoft/client")
    async def mail_microsoft_client(request: fastapi.Request):
        """The Microsoft sign-in app's id and tenant, and whether it's set up (admin only, never the secret)"""
        if not _system_authorize(request):
            return api_result("Only an admin can see this.", success=False)
        return await _mail_call(request, "_panel_microsoft_client")

    @app.post("/api/mail/microsoft/client")
    async def mail_set_microsoft_client(request: fastapi.Request):
        """Saves the Microsoft sign-in app (admin only)"""
        if not _system_authorize(request):
            return api_result("Only an admin can set up Microsoft sign-in.", success=False)
        body = await request.json()
        return await _mail_call(
            request, "_panel_set_microsoft_client",
            str(body.get("client_id") or ""), str(body.get("client_secret") or ""), str(body.get("tenant") or ""))

    @app.delete("/api/mail/microsoft/client")
    async def mail_clear_microsoft_client(request: fastapi.Request):
        """Removes the Microsoft sign-in app (admin only)"""
        if not _system_authorize(request):
            return api_result("Only an admin can remove Microsoft sign-in.", success=False)
        return await _mail_call(request, "_panel_clear_microsoft_client")

    @app.post("/api/mail/microsoft/start")
    async def mail_microsoft_start(request: fastapi.Request):
        """The Microsoft page that starts sign in with Microsoft for the current user"""
        body = await request.json()
        return await _mail_call(
            request, "_panel_microsoft_start",
            str(body.get("origin") or ""), mode=str(body.get("mode") or "popup"),
            login_hint=str(body.get("login_hint") or ""))

    @app.get("/api/mail/microsoft/callback")
    async def mail_microsoft_callback(request: fastapi.Request, state: str = "", code: str = "", error: str = "",
                                      error_description: str = ""):
        """Where Microsoft sends the user back. The state (bound to the user who started it,
        and single use) stands in for the CSRF token on this GET"""
        mail = channel.manager.modules.get("mail")
        mode = "popup"
        if not mail:
            ok, message = False, "The email module isn't running."
        else:
            mode = mail._microsoft_signin_mode(state)
            try:
                address = await mail._panel_microsoft_finish(
                    state, code=code, error=error, error_description=error_description)
                ok, message = True, f"Connected {address}."
            except Exception as e:
                ok, message = False, str(e)
        return _mail_signin_page(ok, message, mode)

    def _mail_signin_page(ok: bool, message: str, mode: str):
        """tells the settings tab how the sign-in went, then closes the popup (or goes back
        to the app when the sign-in ran in this tab)"""
        payload = json.dumps({"type": "mail-signin", "ok": ok, "message": message}).replace("<", "\\u003c")
        title = "Email connected" if ok else "Couldn't connect your email"
        text = html.escape(message)
        page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#080c14;
color:#e0ecf8;font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}}
main{{max-width:420px;padding:24px}}h1{{font-size:18px;margin:0 0 8px}}p{{margin:0 0 12px;color:#94b0d0}}
a{{color:#7fb0ff}}
</style></head>
<body><main><h1>{title}</h1><p>{text}</p><p id="next"></p></main>
<script>
const result = {payload};
const popup = {json.dumps(mode != "tab")};
const next = document.getElementById("next");
if (popup) {{
    try {{ new BroadcastChannel("ol-mail").postMessage(result); }} catch (e) {{}}
    try {{ window.opener && window.opener.postMessage(result, location.origin); }} catch (e) {{}}
    next.textContent = "You can close this window.";
    setTimeout(() => window.close(), 400);
}} else {{
    next.innerHTML = '<a href="/">Back to the app</a>';
    if (result.ok) setTimeout(() => location.replace("/"), 1500);
}}
</script></body></html>"""
        return fastapi.responses.HTMLResponse(page, headers={"Cache-Control": "no-store"})

    # ----------------------------
    # System.. stuff
    # ----------------------------
    # -- GET
    @app.get("/api/system/data")
    async def get_data():
        """returns any relevant data for the webUI to use"""
        data = {
            "max_context": core.config.get("api", "max_context"),
            # the settings modal only shows its memories tab when the module is loaded
            "memory_available": "memory" in channel.manager.modules,
            # same for the email tab and the mail module
            "mail_available": "mail" in channel.manager.modules,
            # and the schedule tab and the scheduler module
            "schedule_available": "scheduler" in channel.manager.modules,
            # and the calendar tab (connecting iCloud) and the calendar module
            "calendar_available": "calendar" in channel.manager.modules,
        }

        return api_result(data)

    @app.get("/api/system/version")
    async def system_version():
        """returns the hash of the served WebUI files, so open tabs can detect an update"""
        return fastapi.responses.JSONResponse(
            content=api_result({"version": channel._sw_version}),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/system/logs")
    async def get_logs(request: fastapi.Request):
        """returns the channel log history (admin only in multi-user mode,
        since logs may contain other users' content)"""
        if not _system_authorize(request):
            return api_result("Unauthorized", success=False)
        return api_result(list(channel.logs))

    # -- POST
    @app.post("/api/system/restart")
    async def restart_server(request: fastapi.Request):
        """restarts the server (admin only in multi-user mode)"""
        if not _system_authorize(request):
            return api_result("Unauthorized", success=False)
        await channel.manager.restart()

    # ----------------------------
    # Theme API endpoints
    # ----------------------------
    @app.get("/api/themes")
    async def get_themes():
        """Returns a list of available theme families with their supported modes (dark/light)"""
        themes_dir = os.path.join(channel.path, "themes")
        theme_list = []

        for f in os.listdir(themes_dir):
            if f.endswith('.json') and f != 'base.json':
                family_name = f[:-5]
                filepath = os.path.join(themes_dir, f)
                try:
                    with open(filepath, 'r', encoding='utf-8') as fh:
                        theme_data = json.load(fh)
                        theme_list.append({
                            "name": family_name,
                            "dark": "dark" in theme_data,
                            "light": "light" in theme_data
                        })
                except Exception as e:
                    channel.log(channel.name, f"failed to read theme {filepath}: {e}")

        theme_list.sort(key=lambda x: x["name"])
        return theme_list

    @app.get("/api/themes/{family_name}")
    async def get_theme(family_name: str):
        """Returns full theme data for a specific family"""
        themes_dir = os.path.join(channel.path, "themes")
        filepath = os.path.join(themes_dir, f"{family_name}.json")

        if not os.path.exists(filepath):
            return api_result(f"Theme family '{family_name}' not found", success=False)

        try:
            with open(filepath, 'r', encoding='utf-8') as fh:
                theme_data = json.load(fh)
            return theme_data
        except Exception as e:
            channel.log(channel.name, f"failed to load theme {filepath}: {e}")
            return api_result(f"Failed to load theme: {str(e)}", success=False)

    @app.get('/sw.js')
    async def service_worker():
        sw_template_path = os.path.join(channel.path, 'sw.js')
        with open(sw_template_path) as f:
            sw_code = f.read()

        version = channel._sw_version
        file_list = ',\n    '.join(f'"{f}"' for f in channel._sw_assets)
        sw_code = sw_code.replace('{{VERSION}}', version)
        sw_code = sw_code.replace('{{FILE_LIST}}', f'{file_list}\n')

        return fastapi.Response(
            content=sw_code,
            media_type='application/javascript',
            headers={
                'Cache-Control': 'no-cache, no-store, must-revalidate',
                'Pragma': 'no-cache',
                'Expires': '0',
            }
        )

    @app.get('/manifest.json')
    async def manifest():
        """Serve the PWA manifest."""
        with open(os.path.join(channel.path, "manifest.json")) as f:
            manifest_data = json.loads(f.read())
        return manifest_data

    @app.get('/icon-192.png')
    async def icon_192():
        """Serve the 192x192 icon for PWA."""
        return fastapi.responses.FileResponse(os.path.join(channel.path, "icon-192.png"))

    @app.get('/icon-512.png')
    async def icon_512():
        """Serve the 512x512 icon for PWA."""
        return fastapi.responses.FileResponse(os.path.join(channel.path, "icon-512.png"))

    @app.get('/favicon.ico')
    async def favicon():
        """Serve the favicon for the web interface."""
        return fastapi.responses.FileResponse(os.path.join(channel.path, "favicon.ico"))

    # ------------------
    # WebSocket endpoint
    # ------------------
    @app.websocket("/ws")
    async def websocket_endpoint(websocket: fastapi.WebSocket):
        # cross-origin guard: must run before accept(), browsers do not apply
        # CORS to WebSockets, so this is the only thing standing between a
        # hostile page and driving the agent over ws://localhost:3000/ws
        if not channel.websocket_origin_allowed(websocket):
            origin = websocket.headers.get("origin", "<missing>")
            channel.log(channel.name, f"Rejected WebSocket handshake from origin {origin}")
            await websocket.close(code=4003, reason="Cross-origin WebSocket rejected")
            return

        # WebSocket auth check: trust only the signed session contents.
        # SessionMiddleware leaves scope["session"] empty for a missing, forged
        # or expired cookie, so the mere presence of a "session" cookie proves
        # nothing (any client could send session=x and land on the global context)
        ws_username = None
        ws_sid = None
        if channel.config.get("require_login", False):
            session = websocket.scope.get("session") or {}
            if session.get("authenticated"):
                ws_username = session.get("username")
                # per-login random token: lets /logout close this session's sockets
                ws_sid = session.get("_csrf")
            if not ws_username:
                # check if rate limited
                client_ip = websocket.client.host if websocket.client else "unknown"
                now = time.time()
                reason = "Unauthorized"

                if client_ip in channel.login_attempts:
                    channel.login_attempts[client_ip] = [
                        t for t in channel.login_attempts[client_ip] if now - t < 900
                    ]
                    if len(channel.login_attempts[client_ip]) >= 5:
                        reason = "Rate limited"

                # closing before accept() turns into an HTTP 403 on the handshake,
                # which the browser reports as a bare 1006 - then the client can't
                # tell "logged out" from "network down" and retries forever.
                # accept first so it receives 4001 and goes to the login page
                await websocket.accept()
                await websocket.close(code=4001, reason=reason)
                return

        ws_mgr = channel.websocket_manager

        # the reader answers heartbeats on its own, so a command that takes a while
        # (a stop waiting for its run to save, a chat mutation) can't starve the
        # client's ping and make it force-reconnect; everything else is handled
        # below, one message at a time and in order
        inbox = asyncio.Queue()

        async def _reader():
            try:
                while True:
                    text = await websocket.receive_text()
                    try:
                        peek = json.loads(text)
                    except (ValueError, TypeError):
                        peek = None
                    if isinstance(peek, dict) and peek.get("type") == "ping":
                        ws_mgr.send(websocket, {"type": "pong", "id": peek.get("id")})
                        continue
                    inbox.put_nowait(text)
            except BaseException as e:  # disconnect (or cancellation): hand it to the loop
                inbox.put_nowait(e)
                if isinstance(e, asyncio.CancelledError):
                    raise

        reader_task = None
        try:
            await ws_mgr.connect(websocket, username=ws_username, sid=ws_sid)
            reader_task = asyncio.create_task(_reader())

            while True:
                data_text = await inbox.get()
                if isinstance(data_text, BaseException):
                    raise data_text

                data = None
                try:
                    data = json.loads(data_text)
                    msg_type = data.get("type")

                    # heartbeat: the client can't see protocol-level pings, so it
                    # uses this to spot a half-open socket (e.g. after iOS
                    # resumes a backgrounded page) and reconnect
                    if msg_type == "ping":
                        ws_mgr.send(websocket, {"type": "pong", "id": data.get("id")})
                        continue

                    # the client's copy of the streaming turn no longer lines up
                    # with a turn_delta offset: resend the whole snapshot
                    if msg_type == "resync":
                        ws_mgr.send_resume(websocket, ws_username)
                        # one snapshot per run; a terminal ack lets the client
                        # retire local runs the server no longer owns and clear
                        # its one-outstanding-request guard
                        ws_mgr.send(websocket, {"type": "resync_complete"})
                        continue

                    # Set user context for per-user data isolation
                    if ws_username:
                        core.current_user.set(ws_username)

                    # Get per-user context
                    uctx = await channel._get_user_context(ws_username) if ws_username else channel.context

                    data_chat_id = data.get("chat_id") or _current_chat_id(uctx)
                    data_run_id = data.get("run_id")

                    # slash commands bypass the run queue entirely; the receive
                    # loop stays free to answer stop/heartbeats while they work
                    if msg_type == "user_message" and isinstance(data.get("content"), str):
                        prefix, cmd, _ = await channel.commands._extract_cmd(data["content"])
                        if prefix is not None:
                            if (cmd or "").lower() == "stop":
                                active = next((
                                    entry for (user, _), entry in ws_mgr.runs.items()
                                    if user == ws_username and entry["chat_id"] == data_chat_id
                                    and entry["status"] == "running"
                                ), None)
                                if active:
                                    await ws_mgr.stop(ws_username, active["run_id"], reason="typed stop")
                                elif ws_mgr._stop_command(ws_username, chat_id=data_chat_id):
                                    pass  # a slash command was running in this chat
                                else:
                                    await ws_mgr.broadcast({
                                        "type": "error", "error": "No active run to stop",
                                        "chat_id": data_chat_id, "run_id": data_run_id,
                                    }, username=ws_username)
                                continue

                            command_run_id = data_run_id or f"cmd-{uuid.uuid4().hex}"
                            command_task = asyncio.create_task(execute_command(
                                channel, ws_mgr, data["content"], data_chat_id, ws_username, ws_sid,
                                command_run_id, data.get("client_id"),
                            ))
                            ws_mgr.register_command(ws_username, ws_sid, command_run_id, command_task,
                                                    chat_id=data_chat_id)
                            continue

                    match msg_type:
                        case "stop":
                            # run ids are client supplied: ownership is checked
                            # by the (username, run_id) key in stop()
                            await ws_mgr.stop(ws_username, data_run_id, data_chat_id, reason="stop button")
                        case "reload_messages":
                            # only the user who requested the reload should resync
                            await ws_mgr.broadcast({
                                "type": "sync",
                                "chat_id": data_chat_id,
                            }, username=ws_username)
                        case "rename":
                            new_title = data.get("title")
                            if channel and new_title:
                                rename_index = uctx.chat._find_index(data_chat_id)
                                if rename_index is not None:
                                    await uctx.chat.set("title", new_title, index=rename_index)
                                await ws_mgr.broadcast({
                                    "type": "chat_metadata_updated",
                                    "id": data_chat_id,
                                    "title": new_title,
                                    "tags": (
                                        uctx.chat.data[rename_index].get("tags") or []
                                    ) if rename_index is not None else [],
                                }, username=ws_username)
                        case "switch_chat":
                            new_chat_id = data.get("chat_id")
                            if new_chat_id:
                                try:
                                    await uctx.chat.load(new_chat_id)
                                except Exception as e:
                                    await ws_mgr.broadcast({"type": "error", "content": f"Failed to load chat: {e}"}, username=ws_username)

                                await ws_mgr.broadcast({
                                    "type": "chat_switched",
                                    "id": new_chat_id,
                                }, username=ws_username)
                        case "new_chat":
                            new_id = await uctx.chat.new()

                            await ws_mgr.broadcast({
                                "type": "chat_switched",
                                "id": new_id,
                                "buffer": []
                            }, username=ws_username)
                        case "chat_delete":
                            chat_id = data.get("chat_id")
                            if not chat_id:
                                continue

                            ws_mgr.deferred_switches.pop((ws_username, chat_id), None)
                            await ws_mgr.cancel_chat_runs(ws_username, chat_id)
                            await uctx.chat.delete(chat_id)
                            current_index = uctx.chat._current
                            current_id = (uctx.chat.data[current_index].get("id")
                                          if current_index is not None else None)
                            await ws_mgr.broadcast({
                                "type": "chat_switched",
                                "id": current_id,
                                "buffer": []
                            }, username=ws_username)
                        case "user_message":
                            text = data.get("content")
                            files_data = data.get("files")
                            target_chat_id = data.get("chat_id") or _current_chat_id(uctx)

                            if not text and not files_data:
                                continue

                            files_list = None
                            if files_data:
                                size_error = upload_size_error(files_data)
                                if size_error:
                                    # scoped to the run, so the client fails exactly
                                    # that send and gives its text/files back
                                    await ws_mgr.broadcast({
                                        "type": "error",
                                        "error": size_error,
                                        "run_id": data_run_id,
                                        "chat_id": target_chat_id,
                                    }, username=ws_username)
                                    continue

                                files_list = await decode_upload_files(files_data)

                            # the client names the site open in the preview panel; its
                            # media attachments get saved there. the note rides along in
                            # metadata so it reaches the AI without showing in the bubble
                            message = text
                            attachment_note = await save_attachments_to_site(
                                channel.manager.modules.get("coder"), data.get("site"), files_list)
                            if attachment_note:
                                message = {"content": text or "", "_metadata": {"attachment_note": attachment_note}}

                            # no view switch and no cancel: meeting transcripts and
                            # background chats target their chat by id directly
                            await ws_mgr.start_stream(
                                channel, target_chat_id, message=message, files=files_list,
                                ws_username=ws_username, run_id=data_run_id,
                                sid=ws_sid, client_id=data.get("client_id"),
                            )
                        case "message_edit":
                            index = data.get("index")
                            if index is None or index < 0:
                                continue

                            await ws_mgr.cancel_chat_runs(ws_username, data_chat_id)
                            history = await uctx.chat.get_messages(data_chat_id) if data_chat_id else None
                            if history is None:
                                await ws_mgr.broadcast({
                                    "type": "error", "error": "Chat not found", "chat_id": data_chat_id
                                }, username=ws_username)
                                continue
                            message = await history.get(index)
                            content = data.get("content")
                            filenames = data.get("filenames")

                            # new files attached during edit (same format as user_message)
                            files_data = data.get("files")
                            if files_data:
                                size_error = upload_size_error(files_data)
                                if size_error:
                                    await ws_mgr.broadcast({
                                        "type": "error",
                                        "error": size_error,
                                        "run_id": data_run_id,
                                        "chat_id": data_chat_id,
                                    }, username=ws_username)
                                    continue

                                files_list = await decode_upload_files(files_data)

                                # if the message had plain string content, convert it to blocks
                                # so file blocks can be appended
                                if isinstance(content, str):
                                    content = [{"type": "text", "text": content}]
                                    filenames = [""]

                                # keep filenames aligned with content if not provided
                                if filenames is None:
                                    filenames = ["" for _ in content]

                                for filename, file_data in files_list:
                                    block = channel._file_to_block(filename, file_data)
                                    if block is None:
                                        continue
                                    content.append(block)
                                    filenames.append(filename)

                            message["content"] = content

                            if filenames is not None:
                                message.setdefault("_metadata", {})["filenames"] = filenames

                            await history.edit(index, message)

                            await ws_mgr.broadcast({
                                "type": "sync", "chat_id": data_chat_id
                            }, username=ws_username)
                        case "message_delete":
                            index = data.get("index")
                            if index is None or index < 0:
                                continue

                            # a running stream would append after the cut
                            await ws_mgr.cancel_chat_runs(ws_username, data_chat_id)
                            history = await uctx.chat.get_messages(data_chat_id) if data_chat_id else None
                            if history is None:
                                await ws_mgr.broadcast({
                                    "type": "error", "error": "Chat not found", "chat_id": data_chat_id
                                }, username=ws_username)
                                continue
                            await history.delete_from(index)
                            await ws_mgr.broadcast({
                                "type": "sync", "chat_id": data_chat_id
                            }, username=ws_username)
                        case "message_regenerate":
                            index = data.get("index")

                            if index is not None and channel:
                                await ws_mgr.cancel_chat_runs(ws_username, data_chat_id)
                                history = await uctx.chat.get_messages(data_chat_id) if data_chat_id else None
                                if history is None:
                                    await ws_mgr.broadcast({
                                        "type": "error", "error": "Chat not found", "chat_id": data_chat_id
                                    }, username=ws_username)
                                    continue

                                last_user_message_index = await history.get_last_message_with_role("user", cutoff_index=index)

                                if last_user_message_index == -1:
                                    await ws_mgr.broadcast({
                                        "type": "error",
                                        "error": "Could not regenerate message (no preceding user message found)",
                                        "run_id": data_run_id,
                                        "chat_id": data_chat_id,
                                    }, username=ws_username)
                                    continue

                                user_message = await history.get(last_user_message_index)

                                # delete_from deletes all messages AFTER the target, so we need to do index-1
                                # max(0, index) clamps it so that it never goes below 0
                                await history.delete_from(max(0, last_user_message_index))

                                await ws_mgr.broadcast({"type": "sync", "chat_id": data_chat_id}, username=ws_username)
                                # pass the full message so _metadata survives re-sending
                                await ws_mgr.start_stream(
                                    channel, data_chat_id, user_message, ws_username=ws_username,
                                    run_id=data_run_id, sid=ws_sid, client_id=data.get("client_id"),
                                )
                        case _:
                            channel.log(channel.name, f"Unknown websocket command received: {msg_type}")

                except json.JSONDecodeError:
                    pass
                except Exception as e:
                    channel.log(channel.name, f"WebSocket command error: {core.detail_error(e)}")
                    # tell the client instead of leaving it waiting on a reply that
                    # never comes (a bad upload, an edit index past the end...)
                    if isinstance(data, dict):
                        await ws_mgr.broadcast({
                            "type": "error",
                            "error": f"Could not handle '{data.get('type')}': {core.detail_error(e)}",
                            "run_id": data.get("run_id"),
                            "chat_id": data.get("chat_id"),
                        }, username=ws_username)

        except fastapi.WebSocketDisconnect:
            pass
        except Exception as e:
            channel.log(channel.name, f"WebSocket error: {core.detail_error(e)}")
        finally:
            if reader_task is not None:
                reader_task.cancel()
            # also runs on cancellation (shutdown), so no connection is ever leaked
            ws_mgr.disconnect(websocket)

    return app

# -------------------
# Websocket Manager
# -------------------


async def execute_command(channel, ws_mgr, text, chat_id, username, sid, run_id, client_id):
    """Run a slash command as its own task, scoped by chat_id."""
    user_token = core.current_user.set(username) if username else None
    exec_token = None
    execution = None
    try:
        uctx = await channel._get_user_context(username) if username else channel.context
        history = await uctx.chat.get_messages(chat_id) if chat_id else uctx.chat.messages
        if history is None:
            history = uctx.chat.messages
        prefix, cmd, args = await channel.commands._extract_cmd(text)
        command = (cmd or "").lower()
        # /new and /chat <n> move the view pointer on purpose; /chat rename and
        # /chat category only mutate metadata and must stay scoped to chat_id
        is_chat_view = command == "chat" and (
            not args or args[0].lower() not in ("rename", "category")
        )
        view_commands = {"new", "load"}
        if is_chat_view:
            view_commands.add("chat")
        if command in ("clear", "compress"):
            await ws_mgr.cancel_chat_runs(username, chat_id)

        await ws_mgr.broadcast({
            "type": "user_message_added",
            "message": {
                "role": "user",
                "content": text,
                "_metadata": {"is_cmd": True, "ghost": channel.commands._check_if_temporary(cmd or "")},
            },
            "run_id": run_id,
            "chat_id": chat_id,
            "is_cmd": True,
        }, username=username)

        execution = core.context.ExecutionContext(
            chat=uctx.chat, channel=channel, username=username, sid=sid,
            run_id=None, chat_id=chat_id, messages=history,
        )
        view_before = None
        if uctx.chat._current is not None:
            view_before = uctx.chat.data[uctx.chat._current].get("id")
        if command not in view_commands:
            exec_token = core.current_execution.set(execution)
            # commands use the same per-chat tool set as runs
            channel.tool_loader.reset_for_new_chat()
            channel.tool_loader.restore_chat_tools()

        # a module's slash command must act on this channel, not whichever
        # other channel happened to be active last
        await channel._set_as_active_channel()

        result = await channel.commands.process_input(
            text, authorized=channel._commands_authorized_for(username)
        )
        await ws_mgr.broadcast({
            "type": "command_result",
            "run_id": run_id,
            "chat_id": chat_id,
            "command": text,
            "reply": str(result),
            "is_cmd": True,
        }, username=username)

        if command in view_commands and uctx.chat._current is not None:
            new_id = uctx.chat.data[uctx.chat._current].get("id")
            if new_id and new_id != view_before:
                await ws_mgr.broadcast({
                    "type": "chat_switched", "id": new_id, "buffer": []
                }, username=username)
    except asyncio.CancelledError:
        # stopped (stop button, typed /stop, logout): the client created a run for
        # this command and waits for a terminal event, or its spinner never clears
        ws_mgr.broadcast_nowait({
            "type": "run_cancelled",
            "reason": "stopped",
            "run_id": run_id,
            "chat_id": chat_id,
        }, username=username)
        raise
    except Exception as e:
        await ws_mgr.broadcast({
            "type": "error",
            "error": core.detail_error(e),
            "run_id": run_id,
            "chat_id": chat_id,
        }, username=username)
    finally:
        if execution is not None:
            execution.active = False
        if exec_token is not None:
            core.current_execution.reset(exec_token)
        if user_token is not None:
            core.current_user.reset(user_token)


def _utf16_len(text):
    # offsets are checked against JS string lengths, which count UTF-16 units
    return len(text.encode("utf-16-le")) // 2


def _same_slot(a, b):
    """whether segment b updates segment a in place (the frontend's grouping rule)"""
    return a.get("type") == b.get("type") and a.get("tool_call_id") == b.get("tool_call_id")


class _TurnSender:
    """coalesces a stream's turn updates before they hit the socket.

    group_stream yields the whole accumulated segment on every token, so
    forwarding each one costs O(n^2) bytes over a reply (megabytes for a long
    answer, which backs up slow mobile connections until the ping timeout
    drops them). instead:
      - updates are sent at most every FLUSH_INTERVAL; a segment change or
        the end of the stream always flushes first, so nothing is lost
      - growing text segments go out as turn_delta appends with the UTF-16
        offset they apply at, so a client can drop a duplicate (e.g. after a
        stream_resume snapshot raced ahead of it) or ask for a resync
    entry["turn"] tracks exactly what was broadcast, which is what
    stream_resume hands out and what the next delta is relative to.
    """

    FLUSH_INTERVAL = 0.05
    TEXT_KEYS = {"content": "content", "reasoning": "reasoning_content"}

    def __init__(self, manager, entry, username):
        self.manager = manager
        self.entry = entry
        self.username = username
        self.pending = None
        self.timer = None

    async def update(self, segment):
        if self.pending is not None and not _same_slot(self.pending, segment):
            await self.flush()
        self.pending = segment
        if self.timer is None or self.timer.done():
            self.timer = asyncio.create_task(self._flush_later())

    async def _flush_later(self):
        # keep going while updates land during a flush, so the latest one is
        # never stranded until the next token (which may be a while away)
        while True:
            await asyncio.sleep(self.FLUSH_INTERVAL)
            await self.flush()
            if self.pending is None:
                return

    async def flush(self):
        segment, self.pending = self.pending, None
        if segment is None:
            return

        messages = self.entry["turn"]["messages"]
        last = messages[-1] if messages else None
        key = self.TEXT_KEYS.get(segment.get("type"))
        old = (last.get(key) or "") if key and last else ""
        new = (segment.get(key) or "") if key else ""

        if key and last and _same_slot(last, segment) and new.startswith(old):
            messages[-1] = segment
            if new == old:
                return
            payload = {"type": "turn_delta", "key": key, "offset": _utf16_len(old), "append": new[len(old):]}
        else:
            WebSocketManager._merge_segment(self.entry["turn"], segment)
            payload = {"type": "turn_stream", "turn": segment}

        payload["run_id"] = self.entry["run_id"]
        payload["chat_id"] = self.entry["chat_id"]
        await self.manager.broadcast(payload, username=self.username)

    async def close(self):
        if self.timer and not self.timer.done():
            self.timer.cancel()
        await self.flush()


class WebSocketManager:
    # every connection gets its own outbox drained by its own writer task, so a
    # slow or half-dead client (a phone on bad signal) only ever stalls itself.
    # broadcasting used to await each send in turn, so one stuck socket froze
    # the stream for that user's other tabs and every admin log broadcast
    OUTBOX_SIZE = 1000
    SEND_TIMEOUT = 30

    def __init__(self, channel):
        self.channel = channel

        # (websocket, username) pairs
        self.active_connections = []

        # websocket -> {"queue", "task", "sid"} (sid identifies the login session)
        self.outboxes = {}

        # runs are keyed by (username, run_id); run_id is client-supplied
        self.runs = {}
        self.user_runs = {}
        # command tasks run outside the run registry but still belong to a login
        self.command_tasks = {}
        self.chat_queues = {}
        self.chat_workers = {}
        self._worker_lock = asyncio.Lock()
        # (username, chat_id) -> (new_id, old_messages) for delayed exit hooks
        self.deferred_switches = {}
        self.roles = {}

    async def connect(self, websocket: fastapi.WebSocket, username=None, sid=None):
        await websocket.accept()

        queue = asyncio.Queue(maxsize=self.OUTBOX_SIZE)
        self.outboxes[websocket] = {
            "queue": queue,
            "task": asyncio.create_task(self._writer(websocket, queue)),
            "sid": sid,
        }
        self.active_connections.append((websocket, username))

        if username:
            try:
                self.roles[username] = self.channel.user_manager.get_user(username).get("role")
            except Exception:
                self.roles.pop(username, None)

        # always signal ready on connect so the client can load data
        # (the frontend ignores it if a chat isn't selected yet)
        self.send(websocket, {
            "type": "ready"
        })

        # a stream outlives its connections (phones drop the socket whenever the
        # page is backgrounded), so hand a reconnecting tab everything streamed so far
        self.send_resume(websocket, username)

    def send_resume(self, websocket, username):
        """send every owned active run as a snapshot for a reconnecting tab"""
        for key in list(self.user_runs.get(username, ())):
            entry = self.runs.get(key)
            if entry and entry["status"] in ("queued", "running"):
                self.send(websocket, {
                    "type": "stream_resume",
                    "run_id": entry["run_id"],
                    "chat_id": entry["chat_id"],
                    "status": entry["status"],
                    "turn": entry["turn"],
                    "state": entry["state"],
                    "index": entry["index"],
                })

    def has_runs(self, username, chat_id):
        """Whether a chat has queued or running work (for deferred hooks)."""
        return any(
            entry["chat_id"] == chat_id and entry["status"] in ("queued", "running")
            for (user, _), entry in self.runs.items() if user == username
        )

    def defer_chat_switch(self, username, old_id, new_id, old_messages):
        self.deferred_switches[(username, old_id)] = (new_id, old_messages)

    def purge_deferred(self, username):
        """Drop postponed switch hooks before an account's data is removed."""
        for key in [key for key in self.deferred_switches if key[0] == username]:
            self.deferred_switches.pop(key, None)

    async def _maybe_fire_deferred(self, channel, username, chat_id):
        """Fire a postponed on_chat_switch once a chat's queue has drained."""
        pending = self.deferred_switches.pop((username, chat_id), None)
        if pending is None:
            return
        if self.has_runs(username, chat_id):
            self.deferred_switches[(username, chat_id)] = pending
            return
        new_id, _stale_messages = pending
        token = core.current_user.set(username)
        try:
            uctx = await channel._get_user_context(username) if username else channel.context
            # hooks fire only after the user has left the chat; a view switch
            # while it was busy takes care of them itself
            viewed = uctx.chat._current
            viewed_id = uctx.chat.data[viewed].get("id") if viewed is not None else None
            if viewed_id != chat_id and uctx.chat._find_index(chat_id) is not None:
                # the snapshot taken at switch time was mid-run; mine the
                # canonical history now that the queue has drained
                messages = await uctx.chat.get_messages(chat_id)
                if messages is not None:
                    await uctx.chat._run_chat_switch_hooks(chat_id, new_id, list(messages.data))
        finally:
            core.current_user.reset(token)

    def send(self, websocket, message: dict):
        """queue a message for one connection (in order with its broadcasts)"""
        outbox = self.outboxes.get(websocket)
        if outbox is None:
            return
        try:
            outbox["queue"].put_nowait(message)
        except asyncio.QueueFull:
            # it isn't reading: drop it, the client reconnects and resumes
            self.channel.log(self.channel.name, "Dropping a websocket client that stopped reading")
            asyncio.ensure_future(self.close(websocket, code=1013))

    async def _writer(self, websocket, queue):
        while True:
            message = await queue.get()
            try:
                await asyncio.wait_for(websocket.send_json(message), timeout=self.SEND_TIMEOUT)
            except Exception:
                # gone (or stuck past the timeout); the endpoint's receive loop
                # notices too and finishes the cleanup
                self.disconnect(websocket)
                return
            finally:
                queue.task_done()

    def disconnect(self, websocket: fastapi.WebSocket):
        username = None
        for ws, u in self.active_connections:
            if ws is websocket:
                username = u
                break

        self.active_connections = [
            (ws, u) for ws, u in self.active_connections if ws is not websocket
        ]

        outbox = self.outboxes.pop(websocket, None)
        if outbox and outbox["task"] is not asyncio.current_task():
            outbox["task"].cancel()

        # the role is per user, not per tab: only forget it with the last connection
        if username and not any(u == username for _, u in self.active_connections):
            self.roles.pop(username, None)

        # runs deliberately keep going after a disconnect: they save their full
        # reply, and a reconnecting tab picks them up through stream_resume

    async def close(self, websocket, code=1000, reason=None):
        self.disconnect(websocket)
        try:
            await asyncio.wait_for(websocket.close(code=code, reason=reason), timeout=2)
        except Exception:
            pass

    async def close_where(self, username=None, sid=None, code=1000, reason=None):
        """close every connection of a user, or of one login session"""
        targets = [
            ws for ws, u in self.active_connections
            if (username is not None and u == username)
            or (sid is not None and self.outboxes.get(ws, {}).get("sid") == sid)
        ]
        for ws in targets:
            await self.close(ws, code=code, reason=reason)

    def broadcast_nowait(self, message: dict, username=None, admins_only=False):
        for ws, conn_username in list(self.active_connections):
            if username and conn_username != username:
                continue
            if admins_only and self.roles.get(conn_username) != "admin":
                continue
            self.send(ws, message)

    async def broadcast(self, message: dict, username=None, admins_only=False):
        self.broadcast_nowait(message, username=username, admins_only=admins_only)

    async def drain(self, timeout=1.0):
        """wait (briefly) for queued messages to go out, e.g. before shutdown"""
        joins = [asyncio.ensure_future(o["queue"].join()) for o in self.outboxes.values()]
        if joins:
            await asyncio.wait(joins, timeout=timeout)
            for j in joins:
                j.cancel()

    def _forget_run(self, key):
        entry = self.runs.pop(key, None)
        if entry is not None:
            user = entry["username"]
            runs = self.user_runs.get(user)
            if runs is not None:
                runs.discard(key)
                if not runs:
                    self.user_runs.pop(user, None)
        return entry

    def register_command(self, username, sid, run_id, task, chat_id=None):
        key = (username, run_id)
        self.command_tasks[key] = {"task": task, "sid": sid, "chat_id": chat_id}
        task.add_done_callback(lambda _task, key=key: self.command_tasks.pop(key, None))

    def _stop_command(self, username, run_id=None, chat_id=None):
        """Cancel a running slash command by run id, or the one running in a chat."""
        for key, meta in list(self.command_tasks.items()):
            if key[0] != username or meta["task"].done():
                continue
            if run_id is not None:
                if key[1] != run_id:
                    continue
            elif chat_id is None or meta.get("chat_id") != chat_id:
                continue
            # not awaited: execute_command reports run_cancelled itself, and the
            # caller (often the socket's message loop) must not block on it
            meta["task"].cancel()
            return True
        return False

    async def _wait_for_chat_commands(self, username, chat_id):
        """Let slash commands already running in a chat finish before a run starts there.

        commands run outside the per-chat queue; without this a message sent during
        /compress or /clear would start a run that appends to the history while the
        command is rewriting it."""
        tasks = [
            meta["task"] for key, meta in list(self.command_tasks.items())
            if key[0] == username and meta.get("chat_id") == chat_id
            and not meta["task"].done() and meta["task"] is not asyncio.current_task()
        ]
        if tasks:
            # asyncio.wait, not gather: cancelling this run must not cancel the commands
            await asyncio.wait(tasks)

    async def _cancel_commands(self, matches):
        targets = [
            meta["task"] for key, meta in list(self.command_tasks.items())
            if matches(key, meta)
        ]
        for task in targets:
            task.cancel()
        if targets:
            await asyncio.gather(*targets, return_exceptions=True)

    async def cancel_sid_commands(self, sid):
        if sid:
            await self._cancel_commands(lambda key, meta: meta["sid"] == sid)

    async def cancel_user_commands(self, username):
        await self._cancel_commands(lambda key, meta: key[0] == username)

    async def cancel_all_commands(self):
        await self._cancel_commands(lambda key, meta: True)

    async def stop(self, username, run_id=None, chat_id=None, reason=None):
        """Cancel one owned run by id, or the active run of one chat."""
        key = (username, run_id) if run_id is not None else None
        entry = self.runs.get(key) if key else None
        if entry is None and chat_id is not None:
            for candidate_key, candidate in list(self.runs.items()):
                if candidate_key[0] != username or candidate["chat_id"] != chat_id:
                    continue
                if candidate["status"] in ("queued", "running"):
                    key, entry = candidate_key, candidate
                    break
        if entry is None or key[0] != username:
            # not a run: it may be a slash command (they run outside the run registry)
            return self._stop_command(username, run_id, chat_id)

        if entry["status"] == "queued":
            entry["status"] = "cancelled"
            self._forget_run(key)
            await self.broadcast({
                "type": "run_cancelled",
                "run_id": entry["run_id"],
                "chat_id": entry["chat_id"],
                "reason": reason or "stopped",
                "content": entry["message"] if isinstance(entry["message"], str) else "",
            }, username=username)
            return True

        entry["cancel"].set()
        entry["final_status"] = "cancelled"
        entry["cancel_reason"] = reason or "stopped"
        task = entry.get("task")
        if task and not task.done():
            task.cancel()
            # wait for the task's finally block to save its partial reply;
            # a timed wait would let shutdown/delete proceed under a live writer
            await asyncio.gather(task, return_exceptions=True)
        return True

    async def cancel_chat_runs(self, username, chat_id):
        """Mutation of one chat cancels only that chat's runs."""
        for key, entry in list(self.runs.items()):
            if key[0] == username and entry["chat_id"] == chat_id:
                await self.stop(username, entry["run_id"], reason="chat mutated")

    async def cancel_user_runs(self, username):
        for key, entry in list(self.runs.items()):
            if key[0] == username:
                await self.stop(username, entry["run_id"], reason="user deleted")

    async def cancel_sid_runs(self, sid):
        if not sid:
            return
        for key, entry in list(self.runs.items()):
            if entry["sid"] == sid:
                await self.stop(key[0], entry["run_id"], reason="logged out")

    async def cancel_all_runs(self):
        for key, entry in list(self.runs.items()):
            await self.stop(key[0], entry["run_id"], reason="shutdown")

    # stream state a reconnecting client resumes in, by raw token type
    # (mirrors what the frontend derives from the same tokens)
    RESUME_STATES = {
        "reasoning": "thinking",
        "content": "streaming",
        "tool_call_delta": "calling_tools",
        "tool_calls": "calling_tools",
        "tool": "processing_tools",
        "prompt_progress": "processing",
    }

    @staticmethod
    def _merge_segment(turn, segment):
        """apply one turn_stream segment to a turn snapshot, the same way the frontend does"""
        messages = turn["messages"]
        last = messages[-1] if messages else None
        if last and last.get("type") == segment.get("type") and last.get("tool_call_id") == segment.get("tool_call_id"):
            messages[-1] = segment
        else:
            messages.append(segment)

    async def _stream_task(self, entry, channel, message, index, files=None):
        """One run's agentic loop. Broadcasts are scoped by run_id/chat_id."""
        ws_username = entry["username"]
        scope = {"run_id": entry["run_id"], "chat_id": entry["chat_id"]}
        user_message_confirmed = False
        sender = _TurnSender(self, entry, ws_username)

        try:
            async for partial in channel.turncollector.group_stream(
                    channel.send_stream(
                        message=message,
                        files=files,
                        commands_authorized=channel._commands_authorized_for(ws_username),
                        cancel_token=entry["cancel"]
                    )
                ):
                if partial.get("type") == "token":
                    token = partial.get("content")
                    token_type = token.get("type")
                    match token_type:
                        case "user_message":
                            try:
                                user_msg_payload = token.copy()
                                user_msg_payload["index"] = index
                                user_msg_payload.update(scope)

                                # the client already has the files locally, and the
                                # full blocks come back via reloadChat() anyway -
                                # echoing multi-megabyte base64 blocks back over the
                                # socket just doubles bandwidth and stalls the loop
                                content = user_msg_payload.get("content")
                                if isinstance(content, list):
                                    user_msg_payload["content"] = [
                                        b for b in content
                                        if not (isinstance(b, dict) and b.get("type") in ("image_url", "input_audio"))
                                    ]

                                await self.broadcast({
                                    "type": "user_message_added",
                                    "message": user_msg_payload,
                                    **scope,
                                }, username=ws_username)
                            except Exception as e:
                                channel.log(channel.name, f"error sending user message: {core.detail_error(e)}")
                                return
                        case "error":
                            # a scheduled run reports this as its status (see Webui.scheduled_task)
                            entry["error"] = str(token.get("content") or "the AI run failed")
                            await self.broadcast({
                                "type": "user_message_confirmed", "index": index, **scope
                            }, username=ws_username)
                            await self.broadcast({"type": "sync", **scope}, username=ws_username)
                            return
                        case _:
                            if not user_message_confirmed:
                                user_message_confirmed = True
                                entry["state"] = "message_received"
                                await self.broadcast({
                                    "type": "user_message_confirmed", "index": index, **scope
                                }, username=ws_username)

                            previous_state = entry["state"]
                            entry["state"] = self.RESUME_STATES.get(token_type, entry["state"])

                            # content/reasoning text reaches the client through the
                            # turn updates, and repeated tool_call_deltas only re-set
                            # the same state, so don't echo those per token
                            if token_type in ("content", "reasoning"):
                                continue
                            if token_type == "tool_call_delta" and previous_state == "calling_tools":
                                continue

                            # keep the client's view of the turn ahead of state changes
                            await sender.flush()
                            await self.broadcast({
                                "type": "token", "content": token, **scope
                            }, username=ws_username)

                elif partial.get("type") == "turn":
                    # group_stream re-yields (and keeps mutating) the same segment
                    # dict, so queue a copy of it as it is right now
                    await sender.update(dict(partial.get("content")))
        finally:
            await sender.close()
            entry["final_status"] = entry.get("final_status", "done")
            if entry["final_status"] == "cancelled":
                # no success completion for a stopped run: the client would
                # play the completion sound and finalize artifacts for a reply
                # the user deliberately cancelled
                await self.broadcast({
                    "type": "run_cancelled",
                    "reason": entry.get("cancel_reason", "stopped"),
                    **scope,
                }, username=ws_username)
            else:
                await self.broadcast({
                    "type": "stream_complete",
                    "status": entry["final_status"],
                    "index": entry.get("index"),
                    "state": entry["state"],
                    **scope,
                }, username=ws_username)

    async def _execute_run(self, channel, entry):
        """Set up a run's ContextVars, then execute it in its own task."""
        username = entry["username"]
        user_token = core.current_user.set(username) if username else None
        exec_token = None
        execution = None
        uctx = None
        try:
            uctx = await channel._get_user_context(username) if username else channel.context
            history = await uctx.chat.get_messages(entry["chat_id"])
            if history is None:
                await self.broadcast({
                    "type": "error",
                    "error": "Chat not found",
                    "run_id": entry["run_id"],
                    "chat_id": entry["chat_id"],
                }, username=username)
                return

            uctx.chat.pin_messages(entry["chat_id"])
            # a slash command in this chat (e.g. /compress) may still be rewriting
            # its history; the run stays "queued" (stoppable) while it waits
            await self._wait_for_chat_commands(username, entry["chat_id"])
            # index is computed inside the per-chat worker, after earlier runs
            entry["index"] = len(await history.get())
            if entry["status"] == "cancelled" or entry["cancel"].is_set():
                # stop() may have cancelled this while setup was on disk I/O;
                # it already told the client, so just abandon the run here
                entry["final_status"] = "cancelled"
                return
            execution = core.context.ExecutionContext(
                chat=uctx.chat, channel=channel, username=username, sid=entry["sid"],
                run_id=entry["run_id"], chat_id=entry["chat_id"], messages=history,
                cancel_token=entry["cancel"], blocked_modules=entry.get("blocked_modules"),
            )
            # tool-loader properties are execution-backed: install the token
            # before resetting/restoring so this run gets its own tool set
            exec_token = core.current_execution.set(execution)
            channel.tool_loader.reset_for_new_chat()
            channel.tool_loader.restore_chat_tools()
            if entry["status"] == "cancelled" or entry["cancel"].is_set():
                entry["final_status"] = "cancelled"
                return
            entry["status"] = "running"

            await self.broadcast({
                "type": "run_started", "run_id": entry["run_id"], "chat_id": entry["chat_id"]
            }, username=username)

            entry["task"] = asyncio.create_task(self._stream_task(
                entry, channel, entry["message"], entry["index"], files=entry["files"]
            ))
            try:
                await entry["task"]
            except asyncio.CancelledError:
                entry["final_status"] = "cancelled"
                entry["status"] = "cancelled"
                if entry["task"] is None:
                    # cancelled during setup, before _stream_task could finalize
                    await self.broadcast({
                        "type": "run_cancelled",
                        "run_id": entry["run_id"],
                        "chat_id": entry["chat_id"],
                        "reason": entry.get("cancel_reason", "stopped"),
                    }, username=username)
        except asyncio.CancelledError:
            entry["final_status"] = "cancelled"
            entry["status"] = "cancelled"
        except Exception as e:
            channel.log(channel.name, f"Background run error: {core.detail_error(e)}")
            entry["error"] = core.detail_error(e)
            await self.broadcast({
                "type": "error",
                "error": core.detail_error(e),
                "run_id": entry["run_id"],
                "chat_id": entry["chat_id"],
            }, username=username)
        finally:
            on_done = entry.get("on_done")
            if on_done is not None:
                try:
                    on_done(entry)
                except Exception as e:
                    channel.log(channel.name, f"run on_done callback failed: {core.detail_error(e)}")
            # a finished or cancelled run must not stay resumable
            self._forget_run((username, entry["run_id"]))
            if uctx is not None and not self.has_runs(username, entry["chat_id"]):
                uctx.chat.unpin_messages(entry["chat_id"])
            if execution is not None:
                execution.active = False
            if exec_token is not None:
                core.current_execution.reset(exec_token)
            if user_token is not None:
                core.current_user.reset(user_token)

    async def _ensure_worker(self, key, channel, queue):
        async with self._worker_lock:
            if key not in self.chat_workers:
                # a producer may have taken a reference to a queue that the
                # previous worker removed while it was broadcasting; register
                # this queue before starting the replacement worker
                self.chat_queues[key] = queue
                self.chat_workers[key] = asyncio.create_task(self._chat_worker(key, channel))

    async def _chat_worker(self, key, channel):
        """Serialize runs for one chat; different chats run concurrently."""
        async with self._worker_lock:
            queue = self.chat_queues[key]
        try:
            while True:
                entry = await queue.get()
                try:
                    if entry["status"] != "cancelled":
                        await self._execute_run(channel, entry)
                finally:
                    queue.task_done()

                # decide whether to exit while holding the same lock used by
                # _ensure_worker: otherwise a producer can enqueue between the
                # empty check and unregistration and strand its run
                async with self._worker_lock:
                    exiting = queue.empty()
                    if exiting:
                        self.chat_workers.pop(key, None)
                        if self.chat_queues.get(key) is queue:
                            self.chat_queues.pop(key, None)
                if exiting:
                    break
        finally:
            async with self._worker_lock:
                if self.chat_workers.get(key) is asyncio.current_task():
                    self.chat_workers.pop(key, None)
                    if self.chat_queues.get(key) is queue:
                        self.chat_queues.pop(key, None)
            await self._maybe_fire_deferred(channel, key[0], key[1])

    async def start_stream(self, channel, chat_id: str, message: str, files: list = None,
                           ws_username=None, run_id=None, sid=None, client_id=None,
                           blocked_modules=None, on_done=None):
        """Enqueue a chat run and return immediately.

        blocked_modules: modules this run can't use (scheduled runs nobody watches).
        on_done(entry): called when the run ends, however it ends."""
        run_id = run_id or uuid.uuid4().hex
        key = (ws_username, run_id)
        if key in self.runs:
            await self.broadcast({
                "type": "error", "error": "Duplicate run_id", "run_id": run_id, "chat_id": chat_id
            }, username=ws_username)
            return None

        uctx = await channel._get_user_context(ws_username) if ws_username else channel.context
        if uctx.chat._find_index(chat_id) is None:
            await self.broadcast({
                "type": "error", "error": "Chat not found", "run_id": run_id, "chat_id": chat_id
            }, username=ws_username)
            return None

        chat_key = (ws_username, chat_id)
        queue = self.chat_queues.get(chat_key)
        if queue is None:
            queue = asyncio.Queue()
            self.chat_queues[chat_key] = queue
        position = queue.qsize() + 1
        entry = {
            "run_id": run_id,
            "chat_id": chat_id,
            "username": ws_username,
            "sid": sid,
            "client_id": client_id,
            "message": message,
            "files": files,
            "cancel": asyncio.Event(),
            "turn": {"role": "assistant", "messages": []},
            "state": "message_sending",
            "status": "queued",
            "final_status": "done",
            "index": None,
            "task": None,
            "blocked_modules": blocked_modules,
            "on_done": on_done,
        }
        self.runs[key] = entry
        self.user_runs.setdefault(ws_username, set()).add(key)
        queue.put_nowait(entry)

        await self.broadcast({
            "type": "run_queued", "run_id": run_id, "chat_id": chat_id, "position": position
        }, username=ws_username)
        await self._ensure_worker(chat_key, channel, queue)
        return run_id
