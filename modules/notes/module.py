import core

class Notes(core.module.Module):
    """Lets your AI store notes in a notebook. Notes are folders with markdown files, no vendor lock-in!"""
    category = "life"

    async def on_ready(self):
        self._data = {}

    @property
    def data(self):
        # per-user notebook: data/{username}/notes.md (global notes.md when no user context)
        return self.user_storage("notes", "markdown", self._data, core.storage.StorageDict)

    @core.module.tool
    async def create(self, name: str, category: str, content: str):
        if category not in self.data.keys():
            self.data[category] = {}

        if name in self.data[category].keys():
            return self.result("note already exists! edit it instead. make sure to read it before editing it.", False)

        self.data[category][name] = content
        self.data.save()
        return self.result("note created")

    @core.module.tool
    async def read(self, category: str, name: str):
        if category not in self.data.keys():
            return self.result("category doesn't exist. use get_categories first!", False)

        if name not in self.data[category].keys():
            return self.result("note does not exist", False)

        return self.result(self.data[category].get(name, "EMPTY"))

    @core.module.tool
    async def edit(self, category: str, name: str, content: str):
        """Edits an existing note. ALWAYS read the note first before editing."""
        if category not in self.data.keys():
            return self.result("category doesn't exist. use get_categories first!", False)

        if name not in self.data[category].keys():
            return self.result("note does not exist", False)

        self.data[category][name] = content
        self.data.save()
        return self.result("note edited")

    def _recursive_items(self, data, prefix=""):
        """Recursively iterate through nested dict items."""
        for key, value in data.items():
            current_key = f"{prefix}/{key}" if prefix else key
            if isinstance(value, dict):
                yield from self._recursive_items(value, current_key)
            else:
                yield current_key, value

    @core.module.tool
    async def get_categories(self):
        return self.result(list(self.data.keys()))

    @core.module.tool
    async def list(self, category: str):
        if category not in self.data.keys():
            return self.result("category doesn't exist. use get_categories first!", False)

        return self.result(list(self.data.get(category, {}).keys()))

    @core.module.tool
    async def search(self, query: str):
        found = []
        q = query.lower()
        for key, content in self._recursive_items(dict(self.data)):
            if q in key.lower() or q in content.lower():
                found.append({key: content})
        return self.result(found)

    @core.module.tool(approval=True, reason="delete a note")
    async def delete(self, category: str, name: str):
        if category not in self.data.keys():
            return self.result("category doesn't exist. use get_categories first!", False)

        if name not in self.data[category].keys():
            return self.result("note does not exist", False)

        del(self.data[category][name])

        # remove category if it's empty now
        if not self.data[category]:
            del self.data[category]

        self.data.save()
        return self.result("note deleted")
