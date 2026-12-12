"""Generic helpers shared across the WebUI's modules.

Copied from upstream channels/webui/utils.py at c1f5a135; this fork's
attachment helpers were moved here from channels/webui/channel.py and are
marked "fork:".
"""

import asyncio
import base64
import os

import core
import filetype


def serialize_for_json(obj):
    """Recursively converts non-serializable objects into plain dicts/lists."""
    if isinstance(obj, dict):
        return {k: serialize_for_json(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [serialize_for_json(x) for x in obj]
    elif hasattr(obj, 'to_dict'):
        return serialize_for_json(obj.to_dict())
    elif hasattr(obj, '__dict__'):
        return serialize_for_json(obj.__dict__)
    elif isinstance(obj, (str, int, float, bool, type(None))):
        return obj
    else:
        return str(obj)


def get_recursive_assets(assets_path, ext, skip: list = []):
    """Recursively list asset files with paths relative to server root."""
    files = []

    for root, dirs, filenames in os.walk(assets_path):
        # Skip files and directories marked for skipping
        filenames[:] = [f for f in filenames if os.path.basename(f) not in skip]
        dirs[:] = [d for d in dirs if d not in skip]

        for filename in filenames:
            if filename.endswith(f".{ext}"):
                full_path = os.path.join(root, filename)
                rel_path = os.path.relpath(full_path, assets_path)
                files.append(rel_path)

    return sorted(files)


def inject_indexes_into_messages(lst: list):
    """speaks for itself lol"""
    return [{**dickt, 'index': index} for index, dickt in enumerate(lst)]


def inject_indexes_into_chat(chat):
    """injects indexes into a chat's messages"""
    # copy it so we dont mutate it when injecting indexes
    chat_copy = dict(chat)

    # insert indexes into the messages array
    # so that the UI can track them for things like
    # editing messages, regenerating, deleting, etc
    chat_copy["messages"] = inject_indexes_into_messages(chat["messages"])

    return chat_copy


def api_result(obj=None, success: bool = True):
    if obj is None:
        result = {}
    else:
        result = obj

    return {"data": result, "success": success}


def trusted_client_ip(conn):
    """get the user's real IP, even if running openlumara behind a reverse proxy"""
    peer = conn.client.host if conn.client else "unknown"
    if peer in ("127.0.0.1", "::1"):
        forwarded = conn.headers.get("x-forwarded-for")
        if forwarded:
            # fork: the last entry, which the local proxy added. upstream takes the first,
            # but that is whatever the client sent (proxies append), so a client could
            # name a new address on every try and never hit the login rate limit
            last = forwarded.split(",")[-1].strip()
            if last:
                return last
    return peer


# fork: upload size caps, checked on the base64 strings BEFORE decoding. without a
# cap, one huge websocket message amplifies into many simultaneous copies
# (json.loads copy, decoded bytes, re-encoded block, storage dump, api dump,
# broadcast) and then lives in the chat history forever.
MAX_UPLOAD_FILE_B64 = 32 * 1024 * 1024    # per file, ~24MB raw
MAX_UPLOAD_TOTAL_B64 = 96 * 1024 * 1024   # per message, ~72MB raw


def upload_size_error(files_data):
    """Returns an error message if attached files exceed the size caps, else None."""
    if not files_data:
        return None

    for f in files_data:
        if len(f.get("data") or "") > MAX_UPLOAD_FILE_B64:
            return (f"File '{f.get('name')}' is too large. "
                    f"Each file must stay under {MAX_UPLOAD_FILE_B64 // 1048576}MB.")

    total = sum(len(f.get("data") or "") for f in files_data)
    if total > MAX_UPLOAD_TOTAL_B64:
        return (f"Attached files are too large together ({total // 1048576}MB). "
                f"One message is limited to {MAX_UPLOAD_TOTAL_B64 // 1048576}MB total.")

    return None


async def decode_upload_files(files_data):
    """Decodes uploaded files into an ordered list of (name, bytes) pairs.

    a list, not a dict, so files that share a name aren't silently dropped.
    decoding tens of megabytes of base64 runs in a thread, so it doesn't
    freeze the event loop (every other user's stream) while it works
    """
    def decode():
        return [(f["name"], base64.b64decode(f["data"])) for f in files_data]
    return await asyncio.to_thread(decode)


async def save_attachments_to_site(coder, site, files_list):
    """
    copies a message's image/video attachments into the site that's open in the
    preview panel, so the AI can reference them from the html (vision blocks
    alone give it nothing to link to, and are stripped from older messages).
    returns a note for the AI listing where they landed, or None.
    """
    if not coder or not isinstance(site, dict) or not files_list:
        return None
    sandbox = site.get("sandbox")
    folder = site.get("folder") or ""
    if not isinstance(sandbox, str) or not sandbox or not isinstance(folder, str):
        return None

    saved = []
    for filename, data in files_list:
        if not coder._sniff_media(data):
            continue  # documents, audio etc. are only for the AI to read
        try:
            result = await coder._save_site_media(sandbox, folder, filename, data)
        except Exception as e:
            core.log("webui", f"could not save attachment '{filename}' to site: {core.detail_error(e)}")
            continue
        saved.append(f"- {filename} → {result['path']}")

    if not saved:
        return None

    where = f"'{folder}'" if folder else "the sandbox root"
    return (f"[The attached media was saved into the site in {where} (sandbox '{sandbox}'). "
            f"Use these paths, relative to that folder:\n" + "\n".join(saved) + "]")


def enabled_coder(channel):
    """
    fork: the coder module while it's on, else None. a module turned off at runtime
    stays loaded until a restart, so being loaded isn't enough
    """
    modules = getattr(getattr(channel, "manager", None), "modules", None) or {}
    coder = modules.get("coder")
    if coder is None or "coder" not in (core.config.get("modules", "enabled", []) or []):
        return None
    return coder


async def save_attachments_to_chat(coder, chat_id, files_list):
    """
    fork: saves every attachment of a message into the chat's files (the coder's
    chat-files/<chat id> folder), so the AI can read and edit them with its file
    tools and the user finds them in the artifacts panel's Files tab.
    returns (note for the AI, {"sandbox", "folder"}) or (None, None)
    """
    if not coder or not files_list or not coder.config.get("save_chat_files", True):
        return None, None

    saved = []
    location = None
    images = False
    for filename, data in files_list:
        if not data:
            continue
        kind = filetype.guess(data)
        images = images or bool(kind and kind.mime.startswith("image/"))
        try:
            result = await coder._save_chat_file(chat_id, filename, data)
        except Exception as e:
            core.log("webui", f"could not save attachment '{filename}' to the chat's files: {core.detail_error(e)}")
            continue
        location = {"sandbox": result["sandbox"], "folder": result["path"].rsplit("/", 1)[0]}
        saved.append(result["path"])

    if not saved:
        return None, None

    note = (f"[The attached files were saved in this chat's files (sandbox '{location['sandbox']}'): "
            + ", ".join(saved) + "]")
    if images:
        # the saved copy's path must not send the AI to its file tools to see a picture
        # it already has: the attached image is in this message
        note += "\n[The attached images are in this message: look at them here. Their saved copies are for file work.]"
    return note, location


async def delete_chat_files(channel, chat_id):
    """fork: a deleted chat's files (artifacts panel, Files tab) go with it"""
    modules = getattr(getattr(channel, "manager", None), "modules", None) or {}
    coder = modules.get("coder")
    if not coder or not hasattr(coder, "_delete_chat_files"):
        return
    try:
        await coder._delete_chat_files(chat_id)
    except Exception as e:
        core.log("webui", f"could not delete the files of chat {chat_id}: {core.detail_error(e)}")
