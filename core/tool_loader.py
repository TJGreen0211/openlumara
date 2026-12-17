import core
import inspect
import json
import json_repair
import types
import typing
import regex as re

# upstream b50f25d7: tools_load returns tool schemas instead of adding the tools, and
# tools_call runs them, so the tools list sent to the API never changes mid-chat (a
# change makes a prompt-caching server process the whole context again)
BRIDGE_TOOL = "tools_call"
META_TOOL_NAMES = {"tools_load", BRIDGE_TOOL}

_TYPE_MAP = {str: "string", int: "integer", bool: "boolean", list: "array", dict: "object"}
_ARG_SECTION = "Args:"
_END_SECTIONS = ("Returns:", "Raises:", "Note:", "Example:")
_ALL_SECTIONS = (_ARG_SECTION,) + _END_SECTIONS
_PARAM_RE = re.compile(r"(\w+)(?:\s*\([^)]*\))?\s*:\s*(.+)")


def _lenient_object(value):
    """a JSON object from a dict or a (possibly partial, streaming) JSON string, else {}"""
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except ValueError:
        try:
            parsed = json_repair.loads(value)
        except Exception:
            return {}
    return parsed if isinstance(parsed, dict) else {}


def bridged_call(name, arguments):
    """for a complete tools_call call: (the tool it runs, or None when it names none; its
    arguments as a dict). (None, None) for any other call. the name is read the way
    tools_call reads it, so what this says ran is what ran (the memory module's
    outside-content check relies on that)"""
    if name != BRIDGE_TOOL:
        return None, None
    wrapper = _lenient_object(arguments)
    inner_name = wrapper.get("name")
    inner_name = inner_name.strip() if isinstance(inner_name, str) and inner_name.strip() else None
    inner = wrapper.get("params", wrapper.get("arguments"))
    return inner_name, _lenient_object(inner) if inner is not None else {}


def tools_hint(module_name):
    """the system-prompt line telling the AI how to reach a module's tools, or "" when
    they are in its tools list already (dynamic loading off, or a preloaded module)"""
    if not core.config.get("model", "dynamic_tool_loading", default=True):
        return ""
    if module_name in (core.config.get("model", "preloaded_modules", default=[]) or []):
        return ""
    return f'Get the {module_name} tools\' schemas with tools_load("{module_name}"), then run them with {BRIDGE_TOOL}.'


_INVALID = object()

# fork: what tools_call answers for a call that waits for the user's OK in a scheduled run
# (decide_call() said "ask"). ToolCalls.process() parks the run on it; nothing ran
APPROVAL_REQUEST = "_approval_request"


def approval_request(response):
    """the {"tool", "module", "args", "reason"} of a tools_call answer that asks for the
    user's OK, else None"""
    if isinstance(response, dict) and isinstance(response.get(APPROVAL_REQUEST), dict):
        return response[APPROVAL_REQUEST]
    return None


def _decode_params(text):
    """tools_call's params string -> its value, or _INVALID. fork: exact JSON first,
    repaired only when it isn't (json_repair guesses), and an object the model encoded
    twice is decoded again. upstream always repaired"""
    if not text.strip():
        return {}
    try:
        value = json.loads(text, strict=False)
    except ValueError:
        try:
            return json_repair.loads(text)
        except Exception:
            return _INVALID
    if isinstance(value, str) and value.strip().startswith("{"):
        try:
            return json.loads(value, strict=False)
        except ValueError:
            return value
    return value


def called_tool_name(call):
    """the tool an API tool call runs: the wrapped one for tools_call"""
    function = (call or {}).get("function") or {}
    name = str(function.get("name") or "")
    inner_name, _ = bridged_call(name, function.get("arguments"))
    return inner_name or name


# a finished name: its closing quote has arrived, so "docs_sa" never shows as a tool
# (upstream turns.py _bridge_from_args). escaped quotes inside the params string never match
_STREAMED_NAME_RE = re.compile(r'"name"\s*:\s*"([^"\\]+)"')
# the params string value so far: escaped characters, then anything but a quote or backslash
_STREAMED_PARAMS_RE = re.compile(r'"(?:params|arguments)"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)')
_STREAMED_OBJECT_RE = re.compile(r'"(?:params|arguments)"\s*:\s*(\{.*)', re.S)


