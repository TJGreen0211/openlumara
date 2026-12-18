# TJ-GPT

TJ-GPT is a modular, token-efficient AI agent framework written in Python. Unlike many other AI agents out there, this one is **local-first**, lightweight, modular, and very fast. The system prompt can be extremely small, as little as around 4000 tokens with normal use. This makes it very well-suited for local use, but it also results in drastically reduced token use when used with public API's.

> [!NOTE]
> TJ-GPT is derived from OpenLumara, originally created by Rose22. Thanks to Rose22 and the original contributors. See [PROVENANCE.md](PROVENANCE.md) for attribution and inherited technical identifiers.

It pairs well with `llamacpp` and `koboldcpp`.

Currently supports: WebUI (for use in your browser), CLI (terminal interface), Telegram, Discord, Matrix (with encryption support!). More coming.

> [!TIP]
> TJ-GPT is especially well-suited to life management: todos, notes, morning routines, habit tracking, and so on. It's well tailored for those needs. If you have any sort of executive dysfunction such as ADHD, autism, or any other form of executive dysfunction, TJ-GPT can be a great tool!

AI-assisted development: The original core framework (everything in the `core/` folder) was designed and implemented by hand, with AI used for review, bug investigation, and occasional Python guidance. Code was reviewed and adapted before inclusion. Some non-core components, such as several channels, were largely generated with AI and then manually audited and edited.

Here are screenshots of the current TJ-GPT WebUI:

![TJ-GPT desktop chat](docs/screenshots/chat-desktop.png)

![TJ-GPT settings](docs/screenshots/settings.png)

![TJ-GPT Check-ins panel](docs/screenshots/check-ins.png)

![TJ-GPT mobile chat](docs/screenshots/chat-mobile.png)

> [!TIP]
> Not sure how to use TJ-GPT? Ask the AI running in TJ-GPT; it knows the basics needed to get started.

Features:
- Connects to any OpenAI API-compatible backend. That includes local AI (llamacpp, ollama, koboldcpp, and so on) and many cloud AI providers.
- Fully private and self-hosted, if you want it to be. You could also run it on a cloud server.
- Modular. You can turn any component on or off, including what other AI agent frameworks consider core components. Shell access is just a module and is disabled by default for security. Memory, the scheduler, time-awareness, token-awareness, and so on, are all modules and can all be turned off. You can turn absolutely everything off to the point your system prompt is empty and you're just talking to the base model!
- To turn modules on and off, you can use the `/module` command, or edit the config file. Or, if the `modules` module is enabled (disabled by default for security), you can simply ask the AI to toggle a module for you.
- Scheduler system that allows you to schedule tasks for the AI to do. Like openclaw's cronjobs but written from scratch!
- Laser focused on token efficiency. You can see how big the context window (input tokens) is at any time using `/status`, and even see exactly what's being sent using `/context`. Oh, also, your AI can see your token use too.
- Sandboxed shell (as a toggleable module) that runs inside a docker/podman container. You have fine-grained control over this container, including the ability to cut it off from the internet, and even what docker image to run
- You can switch between models on the fly. The AI can see what models are available to it on your chosen API provider, and you can ask it to switch to a different model. You can also do it manually using the `/model` command, which is great if you've turned tools off.
- Optional character system module. First, enable the `characters` module. Then you can add, edit and remove characters, switch between them, and set your user profile! Just ask the AI to do those things, or use the `/character` command. Can be used as a replacement to Character.AI, Janitor AI, SillyTavern, and so on. When a character is active, it disables all other prompts, so that the system prompt is purely your character! They are tied to your current chat session, so if you have a character active in the webUI for example, it won't mess with your telegram session. And if you load a chat that had a character active, it'll auto-load it again.
- Memory system! Works by letting the AI save memories, or having you ask it to. Also a module, so you can simply turn it off! Saves data in messagepack format, which is compact and very fast.
- Command system that bypasses the AI completely. Lets you do things like force restart the server using `/restart` no matter what the AI is doing.
- Modules are simple python classes with a few custom functions. Very easy to develop for! A proper plugin downloading system is coming later.

