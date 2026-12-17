import core
import json

# fork: long tool results from earlier turns are sent shortened (Context._prepare),
# except the newest few
TOOL_RESULTS_KEPT_WHOLE = 3
SHORTEN_TOOL_RESULTS_OVER = 2000  # characters
SHORTENED_TOOL_RESULT_CHARS = 1000
# shortening an earlier message makes the server process the conversation again from
# there, so it happens in batches, as Anthropic's context editing does: only once the
# context passes this share of api.max_context, and only when it saves this much
SHORTEN_FROM_SHARE = 0.5
SHORTEN_MIN_CHARS = 20000

# fork: compress() keeps the newest turns word for word while they fit in this share
# of the context
KEPT_TURNS_SHARE = 0.25


def _signal(message):
    return (message.get("_metadata") or {}).get("signal")


def cutoff_start(messages):
    """index of the first message after the last cutoff (and its summary), or 0"""
    for i in range(len(messages) - 1, -1, -1):
        signal = _signal(messages[i])
        if signal == "SUMMARIZATION_CUTOFF":
            return i + 2
        if signal == "MEETING_CUTOFF":
            return i + 1
    return 0


def _kept_start(messages, i):
    """index of the first message a SUMMARIZATION_CUTOFF at i keeps word for word (its
    `keep` count of the messages before it), never reaching back past an earlier
    cutoff. i when it keeps none"""
    keep = (messages[i].get("_metadata") or {}).get("keep")
    if not isinstance(keep, int) or keep <= 0:
        return i
    start = max(i - keep, 0)
    for j in range(i - 1, start - 1, -1):
        signal = _signal(messages[j])
        if signal:
            start = j + (2 if signal == "SUMMARIZATION_CUTOFF" else 1)
            break
    return start


def context_ranges(messages):
    """the (start, end) index ranges of a chat history that apply_cutoff() keeps,
    leaving out the handoff summary it pins in front"""
    for i in range(len(messages) - 1, -1, -1):
        signal = _signal(messages[i])
        if signal == "SUMMARIZATION_CUTOFF":
            return [(_kept_start(messages, i), i), (i + 2, len(messages))]
        if signal == "MEETING_CUTOFF":
            return [(i + 1, len(messages))]
    return [(0, len(messages))]


def apply_cutoff(messages):
    """
    unified last-cutoff-wins rule for chat history: find the last message marked
    with a cutoff signal and drop everything before it.

    - SUMMARIZATION_CUTOFF: the message right after it is the handoff summary.
      it comes back as a user message marked `_metadata.summary`, so trimming can
      pin it at the front (upstream's summary_ref). a missing or empty summary is
      ignored, as upstream does. fork: a cutoff with `keep` set keeps that many of
      the messages before it word for word, right after the summary (the newest
      turns when it was made).
    - MEETING_CUTOFF: meeting boundary - the new meeting's context starts fresh,
      no prompt is injected.

    the cutoff message itself is a signal message and gets stripped from the
    context by the caller's signal filter, so it never reaches the model.
    """
    for i in range(len(messages) - 1, -1, -1):
        signal = _signal(messages[i])
        if signal == "SUMMARIZATION_CUTOFF":
            kept = messages[_kept_start(messages, i):i]
            summary_content = messages[i + 1].get("content") if i + 1 < len(messages) else None
            if isinstance(summary_content, str) and summary_content.strip():
                summary_ref = {"role": "user", "content": summary_content, "_metadata": {"summary": True}}
                return [summary_ref] + kept + messages[i + 2:]
            return kept + messages[i + 2:]
        if signal == "MEETING_CUTOFF":
            return messages[i + 1:]

    return messages


def shortened_tool_results(messages, through=0):
    """fork: indices of the tool results in a chat history that the AI is sent
    shortened: long ones from turns before the newest one, except the newest few of
    those, and only before `through` (the chat's shorten_through, moved on in batches by
    Context._shorten_batch). the newest turn's results stay whole, so a task in progress
    keeps what it read. only results the AI is sent at all count (apply_cutoff drops the
    rest). off with core.shorten_old_tool_results"""
    if not core.config.get("core", "shorten_old_tool_results"):
        return set()

    current_turn = next((i for i in range(len(messages) - 1, -1, -1) if is_turn_start(messages[i])), -1)
    earlier = [
        i
        for start, end in context_ranges(messages)
        for i in range(start, min(end, current_turn))
        if messages[i].get("role") == "tool"
    ]
    older = earlier[:-TOOL_RESULTS_KEPT_WHOLE] if len(earlier) > TOOL_RESULTS_KEPT_WHOLE else []
    return {
        i for i in older
        if i < through
        and isinstance(messages[i].get("content"), str) and len(messages[i]["content"]) > SHORTEN_TOOL_RESULTS_OVER
    }


def shorten_tool_result(content):
    """the start of a long tool result, with a note saying how much was left out"""
    left_out = len(content) - SHORTENED_TOOL_RESULT_CHARS
    return (
        content[:SHORTENED_TOOL_RESULT_CHARS]
        + f"\n[... older tool result shortened: {left_out} more characters not shown."
        " Run the tool again if you need them.]"
    )


def is_turn_start(message):
    """a user message that starts a turn (not a command, signal, ghost or hidden message)"""
    if message.get("role") != "user":
        return False
    metadata = message.get("_metadata") or {}
    return not (metadata.get("is_cmd") or metadata.get("signal") or metadata.get("ghost") or metadata.get("hide"))


