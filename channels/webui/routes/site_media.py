"""Site-media and chat-file routes for the artifacts panel's Media and Files tabs.

Copied from channels/webui/channel.py during the WebUI backend split. Sites
are addressed by sandbox + entry-folder, chat files by chat id; everything
resolves through the coder, so paths are safe and per-user. Fork-specific CSRF
behavior is marked. The chat-file routes are fork-only.
"""

import os

import fastapi

from channels.webui.routes.chats import _get_uctx
from channels.webui.security import verify_csrf
from channels.webui.utils import api_result, enabled_coder

# fork: the types the Files tab shows inline, set here rather than guessed: the
# guess comes from the host's settings (the Windows registry), and with nosniff a
# wrong one stops the browser playing the file
INLINE_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "webp": "image/webp", "avif": "image/avif", "ico": "image/x-icon", "bmp": "image/bmp",
    "mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime", "m4v": "video/x-m4v",
    "mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg", "oga": "audio/ogg",
    "flac": "audio/flac", "m4a": "audio/mp4", "aac": "audio/aac", "opus": "audio/ogg",
    "pdf": "application/pdf",
}


def register(app, channel):
    def _media_guard(request):
        """returns (coder, error_response)"""
        coder = enabled_coder(channel)
        if not coder:
            return None, api_result("coder module not available", success=False)
        # fork: writes need the CSRF token in multi-user mode; GETs stay read-only
        if (request.method != "GET" and channel.config.get("require_login", False)
                and not verify_csrf(channel, request)):
            return None, api_result("CSRF token missing or invalid", success=False)
        return coder, None

    async def _own_chat(request, chat_id):
        """fork: whether chat_id is one of the logged-in user's chats"""
        if not isinstance(chat_id, str) or not chat_id:
            return False
        uctx, _ = await _get_uctx(channel, request)
        return uctx.chat._find_index(chat_id) is not None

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
                    # route keeps the structured result and accepts every file type.
                    saved.append(await coder._save_site_media(sandbox, folder, upload.filename, data,
                                                              any_type=True))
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

    # ------------------------------------------------------------------
    # fork: chat files, the Files tab. every attachment of a chat (and what
    # the AI makes from it) lives in the coder's chat-files/<chat id> folder
    # ------------------------------------------------------------------
    @app.get("/api/chat-files")
    async def chat_files_list(request: fastapi.Request, chat_id: str):
        coder, error = _media_guard(request)
        if error:
            return error
        if not await _own_chat(request, chat_id):
            return api_result("Chat not found", success=False)
        try:
            return api_result(await coder._list_chat_files(chat_id))
        except Exception as e:
            return api_result(str(e), success=False)

    @app.get("/api/chat-files/file")
    async def chat_files_file(request: fastapi.Request, chat_id: str, name: str, download: bool = False):
        """
        serves one chat file to the logged-in user. it's same-origin and needs the
        session, so only types that can't run script are shown inline: pdfs,
        media and plain text. html, svg and everything else is a download
        """
        not_found = fastapi.responses.JSONResponse({"detail": "not found"}, status_code=404)
        coder = enabled_coder(channel)
        if not coder or not await _own_chat(request, chat_id):
            return not_found
        try:
            full = await coder._chat_file_path(chat_id, name)
        except Exception:
            return not_found

        name = os.path.basename(full)
        kind = coder._file_kind(name)
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        inline = not download and (kind == "text" or ext in INLINE_TYPES)
        if not inline:
            media_type = "application/octet-stream"
        elif kind == "text":
            media_type = "text/plain; charset=utf-8"
        else:
            media_type = INLINE_TYPES[ext]

        response = fastapi.responses.FileResponse(
            full, media_type=media_type, filename=os.path.basename(full),
            content_disposition_type="inline" if inline else "attachment")
        response.headers["X-Content-Type-Options"] = "nosniff"
        # private files: the browser keeps no copy of them
        response.headers["Cache-Control"] = "no-store"
        # nothing served here may run script, even if a browser renders it. pdfs are
        # left out: browsers won't show a pdf in a sandboxed document
        if kind != "pdf":
            response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        return response

    @app.post("/api/chat-files/upload")
    async def chat_files_upload(request: fastapi.Request):
        coder, error = _media_guard(request)
        if error:
            return error

        form = await request.form()
        chat_id = form.get("chat_id") or ""
        saved, errors = [], []
        try:
            if not await _own_chat(request, chat_id):
                return api_result("Chat not found", success=False)
            for upload in form.getlist("files"):
                if not hasattr(upload, "read"):
                    continue
                try:
                    data = await _read_upload(coder, upload)
                    saved.append(await coder._save_chat_file(chat_id, upload.filename, data))
                except Exception as e:
                    errors.append(f"{upload.filename}: {e}")
        finally:
            await form.close()

        if errors and not saved:
            return api_result("\n".join(errors), success=False)
        return api_result({"saved": saved, "errors": errors})

    @app.post("/api/chat-files/delete")
    async def chat_files_delete(request: fastapi.Request):
        coder, error = _media_guard(request)
        if error:
            return error

        body = await request.json()
        chat_id = body.get("chat_id") or ""
        if not await _own_chat(request, chat_id):
            return api_result("Chat not found", success=False)
        try:
            await coder._delete_chat_file(chat_id, body.get("name") or "")
        except Exception as e:
            return api_result(str(e), success=False)
        return api_result(success=True)
