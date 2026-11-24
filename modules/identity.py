import core

class Identity(core.module.Module):
    """Gives your AI a personality by inserting it as a prompt. The AI can edit its own personality!"""

    settings = {
        "default_identity": {
            "default": None,
            "type": "long_text",
            "description": "Identity used for every user who hasn't set their own. A user's own identity (set with `/identity set` or by asking the AI) replaces it for that user, and `/identity clear` goes back to this default. Leave empty for no default."
        }
    }

    async def on_ready(self):
        self._identity_cache = {}

    @property
    def identity(self):
        # per-user identity: data/{username}/identity.txt (global when no user context)
        return self.user_storage("identity", "text", self._identity_cache, core.storage.StorageList)

    def _own_identity(self):
        """the current user's own identity text, or "" if they haven't set one"""
        return "\n".join(self.identity).strip()

    def _default_identity(self):
        return (self.config.get("default_identity") or "").strip()

    async def on_system_prompt(self):
        # dont use identity if the characters module is enabled and a character is currently active
        if self.channel and hasattr(self.channel, 'context') and self.channel.context:
            metadata = self.channel.context.chat.get("metadata") or {}
            if metadata.get("character"):
                return None

        return self._own_identity() or self._default_identity() or None

    async def set(self, content: str):
        """Defines who you are as an AI. When defining your identity, ALWAYS start with "You are". Give yourself a name. Make one up if user doesn't provide it. Don't use words like "i", "i'm" or "i am". Write in 2nd person when using this tool.
        """
        self.identity.clear()
        self.identity.append(content)
        self.identity.save()
        return self.result(True)

    # command version
    # raw_args: the identity text is used exactly as typed, so multi-line text and apostrophes survive
    @core.module.command("identity", help={
        "": "show AI's current identity",
        "set <text>": "sets your AI's identity (multi-line text is kept as typed)",
        "clear": "clears your AI's identity (back to the default identity, if one is configured)"
    }, raw_args=True)
    async def cmd_set(self, raw: str):
        parts = raw.split(None, 1)
        subcmd = parts[0].lower() if parts else ""
        text = parts[1].strip() if len(parts) > 1 else ""

        if not subcmd:
            self.identity.load()
            own = self._own_identity()
            if own:
                return own
            default = self._default_identity()
            if default:
                return f"(using the default identity)\n{default}"
            return "You have not yet set up an identity."

        if subcmd == "set":
            if not text:
                return "usage: /identity set <text>"
            await self.set(text)
            return "identity set!"
        elif subcmd == "clear":
            await self.clear()
            return "identity reset to the default." if self._default_identity() else "identity cleared."
        else:
            return "invalid argument"

    async def clear(self):
        """Wipes your identity as an AI so you may start from scratch (or from the default identity, if one is configured). USE WITH CAUTION!"""
        self.identity.clear()
        self.identity.append("")
        self.identity.save()
        return self.result(True)
