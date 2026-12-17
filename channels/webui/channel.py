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
import asyncio
import collections
import hashlib
import urllib.parse
import ulid

# webui stuff
import fastapi, fastapi.templating
import uvicorn

# security libraries
import secrets

# webui extensions (module-provided templates, assets and api routes; copied from upstream)
import channels.webui.ui_extensions as ui_extensions
import channels.webui.utils as webui_utils

# fork: compatibility names now live in the canonical split modules. Keeping
# them here avoids breaking callers that patch channels.webui.channel.*.
from channels.webui.chat_ops import category_allowed  # noqa: F401
from channels.webui.utils import api_result, save_attachments_to_site, upload_size_error  # noqa: F401
from channels.webui.ws_manager import WebSocketManager, _TurnSender, execute_command  # noqa: F401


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
        # fork: module CSS/JS is linked with ?v=<hash>; precache those exact URLs
        # so the offline fallback matches the page's requests.
        for ext in ("css", "js"):
            for url in self._versioned_ui_asset_urls(ext):
                if url not in files_to_cache:
                    files_to_cache.append(url)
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
        """the Check-ins panel's switch for the user's Check-ins welcome chat"""
        state = self.manager.scheduler.welcome_state(owner)
        chat_id = state.get("chat_id")
        if chat_id and uctx.chat._find_index(chat_id) is None:
            chat_id = None
        return {"available": self._welcome_available(), "enabled": not state.get("dismissed"), "chat_id": chat_id}

    async def checkins_welcome(self, owner, uctx, enable=None) -> bool:
        """makes sure the user has their Check-ins welcome chat, unless they deleted it or
        turned it off. enable=True/False is the switch in the Check-ins panel. returns
        whether a chat was made"""
        # one at a time per user: two tabs loading at once must not both see no chat
        # (creating it awaits) and each make one
        locks = self.__dict__.setdefault("_welcome_locks", {})
        async with locks.setdefault(owner, asyncio.Lock()):
            return await self._checkins_welcome(owner, uctx, enable)

    async def _checkins_welcome(self, owner, uctx, enable):
        state = self.manager.scheduler.welcome_state(owner)
        chat_id = state.get("chat_id")
        exists = bool(chat_id) and uctx.chat._find_index(chat_id) is not None

        if enable is False:
            if exists:
                await self.websocket_manager.cancel_chat_runs(owner, chat_id)
                if await uctx.chat.delete(chat_id) is not False:
                    await webui_utils.delete_chat_files(self, chat_id)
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

    async def _scheduled_result(self, owner, job, chat_id, run_id, status, result=None, approval_id=None):
        """tells the owner's tabs a scheduled result landed, for the in-app toast and the
        browser notification. The notification shows the title and status only; the
        excerpt is for the toast. run_id is its tag, so tabs replace each other's"""
        shown = {
            "run_id": run_id or str(ulid.ULID()),
            "job_id": (job or {}).get("id"),
            "title": (job or {}).get("title") or "Check-in",
            "status": status,
            "chat_id": chat_id,
            "approval_id": approval_id,
        }
        await self.websocket_manager.broadcast({
            "type": "scheduled_result", **shown,
            "excerpt": core.scheduler.excerpt(result) if result else "",
        }, username=owner)
        # fork: and to modules that reach the user elsewhere (Web Push), without the excerpt
        self.manager.scheduler.announce(owner, shown)

    def can_ask_approval(self, owner) -> bool:
        # fork: a job with no user belongs to no one who can log in, once login is on
        return bool(owner) or not self.config.get("require_login", False)

    async def scheduled_message(self, job: dict, text: str, run_id: str = None, status: str = "done"):
        """a reminder or a note in the job's chat, with its dot and notification. status is
        what the notification says: done, or expired for a request nobody answered"""
        owner = job.get("owner") or None
        uctx, chat_id = await self._scheduled_chat(job)
        await self.push({
            "role": "assistant",
            "content": text,
            "_metadata": {"scheduled": {"job_id": job.get("id"), "title": job.get("title")}},
        }, username=owner, chat_id=chat_id)
        await self._scheduled_unread(owner, uctx, chat_id)
        # a reminder's toast shows its own text, without the chat's "Reminder:" label
        shown = job.get("text") if job.get("kind") == "reminder" and job.get("text") else text
        await self._scheduled_result(owner, job, chat_id, run_id, status or "done", shown)

    async def scheduled_task(self, job: dict, message: dict, blocked_modules: list, run_id: str = None,
                             approvals=None, before=None):
        """queues the task like a message typed into the job's chat (so it streams to open
        tabs and gets the chat's running badge), then waits for it to finish.

        the end of the run records its status, result excerpt and unread dot
        (_scheduled_task_done), however long it takes: past RUN_WAIT_SECONDS the scheduler
        moves on with "still running", and the result still lands when the run ends"""
        owner = job.get("owner") or None
        uctx, chat_id = await self._scheduled_chat(job)
        loop = asyncio.get_running_loop()
        finished = loop.create_future()

        def on_done(entry):
            task = loop.create_task(self._scheduled_task_done(owner, uctx, chat_id, run_id, entry, job=job))

            def resolve(done):
                failed = done.cancelled() or done.exception() is not None
                if failed and not done.cancelled():
                    self.log("scheduler", f"recording a scheduled run failed: {core.detail_error(done.exception())}")
                if finished.done():
                    return
                finished.set_result(_run_status(entry) if failed else done.result())
            task.add_done_callback(resolve)

        started = await self.websocket_manager.start_stream(
            self, chat_id, message, ws_username=owner, blocked_modules=blocked_modules, on_done=on_done,
            approvals=approvals, before=before)
        if started is None:
            return "error: couldn't start the run"
        try:
            return await asyncio.wait_for(asyncio.shield(finished), timeout=core.scheduler.RUN_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return core.scheduler.STILL_RUNNING

    async def _scheduled_task_done(self, owner, uctx, chat_id, run_id, entry, job=None) -> dict:
        """a scheduled run ended: its status, the start of its reply, the unread dot and
        the notification"""
        status = _run_status(entry)
        result = None
        # fork: the run stopped at a call that waits for the user's OK
        parked = self.manager.scheduler.parked_for_run(owner, run_id) if run_id else None
        if parked and status == "done":
            status, result = core.scheduler.NEEDS_APPROVAL, core.scheduler.approval_summary(parked)
        elif status.startswith("error"):
            result = status.split(":", 1)[-1].strip()
        else:
            history, reply = await self._scheduled_reply(uctx, chat_id, entry.get("index"))
            result = reply.get("content") if reply else None
            # nothing worth the user's attention: kept in the chat and the run log, no dot
            # (errors are never quiet). The chat shows it as a note, not the bare word
            if status == "done" and core.scheduler.is_quiet(result):
                status, result = core.scheduler.QUIET, None
                reply["_metadata"] = {**(reply.get("_metadata") or {}), "quiet": True}
                history._changed()
                await history.save()
        # the user stopped it, so they've seen it
        if status not in ("cancelled", core.scheduler.QUIET):
            await self._scheduled_unread(owner, uctx, chat_id)
        if run_id:
            self.manager.scheduler.finish_run(owner, run_id, status, result=result, chat_id=chat_id)
        if status not in ("cancelled", core.scheduler.QUIET):
            await self._scheduled_result(owner, job, chat_id, run_id,
                                         "error" if status.startswith("error") else status, result,
                                         approval_id=parked["id"] if parked else None)
        return {"status": status, "result": result}

    @staticmethod
    async def _scheduled_reply(uctx, chat_id, index):
        """(history, the last assistant text message after the run's message)"""
        try:
            history = await uctx.chat.get_messages(chat_id)
            messages = list(await history.get()) if history is not None else []
        except Exception:
            return None, None
        start = index + 1 if isinstance(index, int) else 0
        for message in reversed(messages[start:]):
            if message.get("role") == "assistant" and message.get("content") and not message.get("tool_calls"):
                return history, message
        return history, None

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


def _run_status(entry) -> str:
    """a finished chat run's status, as a scheduled job reports it"""
    if entry.get("error"):
        return f"error: {entry['error']}"
    return str(entry.get("final_status") or entry.get("status") or "done")


# -------------------
# FastAPI creator
# -------------------

async def create_fastapi(channel):
    # fork: the canonical app builder lives in server.py. Import it lazily so
    # loading Webui alone (tests, CLI checks) does not pull in every route.
    import channels.webui.server as server
    return await server.create_fastapi(channel)
