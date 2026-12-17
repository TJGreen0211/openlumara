import os
import core
import re
import inspect
import json
import shutil
import asyncio
import copy

class ModuleConfig:
    def __init__(self, module_obj, settings_structure: dict, module_config):
        self.module = module_obj

        # the structure definition of the settings, defined in each module's settings dict
        self.structure = settings_structure

        # the live config, loaded from the config file
        self.config = module_config

    def get(self, *args, **kwargs):
        default = kwargs.get("default", None)
        if not args:
            return default

        keys = list(args)
        # If the last argument is not a string, or is empty, treat it as an explicit default
        if keys and not isinstance(keys[-1], str) or not keys[-1]:
            default = keys.pop()

        current = self.config.to_dict()

        # traverse through the provided keys
        for key in keys:
            if isinstance(current, dict) and key in current:
                current = current[key]
            else:
                return default

        return current

    def to_dict(self):
        """return the module's whole settings section as a plain dict (single disk load instead of
        one per key) so modules can batch-read their config in one prompt build"""
        return self.config.to_dict()

    def set(self, key: str, value):
        if key not in self.config:
            return None

        self.config[key] = value

class Module:
    """Base class for modules/plugins"""

    # can be defined by modules, contains default settings that can be changed by the user
    settings = {}

    # unsafe flag can mark a module as risky to enable in supported settings UI's
    unsafe = False

    # list of python dependencies that need to be installed for the module to work
    dependencies = []

    # while a character is active, only the characters module's prompts are used.
    # set this to True to keep this module's prompts active too (eg. memory, so a
    # character still knows the user). can also be a property backed by a setting
    character_safe = False

    def __init__(self, manager, is_user_module=False, channel=None):
        self.manager = manager
        self.channel = channel # later set by the channel base class, _set_as_active_channel()
        self.name = core.modules.get_name(self) # shorthand alias
        self.disabled_tools = [] # gets scanned when adding tools from the module. you can alter this in a module's __init__() to selectively disable tools.

        # load module config
        config_target = "modules" if not is_user_module else "user_modules"
        self.config = ModuleConfig(
            self,
            self.settings,
            core.config.ConfigManager(core.config.config, base_path=[config_target, "settings", self.name])
        )

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # Scan the class for methods decorated with @command
        for attr_name in dir(cls):
            method = getattr(cls, attr_name)
            # Check if it's a function and has our custom attribute
            if callable(method) and hasattr(method, "_is_command"):
                cmd_name = method._command_name
                register_command_handler(cmd_name, cls, method)

    # alias for self.manager.log()
    def log(self, category: str, message: str):
        self.manager.log(category, message)

    def user_storage(self, name: str, storage_type: str, cache: dict, storage_cls):
        """get (or lazily create) per-user storage for a data file.

        each user gets their own file under data/{username}/, falling back to
        the global data dir when no user context is active (cli / legacy mode).
        instances are cached in `cache`, keyed by username (None = global).
        initialize the cache as {} in on_ready() and pass it on every call.

        on a user's first access, their file is seeded from the legacy global
        file (data/{name}.{ext}) if one exists, so single-user data keeps
        working after a multi-user split. afterwards the files diverge.
        """
        if not hasattr(self, "_user_storage_caches"):
            self._user_storage_caches = []
        if cache not in self._user_storage_caches:
            self._user_storage_caches.append(cache)

        user = core.current_user.get()
        if user not in cache:
            token = core.current_user.set(user)
            try:
                base = core.get_data_path()
            finally:
                core.current_user.reset(token)

            if user:
                token = core.current_user.set(None)
                try:
                    global_base = core.get_data_path()
                finally:
                    core.current_user.reset(token)

                own_path = core.storage.storage_file_path(name, storage_type, base)
                legacy_path = core.storage.storage_file_path(name, storage_type, global_base)
                if not os.path.exists(own_path) and os.path.exists(legacy_path):
                    try:
                        # markdown-type storage is a directory tree (data/{name}.{ext}/)
                        if os.path.isdir(legacy_path):
                            shutil.copytree(legacy_path, own_path)
                        else:
                            shutil.copy(legacy_path, own_path)
                    except Exception as e:
                        self.log("module error", f"{self.name}: could not seed {name} from legacy global file: {core.detail_error(e)}")

            cache[user] = storage_cls(name, storage_type, path=base)

        return cache[user]

    async def _check(self):
        pass

    async def _start(self):
        """run the startup sequence for a module"""

        # run startup methods
        if hasattr(self, "on_ready"):
            try:
                await self.on_ready()
            except Exception as e:
                self.manager.log("module error", f"{self.name}: in on_ready(): {core.detail_error(e)}")

        if hasattr(self, "on_background"):
            if not core.module.is_empty_coroutine(self.on_background):
                try:
                    task = asyncio.create_task(self.on_background(), name=self.name)
                    task.add_done_callback(self.manager._remove_async_task)
                    self.manager._async_tasks.add(task)
                    self.manager.log("core", f"Started background task {self.name}")
                except Exception as e:
                    self.manager.log("module error", f"{self.name}: in on_background(): {core.detail_error(e)}")

        return True

    def result(self, data, success=True, images=None):
        """unified way of returning tool results.
        fork: images ([{"name", "url"}], url a data:image/... URL) are shown to the AI
        after the tool results, as the API only takes images in user messages"""
        result = {
            "status": "success" if success else "error",
            "content": data
        }
        if images:
            result["_images"] = list(images)
        return result

    def user_tools(self):
        """Tools that belong to the current user (core.current_user), next to the @tool
        methods every user shares (fork). Return {tool_name: entry}, entry being
        {"tool": an API tool dict, "call": an async callable taking the tool's arguments,
        "description": str, and optionally "group": a name tools_load also answers to}.
        Names must start with the module's name. It runs on every tool lookup, so keep it
        cheap and never do I/O on the network here (eg. the MCP module's connected servers,
        each user's own)."""
        return None

    async def on_system_prompt(self):
        """This method will insert its return value into the system prompt if something is returned (defaults to None)"""
        return None

    async def on_end_prompt(self):
        """This method will insert its return value into the end of the context (after the conversation history) if something is returned (defaults to None). Useful for things that change frequently, such as the time. Using the prompt at the end of conversation history means history does not have to be reprocessed if the prompt changes."""
        return None

    async def on_message_inject(self):
        """This method will inject whatever string you return here into the user's message. Very useful for adding extra data that should persist in history. For example, when injecting timestamps, instead of using the end prompt for it (which would only show the AI what time it currently is), it can now give the AI a sense of when every message was sent."""
        return None

    async def on_ready(self):
        """This method will run once the module is ready to be used. Use it instead of __init__() if you can."""
        pass

    async def on_shutdown(self):
        """This method will run once the module is shut down along with the rest of the framework, or the module is reloaded (happens when e.g. module config settings were changed by the user)"""
        pass

    async def on_chat_switch(self, old_chat_id: str, new_chat_id: str, old_messages: list, old_metadata: dict):
        """This method will run when the user leaves a conversation: switching to another chat, starting a new one, or clearing the current one (then old_chat_id == new_chat_id). old_messages is the history of the conversation that was left and old_metadata its chat metadata (eg. the active character); treat both as read-only. It does not run on startup, or when the user deletes the chat they're in. The chat switch waits for this hook, so do slow work (like calling the AI) in a background task."""
        pass

    async def on_chat_deleted(self, chat_id: str):
        """This method will run after the user deleted a chat (fork). Forget anything kept about that conversation itself here (eg. a summary of it); the chat's history is already gone. The delete waits for this hook, so do slow work in a background task."""
        pass

    async def on_before_compress(self, chat_id: str, messages: list, metadata: dict, cancel_token=None):
        """This method will run right before a chat's context is compressed (automatically or with /compress), so a module can act on what the AI is about to see only as a summary. messages is the chat's full history and metadata its chat metadata (eg. the active character); treat both as read-only. Compression waits for this hook, so stop when cancel_token (the run's, may be None) is set, and pass it to any AI request (API.send(..., cancel_token=cancel_token))."""
        pass

    async def on_scheduled_result(self, owner, result: dict):
        """This method will run when one of a user's scheduled jobs has something for them (fork):
        a result, a failure, a skipped run or a request for their OK (eg. to send it to their
        phone). owner is the job's owner (None for the global data root). result has run_id,
        job_id, title, status ("done", "error", "skipped" or "needs approval"), chat_id and
        approval_id, and never the result's text: send only what may show on a lock screen.
        Runs as a background task"""
        pass

    async def on_before_user_delete(self, username: str):
        """This method will run right before a user account and its data folder are deleted. Close any per-user files you hold open here (eg. database connections): on Windows an open file stops the folder from being deleted."""
        pass

    async def on_user_deleted(self, username: str):
        """This method will run once when a user account is deleted. Use it to drop any per-user in-memory state (e.g. per-user storage caches) for the deleted username, so a recreated account starts fresh."""
        self.evict_user_storage(username)

    def evict_user_storage(self, username: str):
        """drop any cached per-user storage instance held for `username`, so an
        account recreated with the same name gets fresh storage built from disk."""
        for cache in getattr(self, "_user_storage_caches", []):
            cache.pop(username, None)

    async def on_background(self):
        """This method will be added as a background task that will run contineously in the background. Use it for things like schedulers, cronjobs, etc!"""
        pass

    async def on_user_message(self, content: str):
        """Triggers when the user sends a message)"""
        pass

    async def on_assistant_message(self, content: str):
        """Triggers when the assistant sends a message"""
        pass

    async def on_install(self):
        """Overridable method that triggers when the auto-installer installs the dependencies for a module"""
        pass
    async def on_uninstall(self):
        """Overridable method that triggers when the auto-installer uninstalls the dependencies for a module"""
        pass

