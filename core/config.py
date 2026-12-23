import os
import yaml
import copy
import datetime
import core
import modules
import user_modules
import channels
import user_channels
import hashlib
import json
import inspect
import shutil

config = None
_registry_cache = None
_loaded_file_path = None

SCHEMA_CACHE_FILE = ".module_cache.json"

# core settings that were removed from core_settings_schema. sync_config only
# adds missing keys, so without this the old values would linger in config
# files and keep showing up (undescribed) in the webui settings
RETIRED_KEYS = {
    # fork: max_messages capped the history at a number of entries (tool calls and results
    # included), so a chat with tools passed it after about 17 questions and the cut slid
    # on every request: the server processed the whole chat again at each tool call
    # (2026-12-22). max_context and compression already bound the context
    "api": ("slot_cache", "slot_id", "slot_save_path", "max_messages"),
}


def strip_retired_keys(config_dict):
    """remove retired settings from a (global or per-user) config dict in place.
    -> whether any were removed"""
    if not isinstance(config_dict, dict):
        return False
    removed = False
    for section, keys in RETIRED_KEYS.items():
        section_dict = config_dict.get(section)
        if isinstance(section_dict, dict):
            for key in keys:
                if key in section_dict:
                    del section_dict[key]
                    removed = True
    return removed


# fork: settings that moved between sections need a key move, not just a value
# rename: sync_config only adds missing keys, so an old explicit value would be
# orphaned and then pruned when its old section/module disappears from the schema.
# (old section path, key, new section path, key)
MOVED_SETTING_KEYS = [
    (("channels", "settings", "webui"), "stt_diarize_meetings",
     ("modules", "settings", "meetings"), "stt_diarize_meetings"),
]


def _setting_section(config_dict, path, create=False):
    section = config_dict
    for name in path:
        if not isinstance(section, dict):
            return None
        if create and section.get(name) is None:
            # an empty YAML section (`meetings:`) loads as None
            section[name] = {}
        section = section.get(name)
        if not isinstance(section, dict):
            return None
    return section


def move_setting_keys(config_dict):
    """move settings to their new section before the schema sync prunes them"""
    if not isinstance(config_dict, dict):
        return
    for old_path, old_key, new_path, new_key in MOVED_SETTING_KEYS:
        old = _setting_section(config_dict, old_path)
        if not isinstance(old, dict) or old_key not in old:
            continue
        new = _setting_section(config_dict, new_path, create=True)
        if new is None:
            # nowhere to put it (a section that isn't a mapping): keep the old key, so
            # the value isn't lost; the schema sync reports the broken section
            continue
        value = old.pop(old_key)
        # a value already set at the new location wins; it is the more recent edit
        if new_key not in new:
            new[new_key] = value


def migrate_blocked_modules(config_dict):
    """fork: the scheduler's blocked_modules list became approval_policy (module -> allow,
    ask or block). Run before the schema sync prunes the old key. A list that is still the
    old default becomes the new default policy (those modules ask); a list the admin
    changed keeps each listed module blocked, and the rest of the default still asks"""
    scheduler = _setting_section(config_dict, ("modules", "settings", "scheduler")) \
        if isinstance(config_dict, dict) else None
    if not isinstance(scheduler, dict) or "blocked_modules" not in scheduler:
        return
    blocked = scheduler.pop("blocked_modules")
    if "approval_policy" in scheduler:
        return
    if not isinstance(blocked, list):
        return
    names = [str(name).strip().lower() for name in blocked if str(name).strip()]
    if sorted(names) == sorted(core.scheduler.DEFAULT_BLOCKED_MODULES):
        return  # the schema sync fills in the default policy
    policy = dict(core.scheduler.DEFAULT_APPROVAL_POLICY)
    policy.update({name: "block" for name in names})
    scheduler["approval_policy"] = policy


# module setting values whose default was renamed: (section, module, key, old, new).
# sync_config only adds missing keys, so the old value would otherwise stay in config.yml
RENAMED_SETTING_VALUES = [
    # upstream replaced the openlumara_docs/ folder with docs/ (UPSTREAM_PARITY.md)
    ("modules", "docs", "folders", "openlumara_docs", "docs"),
]

def rename_setting_values(config_dict):
    """replace renamed setting values in a global config dict in place"""
    if not isinstance(config_dict, dict):
        return
    for section, name, key, old, new in RENAMED_SETTING_VALUES:
        section_dict = config_dict.get(section)
        all_settings = section_dict.get("settings") if isinstance(section_dict, dict) else None
        settings = all_settings.get(name) if isinstance(all_settings, dict) else None
        if not isinstance(settings, dict):
            continue
        value = settings.get(key)
        if isinstance(value, list):
            renamed = [new if isinstance(v, str) and v.rstrip("/\\") == old else v for v in value]
            settings[key] = core.remove_duplicates(renamed)
        elif isinstance(value, str) and value.rstrip("/\\") == old:
            settings[key] = new


# module ids renamed to match upstream. reconcile_lists() rebuilds enabled and
# disabled from the folders on disk, so an upgrading config would otherwise
# silently forget whether the user had enabled the module.
RENAMED_MODULE_NAMES = (
    ("unsafe_shell", "host_shell"),
    ("sandboxed_shell", "shell"),
)
RENAMED_MODULE_NAME_MAP = dict(RENAMED_MODULE_NAMES)

# model.preloaded_modules. fork: docs is preloaded, so its tools are in the tools list and
# saving a doc needs no tools_load round trip first. a saved list that is still an old
# default gets the new one
PRELOADED_MODULES = ["identity", "memory", "scheduler", "web_search", "web_reader", "docs"]
OLD_PRELOADED_MODULES = (
    ["identity", "memory", "scheduler", "web_search", "web_reader"],
)


def upgrade_default_values(config_dict):
    """replace a saved value that is still an old default with the new default, in place.
    for the global config and each user's config.json (model is a per-user key)"""
    if not isinstance(config_dict, dict):
        return
    model = config_dict.get("model")
    if not isinstance(model, dict):
        return
    saved = model.get("preloaded_modules")
    if isinstance(saved, list) and any(sorted(saved) == sorted(old) for old in OLD_PRELOADED_MODULES):
        model["preloaded_modules"] = list(PRELOADED_MODULES)


def _rename_module_values(values):
    if not isinstance(values, list):
        return values
    return core.remove_duplicates([RENAMED_MODULE_NAME_MAP.get(value, value) for value in values])


