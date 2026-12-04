# Core: The Module System (`core.Module`)

OpenLumara is built on a highly extensible plugin architecture. The `Module` class is the base for all additional functionality, allowing developers to easily inject new capabilities into the AI agent.

## Module Architecture

Every module is a Python class that inherits from `core.Module`. Modules are loaded dynamically by the `Manager` and can interact with the rest of the system through the `Manager` and the active `Channel`.

## Module Class Attributes

| Attribute | Type | Description |
| :--- | :--- | :--- |
| `settings` | `dict` | Default settings that can be changed by the user. |
| `unsafe` | `bool` | If `True`, marks the module as risky to enable in supported settings UIs. |
| `dependencies` | `list` | List of Python dependencies that need to be installed for the module to work. |

## Module Instance Attributes

| Attribute | Type | Description |
| :--- | :--- | :--- |
| `manager` | `Manager` | Reference to the OpenLumara manager instance. |
| `channel` | `Channel` | The active channel (set by the channel base class via `_set_as_active_channel()`). |
| `name` | `str` | Shorthand alias for the module's snake_case name (from `core.modules.get_name()`). |
| `disabled_tools` | `list` | List of tool names to disable. Alter this in `__init__()` to selectively disable tools. |
| `config` | `ModuleConfig` | Configuration wrapper for accessing/setting module settings. |

## Module Configuration (`ModuleConfig`)

Each module can define its own `settings` dictionary. These settings are:
1.  Defined in the module class as a `settings` dict.
2.  Persisted in the `config.yml` file under `modules/settings/<module_name>` (or `user_modules/settings/<module_name>` for user modules).
3.  Accessible via `self.config.get("key")` or `self.config.get("nested", "key")` for nested keys.

The `ModuleConfig` class provides two main methods:
- **`get(*keys, default=None)`**: Retrieves a config value by key(s). Supports nested traversal. Returns `default` if the key doesn't exist.
- **`set(key, value)`**: Sets a config value. Returns `None` if the key doesn't exist in the config.

## Key Capabilities

### 1. Prompt Injection
Modules can influence the AI's behavior by injecting text into the context window at specific points:
- **`on_system_prompt()`**: Adds content to the very beginning of the system prompt. This is ideal for defining identity, rules, or framework awareness.
- **`on_end_prompt()`**: Adds content to the end of the conversation history (just before the next user message). This is perfect for dynamic information like the current time or date, as it doesn't require reprocessing the entire history.
- **`on_message_inject()`**: Injects content directly into the user's message. Useful for adding data that should persist in history, such as timestamps, giving the AI a sense of when every message was sent.

### 2. Tool Provisioning
Modules can expose Python functions as "tools" that the AI can call.
- A method becomes a tool when it is decorated with `@core.module.tool`. Undecorated methods are never tools, so helpers can be public.
- `@core.module.tool(bypass_timeout=True)` exempts a tool from the `core.tool_timeout` limit (for long-running jobs).
- The `Manager` uses inspection to automatically generate the JSON schema required for OpenAI-compatible function calling.
- Docstrings are used to provide instructions to the AI about what the tool does and what its arguments are.
- Use `self.result(data, success=True)` to return a unified response format: `{"status": "success"|"error", "content": data}`.

### 3. Event Hooks
Modules can react to events happening within the system:
- **`on_ready()`**: Triggered once when the module is successfully loaded. Use this instead of `__init__()` for async initialization.
- **`on_shutdown()`**: Triggered when the module is shut down or reloaded (e.g., when config settings are changed).
- **`on_background()`**: Runs a continuous background task (e.g., a scheduler or monitor). The framework checks if the method is an empty coroutine (only `pass`, `...`, or docstrings) — if so, it won't be started as a background task.
- **`on_user_message(content)`**: Triggered whenever the user sends a message.
- **`on_assistant_message(content)`**: Triggered whenever the AI sends a response.
- **`on_install()`**: Triggered when the auto-installer installs the module's dependencies.
- **`on_uninstall()`**: Triggered when the auto-installer uninstalls the module's dependencies.

### 4. Logging
- **`log(category, message)`**: Alias for `self.manager.log(category, message)`.

### 5. Command System
Modules can register custom commands that bypass the AI entirely.
- Using the `@core.module.command(name="my_cmd", help="...", send_to_ai=False)` decorator, a module can define a command.
- Commands are triggered by the user via the configured command prefix (e.g., `/my_cmd`).
- **`name`**: The command name (auto-converted to lowercase).
- **`help`**: A string description or dict for subcommand help. Falls back to the first line of the function's docstring if not provided.
- **`send_to_ai`**: If `False` (default), the command is marked as "temporary" and won't be sent to the AI. If `True`, the command is persistent.
- **`raw_args`**: If `True`, the handler receives everything after the command name as one string, exactly as typed (newlines and quotes intact), instead of a shell-split list. Use it for commands that take free text, like `/identity set`.
- Command handlers are automatically discovered via `__init_subclass__()` and registered in `_command_registry`.

