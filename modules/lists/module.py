import core
import random

class Lists(core.module.Module):
    """
    Lets the AI manage lists for you, such as shopping lists, simple todo lists, and so on.
    """
    category = "life"

    # The prompt switch was called insert_system_prompt and defaulted to True. Its default
    # was later flipped to False, but config sync only adds missing keys, so every existing
    # config kept the old True. The rename makes the sync drop the stale key (module settings
    # not in this schema are pruned) and add this one with its False default.
    settings = {
        "pinned_lists_in_prompt": {
            "description": "Whether to put pinned lists in the system prompt. This makes your AI aware of pinned lists and their content at all times, but every item is sent with every message, so large lists blow up context size fast. When this is off, the AI looks lists up with its tools only when a conversation needs them.",
            "default": False
        },
        "max_pinned_lists": {
            "description": "Maximum number of pinned lists whose content is put in the system prompt.",
            "default": 10,
            "depends": "pinned_lists_in_prompt"
        }
    }

    async def on_ready(self):
        self._data_cache = {}

    @property
    def data(self):
        # per-user lists: data/{username}/lists.yml (global when no user context)
        return self.user_storage("lists", "yaml", self._data_cache, core.storage.StorageDict)

    async def on_system_prompt(self):
        if not self.config.get("pinned_lists_in_prompt"):
            return None

        output = ""
        pinned_by_cat, other_by_cat = {}, {}
        max_pinned = self.config.get("max_pinned_lists") or 0
        pinned_count = 0

        for cat, lists in reversed(self.data.items()):
            for name, lst in lists.items():
                if not lst.get("items"):
                    continue
                # only pinned lists count towards the cap; pinned lists past the cap are listed by name only
                if lst.get("pinned") and pinned_count < max_pinned:
                    pinned_by_cat.setdefault(cat, []).append((name, lst["items"]))
                    pinned_count += 1
                else:
                    other_by_cat.setdefault(cat, []).append(name)

        for cat, items in pinned_by_cat.items():
            output += f"## {cat}\n"
            for name, lst_items in items:
                output += f"### {name}\n" + "\n".join(f"- {it}" for it in lst_items) + "\n"
        if other_by_cat:
            output += "---\nOther lists (read them with lists_get):\n"
            for cat, names in other_by_cat.items():
                output += f"{cat}: {', '.join(names)}\n"

        return output or None

    def _verify_target(self, category, list_name):
        if category not in self.data:
            return False
            
        if list_name not in self.data.get(category, {}):
            return False

        return True

    def _create_if_non_existent(self, category, list_name):
        if not self._verify_target(category, list_name):
            if category not in self.data.keys():
                self.data[category] = {}

            self.data[category][list_name] = {"items": [], "pinned": False}
            self.data.save()
            return True

        return False

    @core.module.tool
    async def create(self, category: str, name: str, items: list = None, pinned: bool = False):
        if category not in self.data.keys():
            self.data[category] = {}

        if name in self.data[category].keys():
            return self.result("list already exists!", False)

        if not items:
            items = []

        self.data[category][name] = {"items": items, "pinned": pinned}
        self.data.save()

        return self.result("list created!")

