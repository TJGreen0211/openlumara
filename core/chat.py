import core
import collections
import ulid
import datetime
import os
import asyncio

# meeting mode (WebUI) files its chats here. js/stores/meets.js MEETINGS_CATEGORY is the same name
MEETINGS_CATEGORY = "Meetings"

# raised by refresh_system_prompts(): a chat's system prompt is built again at its next
# turn (see Chat.get_system_prompt)
_settings_generation = 0
# raised per user (None: the global data/ owner) by refresh_user_system_prompts()
_user_generations = {}


def refresh_system_prompts():
    """settings were saved or a module switched on or off: every chat builds its system
    prompt again at its next turn"""
    global _settings_generation
    _settings_generation += 1


def refresh_user_system_prompts(username):
    """the user changed something their system prompt lists outside the chat (a module
    panel: a memory deleted, a doc uploaded, a job removed) or asked the AI to forget a
    memory: their chats build it again at their next turn, never mid-loop. one that comes
    out the same costs the server nothing"""
    _user_generations[username] = _user_generations.get(username, 0) + 1


class Chat:
    def __init__(self, channel, username=None):
        self.path = os.path.join("chats", channel.name)
        self.channel = channel

        # Auto-migrate if old format detected
        old_chats_file = core.get_data_path(f"{channel.name}_chats.json")
        if os.path.exists(old_chats_file):
            self._migrate_if_needed()

        # Chat index is per-user — each user has their own set of chats
        self.data = core.storage.StorageList(os.path.join(self.path, "index"), "msgpack")

        self._messages = None # initialized by autoload()
        # canonical history per chat id, independent of the view pointer
        # canonical histories are cached, but bounded: chat histories can hold
        # megabytes of base64 attachments and a user can visit many chats
        self._messages_cache = collections.OrderedDict()
        self._pinned_chat_ids = set()
        self.MESSAGES_CACHE_MAX = 8
        # the view's loaded chat index (a run may override the public
        # `current`/`messages` properties without moving the view)
        self._current = None
        # current_save_path is per-user (core.current_user already set)
        self.current_save_path = core.get_data_path(os.path.join(self.path, "current"))

        # index saves from set() are debounced: callers often change several
        # keys in a row (chats.organize) or one per turn (token_usage), and each
        # save is a full index rewrite + fsync
        self._index_save_task = None
        self.INDEX_SAVE_DEBOUNCE_SECONDS = 0.15

        # upstream 3bfb1004: the system prompt is frozen, so a tool call that changes
        # what a module puts in it (docs_save, a new job...) doesn't make the server
        # process the whole context again. fork: one per chat id, since this object
        # serves all of a user's chats and runs in several of them at once
        self._system_prompts = collections.OrderedDict()
        self.SYSTEM_PROMPTS_MAX = 32

    @property
    def current(self):
        """Chat index for the active run, or the view's index when idle."""
        execution = core.context.get_execution(chat=self)
        if execution is not None:
            index = self._find_index(execution.chat_id)
            if index is not None:
                return index
        return self._current

    @current.setter
    def current(self, value):
        # setters always move the view; runs never write their index here
        self._current = value

    @property
    def messages(self):
        """History for the active run, or the view's history when idle."""
        execution = core.context.get_execution(chat=self)
        if execution is not None and execution.messages is not None:
            return execution.messages
        return self._messages

    @messages.setter
    def messages(self, value):
        # an explicit None (Chat.delete()) must suppress the loaded history
        self._messages = value

    async def autoload(self):
        """loads the last used chat if applicable, otherwise it creates a new chat. basically the class's async constructor"""
        # chat autoresume
        if os.path.exists(self.current_save_path) and core.config.get("core", {}).get("auto_resume_chats"):
            try:
                with open(self.current_save_path, "r") as f:
                    target_index = int(f.read())

                if target_index < len(self.data):
                    await self._set_current(target_index)
                    return
            except Exception as e:
                self.channel.log_error("couldn't autoresume chat", e)

        # create a new chat if one wasn't found
        await self.new()

    # ------------------
    # helper functions
    # ------------------
    async def get_system_prompt(self, new_turn=False):
        """the running chat's system prompt, a snapshot kept for the whole chat, as the
        ChatGPT and Claude apps keep theirs for a conversation (upstream 3bfb1004).

        it is the first thing in every request, so a change to it makes a prompt-caching
        server process the whole conversation again. what the AI changes itself (docs_save,
        memory_remember) it already sees in the chat; the snapshot catches up later. it is
        built again only at a turn's first request (new_turn, passed only by
        Channel._send_preprocess), never mid-loop, and only when something below changed
        since: the user's day (calendar events and dates go stale), saved settings or a
        module switched (refresh_system_prompts; a toggle changes the tools list anyway),
        or the chat's character, or the user changed something it lists outside the chat
        (refresh_user_system_prompts). compression, /clear and deleting the chat drop it
        (forget_system_prompt). kept per chat id: one Chat object serves all of a user's
        chats, and runs go on in several at once"""
        chat_id = getattr(self.messages, "chat_id", None)
        if not chat_id or self.current is None:
            return await self.channel.manager.get_system_prompt()

        user = core.current_user.get()
        stamp = (_settings_generation, _user_generations.get(user, 0), self._today(),
                 (self.get("metadata") or {}).get("character") or "")
        entry = self._system_prompts.get(chat_id)
        if entry is not None and (not new_turn or entry["stamp"] == stamp):
            self._system_prompts.move_to_end(chat_id)
            return entry["prompt"]

        prompt = await self.channel.manager.get_system_prompt()
        self._system_prompts[chat_id] = {"prompt": prompt, "stamp": stamp}
        self._system_prompts.move_to_end(chat_id)
        while len(self._system_prompts) > self.SYSTEM_PROMPTS_MAX:
            self._system_prompts.popitem(last=False)
        return prompt

    @staticmethod
    def _today():
        """the current user's date, in their timezone"""
        try:
            tz = core.scheduler.user_timezone(core.current_user.get())
            return datetime.datetime.now(tz).date().isoformat()
        except Exception:
            return datetime.date.today().isoformat()

    def forget_system_prompt(self, chat_id):
        """the chat builds its system prompt again at its next request"""
        if chat_id:
            self._system_prompts.pop(chat_id, None)

    async def _set_current(self, index: int):
        """load a chat and its messages by index"""
        # the outgoing chat is the one whose messages are loaded right now, not
        # self.data[self.current]: after a delete shifts the indexes, that
        # points at a different chat
        old_messages = self._messages
        old_id = old_messages.chat_id if old_messages is not None else None
        new_id = self.data[index]["id"]

        # get the outgoing chat's latest messages onto disk before anything can
        # reopen it (while self.current still points at it, for its timestamp)
        if old_messages is not None:
            await old_messages.flush()

        self._current = index

        # store current index into a simple file, for chat autoloading later
        os.makedirs(os.path.dirname(self.current_save_path), exist_ok=True)
        core.storage.atomic_write(self.current_save_path, str(index))

        # load this chat's Messages object
        self._messages = await self.get_messages(new_id)

        # reset active tools when switching to a different chat
        if old_id != new_id:
            # a view switch must not change the tools of a run in another chat
            token = core.current_execution.set(None)
            try:
                self.channel.tool_loader.reset_for_new_chat()
            finally:
                core.current_execution.reset(token)

            # no event on startup/autoload (nothing was left) or for a deleted chat (see delete())
            if old_id is not None:
                if self.channel.should_defer_chat_switch(old_id):
                    self.channel.defer_chat_switch(old_id, new_id, list(old_messages.data))
                else:
                    await self._run_chat_switch_hooks(old_id, new_id, list(old_messages.data))

    async def _run_chat_switch_hooks(self, old_id, new_id, old_messages):
        """let modules know the user left a conversation (see Module.on_chat_switch)"""
        old_index = self._find_index(old_id)
        old_metadata = dict(self.data[old_index].get("metadata") or {}) if old_index is not None else {}
        for module_name, module in self.channel.manager.modules.items():
            if not hasattr(module, "on_chat_switch"):
                continue
            try:
                await module.on_chat_switch(old_id, new_id, old_messages, old_metadata)
            except Exception as e:
                self.channel.log("module error", f"{module_name}: in on_chat_switch(): {core.detail_error(e)}")

    async def _run_chat_deleted_hooks(self, chat_id):
        """let modules know the user deleted a chat (see Module.on_chat_deleted)"""
        for module_name, module in self.channel.manager.modules.items():
            if not hasattr(module, "on_chat_deleted"):
                continue
            try:
                await module.on_chat_deleted(chat_id)
            except Exception as e:
                self.channel.log("module error", f"{module_name}: in on_chat_deleted(): {core.detail_error(e)}")

    def _find_index(self, id: str):
        """find index of the chat with that ID"""
        for index, chat in enumerate(self.data):
            if chat.get("id", "").upper() == id.upper():
                return index

        return None

    def _migrate_if_needed(self):
        """Automatically migrate old format chat files if detected."""
        import json
        import msgpack
        import shutil
        import sys
        from pathlib import Path

        old_chats_file = core.get_data_path(f"{self.channel.name}_chats.json")

        if not os.path.exists(old_chats_file):
            return  # No old format detected

        print(f"[MIGRATE] Old format detected for '{self.channel.name}', migrating...")

        backup_dir = core.get_data_path("chat_migration_backups")
        os.makedirs(backup_dir, exist_ok=True)

        # copy the old chat file to the backup folder
        # but if it fails for ANY reason, inform the user and abort openlumara
        backup_name = f"{self.channel.name}_chats.json.bak"
        backup_path = os.path.join(backup_dir, backup_name)

        try:
            shutil.copy2(old_chats_file, backup_path)
            if not os.path.exists(backup_path):
                raise Exception("Backup file not created")
            print(f"[MIGRATE] Backed up old file to {backup_name}")
        except Exception as e:
            self.channel.log("core", f"FATAL ERROR: Could not back up chats file for channel {self.channel.name}. Aborting: {core.detail_error(e)}")
            sys.exit(1)

        # Read old chats
        with open(old_chats_file, 'r', encoding='utf-8') as f:
            old_chats = json.load(f)

        if not isinstance(old_chats, list):
            print(f"[MIGRATE] Invalid old format, skipping")
            return

        # Create new directory structure
        new_channel_dir = core.get_data_path(os.path.join("chats", self.channel.name))
        os.makedirs(new_channel_dir, exist_ok=True)
        os.makedirs(os.path.join(new_channel_dir, "history"), exist_ok=True)

        # Migrate each chat
        new_chats = []
        for old_chat in old_chats:
            chat_id = old_chat.get('id', '')
            if not chat_id:
                print(f"skipping {chat_id}")
                continue

            # Save messages to separate file
            messages = old_chat.get('messages', [])
            messages_path = os.path.join(new_channel_dir, "history", f"{chat_id}.json")
            with open(messages_path, 'w', encoding='utf-8') as f:
                f.write(json.dumps(messages, indent=2, ensure_ascii=False))

            # Build new metadata
            new_chats.append({
                "id": chat_id,
                "title": old_chat.get("title", ""),
                "category": old_chat.get("category", "general"),
                "tags": old_chat.get("tags", []),
                "token_usage": old_chat.get("token_usage", 0),
                "metadata": old_chat.get("custom_data", {}),
                "created": old_chat.get("created", ""),
                "updated": old_chat.get("updated", ""),
            })

        # Save new index
        index_path = os.path.join(new_channel_dir, "index.mp")
        with open(index_path, 'wb') as f:
            f.write(msgpack.packb(new_chats))

        # Handle current chat
        old_current_file = core.get_data_path(f"{self.channel.name}_current_chat")
        if os.path.exists(old_current_file):
            try:
                with open(old_current_file, 'r') as f:
                    current_index = int(f.read().strip())
                safe_index = min(current_index, len(new_chats) - 1) if new_chats else 0
                current_path = os.path.join(new_channel_dir, "current")
                with open(current_path, 'w', encoding='utf-8') as f:
                    f.write(str(safe_index))
            except:
                pass

        # and finally, once everything is confirmed safe, remove the old file
        os.remove(old_chats_file)

        print(f"[MIGRATE] Migrated {len(new_chats)} chats for '{self.channel.name}'")

    async def update_timestamp(self):
        if self.current is None:
            raise Exception("No chat is currently loaded!")

        await self.update_timestamp_for(self.data[self.current].get("id"))

    async def update_timestamp_for(self, chat_id):
        """Stamp a specific chat, independent of what chat the view is on."""
        index = self._find_index(chat_id)
        if index is None:
            return
        now = datetime.datetime.utcnow().isoformat()
        self.data[index]["updated"] = now
        await self.save()

    async def get_messages(self, chat_id):
        """Get the canonical Messages instance for a chat id, or None if gone."""
        if self._find_index(chat_id) is None:
            return None
        messages = self._messages_cache.get(chat_id)
        if messages is None:
            messages = core.messages.Messages(self.channel, self, chat_id=chat_id)
            self._messages_cache[chat_id] = messages
        else:
            self._messages_cache.move_to_end(chat_id)
        await self._prune_messages_cache()
        return messages

    def pin_messages(self, chat_id):
        """Keep a chat's history cached while a background run uses it."""
        if chat_id:
            self._pinned_chat_ids.add(chat_id)

    def unpin_messages(self, chat_id):
        self._pinned_chat_ids.discard(chat_id)

    async def _prune_messages_cache(self):
        while len(self._messages_cache) > self.MESSAGES_CACHE_MAX:
            execution = core.context.get_execution(chat=self)
            for chat_id, messages in list(self._messages_cache.items()):
                if chat_id in self._pinned_chat_ids or messages is self._messages:
                    continue
                if execution is not None and execution.messages is messages:
                    continue
                await messages.flush()
                self._messages_cache.pop(chat_id, None)
                break
            else:
                return

    # ------------------
    # Chat Manipulation
    # ------------------
    async def new(self, category: str = "general", title: str = "New chat", metadata = None):
        """create a new chat"""
        now = datetime.datetime.utcnow().isoformat()

        if metadata is None:
            metadata = {}

        new_id = str(ulid.ULID())[-8:] # so it turns out truncating the ULID from the front can lead to identical id's.. yikes
        self.data.append({
            "id":  new_id,
            "title": title,
            "category": category,
            "tags": [],
            "token_usage": 0,
            "token_usage_mark": 0,
            "metadata": metadata,
            "created": now,
            "updated": now
        })

        index = len(self.data) - 1
        await self._set_current(index)

        # initialize token usage count using estimated count from the context class
        await self.set("token_usage", await self.channel.context.get_total_tokens())

        self.data.save()

        # start a system prompt warmup so that the response is instant (if the user types slowly... lol)
        #await self.channel.manager.API.start_prompt_warmup(notify=core.debug)

        return new_id

    async def create(self, category: str = "general", title: str = "New chat", metadata=None):
        """create a chat without switching to it, for background work (eg. a scheduled
        task's chat). new() also makes the chat current, which moves the user's view"""
        now = datetime.datetime.utcnow().isoformat()
        new_id = str(ulid.ULID())[-8:]
        self.data.append({
            "id": new_id,
            "title": title,
            "category": category,
            "tags": [],
            "token_usage": 0,
            "token_usage_mark": 0,
            "metadata": dict(metadata or {}),
            "created": now,
            "updated": now
        })
        self.data.save()
        return new_id

    async def clear(self):
        if self.current is None:
            raise Exception("No chat is currently loaded!")

        # Reset active tools on clear
        self.channel.tool_loader.reset_for_new_chat()

        chat_id = self.messages.chat_id
        old_messages = list(self.messages.data)
        await self.messages.clear()
        self.forget_system_prompt(chat_id)

        # Reset token_usage since we're clearing the chat
        # API token usage is only valid for the exact context that was sent
        self.set_token_usage(0)
        # fork: and the trim mark (core.context.Context._fit_history): its place is gone
        self.set_trim_from(0)

        await self.save()

        # clearing ends the conversation just like switching away does (people
        # use /clear to start over), so modules get to see what was cleared
        if old_messages:
            await self._run_chat_switch_hooks(chat_id, chat_id, old_messages)

        # start a system prompt warmup so that the response is instant (if the user types slowly... lol)
        #await self.channel.manager.API.start_prompt_warmup(notify=core.debug)

        return True

    async def delete(self, id: str):
        """delete an entire chat"""

        index = self._find_index(id)
        if index is None:
            return False

        # settle the loaded chat's pending writes while the indexes are still valid:
        # a late save of the deleted chat would write its file back after we remove
        # it, and a save of any other chat stamps its timestamp by index
        loaded = self._messages
        if loaded is not None:
            if loaded.chat_id.upper() == self.data[index].get("id", "").upper():
                await loaded.discard()
            else:
                await loaded.flush()
        cached = self._messages_cache.get(id)
        if cached is not None and cached is not loaded:
            await cached.discard()

        self.forget_system_prompt(id)

        # pick where the view lands before the index file changes
        successor_id = self._successor_id(index) if self._current == index else None

        # remove the chat history file
        messages_path = core.get_data_path(os.path.join(
            "chats",
            self.channel.name,
            "history",
            f"{id}.json"
        ))
        try:
            os.remove(messages_path)
        except FileNotFoundError:
            pass

        # and remove it from the index file
        self.data.pop(index)
        self.data.save()

        # Adjust the view index if needed
        if self._current is not None:
            if self._current == index:
                # the user deleted this conversation: forget its loaded messages so the
                # switch below doesn't hand them to on_chat_switch hooks (eg. memory
                # must not mine a chat the user chose to delete)
                self._messages = None
                successor = self._find_index(successor_id) if successor_id else None
                if successor is not None:
                    await self._set_current(successor)
                else:
                    # we've ended up with blank data.. so autocreate a new one!
                    await self.autoload()
            elif self._current > index:
                # Current was after deleted item, shift down
                await self._set_current(self._current-1)

        # never resurrect a deleted chat's history from the cache
        self._messages_cache.pop(id, None)
        self._pinned_chat_ids.discard(id)

        # fork: modules forget what they kept about this conversation (eg. memory's summaries)
        await self._run_chat_deleted_hooks(id)

        # start a prompt warmup using this chat's data
        # try:
        #     await self.channel.manager.API.start_prompt_warmup(context=await self.channel.context.get(), notify=core.debug)
        # except Exception as e:
        #     self.channel.log("core", f"failure while sending prompt warmup to API: {core.detail_error(e)}")

        return self.current

    def _successor_id(self, index: int):
        """the chat to open after deleting the one at `index`: the next one down in
        its category as the sidebar lists it (get_all order), else the one above it,
        so the user stays where they were instead of jumping to whatever chat
        happens to sit next to it in storage. only when the category is left empty
        does it fall back to the most recent chat anywhere. None when no chat remains"""
        deleted = self.data[index]
        deleted_id = deleted.get("id")
        ordered = self.get_all()
        same = [c for c in ordered if c.get("category") == deleted.get("category")]
        pos = next((i for i, c in enumerate(same) if c.get("id") == deleted_id), None)
        if pos is not None:
            if pos + 1 < len(same):
                return same[pos + 1].get("id")
            if pos > 0:
                return same[pos - 1].get("id")
        return next((c.get("id") for c in ordered if c.get("id") != deleted_id), None)

    async def flush_pending_saves(self):
        """write debounced changes now instead of in a moment. used before this
        chat's data may be deleted (eg. its user account): nothing is left to
        write into a folder that's gone, and if the deletion fails nothing was lost"""
        task, self._index_save_task = self._index_save_task, None
        if task and not task.done():
            task.cancel()
            self.data.save()
        for messages in list(self._messages_cache.values()):
            await messages.flush()

    def _schedule_index_save(self):
        if self._index_save_task and not self._index_save_task.done():
            return
        self._index_save_task = asyncio.create_task(self._debounced_index_save())

    async def _debounced_index_save(self):
        await asyncio.sleep(self.INDEX_SAVE_DEBOUNCE_SECONDS)
        self._index_save_task = None
        self.data.save()

    async def save(self):
        # this writes the whole index, so any pending debounced save is redundant
        task, self._index_save_task = self._index_save_task, None
        if task and not task.done():
            task.cancel()

        if self._current is None:
            await self.new()

        return self.data.save()

    async def load(self, id: str):
        index = self._find_index(id)

        if index is None:
            raise Exception("tried to load a blank chat id!")

        if self._current == index:
            # silently allow it
            return False

        await self._set_current(index)

        # start a prompt warmup using this chat's data
        # try:
        #     await self.channel.manager.API.start_prompt_warmup(context=await self.channel.context.get(), notify=core.debug)
        # except Exception as e:
        #     self.channel.log("core", f"failure while sending prompt warmup to API: {core.detail_error(e)}")

        return True

    # ----------------
    # Data Retrieval
    # ----------------
    async def export(self, chat_id=None):
        """exports a chat (by id, or the current one) as human-readable text"""

        if chat_id:
            # by id: Chat.current may belong to a background run in another chat
            messages = await self.get_messages(chat_id)
            if messages is None:
                raise Exception(f"Chat '{chat_id}' not found")
        else:
            if self.current is None:
                raise Exception("No chat is currently loaded!")
            messages = self.messages

        turns = await self.channel.turncollector.group_history(await messages.get())

        turn_export = []
        for turn in turns:
            turn_lines = []
            turn_lines.append(f"--- {turn.get('role')} ---")

            # extract content
            items = []
            for message in turn.get("messages"):
                role = message.get("role")
                content = message.get("content")
                toolcalls = message.get("tool_calls")

                # handle content
                if content and role != "tool" and not toolcalls:
                    if isinstance(content, str):
                        items.append(('content', content.strip()))
                    elif isinstance(content, list):
                        for part in content:
                            if part.get("type") == "text":
                                items.append(('content', part.get('text').strip()))

                # handle toolcalls
                if toolcalls:
                    for toolcall in toolcalls:
                        items.append(('tool', self.channel.tc_manager.display_call(toolcall)))

            # group items by type
            blocks = []
            current_block_type = None
            current_block_items = []

            for item_type, item_content in items:
                if item_type != current_block_type:
                    # Type changed, save previous block
                    if current_block_items:
                        blocks.append(current_block_items)
                    current_block_type = item_type
                    current_block_items = []
                current_block_items.append(item_content)

            # don't forget the last block
            if current_block_items:
                blocks.append(current_block_items)

            # join blocks with double newlines, items within blocks with single newlines
            formatted_blocks = ["\n".join(block) for block in blocks]
            turn_lines.append("\n\n".join(formatted_blocks))

            turn_export.append("\n".join(turn_lines))

        return "\n\n".join(turn_export)


    def get(self, key = None, default = None, index = None):
        if self.current is None and index is None:
            raise Exception("No chat is currently loaded!")

        if index is None:
            index = self.current

        # return the chat itself if chat.get() is called without a key
        if key is None:
            return self.data[index]

        # otherwise, get the chat's requested value
        if key in self.data[index].keys():
            return self.data[index][key]
        else:
            return default

    async def search(self, query: str, max_results: int = 100):
        """search across all chats for messages matching the query"""
        import json

        results = []
        query_lower = query.lower()

        # flush any pending debounced saves so we search the latest on-disk history
        if self.messages:
            await self.messages.save()

        found_chats = []
        for chat_meta in self.data:
            found = dict(chat_meta)

            chat_id = chat_meta.get("id")
            if not chat_id:
                continue

            title = chat_meta.get("title") or ""
            if query_lower in title.lower():
                found["title_match"] = True

            # Load messages from the history file
            history_path = core.get_data_path(os.path.join(self.path, "history", f"{chat_id}.json"))
            if not os.path.exists(history_path):
                if found.get("title_match"):
                    found_chats.append(found)
                continue

            try:
                with open(history_path, 'r', encoding='utf-8') as f:
                    messages = json.load(f)
            except Exception:
                if found.get("title_match"):
                    found_chats.append(found)
                continue

            # Search through messages
            found_messages = []
            for message in messages:
                content = message.get("content", "")
                if not content:
                    continue

                # Handle multimodal content - extract text parts
                if isinstance(content, list):
                    content = " ".join(
                        part.get("text", "")
                        for part in content
                        if isinstance(part, dict) and part.get("type") == "text"
                    )

                if not isinstance(content, str) or not content.strip():
                    continue

                # Case-insensitive substring search
                content_lower = content.lower()
                if query_lower not in content_lower:
                    continue

                # Find the match position for snippet generation
                match_pos = content_lower.find(query_lower)

                # Generate snippet with context
                snippet_start = max(0, match_pos - 50)
                snippet_end = min(len(content), match_pos + len(query) + 50)
                snippet = content[snippet_start:snippet_end]

                # Add ellipsis if truncated
                if snippet_start > 0:
                    snippet = "..." + snippet
                if snippet_end < len(content):
                    snippet = snippet + "..."

                found_messages.append(snippet)
            if found_messages:
                found.update({
                    "messages_found": len(found_messages),
                    "message_snippets": found_messages
                })
                found_chats.append(found)

            if len(found_chats) >= max_results:
                return found_chats

        # Sort with priority: title matches first, then content-only matches
        # Within each group, sort by updated date descending
        # Use stable sort: first by date descending, then by title_match (True first)
        found_chats.sort(key=lambda x: x["updated"] or "", reverse=True)
        found_chats.sort(key=lambda x: not x.get("title_match"))  # not True=False=0 sorts before not False=True=1

        return found_chats

    async def set(self, key, value, index = None):
        if self.current is None and index is None:
            raise Exception("No chat is currently loaded!")

        if index is None:
            index = self.current

        if key in self.data[index].keys():
            if self.data[index][key] == value:
                return True
            self.data[index][key] = value
            # always persist: callers like chats.organize, /rename and the
            # webui rename/category endpoints change chat state without any
            # following message save, so an in-memory-only mutation was
            # silently lost on restart. debounced so back-to-back sets coalesce
            self._schedule_index_save()
            return True

        raise Exception(f"{key} is not a valid chat property")

    def set_token_usage(self, tokens, mark=0, index=None, through=0, trim=0):
        """store a chat's token count, with the number of messages the API measured it
        over (0: an estimate, not a measurement; see Context.measured_tokens) and fork: the
        shorten_through and trim_from marks it was measured with. set() refuses
        token_usage_mark on chats saved before it existed"""
        if index is None:
            index = self.current
        if index is None:
            raise Exception("No chat is currently loaded!")

        entry = self.data[index]
        if (entry.get("token_usage") == tokens and entry.get("token_usage_mark", 0) == mark
                and entry.get("token_usage_through", 0) == through and entry.get("token_usage_trim", 0) == trim):
            return
        entry["token_usage"] = tokens
        entry["token_usage_mark"] = mark
        entry["token_usage_through"] = through
        if trim:
            entry["token_usage_trim"] = trim
        else:
            entry.pop("token_usage_trim", None)
        self._schedule_index_save()

    def set_shorten_through(self, value, index=None):
        """fork: how far into the history older long tool results are sent shortened
        (core.context.shortened_tool_results)"""
        if index is None:
            index = self.current
        if index is None:
            raise Exception("No chat is currently loaded!")
        if self.data[index].get("shorten_through") != value:
            self.data[index]["shorten_through"] = value
            self._schedule_index_save()

    def set_trim_from(self, value, index=None, check=None):
        """fork: where the history the AI is sent starts once a chat outgrew its context
        (core.context.Context._fit_history): the index of the first message kept, and
        `check`, a fingerprint of that message, so a mark whose message is gone (a clear,
        a delete, an edit) is never used. 0 removes the mark"""
        if index is None:
            index = self.current
        if index is None:
            raise Exception("No chat is currently loaded!")
        entry = self.data[index]
        if not value:
            check = None
        if entry.get("trim_from") == (value or None) and entry.get("trim_check") == check:
            return
        if value:
            entry["trim_from"], entry["trim_check"] = value, check
        else:
            entry.pop("trim_from", None)
            entry.pop("trim_check", None)
        self._schedule_index_save()

    def update_metadata(self, key, value, index = None):
        """set a single metadata entry on a chat and persist the index.

        mutating the dict returned by get("metadata") never saves, and
        Chat.set() raises for keys not already present - legacy chats may
        lack the metadata key entirely - so this is the save-correct way to
        write chat metadata.
        """
        if self.current is None and index is None:
            raise Exception("No chat is currently loaded!")

        if index is None:
            index = self.current

        chat = self.data[index]
        metadata = chat.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}
            chat["metadata"] = metadata

        if metadata.get(key) == value:
            return

        metadata[key] = value
        self.data.save()

    def set_pinned(self, position, index=None):
        """fork: pin a chat at `position` in its category's Pinned section (lower is
        higher up), or unpin it with None. set() refuses keys a chat doesn't have yet,
        and unpinned chats have no `pinned` key at all"""
        if index is None:
            index = self.current
        if index is None:
            raise Exception("No chat is currently loaded!")

        entry = self.data[index]
        if position is None:
            if "pinned" not in entry:
                return
            del entry["pinned"]
        else:
            if entry.get("pinned") == position:
                return
            entry["pinned"] = position
        self._schedule_index_save()

    def get_all(self):
        """returns all chats in the storage, sorted by updated date (most recent first)"""
        return sorted(self.data, key=lambda c: c.get("updated", ""), reverse=True)

    def get_categories(self):
        collected_categories = []
        for chat in self.data:
            if chat.get("category") not in collected_categories:
                collected_categories.append(chat.get("category"))
        # pinned to the top, in this order: 'general' (the default bucket), Check-ins
        # (the assistant's own work), then Meetings. each only while it has chats
        checkins = getattr(getattr(core, "scheduler", None), "CHECKINS_CATEGORY", "Check-ins")
        for pinned in reversed(("general", checkins, MEETINGS_CATEGORY)):
            if pinned in collected_categories:
                collected_categories.remove(pinned)
                collected_categories.insert(0, pinned)
        return collected_categories
