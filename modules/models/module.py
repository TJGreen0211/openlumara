import core

class Models(core.module.Module):
    """Lets you or the AI switch between AI models"""
    category = "core"

    settings = {
        "insert_current_model_into_system_prompt": {
            "description" :"Whether to make the AI aware of what model it's currently running on. Can help it stay grounded!",
            "default": True
        },
        "insert_available_models_into_system_prompt": {
            "description": "Whether to make the AI aware of what models are available for it to switch to. Allows you to simply ask the AI to switch to whatever model you want (example: `switch to Qwen3.5-9B`) and it'll just do it ",
            "default": False
        }
    }

    async def on_ready(self):
        self.models = None

        if self.config.get("insert_available_models_into_system_prompt"):
            self.disabled_tools.append("get_available")

    async def on_system_prompt(self):
        lines = []

        current_model = self.manager.API.get_model()
        if self.config.get("insert_current_model_into_system_prompt") and current_model:
            lines.append(f"Current model: {current_model}")

        if self.config.get("insert_available_models_into_system_prompt"):
            await self._load_models()
            if self.models and len(self.models) > 1:
                lines.append(f"Models you can switch to with models_switch: {', '.join(self.models)}")

        return "\n".join(lines) or None

    async def _load_models(self):
        if not self.models:
            models = await self.manager.API.list_models()
            if not models:
                return None
            self.models = models

    @core.module.tool
    async def get_available(self):
        """Returns a list of AI/LLM models available to switch to"""
        await self._load_models()

        output = []

        for model in self.models:
            output.append(str(model))

        return self.result(output)

    @core.module.command("model")
    async def model(self, args: list):
         """Switches to model <name>.
         Args:
             args: the model name or empty to show current model
         """
         if not args:
            return f"Current model: {self.manager.API.get_model()}"

         return await self.switch(" ".join(args).strip())

    @core.module.command("models")
    async def models(self, args: list):
        """Lists available models."""
        await self._load_models()
        return "\n".join(self.models)+"\n\nUse `/model <name>` to switch to your model of choice"

    @core.module.tool
    async def switch(self, name: str):
        """Switches you to a different AI model"""
        if not self.models:
            models = await self.manager.API.list_models()
            if not models:
                return None
            self.models = models

        found = False
        found_id = None
        for model_id in self.models:
            if model_id.strip().lower() == name.strip().lower():
                found = True
                found_id = model_id

        if not found:
            return "model does not exist. use models_get_available() first"

        self.manager.API.set_model(found_id)

        return f"model has been switched to {found_id}"

