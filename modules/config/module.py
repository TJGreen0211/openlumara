import core
import json
import copy

class Config(core.module.Module):
    """Makes your AI aware of your openlumara settings and optionally allows it to change them"""
    category = "core"

    header = "OpenLumara config"

    settings = {
        "put_config_in_system_prompt": {
            "description": "Makes your AI aware of all your settings. Redacts sensitive information before it ever reaches the AI, such as API keys, usernames and passwords",
            "default": False
        },
        "allow_ai_to_modify_config": {
            "description": "Whether to let the AI modify your config for you. Convenient, but very unsafe!! Prompt injection  attacks can easily lead to your config getting messed up, though it still can't read your sensitive information.",
            "unsafe": True,
            "default": False
        }
    }

    async def on_ready(self):
        if not self.config.get("allow_ai_to_modify_config"):
            self.disabled_tools.append("set")

    def _redact_sensitive_info(self, data):
        """Recursively redacts sensitive information from a dictionary or list."""
        sensitive_keywords = ["token", "key", "secret", "password", "auth", "credential"]

        if isinstance(data, dict):
            new_dict = {}
            for k, v in data.items():
                # Check if the key contains any of the sensitive keywords
                if any(kw in k.lower() for kw in sensitive_keywords):
                    new_dict[k] = "****"
                elif isinstance(v, (dict, list)):
                    new_dict[k] = self._redact_sensitive_info(v)
                else:
                    new_dict[k] = v
            return new_dict
        elif isinstance(data, list):
            return [self._redact_sensitive_info(item) for item in data]
        else:
            return data

    async def on_system_prompt(self):
        if not self.config.get("put_config_in_system_prompt"):
            return None

        try:
            username = core.current_user.get()
            if username:
                merged = core.config._merge_user_config_over(dict(core.config.config), username)
                config_data = copy.deepcopy(merged)
            else:
                config_data = copy.deepcopy(core.config.config)
            redacted_config = self._redact_sensitive_info(config_data)
            return json.dumps(redacted_config)
        except Exception as e:
            core.log_error("error while inserting config into system prompt", e)
            return None

    @core.module.tool
    async def set(self, path: list, value: str):
        if not self.config.get("allow_ai_to_modify_config"):
            return self.result("Config modification tools disabled for security", success=False)

        if not path:
            return self.result("Path cannot be empty", False)

        typed_value = core.commands._convert_type(value)

        try:
            target = core.config.config
            if target is None:
                return self.result("Configuration is not loaded. Please restart or wait for system initialization.", False)

            # read-only guard: reject attempts to set a whole settings group.
            # we deliberately do NOT mutate the in-memory global config here -
            # doing so would pollute every user's merged view for per-user keys
            current = target
            for key in path[:-1]:
                if not isinstance(current, dict) or key not in current or not isinstance(current[key], dict):
                    break
                current = current[key]
            else:
                if isinstance(current.get(path[-1]), dict):
                    return self.result("That is a settings group. Please list its keys.", False)

            # apply the change via the per-user/global config writer, which routes
            # per-user keys to the calling user's config (core.current_user) and
            # everything else to the global config, and persists to disk
            core.config.set_user_or_global(path, typed_value)

            return self.result(f"Config updated: {' -> '.join(path)} = {typed_value}")
        except Exception as e:
            return self.result(f"Failed to update config: {e}", False)
