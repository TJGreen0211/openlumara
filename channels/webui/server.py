"""FastAPI app construction for the WebUI.

fork: create_fastapi() was moved from channels/webui/channel.py so the Webui
class stays focused on channel lifecycle. Route groups live in
channels/webui/routes/*.py; this module only wires middleware, sessions and
static files, then registers each group in a deliberate order.
"""

import fastapi
import fastapi.staticfiles
import starlette.middleware.gzip
import starlette.middleware.sessions

# openlumara core
import core

# canonical route groups (direct imports so the split layout stays explicit)
from channels.webui.routes import pages
from channels.webui.routes import chats
from channels.webui.routes import settings
from channels.webui.routes import mail
from channels.webui.routes import libraries
from channels.webui.routes import system
from channels.webui.routes import themes
from channels.webui.routes import pwa
from channels.webui.routes import ws
from channels.webui.routes import ext
from channels.webui.routes import meetings
from channels.webui.routes import schedule
from channels.webui.routes import artifact
from channels.webui.routes import site_media
from channels.webui.routes import voice


class SelectiveGZipMiddleware:
    """gzips the page, assets and API JSON (a long chat's history shrinks ~5-8x).

    previewed site files and media are left alone: they're mostly images and
    video that are already compressed, and gzipping a ranged (206) video
    response breaks seeking. streamed speech is left alone too: gzip holds bytes
    back until it has enough to compress, which delays live audio"""

    SKIP_PREFIXES = ("/api/artifact/", "/api/site-media", "/api/chat-files/file", "/icon-", "/favicon",
                     "/api/voice/speak")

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


async def create_fastapi(channel):
    app = fastapi.FastAPI()

    # fork: shared security helpers (e.g. security.require_admin) resolve the
    # channel from the app, so it must be attached before routes are built.
    app.state.channel = channel

    # add authorization, cookies, and so on (middleware)
    # auth middleware for all routes
    @app.middleware("http")
    async def auth_middleware(request: fastapi.Request, call_next):
        # Skip auth check if login isn't required
        if not channel.config.get("require_login", False):
            return await call_next(request)

        # Skip auth for login page and assets. The browser fetches the manifest
        # (and installs the app from it) without cookies, and notifications load
        # their icon from it: upstream's sw_paths.
        sw_paths = ("sw.js", "manifest.json", "icon-192.png", "icon-512.png", "favicon.ico")
        if request.url.path in ["/login", "/logout"] or request.url.path.lstrip('/') in sw_paths \
                or str(request.url.path).startswith("/assets/"):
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
            if not channel.user_manager.is_session_valid(username, request.session.get("session_epoch", 0)):
                request.session.clear()
                if str(request.url.path).startswith("/api"):
                    return fastapi.responses.JSONResponse(
                        status_code=401,
                        content={"detail": "Unauthorized"}
                    )
                return fastapi.responses.RedirectResponse(url="/login", status_code=303)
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
    async def response_cache_headers(request: fastapi.Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.startswith("/assets/") or path.startswith("/ext-assets/"):
            if response.status_code not in (200, 304):
                # fork: a missing file (eg. a module turned off) must not be kept for a
                # year under a url that works again once it's back on
                response.headers["Cache-Control"] = "no-store"
            elif request.query_params.get("v"):
                # both core and module assets are linked as ?v=<content hash>,
                # so a versioned url never changes content: keep it instead of
                # re-checking ~70 files on every page load
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                # unversioned (e.g. code themes swapped in at runtime): revalidate via etag
                response.headers["Cache-Control"] = "no-cache"
        elif path.startswith("/api/") and "Cache-Control" not in response.headers:
            # private, per-user JSON must never sit in a shared/browser cache
            response.headers["Cache-Control"] = "no-store"
        return response

    # serve asset files (formerly /static) using fastAPI's mount()
    app.mount("/assets", fastapi.staticfiles.StaticFiles(directory=channel.assets_path), name="assets")

    # Route groups. Pages first, then the chat API (whose /api/chat/{chat_id}
    # catch-all is registered last within chats.py), then the remaining APIs.
    # ext's catch-all is confined to /api/ext/... and cannot shadow them.
    pages.register(app, channel)
    chats.register(app, channel)
    settings.register(app, channel)
    mail.register(app, channel)
    libraries.register(app, channel)
    system.register(app, channel)
    themes.register(app, channel)
    pwa.register(app, channel)
    ws.register(app, channel)
    ext.register(app, channel)
    meetings.register(app, channel)
    schedule.register(app, channel)
    artifact.register(app, channel)
    site_media.register(app, channel)
    voice.register(app, channel)

    return app