def rename_module_names(config_dict):
    """rewrite old module ids in lists, settings keys and blocked-module lists"""
    if not isinstance(config_dict, dict):
        return
    for section_name in ("modules", "user_modules"):
        section = config_dict.get(section_name)
        if not isinstance(section, dict):
            continue
        for key in ("enabled", "disabled"):
            section[key] = _rename_module_values(section.get(key, []))
        if "disabled_prompts" in section:
            section["disabled_prompts"] = _rename_module_values(section["disabled_prompts"])

        settings = section.get("settings")
        if not isinstance(settings, dict):
            continue
        for old, new in RENAMED_MODULE_NAMES:
            if old in settings:
                value = settings.pop(old)
                if new not in settings:
                    settings[new] = value
            if new == "shell":
                shell_settings = settings.get(new)
                if (isinstance(shell_settings, dict)
                        and shell_settings.get("dockerfile_path") == "modules/sandboxed_shell/Dockerfile"):
                    shell_settings["dockerfile_path"] = "modules/shell/Dockerfile"

        scheduler = settings.get("scheduler")
        if isinstance(scheduler, dict) and "blocked_modules" in scheduler:
            scheduler["blocked_modules"] = _rename_module_values(scheduler["blocked_modules"])
        if isinstance(scheduler, dict) and isinstance(scheduler.get("approval_policy"), dict):
            scheduler["approval_policy"] = {RENAMED_MODULE_NAME_MAP.get(name, name): rule
                                            for name, rule in scheduler["approval_policy"].items()}

    model = config_dict.get("model")
    if isinstance(model, dict) and "preloaded_modules" in model:
        model["preloaded_modules"] = _rename_module_values(model["preloaded_modules"])

core_settings_schema = {
    "core": {
        "data_folder": {
            "default": "data",
            "description": "The folder where openlumara stores its data files (chats, memories, etc.)."
        },
        "auto_resume_chats": {
            "default": True,
            "description": "Whether to automatically resume the last active chat on startup."
        },
        "cmd_prefix": {
            "default": "/",
            "description": "The prefix used to determine whether something is a command. For example, when it's set to `/`, all commands must be prefixed with `/` as in `/help`. If you set it to `!`, it will be `!help` instead."
        },
        "tool_timeout": {
            "default": 30,
            "description": "Timeout in seconds for tool execution. This applies per individual tool, and is used to forcefully kill off tools that run too long."
        },
        # fork: the next two aren't upstream's. instance behaviour, so they're in core
        # (admin-only), not in the per-user model section
        "context_compression_keep_turns": {
            "default": 2,
            "min": 0,
            "description": "How many of the newest turns (a user's message and everything the AI did to answer it) the AI keeps word for word when a chat's context is compressed, as long as they fit in a quarter of the context. Everything before them is summarized. 0 summarizes everything."
        },
        "shorten_old_tool_results": {
            "default": True,
            "description": "Show the AI only the start of long tool results from earlier turns, except the newest 3. Results from the turn the AI is working on are always sent whole. The full results stay in the chat, and the AI can run a tool again if it needs the rest. This keeps web pages and files from filling the context. It starts once the chat fills half the context, and shortens several results at a time, so the server can keep reusing its cache in between."
        }
    },
    "api": {
        "url": {
            "default": "http://API_URL_HERE/v1",
            "description": "The base URL for the API endpoint. Get this from your chosen software (such as [llamacpp](https://llama.app/), [koboldcpp](https://koboldai.org/cpp), [lemonade](https://lemonade-server.ai/), or any other software you may prefer) or from your cloud API provider."
        },
        "key": {
            "default": "openlumara-dummy-key",
            "description": "The API key for authentication. For local, this is often unneeded unless you deliberately secured your server with an API key. When in doubt, leave it as default."
        },
        "max_context": {
            "default": 16768,
            "description": "Maximum number of tokens for the context window. This controls how much of your conversation your AI will remember. The higher the context, the further back it will remember, but how much context an AI supports depends on the model. Check your model's details page or modelcard for information on its supported context size."
        },
        "max_output_tokens": {
            "default": 8192,
            "description": "Maximum number of tokens for model output. This controls how much text your AI is allowed to generate. If you like short and sweet responses, set this to a low amount! But if you're coding or having it write entire books or something, you may want to up this value."
        },
        "use_developer_role": {
            "default": False,
            "description": "Enables the `developer` role for system prompts (see [this page](https://developers.openai.com/api/docs/guides/text#message-roles-and-instruction-following)). This helps the model distinguish between openlumara's instructions and your messages. Note: Not all models support this; unsupported models may crash if enabled.",
        },
        "custom_fields": {
            "type": "object",
            "default": {},
            "description": "Additional custom fields to send with API requests. You can put anything in here that your chosen API supports!"
        },
        "custom_headers": {
            "type": "object",
            "default": {},
            "description": "Additional HTTP headers to send with API requests (for example X-Cache: on), for APIs, gateways or proxies that read them."
        },
        "voice_enabled": {
            "default": True,
            "description": "Enable microphone voice input in the chat. Toggle off to hide the mic button."
        },
        "voice_language": {
            "type": "text",
            "default": "en",
            "description": "The language to transcribe voice input in (for example en, es, de), or 'auto' to detect it per recording. Whisper servers use this; tj-server-tools (Parakeet) always detects the language itself."
        },
        "voice_hotwords": {
            "type": "text",
            "default": "",
            "description": "Whisper servers only (tj-server-tools/Parakeet ignores it): a vocabulary hint - names, technical terms, or phrases the engine often gets wrong. Leave empty for none."
        },
        "voice_url": {
            "type": "text",
            "default": "",
            "description": "The URL of a speech-to-text endpoint for voice input (tj-server-tools at http://host:5003/v1/audio/transcriptions, or a whisper.cpp server's /inference). When set, transcriptions go to this server instead of the AI's own /audio/transcriptions endpoint. The stt_whisper_server_url in Settings -> Channels -> webui takes priority when both are set."
        },
        "voice_auto_stop": {
            "default": 3,
            "min": 0,
            "max": 10,
            "step": 0.5,
            "description": "Seconds of silence after you stop talking before voice input ends on its own. 0 turns it off (click the mic, or press Enter to stop and send)."
        },
        "voice_output": {
            "type": "select",
            "default": "button",
            "options": {
                "off": 0,
                "button": 1,
                "auto": 2
            },
            "description": "Reading replies aloud (needs tts_server_url in Settings -> Channels -> webui). off: never. button: a speaker button on each reply reads it on demand. auto: sending a message with the mic, or tapping a reply's speaker button, makes every following reply in that chat read aloud automatically, however you send (keyboard dictation included). It stops when you press stop on a reply being read, switch chats, reload the page, or send nothing for 10 minutes."
        },
        "voice_output_voice": {
            "type": "select",
            "default": "",
            "options": {},
            "description": "The voice replies are read in, from the voices the TTS server offers. Until you pick one, replies use the server's default voice."
        },
        "voice_output_speed": {
            "default": 1.0,
            "min": 0.5,
            "max": 2.5,
            "step": 0.05,
            "description": "How fast replies are read aloud: 1 is the voice's normal pace, 1.5 is half again as fast. The pitch stays the same. Speech stays clear up to about 2; at 2.5 words start to blur."
        }
    },
    "model": {
        "name": {
            "default": "",
            "description": "The name of the AI model to use."
        },
        "temperature": {
            "default": 0.7,
            "description": "Sampling temperature for the model (0.0 to 2.0)."
        },
        "use_tools": {
            "default": True,
            "description": "Enable tool/function calling for the model. Turn this off if you just wanna talk to the AI and don't care for all this agentic stuff! Essentially turns it into a chatbot that can't actually do anything, but it can still answer your questions."
        },
        "dynamic_tool_loading": {
            "default": True,
            "description": "When enabled, only a small selection of tools is loaded at first, but the AI can load them dynamically from enabled openlumara modules. When disabled, all available tools are loaded at startup for immediate use.",
            "depends": "use_tools"
        },
        "preloaded_modules": {
            "default": list(PRELOADED_MODULES),
            "description": "List of module names whose tools are always preloaded at startup. Keeps frequently-used tools available immediately, everything else stays available via the dynamic tool loader.",
            "type": "list",
            "depends": "use_tools"
        },
        "automatically_compress_context": {
            "default": True,
            "description": """
When enabled, context will automatically be compressed when the threshold (defined below) is hit. This will make the AI summarize the current state of your conversation, so that it can continue where it left off without having to reprocess the entire context with every request. This will let you have an 'infinite context window' of sorts where the AI can keep working on your request forever.

When disabled, it will instead remove your old messages from context to make space for new ones - which is fine at small context sizes, but can be really slow at large context sizes. You will still have infinite context, but as soon as you hit the context window's size limit, requests will slow down massively.
            """.strip()
        },
        "context_compression_threshold": {
            # fork: upstream's default is 0.7
            "default": 0.9,
            "description": "Percentage of the context that must be full in order for the automatic compression to trigger."
        },
        "enable_thinking": {
            "default": True,
            "description": "Enable reasoning (thinking) for the model."
        },
        "keep_reasoning_in_context": {
            "default": True,
            "description": "Keep the model's reasoning process in the conversation context. If you turn this off, the model won't remember its own thoughts, just the conclusions it drew. Can be useful for saving context.",
            "depends": "enable_thinking"
        },
        "only_preserve_reasoning_for_current_agentic_loop": {
            "default": True,
            "description": "An 'agentic loop' is a chain of multiple thoughts, toolcalls, and so on, until the AI reaches a conclusion. When you make a request to the AI, such as `search the web for kitty facts and write a summary of it to a note`, it will first think, then do the web search, then think again (sometimes), then write it to a note, and then it will tell you that it's done. That's an agentic loop! So when you enable this, the AI will forget the thoughts it had in previous agentic loops, which is a huge context/token saver.",
            "depends": {"enable_thinking": True, "keep_reasoning_in_context": True},
        },
        "reasoning_effort": {
            "default": "none",
            "type": "select",
            "description": "The reasoning effort level for the model. This controls how deeply the model will think before answering, but it only works on koboldcpp and some cloud API's. Set to none to outright disable sending this with the request.",
            "options": {
                "none": 0,
                "low": 1,
                "medium": 2,
                "high": 3,
                "xhigh": 4,
                "max": 5
            },
            "depends": "enable_thinking"
        },
    },
    "channels": {
        "enabled": {
            "default": [],
            "description": "List of enabled channel names.",
            "type": "list"
        },
        "disabled": {
            "default": [],
            "description": "List of disabled channel names.",
            "type": "list"
        },
        "settings": {
            "default": {},
            "description": "Per-channel settings, keyed by channel name."
        }
    },
    "user_channels": {
        "path": {
            "default": "user_channels",
            "description": "Directory path for user-defined channels."
        },
        "enabled": {
            "default": [],
            "description": "List of enabled user channel names.",
            "type": "list"
        },
        "disabled": {
            "default": [],
            "description": "List of disabled user channel names.",
            "type": "list"
        },
        "settings": {
            "default": {},
            "description": "Per-user-channel settings, keyed by channel name."
        }
    },
    "modules": {
        "enabled": {
            "default": [],
            "description": "List of enabled module names.",
            "type": "list"
        },
        "disabled": {
            "default": [],
            "description": "List of disabled module names.",
            "type": "list"
        },
        "settings": {
            "default": {},
            "description": "Per-module settings, keyed by module name."
        }
    },
    "user_modules": {
        "path": {
            "default": "user_modules",
            "description": "Directory path for user-defined modules."
        },
        "enabled": {
            "default": [],
            "description": "List of enabled user module names.",
            "type": "list"
        },
        "disabled": {
            "default": [],
            "description": "List of disabled user module names.",
            "type": "list"
        },
        "settings": {
            "default": {},
            "description": "Per-user-module settings, keyed by module name."
        }
    }
}

