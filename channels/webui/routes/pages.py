"""
Web page routes: main page, login and logout.

Structure follows upstream channels/webui/routes/pages.py at c1f5a135; fork
adaptations are marked "fork:" below.
"""

import os
import secrets
import time

import fastapi

import core

import channels.webui.security as security
import channels.webui.utils as utils


def _page_assets(channel):
    """Asset file lists for the page, cached until the served-file hash changes.

    root() used to walk the asset folders on every page load. Asset edits
    require a restart here, and a restart recomputes _sw_version, so that is a
    safe cache key (it also changes when a module WebUI extension is toggled).
    """
    version = getattr(channel, "_sw_version", None)
    if (getattr(channel, "_page_assets_version", object()) == version
            and hasattr(channel, "_page_assets")):
        return channel._page_assets

    assets = {
        "css_files": utils.get_recursive_assets(
            os.path.join(channel.assets_path, "css"), "css", skip=["code-themes"]),
        "alpine_stores": os.listdir(os.path.join(channel.assets_path, "js", "stores")),
        "js_utils": os.listdir(os.path.join(channel.assets_path, "js", "utils")),
        "js_files": utils.get_recursive_assets(
            os.path.join(channel.assets_path, "js"), "js",
            skip=["init.js", "stores", "libs", "utils"]),
        "ext_css_files": channel._versioned_ui_asset_urls("css"),
        "ext_js_files": channel._versioned_ui_asset_urls("js"),
    }
    channel._page_assets_version = version
    channel._page_assets = assets
    return assets


def _coder_enabled(channel):
    """whether the coder module is loaded and on (a disabled one can stay loaded until a restart)"""
    return utils.enabled_coder(channel) is not None


def register(app, channel):
    # main page
    @app.get("/")
    async def root(request: fastapi.Request):
        """The main page. This returns HTML, not JSON"""
        assets = _page_assets(channel)

        return channel.templates.TemplateResponse(request, "index.html", {
            "version": channel.version,
            "config": channel.config,
            "asset_version": channel._sw_version,
            **assets,
            "login_enabled": channel.config.get("require_login"),
            # the sidebar gives these categories their own panels and icons
            "checkins_category": core.scheduler.CHECKINS_CATEGORY,
            "meetings_category": core.chat.MEETINGS_CATEGORY,
            # fork: meeting UI pieces left in core are shown only while the
            # module and its WebUI extension are both on.
            "meetings_enabled": security.meetings_enabled(channel),
            # fork: the kebab menu's artifacts entry; the panel's routes need the coder
            "artifacts_enabled": _coder_enabled(channel),
        })

    # ---- login
    # -- GET
    @app.get("/login")
    async def login_page(request: fastapi.Request):
        """Shows the login form."""
        if channel.config.get("require_login"):
            return channel.templates.TemplateResponse(request, "login.html", {
                "error": None, "asset_version": channel._sw_version})
        return fastapi.responses.RedirectResponse(url="/", status_code=303)

    # -- POST
    @app.post("/login")
    async def login_submit(request: fastapi.Request):
        """Handles login form submission."""

        # rate limit the request
        client_ip = utils.trusted_client_ip(request)
        now = time.time()

        if client_ip in channel.login_attempts:
            # clean old attempts (older than 15 minutes)
            channel.login_attempts[client_ip] = [
                t for t in channel.login_attempts[client_ip] if now - t < 900
            ]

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

        # fork: the fork has a user store with roles instead of upstream's
        # single credential fingerprint, and seeds a CSRF token on login.
        auth_result = channel.user_manager.authenticate(username, password)
        if auth_result:
            channel.login_attempts[client_ip] = []
            request.session.clear()
            request.session["authenticated"] = True
            request.session["username"] = auth_result["username"]
            request.session["role"] = auth_result["role"]
            request.session["session_epoch"] = auth_result.get("session_epoch", 0)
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
