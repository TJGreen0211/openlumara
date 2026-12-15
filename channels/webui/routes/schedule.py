"""Core schedule routes used by the Check-ins panel and chat strips.

Copied from channels/webui/channel.py during the WebUI backend split. The
fork's CSRF and per-user owner behavior is marked "fork:".
"""

import fastapi
import core

from channels.webui.security import verify_csrf
from channels.webui.utils import api_result


def register(app, channel):
    async def _get_uctx(request):
        """Helper: get user context and username from request session."""
        username = request.session.get("username")
        if username:
            core.current_user.set(username)
            return await channel._get_user_context(username), username
        return channel.context, None

    def _schedule_list(owner, uctx=None):
        tz = core.scheduler.user_timezone(owner)
        result = {"jobs": [core.scheduler.job_view(job, tz) for job in channel.manager.scheduler.jobs(owner)]}
        if uctx is not None:
            result["welcome"] = channel.welcome_view(owner, uctx)
        return result

    async def _schedule_call(request, fn):
        # fork: writes need a CSRF token in multi-user mode, like the fork's
        # other API routes (simpleApiPost sends it).
        if request.method != "GET" and channel.config.get("require_login", False) \
                and not verify_csrf(channel, request):
            return api_result("CSRF token missing or invalid", success=False)
        uctx, _ = await _get_uctx(request)
        owner = core.current_user.get() or None
        try:
            await fn(owner)
            # fork: the job list in the system prompt, at the chats' next turn
            core.chat.refresh_user_system_prompts(owner)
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
        {"enabled": true/false} is the switch in the scheduler module's panel"""
        if channel.config.get("require_login", False) and not verify_csrf(channel, request):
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