DEFAULT_MODULES = (
    "tutorial",
    "docs",
    "identity",
    "models",
    "channel",
    "modules",
    "chats",
    "context",
    "memory",
    "scheduler",
    "calendar",
    "meetings",
    "time",
    "auto_backup"
)

DEFAULT_CHANNELS = ["cli", "webui"]

def _flatten_settings(settings_dict):
    """Recursively flattens a settings dictionary by extracting 'default' values."""
    if isinstance(settings_dict, dict) and "default" in settings_dict:
        return _flatten_settings(settings_dict["default"])
    if isinstance(settings_dict, dict):
        return {k: _flatten_settings(v) for k, v in settings_dict.items()}
    return settings_dict

default_config = _flatten_settings(core_settings_schema)

class ConfigManager:
    def __init__(self, config, base_path=None):
        self.root_config = config
        self.base_path = base_path or []

    def get(self, *args, **kwargs):
        """Shorthand for accessing nested config values.
        Usage: config.get("api", "url") or config.get("api", "url", default_value)
        """
        # reload from disk
        self.root_config.load()

        default = kwargs.get("default", None)
        if not args:
            return default

        keys = list(args)
        # If the last argument is not a string, or is empty, treat it as an explicit default
        if keys and not isinstance(keys[-1], str) or not keys[-1]:
            default = keys.pop()

        # Start from the root config and traverse through the base path
        current = self.root_config
        for k in self.base_path:
            if isinstance(current, dict) and k in current:
                current = current[k]
            else:
                return default

        # Then traverse through the provided keys
        for key in keys:
            if isinstance(current, dict) and key in current:
                current = current[key]
            else:
                return default
        return current

    def to_dict(self):
        # reload from disk
        self.root_config.load()

        # Start from the root config and traverse through the base path
        current = self.root_config
        for k in self.base_path:
            if isinstance(current, dict) and k in current:
                current = current[k]
            else:
                return {}

        return dict(current)

    def __getitem__(self, key):
        """Access items using bracket notation: config['key']"""
        current = self.root_config
        for k in self.base_path + [key]:
            if isinstance(current, dict) and k in current:
                current = current[k]
            else:
                raise KeyError(key)
        return current

    def __setitem__(self, key, value):
        """Set items using bracket notation: config['key'] = value"""
        current = self.root_config
        for k in self.base_path:
            if k not in current or not isinstance(current[k], dict):
                current[k] = {}
            current = current[k]

        current[key] = value
        if hasattr(self.root_config, 'save'):
            self.root_config.save()

    def __contains__(self, key):
        """Check if key exists: 'key' in config"""
        current = self.root_config
        for k in self.base_path:
            if isinstance(current, dict) and k in current:
                current = current[k]
            else:
                return False
        return isinstance(current, dict) and key in current