def _json_text(value):
    """a tool's arguments as JSON text, repaired only when the model's text isn't JSON"""
    if value is None:
        return "{}"
    if isinstance(value, str):
        try:
            json.loads(value)
            return value
        except ValueError:
            pass
        try:  # raw newlines in strings: valid for us, not for the browser's JSON.parse
            return json.dumps(json.loads(value, strict=False), ensure_ascii=False)
        except ValueError:
            return json.dumps(_lenient_object(value), ensure_ascii=False)
    return json.dumps(value, ensure_ascii=False)


def _streamed_bridge(arguments):
    """(tool name, its arguments text so far) of a tools_call call whose arguments are
    still streaming in, or (None, None) before the name is complete.

    fork: no json_repair, because this runs for every streamed token: repairing a long
    file write on each one took ~80 ms a token at 37 KB and held up the event loop. the
    arguments text stays invalid JSON until it is complete, as a direct call's does, so
    the WebUI's checks that wait for complete arguments (artifact.js _parseCall) never
    see a half-streamed path. upstream re-serializes a repaired guess"""
    match = _STREAMED_NAME_RE.search(arguments)
    if not match:
        return None, None
    params = _STREAMED_PARAMS_RE.search(arguments)
    if params:
        body = params.group(1)
        # the cut may fall inside an escape ("\u00" of "é"): drop it until it decodes
        for cut in range(0, min(6, len(body)) + 1):
            try:
                return match.group(1).strip(), json.loads('"' + body[:len(body) - cut] + '"', strict=False)
            except ValueError:
                continue
        return match.group(1).strip(), ""
    obj = _STREAMED_OBJECT_RE.search(arguments)
    return match.group(1).strip(), obj.group(1) if obj else ""


def display_tool_call(call):
    """a copy of an API tool call that shows a tools_call call as the tool it runs, for
    channels (WebUI tool views, logs). the stored history keeps the call as it was made.
    the arguments may still be streaming in"""
    function = (call or {}).get("function") or {}
    if function.get("name") != BRIDGE_TOOL:
        return call
    raw = function.get("arguments")
    wrapper = raw if isinstance(raw, dict) else None
    if isinstance(raw, str):
        try:
            wrapper = json.loads(raw, strict=False)
        except ValueError:
            wrapper = None
    if isinstance(wrapper, dict):
        inner_name = wrapper.get("name")
        inner_name = inner_name.strip() if isinstance(inner_name, str) else ""
        inner_text = _json_text(wrapper.get("params", wrapper.get("arguments")))
    elif isinstance(raw, str):
        inner_name, inner_text = _streamed_bridge(raw)
    else:
        inner_name = None
    if not inner_name:
        return call
    shown = dict(call)
    shown["function"] = {**function, "name": inner_name, "arguments": inner_text}
    shown["_metadata"] = {**(call.get("_metadata") or {}), "bridge": True}
    return shown


def _schema_for_annotation(annotation):
    """JSON schema for a tool parameter annotation.

    Arrays and objects need explicit `items` / `additionalProperties`: tools are sent with
    strict=True, and strict structured-output backends (e.g. vLLM/xgrammar) treat a missing
    `items` as "no items allowed", so the model can only ever produce [] or {}.
    """
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)

    # Optional[X] / X | None -> X
    if origin in (typing.Union, types.UnionType):
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _schema_for_annotation(non_none[0])
        return {"type": "string"}

    if annotation is list or origin is list:
        item = _schema_for_annotation(args[0]) if args else {"type": "string"}
        return {"type": "array", "items": item}
    if annotation is dict or origin is dict:
        return {"type": "object", "additionalProperties": True}

    return {"type": _TYPE_MAP.get(annotation, "string")}