def strip_earlier_loop_reasoning(messages):
    """messages with the reasoning taken off the tool-call messages of finished agentic
    loops: those before the newest user message. the loop in progress keeps its own.

    fork: upstream strips everything before a marker that is set once a loop ends. here
    each run has its own execution, which starts the marker at -1 and drops what the run
    set, so every request stripped messages[:-1], the loop in progress included: after
    each tool result the model lost the thinking behind its calls. the marker also
    counted the whole history, not this list (cut at the last summary, ghosts removed).
    found from the list itself, as chat templates do ("after the last user query").

    fork: a scheduled run's follow-up message (_metadata.approval_followup: the user
    answered a request for their OK) carries on the loop that asked, so it isn't a new
    boundary: the parked loop keeps its reasoning and the request's start stays the same
    as the parked run's (a prompt-caching server reuses it)"""
    loop_start = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"
                       and not (messages[i].get("_metadata") or {}).get("approval_followup")), 0)
    return [
        {k: v for k, v in m.items() if k != "reasoning_content"}
        if i < loop_start and "tool_calls" in m else m
        for i, m in enumerate(messages)
    ]


def tool_images(message):
    """fork: the images a tool result carries: [{"name", "url"}] ("url" a data: URL).
    toolcalls.py keeps them in the tool message's _metadata, never in its text"""
    if message.get("role") != "tool":
        return []
    images = (message.get("_metadata") or {}).get("images")
    return [i for i in images if isinstance(i, dict) and i.get("url")] if isinstance(images, list) else []


def with_tool_images(messages):
    """fork: messages with a user message after each run of tool results that returned
    images, holding those images. APIs only take images in user messages, and a tool
    message must follow its call directly, so the images wait for the run to end. only
    what's sent to the AI changes: the stored history has no such message"""
    result, pending = [], []
    for message in messages:
        if pending and message.get("role") != "tool":
            result.append(_tool_images_message(pending))
            pending = []
        result.append(message)
        pending += tool_images(message)
    if pending:
        result.append(_tool_images_message(pending))
    return result


def _tool_images_message(images):
    names = ", ".join(str(i.get("name") or "image") for i in images)
    return {"role": "user", "content": [
        {"type": "text", "text": f"[The images your tool calls opened: {names}]"},
        *({"type": "image_url", "image_url": {"url": i["url"]}} for i in images),
    ]}


def is_summary(message):
    """whether a context message is the pinned handoff summary made by apply_cutoff()"""
    return bool((message.get("_metadata") or {}).get("summary"))


class ExecutionContext:
    """Per-run state that temporarily overrides the channel's view state."""

    def __init__(self, chat=None, channel=None, username=None, sid=None, run_id=None,
                 chat_id=None, messages=None, cancel_token=None, blocked_modules=None, approvals=None):
        self.run_id = run_id
        # modules whose tools this run can't load or call (the admin's `block` in a
        # scheduled run's approval policy)
        self.blocked_modules = {str(m).lower() for m in (blocked_modules or [])}
        # fork: a scheduled run's approval policy (core.scheduler.RunPolicy): which calls
        # wait for the user's OK. None everywhere else, so normal chats never ask
        self.approvals = approvals
        self.username = username
        self.sid = sid
        self.chat = chat
        self.channel = channel
        self.chat_id = chat_id if chat_id is not None else (chat.get("id") if chat else None)
        self.messages = messages
        self.cancel_token = cancel_token
        self.tool_state = {
            "name": None,
            "raw_args": "",
            "keys_state": {},
        }
        self.active_tools = []
        self.active_names = []
        self.active = True


def get_execution(channel=None, chat=None):
    """Return the current execution only while it belongs to the given owner.

    Identity checks (not usernames) keep anonymous WebUI runs from capturing a
    CLI chat, and inactive executions fall back to view state in tasks that
    outlive their run.
    """
    execution = core.current_execution.get()
    if execution is None or not execution.active:
        return None
    if channel is not None and execution.channel is not channel:
        return None
    if chat is not None and execution.chat is not chat:
        return None
    if execution.chat is not None and execution.chat_id is not None:
        find_index = getattr(execution.chat, "_find_index", None)
        if find_index is not None and find_index(execution.chat_id) is None:
            return None
    return execution