#     async def rename(self, name: str, new_name: str):
#         target_list = self._find_list(list_name)
#         if target_list == None:
#             return self.result("that list doesn't exist", False)
#
#         del(target_list)
#         self.data.save()
#
#         return self.result("list deleted!")

    @core.module.tool(approval=True, reason="delete a list")
    async def delete(self, category: str, list_name: str):
        """Deletes a list. ONLY use if user explicitly asks."""
        if not self._verify_target(category, list_name):
            return self.result("that list doesn't exist")

        del(self.data[category][list_name])
        # check if the category still contains any lists. if not, delete the category itself
        if not self.data[category]:
            del(self.data[category])

        self.data.save()

        return self.result("list deleted!")

    @core.module.tool
    async def pin(self, category: str, list_name: str):
        """Pins a list. Pinned lists are shown in your system prompt only when the lists module's pinned_lists_in_prompt setting is on."""
        if not self._verify_target(category, list_name):
            return self.result("that list doesn't exist")

        self.data[category][list_name]["pinned"] = True
        self.data.save()

        return self.result("list pinned!")
    @core.module.tool
    async def unpin(self, category: str, list_name: str):
        if not self._verify_target(category, list_name):
            return self.result("that list doesn't exist")

        self.data[category][list_name]["pinned"] = False
        self.data.save()

        return self.result("list unpinned!")

    # async def search(self, query: str, search_in_content: bool = False):
    #     """searches all lists for your query"""
    #     found_list = None
    #     for category_name, category in self.data.items():
    #         for list_name, list in category.items():
    #             for list_item in list["items"]:
    #                 for word in list_item:
    #                     if word.lower().strip() in query:
    #                         found_list = list
    #
    #     if not found_list:
    #         return self.result("no lists found")
    #
    #     output = ""
    #     for index, list_item in enumerate(found_list.get("items")):
    #                 output += f"{index+1}. {list_item}\n"
    #
    #     return self.result(output)

    def _index(self):
        """{category: ["name (N items, pinned)", ...]} for every list the user has."""
        index = {}
        for cat, lists in self.data.items():
            entries = []
            for name, lst in lists.items():
                count = len(lst.get("items") or [])
                pinned = ", pinned" if lst.get("pinned") else ""
                entries.append(f"{name} ({count} item{'' if count == 1 else 's'}{pinned})")
            if entries:
                index[cat] = entries
        return index

    @core.module.tool
    async def index(self):
        """Lists every list the user has, grouped by category, with item counts. Call this first when the user mentions a list and you don't know its exact category and name."""
        index = self._index()
        if not index:
            return self.result("the user has no lists yet")
        return self.result(index)

    @core.module.tool
    async def get(self, category: str, list_name: str):
        """Returns the items in a list. Needs the exact category and list name; call lists_index first if you don't know them."""
        if not self._verify_target(category, list_name):
            # hand back what does exist so the model can retry without another round trip
            return self.result({"error": "that list doesn't exist", "available_lists": self._index()}, False)

        return self.result(self.data[category][list_name].get("items"))

    def _find_item(self, items: list, starts_with: str):
        for index, item in enumerate(items):
            if item.strip().lower().startswith(starts_with.strip().lower()):
                return index
        return None

    @core.module.tool
    async def add_item(self, category: str, list_name: str, item_content: str):
        """adds item to list. creates list if nonexistent."""
        self._create_if_non_existent(category, list_name)

        target_list = self.data[category][list_name]
        target_list["items"].append(item_content)
        self.data.save()

        return self.result("list item added!")

    @core.module.tool
    async def edit_item(self, category: str, list_name: str, item_starts_with: str, item_content: str):
        if not self._verify_target(category, list_name):
            return self.result("that list doesn't exist")

        target_list = self.data[category][list_name]

        found_index = self._find_item(target_list["items"], item_starts_with)
        if found_index is None:
            return self.result("could not find that list item", False)

        target_list["items"][found_index] = item_content
        self.data.save()

        return self.result("list item edited!")

    @core.module.tool(approval=True, reason="delete an item from a list")
    async def delete_item(self, category: str, list_name: str, item_starts_with: str):
        if not self._verify_target(category, list_name):
            return self.result("that list doesn't exist")

        target_list = self.data[category][list_name]

        found_index = self._find_item(target_list["items"], item_starts_with)
        if found_index is None:
            return self.result("could not find that list item", False)

        target_list["items"].pop(found_index)
        self.data.save()

        return self.result("list item deleted!")

    @core.module.tool
    async def get_random_item(self, category: str, list_name: str):
        if not self._verify_target(category, list_name):
            return self.result("that list doesn't exist")

        return self.result(random.choice(self.data[category][list_name]["items"]))