def _discover_available_names(package):
    """
    Discover module names from filesystem WITHOUT importing them.
    This allows the config to know what modules exist without loading them.
    Folder-only layout: a folder counts only if it contains module.py or channel.py.
    """
    return core.modules.discover_module_names(package)

def _get_registry_data(enabled_channels=None, enabled_user_channels=None, enabled_modules=None, enabled_user_modules=None):
    """
    Build registry data, importing ONLY enabled modules/channels.

    Available names are discovered via filesystem scanning.
    Instances are only created for enabled items.
    """
    global _registry_cache

    # Build cache key from enabled lists
    cache_key = (
        tuple(enabled_channels or []),
        tuple(enabled_user_channels or []),
        tuple(enabled_modules or []),
        tuple(enabled_user_modules or [])
    )

    if _registry_cache is not None and _registry_cache.get('key') == cache_key:
        return _registry_cache['data']

    # Discover all available names from filesystem (no imports!)
    available_channels = _discover_available_names(channels)
    available_user_channels = _discover_available_names(user_channels)
    available_modules = _discover_available_names(modules)
    available_user_modules = _discover_available_names(user_modules)

    # Only import and instantiate ENABLED items
    chan_inst = list(core.modules.load(
        channels, core.channel.Channel, filter=enabled_channels, loading_config=True
    )) if enabled_channels else []

    user_chan_inst = list(core.modules.load(
        user_channels, core.channel.Channel, filter=enabled_user_channels, loading_config=True
    )) if enabled_user_channels else []

    mod_inst = list(core.modules.load(
        modules, core.module.Module, filter=enabled_modules, loading_config=True
    )) if enabled_modules else []

    user_mod_inst = list(core.modules.load(
        user_modules, core.module.Module, filter=enabled_user_modules, loading_config=True
    )) if enabled_user_modules else []

    result = [
        {
            "section_key": "channels",
            "instances": chan_inst,
            "available_names": available_channels,
            "names": [core.modules.get_name(m) for m in chan_inst],
            "default_names": DEFAULT_CHANNELS
        },
        {
            "section_key": "user_channels",
            "instances": user_chan_inst,
            "available_names": available_user_channels,
            "names": [core.modules.get_name(m) for m in user_chan_inst],
            "default_names": []
        },
        {
            "section_key": "modules",
            "instances": mod_inst,
            "available_names": available_modules,
            "names": [core.modules.get_name(m) for m in mod_inst],
            "default_names": DEFAULT_MODULES
        },
        {
            "section_key": "user_modules",
            "instances": user_mod_inst,
            "available_names": available_user_modules,
            "names": [core.modules.get_name(m) for m in user_mod_inst],
            "default_names": []
        }
    ]

    _registry_cache = {'key': cache_key, 'data': result}
    return result

def _inject_settings_into_dict(target_dict, instances, section_key):
    """Helper to build the schema by injecting class settings defaults."""
    section = target_dict.setdefault(section_key, {})
    settings = section.setdefault("settings", {})
    for inst in instances:
        name = core.modules.get_name(inst)
        defaults = getattr(inst, 'settings', {})
        if isinstance(defaults, dict) and defaults:
            # We inject the full dict (including descriptions) into the schema.
            # sync_config will later replace these dicts with flat values
            # if the user has provided them in the config file.
            settings[name] = defaults.copy()

def _get_module_schema_cache():
    """
    Returns a dictionary containing the cached schemas and checksums for all modules/channels.
    If the cache is missing or outdated, it performs a refresh.
    """
    cache_path = os.path.abspath(os.path.join(core.get_path(), SCHEMA_CACHE_FILE))
    cache = {"channels": {}, "user_channels": {}, "modules": {}, "user_modules": {}}

    # Load existing cache
    if os.path.exists(cache_path):
        try:
            with open(cache_path, 'r') as f:
                cache = json.load(f)
        except Exception as e:
            print(f"[CORE] error while loading module cache {core.detail_error(e)}")
    else:
        print(f"[CORE] creating module cache at {cache_path}")

    package_map = {
        "channels": (channels, core.channel.Channel),
        "user_channels": (user_channels, core.channel.Channel),
        "modules": (modules, core.module.Module),
        "user_modules": (user_modules, core.module.Module)
    }

    sections_to_refresh = set()
    static_changes = False

    # 1. Check for deletions or changes in existing cache
    for section_key, (package, _) in package_map.items():
        available_names = _discover_available_names(package)

        if section_key not in cache.keys():
            continue

        for name in list(cache[section_key].keys()):
            if name not in available_names:
                del cache[section_key][name]
                sections_to_refresh.add(section_key)
                continue

            # Use the same folder-entry lookup as discovery and loading: the entry
            # file is <name>/module.py or <name>/channel.py, not <name>.py.
            found_file = core.modules._get_module_file_path(package, name)
            if not found_file:
                sections_to_refresh.add(section_key)
                continue

            entry = cache[section_key][name]
            deps = core.modules._extract_deps_from_file(found_file)
            missing = bool(deps and core.modules._check_missing_deps(deps))
            # fork: a schema read from the file (`static`) stands in only while the
            # dependencies are missing: once they're installed, load the real one. Tried
            # once per run: a module that still fails to import keeps its static entry,
            # and every read would otherwise reload the whole section.
            if entry.get("static") and not missing:
                tried = (section_key, name, entry.get("checksum"))
                if tried not in _STATIC_REFRESH_TRIED:
                    _STATIC_REFRESH_TRIED.add(tried)
                    sections_to_refresh.add(section_key)
                    continue

            if entry.get("checksum") == _get_file_checksum(found_file):
                continue

            # The loader skips entries with missing dependencies. Read literal
            # metadata from the changed file so Settings still knows the module;
            # it's marked static, so the real one replaces it once they're installed.
            if missing:
                static = core.modules._static_schema_from_file(found_file, package, name)
                if static:
                    cache[section_key][name] = _static_entry(static, found_file)
                    static_changes = True
                continue

            sections_to_refresh.add(section_key)

        # 2. Check for new modules
        if section_key not in sections_to_refresh:
            for name in available_names:
                if name not in cache[section_key]:
                    # A module whose dependencies are missing is skipped by
                    # loader.load(), but its literal settings can still be cached
                    # and synced into config.yml. Don't treat it as new on every
                    # read; once its deps are installed the normal reload applies.
                    entry_file = core.modules._get_module_file_path(package, name)
                    deps = core.modules._extract_deps_from_file(entry_file) if entry_file else []
                    if deps and core.modules._check_missing_deps(deps):
                        static = (
                            core.modules._static_schema_from_file(entry_file, package, name)
                            if entry_file else None
                        )
                        if static:
                            cache[section_key][name] = _static_entry(static, entry_file)
                            static_changes = True
                        continue
                    sections_to_refresh.add(section_key)
                    break

    # 3. Refresh cache if needed
    if sections_to_refresh:
        for section_key in sections_to_refresh:
            package, base_class = package_map[section_key]
            try:
                # Force reload modules to pick up schema changes from disk
                classes = core.modules.load(package, base_class, reload=True, loading_config=True)

                for cls in classes:
                    name = core.modules.get_name(cls)
                    settings = getattr(cls, 'settings', {})

                    # Capture docstring and the unsafe class attribute
                    docstring = inspect.getdoc(cls) or ""
                    unsafe = getattr(cls, 'unsafe', False)
                    # groups the module under a heading in the settings ("core", "life", ...)
                    category = getattr(cls, 'category', '') or ''

                    module = inspect.getmodule(cls)
                    checksum = ""
                    if module and hasattr(module, '__file__') and module.__file__:
                        py_file = module.__file__.replace('.pyc', '')
                        checksum = _get_file_checksum(py_file) if os.path.exists(py_file) else _get_file_checksum(module.__file__)

                    cache[section_key][name] = {
                        "schema": settings,
                        "checksum": checksum,
                        "metadata": {
                            "docstring": docstring,
                            "unsafe": unsafe,  # Added to cache
                            "category": category
                        }
                    }

            except Exception as e:
                print(f"[CORE] Failed to refresh cache for {section_key}: {core.detail_error(e)}")

    if sections_to_refresh or static_changes:
        try:
            with open(cache_path, 'w') as f:
                json.dump(cache, f, indent=2)
        except Exception as e:
            print(f"[CORE] failed to save module cache: {core.detail_error(e)}")

    return cache

