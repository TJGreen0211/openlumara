import textwrap

import core

class Channel(core.module.Module):
    """Inserts channel-specific instructions and prompts into your chats"""
    category = "core"

    settings = {
        # "enable_new_user_reminder": {
        #     "description": "This is what makes your AI nag you about checking out the module settings. Turn this off (instead of the entire module) if you want to still be able to ask your AI about how to use openlumara, but without being nagged all the time.. lol",
        #     "default": True
        # },
        "enable_tutorial_prompts": {
            "description": "Whether to insert channel instructions into the system prompt so that your AI can guide you when you're new to OpenLumara. You'll want to turn this off once you're used to openlumara, to save tokens.",
            "default": True
        }
    }

    # enabled channels the AI can't hold a conversation through (log sinks etc.)
    non_chat_channels = {"logger"}

    instructions = {
        "discord": """
            Type `/help` for help. Type `/restart` to restart openlumara. Discord bot can tell who is talking to it if the `enable group chat` setting is turned on, and can show reasoning/thinking if the `show reasoning` setting is turned on.
        """,
        "cli": """
        Type `/help` for help. CLI channel uses python's prompt_toolkit library, and supports common readline keyboard shortcuts. User can use arrow up/down to navigate typing history.
        """,
        "webui":
        """
        - Input bar: Send button sends (Enter also sends on desktop; Shift+Enter adds a new line). The paperclip attaches files; files can also be dragged onto the chat or pasted (images, screenshots). The mic button dictates when voice is enabled.
        - The ⋮ (More) menu at the top right of the chat holds Export chat, Clear chat and Settings.
        - Convert to meeting room appears in that menu when the Meetings module is on.
        - Settings has sections for Modules, Channels, Appearance, Audio, Memories, System Prompt, and System Logs.
        - Each message has buttons to copy, edit, regenerate, delete, and read aloud.
        - Sidebar: categories on the left, chats on the right. Click a category to switch to it, "+" creates one, and dragging a chat onto a category moves it. The search box searches chat titles in the current category. Ctrl+B hides the sidebar.
        - Ctrl+Space opens Global Search across all chats, with an option to search message content.
        - With the Meetings module on, the Meetings sidebar tab's Start meeting button writes notes.
        - When the AI builds a website, a preview panel opens next to the chat.
        - Mobile: the ☰ button opens the chat list; tap its header to see categories.
        - The user can ask the AI to rename, tag, or categorize the current chat.
        """
    }

    async def on_system_prompt(self):
        output = []

        if not self.channel or self.channel.context.chat.get("metadata").get("character"):
            return None

        chan = core.modules.get_name(self.channel)
        chan_transl = {
            "cli": "Command Line Interface (CLI)",
            "webui": "WebUI",
            "discord": "Discord",
            "telegram": "Telegram",
            "matrix": "Matrix"
        }

        # fall back to the raw channel name when there's no display name for it
        chan_display = chan_transl.get(chan, chan)

        output.append(f"Current channel: {chan_display}")

        available_chans = [
            c for c in core.config.get("channels", "enabled", default=[])
            if c not in self.non_chat_channels
        ]

        if chan in ("cli", "matrix"):
            output.append(f"**DO NOT USE MARKDOWN IN YOUR MESSAGES**.")

        output.append(f"Available channels: {', '.join(available_chans)}")

        if self.config.get("enable_tutorial_prompts") and chan in self.instructions:
            output.append("")
            output.append("Instructions for the user:")
            # the instruction strings are indented to match this file; strip that so it doesn't reach the prompt
            output.append(textwrap.dedent(self.instructions.get(chan)).strip())

        return "\n".join(output)