# --------------
# tool decorator (@core.module.tool)
def tool(func=None, bypass_timeout=False, approval=False, reason=""):
    """Decorator that marks a method as a tool callable by the AI.

    fork: approval=True marks a tool that changes something the user cares about (an
    event, a draft, a deleted list): a scheduled run, which nobody is watching, asks the
    user before it runs one (core.scheduler.RunPolicy). reason says what it does, for that
    request, as a verb that follows "Wants to" ("add an event to your calendar"). Normal chats never ask"""
    def decorator(func):
        func._is_tool = True
        func._bypass_timeout = bypass_timeout
        func._needs_approval = bool(approval)
        func._approval_reason = str(reason or "")
        return func

    if func is not None:
        return decorator(func)

    return decorator

# --------------
# command decorator (@core.module.command)
# Registry format: {"command_name": [(class_type, method), ...]}
_command_registry = {}

def command(name, help=None, send_to_ai=True, raw_args=False):
    """
    Decorator to register a method as a command handler.
    Accepts a string description or a dictionary for subcommand help.
    If not provided, falls back to the function's docstring (first line).
    With raw_args=True the handler receives everything after the command name as one string,
    exactly as typed (newlines and quotes intact), instead of a shell-split list of args.
    """
    def decorator(func):
        func._is_command = True
        func._is_temporary = (not send_to_ai)
        func._raw_args = raw_args
        func._command_name = name.lower().strip()

        desc = help

        # Fallback to docstring if no help provided
        if desc is None:
            doc = func.__doc__
            if doc:
                # Grab the first line of the docstring for the help text
                desc = doc.strip().split('\n')[0]

        func._command_description = desc or ""
        return func
    return decorator

