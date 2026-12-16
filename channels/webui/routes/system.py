"""
System API routes: slash commands, misc data, version, logs and restart.

Structure follows upstream channels/webui/routes/system.py at c1f5a135, with
only the routes this fork actually registers. Fork adaptations are marked.
"""

import asyncio

import fastapi

import core

import channels.webui.security as security
import channels.webui.utils as utils


def register(app, channel):
    @app.get("/api/commands")
    async def list_commands(request: fastapi.Request):
        """the slash commands this user may run, for the suggestions shown while typing
        one: [{usage: "/chat rename <name>", name: "chat", description, group}]. a user
        who can't run admin commands only gets the public ones (Commands.PUBLIC_COMMANDS)"""
        # fork: channel.py used its _get_uctx() closure for this read-only route;
        # only the username is needed here, and the middleware already set it.
        username = request.session.get("username")
        if username:
            core.current_user.set(username)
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
                listed.append({"usage": usage, "name": name,
                               "description": description or "", "group": group})
        return utils.api_result({"prefix": prefix, "commands": listed})

    @app.get("/api/system/data")
    async def get_data():
        """returns any relevant data for the webUI to use"""
        api = core.config.get("api") or {}
        channels = core.config.get("channels") or {}
        webui = (((channels.get("settings") or {}).get("webui")) or {})
        modules = core.config.get("modules") or {}
        meetings = (((modules.get("settings") or {}).get("meetings")) or {})

        # the full settings schema is loaded when Settings first opens. these are
        # the few public values the chat UI needs before that, so the initial
        # page does not have to wait on /api/settings/load or TTS voice discovery.
        data = {
            "max_context": core.config.get("api", "max_context"),
            # the automatic compression threshold, as upstream's context pill shows it
            "auto_compress": bool(core.config.get("model", "automatically_compress_context")),
            "compression_threshold": round(
                float(core.config.get("model", "context_compression_threshold") or 0) * 100, 1
            ),
            # fork: the settings modal only shows its email tab when mail is loaded
            "mail_available": "mail" in channel.manager.modules,
            "voice_enabled": bool(api.get("voice_enabled", True)),
            "voice_output": api.get("voice_output", "button"),
            "voice_auto_stop": api.get("voice_auto_stop", 3),
            # fork: the instance's voice setup, the same for every user. the chat UI
            # reads it from here, never from the user's settings (a non-admin's has no
            # channels/modules). only whether the servers are set: their URLs can carry
            # credentials and stay with the admin
            "tts_available": bool(str(webui.get("tts_server_url", "") or "").strip()),
            "voice_preview_style": webui.get("voice_preview_style", "strip"),
            # the global webui URL wins over the per-user Voice URL, as in core.stt
            "stt_available": bool(str(
                webui.get("stt_whisper_server_url", "") or api.get("voice_url", "") or "").strip()),
            "stt_diarize_meetings": bool(meetings.get("stt_diarize_meetings", False)),
        }

        return utils.api_result(data)

    @app.get("/api/system/version")
    async def system_version():
        """returns the hash of the served WebUI files, so open tabs can detect an update"""
        return fastapi.responses.JSONResponse(
            content=utils.api_result({"version": channel._sw_version}),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/system/logs")
    async def get_logs(request: fastapi.Request):
        """returns the channel log history (admin only in multi-user mode,
        since logs may contain other users' content)"""
        if not security.system_authorize(channel, request):
            return utils.api_result("Unauthorized", success=False)
        return utils.api_result(list(channel.logs))

    @app.post("/api/system/restart")
    async def restart_server(request: fastapi.Request):
        """restarts the server (admin only in multi-user mode)"""
        if not security.system_authorize(channel, request):
            return utils.api_result("Unauthorized", success=False)

        # fork: answer first, then restart. restarting inside the request cancelled it on
        # the way down, and the page got a plain-text 500 it couldn't read as JSON. a restart
        # that fails is logged and told to the page that asked, whose overlay would otherwise
        # wait for a reconnect that never comes
        username = request.session.get("username") if channel.config.get("require_login", False) else None

        async def restart_soon():
            await asyncio.sleep(0.3)
            try:
                await channel.manager.restart()
            except Exception as e:
                channel.manager.log_error("Restart failed", e)
                await channel.websocket_manager.broadcast(
                    {"type": "restart_failed", "message": f"The server couldn't restart: {core.detail_error(e)}"},
                    username=username)

        channel._restart_task = asyncio.create_task(restart_soon())
        return utils.api_result(success=True)