# (section, name, checksum) of static entries already reloaded once this run
_STATIC_REFRESH_TRIED = set()


def _static_entry(static, file_path):
    """a cache entry read from a module's file (its dependencies are missing): marked, so the
    real one replaces it once they're installed"""
    return {**static, "checksum": _get_file_checksum(file_path), "static": True}


def _get_file_checksum(filepath):
    """Calculate MD5 checksum of a file."""
    hasher = hashlib.md5()
    try:
        with open(filepath, 'rb') as f:
            while chunk := f.read(8192):
                hasher.update(chunk)
        return hasher.hexdigest()
    except Exception:
        return ""


def _merge_core_settings(user_config, schema):
    """
    Recursively merges user_config with core_settings_schema.
    This is analogous to _merge_module_settings but for core config sections.
    """
    if not isinstance(schema, dict):
        return user_config

    if isinstance(schema, dict) and "default" in schema:
        if isinstance(user_config, dict) and "default" in user_config:
            return schema["default"]
        return user_config if user_config is not None else schema["default"]

    if not isinstance(user_config, dict):
        user_config = {}

    new_config = {}
    for k, v in schema.items():
        if k in user_config:
            new_config[k] = _merge_core_settings(user_config[k], v)
        else:
            new_config[k] = _flatten_settings(v)
    return new_config

def apply_core_settings_schema(user_config, schema):
    """
    Applies the core_settings_schema to user_config, merging defaults.
    Returns a new dict with all schema keys present and defaults filled in.
    """
    if not isinstance(user_config, dict):
        user_config = {}

    result = {}
    for section_key, section_schema in schema.items():
        user_section = user_config.get(section_key, {})
        if isinstance(section_schema, dict) and isinstance(user_section, dict):
            result[section_key] = _merge_core_settings(user_section, section_schema)
        else:
            result[section_key] = _flatten_settings(section_schema)
    return result

def get_schema(*args, **kwargs):
    """
    Returns the config schema using the on-disk cache.
    Contains all possible module settings to allow persistence for disabled modules.
    """
    schema = _merge_core_settings({}, core_settings_schema)
    cache = _get_module_schema_cache()

    for section_key, section_cache in cache.items():
        section = schema.setdefault(section_key, {})
        settings = section.setdefault("settings", {})
        for name, data in section_cache.items():
            # Flatten the settings here so the schema only contains values.
            # This prevents metadata (description, default) from leaking into the config file.
            settings[name] = _flatten_settings(data["schema"])

    return schema

def get_module_structure():
    """
    Returns a flat dictionary containing settings and metadata for all
    available modules, channels, and user_modules.

    Structure:
    {
        "name": {
            "settings": { ... },
            "metadata": {
                "doc": "...",
                "unsafe": True/False,
                "category": "core" | "life" | ... | "",
                "type": "module" | "channel" | "user_module"
            }
        }
    }
    """
    cache = _get_module_schema_cache()
    metadata_registry = {}

    # Map section keys to their descriptive type strings
    type_map = {
        "channels": "channel",
        "user_channels": "user_channel",
        "modules": "module",
        "user_modules": "user_module"
    }

    for section_key, section_cache in cache.items():
        type_str = type_map.get(section_key, "unknown")

        for name, data in section_cache.items():
            metadata = data["metadata"]

            metadata_registry[name] = {
                "settings": data["schema"],
                "metadata": {
                    "doc": metadata["docstring"],
                    "unsafe": metadata["unsafe"],
                    # missing in caches written before categories existed
                    "category": metadata.get("category", ""),
                    "type": type_str
                }
            }

    return metadata_registry


def get_core_settings_structure():
    """
    Returns the core settings schema in a format compatible with the frontend's
    settings UI. Similar to get_module_structure() but for core config sections.

    Structure:
    {
        "section_name": {
            "settings": { ... },  # Full schema with defaults, descriptions, types
            "metadata": {
                "doc": "...",  # Description of the section
                "unsafe": False
            }
        }
    }
    """
    structure = {}
    
    for section_key, section_schema in core_settings_schema.items():
        if not isinstance(section_schema, dict):
            continue
        
        settings = {}
        description = ""
        
        for field_key, field_schema in section_schema.items():
            if not isinstance(field_schema, dict):
                continue
            
            # Extract description from the first field's schema if available
            if not description and "description" in field_schema:
                description = field_schema["description"]
            
            # Build the settings entry using the same structure as module settings
            settings[field_key] = {
                "default": field_schema.get("default"),
                "description": field_schema.get("description", ""),
                "type": field_schema.get("type"),
                "options": field_schema.get("options"),
                "unsafe": field_schema.get("unsafe", False),
                "depends": field_schema.get("depends"),
                "min": field_schema.get("min"),
                "max": field_schema.get("max"),
                "step": field_schema.get("step")
            }
        
        structure[section_key] = {
            "settings": settings,
            "metadata": {
                "doc": f"Configure {section_key.replace('_', ' ').title()}",
                "unsafe": False
            }
        }
    
    return structure

def sync_config(user_config, schema):
    """Recursively syncs structural keys from the schema."""
    if not isinstance(schema, dict) or not isinstance(user_config, dict):
        return schema

    result = dict(user_config)
    for key, schema_val in schema.items():
        if key in result:
            user_val = result[key]
            if isinstance(schema_val, (dict, list)) and len(schema_val) == 0:
                continue
            if isinstance(schema_val, dict) and isinstance(user_val, dict):
                result[key] = sync_config(user_val, schema_val)
        else:
            result[key] = schema_val
    return result

