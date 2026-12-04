import os
import contextvars

version = 1.0

firstrun = False
quiet = False
debug = False
debug_stream = False
proceed_migration = False

current_user: contextvars.ContextVar[str] = contextvars.ContextVar("current_user", default=None)
# Set for the duration of a WebUI run (or an immediate command). Modules and
# helpers read the active chat through properties instead of taking an extra
# argument, so spawned tasks see the originating chat until the run is done.
current_execution: contextvars.ContextVar = contextvars.ContextVar("current_execution", default=None)

from core.functions import *
import core.exceptions

user_module_path = core.get_path("user_modules", sandbox=False)
if not os.path.exists(user_module_path):
    os.makedirs(user_module_path, exist_ok=True)

user_channel_path = core.get_path("user_channels", sandbox=False)
if not os.path.exists(user_channel_path):
    os.makedirs(user_channel_path, exist_ok=True)

# wtf tiktoken?! apparentely you don't work offline... might need to switch off it ASAP
# cache_dir = core.get_path(".tiktoken_cache")
# os.makedirs(cache_dir, exist_ok=True)
# os.environ["TIKTOKEN_CACHE_DIR"] = cache_dir

import core.config
import core.auth
import core.storage
import core.module
import core.commands
import core.context
import core.tool_loader
import core.toolcalls
import core.messages
import core.chat
import core.turns
import core.channel

import core.modules
import core.api
import core.stt
import core.tts
import core.scheduler

# handle first run
firstrun_path = core.get_data_path("firstrun")
if not os.path.exists(firstrun_path):
    firstrun = True
    with open(firstrun_path, 'w', encoding="utf-8") as f:
        f.write("")

import core.manager
