"""Site-media routes for the preview panel's media tab.

Copied from channels/webui/channel.py during the WebUI backend split. Sites
are addressed by sandbox + entry-folder; everything resolves through the
coder, so paths are safe and per-user. Fork-specific CSRF behavior is marked.
"""

import fastapi

from channels.webui.security import verify_csrf
from channels.webui.utils import api_result


def register(app, channel):
    def _media_guard(request):
        """returns (coder, error_response)"""
        coder = channel.manager.modules.get("coder")
        if not coder:
            return None, api_result("coder module not available", success=False)
        # fork: writes need the CSRF token in multi-user mode; GETs stay read-only
        if (request.method != "GET" and channel.config.get("require_login", False)
                and not verify_csrf(channel, request)):
            return None, api_result("CSRF token missing or invalid", success=False)
        return coder, None

    async def _read_upload(coder, upload):
        """reads an UploadFile, stopping one byte past the size cap instead of buffering an unbounded body"""
        max_bytes = (coder.config.get("max_media_size_mb") or 15) * 1024 * 1024
        data = await upload.read(max_bytes + 1)
        coder._check_media_size(data)
        return data

    @app.get("/api/site-media")
    async def site_media_list(request: fastapi.Request, sandbox: str, folder: str = ""):
        coder, error = _media_guard(request)
        if error:
            return error
        try:
            return api_result(await coder._list_site_media(sandbox, folder))
        except Exception as e:
            return api_result(str(e), success=False)

    @app.post("/api/site-media/upload")
    async def site_media_upload(request: fastapi.Request):
        coder, error = _media_guard(request)
        if error:
            return error

        form = await request.form()
        sandbox = form.get("sandbox") or ""
        folder = form.get("folder") or ""

        saved, errors = [], []
        try:
            for upload in form.getlist("files"):
                if not hasattr(upload, "read"):
                    continue
                try:
                    data = await _read_upload(coder, upload)
                    # fork: channels.webui.utils.save_attachments_to_site() is the
                    # chat-side wrapper around this same coder primitive. This
                    # route keeps the structured result and accepts non-media files.
                    saved.append(await coder._save_site_media(sandbox, folder, upload.filename, data))
                except Exception as e:
                    errors.append(f"{upload.filename}: {e}")
        finally:
            await form.close()

        if errors and not saved:
            return api_result("\n".join(errors), success=False)
        return api_result({"saved": saved, "errors": errors})

    @app.post("/api/site-media/replace")
    async def site_media_replace(request: fastapi.Request):
        coder, error = _media_guard(request)
        if error:
            return error

        form = await request.form()
        try:
            upload = form.get("file")
            if not hasattr(upload, "read"):
                return api_result("No file was uploaded", success=False)
            data = await _read_upload(coder, upload)
            result = await coder._replace_site_placeholder(
                form.get("sandbox") or "", form.get("folder") or "", form.get("placeholder") or "",
                upload.filename, data)
        except Exception as e:
            return api_result(str(e), success=False)
        finally:
            await form.close()
        return api_result(result)

    @app.post("/api/site-media/delete")
    async def site_media_delete(request: fastapi.Request):
        coder, error = _media_guard(request)
        if error:
            return error

        body = await request.json()
        try:
            await coder._delete_site_media(body.get("sandbox") or "", body.get("folder") or "", body.get("name") or "")
        except Exception as e:
            return api_result(str(e), success=False)
        return api_result(success=True)

    @app.post("/api/site-media/import")
    async def site_media_import(request: fastapi.Request):
        coder, error = _media_guard(request)
        if error:
            return error

        body = await request.json()
        try:
            result = await coder._import_site_media(
                body.get("sandbox") or "", body.get("folder") or "", body.get("url") or "")
        except Exception as e:
            return api_result(str(e), success=False)
        return api_result(result)
