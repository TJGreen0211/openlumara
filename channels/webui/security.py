"""Fork-only authorization helpers shared by the WebUI's route modules.

The checks were closures inside create_fastapi() in channel.py. They live in
one module so route groups can call them without repeating auth logic.
"""

import secrets

import core


def _channel_from_request(request):
    """Find the WebUI channel attached by the server, when a helper has no channel argument."""
    app = getattr(request, "app", None)
    channel = getattr(getattr(app, "state", None), "channel", None)
    if channel is None:
        channel = getattr(getattr(request, "state", None), "channel", None)
    if channel is None:
        scope = getattr(request, "scope", None) or {}
        channel = scope.get("channel")
    return channel


def _require_admin(channel, request):
    """Single implementation of the fork's admin role check."""
    username = request.session.get("username")
    if not username:
        return False
    user = channel.user_manager.get_user(username)
    if not user:
        return False
    return user.get("role") == "admin"


def verify_csrf(channel, request):
    """fork: verify CSRF token using double submit cookie pattern.

    channel is accepted for symmetry with the other helpers; the token lives
    in the request session.
    """
    session_csrf = request.session.get("_csrf")
    header_csrf = request.headers.get("x-csrf-token", "")
    if not session_csrf or not header_csrf:
        return False
    return secrets.compare_digest(session_csrf, header_csrf)


def require_admin(request):
    """fork: check if user is admin, re-validating against the user store."""
    channel = _channel_from_request(request)
    if channel is None:
        return False
    return _require_admin(channel, request)


def system_authorize(channel, request):
    """fork: gate system-level endpoints (restart/reconnect/logs).

    multi-user mode (require_login) requires an admin; single-user mode
    has no role concept and keeps working as before
    """
    if not channel.config.get("require_login", False):
        return True
    return _require_admin(channel, request)


def meetings_enabled(channel):
    """fork: one effective "meetings are usable" check for core UI and routes.

    A disabled module can stay in manager.modules until a restart, and its
    WebUI extension can be switched off independently.
    """
    modules = getattr(getattr(channel, "manager", None), "modules", None) or {}
    module = modules.get("meetings")
    if module is None:
        return False
    if "meetings" not in (core.config.get("modules", "enabled", []) or []):
        return False
    return channel._ui_extension_enabled(module)