Helper functions:
- **`command_is_temporary(command_name)`**: Checks if a command is marked as temporary.
- **`get_command_description(command_name)`**: Gets the help description for a command.
- **`is_empty_coroutine(func)`**: Checks if a coroutine function body is effectively empty (only `pass`, `...`, or docstrings).

## Implementation Example

```python
import core

# a module is a folder with a module.py entry file: modules/example_module/module.py
# the folder name is the module's name (example_module); the class name doesn't matter.
# no __init__.py in the folder: other files next to module.py can be imported relatively.
class ExampleModule(core.module.Module):
    """
    A sample module demonstrating core features.
    This module docstring shows up as the module description all over the framework!
    """

    # -------------------------
    #   CONFIGURATION
    # -------------------------

    # settings defined here will show up in all channels that support it (such as the webUI)
    # for the user to change as they see fit
    settings = {
        "example_setting": {
            "description": "This is an example setting. Settings default to type boolean when a type is not specified.",
            "default": False
        },
        "example_select": {
            "type": "select",
            "description": "This is an example setting of type `select`. It allows the user to choose from a list of options.",
            "default": "standard",
            "options": {
                "standard": "Just your run-of-the-mill system prompt",
                "uwu": "Makes your AI say uwu all the time!",
                "nag": "Makes your AI nag you a lot"
            }
        },
        "allow_ping": {
            "description": "Whether to allow the AI to use the ping tool",
            "default": True
        }
    }

    # list of dependencies that the module needs in order to work.
    # this is an example, leave empty if no dependencies are needed
    dependencies = ["pytest"]

    # -------------------------
    #   EVENT HANDLERS
    # -------------------------

    # any function starting with `on_` is an event handler and is called by the framework at various points. they do not get added to the AI's available tools.

    async def on_ready(self):
        """
        ALWAYS use this instead of the class constructor (__init__) as it runs at the right time during the framework's startup sequence.
        Initialize instance variables here.
        """
        pass

    async def on_shutdown(self):
        """Runs when the framework shuts down or restarts, or the module is reloaded. Use to clean up anything the module may have set up"""
        pass

    async def on_background(self):
        """If this is present, the framework will auto-start this function as an asyncio task to run in the background. Use for contineous background monitoring, background tasks, scheduled reminders, event loops, etc"""
        pass

    async def on_system_prompt(self):
        """Return a string here to inject it into the system prompt. The system prompt lives at the top of the context window, so use it ONLY for information that will not change frequently."""
        return None

    async def on_end_prompt(self):
        """Return a string here to append it to the end of the context window (after the conversation history). Useful for things that change frequently, such as displaying what channel the user is currently in."""
        return None

    async def on_user_message(self, content: str):
        """Runs on every message the user sends. Can be used to do whatever you want with the content of a user's sent message."""
        pass

    async def on_assistant_message(self, content: str):
        """Runs on every message received from the AI assistant. Can be used to do whatever you want with the content of a message received from the AI."""
        pass

    async def on_message_inject(self):
        """Will inject whatever string you return here into the user's message. Very useful for adding extra data that should persist in history. For example, when injecting timestamps, instead of using the end prompt for it (which would only show the AI what time it currently is), it can now give the AI a sense of when every message was sent."""
        pass

    async def on_install(self):
        """This runs after the module's dependencies are installed by the framework's auto-installer. Use it for post-installation hooks"""
        pass

    async def on_uninstall(self):
        """This runs after the module's dependencies are uninstalled by the framework's auto-installer. Use it for post-uninstallation hooks."""
        pass

    # -------------------------
    #   AI TOOLS
    # -------------------------

    # tools are class methods marked with @core.module.tool. the framework will read the definition
    # and translate the name, arguments and docstring to a tool usable by the AI
    # methods without the decorator are never tools
    @core.module.tool
    async def ping(self, latency: int):
        """
        Simulates a ping to the user.

        Args:
            latency: The latency to set for the simulated ping
        """
        # always return results using self.result, which standardizes the json output emitted by toolcalls
        return self.result(f"Pong! latency: {latency}", success=True)

    @core.module.tool
    async def demonstration(self):
        # this tool definition is a guide for you, the AI (or human) reading this template, to know what you can do with the framework API
        # do not copy this section verbatim - use only what you need for your module

        # use this to get the value of a setting (as defined in the `settings` class property)
        my_value = self.config.get("example_setting")

        # use this in order to make calls to the AI model
        ai_response = await self.channel.send({"role": "user", "content": "This message will be sent to the AI. THe response of it will be the AI's response as a string")

        # use this to push a message out to the user
        # this message will appear without the user having to send a message first
        # it is handled by the active channel's on_push() method
        await self.channel.push(ai_response)

        # use this for persistent data
        # StorageDict is a python dict that automatically stores its data on-disk when you call .save() on it
        # valid types are: json, yaml, msgpack, text, and markdown
        # there is also StorageList, which is the python list equivalent of StorageDict
        persistent_data = core.storage.StorageDict("name_of_file", type="json")
        persistent_data["example"] = {
            "description": "this is an example entry"
        }
        persistent_data.save()

        # use this to log messages to the console
        # first param is the message category, second param is the message itself
        # self.name refers to the module's snake_case name
        self.channel.log(self.name, "whatever message you want")

    async def _private_method(self):
        # private methods are not added as tools, and are invisible to the AI. use for helper methods and the like.
        pass

    # -------------------------
    #   USER-FACING COMMANDS
    # -------------------------

    # commands are usable by the user only,
    # this one for example gives the user a `/ping` command,
    # with an optional "cookie" argument
    @core.module.command("ping", help={
        "": "Checks if the module is responsive",
        "cookie": "gives you a cookie"
    })
    async def ping_command(self, args: list):
        if not args:
            return "Pong!"
        elif len(args) >= 1 and args[0] == "cookie":
            return "heres a cookie! :3"

`````