def reconcile_lists(available_names, default_names, section_config):
    """
    Updates the enabled/disabled lists based on filesystem discovery.
    available_names comes from filesystem scanning, not imports.
    """
    available = set(available_names)
    defaults = set(default_names)

    enabled = set(section_config.get("enabled", [])) & available
    disabled = set(section_config.get("disabled", [])) & available

    known = enabled | disabled
    new_items = available - known

    new_enabled = new_items & defaults
    new_disabled = new_items - defaults

    return {
        "enabled": sorted(list(enabled | new_enabled)),
        "disabled": sorted(list(disabled | new_disabled))
    }


def _merge_module_settings(current_settings, module_defaults):
    """Recursively merges current_settings with module_defaults schema."""
    if isinstance(module_defaults, dict) and "default" in module_defaults:
        if isinstance(current_settings, dict) and "default" in current_settings:
            return module_defaults["default"]
        return current_settings if current_settings is not None else module_defaults["default"]

    if not isinstance(module_defaults, dict):
        return current_settings if current_settings is not None else module_defaults

    if not isinstance(current_settings, dict):
        current_settings = {}

    new_settings = {}
    for k, v in module_defaults.items():
        if k in current_settings:
            new_settings[k] = _merge_module_settings(current_settings[k], v)
        else:
            new_settings[k] = _flatten_settings(v)
    return new_settings

def sync_module_settings(config_dict, instances, section_key, available_names):
    """
    Performs deep pruning and merging of module settings.
    - Removes settings for modules not on disk.
    - Keeps settings for disabled modules.
    - Merges defaults for enabled modules.
    """
    section = config_dict.setdefault(section_key, {})
    settings = section.setdefault("settings", {})

    # 1. Remove settings for modules that are no longer on the filesystem
    for name in list(settings.keys()):
        if name not in available_names:
            del settings[name]

    # 2. For modules that ARE on disk, handle enabled vs disabled
    for inst in instances:
        name = core.modules.get_name(inst)
        module_defaults = getattr(inst, 'settings', {})
        if not isinstance(module_defaults, dict):
            continue

        if name in settings and isinstance(settings[name], dict):
            # Module is enabled and has existing settings: merge them
            settings[name] = _merge_module_settings(settings[name], module_defaults)
            if not settings[name]:
                del settings[name]
        elif module_defaults:
            # Module is enabled but has no existing settings: provide defaults
            flat_defaults = _flatten_settings(module_defaults)
            if flat_defaults:
                settings[name] = flat_defaults

    # Note: If a module is in available_names but NOT in instances,
    # it is disabled and we leave its settings in 'settings' untouched.


def load(file_path=None):
    """
    Load config file.

    An explicitly given file_path is remembered, so later no-arg reloads
    (e.g. after auto-installer changes) reload the same file instead of
    silently falling back to the project-root default config.
    """
    new_config = False

    global config
    global _registry_cache
    global _loaded_file_path
    _registry_cache = None

    if not file_path and _loaded_file_path:
        file_path = _loaded_file_path

    if file_path:
        _loaded_file_path = file_path
        filename = os.path.splitext(os.path.basename(file_path))[0]
        dirname = os.path.dirname(file_path)
    else:
        filename = "config"
        dirname = core.get_path()

    config = core.storage.StorageDict(filename, "yaml", path=dirname, override_temporary=True)
    if not config:
        new_config = True

    raw_config = dict(config) if config else {}
    # snapshot the on-disk state before syncing: sync_config shares nested
    # dicts with raw_config and sync_module_settings prunes them in place, so
    # raw_config itself is no longer trustworthy for the changed? comparison
    # below
    original_config = copy.deepcopy(raw_config)

    # fork: rename module ids before the registry is built, so a saved enabled
    # or disabled choice survives the folder rename
    rename_module_names(raw_config)

    enabled_channels = raw_config.get("channels", {}).get("enabled", [])
    if not enabled_channels and new_config:
        enabled_channels = DEFAULT_CHANNELS

    enabled_modules = raw_config.get("modules", {}).get("enabled", [])
    if not enabled_modules and new_config:
        enabled_modules = DEFAULT_MODULES

    enabled_user_modules = raw_config.get("user_modules", {}).get("enabled", [])
    enabled_user_channels = raw_config.get("user_channels", {}).get("enabled", [])

    # Use the new cached schema (contains all possible settings)
    schema = get_schema()

    # Registry only contains ENABLED instances and their available names
    registry = _get_registry_data(enabled_channels, enabled_user_channels, enabled_modules, enabled_user_modules)

    if new_config:
        target = copy.deepcopy(schema)
    else:
        # fork: move old keys before the schema sync fills in new defaults,
        # otherwise an injected default looks like a newer explicit value
        source_config = copy.deepcopy(raw_config)
        move_setting_keys(source_config)
        migrate_blocked_modules(source_config)
        target = sync_config(source_config, schema)
        strip_retired_keys(target)
        rename_setting_values(target)
        upgrade_default_values(target)

    # Sync settings and reconcile lists
    for item in registry:
        # Pass available_names so we know what to prune
        sync_module_settings(target, item['instances'], item['section_key'], item['available_names'])

        state = reconcile_lists(
            item['available_names'],
            item['default_names'],
            target.get(item['section_key'], {})
        )
        target[item['section_key']]['enabled'] = state['enabled']
        target[item['section_key']]['disabled'] = state['disabled']

    config.load(target)
    # only rewrite the file when the sync actually changed something: saving
    # rewrites the whole yaml via safe_dump and strips any comments the user
    # wrote in their config, so an unchanged config must not be re-saved
    if new_config or target != original_config:
        config.save()

    if new_config:
        print(f"A new configuration file has been created at {config.path}.")

def get(*args, **kwargs):
    """Shorthand for accessing nested config values.
    Usage: config.get("api", "url") or config.get("api", "url", default_value)

    Auto-merges per-user config over global config when core.current_user is set.
    """
    global config, default_config

    default = kwargs.get("default", None)
    if not args:
        return default

    keys = list(args)
    # If the last argument is not a string, or is empty, treat it as an explicit default
    if keys and not isinstance(keys[-1], str) or not keys[-1]:
        default = keys.pop()

    # Safely resolve to a dictionary
    try:
        value = dict(config) if config else {}
    except (TypeError, ValueError):
        value = {}

    # Merge with defaults to fill in sections stripped during migration
    # (e.g., api/model were moved to per-user config, so global config no longer has them)
    for k, v in default_config.items():
        if k not in value:
            value[k] = v

    # Auto-merge per-user config if there's an active user
    username = core.current_user.get()
    if username:
        value = _merge_user_config_over(value, username)

    for key in keys:
        if isinstance(value, dict) and key in value:
            value = value[key]
        else:
            return default
    return value


# ---------------------
# Per-user config
# ---------------------

PER_USER_KEYS = {
    "api",
    "model",
    "appearance",
    "audio",
}

PER_USER_CORE_KEYS = {
    "auto_resume_chats",
    "cmd_prefix",
    "tool_timeout",
}

def _deep_merge(base, override):
    """Deep merge override into base, returning a new dict."""
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result

