"""
Settings/config API routes.

Structure follows upstream channels/webui/routes/settings.py at c1f5a135;
the route bodies come from this fork's channels/webui/channel.py. Fork
adaptations and the upstream-style aliases are marked "fork:".
"""

import asyncio
import copy
import os
import zoneinfo

import fastapi

import core

import channels.webui.security as security
import channels.webui.settings_structure as settings_structure
import channels.webui.utils as utils


# fork: non-admins need these global WebUI values to render their own UI, but
# none of the rest of channels/settings (which holds tokens and URLs) or
# modules/settings (API keys) may leave the server for them.
# the speech server URLs are not among them: they can carry credentials, and the chat
# UI only needs to know whether they are set (/api/system/data tts_available, stt_available)
_WEBUI_PUBLIC_KEYS = (
    "show_unsafe_settings",
    "voice_preview_style",
)


def _settings_for_non_admin(merged):
    """Keep only personal settings plus the few global WebUI values the UI reads."""
    safe = {}
    per_user = getattr(core.config, "PER_USER_KEYS", ())
    for section in per_user:
        if section in merged:
            safe[section] = merged[section]

    core_values = merged.get("core")
    if isinstance(core_values, dict):
        per_user_core = getattr(core.config, "PER_USER_CORE_KEYS", ())
        safe["core"] = {key: core_values[key] for key in per_user_core if key in core_values}

    webui = (((merged.get("channels") or {}).get("settings") or {}).get("webui") or {})
    safe["channels"] = {"settings": {"webui": {
        key: webui[key] for key in _WEBUI_PUBLIC_KEYS if key in webui
    }}}
    return safe