# How to install

Run this command in a terminal or your command prompt:
```
git clone https://github.com/TJGreen0211/openlumara.git
```
Doing it this way will let update.sh (on linux) and update.bat (on windows) update your instance of TJ-GPT easily. You can also choose to download the zip, but the update scripts won't work that way, because they use git.

Once you have TJ-GPT, run `run.sh` if you're on linux, `run.bat` if you're on windows!

Once it starts, open your browser at the URL it displays. In the WebUI, open the settings panel from the gear icon at the top, set up your API connection, and save.

Whenever you want to update TJ-GPT, just run `update.sh` if you're on linux, or `update.bat` if you're on windows.

# How to create your own channel

It's really simple! It's just a python class with a few special methods/functions.
Modules and channels get their name by translating the class's CamelCase name to a snake_case name. so MyModule becomes my_module in the config file and everywhere else in TJ-GPT.

If you're familiar with python, this'll be very easy for you:

```python
import core

# extend the class from core.channel.Channel to get all the required functionality
class Example(core.channel.Channel):
    """
    To make a channel, subclass from `core.channel.Channel`.
    Make sure to `import core`

    A channel is the main way the user can communicate back and forth with the AI.
    This can be something like the CLI, a discord bot, telegram, whatever you want.
    It's designed to be modular and easy to make new channels for the system to use.
    """

    async def run(self):
        """
        Main loop goes here!

        Ask for input somehow, and then use the channel's built in send() and send_stream() functions (defined in core.channel.Channel) to communicate with the AI.

        send() will return the AI's response as a string
        send_stream() will return an object that you can iterate over using `async for token in send_stream(...)`

        Make sure to use asyncio conventions, such as await for send(), and `async for` for send_stream()
        """
        core.log("example channel", "Channel is working!")

        while True:
            user_input = input("> ")
            # specify the role the message should be sent as, and the message content
            response = await self.send("user", user_input)
            self.announce(response) # don't use _announce, use announce without the _

    async def on_push(self, message: dict):
        """
        This function will be called by other parts of the framework when the channel should push a message out to the user.
        You can use it within tools, for example to send a notification or reminder to the user
        
        message is an openAI message dict, like so:
        {
            "role": "assistant",
            "content": "hi i said something"
        }
        """
        core.log("example", message)
        
        # optionally also add it to chat history so that the AI knows about it
        await self.context.chat.add(message)
```

# Multi-user mode (WebUI)

The WebUI can host multiple accounts. Enable it by setting `channels -> settings -> webui -> require_login` to `true` in your config. On first run, an admin account is created from the `webui -> username`/`webui -> password` config values (default: `admin`/`admin`) - change it or create more users via the admin UI (settings -> channels -> webui).

When login is enabled:
- Each user gets their own data folder (`data/{username}/`) - chats, calendar events, scheduler jobs, notes, memory, lists, and identity are fully isolated per user. On a user's first access, their notes/memory/lists/identity are seeded from the legacy instance-wide files (if any exist), so single-user data carries over; after that everyone's files diverge.
- Each user can have their own API/model settings and per-module settings, saved to their per-user config. The API connection itself is shared instance-wide.
- Admins manage global settings (channel/module toggles, core settings, restart/reconnect, logs and user management). Regular users only see and save their own settings.
- Non-webui channels (cli, telegram, & co.) keep using the shared `data/` root - "users" is a webui concept.

# Emoji

TJ-GPT does not ship with an associated emoji. You can add one to its identity if you want; it does not force one on you.

# License

TJ-GPT is licensed under the GNU General Public License v3 or later. See [LICENSE](LICENSE) and [PROVENANCE.md](PROVENANCE.md) for attribution.
