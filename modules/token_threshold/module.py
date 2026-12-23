import core

class TokenThreshold(core.module.Module):
    """Will make the AI warn you if you're approaching the token limit"""
    category = "core"

    settings = {
        "warning_threshold": {
            "default": 0.8,
            "type": "percentage"
        }
    }

    async def on_end_prompt(self):
        # Check if we have a channel and context to avoid recursion
        if not hasattr(self, 'channel') or not hasattr(self.channel, 'context'):
            return None

        # fork: automatic compression handles a full context without the user doing anything,
        # so the AI must not tell them to /compress. Upstream compresses at 0.7, before this
        # 0.8 warning; the fork compresses at 0.9, which left the warning firing first.
        if core.config.get("model", "automatically_compress_context"):
            return None

        # Use prevent_recursion flag to avoid infinite recursion
        # fork: the chat's size as the context ring shows it (no context is built, so no
        # recursion): the stored count is only what was sent, which a trim (once the chat
        # outgrew its context) keeps at 75-95%, under this warning
        measured = None
        measure = getattr(self.channel.context, "measured_tokens", None)
        if measure is not None:
            try:
                measured = await measure()
            except Exception:
                measured = None
        current = measured if measured is not None else self.channel.context.chat.get("token_usage", 0)
        max_tokens = int(core.config.get("api", "max_context"))
        
        # Avoid division by zero
        if max_tokens <= 0:
            return None
            
        used_percentage = (current / max_tokens) * 100

        warning_threshold_percent = self.config.get("warning_threshold")
        warning_threshold_percent = warning_threshold_percent * 100

        if used_percentage >= warning_threshold_percent:
            used_percentage = min(used_percentage, 100.0)  # fork: past it, the oldest messages are dropped
            remaining_percentage = 100 - used_percentage

            return f"WARNING: Approaching token limit! You have used {used_percentage:.1f}% of the allowed tokens. {remaining_percentage:.1f}% remaining. Warn the user!! The user might want to use `/compress` to summarize the chat so far (the user won't lose chat history, but the AI won't see the messages anymore). Or the user can use `/new` to start a new chat."
        else:
            return None