def register_command_handler(command_name, cls, method):
    if command_name not in _command_registry:
        _command_registry[command_name] = []
    _command_registry[command_name].append((cls, method))

def command_is_temporary(command_name):
    """Check if a command is marked as temporary."""
    if command_name not in _command_registry:
        return False
    for registered_cls, method in _command_registry[command_name]:
        if getattr(method, '_is_temporary', False):
            return True
    return False

def get_command_description(command_name):
    """Get the description for a command."""
    if command_name not in _command_registry:
        return None
    for registered_cls, method in _command_registry[command_name]:
        return getattr(method, '_command_description', '')
    return None

def is_empty_coroutine(func):
    """
    Checks if a coroutine function body is effectively empty
    (only contains 'pass', '...', or docstrings).
    """
    try:
        # Get the source code lines of the function
        source_lines, _ = inspect.getsourcelines(func)
        source = "".join(source_lines)

        # Remove the function definition line (def ...)
        # This regex is simple; it looks for the first 'def ...' and strips it
        body = re.sub(r"^\s*(async\s+)?def\s+\w+\(.*?\):\s*", "", source, count=1)

        # Remove docstrings (simple heuristic)
        body = re.sub(r'""".*?"""', '', body, flags=re.DOTALL)
        body = re.sub(r"'''.*?'''", '', body, flags=re.DOTALL)

        # Remove comments and whitespace
        body = re.sub(r'#.*', '', body)
        body = body.strip()

        # If what remains is just 'pass' or '...' or empty string, it's empty.
        return not body or body in ('pass', '...')

    except (TypeError, OSError):
        # Fallback if source cannot be retrieved (e.g., built-in or dynamic)
        # We assume it's not empty to be safe.
        return False