def _merge_user_config_over(global_config, username):
    """Merge per-user config over global config, returning merged dict."""
    user_config = load_user_config(username)

    # Fill in missing sections from defaults (e.g. api/model were migrated
    # to per-user config so global config may not contain them).
    merged = dict(global_config)
    for k, v in default_config.items():
        if k not in merged:
            merged[k] = copy.deepcopy(v)

    # Fill missing nested keys before user overrides: an existing api section
    # must not hide defaults such as api.voice_enabled.
    for section in PER_USER_KEYS:
        defaults = default_config.get(section)
        if not isinstance(defaults, dict) or not isinstance(merged.get(section), dict):
            continue
        merged[section] = _deep_merge(copy.deepcopy(defaults), merged[section])

    core_defaults = default_config.get("core")
    if isinstance(core_defaults, dict) and isinstance(merged.get("core"), dict):
        merged["core"] = dict(merged["core"])
        for key in PER_USER_CORE_KEYS:
            if key in core_defaults and key not in merged["core"]:
                merged["core"][key] = copy.deepcopy(core_defaults[key])

    if not user_config:
        return merged

    merged = dict(merged)

    for section in PER_USER_KEYS:
        if section in user_config:
            if section in merged and isinstance(merged[section], dict) and isinstance(user_config[section], dict):
                merged[section] = _deep_merge(merged[section], user_config[section])
            else:
                merged[section] = user_config[section]

    if "core" in user_config and isinstance(user_config["core"], dict):
        if "core" not in merged or not isinstance(merged["core"], dict):
            merged["core"] = {}
        else:
            merged["core"] = dict(merged["core"])
        for key in PER_USER_CORE_KEYS:
            if key in user_config["core"]:
                merged["core"][key] = user_config["core"][key]

    return merged

class UserConfigError(Exception):
    """fork: a user's config.json wasn't saved. the message says why, for the user"""


# fork: users whose config.json existed but couldn't be read at their last load (and had
# no last good copy), so a dict the caller built from that empty read must not be saved
_unreadable_user_configs = set()