def register(app, channel):
    @app.get("/api/settings/load")
    async def settings_load(request: fastapi.Request):
        """Returns the core's config object as a json object, merged with per-user config."""
        username = request.session.get("username")
        global_config = dict(core.config.config)
        if username:
            merged = core.config._merge_user_config_over(global_config, username)
            if security.system_authorize(channel, request):
                return utils.api_result(merged)
            return utils.api_result(_settings_for_non_admin(merged))

        # No username: still fill in defaults for sections migrated to per-user config.
        merged = dict(global_config)
        for k, v in core.config.default_config.items():
            if k not in merged:
                merged[k] = v
        return utils.api_result(merged)

    @app.get("/api/settings/get_module_info")
    async def get_module_info():
        """Returns the schemas (descriptions, settings schemas, etc) for all modules and core config sections"""
        # fork: upstream separates core sections from modules; the fork's UI
        # expects one map, with module-provided names winning collisions.
        module_info, core_sections = settings_structure.get_module_info()
        for section_name, section_data in core_sections.items():
            module_info.setdefault(section_name, section_data)

        # the voice picker offers exactly the voices the TTS server advertises (GET /v1/voices),
        # so its options are only known at runtime. a copy, so the shared schema isn't changed
        voice_schema = module_info.get("api", {}).get("settings_schema", {}).get("voice_output_voice")
        if voice_schema is not None:
            voice_schema = module_info["api"]["settings_schema"]["voice_output_voice"] = dict(voice_schema)
            offered = await core.tts.fetch_voices()
            voice_schema["type"] = "select"
            voice_schema["options"] = {v["name"]: v["description"] for v in offered["voices"]}
            voice_schema["default"] = offered["default"]
            if not offered["voices"]:
                voice_schema["description"] += (" No voices are listed because the TTS server isn't set up"
                                                " (tts_server_url) or can't be reached.")

        return utils.api_result(module_info)

    @app.get("/api/check_connection")
    async def check_connection():
        """returns True if the backend is connected to the AI API, else False"""
        if channel.manager.API.connected:
            return utils.api_result(True, success=True)
        return utils.api_result("not connected", success=False)

    # fork: upstream-style alias for the fork's /api/check_connection route.
    @app.get("/api/settings/check_connection")
    async def settings_check_connection():
        return await check_connection()

    @app.get("/api/models")
    async def models_get():
        """Returns a list of all available AI models"""
        result = await channel.manager.API.list_models()
        if isinstance(result, core.api.APIError):
            return utils.api_result(str(result), success=False)

        return utils.api_result(result)

    # fork: upstream-style alias for the fork's /api/models route.
    @app.get("/api/settings/models")
    async def settings_models_get():
        return await models_get()

    @app.post("/api/settings/field")
    async def settings_field_set(request: fastapi.Request):
        """Sets one core config field by key path, validating it against the core schema."""
        data = await request.json()
        keys = data.get("path")
        value = data.get("value")

        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k for k in keys):
            return utils.api_result("path must be a non-empty list of strings", success=False)

        node = core.config.core_settings_schema
        for key in keys:
            if not isinstance(node, dict) or key not in node:
                return utils.api_result(f"unknown setting: {'.'.join(keys)}", success=False)
            node = node[key]

        if not isinstance(node, dict) or "default" not in node:
            return utils.api_result(f"{'.'.join(keys)} is not a setting field", success=False)

        if node.get("unsafe") and not core.config.get(
                "channels", "settings", "webui", "show_unsafe_settings", default=False):
            return utils.api_result(f"{'.'.join(keys)} is unsafe and unsafe settings are hidden", success=False)

        default = node["default"]
        bad_type = (
            isinstance(default, bool) != isinstance(value, bool)
            or (
                isinstance(default, (int, float))
                and not isinstance(default, bool)
                and not isinstance(value, (int, float))
            )
        )
        if bad_type:
            return utils.api_result(f"value type does not match {'.'.join(keys)}", success=False)

        # fork: per-user settings stay in that user's config; other keys need
        # admin rights in multi-user mode and use ConfigManager's item setter
        # (this fork's ConfigManager has no .set() method).
        username = request.session.get("username")
        is_user_key = keys[0] in core.config.PER_USER_KEYS or (
            keys[0] == "core" and keys[-1] in core.config.PER_USER_CORE_KEYS
        )
        if username and is_user_key:
            # a copy: the loaded dict is load_user_config's cached one
            user_cfg = copy.deepcopy(core.config.load_user_config(username))
            target = user_cfg
            for key in keys[:-1]:
                if not isinstance(target.get(key), dict):
                    target[key] = {}
                target = target[key]
            target[keys[-1]] = value
            try:
                core.config.save_user_config(username, user_cfg)
            except core.config.UserConfigError as e:
                return utils.api_result(str(e), success=False)
        else:
            if username and not security.require_admin(request):
                return utils.api_result("Unauthorized", success=False)
            core.config.ConfigManager(core.config.config, base_path=keys[:-1])[keys[-1]] = value

        # fork: chats build their system prompts again at their next turn
        core.chat.refresh_system_prompts()
        return utils.api_result({"path": keys, "value": value}, success=True)

    @app.post("/api/settings/save")
    async def settings_save(request: fastapi.Request):
        """Saves config data to the backend. Separates per-user settings from global settings."""
        data = await request.json()

        changed_modules = list(data.get("changed_modules", []))
        data.pop("changed_modules", None)
        replace_paths = settings_structure._parse_replace_paths(data.pop("replace_paths", None))
        toggles = data.pop("toggles", None)

        username = request.session.get("username")

        # merge into the config as it is on disk now (a no-op when unchanged), not an
        # in-memory copy that a hand edit or another writer may have moved past. the
        # payload is only the changed values, so if the file reads back empty or cut short,
        # saving would leave little else in config.yml: keep the copy in memory and refuse
        in_memory = dict(core.config.config)
        core.config.config.load()
        if not all(isinstance(core.config.config.get(s), dict)
                   for s in settings_structure.REQUIRED_CONFIG_SECTIONS):
            core.config.config.load(in_memory)
            channel.log(channel.name, "settings save refused: config.yml reads back empty or incomplete")
            return utils.api_result(
                "config.yml couldn't be read (it looks empty or cut short), so nothing was "
                "saved. Check the file and try again.", success=False)

        if username:
            # Separate per-user from global settings
            per_user_data = {}
            global_data = {}

            for key, value in data.items():
                if key in core.config.PER_USER_KEYS:
                    per_user_data[key] = value
                elif key == "core":
                    for ck, cv in (value if isinstance(value, dict) else {}).items():
                        if ck in core.config.PER_USER_CORE_KEYS:
                            per_user_data.setdefault("core", {})[ck] = cv
                        else:
                            global_data.setdefault("core", {})[ck] = cv
                else:
                    global_data[key] = value

            if per_user_data:
                user_cfg = copy.deepcopy(core.config.load_user_config(username))
                user_cfg = core.config._deep_merge(user_cfg, per_user_data)
                settings_structure._apply_replace_paths(user_cfg, per_user_data, replace_paths)
                try:
                    core.config.save_user_config(username, user_cfg)
                except core.config.UserConfigError as e:
                    # before anything global is saved: the user sees the error and retries
                    return utils.api_result(str(e), success=False)

            # only admins can persist global (instance-wide) settings, which includes all
            # module settings; for non-admins, global_data is dropped (UX gating is in the
            # frontend too)
            if not security.require_admin(request):
                global_data = {}
                toggles = None
                changed_modules = []

            if global_data or toggles:
                # merged, not replaced: the payload doesn't hold everything in config.yml (per-user
                # keys are split out above), and loading it as-is would wipe the rest
                merged = core.config._deep_merge(dict(core.config.config), global_data)
                settings_structure._apply_replace_paths(merged, global_data, replace_paths)
                settings_structure._apply_toggles(merged, toggles)
                core.config.config.load(merged)
                core.config.config.save()
        else:
            merged = core.config._deep_merge(dict(core.config.config), data)
            settings_structure._apply_replace_paths(merged, data, replace_paths)
            settings_structure._apply_toggles(merged, toggles)
            result = core.config.config.load(merged)
            core.config.config.save()
            if not result:
                return utils.api_result(success=False)

        # Reload modules that had their settings changed
        if changed_modules:
            for module_name in changed_modules:
                try:
                    await channel.manager.reload_module(module_name)
                except Exception as e:
                    channel.log(channel.name, f"Error reloading module {module_name}: {core.detail_error(e)}")

        # reload all webui extensions
        channel.setup_ui_extensions()

        # fork: chats build their system prompts again at their next turn
        core.chat.refresh_system_prompts()
        return utils.api_result(success=True)

    @app.post("/api/reconnect")
    async def reconnect(request: fastapi.Request):
        """Disconnects and then reconnects the API (admin only in multi-user mode)."""
        if not security.system_authorize(channel, request):
            return utils.api_result("Unauthorized", success=False)
        result = await channel.manager.API.reconnect()
        if isinstance(result, core.api.APIError):
            return utils.api_result(str(result), success=False)

        return utils.api_result(success=True)

    # fork: upstream-style alias for the fork's /api/reconnect route.
    @app.post("/api/settings/reconnect")
    async def settings_reconnect(request: fastapi.Request):
        return await reconnect(request)

    @app.post("/api/settings/detected_timezone")
    async def set_detected_timezone(request: fastapi.Request):
        """Stores the browser-detected IANA timezone for the current user (per-user).

        The time module consults this only when the user hasn't set an explicit
        timezone override, so the AI's "current time" reflects the user's zone
        instead of the server's. An empty string clears the stored value."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        tz = (body.get("timezone") or "").strip()

        # empty is allowed (clears detection); otherwise it must resolve to a
        # real zone. validated via ZoneInfo() rather than available_timezones()
        # so convenience names browsers report (e.g. "UTC") are accepted, and so
        # the whole zone database isn't re-scanned on every request
        if tz:
            try:
                zoneinfo.ZoneInfo(tz)
            except Exception:
                return utils.api_result("invalid timezone", success=False)

        path = core.get_data_path("detected_timezone")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(tz)

        return utils.api_result(success=True)

    # fork: upstream-style read counterpart to the fork's POST-only route.
    @app.get("/api/settings/detected_timezone")
    async def get_detected_timezone():
        path = core.get_data_path("detected_timezone")
        tz = ""
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    tz = f.read().strip()
            except OSError:
                tz = ""
        return utils.api_result({"timezone": tz})

    # --- fork: user management (admin only)
    @app.post("/api/me/password")
    async def api_change_own_password(request: fastapi.Request):
        """Let a logged-in user change their own password (fork)."""
        if not channel.config.get("require_login", False):
            return utils.api_result("Login is not enabled", success=False)

        username = request.session.get("username")
        if not username:
            return utils.api_result("Unauthorized", success=False)

        if not security.verify_csrf(channel, request):
            return utils.api_result("CSRF token missing or invalid", success=False)

        data = await request.json()
        current = str(data.get("current_password") or "")
        new = str(data.get("new_password") or "")

        if not current or not new:
            return utils.api_result("Current and new passwords are required", success=False)

        if not await asyncio.to_thread(channel.user_manager.verify_password, username, current):
            return utils.api_result("Current password is incorrect", success=False)

        if not await asyncio.to_thread(channel.user_manager.change_password, username, new):
            return utils.api_result("Failed to change password", success=False)

        # a changed password signs out every session and stops live sockets
        await channel.websocket_manager.close_where(username=username, code=4001, reason="Password changed")
        request.session.clear()
        return utils.api_result(success=True)

    @app.get("/api/users")
    async def api_list_users(request: fastapi.Request):
        """List all users (admin only)."""
        if not security.require_admin(request):
            return utils.api_result("Unauthorized", success=False)
        users = channel.user_manager.list_users()
        return utils.api_result(users)

    @app.post("/api/users")
    async def api_create_user(request: fastapi.Request):
        """Create a new user (admin only)."""
        if not security.require_admin(request):
            return utils.api_result("Unauthorized", success=False)
        if not security.verify_csrf(channel, request):
            return utils.api_result("CSRF token missing or invalid", success=False)
        data = await request.json()
        username = data.get("username", "").strip()
        password = data.get("password", "")
        role = data.get("role", "user")

        if not username or not password:
            return utils.api_result("Username and password are required", success=False)

        if channel.user_manager.get_user(username):
            return utils.api_result("User already exists", success=False)

        result = channel.user_manager.create_user(username, password, role)
        if result:
            # give the new user a working per-user config by inheriting the
            # creating admin's api/model sections (without them the user would
            # be stuck on the placeholder connection defaults)
            admin_username = request.session.get("username")
            if admin_username and not core.config.load_user_config(username):
                admin_cfg = core.config.load_user_config(admin_username)
                inherited = {key: admin_cfg[key] for key in ("api", "model") if key in admin_cfg}
                if inherited:
                    try:
                        core.config.save_user_config(username, copy.deepcopy(inherited))
                    except core.config.UserConfigError as e:
                        channel.log(channel.name, f"couldn't give {username} the admin's connection settings: {e}")

            return utils.api_result({"username": username, "role": role})
        return utils.api_result("Failed to create user", success=False)

    @app.patch("/api/users/{username}")
    async def api_update_user(username: str, request: fastapi.Request):
        """Update user role or password (admin only)."""
        if not security.require_admin(request):
            return utils.api_result("Unauthorized", success=False)
        if not security.verify_csrf(channel, request):
            return utils.api_result("CSRF token missing or invalid", success=False)
        data = await request.json()

        password_changed = False
        if "role" in data:
            new_role = data["role"]
            if new_role not in ("admin", "user"):
                return utils.api_result("Invalid role", success=False)
            if not channel.user_manager.update_role(username, new_role):
                return utils.api_result("Failed to update role", success=False)

        if "password" in data and data["password"]:
            if not await asyncio.to_thread(channel.user_manager.change_password, username, data["password"]):
                return utils.api_result("Failed to change password", success=False)
            password_changed = True

        if password_changed:
            await channel.websocket_manager.close_where(username=username, code=4001, reason="Password changed")
            if request.session.get("username") == username:
                request.session.clear()

        return utils.api_result(channel.user_manager.get_user(username))

    @app.delete("/api/users/{username}")
    async def api_delete_user(username: str, request: fastapi.Request):
        """Delete a user (admin only)."""
        if not security.require_admin(request):
            return utils.api_result("Unauthorized", success=False)
        if not security.verify_csrf(channel, request):
            return utils.api_result("CSRF token missing or invalid", success=False)

        current_user = request.session.get("username")
        if current_user == username:
            return utils.api_result("Cannot delete yourself", success=False)

        # quiesce the user before their data folder goes: disconnect them so no
        # new message can start mid-deletion, stop their stream, and write their
        # chat's pending (debounced) saves now rather than into a missing folder
        # later (written, not dropped: if the deletion fails, nothing is lost)
        await channel.websocket_manager.close_where(username=username, code=4001, reason="User deleted")
        channel.websocket_manager.purge_deferred(username)
        await channel.websocket_manager.cancel_user_commands(username)
        await channel.websocket_manager.cancel_user_runs(username)
        user_context = channel.user_contexts.get(username)
        if user_context is not None:
            await user_context.chat.flush_pending_saves()

        # then let modules stop per-user background work and close per-user files
        # (eg. memory's sqlite database): on windows an open file makes the
        # folder deletion fail halfway, after the account itself is already gone
        for module in channel.manager.modules.values():
            try:
                await module.on_before_user_delete(username)
            except Exception as e:
                channel.log("error", f"{module.name}: error in on_before_user_delete(): {core.detail_error(e)}")

        # delete_user() is synchronous, so nothing can run between the hooks above and the deletion
        if not channel.user_manager.delete_user(username):
            return utils.api_result("Failed to delete user", success=False)

        # evict the cached per-user context so that a user recreated with the
        # same name can't inherit the deleted user's in-memory chat state (whose
        # storage paths point at the deleted data dir)
        await channel._discard_user_context(username)

        # their scheduled jobs went with their data folder
        channel.manager.scheduler.forget_owner(username)

        # drop each module's per-user in-memory state (per-user storage caches)
        for module in channel.manager.modules.values():
            try:
                await module.on_user_deleted(username)
            except Exception as e:
                channel.log("error", f"{module.name}: error in on_user_deleted(): {core.detail_error(e)}")
        # again: a client may have reconnected while the steps above were running
        await channel.websocket_manager.close_where(username=username, code=4001, reason="User deleted")

        return utils.api_result(success=True)
