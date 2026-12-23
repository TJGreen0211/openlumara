# core
import core
import core.commands

# system
import os
import sys
import time
import json
import asyncio
import inspect

# parsing stuff
import json_repair
import partial_json_parser
import regex
import base64
import filetype
import io

# an error occurred please try again later
import traceback

def get_available_channels():
    structure = core.config.get_module_structure()
    channels = []
    for name, data in structure.items():
        if data.get("metadata", {}).get("type") in ("channel", "user_channel"):
            channels.append(name)

    return channels

class Channel:
    """Base class for channels"""

    settings = {
        # base settings here lol
    }

    # just like with modules, channels can define python dependencies
    # for the framework to automatically install/uninstall
    dependencies = []

    def __init__(self, manager, is_user_channel=False):
        self.manager = manager
        self.name = core.modules.get_name(self) # shorthand alias
        self.commands = core.commands.Commands(self)
        self._last_cmd_was_temporary = False

        self._default_context = core.context.Context(self) # each channel has its own context window
        # the path to a channel's chat is: channel -> context -> chat

        self.console_buffer = [] # used to log system messages

        self.tc_manager = core.toolcalls.ToolcallManager(self)
        self.turncollector = core.turns.TurnCollector()
        self.tool_loader = core.tool_loader.ToolLoader(self)
        self.tool_loader.register_meta_tools()

        # load channel config
        self.config = core.config.ConfigManager(core.config.config, ["channels" if not is_user_channel else "user_channels", "settings", self.name])

        self._shutting_down = False

        # start the "push queue" which handles messages that are pushed to channels without
        # the user first sending a message. this is what powers announcements and the like
        self.push_queue = asyncio.Queue()
        self._queue_task = None

        # View-state for the tool renderer (active runs override it)
        self._view_tool_state = {
            "name": None,
            "raw_args": "",
            "keys_state": {}
        }

    @property
    def _tool_state(self):
        execution = core.context.get_execution(channel=self)
        return execution.tool_state if execution is not None else self._view_tool_state

    async def init(self):
        """async class constructor. gets called by manager._load_channels()"""
        await self.context.chat.autoload()

    # ------------------
    # Context
    # ------------------
    @property
    def context(self):
        """Returns the default context. Override in subclasses for per-user contexts."""
        return self._default_context

    # ------------------
    # Events
    # ------------------
    async def run(self):
        # stub, meant for derivative channels to override
        pass

    async def on_ready(self):
        """
        called when the entire framework has fully initialized
        (when the message "[CORE] Startup complete" shows up)
        """
        pass

    def should_defer_chat_switch(self, old_id):
        """Channels with background runs can postpone exit hooks until quiescent."""
        return False

    def defer_chat_switch(self, old_id, new_id, old_messages):
        """Queue a postponed on_chat_switch; no-op by default."""
        pass

    async def _shutdown(self):
        """internal shutdown function. gets called by the manager before on_shutdown()"""

        self._shutting_down = True

        # flush any debounced message saves so nothing is lost
        try:
            await self.context.chat.messages.save()
        except Exception as e:
            self.log("core", f"error flushing message saves during shutdown: {e}")

        if self._queue_task:
            self._queue_task.cancel()
            try:
                await self._queue_task
            except asyncio.CancelledError:
                pass

    async def on_shutdown(self):
        """overridable method that runs on the channel's shutdown"""
        pass

    def _on_push_accepts_username(self):
        """check (and cache) whether this channel's on_push override accepts a username kwarg.
        user channels written against older frameworks may not, so we only pass it when supported"""
        if not hasattr(self, "_cached_on_push_accepts_username"):
            params = inspect.signature(self.on_push).parameters
            self._cached_on_push_accepts_username = (
                "username" in params or
                any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            )
        return self._cached_on_push_accepts_username

    def _on_push_accepts_chat_id(self):
        """Only pass chat scope to channels whose on_push supports it."""
        if not hasattr(self, "_cached_on_push_accepts_chat_id"):
            params = inspect.signature(self.on_push).parameters
            self._cached_on_push_accepts_chat_id = (
                "chat_id" in params or
                any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            )
        return self._cached_on_push_accepts_chat_id

    async def _push_consumer(self):
        """Consumes messages from the queue and triggers on_push sequentially"""
        while not getattr(self, "_shutting_down", False):
            try:
                item = await self.push_queue.get()
                chat_id = None
                if isinstance(item, tuple):
                    if len(item) == 3:
                        message, username, chat_id = item
                    else:
                        message, username = item
                else:
                    message, username = item, None
                formatted = self.format_message(message)
                if self._on_push_accepts_username():
                    if chat_id is not None and self._on_push_accepts_chat_id():
                        await self.on_push(formatted, username=username, chat_id=chat_id)
                    else:
                        await self.on_push(formatted, username=username)
                else:
                    await self.on_push(formatted)
                self.push_queue.task_done()
            except asyncio.CancelledError:
                break
            except Exception as e:
                # Always log full traceback for easier debugging
                self.log(self.name, traceback.format_exc())
                self.log(self.name, f"error in message consumer: {str(e)}")
                await asyncio.sleep(0.5)

    def log(self, category: str, message: str):
        """
        used across the framework to log messages
        basically a drop-in replacement for print()
        will propagate the messages to the console log buffer of all channels
        """
        try:
            self.manager.log(category, message)
        except Exception as e:
            print(f"[FATAL ERROR] failed to send log to channels ({e}): [{category.upper()}] {message}")

    def log_error(self, msg: str, e: Exception):
        """console log but with extra spice for errors"""
        if core.debug:
            self.log("error", f"{msg}: {core.detail_error(e)}")
            self.log("error traceback", traceback.format_exception(e))
        else:
            self.log("error", f"{msg}: {e}")

    def on_log(self, category: str, message: str):
        """
        overridable method that you can use to display logs
        that were broadcasted by self.log()
        for a simple cli channel, we just print()
        """
        pass

    async def _start_push_queue(self):
        if not hasattr(self, "on_push"):
            return
        self._queue_task = asyncio.create_task(self._push_consumer())

    async def on_push(self, message: dict, username=None):
        """
        overridable method that should immediately display a message in your channel.
        used by modules all over the framework, such as the scheduler, calendar, and so on,

        to send content to the user without having to prompt the AI

        username is set for per-user delivery in multi-user channels (None if the push is for everyone)
        """
        pass

    async def on_install(self):
        """Overridable method that triggers when the auto-installer installs the dependencies for a channel"""
        pass
    async def on_uninstall(self):
        """Overridable method that triggers when the auto-installer uninstalls the dependencies for a channel"""
        pass

    async def push(self, message, username=None):
        """
        push a message to the push queue, which will instantly display it in all channels

        username: which user this push belongs to (for per-user delivery in multi-user channels).
        defaults to the active user context, if any.
        """

        if not hasattr(self, "push_queue"):
            return False

        if username is None:
            username = core.current_user.get()

        # message can be either a str or a dict.
        # if dict, just use it as-is
        # otherwise, turn it into an openAI message dict
        if isinstance(message, dict):
            await self.context.chat.messages.add(message)
            await self.push_queue.put((message, username))
        else:
            await self.context.chat.messages.add({"role": "assistant", "content": str(message)})
            await self.push_queue.put(({"role": "assistant", "content": str(message)}, username))

    # -- scheduled jobs (core.scheduler) --
    # channels with chats of their own (the WebUI) override these to put results in
    # the right chat; the defaults push to the channel's current conversation
    def can_ask_approval(self, owner) -> bool:
        """fork: whether someone can answer a scheduled run's request for their OK here.
        Only the WebUI has Allow / Deny; elsewhere a module set to `ask` is turned off for
        scheduled runs, as blocked_modules was (core.scheduler.RunPolicy)"""
        return False

    async def scheduled_message(self, job: dict, text: str, run_id: str = None, status: str = "done"):
        """delivers a scheduled reminder or note to the job's owner"""
        await self.push({
            "role": "assistant",
            "content": text,
            "_metadata": {"scheduled": {"job_id": job.get("id"), "title": job.get("title")}},
        }, username=job.get("owner"))

    async def scheduled_task(self, job: dict, message: dict, blocked_modules: list, run_id: str = None,
                             approvals=None, before=None):
        """runs a scheduled AI task in the current conversation, without the tools of
        blocked_modules, and pushes the reply. returns {"status", "result"}: a short
        status and the reply (core.scheduler cuts it to an excerpt).
        fork: approvals is the run's core.scheduler.RunPolicy (a call may wait for the
        user's OK, which parks the run); before(channel) is a follow-up run's first step,
        run inside its execution before the message"""
        chat = self.context.chat
        if chat.current is None:
            await chat.new()
        # an execution gives the run its own tool set, so the blocked modules stay
        # out of it without touching what the user's own messages can use
        execution = core.context.ExecutionContext(
            chat=chat, channel=self, username=job.get("owner"), chat_id=chat.get("id"),
            messages=chat.messages, blocked_modules=blocked_modules, approvals=approvals,
        )
        token = core.current_execution.set(execution)
        try:
            self.tool_loader.reset_for_new_chat()
            if before is not None:
                await before(self)
            reply = await self.send(message)
        finally:
            execution.active = False
            core.current_execution.reset(token)
        parked = self.manager.scheduler.parked_for_run(job.get("owner"), run_id) if run_id else None
        if parked:
            return {"status": core.scheduler.NEEDS_APPROVAL, "result": core.scheduler.approval_summary(parked)}
        failed = isinstance(reply, dict) and reply.pop("_error", False)
        content = reply.get("content") if isinstance(reply, dict) else reply
        # nothing worth the user's attention: it stays in the conversation, unpushed
        quiet = not failed and core.scheduler.is_quiet(content)
        if reply and not quiet:
            # already in the conversation (send() added it): only deliver it
            await self.push_queue.put((reply, job.get("owner")))
        if failed:
            return f"error: {content or 'the AI run failed'}"
        if quiet:
            return {"status": core.scheduler.QUIET, "result": None}
        return {"status": "done", "result": content}

    async def announce(self, message: str, type: str = "info"):
        """
        Convenience helper to announce a message across the channel or push queue.
        Supports channels defining custom _announce handlers (e.g. Matrix).
        """
        if hasattr(self, "_announce") and callable(self._announce):
            return await self._announce(message, type=type)
        return await self.push(message)

    # --------------------
    # Helper methods
    # --------------------
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

        # merge the base class's settings with the subclass settings.
        # this way, we can define settings ALL channels should have
        for b in cls.__mro__[1:]:
            if hasattr(b, "settings"):
                cls.settings = b.settings | cls.settings
                break

    async def _set_as_active_channel(self):
        if self.manager.channel is self:
            return
        self.manager.channel = self
        self.manager.savedata["last_channel"] = self.name
        self.manager.savedata.save()

        # give all modules a way to access this channel
        for module_name, module in self.manager.modules.items():
            module.channel = self

    def _extract_content(self, message_dict):
        """helper method that makes sure we always get the text content as a string from the messages array, even if it's multimodal"""
        content = message_dict.get("content")

        if isinstance(content, str):
            return content
        elif isinstance(content, list):
            # it's multimodal
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    return item.get("text")

        # fallback
        return ""

    # ---------------------
    # Content Processors
    # ---------------------
    async def _process_multimodal(self, message: str = None, files: list = None, metadata: dict = None) -> list:
        """
        Converts a list of file handler objects into an openAI API multimodal message object,
        allowing the AI to process images, audio, etc.

        For sending through send() and send_stream()

        Structure is an ordered list of (filename, file data) pairs, so that
        multiple files sharing a name are all kept:
        [
            ("my_file.png", (file bytes)),
            ("my_file.png", (file bytes)),
            ("my_audio.mp3", (file bytes)),
        ]

        A dict of {filename: file data} is also accepted for backwards
        compatibility, but duplicate filenames in a dict collapse into one
        entry, so prefer the list form.
        """
        content_blocks = []

        # if the message was a list... this was already multimodal, so dont modify
        if isinstance(message, list):
            result = {"role": "user", "content": message}
            if metadata:
                result["_metadata"] = dict(metadata)
            return result

        if not message and not files:
            # wtf why would you do that
            return None

        # if no files were provided, just return the content unmodified
        if not files:
            result = {"role": "user", "content": message}
            # keep metadata (eg. a scheduled task's marker) on plain text messages too
            if metadata:
                result["_metadata"] = dict(metadata)
            return result

        filenames = []

        # otherwise add the text message as a text block
        if message:
            content_blocks.append({"type": "text", "text": message})
            filenames.append("") # so that indexes match

        message_dict = {"role": "user"}

        # normalize to an ordered list of (name, data) pairs; a dict is accepted
        # for backwards compatibility but silently dedupes same-name files
        if isinstance(files, dict):
            file_pairs = list(files.items())
        else:
            file_pairs = [tuple(f) for f in files]

        for filename, file_data in file_pairs:
            block = self._file_to_block(filename, file_data)
            if block is None:
                continue

            content_blocks.append(block)
            filenames.append(filename)

        if content_blocks:
            message_dict["content"] = content_blocks
            message_dict["_metadata"] = {**(metadata or {}), "filenames": filenames}
            return message_dict

        return {"role": "user", "content": message}

    def _file_to_block(self, filename: str, file_data: bytes):
        """
        Builds a single openAI API content block for one uploaded file.
        Returns None if the file data is empty.
        """
        if not file_data:
            return None

        kind = filetype.guess(file_data)
        mime_type = kind.mime if kind else "application/octet-stream"

        format_map = {
            "audio/wav": "wav", "audio/mp3": "mp3", "audio/mpeg": "mp3",
            "audio/ogg": "ogg", "audio/flac": "flac",
            "audio/webm": "webm", "audio/mp4": "mp4", "audio/aac": "mp4",
        }

        if mime_type.startswith("image/"):
            b64 = base64.b64encode(file_data).decode("utf-8")
            return {
                "type": "image_url",
                "image_url": {"url": f"data:{mime_type};base64,{b64}"}
            }

        if mime_type.startswith("audio/"):
            b64 = base64.b64encode(file_data).decode("utf-8")
            return {
                "type": "input_audio",
                "input_audio": {
                    "data": b64,
                    "format": format_map.get(mime_type, "wav")
                }
            }

        if mime_type == "application/pdf":
            try:
                from pypdf import PdfReader
                reader = PdfReader(io.BytesIO(file_data))
                text_parts = []
                for page in reader.pages:
                    page_text = page.extract_text()
                    if page_text:
                        text_parts.append(page_text)
                combined = "\n\n".join(text_parts)
                return {
                    "type": "text",
                    "text": f"File: {filename}\n\n```pdf\n{combined}\n```"
                }
            except Exception as e:
                return {
                    "type": "text",
                    "text": f"[Error extracting PDF '{filename}': {e}]"
                }

        try:
            return {
                "type": "text",
                "text": f"File: {filename}\n\n```{file_data.decode('utf-8')}```"
            }
        except UnicodeDecodeError:
            return {
                "type": "text",
                "text": f"[Binary file: {filename}]"
            }

    def format_message(self, orig_message: dict):
        if not orig_message:
            return {"role": "assistant", "content": ""}

        formatted = ""
        message = dict(orig_message)

        role = message.get("role")

        show_reasoning = self.config.get("show_reasoning")
        reasoning_content = None

        if role in ("user", "assistant"):
            if show_reasoning:
                reasoning_content = message.get("reasoning_content")
                if reasoning_content:
                    formatted += f"**Reasoning:**\n{reasoning_content}\n\n"

            content = message.get("content")
            if content:
                if reasoning_content and show_reasoning:
                    formatted += "**Conclusion**:\n"

                formatted += f"{content}\n\n"

        if role == "assistant":
            if message.get("tool_calls"):
                for tool_call in message.get("tool_calls"):
                    formatted += self.tc_manager.display_call(tool_call)+"\n"

                formatted += "\n\n"

        if role == "tool":
            formatted = "processing results.."

        message["content"] = formatted.strip()

        return message

    async def _render_tool_token(self, name: str, args_str: str) -> str:
        # 1. Handle tool switch
        if name != self._tool_state["name"]:
            self._tool_state["name"] = name
            self._tool_state["raw_args"] = ""
            self._tool_state["keys_state"] = {}
            return f"\n**Calling tool: {name}**"

        # 2. Parse partial JSON - handles incomplete/malformed streams
        delta = ""
        try:
            data = partial_json_parser.loads(args_str, allow_partial=partial_json_parser.Allow.ALL)
            if not isinstance(data, dict):
                data = {}
        except Exception as e:
            data = {}

        # 3. Delta comparison
        for key, value in data.items():
            val_str = json.dumps(value) if isinstance(value, (dict, list)) else str(value)
            prev_val = self._tool_state["keys_state"].get(key)

            if prev_val is None:
                delta += f"\n**{key}**: "
                if val_str:
                    delta += val_str
                self._tool_state["keys_state"][key] = val_str
            elif val_str != prev_val:
                delta += val_str[len(prev_val):] if val_str.startswith(prev_val) else val_str
                self._tool_state["keys_state"][key] = val_str

        self._tool_state["raw_args"] = args_str
        return delta

    # -------------------------
    # The actual sending logic
    # -------------------------
    async def _send_preprocess(self, message: str, files: list = None, commands_authorized = False):
        """
        internal helper function so that send() and send_stream()
        both use many of the same code paths and i don't have to keep maintaining each one individually
        """
        await self._set_as_active_channel()
        user_message = message

        # dicts arrive from custom channels (template) and regenerate; keep
        # their metadata so attachments survive re-sending
        metadata = None
        if isinstance(user_message, dict):
            metadata = user_message.get("_metadata")
            user_message = user_message.get("content", "")

        if isinstance(user_message, str):
            # process any commands
            is_cmd = user_message.strip().lower().startswith(
                core.config.get("core", "cmd_prefix").strip().lower()
            )

            if is_cmd:
                try:
                    cmd_response = await self.commands.process_input(user_message, authorized=commands_authorized)
                except Exception as e:
                    self.log(self.name, f"Error while executing command: {core.detail_error(e)}")
                    # no need to add a message to context here, as process_input() already does that
                    return {"type": "error", "content": str(core.detail_error(e))}

                if cmd_response:
                    # process_input already adds to context
                    return {"type": "cmd_response", "content": str(cmd_response), "is_cmd": True}
                else:
                    return {"type": "blank"}

            # apply any on_user_message() hooks
            for module_name, module in self.manager.modules.items():
                if hasattr(module, "on_user_message"):
                    try:
                        if asyncio.iscoroutinefunction(module.on_user_message):
                            usr_msg_result = await module.on_user_message(user_message)
                        else:
                            usr_msg_result = module.on_user_message(user_message)
                    except Exception as e:
                        self.log("module error", f"{module_name}: in on_user_message(): {core.detail_error(e)}")

                    if usr_msg_result is False:
                        await self.context.chat.messages.add({"role": "user", "content": user_message})
                        return {"type": "module_intercept"}
                    elif usr_msg_result is not None:
                        user_message = usr_msg_result

        # apply multimodal content if applicable
        user_message_processed = await self._process_multimodal(message=user_message, files=files, metadata=metadata)

        # and add the user's message to context
        add_success = await self.context.chat.messages.add(user_message_processed)
        if not add_success:
            return {"type": "error", "content": "Unknown error while adding user message to context"}
        # where it landed: automatic compression may have added its cutoff and summary first
        user_message_index = len(await self.context.chat.messages.get()) - 1

        # reconnect if needed
        result = await self.manager.API.attempt_connect()
        if result is not True:
            return {"type": "error", "content": str(result)}

        # build the context window. a turn's first request: the one that builds the
        # chat's system prompt, which the rest of the turn reuses (Chat.get_system_prompt)
        context = await self.context.get(system_prompt=True, end_prompt=True, new_turn=True, trim_mark="move")

        # and return the results for use in send() and send_stream()
        return {
            "type": "ready",
            "user_message": user_message_processed.get("content"),
            "user_message_index": user_message_index,
            "context": context,
        }

    async def _send_postprocess(self, assistant_message):
        await self.context.chat.messages.add(assistant_message)

        # run module event hooks
        for module_name, module in self.manager.modules.items():
            if hasattr(module, "on_assistant_message"):
                try:
                    if asyncio.iscoroutinefunction(module.on_assistant_message):
                        await module.on_assistant_message(assistant_message.get("content", ""))
                    else:
                        module.on_assistant_message(assistant_message.get("content", ""))
                except Exception as e:
                    self.log("module error", f"{module_name}: in on_assistant_message(): {core.detail_error(e)}")

    def _build_final_assistant_message(self, final_content = None, final_reasoning = None):
        # python has a bug where, if you pass a default value in the function definition,
        # all calls to the function then share the reference to that value,
        # which, well, pollutes future calls...

        if final_content is None:
            final_content = []
        if final_reasoning is None:
            final_reasoning = []

        assistant_message = {
            "role": "assistant",
            "content": "".join(final_content)
        }

        if final_reasoning:
            assistant_message["reasoning_content"] = "".join(final_reasoning)

        return assistant_message

    async def throw_stream_error(self, error):
        """
        helper method to make throwing errors during a stream consistent
        since it's easy to forget to add an error to context in addition to yielding it..
        """
        # add the error message to context
        await self.context.chat.messages.add({"role": "assistant", "content": f"Error: {error}"})

        # and pass it on to yield
        return {"type": "error", "content": error}

    async def send(self, message: str, files: list = None, commands_authorized=False):
        """sends a message to the AI from within the current channel"""

        # preprocessing (API connection logic, command processing, user message module hooks, etc)
        processed = await self._send_preprocess(message, files, commands_authorized)
        match processed["type"]:
            case "cmd_response":
                return self.format_message({"role": "assistant", "content": processed["content"]})
            case "blank":
                return
            case "module_intercept":
                return
            case "error":
                # _error lets callers that need to know (scheduled tasks) tell a failure from a reply
                return {"role": "assistant", "content": processed["content"], "_error": True}

        # request the AI response and add it to context
        response = await self.manager.API.send(processed["context"])

        # handle any errors
        if isinstance(response, core.api.APIError):
            self.log("api", response)
            return {"role": "assistant", "content": str(response), "_error": True}

        # make a copy of the response message and edit it
        assistant_message = dict(response)
        assistant_message["role"] = "assistant"

        tool_calls = assistant_message.get("tool_calls")
        if tool_calls:
            # process() does all the toolcalling, but it also returns the raw toolcall stream for our own use
            final_message = None
            async for sub_token in self.tc_manager.process(
                assistant_message,
                push=True
            ):
                if sub_token.get("type") == "final":
                    final_message = sub_token.get("content")

            if final_message:
                await self._send_postprocess(final_message)
                return self.format_message(final_message)
            return None

        # postprocessing ( mainly assistant message module hooks, but this can be extended later :) )
        await self._send_postprocess(assistant_message)
        return self.format_message(assistant_message)

    async def send_stream(self, message: str, files: list = None, commands_authorized=False, cancel_token=None):
        """sends a message to the AI from within the current channel, streaming version"""

        # fork: adding the message compresses a chat past the threshold first (Messages.add),
        # which takes a while: say so, so a channel can show it
        announce = await self._compresses_before(message)
        if announce is not None:
            yield {"type": "compressing", "content": announce}

        # preprocessing (API connection logic, command processing, user message module hooks, etc)
        # this also adds the user's message to context, so we don't need to do that in this function
        processed = await self._send_preprocess(message, files, commands_authorized)

        # cmd/error early-returns yield `message` directly; on regenerate it's
        # a full message dict, so unwrap to its content for frontends
        user_message = message.get("content", "") if isinstance(message, dict) else message

        match processed["type"]:
            case "cmd_response":
                # immediately yield both the user message and the command response, so that they both display
                yield {"type": "user_message", "content": user_message, "is_cmd": True}
                yield {"type": "content", "content": processed["content"], "is_cmd": True}
                return
            case "blank":
                yield {"type": "content", "content": "BLANK"}
                return
            case "module_intercept":
                # let modules intercept messages, stopping the rest of the chain and doing whatever with the contents of the message
                # in on_user_message()
                return
            case "error":
                # immediately yield the user message
                yield {"type": "user_message", "content": user_message, "is_cmd": True}
                yield await self.throw_stream_error(processed["content"])
                return

        user_message = processed.get("user_message") #alias for readability

        # yield user message as a special token for display in UI's (because user message can be modified by module hooks)
        yield {"type": "user_message", "content": user_message, "index": processed.get("user_message_index")}
        
        # estimate tokens used for user message.
        # the context was just built in _send_preprocess, so count it directly
        # instead of rebuilding the whole thing via get_total_tokens()
        user_message_token_estimation = 0
        try:
            # the API's last measurement plus the new messages, or else an estimate of this context
            user_message_token_estimation = await self.context.get_total_tokens(processed.get("context"))
        except Exception as e:
            self.log_error("Error while trying to estimate token use", e)
            yield await self.throw_stream_error(f"Error while trying to estimate token use: {core.detail_error(e)}")
            return

        # yield so it updates throughout all channels that display token count
        yield {"type": "token_usage", "content": user_message_token_estimation, "source": "estimation"}

        final_content = []
        final_reasoning = []
        tc_response = None
        tool_calls_occurred = False
        fetched_token_usage = False

        # and stream the response to the caller of this method
        try:
            stream = self.manager.API.send_stream(processed.get("context"), cancel_token=cancel_token)
        except Exception as e:
            yield await self.throw_stream_error(f"Error while starting stream: {core.detail_error(e)}")
            return

        try:
            async for token in stream:
                token_type = token.get("type")

                # handle any errors
                if token_type == "error":
                    self.log(self.name, f"Error: {token.get('content')}")

                    # add the content that has been accumulated so far, so that we don't lose incomplete messages
                    assistant_message = self._build_final_assistant_message(final_content, final_reasoning)
                    await self.context.chat.messages.add(assistant_message)

                    yield await self.throw_stream_error(token.get("content"))
                    return

                # always yield the token to the caller
                # (fork: a usage count after it is recorded, below, as the chat's size)
                if token_type != "token_usage":
                    yield token

                if token_type == "content":
                    # this is a normal piece of streamed text
                    final_content.append(token.get("content"))
                elif token_type == "reasoning":
                    final_reasoning.append(token.get("content"))
                elif token_type == "tool_call_delta":
                    # yay toolcall arg streaming!
                    pass
                elif token_type == "tool_calls":
                    tool_calls_occurred = True
                    toolcall_request = await self.tc_manager._build_recursive_request(token, final_content, final_reasoning)

                    # the AI has decided to call a tool, so now we start the recursive toolcall loop (aka agentic loop)
                    # AI calls tool -> gets response -> decides whether it needs to call more tools -> does so if needed -> gets response -> rinse and repeat
                    async for sub_token in self.tc_manager.process(toolcall_request):
                        if sub_token.get("type") == "final":
                            # this is the final message in the recursive toolcalling loop, so we add it to context
                            await self.context.chat.messages.add(sub_token.get("content"))

                        yield sub_token
                elif token_type == "tool":
                    # this is a toolcall response.. we only need to yield it
                    pass
                elif token_type == "token_usage":
                    # this is the final token usage count, usually emitted at the end of the stream
                    token_usage = token.get("content")
                    if isinstance(token_usage, int) and token_usage > 0:
                        # cache the API's reported token usage
                        # all context measurement methods will then use it from this point on
                        await self.context.record_api_usage(token_usage)

                        fetched_token_usage = True
                        # fork: the chat's size (measured_tokens): the API counted only what
                        # was sent, without what a trim mark leaves out
                        token = dict(token, content=await self.context.get_total_tokens())
                    yield token
        except asyncio.CancelledError:
            # if the stream is cancelled at this level, we need to handle the accumulated content in a special way

            if tool_calls_occurred:
                # since at this point, tc_manager.process() has added a bunch of messages with content, reasoning, and toolcalls and their responses to context
                # tc_manager.process() takes care of it, finalizing the last message and adding it to context
                # so we just abort
                return
            else:
                # otherwise, we actually want the normal assistant message adding path to be taken
                pass
        except Exception as e:
            yield await self.throw_stream_error(str(e))

        if not fetched_token_usage:
            # yield an estimated token usage if the API didn't provide one
            # (count the already-built context rather than rebuilding it)
            try:
                estimate = await self.context.get_total_tokens(processed.get("context"))
            except Exception:
                estimate = 0
            yield {"type": "token_usage", "content": estimate, "source": "estimation"}

        # and finally, once the stream has completed, add the finished assistant message to context
        if not tool_calls_occurred:
            # if tool calls occurred, we don't want the reasoning from the first message to be added to context
            # (that would cause a duplicate), so this is only for a reply without them
            assistant_message = self._build_final_assistant_message(final_content, final_reasoning)
            await self._send_postprocess(assistant_message)

        # fork: the last measurement was of the request; the reply is part of the context
        # now, so report the size the next message's compression check will see
        try:
            yield {"type": "token_usage", "content": await self.context.get_total_tokens(), "source": "estimation"}
        except Exception as e:
            self.log_error("Error while counting tokens", e)

    async def _compresses_before(self, message):
        """the text of a message whose adding will compress the chat first, else None.
        mirrors the checks in Messages.add(), which does the compressing"""
        text = message.get("content", "") if isinstance(message, dict) else message
        if isinstance(message, dict):
            meta = message.get("_metadata") or {}
            if meta.get("is_cmd") or meta.get("ghost") or meta.get("signal"):
                return None
            text = self._extract_content(message)
        if not isinstance(text, str):
            return None
        prefix = str(core.config.get("core", "cmd_prefix") or "").strip().lower()
        if prefix and text.strip().lower().startswith(prefix):
            return None
        if not hasattr(self.context, "should_compress"):
            return None
        try:
            pending = message if isinstance(message, dict) else {"role": "user", "content": text}
            if not await self.context.should_compress(pending=pending):
                return None
        except Exception:
            return None
        return text

    async def format_stream_for_text(self, stream, chunk_size=None, use_markdown=True, strings: dict = None, show_indicators=True):
        """
        Formats a stream of turn segments into text deltas for text-based channels.
        """
        def text_to_token(text):
            return {"type": "formatted", "content": text}

        show_reasoning = self.config.get("show_reasoning")
        
        if not strings:
            if use_markdown:
                strings = {
                    "thinking_header": "**Thinking**",
                    "thinking_newline": "\n> ",
                    "conclusion_header": "",
                    "separator": "",
                    "tool_call_header": "🔧 calling tool *{tool_name}*"
                }
            else:
                strings = {
                    "thinking_header": "Thinking:",
                    "thinking_newline": "\n-> ",
                    "conclusion_header": "",
                    "separator": "-"*8,
                    "tool_call_header": "🔧 calling tool {tool_name}"
                }

        first_turn = True
        last_turn_type = None
        currently_reasoning = False
        shown_reasoning_indicator = False
        
        # Per-tool-call tracking: {tool_id: {key: formatted_value}}
        last_tool_state = {}
        last_content = {}
        
        # track characters for chunk boundaries
        char_counter = 0
        
        async def check_chunk_boundary():
            nonlocal char_counter
            if chunk_size and char_counter >= chunk_size:
                yield {"type": "new_chunk", "content": ""}
                char_counter = 0

        async for token in self.group_stream(stream):
            # always yield the raw token for manual processing by the channel
            if token.get("type") == "token":
                yield token.get("content")

            if token.get("type") != "turn":
                continue
            
            segment = token.get("content")
            if not segment:
                continue
            
            segment_type = segment.get("type")

            # fork: a handoff summary from compressing mid-reply is not part of the reply
            if segment.get("role") != "assistant" or segment_type == "summary":
                continue
            
            if segment_type != last_turn_type:
                if first_turn:
                    first_turn = False
                else:
                    if strings.get("separator"):
                        # create a new chunk if needed
                        async for _ in check_chunk_boundary():
                            yield _
                        yield text_to_token("\n"+strings["separator"]+"\n")
                        char_counter += len("\n"+strings["separator"]+"\n")

                last_content = {}
                
                if segment_type == "reasoning" and show_reasoning:
                    currently_reasoning = True
                    # create a new chunk if needed
                    async for _ in check_chunk_boundary():
                        yield _

                    yield text_to_token(strings["thinking_header"])
                    char_counter += len(strings["thinking_header"])
                    yield text_to_token(strings["thinking_newline"])
                    char_counter += len(strings["thinking_newline"])
                elif segment_type == "content" and currently_reasoning:
                    currently_reasoning = False
                    # create a new chunk if needed
                    async for _ in check_chunk_boundary():
                        yield _

                    yield text_to_token(strings["conclusion_header"])
                    char_counter += len(strings["conclusion_header"])
                    yield text_to_token("\n")
                    char_counter += len("\n")
                elif segment_type == "tool_calls":
                    # Will be handled per-tool below
                    pass

            if segment_type == "reasoning":
                if show_reasoning:
                    current = segment.get("reasoning_content") or ""
                    delta = current[len(last_content.get("reasoning", "")):]
                    if delta:
                        # create a new chunk if needed
                        async for _ in check_chunk_boundary():
                            yield _

                        delta = delta.replace("\n", strings["thinking_newline"])
                        yield text_to_token(delta)
                        char_counter += len(delta)
                    if "last_content" not in dir():
                        last_content = {}
                    last_content["reasoning"] = current
                elif not shown_reasoning_indicator:
                    if show_indicators:
                        # create a new chunk if needed
                        async for _ in check_chunk_boundary():
                            yield _

                        yield text_to_token("thinking..\n")
                        char_counter += len("thinking..\n")
                    shown_reasoning_indicator = True

            elif segment_type == "content":
                shown_reasoning_indicator = False

                current = segment.get("content") or ""
                content_index = 0

                if last_content:
                    content_index = len(last_content.get("content", ""))

                delta = current[content_index:]
                if delta:
                    # create a new chunk if needed
                    async for _ in check_chunk_boundary():
                        yield _
                    yield text_to_token(delta)
                    char_counter += len(delta)
                if "last_content" not in dir():
                    last_content = {}
                last_content["content"] = current

            elif segment_type == "tool_calls":
                tool_calls = segment.get("tool_calls") or []
                
                for tc in tool_calls:
                    tc_id = tc.get("id", "")
                    if not tc_id:
                        continue
                        
                    tool_name = tc.get("function", {}).get("name", "unknown")
                    args_str = tc.get("function", {}).get("arguments", "")
                    
                    # Check if we need to print the tool header (new tool or name changed)
                    prev_state = last_tool_state.get(tc_id, {})
                    prev_name = prev_state.get("_name")
                    
                    if prev_name != tool_name:
                        # New tool or name changed - print header
                        header = strings["tool_call_header"].format(tool_name=tool_name)
                        # create a new chunk if needed
                        async for _ in check_chunk_boundary():
                            yield _
                        yield text_to_token("\n")
                        char_counter += len("\n")
                        yield text_to_token(header)
                        char_counter += len(header)
                    
                    # Parse the current arguments as partial JSON
                    try:
                        current_args = partial_json_parser.loads(args_str, allow_partial=partial_json_parser.Allow.ALL)
                        if not isinstance(current_args, dict):
                            current_args = {}
                    except Exception:
                        current_args = {}
                    
                    # Get previous parsed args
                    prev_args = prev_state.get("_args", {})
                    
                    # Compare keys and yield deltas
                    all_keys = set(list(prev_args.keys()) + list(current_args.keys()))
                    for key in all_keys:
                        prev_val = prev_args.get(key)
                        current_val = current_args.get(key)
                        
                        if prev_val is None:
                            # New key - print the whole key: value
                            val_str = json.dumps(current_val) if isinstance(current_val, (dict, list)) else str(current_val)
                            # create a new chunk if needed
                            async for _ in check_chunk_boundary():
                                yield _

                            yield text_to_token("\n")
                            char_counter += len("\n")
                            yield text_to_token(f"**{key}**: ")
                            char_counter += len(f"**{key}**: ")
                            yield text_to_token(val_str)
                            char_counter += len(val_str)
                            yield text_to_token("\n")
                            char_counter += len("\n")
                        elif current_val is None:
                            # Key removed (shouldn't happen during streaming but handle it)
                            pass
                        else:
                            # Key exists in both - check for value change
                            prev_val_str = json.dumps(prev_val) if isinstance(prev_val, (dict, list)) else str(prev_val)
                            current_val_str = json.dumps(current_val) if isinstance(current_val, (dict, list)) else str(current_val)
                            
                            if prev_val_str != current_val_str:
                                # Value changed - yield the delta
                                if current_val_str.startswith(prev_val_str):
                                    delta = current_val_str[len(prev_val_str):]
                                else:
                                    delta = current_val_str
                                if delta:
                                    # create a new chunk if needed
                                    async for _ in check_chunk_boundary():
                                        yield _
                                    yield text_to_token(delta)
                                    char_counter += len(delta)
                    
                    # Update state
                    last_tool_state[tc_id] = {
                        "_name": tool_name,
                        "_args": current_args
                    }

            last_turn_type = segment_type

    async def group_stream(self, stream):
        """
        groups incoming tokens into "turns" using the TurnCollector defined in core/turns.py

        a turn is a group of assistant messages, such as reasoning, content, toolcalls, and so on,
        that have all been grouped together into one object, for display in your preferred UI.

        this used to be exclusive to the webUI, but i've ported it over to the core, so that it
        can be reused across channels
        """
        async for partial_turn in self.turncollector.group_stream(stream):
            yield partial_turn

    async def group_history(self, messages=None):
        """
        takes a list of messages and turns it into turns that are identical to the ones shown by get_turns_stream()
        for displaying message history in the same grouped turns format
        """
        if messages is None:
            messages = await self.context.chat.messages.get()
        return await self.turncollector.group_history(messages)

    async def group_messages(self, messages):
        """
        group_history() for a chat's Messages object, cached on it until the history
        changes (Messages.version). a chat is reread on every load and after every reply,
        and long ones are thousands of messages. callers must not modify the result
        """
        return await self.turncollector.group_messages(messages)