def load_user_config(username):
    """Load per-user config from {data_folder}/{username}/config.json, with caching.
    fork: a file that can't be read gives the last good copy, or {}; never raises for it,
    except for a file that isn't UTF-8 (UnicodeDecodeError)"""
    cache_key = f"uc_{username}"
    if hasattr(load_user_config, '_cache') and cache_key in load_user_config._cache:
        cached_data, cached_mtime = load_user_config._cache[cache_key]
        try:
            if os.path.getmtime(user_config_path_for_cache(username)) == cached_mtime:
                return cached_data
        except OSError:
            pass
    user_config_path = core.get_data_path("config.json", user=username)
    if not os.path.exists(user_config_path):
        result = {}
        if not hasattr(load_user_config, '_cache'):
            load_user_config._cache = {}
        load_user_config._cache[cache_key] = (result, 0)
        return result
    try:
        with open(user_config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("config.json is not a JSON object")
        # dropped from what we hand out. fork: and from the file, at once, so a retired
        # setting doesn't wait on disk for the user's next settings save
        retired = strip_retired_keys(data)
        upgrade_default_values(data)
        if retired and not core.storage.TEMPORARY:
            try:
                core.storage.atomic_write(user_config_path, json.dumps(data, indent=2))
                core.log("config", f"Removed retired settings from {username}'s config")
            except OSError as e:
                core.log("config", f"Couldn't remove retired settings from {username}'s config: {e}")
        mtime = os.path.getmtime(user_config_path)
        if not hasattr(load_user_config, '_cache'):
            load_user_config._cache = {}
        load_user_config._cache[cache_key] = (data, mtime)
        _unreadable_user_configs.discard(username)
        return data
    except UnicodeDecodeError:
        # a file that isn't UTF-8 is not read as empty: a settings save would then
        # write over it. strip_retired_user_keys() catches it per user
        raise
    except (ValueError, OSError) as e:
        # fork: bad JSON, not a JSON object, or can't be opened right now. the last good
        # copy, if there is one, rather than nothing; otherwise {} and the user is marked,
        # so save_user_config() won't write a dict built from this empty read over the file
        cached = getattr(load_user_config, "_cache", {}).get(cache_key)
        if cached is not None and cached[1]:
            return cached[0]
        if username not in _unreadable_user_configs:
            core.log("config", f"Couldn't read {username}'s config.json, using the defaults: "
                               f"{core.detail_error(e)}")
        _unreadable_user_configs.add(username)
        return {}

def strip_retired_user_keys():
    """fork, at startup: remove retired settings from every user's config.json now
    (load_user_config writes the cleaned file back), not at each user's first request"""
    folder = core.get_data_path()
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return
    for name in names:
        if not os.path.isfile(os.path.join(folder, name, "config.json")):
            continue
        # one broken file must not stop the server from starting
        try:
            load_user_config(name)
        except Exception as e:
            core.log("config", f"Couldn't check {name}'s config for retired settings: {core.detail_error(e)}")


def user_config_path_for_cache(username):
    """Helper to get user config path for mtime check."""
    return core.get_data_path("config.json", user=username)

def _corrupt_backup_path(path):
    """a free name to move an unreadable file aside to: <path>.corrupt-<time>[-n]
    (os.rename would replace an existing backup on Linux)"""
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = f"{path}.corrupt-{stamp}"
    n = 1
    while os.path.lexists(backup):
        n += 1
        backup = f"{path}.corrupt-{stamp}-{n}"
    return backup


def _check_user_config_overwrite(username, path):
    """fork: before a save, make sure it can't replace settings that couldn't be read.
    raises UserConfigError to refuse. an unparseable file is moved aside first
    (config.json.corrupt-<time>), except under --tmp, where the save is refused"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            existing = json.load(f)
        if not isinstance(existing, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        return
    except OSError as e:
        core.log("config", f"Not saving {username}'s config: config.json can't be read: {core.detail_error(e)}")
        raise UserConfigError("Your settings file couldn't be read, so nothing was saved. Try again.")
    except ValueError as e:  # bad JSON, not UTF-8, or not an object
        if core.storage.TEMPORARY:
            core.log("config", f"Not saving {username}'s config: config.json is unreadable "
                               f"({core.detail_error(e)}) and --tmp leaves it in place")
            raise UserConfigError("Your settings file is damaged, so nothing was saved. "
                                  "An admin needs to fix or remove it.")
        backup = _corrupt_backup_path(path)
        try:
            os.replace(path, backup)
        except OSError as move_error:
            core.log("config", f"Not saving {username}'s config: config.json is unreadable and couldn't be "
                               f"moved aside: {core.detail_error(move_error)}")
            raise UserConfigError("Your settings file is damaged, so nothing was saved. "
                                  "An admin needs to fix or remove it.")
        core.log("config", f"{username}'s config.json was unreadable ({core.detail_error(e)}), "
                           f"moved it to {os.path.basename(backup)}")
        return
    if username in _unreadable_user_configs:
        # readable now, but what the caller is saving was built from a failed read
        core.log("config", f"Not saving {username}'s config: it couldn't be read a moment ago")
        raise UserConfigError("Your settings couldn't be read a moment ago, so nothing was saved. Try again.")


def save_user_config(username, config_dict):
    """Save per-user config to {data_folder}/{username}/config.json.
    fork: written atomically; raises UserConfigError when nothing was saved, and never
    replaces a file that couldn't be read (see _check_user_config_overwrite)"""
    data_folder = core.get_data_path(user=username)
    os.makedirs(data_folder, exist_ok=True)
    user_config_path = os.path.join(data_folder, "config.json")
    _check_user_config_overwrite(username, user_config_path)
    try:
        core.storage.atomic_write(user_config_path, json.dumps(config_dict, indent=2))
    except OSError as e:
        core.log("config", f"Couldn't save {username}'s config: {core.detail_error(e)}")
        raise UserConfigError("Your settings couldn't be saved. Try again.")
    if hasattr(load_user_config, '_cache'):
        load_user_config._cache.pop(f"uc_{username}", None)
    _unreadable_user_configs.discard(username)
    return True

def set_user_or_global(path, value):
    """Write a config value to user config or global config based on PER_USER_KEYS.
    fork: raises UserConfigError when a per-user value couldn't be saved"""
    username = core.current_user.get()
    if username and len(path) >= 1 and path[0] in PER_USER_KEYS:
        # a copy: the loaded dict is the cache's, which must not change if the save fails
        user_cfg = copy.deepcopy(load_user_config(username))
        _write_to_nested(user_cfg, path, value)
        save_user_config(username, user_cfg)
    else:
        current = config
        for key in path[:-1]:
            if key not in current or not isinstance(current[key], dict):
                current[key] = {}
            current = current[key]
        current[path[-1]] = value
        config.save()

def _write_to_nested(data, path, value):
    """Write value to nested dict at path, creating intermediate dicts."""
    current = data
    for key in path[:-1]:
        if key not in current or not isinstance(current[key], dict):
            current[key] = {}
        current = current[key]
    current[path[-1]] = value


# ---------------------
# Migration
# ---------------------

def migrate_to_multiuser():
    """Migrate existing single-user setup to multi-user."""
    data_folder = core.get_data_path(user=None)
    users_file = os.path.join(data_folder, "users.json")

    # Check if users.json already exists in the correct format (dict with "users" key)
    if os.path.exists(users_file):
        try:
            with open(users_file, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if isinstance(existing, dict) and "users" in existing and isinstance(existing["users"], dict):
                return  # Already migrated
            # Old format (list-based) detected, will be converted below
            core.log("core", "Multi-user migration: old users.json format detected, converting...")
        except (json.JSONDecodeError, OSError):
            core.log("core", "Multi-user migration: users.json corrupt, re-creating...")

    core.log("core", "Multi-user migration: starting...")

    # Check for old-format users.json and migrate existing users
    old_users = []
    if os.path.exists(users_file):
        try:
            with open(users_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, list):
                old_users = raw
        except (json.JSONDecodeError, OSError):
            pass

    # If old users exist, use the first admin; otherwise fall back to config.yml credentials
    webui_username = "admin"
    webui_password = "admin"

    if old_users:
        for old_user in old_users:
            if isinstance(old_user, dict) and old_user.get("role") == "admin":
                webui_username = old_user.get("username", "admin")
                # Reuse existing password hash by importing directly
                break
        else:
            # No admin found, use first user
            webui_username = old_users[0].get("username", "admin") if old_users[0] else "admin"
    else:
        try:
            webui_username = config.get("channels", "settings", "webui", "username", default="admin")
            webui_password = config.get("channels", "settings", "webui", "password", default="admin")
        except Exception:
            pass

    if not webui_username:
        webui_username = "admin"
    if not webui_password:
        webui_password = "admin"
        core.log("core", "Multi-user migration: no password found in config, using default 'admin'")

    user_mgr = core.auth.UserManager(data_folder)

    if old_users:
        # Import old users with their existing password hashes
        now = datetime.datetime.now().isoformat()
        new_users = {}
        for old_user in old_users:
            if not isinstance(old_user, dict):
                continue
            uname = old_user.get("username")
            if not uname:
                continue
            new_users[uname] = {
                "password_hash": old_user.get("password_hash", ""),
                "role": old_user.get("role", "user"),
                "created_at": old_user.get("created") or now,
                "last_login": None
            }
            user_mgr._ensure_user_dir(uname)
        data = {"users": new_users}
        user_mgr._save(data)
    else:
        user_mgr.create_user(webui_username, webui_password, "admin")

    user_folder = os.path.join(data_folder, webui_username)
    os.makedirs(user_folder, exist_ok=True)

    # Build skip set: users.json, admin user dir, and any other user dirs
    skip_items = {"users.json", webui_username}
    if old_users:
        for ou in old_users:
            if isinstance(ou, dict):
                skip_items.add(ou.get("username", ""))

    items_to_move = []

    for item in os.listdir(data_folder):
        if item in skip_items:
            continue
        items_to_move.append(item)

    # Copy all files first, then delete originals only if all copies succeed
    moved = []
    try:
        for item in items_to_move:
            src = os.path.join(data_folder, item)
            dst = os.path.join(user_folder, item)
            if os.path.isfile(src):
                shutil.copy2(src, dst)
            else:
                shutil.copytree(src, dst, dirs_exist_ok=True)
            moved.append((src, dst, os.path.isfile(src)))

        # All copies succeeded, now remove originals
        for src, dst, is_file in moved:
            if is_file:
                os.remove(src)
            else:
                shutil.rmtree(src)
    except Exception as e:
        # Rollback: remove copied items
        for src, dst, is_file in moved:
            try:
                if is_file:
                    os.remove(dst)
                else:
                    shutil.rmtree(dst)
            except OSError:
                pass
        # Remove users.json so migration can retry
        try:
            os.remove(users_file)
        except OSError:
            pass
        raise MigrationError(f"Multi-user migration failed: {e}")

    per_user_config = {}

    if "api" in dict(config):
        per_user_config["api"] = dict(config)["api"]
    if "model" in dict(config):
        per_user_config["model"] = dict(config)["model"]

    core_cfg = dict(config).get("core", {})
    if core_cfg:
        per_user_config["core"] = {
            k: v for k, v in core_cfg.items() if k != "data_folder"
        }

    if per_user_config:
        # fork: before api/model leave config.yml below, or a failed save loses them
        try:
            save_user_config(webui_username, per_user_config)
        except UserConfigError as e:
            raise MigrationError(f"Multi-user migration failed: couldn't save {webui_username}'s config: {e}")

    raw = dict(config)
    for key in list(raw.keys()):
        if key in PER_USER_KEYS:
            raw.pop(key, None)

    if "core" in raw:
        raw["core"] = {
            k: v for k, v in raw["core"].items()
            if k not in PER_USER_CORE_KEYS
        }

    config.load(raw)
    config.save()

    core.log("core", f"Multi-user migration: complete. Admin user: {webui_username}")


class MigrationError(Exception):
    """Raised when data migration fails."""
    pass
