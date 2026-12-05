"""Signed artifact URLs for the HTML preview iframe.

Copied from channels/webui/channel.py during the WebUI backend split. These
routes are fork-specific; the signed-token behavior is unchanged.
"""

import os

import fastapi
import itsdangerous
import core

from channels.webui.utils import api_result


def register(app, channel):
    # fork: previewed site files authenticate with a token in their URL instead
    # of a session cookie: the iframe has an opaque origin, so requests for the
    # page's images/css/pages never carry the cookie. The token is scoped to one
    # site so a leaked URL exposes nothing beyond that site.
    artifact_signer = itsdangerous.URLSafeTimedSerializer(
        channel._get_session_secret(), salt="openlumara-artifact")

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