## Module Lifecycle

1. **Loading**: `core.modules.load()` discovers and imports the module, finding classes that inherit from `core.Module`.
2. **Instantiation**: The `Module.__init__()` method sets up `manager`, `channel`, `name`, `disabled_tools`, and `config`.
3. **Command Registration**: `Module.__init_subclass__()` scans for `@command`-decorated methods and registers them.
4. **Startup**: `Manager` calls `_check()` (if defined), then `_start()` which invokes `on_ready()` and optionally `on_background()`.
5. **Runtime**: Event hooks (`on_user_message`, `on_assistant_message`, etc.) fire as events occur.
6. **Shutdown/Reload**: `on_shutdown()` is called to clean up.

---

# Core: Module Loading (`core.modules`)

The `core.modules` file provides the engine for OpenLumara's extensibility. It is responsible for dynamically discovering, importing, and identifying modules and channels.

## Dynamic Discovery

OpenLumara uses filesystem scanning to find modules. Every module is a folder with an entry file: `modules/<name>/module.py` (also `user_modules/`), and every channel is `channels/<name>/channel.py` (also `user_channels/`). Drop a new folder in and the system picks it up on the next restart. Single `.py` files are not loaded, and the folders must not contain an `__init__.py`.

`import modules.<name>` works from anywhere: a meta path finder (`_EntryFileFinder`) resolves it to the folder's entry file, and other files in the folder can be imported relatively.

The `load()` function performs the following steps:
1.  **Folder Scanning**: `discover_module_names()` lists the folders that have an entry file, and `import_entry()` imports each one as a package.
2.  **Dependency Check**: Before importing, parses the module file with `ast` to extract the `dependencies` list and checks if they're installed. Skips modules with missing deps (logs a warning unless `loading_config=True`).
3.  **Conditional Import**: Only imports modules that are present in the `filter` list.
4.  **Reload Support**: If `reload=True`, forces a reload via `importlib.reload()`.
5.  **Class Inspection**: Scans for classes inheriting from `base_class` that are defined in the folder itself (a class imported from another module, such as `modules.http.Http`, isn't picked up twice).
6.  **Filtering**: Returns only valid, relevant classes. Skips the base class itself.
7.  **Error Handling**: Catches all exceptions. Failed modules are added to `reported_broken` to avoid repeated logging.

## Dependency Auto-Installer

OpenLumara automatically manages Python dependencies:

| Function | Description |
| :--- | :--- |
| `install_module_deps(package, module_name, manager)` | Checks if dependencies are installed. If not, runs `pip install --quiet`. |
| `uninstall_module_deps(package, module_name, manager, exclude)` | Uninstalls dependencies only if not required by enabled modules. Calls `on_uninstall()` hook before uninstalling. |

Dependencies are extracted using AST parsing (no import needed), looking for a `dependencies = [...]` class attribute.

## Naming Convention

A module's name is its folder name: `modules/life_organizer/module.py` is `life_organizer`, whatever its class is called. Config keys and CLI argument groups use that name.

## Key Functions

| Function | Description |
| :--- | :--- |
| `load(package, base_class=None, filter=None, reload=False, loading_config=False)` | Discovers and imports classes from a package. |
| `get_name(obj)` | The module or channel name of a class or instance: the folder it is defined in. |
| `discover_module_names(package)` | The module or channel folders in a package, without importing them. |
| `import_entry(package, module_name, reload=False)` | Imports a module or channel folder through its entry file. |

## Logging

During early initialization, log messages are buffered in `core.modules.log_buffer` as tuples of `(category, message)`. Once the manager is available, `Manager._drain_log_buffers()` processes them.

## Module Globals

| Variable | Description |
| :--- | :--- |
| `nonagentic` | Tuple of modules whose prompts are injected even when tools are off: `("characters", "writing_style", "time")`. |
| `reported_missing` | List of module names skipped due to missing dependencies. |
| `reported_broken` | List of module names that failed to load. |
| `log_buffer` | List of `(category, message)` tuples buffered during initialization. |

