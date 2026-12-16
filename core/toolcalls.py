import core
import json
import json_repair
import asyncio
import copy


def split_tool_images(func_response):
    """fork: (the tool result without its images, the images). images are what
    Module.result(images=...) put under "_images": [{"name", "url"}]"""
    if not isinstance(func_response, dict) or "_images" not in func_response:
        return func_response, []
    func_response = dict(func_response)
    images = func_response.pop("_images") or []
    images = [i for i in images if isinstance(i, dict) and isinstance(i.get("url"), str)
              and i["url"].startswith("data:image/")]
    return func_response, images


class ToolcallManager:
    def __init__(self, channel):
        self.channel = channel

    def display_call(self, tool_data):
        """format a toolcalling response into a nice string for display to the user"""

        try:
            # a tools_call call shows as the tool it runs
            tool_data = core.tool_loader.display_tool_call(tool_data)
            if 'function' in tool_data:
                func_name = tool_data['function'].get('name', 'unknown')
                raw_args = tool_data['function'].get('arguments', '{}')
            else:
                return "🔧 Calling tool..."

            if isinstance(raw_args, str):
                try:
                    args_dict = json_repair.loads(raw_args)
                except Exception:
                    args_dict = {}
            elif isinstance(raw_args, dict):
                args_dict = raw_args
            else:
                args_dict = {}

            arg_strs = []
            for key, value in args_dict.items():
                value_str = str(value)
                if len(value_str) > 30:
                    value_str = value_str[:30] + ".."
                value_str = value_str.replace('"', "'")
                arg_strs.append(f'{key}="{value_str}"')

            return f"🔧 {func_name}({', '.join(arg_strs)})"
        except Exception as e:
            self.channel.log("toolcall", f"Error formatting tool call: {e}")
            return "🔧 Calling tool..."

    def _repair_tool_calls(self, tool_calls):
        repaired_tool_calls = []
        for tool_call in tool_calls:
            raw_args = tool_call['function']['arguments']

            if isinstance(raw_args, dict):
                modified_args = raw_args
            elif isinstance(raw_args, str):
                try:
                    modified_args = json_repair.loads(raw_args)
                except Exception as e:
                    self.channel.log("error", f"JSON repair failed: {e}")
                    modified_args = {}
            else:
                self.channel.log("error", f"unexpected arguments type: {type(raw_args)}")
                modified_args = {}

            if not isinstance(modified_args, dict):
                self.channel.log("error", f"Arguments not a dict: {modified_args}")
                modified_args = {}

            tool_call['function']['arguments'] = json.dumps(modified_args)
            repaired_tool_calls.append(tool_call)
        return repaired_tool_calls

    async def _repair_toolcall_token(self, token):
        repaired_tool_calls = []
        tool_calls = token.get("tool_calls")

        if tool_calls:
            repaired_tool_calls = self._repair_tool_calls(copy.deepcopy(tool_calls))
            repaired_token = token.copy()
            repaired_token["tool_calls"] = repaired_tool_calls
            return repaired_token
        else:
            return token

    async def _build_recursive_request(self, token, final_content="", final_reasoning=""):
        repaired_token = await self._repair_toolcall_token(token)

        toolcall_request = {"role": "assistant"}
        if final_content:
            toolcall_request["content"] = "".join(final_content)
        if final_reasoning:
            toolcall_request["reasoning_content"] = "".join(final_reasoning)

        toolcall_request["tool_calls"] = repaired_token.get("tool_calls")

        return toolcall_request

    async def process(self, assistant_message, push=False):
        """
        process tool calls from an API response..
        assistant_content is the "normal" non-toolcall content, the text that the AI wants to say that's not toolcalls
        """

        # this is, once again, a very badly documented thing in openAI's chat completions docs
        # and so i had to use a ton of AI assistance to get this to work well
        # if you ask me, this stuff should be handled in inference servers like llamacpp,
        # NOT by the frontends, because this is just reinventing the wheel..
        # like why do **i** need to repair the json? that should be the server's responsibility...
        # whatever. we deal with it as best we can here

        # fix broken JSON and convert things where needed
        if not assistant_message.get("tool_calls"):
            return

        repaired_tool_calls = self._repair_tool_calls(assistant_message["tool_calls"])

        # add it to context
        await self.channel.context.chat.messages.add(assistant_message)

        # push if needed. NOTE: put the message on the push queue directly
        # instead of calling push(), which would add it to context a second time
        if push:
            await self.channel.push_queue.put(assistant_message)

        timeout_val = float(core.config.get("core", "tool_timeout", default=10.0))
        tool_loader = self.channel.tool_loader

        # execute each tool and add their responses
        for tool_call_dict in repaired_tool_calls:
            tool_name = tool_call_dict['function']['name']
            tool_args = json_repair.loads(tool_call_dict['function']['arguments'])

            # check for meta tools (like tools_load) if dynamic tool loading is enabled
            dynamic_loading = core.config.get("model", "dynamic_tool_loading", default=True)
            if tool_name in tool_loader.meta_tool_names:
                if not dynamic_loading:
                    rejected_msg = json.dumps({
                        "content": "Dynamic tool loading is disabled. The meta tool (tools_load) is not available. You have access to all available tools without needing to load them.",
                        "status": "error"
                    })
                    await self.channel.context.chat.messages.add({
                        "role": "tool",
                        "tool_call_id": tool_call_dict['id'],
                        "content": rejected_msg
                    })
                    yield {"type": "tool", "tool_call_id": tool_call_dict['id'], "content": rejected_msg}
                    continue
                func_callable = tool_loader.get_meta_callable(tool_name)
                # fork: a bridged tool keeps its own timeout setting (upstream times every
                # tools_call out, so a long coder or shell tool can't run through it)
                bypass_timeout = getattr(
                    tool_loader.bridge_target(tool_args) if tool_name == "tools_call" else func_callable,
                    "_bypass_timeout", False)
                # fall through to shared execution block
            else:
                # scan each module to see if one of them contains the requested tool
                module_instance = None
                method_name = None

                # fork: tool_loader.entry() also finds the current user's own tools
                # (Module.user_tools(): their MCP servers)
                entry = tool_loader.entry(tool_name)
                if entry is not None:
                    module_instance = self.channel.manager.modules.get(entry["module"])
                    if module_instance is not None:
                        method_name = entry["method"]

                if module_instance is None or method_name is None:
                    # no matching module found
                    self.channel.log("toolcall", f"tried to call tool {tool_name} but couldn't find it")

                    if not dynamic_loading:
                        rejected_msg = json.dumps({
                            "content": f"Tool named {tool_name} does not exist.",
                            "status": "error"
                        })
                    else:
                        rejected_msg = json.dumps({
                            "content": f"No tool named {tool_name} exists. Use tools_load with a module name to get its tools' schemas.",
                            "status": "error"
                        })

                    await self.channel.context.chat.messages.add({
                        "role": "tool",
                        "tool_call_id": tool_call_dict['id'],
                        "content": rejected_msg
                    })
                    yield {"type": "tool", "tool_call_id": tool_call_dict['id'], "content": rejected_msg}
                    continue

                # check for disabled tools and block calls to them
                if method_name in module_instance.disabled_tools:
                    rejected_msg = json.dumps({"content": "That tool has been disabled by the user.", "status": "error"})
                    await self.channel.context.chat.messages.add({
                        "role": "tool",
                        "tool_call_id": tool_call_dict['id'],
                        "content": rejected_msg
                    })
                    yield {"type": "tool", "tool_call_id": tool_call_dict['id'], "content": rejected_msg}
                    continue

                # fork: a tool that isn't in the list (tools_load only returns schemas)
                # runs as it would through tools_call; one blocked in this run isn't
                rejection = tool_loader.call_rejection(tool_name)
                if rejection:
                    rejected_msg = json.dumps({"content": rejection, "status": "error"})
                    await self.channel.context.chat.messages.add({
                        "role": "tool",
                        "tool_call_id": tool_call_dict['id'],
                        "content": rejected_msg
                    })
                    yield {"type": "tool", "tool_call_id": tool_call_dict['id'], "content": rejected_msg}
                    continue

                func_callable = tool_loader.entry_callable(entry)
                bypass_timeout = getattr(func_callable, "_bypass_timeout", False)

            # execute the tool function/method
            tool_call_str = self.display_call(tool_call_dict)
            self.channel.log("toolcall", tool_call_str)

            func_response = None
            try:
                async def _run_tool():
                    return await func_callable(**tool_args)

                tool_task = asyncio.create_task(_run_tool())
                if not bypass_timeout:
                    func_response = await asyncio.wait_for(tool_task, timeout=timeout_val)
                else:
                    func_response = await tool_task

            except asyncio.TimeoutError as e:
                # actually cancel the running task so it doesn't continue in the background
                tool_task.cancel()
                try:
                    await tool_task
                except asyncio.CancelledError:
                    pass
                err_msg = core.detail_error(e) if core.debug else str(e)

                # For meta tools, we don't have module_instance.result(), so format manually
                if tool_name in tool_loader.meta_tool_names:
                    func_response = {"status": "error", "content": f"Tool timed out after {timeout_val}s"}
                else:
                    func_response = module_instance.result(f"Tool timed out after {timeout_val}s", success=False)

                self.channel.log("toolcall", func_response.get("content"))
            except Exception as e:
                err_msg = core.detail_error(e) if core.debug else str(e)

                if tool_name in tool_loader.meta_tool_names:
                    func_response = {"status": "error", "content": f"Error while executing tool: {err_msg}"}
                else:
                    func_response = module_instance.result(f"Error while executing tool: {err_msg}", success=False)

                self.channel.log("toolcall", func_response.get("content"))

            func_response_str = None
            if func_response is None:
                # the tool explicitly returned nothing: abort the whole chain
                # instead of recording a bogus "null" tool response
                return

            # fork: images a tool returned (Module.result(images=...)) go on the tool
            # message's metadata, not into its text: Context.get() shows them to the AI
            func_response, images = split_tool_images(func_response)

            if isinstance(func_response, str):
                func_response_str = func_response
            else:
                func_response_str = json.dumps(func_response)

            tool_response = {
                "role": "tool",
                "tool_call_id": tool_call_dict['id'],
                "content": func_response_str
            }
            if images:
                tool_response["_metadata"] = {"images": images}

            yield {"type": "tool", "tool_call_id": tool_call_dict['id'], "content": func_response_str}
            await self.channel.context.chat.messages.add(tool_response)

        if self.channel.manager.API.cancel_request:
            await self.channel.push("toolcalling chain cancelled")
            return

        final_content = []
        final_reasoning = []
        had_recursive_call = False

        reasoning_push_buffer = ""

        # this is the point where it's safe to auto-compact
        # fork: the tool results are in the history now. report the size the check below
        # reads, or the context ring lags a whole tool result behind it
        yield {
            "type": "token_usage",
            "content": await self.channel.context.get_total_tokens(),
            "source": "estimation",
        }

        if await self.channel.context.is_over_threshold():
            # fork: tell the channel, and hand it the summary as its own segment
            yield {"type": "compressing", "content": ""}
            summary = await self.channel.context.compress()
            if summary:
                yield {"type": "summary", "content": summary.get("content", "")}
                yield {
                    "type": "token_usage",
                    "content": await self.channel.context.get_total_tokens(),
                    "source": "estimation",
                }

        try:
            async for token in self.channel.manager.API.send_stream(
                await self.channel.context.get(system_prompt=True, end_prompt=False),
                tools=self.channel.manager.tools
            ):
                token_type = token.get("type")

                if token_type == "content":
                    final_content.append(token.get("content"))
                    yield token
                elif token_type == "reasoning":
                    final_reasoning.append(token.get("content"))
                    yield token
                elif token_type in ["tool_call_delta", "tool", "tool_calls", "prompt_progress", "timings"]:
                    yield token
                elif token_type == "token_usage":
                    # report token usage during recursive toolcalls (upstream)
                    usage = token.get("content")
                    if token.get("source") == "API" and isinstance(usage, int) and usage > 0:
                        await self.channel.context.record_api_usage(usage)
                    yield token

                if token_type == "tool_calls":
                    # re-calculate current token use and yield it
                    yield {
                        "type": "token_usage",
                        "content": await self.channel.context.get_total_tokens(),
                        "source": "estimation",
                    }

                    had_recursive_call = True
                    toolcall_request = await self._build_recursive_request(token, final_content, final_reasoning)

                    async for sub_token in self.process(
                        toolcall_request,
                        push=push
                    ):
                        yield sub_token

            # if we're finally out of the recursive call loop (so, this was the last toolcall)
            # we return the final message for the caller (usually the channel) to do stuff with
            if not had_recursive_call and (final_content or final_reasoning):
                final_msg = {"role": "assistant", "content": "".join(final_content)}
                if final_reasoning:
                    final_msg["reasoning_content"] = "".join(final_reasoning)

                yield {"type": "final", "content": final_msg}

        except asyncio.CancelledError:
            # cancellation during recursive toolcalling, so we just take the content/reasoning accumulated so far and add it to context
            if final_content or final_reasoning:
                final_msg = {"role": "assistant", "content": "".join(final_content)}
                if final_reasoning:
                    final_msg["reasoning_content"] = "".join(final_reasoning)

                await self.channel.context.chat.messages.add(final_msg)
        except Exception as e:
            self.channel.log_error(f"Error while handling tool calls", e)
            await self.channel.push(
                f"Error while handling tool calls: {e}"
            )
