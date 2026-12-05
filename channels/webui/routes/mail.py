"""Email account and OAuth routes from the settings modal.

Restored from channels/webui/channel.py during the WebUI backend split. These
are the fork's per-user account routes; the sidebar panel's read-only routes
live in the mail module's WebUI extension at /api/ext/mail/*. Fork-specific
authorization and CSRF checks use the shared security helpers.
"""

import html
import json

import fastapi

import channels.webui.security as security
import channels.webui.utils as utils


def register(app, channel):
    async def _mail_call(request, fn, *args, **kwargs):
        mail = channel.manager.modules.get("mail")
        if not mail:
            return utils.api_result("mail module not available", success=False)
        if (request.method != "GET" and channel.config.get("require_login", False)
                and not security.verify_csrf(channel, request)):
            return utils.api_result("CSRF token missing or invalid", success=False)
        try:
            return utils.api_result(await getattr(mail, fn)(*args, **kwargs))
        except Exception as e:
            return utils.api_result(str(e), success=False)

    def _mail_signin_page(ok: bool, message: str, mode: str):
        """tell the settings tab how sign-in went, then close the popup or return to the app."""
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

    @app.get("/api/mail/accounts")
    async def mail_accounts(request: fastapi.Request):
        """Lists the current user's connected email accounts."""
        return await _mail_call(request, "_panel_accounts")

    @app.post("/api/mail/accounts")
    async def mail_add_account(request: fastapi.Request):
        """Connects an email account (logs in first, so only working accounts are saved)."""
        body = await request.json()
        return await _mail_call(
            request, "_panel_add_account",
            str(body.get("provider") or ""), str(body.get("email") or ""), str(body.get("password") or ""),
            imap_host=str(body.get("imap_host") or ""), imap_port=body.get("imap_port"),
            username=str(body.get("username") or ""))

    @app.post("/api/mail/accounts/{account_id}/test")
    async def mail_test_account(request: fastapi.Request, account_id: str):
        """Checks that a connected account can still log in."""
        return await _mail_call(request, "_panel_test_account", account_id)

    @app.delete("/api/mail/accounts/{account_id}")
    async def mail_remove_account(request: fastapi.Request, account_id: str):
        """Disconnects an email account and forgets its password."""
        return await _mail_call(request, "_panel_remove_account", account_id)

    @app.get("/api/mail/google/client")
    async def mail_google_client(request: fastapi.Request):
        """Google sign-in client's id and setup state (admin only, never the secret)."""
        if not security.system_authorize(channel, request):
            return utils.api_result("Only an admin can see this.", success=False)
        return await _mail_call(request, "_panel_google_client")

    @app.post("/api/mail/google/client")
    async def mail_set_google_client(request: fastapi.Request):
        """Saves the Google sign-in client (admin only)."""
        if not security.system_authorize(channel, request):
            return utils.api_result("Only an admin can set up Google sign-in.", success=False)
        body = await request.json()
        return await _mail_call(
            request, "_panel_set_google_client",
            str(body.get("client_id") or ""), str(body.get("client_secret") or ""))

    @app.delete("/api/mail/google/client")
    async def mail_clear_google_client(request: fastapi.Request):
        """Removes the Google sign-in client (admin only)."""
        if not security.system_authorize(channel, request):
            return utils.api_result("Only an admin can remove Google sign-in.", success=False)
        return await _mail_call(request, "_panel_clear_google_client")

    @app.post("/api/mail/google/start")
    async def mail_google_start(request: fastapi.Request):
        """The Google page that starts sign-in for the current user."""
        body = await request.json()
        return await _mail_call(
            request, "_panel_google_start",
            str(body.get("origin") or ""), mode=str(body.get("mode") or "popup"),
            login_hint=str(body.get("login_hint") or ""))

    @app.get("/api/mail/google/callback")
    async def mail_google_callback(request: fastapi.Request, state: str = "", code: str = "", error: str = ""):
        """Where Google sends the user back; the single-use state stands in for CSRF."""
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

    @app.get("/api/mail/microsoft/client")
    async def mail_microsoft_client(request: fastapi.Request):
        """Microsoft sign-in app's id and tenant (admin only, never the secret)."""
        if not security.system_authorize(channel, request):
            return utils.api_result("Only an admin can see this.", success=False)
        return await _mail_call(request, "_panel_microsoft_client")

    @app.post("/api/mail/microsoft/client")
    async def mail_set_microsoft_client(request: fastapi.Request):
        """Saves the Microsoft sign-in app (admin only)."""
        if not security.system_authorize(channel, request):
            return utils.api_result("Only an admin can set up Microsoft sign-in.", success=False)
        body = await request.json()
        return await _mail_call(
            request, "_panel_set_microsoft_client",
            str(body.get("client_id") or ""), str(body.get("client_secret") or ""), str(body.get("tenant") or ""))

    @app.delete("/api/mail/microsoft/client")
    async def mail_clear_microsoft_client(request: fastapi.Request):
        """Removes the Microsoft sign-in app (admin only)."""
        if not security.system_authorize(channel, request):
            return utils.api_result("Only an admin can remove Microsoft sign-in.", success=False)
        return await _mail_call(request, "_panel_clear_microsoft_client")

    @app.post("/api/mail/microsoft/start")
    async def mail_microsoft_start(request: fastapi.Request):
        """The Microsoft page that starts sign-in for the current user."""
        body = await request.json()
        return await _mail_call(
            request, "_panel_microsoft_start",
            str(body.get("origin") or ""), mode=str(body.get("mode") or "popup"),
            login_hint=str(body.get("login_hint") or ""))

    @app.get("/api/mail/microsoft/callback")
    async def mail_microsoft_callback(request: fastapi.Request, state: str = "", code: str = "",
                                      error: str = "", error_description: str = ""):
        """Where Microsoft sends the user back; the single-use state stands in for CSRF."""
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