class Context:
    # special message type (not intended to be added to context) that
    # will cause context.get() to cut off messages before this cutoff point
    SUMMARIZATION_CUTOFF = {"_metadata": {"signal": "SUMMARIZATION_CUTOFF"}}

    # meeting boundary marker: cuts everything before it out of the LLM context
    # so each meeting in a meeting-room chat only sees its own transcript
    MEETING_CUTOFF = {"_metadata": {"signal": "MEETING_CUTOFF"}}

    def __init__(self, channel, username=None):
        self.channel = channel
        self.model_name = None
        self.using_api_token_data = False
        self.token_encoding = None
        # fork: ids of the chats being compressed. upstream keeps one flag, but one
        # context here runs several chats at once (per-chat WebUI runs)
        self._compressing = set()

        # View-state fallback. The active execution (if any) overrides it.
        self._cancel_token = None

        # UI-agnostic chat history system - save/load context windows from save file!
        self.chat = core.chat.Chat(self.channel, username=username)

    @property
    def cancel_token(self):
        execution = get_execution(channel=self.channel)
        if execution is not None:
            return execution.cancel_token
        return self._cancel_token

    @cancel_token.setter
    def cancel_token(self, value):
        execution = get_execution(channel=self.channel)
        if execution is not None:
            execution.cancel_token = value
        else:
            self._cancel_token = value

    async def _prepare(self, system_prompt=True, end_prompt=True, history=True, prevent_recursion=False,
                       history_end=None, new_turn=False):
        """
        builds and preprocesses the three context components (system prompt,
        message history, end prompt) without trimming them for token count.
        used by both get() and get_size() so that the expensive preprocessing
        (module prompts, history filtering) only runs once per call.

        history_end: only the chat history before this index (compress() summarizes
        the part before the turns it keeps)
        """
        if not self.channel.manager.API.connected:
            # attempt to connect
            result = await self.channel.manager.API.connect()
            if result is not True:
                self.channel.log("api", str(result))
                return result

        # Configuration
        max_messages = int(core.config.get("api").get("max_messages", 200))
        max_tokens = int(core.config.get("api").get("max_context", 16768))
        system_role = "system" if not self.channel.manager.API.supports_developer_role else "developer"
        dev_role = "developer" if self.channel.manager.API.supports_developer_role else "user"

        # 1. Prepare Components
        system_msg = []
        content = None
        if system_prompt:
            content = None
            try:
                # upstream 3bfb1004: frozen, so tool calls don't change it mid-chat
                content = await self.chat.get_system_prompt(new_turn=new_turn)
            except Exception as e:
                self.channel.log_error("Error while getting system prompt", e)

            if content:
                system_msg = [{"role": system_role, "content": content}]

        messages = []
        if history:
            # Get history from the chat (the full, untrimmed version)
            # create a shallow copy of it by doing a list comprehension
            raw = await self.chat.messages.get()
            messages = [dict(msg) for msg in raw[:history_end]]

            # fork: long tool results the AI already read are sent shortened. picked from
            # the whole history, so a history_end slice shortens the same ones. more of
            # them only at a turn's first request, in a batch (_shorten_batch)
            through = self._shorten_through(raw)
            if new_turn:
                through = await self._shorten_batch(raw, through)
            for i in shortened_tool_results(raw, through):
                if i < len(messages):
                    messages[i]["content"] = shorten_tool_result(messages[i]["content"])

            # we need to support chat summarization without losing the user-facing end of chat history
            # so that we can cut context without actually losing our logs..

            # so, i'm using a special entry in the messages array that serves as a cutoff point
            # from which to actually return the chat history

            # find the last occurence of it and return only the messages from that point onward
            messages = apply_cutoff(messages)

            # Remove ghost messages and signal messages from history
            messages = [msg for msg in messages if not msg.get("_metadata", {}).get("ghost") and not msg.get("_metadata", {}).get("signal")]

            # Strip invalid assistant messages (those without content or tool calls)
            messages = [
                msg for msg in messages
                if not (msg.get("role") == "assistant" and not msg.get("content") and not msg.get("tool_calls"))
            ]

            # If disabled, remove reasoning from all prior messages
            if not core.config.get("model", "keep_reasoning_in_context"):
                messages = [{k: v for k, v in m.items() if k != "reasoning_content"} for m in messages]

            if core.config.get("model", "only_preserve_reasoning_for_current_agentic_loop"):
                # TODO: i really need to make a more user friendly UI for core settings, that matches the UX of module/channel settings...
                # that name is ridiculous

                # strip reasoning from tool calls prior to the current agentic loop
                messages = strip_earlier_loop_reasoning(messages)

            # Apply max_messages limit to history first
            if len(messages) > max_messages:
                if is_summary(messages[0]):
                    # keep the pinned summary at the front ([-0:] would keep everything)
                    keep = max(max_messages - 1, 0)
                    messages = messages[:1] + (messages[1:][-keep:] if keep else [])
                else:
                    messages = messages[-max_messages:]

            # upstream d4a17af4: images and audio in earlier messages are kept. stripping
            # them from all but the last message lost a chat's image as soon as the AI
            # made a tool call, since its message was no longer the last one

            # fork: images a tool returned (Module.result(images=...)) follow its results
            messages = with_tool_images(messages)

        end_msg = []
        if end_prompt:
            histend = await self.channel.manager.get_end_prompt(prevent_recursion=prevent_recursion)
            if histend:
                end_msg = [{"role": dev_role, "content": histend}]

        # now we inject anything modules want to inject into the user messages
        for message in messages:
            metadata = message.get("_metadata")
            if not metadata:
                continue

            if metadata.get("injection"):
                if message.get("role") == "user":
                    content = message.get("content")
                    if content and isinstance(content, str):
                        message["content"] += f"\n\n{metadata['injection']}"

            # hidden note about where a message's attachments were saved (e.g. into
            # a site's media folder). it only ever exists on messages with files,
            # whose content is a block list - build a new list so the stored
            # message isn't mutated
            if metadata.get("attachment_note") and message.get("role") == "user":
                content = message.get("content")
                note = metadata["attachment_note"]
                if isinstance(content, list):
                    message["content"] = content + [{"type": "text", "text": note}]
                elif isinstance(content, str):
                    message["content"] = f"{content}\n\n{note}" if content else note

        # the handoff summary (if any) stays first: no filter above drops a user
        # message and turn-order spacers only go after it, so trimming keeps index 0
        pinned = 1 if messages and is_summary(messages[0]) else 0

        # remove any non-standard (metadata) fields from the messages
        # so that we can cleanly send it to the API
        # we cant just remove only the _metadata field because old chat history used to use metadata fields
        # straight on the message object itself without containing it into a _metadata array,
        # so we need to be aggressive here
        approved_keys = ["role", "content", "reasoning_content", "tool_calls", "tool_call_id", "function_call", "tool"]
        messages = [{k: v for k, v in msg.items() if k in approved_keys} for msg in messages]

        # enforce correct turn order
        # system -> user -> assistant -> user -> assistant -> ...
        # assistant -> tool -> assistant is VALID (tool use flow)
        # assistant -> assistant is INVALID (needs spacer)
        if messages:
            enforced_messages = []
            for msg in messages:
                if enforced_messages:
                    last_role = enforced_messages[-1].get("role")
                    current_role = msg.get("role")

                    # assistant -> assistant: insert user spacer
                    if last_role == "assistant" and current_role == "assistant":
                        enforced_messages.append({"role": "user", "content": " "})
                    # user -> user: insert assistant spacer
                    elif last_role == "user" and current_role == "user":
                        enforced_messages.append({"role": "assistant", "content": " "})
                    # tool -> user: insert assistant spacer (tool result without assistant response)
                    elif last_role == "tool" and current_role == "user":
                        enforced_messages.append({"role": "assistant", "content": " "})
                    # user -> tool: insert assistant spacer (tool call without tool result)
                    elif last_role == "user" and current_role == "tool":
                        enforced_messages.append({"role": "assistant", "content": " "})

                enforced_messages.append(msg)

            messages = enforced_messages

        return {
            "system_msg": system_msg,
            "messages": messages,
            "end_msg": end_msg,
            "pinned": pinned,
        }

    @staticmethod
    def _clean_msg_for_tokens(msg):
        """Strip multimodal media content when estimating tokens, matching count_tokens() behavior"""
        content = msg.get("content")
        if isinstance(content, list):
            return {
                **msg,
                "content": [item for item in content if isinstance(item, dict) and item.get("type") == "text"]
            }
        return msg

    @classmethod
    def _json_length(cls, data) -> int:
        """exact json.dumps() length of any data, matching count_tokens()'s representation"""
        if isinstance(data, dict):
            return len(json.dumps(cls._clean_msg_for_tokens(data)))
        return len(json.dumps(data))

    def _message_token_lengths(self, messages) -> list:
        """per-message json string lengths, equivalent to how count_tokens() serializes a list"""
        return [len(json.dumps(self._clean_msg_for_tokens(msg))) for msg in messages]
    def _chunk_tokens(self, lengths, start, system_msg, end_msg, tool_tokens, reserved_tokens=0, head=0) -> int:
        """token count of system_msg + messages[:head] + messages[start:] + end_msg,
        using the exact same arithmetic count_tokens() would produce (json.dumps length // 4).
        head is the pinned summary (0 or 1 messages), which trimming never removes.

        json.dumps of the flat combined list is "[" + items joined with ", " + "]",
        so its length is exactly: 2 + sum of each *item's* length + 2 * (n - 1).
        """
        n = len(lengths)
        start = max(start, head)
        sys_len = Context._json_length(system_msg[0]) if system_msg else 0
        end_len = Context._json_length(end_msg[0]) if end_msg else 0
        total_items = len(system_msg) + head + (n - start) + len(end_msg)
        separator_len = 2 * max(total_items - 1, 0)
        history_len = sum(lengths[:head]) + sum(lengths[start:])
        return (2 + sys_len + end_len + history_len + separator_len) // 4 + tool_tokens + reserved_tokens

    def _trim_start(self, messages, lengths, system_msg, end_msg, tool_tokens, max_tokens, head=0):
        """index of the first message to keep after the pinned head so the context fits
        in 95% of max_tokens, or None when it already fits. the last user message is
        reserved so it always fits"""
        effective_max_tokens = int(max_tokens * 0.95)
        if not messages:
            return None, 0
        if self._chunk_tokens(lengths, 0, system_msg, end_msg, tool_tokens, head=head) <= effective_max_tokens:
            return None, 0

        # Reserve tokens for the last user message so it always fits
        reserved_tokens = 0
        if messages[-1].get("role") == "user":
            # count_tokens([messages[-1]]) == (len(json.dumps([msg])) // 4)
            reserved_tokens = (lengths[-1] + 2) // 4

        # Binary search: find the minimum number of messages to remove after the pinned head
        lo, hi = head, len(messages)
        best_trim = len(messages)  # worst case: remove everything after the summary

        while lo <= hi:
            mid = (lo + hi) // 2
            tokens = self._chunk_tokens(lengths, mid, system_msg, end_msg, tool_tokens, reserved_tokens, head=head)

            if tokens <= effective_max_tokens:
                best_trim = mid
                hi = mid - 1
            else:
                lo = mid + 1

        return best_trim, reserved_tokens

    async def get(self, system_prompt=True, end_prompt=True, history=True, prevent_recursion=False, trim=True,
                  history_end=None, new_turn=False):
        """
        builds the full context window using system prompt + message history + end prompt
        to the API, we send this full context.

        to frontend channels, we send only the message history part of the context (context.chat.messages.get()),
        without the system prompt and without the modifications we do to it such as the endprompt.

        context must ALWAYS follow this strict turn order: system->user->assistant->user->assistant->user->...

        trim=False skips trimming entirely, so is_over_threshold() can measure raw fullness.
        history_end: see _prepare()
        """
        # Configuration
        max_tokens = int(core.config.get("api").get("max_context", 16768))

        # new_turn: a turn's first request, which builds the system prompt (Chat.get_system_prompt)
        parts = await self._prepare(system_prompt, end_prompt, history, prevent_recursion, history_end=history_end,
                                    new_turn=new_turn)
        if not isinstance(parts, dict):
            # API connect failed; pass the error object through like the original code did
            return parts

        system_msg = parts["system_msg"]
        messages = parts["messages"]
        end_msg = parts["end_msg"]
        head = parts.get("pinned", 0)

        # 2. Build and Trim Context
        # We combine them to check the total token count

        # Count tool tokens separately (tools are passed as a separate API parameter, not as messages)
        tool_tokens = 0
        if self.channel.manager.tools:
            tool_tokens = await self.count_tokens(self.channel.manager.tools)

        # exact per-message json lengths so the trim search doesn't re-serialize
        # the whole context on every iteration
        lengths = self._message_token_lengths(messages)

        # Calculate current token count (includes tools + context)
        current_tokens = self._chunk_tokens(lengths, 0, system_msg, end_msg, tool_tokens)

        # If we are over the limit (95%, a small buffer), trim the history (the middle part).
        # We don't trim the system prompt, the pinned summary or the end prompt as they are essential.
        # Use binary search to find the optimal trim point efficiently.
        if trim:
            best_trim, reserved_tokens = self._trim_start(
                messages, lengths, system_msg, end_msg, tool_tokens, max_tokens, head=head
            )
            if best_trim is not None:
                messages = messages[:head] + messages[best_trim:]
                lengths = lengths[:head] + lengths[best_trim:]

                # recompute the token count with the trimmed context, like the original
                current_tokens = self._chunk_tokens(lengths, 0, system_msg, end_msg, tool_tokens, reserved_tokens)

        full_context = system_msg + messages + end_msg

        # If we are STILL over the limit even with empty history,
        # the system prompt + end prompt alone exceed the limit, or a single message is too large.
        if trim and current_tokens > max_tokens:
            await self.channel.push(
                f"Your system prompt of {current_tokens} tokens somehow exceeds the maximum context size of {max_tokens}! Please set a larger context size. Or disable some modules, disable system prompt insertion across modules, do whatever you can to reduce token size."
            )

            # immediately disconnect so we don't spam the API
            await self.channel.manager.API.disconnect()

            return None

        return full_context

    async def is_over_threshold(self):
        if not core.config.get("model", "automatically_compress_context"):
            return False

        max_tokens = int(core.config.get("api", "max_context") or 0)
        if max_tokens <= 0:
            return False

        threshold = float(core.config.get("model", "context_compression_threshold") or 0)
        if threshold <= 0:
            return False

        # upstream: the API's measurement plus what was added since, so the threshold and
        # the context ring read the same number
        used_tokens = await self.measured_tokens()
        if used_tokens is None:
            # fork: without one, the estimate of the untrimmed context (upstream estimates
            # the trimmed one, which could never pass a threshold above the 95% trim point)
            context = await self.get(trim=False)
            if not isinstance(context, list) or not context:
                return False
            used_tokens = await self.count_tokens(context)
            if self.channel.manager.tools:
                used_tokens += await self.count_tokens(self.channel.manager.tools)

        used_ratio = used_tokens / max_tokens

        return used_ratio >= threshold

    async def get_latest_summary(self):
        """returns the newest handoff summary in this chat, or None if never compacted"""
        messages = await self.chat.messages.get()
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("_metadata", {}).get("signal") == "SUMMARIZATION_CUTOFF":
                if i + 1 < len(messages):
                    return messages[i + 1].get("content")
                return None
        return None

    def _find_active_request(self, messages):
        """(index, text) of the user's request still being worked on: the newest real user
        message, unless a final assistant reply (no tool calls) already answered it.
        (None, None) without one.
        fork: upstream always quotes the newest user message, so a chat compressed between
        turns (or by /compress) summarized its answered request as pending"""
        for i in range(len(messages) - 1, -1, -1):
            msg = messages[i]
            meta = msg.get("_metadata", {})
            if meta.get("is_cmd") or meta.get("signal") or meta.get("ghost"):
                continue
            if msg.get("role") == "assistant" and msg.get("content") and not msg.get("tool_calls"):
                return None, None
            if msg.get("role") == "user":
                return i, self.channel._extract_content(msg)
        return None, None

    def _history_view(self, messages, start, shortened):
        """messages[start:] as the AI is sent them, for estimating their size"""
        view = []
        for i in range(start, len(messages)):
            metadata = messages[i].get("_metadata") or {}
            if metadata.get("ghost") or metadata.get("signal"):
                continue
            message = {k: v for k, v in messages[i].items() if k != "_metadata"}
            if i in shortened:
                message["content"] = shorten_tool_result(message["content"])
            view.append(message)
        return view

    async def _kept_turns_start(self, messages):
        """fork: index of the first message compress() keeps word for word: the start of
        the newest core.context_compression_keep_turns turns, as many as fit in
        KEPT_TURNS_SHARE of the context. None keeps nothing. the oldest turn since the
        last cutoff is always summarized, so the summary covers something new"""
        turns = int(core.config.get("core", "context_compression_keep_turns") or 0)
        max_tokens = int(core.config.get("api", "max_context") or 0)
        if turns <= 0 or max_tokens <= 0:
            return None

        starts = [i for i in range(cutoff_start(messages), len(messages)) if is_turn_start(messages[i])]
        shortened = shortened_tool_results(messages, self._shorten_through(messages))
        budget = max_tokens * KEPT_TURNS_SHARE
        kept_from = None
        for start in list(reversed(starts[1:]))[:turns]:
            if await self.count_tokens(self._history_view(messages, start, shortened)) > budget:
                break
            kept_from = start
        return kept_from

    async def _run_before_compress_hooks(self, chat_id, messages, chat_index):
        """let modules act on a chat's history before it is compressed (see
        Module.on_before_compress). they get the run's cancel token, so a stop ends them"""
        metadata = {}
        if chat_index is not None:
            metadata = dict(self.chat.data[chat_index].get("metadata") or {})
        modules = getattr(self.channel.manager, "modules", None) or {}
        for module_name, module in modules.items():
            if not hasattr(module, "on_before_compress"):
                continue
            try:
                await module.on_before_compress(chat_id, list(messages), metadata, cancel_token=self.cancel_token)
            except Exception as e:
                self.channel.log("module error", f"{module_name}: in on_before_compress(): {core.detail_error(e)}")

    async def compress(self, active_request=None):
        """compress context using the special summarization cutoff signal (reversible non-destructive compression)

        active_request: the request to quote verbatim. Messages.add() passes the user
        message about to be added; otherwise it is found in the history"""

        chat = self.chat
        # fork: the run's own history (an execution's chat, or the one a command targets)
        history = chat.messages
        chat_id = getattr(history, "chat_id", None)

        # Messages.add() and toolcall_manager.process() both call this function,
        # so this is a guard that prevents compress() from being called recursively
        # where it shouldn't
        if chat_id in self._compressing:
            return False

        self._compressing.add(chat_id)
        # upstream 1b30248b: compressing rebuilds the context anyway, so the system
        # prompt is built anew too
        chat.forget_system_prompt(chat_id)
        try:
            chat_index = chat._find_index(chat_id) if chat_id else None

            # fork: token_threshold reads this cached value when building the end prompt.
            # reset it first so the old warning is not sent with the summarization
            # request (and does not make the recount look over-limit again)
            if chat_index is not None:
                chat.set_token_usage(0, index=chat_index)

            raw = list(await history.get())

            # fork: modules get the history first (the memory module learns from it, so
            # what the summary leaves out is still in long-term memory)
            await self._run_before_compress_hooks(chat_id, raw, chat_index)
            # stopped while the hooks ran: no summary request
            if self.channel.manager.API._cancelled(self.cancel_token):
                return False

            # fork: the newest turns stay word for word after the summary
            kept_from = await self._kept_turns_start(raw)

            # if this chat was compacted before, its summary is merged into rather than re-summarized
            prev_summary = await self.get_latest_summary()

            compress_prompt = """
[SYSTEM INSTRUCTION]
Compress the conversation so far into a handoff summary for a brand-new session with zero other context. A fresh instance reading ONLY this summary must continue seamlessly.

Format (markdown, no preamble, no closing remarks):

1. STATE - 1-3 sentences: what's in flight right now, status, open questions.
2. REQUESTS → OUTCOMES - one bullet per user request: "request: outcome". Merge similar exchanges into one bullet. Telegraphic style (no full sentences, no articles where droppable).
3. FACTS - only specifics needed to continue: exact quoted values (paths, names, IDs, commands, dates, error strings), decisions, preferences learned THIS session. Omit anything already inferable from the system prompt.
4. TOOLS - only calls whose results still matter for continuing: "tool(args-key): result". Omit routine/obsolete calls entirely.
5. NEXT - explicit remaining actions as imperative bullets. Write "none" if done.

Hard rules:
- Brevity beats completeness EXCEPT for exact values (paths, IDs, names, quotes) - those must be verbatim.
- Target: smallest summary that loses no actionable information. If a detail wouldn't change what you do next, cut it.
- No filler ("the user asked whether...", "it was decided that..."). Use fragments.
- NEVER restate identity, memories, tools, scheduler, or anything from the system prompt.
- Never invent or guess details not present in the history.
- No meta-commentary about summarizing. Output the summary only.
""".strip()  # noqa: E501

            # merge the previous summary with the new one
            # by repeating the summary in the request,
            # since some models won't be good at seeing the previous summary at
            # the very start of context
            if prev_summary:
                compress_prompt += (
                    "\n\nPREVIOUS HANDOFF SUMMARY\n"
                    "This conversation was compacted before. Your previous handoff summary is quoted below. Merge it into your output:\n"
                    "- Move finished NEXT items into REQUESTS -> OUTCOMES.\n"
                    "- Replace STATE with the current status based on the newest messages.\n"
                    "- Carry over all FACTS and exact values (paths, IDs, names, quotes) unless a newer message contradicts them.\n"
                    "- Delete entries invalidated by newer messages.\n"
                    "Output ONE unified summary in the same format - never a diff, never mention this section.\n\n"
                    '"""\n' + prev_summary + '\n"""'
                )

            # get the user's active request and pin it in the compaction request
            if active_request is None:
                request_index, active_request = self._find_active_request(raw)
                # fork: a request in the kept turns stays in the context word for word
                if request_index is not None and kept_from is not None and request_index >= kept_from:
                    active_request = None

            if isinstance(active_request, str) and active_request.strip():
                compress_prompt += f'\n\nThe user\'s active request is the message below. Before the numbered sections, output a line "ACTIVE USER REQUEST:" followed by this message quoted verbatim. Do NOT paraphrase it.\n"""\n{active_request}\n"""'  # noqa: E501

            if kept_from is not None:
                compress_prompt += (
                    "\n\nThe newest part of the conversation is not shown above: it stays in the context"
                    " word for word right after your summary. Summarize only what is shown, and never"
                    " call a detail missing or unknown because it isn't shown."
                )

            # fork: only the part before the kept turns is summarized
            compress_context = await self.get(end_prompt=False, history_end=kept_from)
            if not isinstance(compress_context, list):
                return False

            # fork: no push_stream here, so the summary is requested in one piece (no tools)
            # and shows up in the chat once it's added below
            response = await self.channel.manager.API.send(
                compress_context + [{"role": "user", "content": compress_prompt}],
                use_tools=False,
                cancel_token=self.cancel_token,
            )
            if not isinstance(response, dict):
                self.channel.log("context", f"Compression failed: {response or 'no response from AI'}")
                return False

            # validate the result
            content = response.get("content")
            if not isinstance(content, str) or not content.strip():
                # if the AI somehow decided not to output any final content,
                # we first fall back to the reasoning. and if we can't do that...
                # the compaction has basically failed
                reasoning = response.get("reasoning_content")
                if isinstance(reasoning, str) and reasoning.strip():
                    content = reasoning
                else:
                    self.channel.log("context", "Compression failed: the AI returned a blank summary")
                    return False

            summary = {"role": "assistant", "content": content}
            if response.get("reasoning_content") and content != response.get("reasoning_content"):
                summary["reasoning_content"] = response["reasoning_content"]

            # add special cutoff message that gets handled by the context manager.
            # fork: `keep` is how many of the messages before it stay in the context
            # (apply_cutoff), counted now, as the cutoff lands right after them
            cutoff = self.SUMMARIZATION_CUTOFF
            keep = 0
            if kept_from is not None:
                keep = len(await history.get()) - kept_from
                cutoff = {"_metadata": {"signal": "SUMMARIZATION_CUTOFF", "keep": keep}}
            await history.add(cutoff)
            self.channel.log("context", f"Compressed chat {chat_id}, keeping its newest {keep} messages")

            # add AI's summarization
            await history.add(summary)

            # the API measurement described the history that was just cut off (upstream
            # drops it). fork: store an estimate of the compressed context instead of 0, with
            # no mark so it is never read as a measurement, for token_threshold
            if chat_index is not None:
                chat.set_token_usage(await self.get_total_tokens(), index=chat_index)
            self.using_api_token_data = False

            return summary
        except Exception as e:
            self.channel.log_error("Compression failed", e)
            return False
        finally:
            self._compressing.discard(chat_id)

    async def get_size(self):
        """basically just a fancy display of current token use, used by the `/status` command, and can optionally be used by other parts of the framework"""

        parts = await self._prepare(system_prompt=True, end_prompt=True, history=True)
        if not isinstance(parts, dict):
            return {}

        system_msg = parts["system_msg"]
        messages = parts["messages"]
        end_msg = parts["end_msg"]
        head = parts.get("pinned", 0)

        max_tokens = int(core.config.get("api").get("max_context", 16768))
        tool_tokens = await self.count_tokens(self.channel.manager.tools) if self.channel.manager.tools else 0

        # use the same trimming logic as get() so the history bucket reflects
        # what would actually be sent to the API (this always left tools out of the search)
        lengths = self._message_token_lengths(messages)
        best_trim, _reserved = self._trim_start(messages, lengths, system_msg, end_msg, 0, max_tokens, head=head)
        if best_trim is not None:
            messages = messages[:head] + messages[best_trim:]
            lengths = lengths[:head] + lengths[best_trim:]

        sysprompt_size_tokens = await self.count_tokens(system_msg)
        sysprompt_size_words = len(str(system_msg).split())

        message_hist_size_tokens = await self.count_tokens(messages)
        message_hist_size_words = len(str(messages).split())

        histend_size_tokens = await self.count_tokens(end_msg)
        histend_size_words = len(str(end_msg).split()) if end_msg else 0

        tool_array_size_tokens = tool_tokens
        tool_array_size_words = len(str(self.channel.manager.tools).split())

        # get amount of tools active
        tools_amount = len(self.channel.manager.tools)

        combined_size_words = tool_array_size_words + sysprompt_size_words + message_hist_size_words + histend_size_words

        token_usage = tool_tokens + self._chunk_tokens(lengths, 0, system_msg, end_msg, 0)

        return {
            "system prompt size": f"{sysprompt_size_tokens} tokens | {sysprompt_size_words} words",
            "tools": f"{tools_amount} tools active | {tool_array_size_tokens} tokens | {tool_array_size_words} words",
            "message history size": f"{message_hist_size_tokens} tokens | {message_hist_size_words} words",
            "end prompt size": f"{histend_size_tokens} tokens | {histend_size_words} words",
            "total size": f"{token_usage} tokens | {combined_size_words} words",
        }

    def _count_text_tokens(self, text: str) -> int:
        """does the actual token-counting by counting characters"""

        if not text:
            return 0

        # 1 token is roughly 4 characters for most English text
        return len(text) // 4

    def _usage_index(self):
        """the chat entry this run's history belongs to (an execution's chat, or the view's)"""
        chat_id = getattr(self.chat.messages, "chat_id", None)
        return self.chat._find_index(chat_id) if chat_id else None

    def _shorten_through(self, messages):
        """fork: the running chat's shorten_through (see shortened_tool_results), at most
        its history's length (messages deleted since, /clear)"""
        index = self._usage_index()
        if index is None:
            return 0
        return min(int(self.chat.data[index].get("shorten_through") or 0), len(messages))

    async def _shorten_batch(self, messages, through):
        """fork, at a turn's first request: shorten the long older tool results waiting
        past `through` in one batch, once the context passes SHORTEN_FROM_SHARE of
        api.max_context and they'd save SHORTEN_MIN_CHARS. -> the chat's new mark.
        each change to an earlier message costs the server's cache from there on, so
        this happens now and then, not a little every turn"""
        index = self._usage_index()
        if index is None:
            return through
        if int(self.chat.data[index].get("shorten_through") or 0) > len(messages):
            self.chat.set_shorten_through(through, index=index)  # messages were deleted
        waiting = [i for i in shortened_tool_results(messages, len(messages)) if i >= through]
        saved = sum(len(messages[i]["content"]) - SHORTENED_TOOL_RESULT_CHARS for i in waiting)
        max_tokens = int(core.config.get("api", "max_context") or 0)
        if not waiting or saved < SHORTEN_MIN_CHARS or max_tokens <= 0:
            return through
        used = await self.measured_tokens()
        if used is None or used < max_tokens * SHORTEN_FROM_SHARE:
            return through
        through = max(waiting) + 1
        self.chat.set_shorten_through(through, index=index)
        return through

    async def record_api_usage(self, num_tokens):
        """caches the API's real prompt token count as the single source of truth,
        along with a mark of how many messages were included in that measurement"""
        # copied from upstream at c1f5a135. fork: the run's own chat entry, not Chat.current
        index = self._usage_index()
        if index is None or not isinstance(num_tokens, int) or num_tokens <= 0:
            return

        messages = await self.chat.messages.get()
        # fork: with the shortening mark it was measured with (measured_tokens)
        self.chat.set_token_usage(num_tokens, mark=len(messages), index=index,
                                  through=self._shorten_through(messages))
        self.using_api_token_data = True

    async def measured_tokens(self, chat_data=None, messages=None):
        """the API's last measurement of this chat plus an estimate of what was added
        since, or None without a usable one. chat_data and messages default to the
        run's chat (the WebUI passes another chat's to show its size)"""
        if chat_data is None:
            index = self._usage_index()
            if index is None:
                return None
            chat_data = self.chat.data[index]
        if messages is None:
            messages = await self.chat.messages.get()

        api_base = int(chat_data.get("token_usage") or 0)
        mark = int(chat_data.get("token_usage_mark") or 0)

        # mark > 0 gate: only a real API measurement sets it (new() and compress() store
        # a raw estimate with mark 0, which must not be treated as a base). a mark past
        # the end means messages were deleted since
        if api_base <= 0 or mark <= 0 or mark > len(messages):
            return None

        # estimate only what landed after the API measured, on top of the real number.
        # strip _metadata since it's never sent to the API and would inflate the estimate
        # fork: as the AI is sent them, with older tool results shortened
        through = min(int(chat_data.get("shorten_through") or 0), len(messages))
        shortened = shortened_tool_results(messages, through)
        delta = 0
        if len(messages) > mark:
            delta = await self.count_tokens(self._history_view(messages, mark, shortened))

        # fork: measured results that have been shortened since (or no longer are)
        # only results the AI is sent: one before a cutoff was never in the measurement
        # with the mark in force then: a batch since (_shorten_batch) moved it
        measured_through = min(int(chat_data.get("token_usage_through") or 0), mark)
        measured_shortened = shortened_tool_results(messages[:mark], measured_through)
        sent = {i for start, end in context_ranges(messages) for i in range(start, end)}
        for i in shortened ^ measured_shortened:
            if i >= mark or i not in sent:
                continue
            content = messages[i]["content"]
            change = (len(json.dumps(content)) - len(json.dumps(shorten_tool_result(content)))) // 4
            delta += -change if i in shortened else change
        return max(api_base + delta, 0)

    async def get_total_tokens(self, context=None):
        """returns the total amount of tokens taken up by the prompt + the tools array.
        the API's reported count is the single source of truth; estimation is only
        used when no API figure exists, or for messages added after it was measured.
        context: an already built context to estimate from, instead of building it again"""

        measured = await self.measured_tokens()
        if measured is not None:
            return measured

        if context is None:
            context = await self.get()
        if not context:
            return 0

        num_tokens = await self.count_tokens(context)

        # add the total token count of the tools array
        if self.channel.manager.tools:
            num_tokens += await self.count_tokens(self.channel.manager.tools)

        return num_tokens

    async def count_tokens(self, data):
        """
        the function that gets called all over the framework to count the token usage of any data.
        converts the data into a json string, then uses _count_text_tokens() to do the actual counting
        """
        num_tokens = 0

        if isinstance(data, core.api.APIError):
            return 0

        try:
            if isinstance(data, list):
                # this is likely an array of messages

                # count only the text tokens, since API's exempt multimodal content from token limits,
                # and we auto remove all previous multimodal content from context when passing to the API,
                # sending only the current message's multimodal content (such as an image)

                cleaned_messages = [
                    {**msg, "content": [item for item in (msg.get("content") or []) if isinstance(item, dict) and item.get("type") == "text"]}
                    if isinstance(msg.get("content"), list)
                    else msg
                    for msg in data
                ]
                data_str = json.dumps(cleaned_messages)
            else:
                data_str = json.dumps(data)
        except Exception as e:
            raise Exception(f"Error while counting tokens: {core.detail_error(e)}")

        num_tokens = self._count_text_tokens(data_str)
        return num_tokens