class ToolLoader:
    """Manages dynamic tool loading: catalog, active set, and the tools_load meta tool."""

    def __init__(self, channel):
        self.channel = channel
        self.catalog = {}  # name -> {"tool": dict, "module": str, "method": str, "description": str}
        self._active_tools = []  # view-state tool dicts sent to the API
        self._active_names = []  # view-state active tool names
        self._meta_def = None  # tools_load meta tool dict (part of the baseline)
        self._bridge_def = None  # tools_call bridge def (part of the baseline)

    @property
    def active_tools(self):
        execution = core.context.get_execution(channel=self.channel)
        return execution.active_tools if execution is not None else self._active_tools

    @active_tools.setter
    def active_tools(self, value):
        execution = core.context.get_execution(channel=self.channel)
        if execution is not None:
            execution.active_tools = value
        else:
            self._active_tools = value

    @property
    def active_names(self):
        execution = core.context.get_execution(channel=self.channel)
        return execution.active_names if execution is not None else self._active_names

    @active_names.setter
    def active_names(self, value):
        execution = core.context.get_execution(channel=self.channel)
        if execution is not None:
            execution.active_names = value
        else:
            self._active_names = value

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def parse_tool_docstring(self, docstring):
        """Parse a Google-style docstring into (param_descriptions, clean_description)."""
        if not docstring:
            return {}, ""

        lines = docstring.split("\n")

        # clean description: drop section headers and their indented bodies
        clean_lines = []
        skip = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(_ALL_SECTIONS):
                skip = True
            elif skip and (not stripped or not line[:1].isspace()):
                skip = False
                if stripped:
                    clean_lines.append(line)
            elif not skip:
                clean_lines.append(line)

        # param descriptions from the Args: section
        descriptions = {}
        in_args = False
        current_param = None
        current_desc = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith(_ARG_SECTION):
                in_args = True
            elif in_args and stripped in _END_SECTIONS:
                break
            elif in_args and stripped:
                match = _PARAM_RE.match(stripped)
                if match:
                    if current_param and current_desc:
                        descriptions[current_param] = " ".join(current_desc)
                    current_param = match.group(1)
                    current_desc = [match.group(2)]
                elif current_param:
                    current_desc.append(stripped)
        if current_param and current_desc:
            descriptions[current_param] = " ".join(current_desc)

        return descriptions, "\n".join(clean_lines).strip()

    def _tool_dict_from_func(self, func, tool_name):
        """Build an API tool dict from a callable."""
        param_descriptions, docstring = self.parse_tool_docstring(func.__doc__)

        properties = {}
        required = []
        for name, param in inspect.signature(func).parameters.items():
            prop = _schema_for_annotation(param.annotation)
            desc = param_descriptions.get(name)
            if desc:
                prop["description"] = desc
            properties[name] = prop
            if param.default == inspect.Parameter.empty:
                required.append(name)

        tool = {
            "type": "function",
            "function": {
                "name": tool_name,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
                "strict": True,
            },
        }
        if docstring:
            tool["function"]["description"] = docstring
        return tool

    def user_entries(self):
        """fork: the current user's own tools (Module.user_tools(), eg. the MCP servers
        they connected), as {name: catalog entry with "call"}. they never go in the
        catalog, which every user shares. a name the catalog has wins"""
        entries = {}
        for module_name, module in self.channel.manager.modules.items():
            hook = getattr(module, "user_tools", None)
            if hook is None:
                continue
            try:
                tools = hook() or {}
            except Exception as e:
                self.channel.log("module error", f"{module_name}: in user_tools(): {core.detail_error(e)}")
                continue
            prefix = f"{module_name}_"
            for name, entry in tools.items():
                if name in self.catalog or name in META_TOOL_NAMES or not name.startswith(prefix):
                    continue
                entries[name] = {**entry, "module": module_name, "method": name[len(prefix):]}
        return entries

    def entry(self, name):
        """the catalog entry for a tool, or the current user's own tool of that name, or None"""
        entry = self.catalog.get(name)
        if entry is None and name:
            entry = self.user_entries().get(name)
        return entry

    def entry_callable(self, entry):
        """what runs a tool entry: a user tool's "call", else the module's method"""
        module = self.channel.manager.modules.get(entry["module"])
        if module is None:
            return None
        return entry.get("call") or getattr(module, entry["method"], None)

    def _loadable_entry(self, name):
        """Return the catalog entry for a tool if loadable, else None.

        Loadable means: in the catalog (or the current user's own tools), its module is
        enabled, and the tool itself is not disabled.
        """
        entry = self.entry(name)
        if entry is None:
            return None
        module = self.channel.manager.modules.get(entry["module"])
        if module is None or entry["method"] in module.disabled_tools:
            return None
        if self.module_blocked(entry["module"]):
            return None
        return entry

    def module_blocked(self, module_name):
        """whether the current run may not use this module (ExecutionContext.blocked_modules)"""
        execution = core.context.get_execution(channel=self.channel)
        blocked = getattr(execution, "blocked_modules", None) if execution is not None else None
        return bool(blocked) and str(module_name).lower() in blocked

    def _preloaded_modules(self):
        """Module names whose tools are preloaded at startup (model.preloaded_modules)."""
        modules = core.config.get("model", "preloaded_modules", default=[])
        return {str(m).lower() for m in modules} if isinstance(modules, list) else set()

    def _default_tools(self):
        """Cataloged tools belonging to the preloaded modules, as {name: entry}."""
        preloaded = self._preloaded_modules()
        return {
            name: entry for name, entry in {**self.user_entries(), **self.catalog}.items()
            if entry["module"] in preloaded
        }

    # ------------------------------------------------------------------
    # Catalog management
    # ------------------------------------------------------------------

    def register_module(self, module):
        """Catalog all @core.module.tool decorated methods of a module."""
        registered = []
        for func_name in type(module).__dict__:
            if isinstance(type(module).__dict__[func_name], property):
                continue  # fork: reading one runs its getter (per-user stores) with no user set
            func_obj = getattr(module, func_name, None)

            if not callable(func_obj) or not getattr(func_obj, "_is_tool", False):
                continue
            if getattr(func_obj, "_is_command", False):
                continue  # a command is never a tool, even if double-decorated
            if func_name in module.disabled_tools:
                # don't register disabled tools
                continue

            tool_name = f"{module.name}_{func_name}"
            tool_dict = self._tool_dict_from_func(func_obj, tool_name)
            self.catalog[tool_name] = {
                "tool": tool_dict,
                "module": module.name,
                "method": func_name,
                "description": tool_dict["function"].get("description", ""),
                # fork: @core.module.tool(approval=True, reason=...): a scheduled run asks first
                "approval": bool(getattr(func_obj, "_needs_approval", False)),
                "reason": str(getattr(func_obj, "_approval_reason", "") or ""),
            }
            registered.append(func_name)
        self._warn_missed_tools(module, registered)

    def _warn_missed_tools(self, module, registered):
        """
        a module that registers zero tools while still
        holding public callables most likely predates @core.module.tool and
        was never migrated
        """
        if registered:
            return

        candidates = []
        for name in type(module).__dict__:
            if name.startswith(("_", "on_")) or name == "result":
                continue
            if name in module.disabled_tools:
                continue
            if isinstance(type(module).__dict__[name], property):
                continue  # fork: see register_module

            func_obj = getattr(module, name, None)
            if callable(func_obj) and not getattr(func_obj, "_is_command", False):
                candidates.append(name)

        if candidates:
            shown = ", ".join(sorted(candidates)[:8])
            if len(candidates) > 8:
                shown += ", ..."
            self.channel.log(
                "warning",
                f"{module.name}: registered 0 tools but has public callables "
                f"({shown}). Please add @core.module.tool decorators to your tools."
            )

    def unregister_module(self, module):
        """Remove all catalog entries and active tools for a module."""
        prefix = f"{module.name}_"
        removed = [k for k in self.catalog if k.startswith(prefix)]
        for k in removed:
            del self.catalog[k]

        self.active_tools = [
            t for t in self.active_tools
            if not t["function"]["name"].startswith(prefix)
        ]
        self.active_names = [n for n in self.active_names if not n.startswith(prefix)]

        if removed:
            self.channel.log("core", f"unloaded {len(removed)} tools from '{module.name}'")

    # ------------------------------------------------------------------
    # Meta tools
    # ------------------------------------------------------------------

    @property
    def meta_tool_names(self):
        return META_TOOL_NAMES

    def _enabled_module_names(self):
        """Names of all currently enabled (loaded) modules that have tools"""
        modules_with_tools = {entry["module"] for entry in self.catalog.values()}
        return sorted(
            name for name in self.channel.manager.modules
            if name in modules_with_tools
        )

    def _build_meta_def(self):
        """Build the tools_load meta tool definition."""
        modules = ", ".join(self._enabled_module_names()) or "(none currently enabled)"
        return {
            "type": "function",
            "function": {
                "name": "tools_load",
                "description": (
                    "Returns full schemas of all tools in the modules you request"
                    ", as array. Tools are NOT added to your tool list: call "
                    "them with tools_call using returned schemas. "
                    f"Currently enabled modules: {modules}"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "module_names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Names of the modules whose tool schemas to return",
                        }
                    },
                    "required": ["module_names"],
                    "additionalProperties": False,
                },
                "strict": True,
            },
        }

    # ------------------------------------------------------------------
    # Tool bridge (cache-stable dynamic invocation)
    # ------------------------------------------------------------------

    def _build_bridge_def(self):
        """Build the tools_call bridge tool definition."""
        return {
            "type": "function",
            "function": {
                "name": BRIDGE_TOOL,
                "description": (
                    "Calls tool directly by name. If do not know tool's "
                    "params, call tools_load with module name first to get "
                    "schemas. When writing the call, ALWAYS emit the 'name' key "
                    "FIRST, then 'params'. Arguments are validated against tool's schema before it "
                    "runs; invalid calls are rejected with valid parameter "
                    "list."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "Exact tool name to call. Always output this key first",
                        },
                        "params": {
                            "type": "string",
                            "description": (
                                "JSON-encoded arguments object for the tool, matching "
                                "its schema. Output AFTER name. Example: "
                                "{\"path\": \"foo.py\", \"content\": \"...\"}"
                            ),
                        },
                    },
                    "required": ["name", "params"],
                    "additionalProperties": False,
                },
                "strict": True,
            },
        }

    def register_meta_tools(self):
        """Build the meta tool + bridge defs when dynamic loading is enabled."""
        if not core.config.get("model", "dynamic_tool_loading", default=True):
            return
        if self._meta_def:
            return

        self._meta_def = self._build_meta_def()
        self._bridge_def = self._build_bridge_def()
        self.reset_for_new_chat()

    def refresh_meta_tool_descriptions(self):
        """Rebuild the dynamic tools_load description with the current module list.

        only on module-lifecycle events (startup, a module toggled): the tools list
        never changes mid-chat, since tools_load returns schemas and everything
        runs through tools_call (upstream b50f25d7)"""
        if not self._meta_def:
            return
        self._meta_def = self._build_meta_def()
        for i, tool in enumerate(self.active_tools):
            if tool["function"]["name"] == "tools_load":
                self.active_tools[i] = self._meta_def
                break

    def get_meta_callable(self, tool_name):
        """Return the bound method for a meta tool name."""
        if tool_name == "tools_load":
            return self.tools_load
        if tool_name == BRIDGE_TOOL:
            return self.tools_call
        return None

    # ------------------------------------------------------------------
    # Active set management
    # ------------------------------------------------------------------

    def _baseline_tools(self):
        """(tools, names) for the baseline: the meta tools + loadable default-module tools.

        fork: built per run (reset_for_new_chat), so a scheduled run leaves out the
        tools of its blocked modules"""
        tools, names = [], []
        if self._meta_def:
            tools += [self._meta_def, self._bridge_def]
            names += ["tools_load", BRIDGE_TOOL]
        for name, entry in self._default_tools().items():
            if name in names or self._loadable_entry(name) is None:
                continue
            tools.append(entry["tool"])
            names.append(name)
        return tools, names

    def load_default_tools(self):
        """Preload all tools of the preloaded modules"""
        if not core.config.get("model", "dynamic_tool_loading", default=True):
            return
        if not self._meta_def:
            return

        for name, entry in self._default_tools().items():
            if name in self.active_names or self._loadable_entry(name) is None:
                continue
            self.active_tools.append(entry["tool"])
            self.active_names.append(name)

    def reset_for_new_chat(self):
        """Reset active tools to the baseline (meta tools + default tools)."""
        if core.config.get("model", "dynamic_tool_loading", default=True):
            self.active_tools, self.active_names = self._baseline_tools()
        else:
            self.active_tools = []
            self.active_names = []
            self.load_all_tools()

    def load_all_tools(self):
        """Load every loadable tool from the catalog into the active set."""
        for name in list(self.catalog) + list(self.user_entries()):
            entry = self._loadable_entry(name)
            if entry is None or name in self.active_names:
                continue
            self.active_tools.append(entry["tool"])
            self.active_names.append(name)

    # ------------------------------------------------------------------
    # Meta tool implementation
    # ------------------------------------------------------------------

    def _blocked_message(self, module_name):
        return (
            f"The {module_name} module is turned off for scheduled runs, because nobody is "
            "watching them. Do what you can without it, and tell the user what you couldn't do."
        )

    async def tools_load(self, module_names: list = None, module_name: str = None):
        """Returns the full parameter schemas of all tools in the given modules.

        The tools are not added to your tool list; call them with tools_call
        using the returned schemas.

        Args:
        module_names (list): Names of the modules whose tool schemas to return
        """
        # fork: older chats show tools_load(module_name=...), and a model copies its calls
        if module_names is None:
            module_names = module_name
        if isinstance(module_names, str):
            module_names = [module_names]
        if not isinstance(module_names, list):
            return {"status": "error", "content": "module_names must be a list of module names"}

        tools = []
        unknown = []
        disabled = []
        blocked = []
        user = self.user_entries()
        for module_name in module_names:
            name = str(module_name).lower().strip()
            module = self.channel.manager.modules.get(name)
            if module is not None:
                entries = sorted(self.catalog.items()) + sorted(user.items())
                entries = [(n, e) for n, e in entries if e["module"] == name]
            else:
                # fork: a group of the user's own tools (an MCP server: "mcp_github")
                entries = sorted((n, e) for n, e in user.items() if e.get("group") == name)
                module = self.channel.manager.modules.get(entries[0][1]["module"]) if entries else None
            if module is None:
                unknown.append(name)
                continue
            if self.module_blocked(entries[0][1]["module"] if entries else name):
                blocked.append(name)
                continue
            for tool_name, entry in entries:
                if entry["method"] in module.disabled_tools:
                    disabled.append(tool_name)
                    continue
                func = entry["tool"]["function"]
                tools.append({
                    "name": tool_name,
                    "description": func.get("description", ""),
                    "parameters": func.get("parameters", {}),
                })

        if not tools:
            if blocked:
                return {"status": "error", "content": self._blocked_message(blocked[0])}
            if unknown:
                return {
                    "status": "error",
                    "content": (
                        f"No enabled module named '{unknown[0]}'"
                        + (f" (also unknown: {', '.join(unknown[1:])})" if len(unknown) > 1 else "")
                        + f". Enabled modules: {', '.join(self._enabled_module_names())}."
                        + self._groups_note(user)
                    ),
                }
            return {
                "status": "error",
                "content": "None of those modules have loadable tools.",
            }

        result = {
            "status": "success",
            "tools": tools,
            "note": "These tools are not in your tool list; call them with tools_call(name, params) - name first.",
        }
        if unknown:
            result["not_found"] = unknown
            result["enabled_modules"] = self._enabled_module_names()
        if blocked:
            result["unavailable_in_scheduled_runs"] = blocked
        if disabled:
            result["disabled"] = disabled
        return result

    @staticmethod
    def _groups_note(user_entries):
        """' Your own tool groups: ...' for an unknown-name error, or ''"""
        groups = sorted({e["group"] for e in user_entries.values() if e.get("group")})
        return f" Your own tool groups: {', '.join(groups)}." if groups else ""

    _NAME_TO_TYPE = {"str": str, "int": int, "bool": bool, "list": list, "dict": dict}

    def _simple_annotation(self, annotation):
        """Return the raw type for simple annotations (incl. stringized ones), else None."""
        if isinstance(annotation, str):
            return self._NAME_TO_TYPE.get(annotation)
        # fork: Optional[int] / int | None coerce as int (upstream skipped them)
        if typing.get_origin(annotation) in (typing.Union, types.UnionType):
            args = [a for a in typing.get_args(annotation) if a is not type(None)]
            return self._simple_annotation(args[0]) if len(args) == 1 else None
        try:
            if annotation in _TYPE_MAP:
                return annotation
        except TypeError:  # unhashable annotation
            return None
        return None

    @staticmethod
    def _coerce_arg(value, target):
        """Leniently coerce a JSON value to a simply-annotated parameter type. Returns (value, ok)."""
        if target is int and isinstance(value, bool):
            return value, False
        if isinstance(value, target):
            return value, True
        if target is int:
            if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
                return int(value.strip()), True
            if isinstance(value, float) and value.is_integer():
                return int(value), True
        elif target is bool:
            # fork: only 0 and 1 (upstream read any number, so 2 or -1 became True)
            if isinstance(value, int) and value in (0, 1):
                return bool(value), True
            if isinstance(value, str) and value.strip().lower() in ("true", "false"):
                return value.strip().lower() == "true", True
        elif target is str:
            # fork: not True/False (bool is an int: upstream turned it into "True")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return str(value), True
        elif target in (list, dict) and isinstance(value, str):
            # fork: a list or object the model sent JSON-encoded a second time
            try:
                parsed = json.loads(value)
            except ValueError:
                return value, False
            if isinstance(parsed, target):
                return parsed, True
        return value, False

    def _param_summary(self, sig):
        """Render 'name: type (required)' for each parameter of a signature."""
        parts = []
        for name, param in sig.parameters.items():
            target = self._simple_annotation(param.annotation)
            label = _TYPE_MAP[target] if target else "any"
            marker = "" if param.default is not inspect.Parameter.empty else " (required)"
            parts.append(f"{name}: {label}{marker}")
        return ", ".join(parts) if parts else "(none)"

    def _preflight_args(self, func, tool_name, arguments):
        """Check arguments against the target function's signature before dispatch.

        Returns (clean_arguments, None) if the call can proceed (possibly with
        coerced values), or (None, error_message) if it would raise before
        reaching the tool body.
        """
        try:
            sig = inspect.signature(func)
        except (TypeError, ValueError):
            return arguments, None  # exotic callable; don't block on introspection
        try:
            sig.bind(**arguments)
        except TypeError as exc:
            return None, (
                f"Invalid arguments for '{tool_name}': {exc}. "
                f"Valid parameters: {self._param_summary(sig)}. "
                "Call tools_load with this tool's module name to get the full schema."
            )

        coerced = {}
        mismatches = []
        for key, value in arguments.items():
            param = sig.parameters.get(key)
            target = self._simple_annotation(param.annotation) if param is not None else None
            if target is None or value is None:
                # unknown extra keys already rejected by sig.bind; anything
                # consumed by *args/**kwargs, unannotated, or an explicit None
                # (Optional-style params) passes through untouched
                coerced[key] = value
                continue
            new_value, ok = self._coerce_arg(value, target)
            if ok:
                coerced[key] = new_value
            else:
                mismatches.append(
                    f"'{key}' expects {_TYPE_MAP[target]}, got {type(value).__name__}: {value!r}"
                )
        if mismatches:
            return None, (
                f"Invalid arguments for '{tool_name}': " + "; ".join(mismatches)
                + f". Expected: {self._param_summary(sig)}."
            )
        return coerced, None

    def call_rejection(self, name):
        """why the AI can't call this cataloged tool now, or None when it can.
        fork: a module blocked in this run (a scheduled run) says so"""
        entry = self.entry(name)
        if entry is None:
            return (
                f"No tool named '{name}'. Call tools_load with a module name to get its "
                f"tools' schemas. Enabled modules: {', '.join(self._enabled_module_names())}."
            )
        if self.module_blocked(entry["module"]):
            return self._blocked_message(entry["module"])
        if self._loadable_entry(name) is None:
            return f"Tool '{name}' is disabled (module or tool setting)."
        return None

    def decide_call(self, name, args=None, entry=None):
        """fork: ("allow" | "ask" | "block", why) for one call. A call the AI can't make
        (call_rejection()) is "block". Only a scheduled run asks (its ExecutionContext's
        approval policy); everywhere else, normal chats included, every call it can make is
        allowed. The gate is a check before the call, never a wrapper around it, so a tool
        keeps its own timeout"""
        rejection = self.call_rejection(name)
        if rejection:
            return "block", rejection
        execution = core.context.get_execution(channel=self.channel)
        policy = getattr(execution, "approvals", None) if execution is not None else None
        if policy is None:
            return "allow", ""
        entry = entry if entry is not None else self.entry(name)
        try:
            return policy.decide(name, entry, args if isinstance(args, dict) else {})
        except Exception as e:
            # an error must not let the call through
            self.channel.log("toolcall", f"approval check for '{name}' failed: {core.detail_error(e)}")
            return "ask", "it couldn't check whether this needs your OK"

    def bridge_target(self, arguments):
        """the method a tools_call call runs, or None (fork: toolcalls reads its timeout setting)"""
        name, _ = bridged_call(BRIDGE_TOOL, arguments)
        entry = self._loadable_entry(name) if name else None
        return self.entry_callable(entry) if entry is not None else None

    async def tools_call(self, name: str, params=None, arguments=None):
        """Calls a cataloged tool directly by name without loading it into your toolset.

        Args:
        name (str): Exact name of the tool to call
        params (str): JSON-encoded arguments object for the tool, matching its schema (a raw object is accepted too)
        """
        if params is None:
            params = arguments

        if isinstance(params, str):
            params = _decode_params(params)
            if params is _INVALID:
                return {"status": "error", "content": "params is not valid JSON"}

        if params is None:
            params = {}

        if not isinstance(params, dict):
            return {"status": "error", "content": "params must be a JSON object of the tool's arguments"}

        # fork: upstream ran str(name), so a missing name looked for a tool called 'None'
        if not isinstance(name, str) or not name.strip():
            return {"status": "error", "content": "name must be the name of the tool to call"}
        name = name.strip()
        if name in META_TOOL_NAMES:
            return {"status": "error", "content": f"'{name}' is a meta tool; call it directly."}

        rejection = self.call_rejection(name)
        if rejection:
            return {"status": "error", "content": rejection}

        entry = self.entry(name)
        func = self.entry_callable(entry) if entry is not None else None
        if func is None:
            return {"status": "error", "content": f"Module '{entry['module'] if entry else name}' is not enabled."}

        params, preflight_error = self._preflight_args(func, name, params)
        if preflight_error:
            self.channel.log("toolcall", f"bridge rejected '{name}': {preflight_error}")
            return {"status": "error", "content": preflight_error}

        # fork: the approval gate, on the tool tools_call runs (never on tools_call itself)
        decision, why = self.decide_call(name, params, entry)
        if decision == "block":
            return {"status": "error", "content": why}
        if decision == "ask":
            return {"status": "needs_approval", "content": why, APPROVAL_REQUEST: {
                "tool": name, "module": entry["module"], "args": params, "reason": why}}

        result = func(**params)
        if inspect.isawaitable(result):
            result = await result
        return result
