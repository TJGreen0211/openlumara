"""
fork: this WebUI has no /api/libraries/* content-install API. Upstream has it,
but the fork has no module/channel install panels backed by those routes.

register() is intentionally a no-op so the route-group loader can call it
without special cases.
"""


def register(app, channel):
    """fork: no library routes are registered in this fork."""
    return None
