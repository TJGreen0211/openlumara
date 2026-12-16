"""WebUI extension asset and module API routes.

Copied from channels/webui/channel.py during the WebUI backend split. This
fork's authorization and CSRF changes are marked "fork:".
"""

import os

import fastapi
import core

from channels.webui.security import system_authorize, verify_csrf
from channels.webui.utils import api_result


def register(app, channel):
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
                    # the app's response middleware adds immutable caching for
                    # versioned ?v= urls and no-cache for unversioned ones.
                    return fastapi.responses.FileResponse(full_path)

        # default: <module>/webui/assets/
        module_dir = channel._ui_asset_dirs().get(module_name)
        if module_dir is None:
            raise fastapi.HTTPException(status_code=404, detail="Unknown module or no assets")

        module_root = os.path.realpath(module_dir)
        full_path = os.path.realpath(os.path.join(module_dir, asset_path))

        if not full_path.startswith(module_root + os.sep) or not os.path.isfile(full_path):
            raise fastapi.HTTPException(status_code=404, detail="Asset not found")

        return fastapi.responses.FileResponse(full_path)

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
        accepted_methods = set()
        for klass in type(module).__mro__:
            for attr_name, attr in vars(klass).items():
                meta = getattr(attr, "_ui_route", None)
                if not meta or meta["path"] != wanted_path:
                    continue
                route_exists = True
                if meta["method"] != method:
                    accepted_methods.add(str(meta["method"]))
                    continue

                # fork: admin_only means this fork's admin role (upstream: enable_admin_settings)
                if meta.get("admin_only", True) and not system_authorize(channel, request):
                    return None, "admin-only"
                return getattr(module, attr_name), None

        if not route_exists:
            return None, "route not found"
        methods = ", ".join(sorted(accepted_methods)) or "GET"
        return None, f"route only accepts {methods}"

    @app.api_route("/api/ext/{module_name}/{route_path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def ext_api(module_name: str, route_path: str, request: fastapi.Request):
        """forwards to a module handler marked with the @webui.route decorator"""
        # fork: writes need the CSRF token, like the fork's other api routes (simpleApiPost sends it)
        if (request.method != "GET" and channel.config.get("require_login", False)
                and not verify_csrf(channel, request)):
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

        # fork: handlers run as the logged-in user; auth_middleware sets core.current_user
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
        finally:
            if request.method != "GET":
                # fork: a module panel changed something (a memory, a doc, a job, an
                # event): the user's chats build their system prompts again at their next turn
                core.chat.refresh_user_system_prompts(core.current_user.get())

        # fork: a handler can answer with a ready-made response, such as a page the browser loads
        # (the mcp module's sign-in return page), which goes out as it is
        if isinstance(outcome, fastapi.Response):
            return outcome

        # unwrap the module-side self.result() convention into the api envelope
        if isinstance(outcome, dict) and "status" in outcome and "content" in outcome:
            return api_result(outcome["content"], outcome["status"] == "success")
        return api_result(outcome, True)
