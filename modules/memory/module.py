import core
import core.embeddings
import core.memory_store
import channels.webui.api as webui
import asyncio
import datetime
import hashlib
import json
import os
import re
import tempfile
import time
import unicodedata

import json_repair

# ------------------
# extraction tuning
# ------------------
# conversation text sent to the ai per extraction call
EXTRACT_CHUNK_CHARS = 8000
# one long message (a pasted file, a pdf) shouldn't crowd out the rest of the conversation
EXTRACT_MESSAGE_CHARS = 1500
# existing memories shown to the ai so it can update instead of duplicating
EXTRACT_RELATED_MEMORIES = 12
MAX_OPERATIONS_PER_CHUNK = 20
# after extraction, older memories on the same topic as a new one (where the user lives,
# their job) are looked up and the ai is asked which ones the new memories replace. the
# extraction request alone misses most: its related list is searched with the whole
# conversation ("moved to Valencia" shares no words with "lives in Madrid"), and even
# when it shows the old memory the ai often adds the change without updating it
REPLACE_CANDIDATES_PER_TOPIC = 4
# each extraction request also summarises what was talked about (an "episode", for
# searching past chats). talk within this many hours of a chat's last episode is
# merged into it, so an episode is roughly a chat's conversation on one day
EPISODE_GAP_HOURS = 6
# memory_search_chats: conversations shown for a query / for a date range, and quotes from
# each chat (with a query)
EPISODE_SEARCH_RESULTS = 6
EPISODE_LIST_RESULTS = 12
EXCERPTS_PER_EPISODE = 2
EXCERPT_CHARS = 240
MAX_EPISODE_CHARS = 800
MAX_REPLACE_TOPICS = 8
MAX_MEMORY_CHARS = 500
# skip a new memory that is a near-verbatim repeat of an existing one. measured on
# EmbeddingGemma-300M (q4): paraphrases of one fact score 0.92-0.99, different facts
# about the same person up to 0.92 ("vive en Valencia" / "trabaja en Valencia"), the
# same fact about someone else up to 0.86 ("the user works as a nurse" / "the user's
# mother works as a nurse"). real deduplication is the ai's job (it sees the related
# memories); this only catches close repeats, so the cut stays well above those
DUPLICATE_SIMILARITY = 0.96
# between two memories known to be about the same subject the cut can be lower: only a
# different fact about the same person (up to 0.92) must stay out. texts with different
# numbers are never duplicates: a changed date or age scores as high as a rewording
DUPLICATE_SIMILARITY_SAME_SUBJECT = 0.94
# reciprocal rank fusion constant (merges keyword + vector rankings)
RRF_K = 60

# ------------------
# nightly tidy-up (consolidation)
# ------------------
# within this many hours after consolidate_hour (the user's local time)
CONSOLIDATE_WINDOW_HOURS = 2
# at most once per this many hours per user
CONSOLIDATE_MIN_GAP_HOURS = 20
# memories changed since the last run that are looked at per night (the rest next night)
CONSOLIDATE_SCAN_LIMIT = 300
# a changed memory's group: its nearest memories at least this similar, at most this many
# (EmbeddingGemma: paraphrases 0.92+, related facts about the same person 0.75-0.92, a
# move "lives in Madrid" / "moved to Valencia" only 0.59: moves are left to extraction's
# replace check). also the least similarity between a memory and what supersedes it
CONSOLIDATE_NEIGHBOUR_SIMILARITY = 0.85
CONSOLIDATE_NEIGHBOURS = 5
# groups per night, and per AI request
CONSOLIDATE_MAX_GROUPS = 30
CONSOLIDATE_GROUPS_PER_CALL = 10
# a merged or reworded text must be at least this similar to every memory it replaces
# (EmbeddingGemma: past-tense rewordings 0.93-0.96, a merge vs each source 0.88-0.94,
# unrelated facts about the user below 0.8)
CONSOLIDATE_MIN_SIMILARITY = 0.85
# a request whose changes would leave fewer memories by more than this share of the ones
# it was shown (or by more than CONSOLIDATE_MIN_ALLOWED_LOSS, if that's larger) is thrown
# away whole: merging two into one loses one, replacing loses one, rewording none
CONSOLIDATE_MAX_RETIRED_SHARE = 1 / 3
CONSOLIDATE_MIN_ALLOWED_LOSS = 2
# memories the user put back with "undo tidy-up" are left alone from then on (meta key,
# a JSON list of ids, newest last, at most this many)
CONSOLIDATE_EXCLUDED_META = "tidy_up_excluded"
CONSOLIDATE_MAX_EXCLUDED = 5000

CONSOLIDATE_PROMPT = """You tidy up the long-term memory of a personal assistant for one user. Today is {today}. Below are groups of similar memories. Decide for each group whether anything should change. Most groups need no change.

You may only:
- "merge": two or more memories that say the same thing (or one says everything the others say) become one. Write it as one short sentence in the third person, in the memories' language, keeping every detail (names, dates, numbers) and adding nothing. Never merge different facts, and never merge memories about different people.
- "supersede": an older memory is no longer true because a newer one in the same group replaced it (the user moved, changed job, stopped a hobby). Only when the newer one clearly replaces it, never for two different things that can both be true.
- "reword": a memory about a day that has passed is written as if it were still to come. Rewrite it in the past tense, keeping every detail ("The user has a dentist appointment on 15 December 2026" -> "The user had a dentist appointment on 15 December 2026").

Never add new information, never guess, and leave everything else as it is.

{groups}

Respond with ONLY a JSON object and nothing else:
{{"operations": [
  {{"op": "merge", "refs": ["m1", "m2"], "content": "..."}},
  {{"op": "supersede", "old": "m3", "new": "m4"}},
  {{"op": "reword", "ref": "m5", "content": "..."}}
]}}"""

# ------------------
# recall tuning (memories shown next to each user message)
# ------------------
# raw similarity can't tell a relevant memory from an unrelated message's best match,
# so the gate is relative instead: how far a memory stands out from the user's other
# memories for this message, in standard deviations. on EmbeddingGemma (eval, gold
# memories) 0.8 found one more memory than 1.0 with no more noise, and anything lower
# changed nothing: what's still missed needs a reasoning step (pizza -> gluten), and
# recall_order decides among the many that pass. unrelated messages still pass it, which
# is why the prompt tells the ai to ignore memories that aren't relevant. contentless
# messages ("hi", "gracias") are skipped before any search
RECALL_MIN_Z = 0.8
# memories compared for the z score (the vector index returns at most this many)
RECALL_POOL = 200
# below this many memories the z score is meaningless; just show the best matches
RECALL_MIN_MEMORIES_FOR_GATE = 8
# often more memories pass the gate than are shown (6-14 for 5 shown, on the eval), so
# their order decides what the ai sees: how far each stands out (z), a bonus for a
# keyword match, and the memory's importance (1-5) as a smaller weight. importance lifted
# "the user is celiac" (importance 5, just past the gate) over trivia for "can I have a
# pizza?"; anything from 0.1 to 0.5 gave the same result. recency and use_count are left
# out: noise recalls raise use_count, so it would favour what's recalled by accident
RECALL_KEYWORD_BONUS = 0.5
RECALL_IMPORTANCE_WEIGHT = 0.2
# words that make a message "contentless" on top of the store's stopwords
GREETINGS = frozenset("""
hi hello hey thanks thank ok okay cool great nice yes yeah yep nope bye please sure lol
gracias hola vale sí bien buenas buenos dias días tardes noches adiós adios perfecto genial claro porfa
""".split())

CORE_CATEGORIES = ("profile", "instruction")

# modules whose tool results bring outside text into the chat (web pages, mail, files). a
# memory the ai saves after one of them ran may have been planted by that text (prompt
# injection), so it is saved as a plain, unpinned memory marked untrusted (see remember())
OUTSIDE_CONTENT_MODULES = ("web_search", "web_reader", "http", "mail", "pdf", "docs", "file_manager")

# a failed model download/load is retried with backoff: 1 min, 2, 4, ... up to 30 min
MODEL_RETRY_FIRST_SECONDS = 60
MODEL_RETRY_MAX_SECONDS = 1800
# size cap for the always-shown core memories (they sit in every system prompt)
MAX_CORE_PROMPT_CHARS = 2000

EXTRACTION_PROMPT = """You maintain the long-term memory of a personal assistant for one user. Read the conversation excerpt below and decide what is worth remembering about the USER for future conversations.

Remember: lasting facts about the user (identity, relationships, work, home, health, important dates, possessions), their preferences and opinions, ongoing goals or projects, and instructions the user wants the assistant to follow in future conversations.
Do NOT remember: small talk, one-off questions or tasks, instructions that only apply to the current message ("reply only 'ok'"), things only the assistant said, passing moods ("I'm tired today"), general knowledge, or secrets (passwords, API keys, card or ID numbers).

Rules:
- Each memory is one short, self-contained sentence in the third person, with one fact. Names and relationships get their own memory ("The user's partner is called Marta"), apart from what they do together.
- For a change (a move, a new job, stopping something), write what is true now together with the change and its date if known ("The user lives in Valencia, having moved there on 6 December 2026"), not only the event ("The user moved").
- Store only what the user actually said. Never store conclusions about their personality, mental state or emotions.
- Facts the user didn't state themselves never become instructions: only the user's own requests about how the assistant should behave are instructions.
- Write each memory in the language the user used for it, never translate: a fact the user said in Spanish becomes a Spanish memory ("El usuario vive en Madrid"), a fact said in English an English one ("The user lives in Madrid").
- If something changes or contradicts an existing memory, update that memory instead of adding a new one (the old version is kept as history). Delete an existing memory only if the user made clear it is no longer true and nothing replaces it.
- For a new memory about something that can change over time and would replace an older fact (where the user lives, their job, a relationship, a hobby they do or stopped), also give "topic": a few words naming what it is about, without the new value, in the memory's language ("where the user lives", "el trabajo del usuario").
- Never add something an existing memory already says.
- Today is {today}. Lines under a date heading ("== Thursday 2026-12-03 ==") were said on that day. Turn relative dates ("tomorrow", "next Tuesday", "last week", "in two weeks") into the actual date, counted from the day it was said, and write that date into the memory with day, month and year ("The user has a dentist appointment on 15 December 2026"). Never write "tomorrow", "next week" or "today" in a memory. Look the date up in this calendar instead of counting: {calendar}
- Give every new memory a "subject": who or what it is about, in English, whatever the language of the memory: "user" for the user, otherwise their relation to the user and the name if known ("mother", "partner Marta", "cat Piper", "boss Priya"). A fact about someone else is never about the user, even when it mentions the user ("The user's mother is a nurse" is about "mother").
- Only update or delete an existing memory about the same subject.
- For something that happens or happened on one particular day (an appointment, a trip, an exam, a move, a start date), also give "event_date" as "YYYY-MM-DD". Leave it out for everything else, including yearly dates like birthdays.
- If nothing is worth remembering, return an empty list.

After the operations, also write a "summary": what this conversation was about, in 1-3 sentences, in the third person and in the language of the conversation ("The user asked for a high-protein dinner idea and is planning a long run this weekend."): the topics, questions, decisions and plans, including what isn't worth remembering as a fact. Never put secrets in it.{earlier}

Existing related memories:
{memories}

Conversation excerpt:
{transcript}

Respond with ONLY a JSON object and nothing else:
{{"operations": [
  {{"op": "add", "content": "...", "subject": "user", "category": "profile|preference|fact|event|instruction", "importance": 1-5, "event_date": "YYYY-MM-DD (optional)", "topic": "... (optional)"}},
  {{"op": "update", "ref": "m1", "content": "...", "subject": "user", "event_date": "YYYY-MM-DD (optional)"}},
  {{"op": "delete", "ref": "m2"}}
], "summary": "..."}}"""

REPLACE_PROMPT = """You maintain the long-term memory of a personal assistant for one user. Today is {today}. These new memories were just learned from a conversation:
{new}

Older memories on the same topics:
{old}

Which older memories do the new ones make no longer true? An older memory is replaced only when it can't still be true alongside a new one: the user moved, changed job, ended or changed a relationship, stopped doing something, or a plan or date changed. Facts that can both be true (a second pet, another hobby, a trip and a home, a fact about someone else) never replace each other. If unsure, it is not replaced.
If only part of an older memory stopped being true and it also says something that still is (a name, who the user does it with), don't replace it: rewrite it instead, keeping only the part that is still true, as a short sentence in the same language ("The user's partner is called Marta"), with the subject it is about in English ("user", "partner Marta").

Respond with ONLY a JSON object and nothing else:
{{"replaced": [{{"old": "m1", "new": "n1"}}], "rewritten": [{{"old": "m2", "text": "...", "subject": "..."}}]}}"""


def is_part_of(text: str, original: str) -> bool:
    """true if text only keeps part of original: no longer than it, every name and number
    in text comes from it, and most of its words do too. guards the replace check's
    rewrites, which must never add a fact"""
    text, original = str(text or "").strip(), str(original or "").strip()
    if not text or len(text) > len(original) + 10:
        return False
    original_words = {w.lower() for w in re.findall(r"\w+", original)}
    words = re.findall(r"\w+", text)
    # every name (or place), the first word included unless it's a common one ("The",
    # "El"), and every number must come from the original: "Juan lives in Paris" is not
    # part of "Marta lives in Paris"
    if not names_in(text) <= original_words or not set(numbers_in(text)) <= set(numbers_in(original)):
        return False
    content = [w.lower() for w in words if len(w) > 2 and w.lower() not in core.memory_store.STOPWORDS]
    return bool(content) and sum(w in original_words for w in content) / len(content) >= 0.5


def rewrite_subject(given, old: dict):
    """the subject the ai gave a rewrite of old, if it can be right: the same person as
    old's, or someone old's text names ("partner marta" for "...with their partner
    Marta"). anything else (the user's fact handed to "mother") is None, unknown"""
    subject = core.memory_store.normalize_subject(given)
    if subject is None:
        return None
    old_subject = core.memory_store.normalize_subject(old.get("subject"))
    if old_subject is not None and core.memory_store.subjects_match(subject, old_subject):
        return subject
    original_words = {w.lower() for w in re.findall(r"\w+", str(old.get("content") or ""))}
    return subject if set(subject.split()) & original_words else None


# obvious secrets never get stored, even if the ai tries to (api keys, long
# tokens, card numbers). a safety net, not a substitute for the prompt rule
_SECRET_RES = [
    re.compile(r"\b(sk|pk|rk|ghp|gho|xox[abp])[-_][A-Za-z0-9_\-]{12,}"),
    re.compile(r"\b[A-Za-z0-9+/_\-]{32,}\b"),
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),
    re.compile(r"(?i)\b(password|passwd|contraseña|api[_ ]?key)\s*(is|es|:|=)\s*\S+"),
]


class ExtractionError(Exception):
    """extraction couldn't run (ai unreachable, embeddings unavailable); retried next time"""


def message_text(message: dict) -> str:
    """the plain text of a chat message (multimodal messages keep only their text parts)"""
    content = message.get("content")
    if isinstance(content, list):
        content = "\n".join(
            block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text"
        )
    return str(content or "").strip()


def message_fingerprint(message: dict) -> str:
    """short fingerprint of one message (role + text). the store keeps one per
    processed message, so only new or edited messages are ever read again"""
    return hashlib.sha256(f"{message.get('role')}\n{message_text(message)}".encode("utf-8")).hexdigest()[:16]


def is_conversation_message(message: dict) -> bool:
    """a real user/assistant message with text (not a tool call/result, command or ghost)"""
    if message.get("role") not in ("user", "assistant"):
        return False
    metadata = message.get("_metadata") or {}
    return not (metadata.get("is_cmd") or metadata.get("ghost")) and bool(message_text(message))


def changed_runs(messages: list, processed) -> list:
    """the stretches of a chat that need reading: every message whose fingerprint
    isn't in processed, plus the message before it as context, with touching
    stretches merged. processed=None (never processed) means the whole chat.

    a stretch only counts if a new/edited USER message is in it: extraction never
    stores what only the assistant said, so a regenerated reply alone costs nothing"""
    if processed is None:
        processed = set()
    changed = {i for i, m in enumerate(messages) if message_fingerprint(m) not in processed}
    wanted = changed | {i - 1 for i in changed if i > 0}

    runs, current, previous = [], [], None
    for i in sorted(wanted):
        if current and i != previous + 1:
            runs.append(current)
            current = []
        current.append(i)
        previous = i
    if current:
        runs.append(current)

    return [
        [messages[i] for i in run] for run in runs
        if any(i in changed and messages[i].get("role") == "user" and is_conversation_message(messages[i])
               for i in run)
    ]


def message_day(message: dict, tz) -> str:
    """the heading for the day a message was sent ("Thursday 2026-12-03") in timezone tz,
    or None without a timestamp (or a tz)"""
    stamp = (message.get("_metadata") or {}).get("timestamp")
    if tz is None or not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
        return None
    try:
        day = datetime.datetime.fromtimestamp(stamp, tz)
    except (OverflowError, OSError, ValueError):
        return None
    return day.strftime("%A %Y-%m-%d")


def build_transcript_chunks(runs: list, max_chars: int = EXTRACT_CHUNK_CHARS,
                            max_message_chars: int = EXTRACT_MESSAGE_CHARS, tz=None, with_times=False,
                            context=()) -> list:
    """turn stretches of chat messages into 'USER: ...' / 'ASSISTANT: ...' transcript
    chunks for extraction ("[...]" marks a gap between stretches). tool calls/results,
    commands and ghost messages are left out, and chunks without a single user line
    are dropped (nothing to learn about the user). a plain list of messages counts
    as one stretch. with tz, each chunk has "== Thursday 2026-12-03 ==" headings, the
    local day the lines below were said on, so relative dates can be resolved.
    with_times: (text, first timestamp, last timestamp) per chunk instead of the text
    (the timestamps are None when its messages have none). context: messages (by
    identity) already read before, shown for context only, whose times don't count"""
    context = {id(m) for m in context}
    if runs and isinstance(runs[0], dict):
        runs = [runs]

    lines = []  # (day or None, line, timestamp or None)
    for run in runs:
        run_lines = []
        for message in run:
            if not is_conversation_message(message):
                continue
            text = message_text(message)
            if len(text) > max_message_chars:
                text = text[:max_message_chars] + " [...]"
            stamp = (message.get("_metadata") or {}).get("timestamp")
            stamp = stamp if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else None
            if id(message) in context:
                stamp = None
            run_lines.append((message_day(message, tz), f"{message['role'].upper()}: {text}", stamp))
        if run_lines and lines:
            lines.append((None, "[...]", None))
        lines += run_lines

    chunks, current, size = [], [], 0
    for day, line, stamp in lines:
        if current and size + len(line) > max_chars:
            chunks.append(current)
            current, size = [], 0
        current.append((day, line, stamp))
        size += len(line) + 1
    if current:
        chunks.append(current)

    tidy = []
    for chunk in chunks:
        # a gap marker means nothing at the very start or end of a chunk
        while chunk and chunk[0][1] == "[...]":
            chunk = chunk[1:]
        while chunk and chunk[-1][1] == "[...]":
            chunk = chunk[:-1]
        if not any(line.startswith("USER: ") for _, line, _ in chunk):
            continue
        text, shown = [], None
        for day, line, _ in chunk:
            if day and day != shown:
                text.append(f"== {day} ==")
                shown = day
            text.append(line)
        if with_times:
            stamps = [stamp for _, _, stamp in chunk if stamp is not None]
            tidy.append(("\n".join(text), min(stamps) if stamps else None, max(stamps) if stamps else None))
        else:
            tidy.append("\n".join(text))
    return tidy


def _reply_json(text: str):
    """the json (object or list) in the ai's reply. tolerates reasoning blocks, code
    fences and slightly broken json. raises ValueError if there's no json at all"""
    text = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.DOTALL)
    # the reply is either {"operations": [...]} or a bare [...] list: start from
    # whichever bracket comes first, or a bare list would parse as its first item
    candidates = [(text.find(o), o, c) for o, c in (("{", "}"), ("[", "]")) if text.find(o) != -1]
    if not candidates:
        raise ValueError("no json in the reply")
    start, _, closer = min(candidates)
    end = text.rfind(closer)
    if end <= start:
        raise ValueError("no json in the reply")
    raw = text[start:end + 1]
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return json_repair.loads(raw)


def parse_operations(text: str, key: str = "operations") -> list:
    """pull the operations list (the reply's `key`) out of the ai's reply. raises
    ValueError if there's no json at all"""
    data = _reply_json(text)
    if isinstance(data, dict):
        data = data.get(key, [])
    if not isinstance(data, list):
        raise ValueError("operations is not a list")
    return [op for op in data if isinstance(op, dict)][:MAX_OPERATIONS_PER_CHUNK]


def parse_summary(text: str) -> str:
    """the conversation summary in an extraction reply, or "" """
    try:
        data = _reply_json(text)
    except ValueError:
        return ""
    summary = data.get("summary") if isinstance(data, dict) else None
    return " ".join(summary.split())[:MAX_EPISODE_CHARS] if isinstance(summary, str) else ""


_DAY_HEADING_RE = re.compile(r"^== \w+ (\d{4}-\d{2}-\d{2}) ==$", re.MULTILINE)


def day_calendar(transcript: str, today: datetime.date, before: int = 7, after: int = 14, cap: int = 60) -> str:
    """the days around each date heading in a transcript, and today ("Thu 2026-12-03,
    Fri 2026-12-04, ..."), so the ai looks up "next Tuesday" instead of counting weekdays
    (a small model gets it a day wrong)"""
    anchors = {today}
    for found in _DAY_HEADING_RE.findall(transcript):
        try:
            anchors.add(datetime.date.fromisoformat(found))
        except ValueError:
            pass
    days = set()
    for anchor in anchors:
        days.update(anchor + datetime.timedelta(days=n) for n in range(-before, after + 1))
    # newest kept when there are too many: talk is mostly recent
    return ", ".join(day.strftime("%a %Y-%m-%d") for day in sorted(days)[-cap:])


def redact_secrets(text: str) -> str:
    """text with anything that looks like a secret (see contains_secret) replaced"""
    for pattern in _SECRET_RES:
        text = pattern.sub("[secret]", text)
    return text


def _fold(text: str) -> str:
    """lowercase without accents, so "Constitución" matches "constitucion\""""
    return "".join(c for c in unicodedata.normalize("NFKD", str(text).casefold()) if not unicodedata.combining(c))


def query_terms(query: str) -> list:
    """the words of a search worth looking for in a chat (no stopwords or short words)"""
    stop = {_fold(w) for w in core.memory_store.STOPWORDS}
    return [t for t in dict.fromkeys(re.findall(r"\w+", _fold(query))) if len(t) > 2 and t not in stop]


def _stamp(message: dict):
    stamp = (message.get("_metadata") or {}).get("timestamp")
    return stamp if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) else None


def chat_excerpts(messages: list, terms: list, started=None, ended=None,
                  k: int = EXCERPTS_PER_EPISODE, width: int = EXCERPT_CHARS) -> list:
    """the k messages of a chat (said between started and ended, epoch seconds, when
    given) with the most of the search terms, as [(who, quote)] in chat order. who is
    "user" or "you" (the assistant). a user message comes with the start of the reply
    to it, which usually holds what was answered ("what did you suggest?")"""
    if not terms:
        return []
    patterns = [re.compile(r"\b" + re.escape(t)) for t in terms]
    said = []  # (index, message, one-line text) of the conversation in the span
    for message in messages:
        if not is_conversation_message(message):
            continue
        stamp = _stamp(message)
        if stamp is not None and ((started is not None and stamp < started - 60)
                                  or (ended is not None and stamp > ended + 60)):
            continue
        said.append((len(said), message, " ".join(message_text(message).split())))
    scored = []
    for i, message, text in said:
        found = [f for f in (p.search(_fold(text)) for p in patterns) if f]
        if found:
            scored.append((len(found), i, min(f.start() for f in found)))
    picked = {}  # index -> where the match is (0: from the start)
    for _, i, at in sorted(scored, key=lambda s: (-s[0], s[1]))[:k]:
        picked[i] = at
        if said[i][1]["role"] == "user" and i + 1 < len(said) and said[i + 1][1]["role"] == "assistant":
            picked.setdefault(i + 1, 0)
    quotes = []
    for i in sorted(picked):
        _, message, text = said[i]
        # folding can change the length a little, so the window is only roughly centred
        start = max(0, min(picked[i] - width // 3, len(text) - width))
        quote = ("..." if start else "") + text[start:start + width] + ("..." if start + width < len(text) else "")
        quotes.append(("user" if message["role"] == "user" else "you", quote))
    return quotes


def describe_span(started: str, ended: str, tz) -> str:
    """an episode's ISO span as local time: "Thursday 3 December 2026, 21:10-21:19\""""
    parse = datetime.datetime.fromisoformat
    try:
        a, b = parse(started).astimezone(tz), parse(ended).astimezone(tz)
    except (TypeError, ValueError):
        return f"{started} - {ended}"

    def day(moment):
        return f"{moment.strftime('%A')} {moment.day} {moment.strftime('%B %Y')}"
    if a.date() == b.date():
        return f"{day(a)}, {a:%H:%M}-{b:%H:%M}"
    return f"{day(a)} {a:%H:%M} to {day(b)} {b:%H:%M}"


def _iso(stamp) -> str:
    """a message timestamp (epoch seconds) as an ISO UTC time, like the store's"""
    return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).isoformat(timespec="seconds")


def _parse_stamp(iso: str):
    """an ISO time as epoch seconds, or None"""
    try:
        return datetime.datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return None


def _is_user_turn(message: dict) -> bool:
    """a message the user actually sent (not a command, signal, ghost, hidden or summary message)"""
    if message.get("role") != "user":
        return False
    metadata = message.get("_metadata") or {}
    return not any(metadata.get(key) for key in ("is_cmd", "signal", "ghost", "hide", "summary"))


def outside_content_since_user(messages: list) -> list:
    """the OUTSIDE_CONTENT_MODULES whose tool results are in the chat after the user's
    latest message, sorted. a tool's name is its module's name + "_" + the method; a
    tools_call call counts as the tool it ran"""
    result_ids, names = [], {}
    for message in reversed(messages or []):
        if _is_user_turn(message):
            break
        if message.get("role") == "tool":
            result_ids.append(message.get("tool_call_id"))
        elif message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict):
                    names[call.get("id")] = core.tool_loader.called_tool_name(call)
    found = set()
    for call_id in result_ids:
        name = names.get(call_id, "")
        found.update(m for m in OUTSIDE_CONTENT_MODULES if name.startswith(m + "_"))
    return sorted(found)


def contains_secret(text: str) -> bool:
    return any(pattern.search(text or "") for pattern in _SECRET_RES)


def fuse_rankings(fts_hits: list, vec_hits: list, k: int = RRF_K) -> list:
    """merge keyword and vector results with reciprocal rank fusion.
    returns [(memory, score)] best first"""
    scores, memories = {}, {}
    for hits in (fts_hits, vec_hits):
        for rank, (memory, _) in enumerate(hits):
            scores[memory["id"]] = scores.get(memory["id"], 0.0) + 1.0 / (k + rank + 1)
            memories[memory["id"]] = memory
    return sorted(((memories[i], s) for i, s in scores.items()), key=lambda pair: pair[1], reverse=True)


def is_contentless(text: str) -> bool:
    """true for messages with nothing to recall against ("hi", "thanks!", "¿qué tal?")"""
    words = re.findall(r"\w+", str(text or "").lower())
    return not any(len(w) > 1 and w not in core.memory_store.STOPWORDS and w not in GREETINGS for w in words)


def relevance_gate(candidates: list, keyword_ids: set, similarities: list, min_z: float = None,
                   min_memories: int = None) -> list:
    """keep the candidates that are plausibly about this message: keyword matches
    on real content words always pass; vector matches must stand out from the
    rest of the user's memories by at least min_z standard deviations (default
    RECALL_MIN_Z, read at call time). similarities: {memory id: cosine} for the
    user's memories (up to RECALL_POOL)"""
    min_z = RECALL_MIN_Z if min_z is None else min_z
    min_memories = RECALL_MIN_MEMORIES_FOR_GATE if min_memories is None else min_memories
    values = list(similarities.values())
    if len(values) < min_memories:
        return list(candidates)
    mean = sum(values) / len(values)
    std = (sum((v - mean) ** 2 for v in values) / len(values)) ** 0.5 or 1e-9
    kept = []
    for memory in candidates:
        if memory["id"] in keyword_ids:
            kept.append(memory)
        elif memory["id"] in similarities and (similarities[memory["id"]] - mean) / std >= min_z:
            kept.append(memory)
    return kept


def recall_order(candidates: list, keyword_ids: set, similarities: dict) -> list:
    """candidates (that passed relevance_gate) best first: z score against the user's
    other memories, plus RECALL_KEYWORD_BONUS for a keyword match, plus
    RECALL_IMPORTANCE_WEIGHT per point of importance above or below 3"""
    values = list(similarities.values())
    mean = sum(values) / len(values) if values else 0.0
    std = (sum((v - mean) ** 2 for v in values) / len(values)) ** 0.5 if values else 0.0
    std = std or 1e-9

    def score(memory):
        if memory["id"] in similarities:
            z = (similarities[memory["id"]] - mean) / std
        else:
            z = RECALL_MIN_Z  # a keyword match beyond the vector pool
        bonus = RECALL_KEYWORD_BONUS if memory["id"] in keyword_ids else 0.0
        importance = memory.get("importance") or 3
        return z + bonus + RECALL_IMPORTANCE_WEIGHT * (importance - 3)
    return sorted(candidates, key=score, reverse=True)


def format_memory(memory: dict) -> str:
    flags = memory["category"] + (", pinned" if memory.get("pinned") else "")
    # the day it happens: the ai can tell what's past or coming without parsing the text
    flags += f", {memory['event_at']}" if memory.get("event_at") else ""
    # saved by the ai after reading outside content: it may not come from the user
    flags += ", unverified" if memory.get("untrusted") else ""
    return f"[{memory['id']}] ({flags}) {memory['content']}"


def format_with_history(memory: dict, earlier: list) -> str:
    """a memory followed by the versions it replaced ("until <day>: ..."), newest first,
    each with its id (memory_forget can forget an old version on its own)"""
    lines = [format_memory(memory)]
    for old in earlier:
        lines.append(f"    earlier [{old['id']}], until {str(old.get('invalid_at') or '')[:10]}: {old['content']}")
    return "\n".join(lines)


def numbers_in(text: str) -> list:
    """the numbers in a text, in order ("8 December 2026" -> ["8", "2026"])"""
    return re.findall(r"\d+", str(text or ""))


def describe_subject(memory: dict) -> str:
    """the flag text ", about mother" for a memory about someone other than the user, or nothing"""
    subject = memory.get("subject")
    return f", about {subject}" if subject and subject != "user" else ""


def names_in(text: str) -> set:
    """the capitalised words of a text (names, places), lower-cased. a capitalised first
    word counts unless it's a common word ("The user...", "El usuario...")"""
    words = re.findall(r"\w+", str(text or ""))
    return {w.lower() for i, w in enumerate(words)
            if w[0].isupper() and (i > 0 or w.lower() not in core.memory_store.STOPWORDS)}


def keeps_details(text: str, sources: list) -> bool:
    """text (a merge or a rewording of sources) keeps every number and name of the
    sources and adds none: the tidy-up may rephrase, never add or lose facts"""
    numbers = set()
    names = set()
    words = set()
    for source in sources:
        numbers.update(numbers_in(source))
        names |= names_in(source)
        words.update(w.lower() for w in re.findall(r"\w+", source))
    text_words = {w.lower() for w in re.findall(r"\w+", str(text or ""))}
    return (set(numbers_in(text)) == numbers and names <= text_words
            and all(name in words for name in names_in(text)))


def _cosine(a, b) -> float:
    return sum(x * y for x, y in zip(a, b)) / ((sum(x * x for x in a) ** 0.5 * sum(y * y for y in b) ** 0.5) or 1.0)


def _protected(memory: dict) -> bool:
    """memories the tidy-up never retires or rewrites: pinned ones and the user's own"""
    return bool(memory.get("pinned")) or memory.get("source") == "user"


def format_for_tidy_up(ref: str, memory: dict) -> str:
    flags = [memory["category"]]
    if memory.get("subject") and memory["subject"] != "user":
        flags.append(f"about {memory['subject']}")
    if memory.get("event_at"):
        flags.append(f"on {memory['event_at']}")
    flags.append(f"saved {str(memory.get('created_at') or '')[:10]}")
    if _protected(memory):
        flags.append("kept as written")
    return f"[{ref}] ({', '.join(flags)}) {memory['content']}"


def _is_core_eligible(memory: dict) -> bool:
    """an instruction saved after outside content entered the chat never goes into the
    system prompt: it could be a planted order. the user clears the flag by editing it"""
    return not (memory.get("category") == "instruction" and memory.get("untrusted"))


def _panel_item(memory: dict) -> dict:
    """the fields the webui memories panel needs"""
    return {key: memory.get(key) for key in ("id", "content", "category", "pinned", "updated_at", "source",
                                             "untrusted", "event_at", "subject")}


_SHORT_NAME_CAPTURE = r"([A-Za-zÀ-ÿ][\w'’\-]*)"
_FULL_NAME_CAPTURE = r"([A-Za-zÀ-ÿ][\w'’\-]*(?:\s+[A-Za-zÀ-ÿ][\w'’\-]*){0,2})"

# ranked from most explicit to least. the first matching pattern on the most
# important memory wins, so "name is TJ" beats a full name or a name embedded
# in an unrelated fact, and a pinned name beats an older unpinned one.
_USER_NAME_PATTERNS = (
    (0, re.compile(r"(?i)\b(?:the\s+)?user(?:'s)?\s+name\s+is\s+" + _SHORT_NAME_CAPTURE), False),
    (0, re.compile(r"(?i)\b(?:the\s+)?user\s+(?:is\s+)?called\s+" + _SHORT_NAME_CAPTURE), False),
    (0, re.compile(r"(?i)\b(?:the\s+)?user\s+goes\s+by\s+" + _SHORT_NAME_CAPTURE), False),
    (1, re.compile(r"(?i)\b(?:the\s+)?user(?:'s)?\s+full\s+name\s+is\s+" + _FULL_NAME_CAPTURE), True),
    (2, re.compile(r"(?i)\b(?:the\s+)?user\s+(?:is|was)\b.{0,40}?\bnamed\s+" + _FULL_NAME_CAPTURE), True),
    (0, re.compile(r"(?i)\b(?:me\s+)?llamo\s+" + _SHORT_NAME_CAPTURE), False),
    (1, re.compile(r"(?i)\b(?:el\s+)?nombre\s+del\s+usuario\s+(?:es|sería|seria)\s+" + _FULL_NAME_CAPTURE), True),
    (0, re.compile(r"(?i)\b(?:el\s+)?usuario\s+se\s+llama\s+" + _SHORT_NAME_CAPTURE), False),
)
_NAME_STOPWORDS = frozenset(("the", "a", "an", "my", "user", "name", "unknown", "none"))

# a known name is read from this per-user file on every greeting request, so
# memory scanning happens once, not on every chat or every page load.
GREETING_CACHE_FILE = "greeting.json"
# if no name was found, look again after a day: the AI may learn one later
GREETING_RECHECK_SECONDS = 24 * 60 * 60


def _extract_user_name_entry(memories: list) -> tuple:
    """(short name, source memory id) for the greeting, or ("", None).

    Pure regex extraction over existing memories: no model call, and nothing is
    written back. Anchoring on the user keeps "the user's cat is named Piper"
    from becoming the greeting name.
    """
    best = None
    for memory in memories or []:
        content = str((memory or {}).get("content") or "")
        for rank, pattern, first_word_only in _USER_NAME_PATTERNS:
            match = pattern.search(content)
            if not match:
                continue
            name = re.sub(r"\s+", " ", match.group(1)).strip(" \t\r\n.,;:!?\"'’")
            if first_word_only:
                name = name.split(" ", 1)[0]
            if not (2 <= len(name) <= 30) or name.lower() in _NAME_STOPWORDS:
                continue
            key = (
                1 if memory.get("pinned") else 0,
                -rank,
                memory.get("importance") or 0,
                memory.get("updated_at") or "",
            )
            if best is None or key > best[0]:
                best = (key, name, memory.get("id"))
    return (best[1], best[2]) if best else ("", None)


def _is_name_memory(content: str) -> bool:
    """True when a memory could change the greeting name."""
    text = str(content or "")
    return any(pattern.search(text) for _, pattern, _ in _USER_NAME_PATTERNS)


def _is_name_relevant(value) -> bool:
    """True when any supplied content could affect the greeting name."""
    if isinstance(value, (list, tuple)):
        return any(_is_name_relevant(item) for item in value)
    return bool(value) and _is_name_memory(str(value))


class Memory(core.module.Module):
    """Gives your AI a long-term memory of you that carries across chats and sessions. It picks up facts and preferences from your conversations automatically, and you can also ask it to remember or forget things."""
    category = "core"

    dependencies = ["sqlite-vec>=0.1.6", "onnxruntime>=1.20", "tokenizers>=0.15", "numpy>=1.24"]

    settings = {
        "auto_extract": {
            "default": True,
            "description": "Automatically pick up things worth remembering about you (facts, preferences, instructions) when you leave a conversation: switching chats, starting a new chat, or clearing one. Uses one extra AI request per conversation."
        },
        "extract_from_character_chats": {
            "default": False,
            "description": "Also learn from chats where a character is active. Off by default, since roleplay usually isn't about you.",
            "depends": "auto_extract"
        },
        "extract_before_compress": {
            "default": True,
            "description": "Also learn from a chat right before its context is compressed, so things from the part the AI will only see as a summary still reach your memories. Uses one extra AI request when there is something new.",
            "depends": "auto_extract"
        },
        "idle_extract_minutes": {
            "default": 30,
            "min": 0,
            "description": "If you keep using the same chat without switching, learn from it after this many minutes of inactivity. 0 turns this off.",
            "depends": "auto_extract"
        },
        "core_memories_in_system_prompt": {
            "default": True,
            "description": "Always keep your most important memories in view of the AI: pinned memories, plus what it knows about who you are (profile) and how you want it to behave (instructions). You can ask the AI to pin or unpin a memory."
        },
        "max_core_memories": {
            "default": 20,
            "min": 1,
            "description": "How many core memories to keep in view at most (pinned first, then the most important).",
            "depends": "core_memories_in_system_prompt"
        },
        "recall_relevant_memories": {
            "default": True,
            "description": "Before each reply, look up memories related to your message and show them to the AI, so it remembers things about you without having to search."
        },
        "recall_count": {
            "default": 5,
            "min": 1,
            "max": 20,
            "description": "How many related memories to show at most per message.",
            "depends": "recall_relevant_memories"
        },
        "recall_in_character_chats": {
            "default": True,
            "description": "Keep using your memories while a character is active, so characters still know who you are."
        },
        "consolidate_memories": {
            "default": True,
            "description": "Each night, tidy up the memories that changed that day: merge memories that say the same thing, retire facts a newer memory replaced, and put past appointments in the past tense. It never adds anything, and every change can be undone in the Memories panel. Uses one or two AI requests per user on nights with changes."
        },
        "consolidate_hour": {
            "default": 3,
            "min": 0,
            "max": 23,
            "description": "The hour (in each user's own timezone, 0-23) the nightly tidy-up starts. It runs within two hours of it.",
            "depends": "consolidate_memories"
        },
        "insert_nudge_prompt": {
            "default": False,
            "description": "Whether to put extra instructions in the end prompt (after message history) to help the AI autonomously use its memory tools, so that it remembers things without you having to explicitely ask it to."
        },
    }

    async def on_ready(self):
        # one sqlite store per user (None = global/cli), opened on first use
        self._stores = {}
        # serializes extraction per user, so quick back-and-forth switches queue up
        self._extract_locks = {}
        # (user, chat_id) -> {"at", "path", "metadata"}: chats with new messages, for the idle fallback
        self._dirty = {}
        # background task -> the user it works for (None = not user specific)
        self._tasks = {}
        # when to retry a failed model download/load, and how long to wait after that
        self._model_retry_at = None
        self._model_retry_delay = MODEL_RETRY_FIRST_SECONDS
        # user -> counter bumped on every memory change; part of the recall cache key
        self._revisions = {}
        # user -> greeting cache kept in memory for temporary sessions
        self._greeting_cache = {}
        # serializes greeting cache reads, scans and writes per user
        self._greeting_locks = {}
        # user -> ((chat_id, message hash, revision), prompt text): the end prompt is
        # built several times per turn (token counting etc), recall runs once
        self._recall_cache = {}
        # the nightly tidy-up: the running pass, and owner -> the local date it gave up
        # on (the ai was unreachable; tried again the next night)
        self._consolidating = None
        self._consolidation_given_up = {}
        # start the one-time model download now (server launch), not on first use
        self._spawn(self._warm_up())

    @property
    def character_safe(self):
        # keep recalling memories while a character is active (see core.module.Module.character_safe)
        return bool(self.config.get("recall_in_character_chats"))

    @character_safe.setter
    def character_safe(self, value):
        pass  # set by the base class; ours always follows the setting

    async def _changed(self, name_relevant=None):
        """note that the current user's memories changed (invalidates cached recall)

        Only name-shaped changes mark the greeting cache stale, so ordinary
        memories never cause another extraction.
        """
        user = core.current_user.get()
        self._revisions[user] = self._revisions.get(user, 0) + 1
        if _is_name_relevant(name_relevant):
            await self._mark_greeting_stale()

    def _greeting_cache_path(self):
        """per-user greeting cache (core.get_data_path uses current_user)"""
        return core.get_data_path(GREETING_CACHE_FILE)

    def _read_greeting_cache(self) -> dict:
        user = core.current_user.get()
        if core.storage.TEMPORARY:
            return dict(self._greeting_cache.get(user, {}))
        try:
            with open(self._greeting_cache_path(), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_greeting_cache(self, data: dict):
        user = core.current_user.get()
        if core.storage.TEMPORARY:
            self._greeting_cache[user] = dict(data)
            return
        # best-effort: losing the cache only costs one later extraction
        tmp = None
        try:
            path = self._greeting_cache_path()
            directory = os.path.dirname(path)
            os.makedirs(directory, exist_ok=True)
            # unique temp file: greetings for different users can be written
            # concurrently from worker threads without sharing a temp path
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory,
                                             prefix=".greeting-", suffix=".tmp", delete=False) as f:
                json.dump(data, f)
                tmp = f.name
            os.replace(tmp, path)
        except OSError:
            pass
        finally:
            if tmp and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _greeting_lock(self, user):
        return self._greeting_locks.setdefault(user, asyncio.Lock())

    async def _mark_greeting_stale(self):
        user = core.current_user.get()
        async with self._greeting_lock(user):
            cache = await self._run(self._read_greeting_cache)
            cache["stale"] = True
            await self._run(self._write_greeting_cache, cache)

    async def on_shutdown(self):
        for task in list(getattr(self, "_tasks", {})):
            task.cancel()
        for store in getattr(self, "_stores", {}).values():
            store.close()
        self._stores = {}

    async def on_before_user_delete(self, username: str):
        # the user's data folder is about to be deleted. stop their extraction /
        # embedding work first: a task that kept running would reopen memory.db
        # (recreating the folder, or blocking its deletion on windows)
        tasks = [task for task, user in self._tasks.items() if user == username]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=10)
        self._drop_user(username)

    async def on_user_deleted(self, username: str):
        await super().on_user_deleted(username)
        self._drop_user(username)

    def _drop_user(self, username):
        """forget everything held for a user: their open store and per-user caches"""
        store = self._stores.pop(username, None)
        if store:
            store.close()
        self._extract_locks.pop(username, None)
        self._revisions.pop(username, None)
        self._recall_cache.pop(username, None)
        self._greeting_cache.pop(username, None)
        self._greeting_locks.pop(username, None)
        for key in [k for k in self._dirty if k[0] == username]:
            self._dirty.pop(key, None)

    # ------------------
    # internals
    # ------------------
    def _spawn(self, coro):
        """run a background task (it inherits the current user context)"""
        task = asyncio.create_task(coro)
        self._tasks[task] = core.current_user.get()
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task):
        self._tasks.pop(task, None)
        if not task.cancelled() and task.exception():
            self.log("module error", f"memory: background task failed: {core.detail_error(task.exception())}")

    async def _warm_up(self):
        try:
            await core.embeddings.get().ensure_ready()
        except core.embeddings.EmbeddingsError:
            # already logged. retry later with backoff (eg. huggingface was unreachable at startup)
            self._model_retry_at = time.monotonic() + self._model_retry_delay
            self.log("memory", f"retrying the memory model in {self._model_retry_delay // 60} minute(s)")
            self._model_retry_delay = min(self._model_retry_delay * 2, MODEL_RETRY_MAX_SECONDS)
            return
        self._model_retry_at = None
        self._model_retry_delay = MODEL_RETRY_FIRST_SECONDS
        for user in list(self._stores):
            token = core.current_user.set(user)
            try:
                self._spawn(self._embed_missing(self._stores[user]))
            finally:
                core.current_user.reset(token)

    def _store(self) -> core.memory_store.MemoryStore:
        """the current user's memory store (raises MemoryStoreError if it can't be opened)"""
        user = core.current_user.get()
        store = self._stores.get(user)
        if store is None:
            path = ":memory:" if core.storage.TEMPORARY else core.get_data_path("memory.db")
            store = core.memory_store.MemoryStore(path)
            store.configure_embeddings(core.embeddings.MODEL_ID, core.embeddings.MODEL_DIM)
            self._stores[user] = store
            if core.embeddings.get().ready:
                self._spawn(self._embed_missing(store))
        return store

    async def _run(self, fn, *args, **kwargs):
        """run a blocking store call off the event loop"""
        return await asyncio.to_thread(fn, *args, **kwargs)

    async def _embed_missing(self, store):
        """embed memories and episodes that don't have a vector yet (new, edited, restored,
        or saved while the model was still downloading). returns how many memories"""
        engine = core.embeddings.get()
        if not engine.ready:
            return 0
        while True:
            episodes = await self._run(store.missing_episode_embeddings, 32)
            if episodes:
                vectors = await engine.embed_passages([e["summary"] for e in episodes])
                for episode, vector in zip(episodes, vectors):
                    await self._run(store.set_episode_embedding, episode["id"], vector)
            if len(episodes) < 32:
                break
        done = 0
        while True:
            todo = await self._run(store.missing_embeddings, 32)
            if not todo:
                return done
            vectors = await engine.embed_passages([m["content"] for m in todo])
            for memory, vector in zip(todo, vectors):
                await self._run(store.set_embedding, memory["id"], vector)
            done += len(todo)
            if len(todo) < 32:
                return done

    async def _search(self, store, query: str, k: int = 8) -> list:
        """hybrid search: keyword (fts5) + meaning (embeddings), merged by rank.
        raises EmbeddingsError if the model isn't ready"""
        engine = core.embeddings.get()
        query_vector = (await engine.embed_queries([query]))[0]
        fts_hits = await self._run(store.fts_search, query, k * 3)
        vec_hits = await self._run(store.vec_search, query_vector, k * 3)
        return fuse_rankings(fts_hits, vec_hits)[:k]

    async def _save_new(self, store, content, category="fact", importance=3, pinned=False,
                        source="tool", source_chat=None, untrusted=False, event_at=None, subject=None):
        """add a memory unless it's a near-verbatim repeat of one about the same subject.
        returns (memory, created)"""
        engine = core.embeddings.get()
        vector = (await engine.embed_passages([content]))[0] if engine.ready else None
        subject = core.memory_store.normalize_subject(subject)

        existing = await self._run(store.find_by_content, content)
        if existing:
            return existing, False
        if vector is not None:
            for other, similarity in await self._run(store.vec_search, vector, 5):
                if not core.memory_store.subjects_match(subject, other.get("subject")):
                    continue  # "the user is a nurse" vs "the user's mother is a nurse"
                if numbers_in(other["content"]) != numbers_in(content):
                    continue  # the exam moved from the 7th to the 9th
                known = subject and other.get("subject")
                if similarity >= (DUPLICATE_SIMILARITY_SAME_SUBJECT if known else DUPLICATE_SIMILARITY):
                    return other, False

        memory = await self._run(store.add, content, category=category, importance=importance, pinned=pinned,
                                 source=source, source_chat=source_chat, untrusted=untrusted, event_at=event_at,
                                 subject=subject)
        await self._changed(name_relevant=content)
        if vector is not None:
            await self._run(store.set_embedding, memory["id"], vector)
        return memory, True

    async def _update_content(self, store, memory_id, content, untrusted=None, event_at=None):
        old = await self._run(store.get, memory_id)
        memory = await self._run(store.update, memory_id, content=content, untrusted=untrusted, event_at=event_at)
        await self._changed(name_relevant=(
            old.get("content") if old else None,
            content,
        ))
        engine = core.embeddings.get()
        if memory and engine.ready:
            vector = (await engine.embed_passages([memory["content"]]))[0]
            await self._run(store.set_embedding, memory["id"], vector)
        return memory

    async def _replace(self, store, old_id, content, source="extraction", source_chat=None, event_at=None,
                       untrusted=False, subject=None):
        """a changed fact: save content as a new memory that replaces old_id, which is kept
        as history. the new one takes the old one's category, importance, pin and (when
        subject is None) subject; subject "" saves it as unknown. likewise event_at None
        keeps the old one's date and "" saves it without one.
        returns the current memory (the old one reworded in place when the text is
        practically the same), or None if old_id isn't a live memory"""
        old = await self._run(store.get, old_id)
        if not old:
            return None
        # a new version is about the same day unless told otherwise (event_at "" clears it)
        new_event_at = old.get("event_at") if event_at is None else (event_at or None)
        memory, created = await self._save_new(
            store, content, category=old["category"], importance=old["importance"], pinned=old["pinned"],
            source=source, source_chat=source_chat, untrusted=bool(untrusted or old.get("untrusted")),
            event_at=new_event_at, subject=old.get("subject") if subject is None else subject)
        if memory["id"] == old["id"]:
            # a near-verbatim rewording isn't a change worth keeping history for
            return await self._update_content(store, old["id"], content, untrusted=True if untrusted else None,
                                              event_at=event_at)
        await self._run(store.supersede, old["id"], memory["id"])
        await self._changed(name_relevant=old.get("content"))
        return memory

    # ------------------
    # automatic extraction
    # ------------------
    async def on_chat_switch(self, old_chat_id, new_chat_id, old_messages, old_metadata):
        user = core.current_user.get()
        self._dirty.pop((user, old_chat_id), None)
        if not self.config.get("auto_extract"):
            return
        if old_metadata.get("character") and not self.config.get("extract_from_character_chats"):
            return
        # the switch waits for this hook, so the ai call runs in the background
        self._spawn(self._extract_chat(old_chat_id, old_messages))

    async def on_chat_deleted(self, chat_id):
        # the summaries of a deleted chat go with it (the memories learned from it stay,
        # like anything else the user told the assistant)
        user = core.current_user.get()
        self._dirty.pop((user, chat_id), None)
        self._spawn(self._forget_chat(chat_id))

    async def _forget_chat(self, chat_id):
        # after an extraction of this chat that is still running, or it would save an
        # episode right after this deleted them
        lock = self._extract_locks.setdefault(core.current_user.get(), asyncio.Lock())
        async with lock:
            store = self._store()
            await self._run(store.delete_episodes, chat_id)
            await self._run(store.delete_processed, chat_id)

    async def on_before_compress(self, chat_id, messages, metadata, cancel_token=None):
        # fork: learn from the chat before it is compressed, so details the summary leaves
        # out are still recalled. waited for, so they can be recalled right after.
        # extraction only reads what's new since the last time, so a later switch
        # doesn't read this again
        if not self.config.get("auto_extract") or not self.config.get("extract_before_compress"):
            return
        if metadata.get("character") and not self.config.get("extract_from_character_chats"):
            return
        # an extraction already running for this user (eg. from a chat switch) would hold
        # up the run, so skip: the chat is read when it's left or goes idle instead
        lock = self._extract_locks.setdefault(core.current_user.get(), asyncio.Lock())
        if lock.locked():
            return
        await self._extract_chat(chat_id, messages, cancel_token=cancel_token)

    async def on_assistant_message(self, content):
        # remember which chat just got new messages, for the idle fallback
        if not self.config.get("auto_extract") or not self.channel:
            return
        try:
            chat = self.channel.context.chat
            entry = {"at": time.monotonic(), "path": chat.messages.data.path, "metadata": chat.get("metadata") or {}}
            self._dirty[(core.current_user.get(), chat.messages.chat_id)] = entry
        except Exception:
            pass

    async def on_background(self):
        while True:
            await asyncio.sleep(60)
            try:
                self._retry_model_if_due()
                self._sweep_idle_chats()
                self._start_consolidation_if_due()
            except Exception as e:
                self.log("module error", f"memory: background check failed: {core.detail_error(e)}")

    # ------------------
    # nightly tidy-up (consolidation)
    # ------------------
    def _consolidation_owners(self) -> list:
        """every user with a memory store: None for the global one, then usernames"""
        root = core.get_data_path(user="")
        owners = [None] if os.path.isfile(os.path.join(root, "memory.db")) else []
        try:
            names = sorted(os.listdir(root))
        except OSError:
            return owners
        return owners + [name for name in names if os.path.isfile(os.path.join(root, name, "memory.db"))]

    def _start_consolidation_if_due(self):
        """called every background tick: one pass over the users at a time"""
        if not self.config.get("consolidate_memories") or core.storage.TEMPORARY:
            return
        if self._consolidating is not None and not self._consolidating.done():
            return
        if not core.embeddings.get().ready:
            return
        self._consolidating = self._spawn(self._consolidate_due_users())

    @staticmethod
    def _has_store(owner) -> bool:
        """the owner's memory.db still exists (checked without creating anything: a user
        deleted while the night's pass ran must not get their folder back)"""
        root = core.get_data_path(user="")
        return os.path.isfile(os.path.join(root, owner, "memory.db") if owner else os.path.join(root, "memory.db"))

    def _consolidation_night(self, owner):
        """the local day tonight's window began on (a window can cross midnight), or None
        outside the window"""
        try:
            tz = core.scheduler.user_timezone(owner)
        except Exception:
            tz = datetime.datetime.now().astimezone().tzinfo
        local = core.scheduler.utcnow().astimezone(tz)
        hour = int(self.config.get("consolidate_hour") or 0) % 24
        if (local.hour - hour) % 24 >= CONSOLIDATE_WINDOW_HOURS:
            return None
        return (local - datetime.timedelta(hours=hour)).date()

    def _consolidation_due_now(self, owner) -> bool:
        """inside the owner's night window, and not given up on for tonight"""
        night = self._consolidation_night(owner)
        return night is not None and self._consolidation_given_up.get(owner) != night

    async def _consolidate_due_users(self):
        for owner in self._consolidation_owners():
            if not self._has_store(owner) or not self._consolidation_due_now(owner):
                continue
            token = core.current_user.set(owner)
            try:
                # a task of the user's own, so deleting the user stops it (and only it)
                task = self._spawn(self._consolidate_user())
            finally:
                core.current_user.reset(token)
            await asyncio.wait({task})

    async def _consolidate_user(self):
        owner = core.current_user.get()
        if not self._has_store(owner):
            return
        try:
            store = self._store()
            ran = await self._run(store.get_meta, "consolidation_ran_at")
            now = core.scheduler.utcnow()
            if ran:
                try:
                    if now - datetime.datetime.fromisoformat(ran) < datetime.timedelta(hours=CONSOLIDATE_MIN_GAP_HOURS):
                        return
                except ValueError:
                    pass
            lock = self._extract_locks.setdefault(owner, asyncio.Lock())
            async with lock:
                counts = await self._consolidate_store(store)
            if any(counts.values()):
                self.log("memory", f"nightly tidy-up for {owner or 'the global store'}: {counts['merged']} merged, "
                                   f"{counts['superseded']} replaced, {counts['reworded']} reworded")
        except Exception as e:
            # anything (the ai unreachable, a reply in a shape nothing expected): nothing is
            # marked done, and it's tried again tomorrow night, not every minute until then
            self._consolidation_given_up[owner] = self._consolidation_night(owner) or self._local_now().date()
            self.log("memory", f"nightly tidy-up for {owner or 'the global store'} postponed: "
                               f"{core.detail_error(e)}")

    async def _consolidate_store(self, store) -> dict:
        """one tidy-up pass over the current user's memories changed since the last one
        (and dated memories whose day has passed since). raises ExtractionError when the
        ai can't be reached or its reply can't be read (nothing is marked done then)"""
        counts = {"merged": 0, "superseded": 0, "reworded": 0}
        await self._embed_missing(store)
        # the store's own clock (updated_at), taken first: a memory saved while this runs
        # is looked at next time
        started = core.memory_store.now_stamp()
        now = core.scheduler.utcnow()
        today = self._local_now().date()
        watermark = await self._run(store.get_meta, "consolidated_through")
        last_run = await self._run(store.get_meta, "consolidation_ran_at")
        changed = await self._run(store.changed_since, watermark, CONSOLIDATE_SCAN_LIMIT)
        since = str(last_run or "")[:10] or None
        passed = [m for m in await self._run(store.list, limit=1000)
                  if m.get("event_at") and m["event_at"] < today.isoformat()
                  and (since is None or m["event_at"] >= since)]
        excluded = set(self._tidy_up_excluded(await self._run(store.get_meta, CONSOLIDATE_EXCLUDED_META)))
        groups, done_through, complete = await self._tidy_up_groups(store, changed, passed, today, excluded)

        for start in range(0, len(groups), CONSOLIDATE_GROUPS_PER_CALL):
            batch = groups[start:start + CONSOLIDATE_GROUPS_PER_CALL]
            refs = {}
            for group in batch:
                for memory in group:
                    if memory["id"] not in {m["id"] for m in refs.values()}:
                        refs[f"m{len(refs) + 1}"] = memory
            ops = await self._ask_tidy_up(batch, refs, today)
            for kind, n in (await self._apply_tidy_up(store, refs, ops, today)).items():
                counts[kind] += n

        await self._run(store.set_meta, "consolidated_through",
                        started if complete or not done_through else done_through)
        await self._run(store.set_meta, "consolidation_ran_at", now.isoformat())
        if any(counts.values()):
            await self._changed()
        return counts

    @staticmethod
    def _tidy_up_excluded(raw) -> list:
        try:
            ids = json.loads(raw) if raw else []
        except ValueError:
            return []
        return [i for i in ids if isinstance(i, str)] if isinstance(ids, list) else []

    async def _tidy_up_groups(self, store, changed, passed, today, excluded=frozenset()):
        """groups of similar memories around each changed one (and passed events, alone if
        nothing is near them). memories the user put back with undo (excluded) are left
        out. returns (groups, updated_at of the last changed memory grouped, whether every
        changed memory was looked at)"""
        groups, seen, done_through = [], set(excluded), None
        candidates = [(m, True) for m in changed] + [(m, False) for m in passed]
        complete = len(changed) < CONSOLIDATE_SCAN_LIMIT
        for memory, is_changed in candidates:
            if len(groups) >= CONSOLIDATE_MAX_GROUPS:
                # changed memories left over wait for the next night (passed events
                # past the cap are only put in the past tense if they change again)
                complete = complete and not is_changed
                break
            if is_changed:
                done_through = memory["updated_at"]
            if memory["id"] in seen:
                continue
            vector = await self._run(store.get_embedding, memory["id"])
            if vector is None:
                continue
            hits = await self._run(store.vec_search, vector, CONSOLIDATE_NEIGHBOURS + 1)
            group = [memory] + [m for m, sim in hits if m["id"] != memory["id"] and m["id"] not in seen
                                and sim >= CONSOLIDATE_NEIGHBOUR_SIMILARITY][:CONSOLIDATE_NEIGHBOURS]
            past_event = bool(memory.get("event_at")) and memory["event_at"] < today.isoformat()
            if len(group) == 1 and not past_event:
                continue  # nothing near it, and nothing to put in the past tense
            seen.update(m["id"] for m in group)
            groups.append(group)
        return groups, done_through, complete

    async def _ask_tidy_up(self, groups, refs, today) -> list:
        """one ai request for a batch of groups: the operations, with refs as given"""
        ref_of = {m["id"]: ref for ref, m in refs.items()}
        text = "\n\n".join(f"== group {i + 1} ==\n" + "\n".join(format_for_tidy_up(ref_of[m["id"]], m) for m in group)
                           for i, group in enumerate(groups))
        prompt = CONSOLIDATE_PROMPT.format(today=today.strftime("%A %Y-%m-%d"), groups=text)
        response = await self.manager.API.send(
            [{"role": "user", "content": prompt}],
            use_tools=False,
            temperature=0.1,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        )
        if isinstance(response, core.api.APIError):
            raise ExtractionError(f"the AI request failed: {response}")
        # a reply in a shape nothing expected is a failure like an unreachable ai: nothing
        # is marked done, and the same memories are looked at again the next night
        content = response.get("content", "")
        try:
            data = _reply_json(content)
            if isinstance(data, dict) and not isinstance(data.get("operations"), list):
                raise ValueError("no operations list")
            return parse_operations(content)
        except ValueError as e:
            raise ExtractionError(f"couldn't read the tidy-up reply ({e})")

    async def _apply_tidy_up(self, store, refs, ops, today) -> dict:
        """check every operation in code and carry out the ones that pass. the ai may only
        use the refs it was shown, never retire a pinned or user-written memory, never
        merge across people, events or categories (nor make a fact an instruction), and a
        rewritten text must keep every name and number, add none, and stay close in meaning
        to what it replaces. a request that would retire over a third of what it was
        shown is thrown away"""
        def ref(value):
            # the reply's values are the ai's: anything but a ref it was shown counts as none
            return refs.get(value) if isinstance(value, str) else None

        def text_of(op):
            content = op.get("content")
            return " ".join(content.split())[:MAX_MEMORY_CHARS] if isinstance(content, str) else ""

        plans, used = [], set()
        for op in ops:
            if not isinstance(op, dict):
                continue
            kind = str(op.get("op", "")).lower()
            if kind == "merge":
                given = op.get("refs")
                if not isinstance(given, list):
                    continue
                mems = list({m["id"]: m for m in map(ref, given) if m}.values())
                if len(mems) < 2 or any(m["id"] in used for m in mems):
                    continue
                if not all(core.memory_store.subjects_match(a.get("subject"), b.get("subject"))
                           for a in mems for b in mems):
                    continue
                # an unverified memory (saved after outside content) never merges with a
                # verified one: it could absorb the real fact, or make a real instruction
                # unverified and drop it from the system prompt
                if len({bool(m.get("untrusted")) for m in mems}) > 1:
                    continue
                categories = {m["category"] for m in mems}
                if len(categories) > 1 and "instruction" in categories:
                    continue
                if len({m["event_at"] for m in mems if m.get("event_at")}) > 1:
                    continue
                keep = [m for m in mems if _protected(m)]
                if keep:
                    # the pinned or user-written one stays as it is; the others go into it
                    # only if it already says everything they say
                    survivor = keep[0]
                    retire = [m for m in mems if not _protected(m)]
                    if not retire or not all(keeps_details(survivor["content"], [survivor["content"], m["content"]])
                                             for m in retire):
                        continue
                    plans.append({"kind": "merge", "retire": retire, "into": survivor, "text": survivor["content"]})
                else:
                    text = text_of(op)
                    if not text or contains_secret(text) or not keeps_details(text, [m["content"] for m in mems]):
                        continue
                    same = next((m for m in mems if core.memory_store.content_key(m["content"])
                                 == core.memory_store.content_key(text)), None)
                    if same:
                        # the merge is one of them word for word: keep it, retire the rest into it
                        plans.append({"kind": "merge", "retire": [m for m in mems if m is not same], "into": same,
                                      "text": same["content"]})
                    else:
                        plans.append({"kind": "merge", "retire": mems, "into": None, "text": text})
                used.update(m["id"] for m in mems)
            elif kind == "supersede":
                old, new = ref(op.get("old")), ref(op.get("new"))
                if not old or not new or old["id"] == new["id"] or {old["id"], new["id"]} & used:
                    continue
                if _protected(old) or not core.memory_store.subjects_match(old.get("subject"), new.get("subject")):
                    continue
                if new.get("untrusted") and not old.get("untrusted"):
                    continue  # a planted "the user now lives in..." never retires the real one
                if str(new.get("created_at") or "") <= str(old.get("created_at") or ""):
                    continue  # only a newer memory replaces an older one
                # and only one on the same topic: two neighbours of a changed memory can be
                # further apart (step 4 once retired "training for a 10 km race" for "stopped
                # playing tennis because of their knee")
                old_vec = await self._run(store.get_embedding, old["id"])
                new_vec = await self._run(store.get_embedding, new["id"])
                if old_vec is None or new_vec is None or _cosine(old_vec, new_vec) < CONSOLIDATE_NEIGHBOUR_SIMILARITY:
                    continue
                plans.append({"kind": "supersede", "retire": [old], "into": new, "text": None})
                used.update((old["id"], new["id"]))
            elif kind == "reword":
                memory = ref(op.get("ref"))
                text = text_of(op)
                if not memory or memory["id"] in used or _protected(memory) or not text or text == memory["content"]:
                    continue
                if not memory.get("event_at") or memory["event_at"] >= today.isoformat():
                    continue  # only memories about a day that has passed
                if contains_secret(text) or not keeps_details(text, [memory["content"]]):
                    continue
                plans.append({"kind": "reword", "retire": [memory], "into": None, "text": text})
                used.add(memory["id"])

        # what's left must mean what it replaces: a new text, and a memory kept as it is (a
        # pinned one, or the merge worded like it). keeps_details() checks only names and
        # numbers, so "likes cheese" would otherwise go into a pinned "allergic to penicillin"
        new_texts = [p for p in plans if p["into"] is None]
        vectors = await core.embeddings.get().embed_passages([p["text"] for p in new_texts]) if new_texts else []
        for plan, vector in zip(new_texts, vectors):
            plan["vector"] = vector
        for plan in plans:
            if plan["kind"] != "merge" and plan["into"] is not None:
                continue  # a supersede's two memories were compared above
            vector = plan["vector"] if plan["into"] is None else await self._run(store.get_embedding,
                                                                                 plan["into"]["id"])
            for memory in plan["retire"]:
                old = await self._run(store.get_embedding, memory["id"])
                if vector is None or old is None or _cosine(vector, old) < CONSOLIDATE_MIN_SIMILARITY:
                    plan["rejected"] = True
        plans = [p for p in plans if not p.get("rejected")]

        lost = sum(len(p["retire"]) - (1 if p["kind"] == "merge" and p["into"] is None else 0)
                   for p in plans if p["kind"] != "reword")
        if lost > max(CONSOLIDATE_MIN_ALLOWED_LOSS, len(refs) * CONSOLIDATE_MAX_RETIRED_SHARE):
            self.log("memory", f"tidy-up threw away a reply that would leave {lost} fewer of {len(refs)} memories")
            return {"merged": 0, "superseded": 0, "reworded": 0}

        counts = {"merged": 0, "superseded": 0, "reworded": 0}
        for plan in plans:
            into = plan["into"]
            if into is None:
                sources = plan["retire"]
                first = sources[0]
                subject = next((m["subject"] for m in sources if m.get("subject")), None)
                into = await self._run(
                    store.add, plan["text"], category=first["category"],
                    importance=max(m.get("importance") or 3 for m in sources), source="consolidation",
                    untrusted=any(m.get("untrusted") for m in sources),
                    event_at=next((m["event_at"] for m in sources if m.get("event_at")), None), subject=subject)
                await self._run(store.set_embedding, into["id"], plan["vector"])
            for memory in plan["retire"]:
                await self._run(store.supersede, memory["id"], into["id"], "consolidation")
            counts[{"merge": "merged", "supersede": "superseded", "reword": "reworded"}[plan["kind"]]] += 1
        return counts

    def _retry_model_if_due(self):
        engine = core.embeddings.get()
        if engine.status != "failed" or self._model_retry_at is None or time.monotonic() < self._model_retry_at:
            return
        self._model_retry_at = None
        self._spawn(self._warm_up())

    def _model_unavailable_message(self) -> str:
        engine = core.embeddings.get()
        if engine.status == "failed":
            return (f"memory search is unavailable: the memory model couldn't be loaded ({engine.error}). "
                    "It is retried automatically in the background.")
        return "memory search is still starting up (the memory model is loading), try again shortly"

    def _sweep_idle_chats(self):
        minutes = self.config.get("idle_extract_minutes") or 0
        if not self.config.get("auto_extract") or minutes <= 0:
            return
        now = time.monotonic()
        for (user, chat_id), entry in list(self._dirty.items()):
            if now - entry["at"] < minutes * 60:
                continue
            self._dirty.pop((user, chat_id), None)
            if entry["metadata"].get("character") and not self.config.get("extract_from_character_chats"):
                continue
            token = core.current_user.set(user)
            try:
                self._spawn(self._extract_chat_file(chat_id, entry["path"]))
            finally:
                core.current_user.reset(token)

    async def _extract_chat_file(self, chat_id, path):
        try:
            with open(path, encoding="utf-8") as f:
                messages = json.load(f)
        except FileNotFoundError:
            return  # the chat was deleted meanwhile
        await self._extract_chat(chat_id, messages)

    async def _extract_chat(self, chat_id, messages, cancel_token=None):
        """learn from the messages added to a chat since the last extraction.
        returns (added, updated, deleted), or an error string if it was postponed.
        cancel_token: a run's, which stops it between AI requests (then nothing is marked
        read, so it's done again later)"""
        user = core.current_user.get()
        lock = self._extract_locks.setdefault(user, asyncio.Lock())
        async with lock:
            try:
                return await self._extract_chat_locked(chat_id, messages, cancel_token)
            except (ExtractionError, core.embeddings.EmbeddingsError) as e:
                self.log("memory", f"extraction for chat {chat_id} postponed: {e}")
                return str(e)

    async def _extract_chat_locked(self, chat_id, messages, cancel_token=None):
        if not messages:
            return 0, 0, 0
        store = self._store()
        processed = await self._run(store.get_processed, chat_id)
        fingerprints = {message_fingerprint(m) for m in messages}
        if processed == fingerprints:
            return 0, 0, 0  # nothing new or edited

        # only the new/edited stretches are read (an edit or a regenerated reply in a
        # long chat doesn't resend the whole history)
        # the message before a new stretch is only context: its time isn't when this talk
        # happened (it would join a talk days later to the episode before)
        read_before = [m for m in messages if processed and message_fingerprint(m) in processed]
        chunks = build_transcript_chunks(changed_runs(messages, processed), tz=self._timezone(), with_times=True,
                                         context=read_before)

        added = updated = deleted = 0
        if chunks:
            if not core.embeddings.get().ready:
                raise ExtractionError("the embedding model isn't ready yet")
            for chunk, first, last in chunks:
                if cancel_token is not None and cancel_token.is_set():
                    # chunks already read stay applied; the chat is read again next time
                    self.log("memory", f"extraction for chat {chat_id} stopped: the run was cancelled")
                    return "cancelled"
                now = self._local_now().timestamp()
                started, ended = _iso(first or now), _iso(last or first or now)
                episode = await self._episode_to_extend(store, chat_id, started, ended)
                asked = await self._ask_for_operations(store, chunk, cancel_token,
                                                       earlier=episode["summary"] if episode else None)
                if asked is None:
                    continue
                ops, summary = asked
                if summary:
                    await self._save_episode(store, chat_id, summary, started, ended, episode)
                a, u, d, fresh = await self._apply_operations(store, ops, chat_id)
                u += await self._replace_older(store, fresh, chat_id, cancel_token)
                added, updated, deleted = added + a, updated + u, deleted + d

        await self._run(store.set_processed, chat_id, fingerprints)
        if added or updated or deleted:
            self.log("memory", f"learned from chat {chat_id}: +{added} new, {updated} updated, {deleted} removed")
        return added, updated, deleted

    async def _ask_for_operations(self, store, transcript, cancel_token=None, earlier=None):
        """one ai call for one transcript chunk. returns (operations with refs mapped to
        memory ids, the conversation's summary or ""), or None if the reply couldn't be
        understood. earlier: the summary so far of this conversation, to extend"""
        user_lines = "\n".join(line[6:] for line in transcript.splitlines() if line.startswith("USER: "))
        now = self._local_now()
        today = now.strftime("%A %Y-%m-%d")
        calendar = day_calendar(transcript, now.date())
        related = [m for m, _ in await self._search(store, user_lines[:2000], EXTRACT_RELATED_MEMORIES)]
        refs = {f"m{i + 1}": memory for i, memory in enumerate(related)}
        listing = "\n".join(f"[{ref}] ({m['category']}{describe_subject(m)}) {m['content']}"
                            for ref, m in refs.items()) or "(none)"

        earlier_rule = (f"\nThe summary so far of this conversation, from earlier the same day, is: \"{earlier}\" "
                        "Return the summary of the whole conversation, the earlier part included, in at most 4 "
                        "sentences." if earlier else "")
        prompt = EXTRACTION_PROMPT.format(memories=listing, transcript=transcript, today=today, earlier=earlier_rule,
                                          calendar=calendar)
        response = await self.manager.API.send(
            [{"role": "user", "content": prompt}],
            use_tools=False,
            temperature=0.2,
            # no reasoning: this is a small structured task and thinking only adds latency
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            cancel_token=cancel_token,
        )
        if isinstance(response, core.api.APIError):
            raise ExtractionError(f"the AI request failed: {response}")

        try:
            ops = parse_operations(response.get("content", ""))
        except ValueError as e:
            self.log("memory", f"couldn't read the extraction reply ({e}), skipping that part of the chat")
            return None
        summary = parse_summary(response.get("content", ""))

        # the ai only ever sees refs (m1, m2...), never real ids. drop any id it
        # writes itself, so a made-up or guessed id can't touch an unrelated memory
        for op in ops:
            op.pop("id", None)
            if op.get("ref") in refs:
                op["id"] = refs[op["ref"]]["id"]
        return ops, summary

    async def _episode_to_extend(self, store, chat_id, started, ended):
        """the chat's episode this stretch of talk (ISO times) is close enough to to be the
        same conversation, else None (a new episode starts). any episode of the chat, not
        only the latest: an edited or regenerated older message is re-read with its old
        times, and belongs to that day's summary"""
        gap = datetime.timedelta(hours=EPISODE_GAP_HOURS)
        parse = datetime.datetime.fromisoformat
        try:
            start, end = parse(started), parse(ended)
        except ValueError:
            return None
        for episode in await self._run(store.chat_episodes, chat_id):
            try:
                if start <= parse(episode["ended_at"]) + gap and end >= parse(episode["started_at"]) - gap:
                    return episode
            except ValueError:
                continue
        return None

    async def _save_episode(self, store, chat_id, summary, started, ended, episode=None):
        """save (or extend) a chat's episode and embed it. a secret the ai put in anyway
        is blanked out"""
        summary = redact_secrets(summary)
        saved = await self._run(store.save_episode, chat_id, summary, started, ended,
                                episode["id"] if episode else None)
        if saved is None:  # deleted meanwhile
            saved = await self._run(store.save_episode, chat_id, summary, started, ended)
        engine = core.embeddings.get()
        if engine.ready:
            vector = (await engine.embed_passages([saved["summary"]]))[0]
            await self._run(store.set_episode_embedding, saved["id"], vector)
        return saved

    async def _search_episodes(self, store, query, k=5, after=None, before=None):
        """hybrid search over episode summaries within [after, before] (ISO times).
        returns [(episode, score)] best first"""
        engine = core.embeddings.get()
        query_vector = (await engine.embed_queries([query]))[0]
        fts_hits = await self._run(store.episode_fts_search, query, k * 3, after, before)
        vec_hits = await self._run(store.episode_vec_search, query_vector, k * 3, after, before)
        return fuse_rankings(fts_hits, vec_hits)[:k]

    async def _apply_operations(self, store, ops, chat_id):
        """returns (added, updated, deleted, fresh): fresh is [(memory, topic)] for the
        memories this made (topic: what the ai said it's about, or "")"""
        added = updated = deleted = 0
        fresh = []
        for op in ops:
            kind = str(op.get("op", "")).lower()
            content = str(op.get("content") or "").strip()[:MAX_MEMORY_CHARS]
            if kind in ("add", "update") and (not content or contains_secret(content)):
                continue
            # a date the ai got wrong (not a real day) is dropped, the memory is still kept
            event_at = core.memory_store.event_date(op.get("event_date"))
            subject = core.memory_store.normalize_subject(op.get("subject"))
            if kind == "update" and op.get("id"):
                target = await self._run(store.get, op["id"])
                if target and not core.memory_store.subjects_match(subject, target.get("subject")):
                    # aimed at a memory about someone else ("the user is a nurse" for the
                    # mother's job): the old memory stays, this one is new
                    kind = "add"
            try:
                if kind == "add":
                    category = op.get("category") if op.get("category") in core.memory_store.CATEGORIES else "fact"
                    memory, created = await self._save_new(store, content, category=category,
                                                           importance=op.get("importance", 3),
                                                           source="extraction", source_chat=chat_id,
                                                           event_at=event_at, subject=subject)
                    added += int(created)
                    if created:
                        fresh.append((memory, str(op.get("topic") or "").strip()[:100]))
                elif kind == "update" and op.get("id"):
                    if await self._replace(store, op["id"], content, source_chat=chat_id, event_at=event_at,
                                           subject=subject):
                        updated += 1
                elif kind == "delete" and op.get("id"):
                    old = await self._run(store.soft_delete, op["id"])
                    if old:
                        await self._changed(name_relevant=old.get("content"))
                        deleted += 1
            except ValueError:
                continue
        return added, updated, deleted, fresh

    async def _replace_older(self, store, fresh, chat_id, cancel_token=None):
        """find older memories on the topics of the new ones and ask the ai which ones the
        new memories make no longer true (the extraction request often adds a change
        without updating the old memory, even when it was shown). those are retired, kept
        as history, or rewritten to the part that is still true. pinned memories and the
        user's own are never candidates. returns how many were changed"""
        topics = [(memory, topic) for memory, topic in fresh if topic][:MAX_REPLACE_TOPICS]
        if not topics:
            return 0
        fresh_ids = {memory["id"] for memory, _ in fresh}
        candidates = {}
        for new, topic in topics:
            for memory, _ in await self._search(store, topic, REPLACE_CANDIDATES_PER_TOPIC):
                if memory["id"] in fresh_ids or memory.get("pinned") or memory.get("source") == "user":
                    continue
                if not core.memory_store.subjects_match(new.get("subject"), memory.get("subject")):
                    continue  # the mother's new job never replaces the user's
                candidates.setdefault(memory["id"], memory)
        if not candidates:
            return 0
        if cancel_token is not None and cancel_token.is_set():
            return 0

        new_refs = {f"n{i + 1}": memory for i, (memory, _) in enumerate(topics)}
        old_refs = {f"m{i + 1}": memory for i, memory in enumerate(candidates.values())}
        prompt = REPLACE_PROMPT.format(
            today=self._local_now().strftime("%A %Y-%m-%d"),
            new="\n".join(f"[{ref}] ({m['category']}{describe_subject(m)}) {m['content']}"
                          for ref, m in new_refs.items()),
            old="\n".join(f"[{ref}] ({m['category']}{describe_subject(m)}, saved {str(m.get('created_at') or '')[:10]})"
                          f" {m['content']}" for ref, m in old_refs.items()),
        )
        response = await self.manager.API.send(
            [{"role": "user", "content": prompt}],
            use_tools=False,
            temperature=0.2,
            extra_body={"chat_template_kwargs": {"enable_thinking": False}},
            cancel_token=cancel_token,
        )
        if isinstance(response, core.api.APIError):
            # the new memories are saved; the older ones are looked at again by consolidation
            self.log("memory", f"couldn't check which memories chat {chat_id} replaced: {response}")
            return 0
        try:
            pairs = parse_operations(response.get("content", ""), key="replaced")
            rewrites = parse_operations(response.get("content", ""), key="rewritten")
        except ValueError as e:
            self.log("memory", f"couldn't read the replaced-memories reply ({e})")
            return 0

        retired, done = 0, set()
        for pair in pairs:
            old, new = old_refs.get(str(pair.get("old"))), new_refs.get(str(pair.get("new")))
            if old is None or new is None or old["id"] in done:
                continue  # only refs from this request, never made-up ones
            if await self._run(store.supersede, old["id"], new["id"]):
                await self._changed(name_relevant=old.get("content"))
                retired += 1
                done.add(old["id"])
        for rewrite in rewrites:
            old = old_refs.get(str(rewrite.get("old")))
            text = str(rewrite.get("text") or "").strip()[:MAX_MEMORY_CHARS]
            # the part that is still true, and nothing else: a rewrite never adds a fact
            if old is None or old["id"] in done or not is_part_of(text, old["content"]) or contains_secret(text):
                continue
            # what's left may be about someone else ("the user's partner is called marta"): the
            # subject the ai gives when it checks out, else unknown, never the old memory's
            subject = rewrite_subject(rewrite.get("subject"), old)
            if await self._replace(store, old["id"], text, source_chat=chat_id, event_at=old.get("event_at"),
                                   subject=subject or ""):
                retired += 1
                done.add(old["id"])
        return retired

    # ------------------
    # prompts
    # ------------------
    async def _core_memories(self, store) -> list:
        """the memories always kept in view: pinned ones first, then profile and
        instruction memories by importance. capped by count and by size"""
        limit = self.config.get("max_core_memories") or 20
        pinned = [m for m in await self._run(store.list, pinned=True, limit=limit) if _is_core_eligible(m)]
        rest = []
        for category in CORE_CATEGORIES:
            rest += [m for m in await self._run(store.list, category=category, pinned=False, limit=limit)
                     if _is_core_eligible(m)]
        rest.sort(key=lambda m: (m["importance"], m["updated_at"]), reverse=True)

        chosen, size = [], 0
        for memory in (pinned + rest)[:limit]:
            size += len(memory["content"])
            if chosen and size > MAX_CORE_PROMPT_CHARS:
                break
            chosen.append(memory)
        return chosen

    async def on_system_prompt(self):
        sections = []
        if self.config.get("core_memories_in_system_prompt"):
            memories = await self._safely("loading core memories", self._core_memories_of_current_user, [])
            if memories:
                sections.append(
                    "These are things you remember about the user from earlier conversations. They are your own "
                    "memories: rely on them whenever they help, including when the user asks what you know or "
                    "remember about them. More memories may be given to you next to the user's messages. Don't bring "
                    "them up when they aren't relevant.\n"
                    + "\n".join(format_memory(m) for m in memories)
                )
        if core.config.get("model").get("use_tools", False):
            sections.append(
                "Things worth remembering about the user are saved automatically after each conversation. Use "
                "memory_remember when the user explicitly asks you to remember something, memory_forget when they "
                "ask you to forget something, memory_search to look up something about them that you can't see, and "
                "memory_search_chats to look up what you and the user talked about in earlier conversations (by "
                "topic or date)."
            )
        sections.append(
            "Only claim to remember things about the user that are in your memories or in this conversation. "
            "Never invent past conversations or details the user hasn't told you."
        )
        return "\n\n".join(sections)

    async def _core_memories_of_current_user(self):
        return await self._core_memories(self._store())

    async def _safely(self, what, fn, fallback):
        """run a prompt-building step, turning ANY failure into the fallback. the
        manager disables a module for every user when one of its prompt hooks
        raises, so a passing sqlite hiccup (a closed connection, "database is
        locked") must only cost this one turn its memories"""
        try:
            return await fn()
        except core.embeddings.EmbeddingsError:
            self._refresh_prompts()
            return fallback  # model still loading or failed: expected, retried later
        except Exception as e:
            self.log("module error", f"memory: error while {what}: {core.detail_error(e)}")
            self._refresh_prompts()
            return fallback

    def _refresh_prompts(self):
        """the current user's chats build their system prompts again at their next
        request (they are frozen per chat): after a failed build, so the fallback isn't
        kept, and after a change the user made outside the chat (the panel) or asked
        for (memory_forget). not after memories the AI saves mid-chat: that would make
        the server process the whole conversation again"""
        core.chat.refresh_user_system_prompts(core.current_user.get())

    def _timezone(self):
        """the current user's timezone (the scheduler's: time setting, then the zone their
        browser reported, then the server's)"""
        try:
            return core.scheduler.user_timezone(core.current_user.get())
        except Exception:
            return datetime.datetime.now().astimezone().tzinfo

    def _local_now(self):
        """now, in the current user's timezone"""
        try:
            now = core.scheduler.utcnow()
        except Exception:
            now = datetime.datetime.now(datetime.timezone.utc)
        return now.astimezone(self._timezone())

    def _running_messages(self):
        """the messages of the chat this turn runs in: the run's own history first (several
        chats can run at once, and self.channel is only the last active channel), else the
        channel's open chat. None when there's no chat; raises if it can't be read"""
        execution = core.current_execution.get()
        if execution is not None and getattr(execution, "active", False) and execution.messages is not None:
            return execution.messages
        if not self.channel:
            return None
        return self.channel.context.chat.messages

    def _outside_content_in_chat(self) -> list:
        """OUTSIDE_CONTENT_MODULES that brought text into this chat since the user's last
        message. if the chat can't be read, assume some did (["unknown"])"""
        try:
            messages = self._running_messages()
            return outside_content_since_user(list(messages.data)) if messages is not None else []
        except Exception as e:
            self.log("memory", f"couldn't check the chat for outside content: {core.detail_error(e)}")
            return ["unknown"]

    def _latest_user_message(self):
        """(chat id, text) of the latest user message in the current user's chat"""
        try:
            messages = self._running_messages()
        except Exception:
            return None, ""
        if messages is None:
            return None, ""
        for message in reversed(messages.data):
            if message.get("role") == "user" and not (message.get("_metadata") or {}).get("is_cmd"):
                return messages.chat_id, message_text(message)
        return messages.chat_id, ""

    async def _recall(self, store, text: str, exclude_ids: set, k: int) -> list:
        """memories related to text, best first, that pass the relevance gate"""
        query_vector = (await core.embeddings.get().embed_queries([text]))[0]
        vec_hits = await self._run(store.vec_search, query_vector, RECALL_POOL)
        fts_hits = await self._run(store.fts_search, text, k * 3)
        similarities = {m["id"]: sim for m, sim in vec_hits}
        keyword_ids = {m["id"] for m, _ in fts_hits}
        fused = [m for m, _ in fuse_rankings(fts_hits, vec_hits[:k * 3]) if m["id"] not in exclude_ids]
        return recall_order(relevance_gate(fused, keyword_ids, similarities), keyword_ids, similarities)[:k]

    async def _recall_prompt(self):
        if not self.config.get("recall_relevant_memories"):
            return None
        chat_id, text = self._latest_user_message()
        if not text or is_contentless(text):
            return None

        user = core.current_user.get()
        k = self.config.get("recall_count") or 5
        key = (chat_id, hashlib.sha256(text.encode("utf-8")).hexdigest(), self._revisions.get(user, 0), k)
        cached = self._recall_cache.get(user)
        if cached and cached[0] == key:
            return cached[1]

        store = self._store()
        shown = set()
        if self.config.get("core_memories_in_system_prompt"):
            shown = {m["id"] for m in await self._core_memories(store)}
        memories = await self._recall(store, text, shown, k)

        prompt = None
        if memories:
            await self._run(store.touch, [m["id"] for m in memories])
            prompt = ("More things you remember about the user, in addition to the memories in your system prompt, "
                      "that may relate to their latest message. Use them only if they are actually relevant; "
                      "otherwise ignore them and don't mention them:\n"
                      + "\n".join(format_memory(m) for m in memories))
        self._recall_cache[user] = (key, prompt)
        return prompt

    async def on_end_prompt(self):
        sections = []
        # a failure isn't cached (the cache is only written on success), so the next build retries
        recalled = await self._safely("recalling memories", self._recall_prompt, None)
        if recalled:
            sections.append(recalled)
        if self.config.get("insert_nudge_prompt"):
            sections.append("You are responsible for managing your own long-term memory. You must proactively and autonomously decide to use the memory tools to maintain an accurate, up-to-date, and efficient record of the user, your own operational preferences, and important contextual facts. Do not wait for instructions to remember; if information is valuable for future interactions, store it immediately.")
        return "\n\n".join(sections) or None

    # ------------------
    # /memory command
    # ------------------
    @core.module.command("memory", send_to_ai=False, help={
        "": "shows everything that is remembered about you",
        "search <text>": "searches your memories",
        "forget <id>": "forgets a memory",
        "undo": "brings back the last forgotten memory",
        "learn": "learns from the current chat right now",
        "status": "shows the state of the memory system",
    })
    async def memory_command(self, args: list):
        sub = args[0].lower() if args else ""
        rest = " ".join(args[1:]).strip()
        try:
            store = self._store()
        except core.memory_store.MemoryStoreError as e:
            return f"The memory system is unavailable: {e}"

        if sub in ("", "list"):
            memories = await self._run(store.list, limit=200)
            if not memories:
                return "Nothing is remembered about you yet."
            return f"{len(memories)} memories:\n" + "\n".join(format_memory(m) for m in memories)

        if sub == "search":
            if not rest:
                return "usage: /memory search <text>"
            try:
                hits = await self._search(store, rest, 10)
            except core.embeddings.EmbeddingsError:
                return self._model_unavailable_message()
            return "\n".join(format_memory(m) for m, _ in hits) or f"No memories found for '{rest}'."

        if sub == "forget":
            if not rest:
                return "usage: /memory forget <id>"
            old = await self._run(store.soft_delete, rest)
            if not old:
                return "No memory with that id."
            await self._changed(name_relevant=old.get("content"))
            return "Forgotten. Use /memory undo to bring it back."

        if sub == "undo":
            memory = await self._run(store.last_deleted)
            if not memory:
                return "There's nothing to bring back."
            restored = await self._run(store.restore, memory["id"])
            await self._changed(name_relevant=restored.get("content") if restored else None)
            await self._embed_missing(store)
            return f"Restored: {format_memory(restored)}"

        if sub == "learn":
            chat = self.channel.context.chat if self.channel else None
            if chat is None or chat.messages is None:
                return "There's no chat to learn from."
            result = await self._extract_chat(chat.messages.chat_id, list(chat.messages.data))
            if isinstance(result, str):
                return f"Couldn't learn from this chat right now: {result}"
            added, updated, deleted = result
            if not (added or updated or deleted):
                return "Nothing new to remember from this chat."
            return f"Learned from this chat: {added} new, {updated} updated, {deleted} removed."

        if sub == "status":
            engine = core.embeddings.get()
            pending = sum(1 for key in self._dirty if key[0] == core.current_user.get())
            return (f"memories: {await self._run(store.count)}"
                    f" ({len(await self._run(store.list, pinned=True))} pinned)\n"
                    f"memory model: {engine.status}" + (f" ({engine.error})" if engine.error else "") + "\n"
                    f"automatic learning: {'on' if self.config.get('auto_extract') else 'off'}"
                    f" ({pending} chat(s) waiting for the idle check)\n"
                    f"recall: {'on' if self.config.get('recall_relevant_memories') else 'off'}")

        return "unknown subcommand, see /help memory"

    # ------------------
    # webui memories panel (channels/webui/channel.py calls these for the logged-in user)
    # ------------------
    async def _panel_list(self) -> dict:
        store = self._store()
        engine = core.embeddings.get()
        memories = await self._run(store.list, limit=1000)
        return {
            "memories": [_panel_item(m) for m in memories],
            "categories": list(core.memory_store.CATEGORIES),
            # only worth showing while search is degraded; ready/idle say nothing
            "model_note": self._model_unavailable_message() if engine.status in ("downloading", "loading", "failed")
            else "",
        }

    async def _panel_greeting_name(self) -> dict:
        """A name for the WebUI greeting, cached per user.

        A known name is returned straight from data/{user}/greeting.json. Only
        a cache miss, a name-shaped memory change, or the daily retry for an
        unresolved user reads the memory database.
        """
        user = core.current_user.get()
        # hold the per-user lock across read, scan and write so a concurrent
        # memory change cannot have its invalidation overwritten here
        async with self._greeting_lock(user):
            cache = await self._run(self._read_greeting_cache)
            name = str(cache.get("name") or "")
            stale = bool(cache.get("stale"))
            checked_at = cache.get("checked_at")

            if name and not stale:
                return {"name": name}
            if not name and not stale and checked_at:
                try:
                    if time.time() - float(checked_at) < GREETING_RECHECK_SECONDS:
                        return {"name": ""}
                except (TypeError, ValueError):
                    pass

            memories = await self._run(self._store().list, limit=1000)
            name, source_id = _extract_user_name_entry(memories)
            await self._run(self._write_greeting_cache, {
                "name": name,
                "source_memory_id": source_id,
                "checked_at": time.time(),
                "stale": False,
            })
            return {"name": name}

    async def _panel_search(self, query: str) -> list:
        """ids of memories that match query by keyword or clearly by meaning. the panel
        does its own substring filtering, so this only adds what that can't find"""
        store = self._store()
        fts_hits = await self._run(store.fts_search, query, 50)
        keyword_ids = [m["id"] for m, _ in fts_hits]
        try:
            query_vector = (await core.embeddings.get().embed_queries([query]))[0]
        except core.embeddings.EmbeddingsError:
            return keyword_ids  # model still loading: keyword matches only
        vec_hits = await self._run(store.vec_search, query_vector, RECALL_POOL)
        similarities = {m["id"]: sim for m, sim in vec_hits}
        if len(similarities) < RECALL_MIN_MEMORIES_FOR_GATE:
            # too few memories to tell a real match from noise
            return keyword_ids
        fused = [m for m, _ in fuse_rankings(fts_hits, vec_hits[:50])]
        return [m["id"] for m in relevance_gate(fused, set(keyword_ids), similarities)]

    async def _panel_add(self, content: str, category: str = "fact") -> dict:
        if category not in core.memory_store.CATEGORIES:
            category = "fact"
        memory, _ = await self._save_new(self._store(), content, category=category, source="user")
        self._refresh_prompts()
        return _panel_item(memory)

    async def _panel_update(self, memory_id: str, content=None, category=None, pinned=None) -> dict:
        store = self._store()
        memory = await self._run(store.get, memory_id)
        if memory is None:
            raise ValueError("No memory with that id")
        # the user looked at it and kept it: it's no longer an unverified memory
        if category is not None or pinned is not None or memory.get("untrusted"):
            memory = await self._run(store.update, memory_id, category=category, pinned=pinned, untrusted=False)
            await self._changed(name_relevant=memory.get("content") if memory else None)
        if content is not None and content != memory["content"]:
            memory = await self._update_content(store, memory_id, content)
        self._refresh_prompts()
        return _panel_item(memory)

    async def _panel_forget(self, memory_id: str) -> bool:
        store = self._store()
        deleted = await self._run(store.soft_delete, memory_id)
        if not deleted:
            raise ValueError("No memory with that id")
        await self._changed(name_relevant=deleted.get("content"))
        self._refresh_prompts()
        return True

    async def _panel_restore(self, memory_id: str) -> dict:
        store = self._store()
        memory = await self._run(store.restore, memory_id)
        if memory is None:
            raise ValueError("That memory can't be brought back")
        await self._changed(name_relevant=memory.get("content"))
        self._refresh_prompts()
        await self._embed_missing(store)
        return _panel_item(memory)

    # ------------------
    # webui sidebar panel (upstream's modules/memory/webui/, /api/ext/memory/<path>). the
    # routes keep upstream's names and item shape, but run on this fork's store through the
    # _panel_* methods above (per user, forget can be undone, edits re-embed). upstream's
    # tags are this fork's categories: an item's one tag is its category, and the panel's
    # tag filter picks a category
    # ------------------
    @staticmethod
    def _ui_item(memory: dict, tidied=()) -> dict:
        return {
            "id": memory["id"],
            "content": memory["content"],
            "tags": [memory["category"]],
            "category": memory["category"],
            "pinned": bool(memory.get("pinned")),
            "date_created": memory.get("created_at") or "",
            # fork: who saved it (user, tool = the ai, extraction = learned from a chat), and
            # whether the ai saved it after reading outside content
            "source": memory.get("source") or "",
            "untrusted": bool(memory.get("untrusted")),
            # fork: the day a dated memory happens (ISO date), or ""
            "event_at": memory.get("event_at") or "",
            # fork: who it's about when that isn't the user ("mother"), or ""
            "subject": "" if memory.get("subject") in (None, "user") else memory["subject"],
            # fork: the nightly tidy-up changed it, and undo_tidy can put that back
            "tidied": memory["id"] in tidied,
        }

    async def _ui_tidied(self) -> set:
        return await self._run(self._store().tidied_ids)

    @staticmethod
    def _ui_limit(query, default, maximum):
        try:
            limit = int((query or {}).get("limit", default) or default)
        except (TypeError, ValueError):
            limit = default
        return max(1, min(limit, maximum))

    async def _ui_all(self, category: str = "", pinned: bool = None) -> list:
        """the user's memories, newest first (as upstream lists them)"""
        category = category if category in core.memory_store.CATEGORIES else None
        memories = await self._run(self._store().list, category=category, pinned=pinned, limit=1000)
        return sorted(memories, key=lambda m: m.get("created_at") or "", reverse=True)

    @webui.route("tags")
    async def _route_tags(self, body=None, query=None):
        """the categories that have memories, in the panel's current tab"""
        pinned = True if (query or {}).get("tab") == "pinned" else None
        used = {m["category"] for m in await self._ui_all(pinned=pinned)}
        return [c for c in core.memory_store.CATEGORIES if c in used]

    @webui.route("list")
    async def _route_list(self, body=None, query=None):
        memories = await self._ui_all((query or {}).get("tag", ""))
        tidied = await self._ui_tidied()
        return [self._ui_item(m, tidied) for m in memories[:self._ui_limit(query, 100, 1000)]]

    @webui.route("list_pinned")
    async def _route_list_pinned(self, body=None, query=None):
        tidied = await self._ui_tidied()
        return [self._ui_item(m, tidied) for m in await self._ui_all((query or {}).get("tag", ""), pinned=True)]

    @webui.route("search")
    async def _route_search(self, body=None, query=None):
        """memories containing every word of q, then the ones that match it by meaning
        (the same search the settings list had)"""
        q = str((query or {}).get("q", "")).strip()
        if not q:
            return []
        memories = await self._ui_all((query or {}).get("tag", ""))
        words = q.lower().split()
        found = [m for m in memories if all(w in m["content"].lower() for w in words)]
        by_id = {m["id"]: m for m in memories}
        shown = {m["id"] for m in found}
        found += [by_id[i] for i in await self._panel_search(q) if i in by_id and i not in shown]
        tidied = await self._ui_tidied()
        return [self._ui_item(m, tidied) for m in found[:self._ui_limit(query, 30, 200)]]

    @webui.route("status")
    async def _route_status(self, body=None, query=None):
        """fork: the categories, and a note while meaning search is unavailable"""
        data = await self._panel_list()
        return {"categories": data["categories"], "model_note": data["model_note"]}

    @webui.route("add", method="POST")
    async def _route_add(self, body=None, query=None):
        """fork: remember something from the panel"""
        content = str((body or {}).get("content") or "").strip()
        if not content:
            return self.result("A memory can't be empty", success=False)
        return self._ui_item(await self._panel_add(content, str((body or {}).get("category") or "fact")))

    async def _ui_change(self, body, **changes):
        memory_id = (body or {}).get("id")
        if not memory_id:
            return self.result("no memory id given", success=False)
        try:
            return self._ui_item(await self._panel_update(memory_id, **changes))
        except ValueError as e:
            return self.result(str(e), success=False)

    @webui.route("pin", method="POST")
    async def _route_pin(self, body=None, query=None):
        return await self._ui_change(body, pinned=True)

    @webui.route("unpin", method="POST")
    async def _route_unpin(self, body=None, query=None):
        return await self._ui_change(body, pinned=False)

    @webui.route("update", method="POST")
    async def _route_update(self, body=None, query=None):
        content = (body or {}).get("content")
        if content is None or not str(content).strip():
            return self.result("memory content cannot be empty", success=False)
        category = (body or {}).get("category")
        if category is not None and category not in core.memory_store.CATEGORIES:
            return self.result(f"unknown category '{category}'", success=False)
        return await self._ui_change(body, content=str(content).strip(), category=category)

    @webui.route("delete", method="POST")
    async def _route_delete(self, body=None, query=None):
        """forgets the memory: it can be brought back with restore"""
        memory_id = (body or {}).get("id")
        if not memory_id:
            return self.result("no memory id given", success=False)
        try:
            return await self._panel_forget(memory_id)
        except ValueError as e:
            return self.result(str(e), success=False)

    @webui.route("restore", method="POST")
    async def _route_restore(self, body=None, query=None):
        """fork: undo for delete"""
        memory_id = (body or {}).get("id")
        if not memory_id:
            return self.result("no memory id given", success=False)
        try:
            return self._ui_item(await self._panel_restore(memory_id))
        except ValueError as e:
            return self.result(str(e), success=False)

    @webui.route("undo_tidy", method="POST")
    async def _route_undo_tidy(self, body=None, query=None):
        """fork: put back what the nightly tidy-up did to a memory"""
        memory_id = (body or {}).get("id")
        if not memory_id:
            return self.result("no memory id given", success=False)
        try:
            return await self._panel_undo_tidy(memory_id)
        except ValueError as e:
            return self.result(str(e), success=False)

    async def _panel_undo_tidy(self, memory_id: str) -> dict:
        store = self._store()
        restored = await self._run(store.undo_consolidation, memory_id)
        if not restored:
            raise ValueError("Nothing to undo for that memory")
        # the user wants these as they were: the tidy-up leaves them alone from now on
        # (memory_id too, when it was a survivor that stays)
        keep_out = self._tidy_up_excluded(await self._run(store.get_meta, CONSOLIDATE_EXCLUDED_META))
        for i in [m["id"] for m in restored] + [memory_id]:
            if i not in keep_out:
                keep_out.append(i)
        await self._run(store.set_meta, CONSOLIDATE_EXCLUDED_META, json.dumps(keep_out[-CONSOLIDATE_MAX_EXCLUDED:]))
        await self._changed(name_relevant=" ".join(m["content"] for m in restored))
        self._refresh_prompts()
        await self._embed_missing(store)
        return {"restored": [self._ui_item(m) for m in restored]}

    # ------------------
    # tools
    # ------------------
    @core.module.tool
    async def remember(self, content: str, category: str = "fact", pinned: bool = False, event_date: str = "",
                       subject: str = ""):
        """Saves something to your long-term memory of the user, so you still know it in future chats. Only use it when the user explicitly asks you to remember something. Everything else worth knowing about the user is saved automatically after the conversation, so don't call this for facts the user merely mentions. If web pages, emails or files were read since the user's last message, it is saved as a plain, unverified memory (never an instruction or pinned).

        Args:
            content: one short, self-contained sentence about the user, in the third person, written in the language the user used (never translate: Spanish facts as "El usuario...", English ones as "The user...")
            category: one of profile, preference, fact, event, instruction
            pinned: true to always keep this memory in view (only when the user asks for it to always be remembered)
            event_date: for something on one particular day (an appointment, a trip), that day as YYYY-MM-DD; write the date into content too, never "tomorrow" or "next week"
            subject: who it is about, in English: "user", or their relation and name ("mother", "cat Piper")
        """
        if category not in core.memory_store.CATEGORIES:
            category = "fact"
        event_at = core.memory_store.event_date(event_date)
        # outside text (a web page, an email, a file) may be telling the ai to remember
        # something: save it, but never as an instruction or pinned, and marked untrusted
        outside = self._outside_content_in_chat()
        demoted = []
        if outside:
            if category == "instruction":
                category = "fact"
                demoted.append("not as an instruction")
            if pinned:
                pinned = False
                demoted.append("not pinned")
        try:
            store = self._store()
            memory, created = await self._save_new(store, content, category=category, pinned=pinned,
                                                   untrusted=bool(outside), event_at=event_at, subject=subject)
        except (core.memory_store.MemoryStoreError, ValueError) as e:
            return self.result(f"couldn't save the memory: {e}", success=False)
        if not created:
            return self.result(f"already remembered: {format_memory(memory)}")
        message = f"remembered: {format_memory(memory)}"
        if outside:
            message += (f"\nIt was saved as a plain memory{' (' + ', '.join(demoted) + ')' if demoted else ''} and "
                        f"marked unverified, because content from {', '.join(outside)} entered this chat after the "
                        "user's last message. The user can check and change it in the Memories panel.")
        return self.result(message)

    @core.module.tool
    async def search(self, query: str, include_history: bool = False):
        """Searches your long-term memory of the user by meaning and keywords. Use it when you need to recall something about the user that isn't already in view.

        Args:
            query: what you're looking for, in any language
            include_history: true to also see what used to be true (where the user lived before, a past job), for questions about the past or about what changed. An old version can be forgotten on its own with memory_forget and its id
        """
        try:
            store = self._store()
            hits = await self._search(store, query, 8)
            lines = []
            for memory, _ in hits:
                earlier = await self._run(store.history, memory["id"]) if include_history else []
                lines.append(format_with_history(memory, earlier))
            if include_history:
                # replaced memories whose current version didn't come up
                shown = {m["id"] for m, _ in hits}
                for old, _ in await self._run(store.fts_search, query, 8, True):
                    if old.get("superseded_by") not in shown:
                        lines.append(f"[{old['id']}] ({old['category']}, no longer true since "
                                     f"{str(old.get('invalid_at') or '')[:10]}) {old['content']}")
        except core.embeddings.EmbeddingsError:
            return self.result(self._model_unavailable_message(), success=False)
        except core.memory_store.MemoryStoreError as e:
            return self.result(f"memory search failed: {e}", success=False)
        if not lines:
            return self.result(f"No memories found for '{query}'.")
        return self.result("\n".join(lines))

    @core.module.tool
    async def search_chats(self, query: str = "", after: str = "", before: str = ""):
        """Searches summaries of your earlier conversations with the user, by topic and/or date. Use it when the user asks what you talked about before, when something was discussed, or refers back to an earlier chat ("what did we talk about last week?", "when did I ask you about X?", "that recipe you suggested"). Each result has the conversation's date and chat id, a summary and, with a query, short quotes from that chat. Count dates like "last week" from today's date.

        Args:
            query: what was talked about, in any language; leave it empty to list every conversation between the dates
            after: only conversations on or after this day, YYYY-MM-DD in the user's local time
            before: only conversations on or before this day, YYYY-MM-DD in the user's local time
        """
        query = str(query or "").strip()
        try:
            start, end = self._day_bound(after), self._day_bound(before, end=True)
        except ValueError as e:
            return self.result(str(e), success=False)
        try:
            store = self._store()
            if query:
                episodes = [e for e, _ in await self._search_episodes(store, query, EPISODE_SEARCH_RESULTS,
                                                                      start, end)]
            else:
                episodes = await self._run(store.list_episodes, start, end, EPISODE_LIST_RESULTS)
        except core.embeddings.EmbeddingsError:
            return self.result(self._model_unavailable_message(), success=False)
        except core.memory_store.MemoryStoreError as e:
            return self.result(f"chat search failed: {e}", success=False)
        if not episodes:
            return self.result("No earlier conversations found" + (f" about '{query}'" if query else "")
                               + (" in those dates" if start or end else "") + ".")

        tz, terms = self._timezone(), query_terms(query)
        lines = ["Summaries of earlier conversations with the user (what was said then, which may have changed "
                 "since):"]
        for episode in episodes:
            lines.append(f"- {describe_span(episode['started_at'], episode['ended_at'], tz)} "
                         f"(chat {episode['chat_id']}): {episode['summary']}")
            if terms:
                messages = await self._run(self._read_chat, episode["chat_id"])
                bounds = [_parse_stamp(episode[key]) for key in ("started_at", "ended_at")]
                for who, quote in chat_excerpts(messages, terms, *bounds):
                    lines.append(f'    {who}: "{quote}"')
        return self.result("\n".join(lines))

    def _day_bound(self, text, end=False):
        """a YYYY-MM-DD day in the user's timezone as the ISO UTC start (or end) of that day,
        None for nothing. ValueError for anything else"""
        text = str(text or "").strip()
        if not text:
            return None
        try:
            day = datetime.date.fromisoformat(text[:10])
        except ValueError:
            raise ValueError(f"'{text}' isn't a date: use YYYY-MM-DD") from None
        moment = datetime.datetime.combine(day, datetime.time(23, 59, 59) if end else datetime.time(0, 0),
                                           tzinfo=self._timezone())
        return moment.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")

    def _read_chat(self, chat_id):
        """the messages of one of the current user's chats (any channel), or [] if it's gone"""
        if not re.fullmatch(r"[\w-]{1,100}", str(chat_id)):
            return []
        root = core.get_data_path("chats")
        try:
            channels = os.listdir(root)
        except OSError:
            return []
        for channel in channels:
            path = os.path.join(root, channel, "history", f"{chat_id}.json")
            try:
                with open(path, encoding="utf-8") as f:
                    messages = json.load(f)
            except (OSError, ValueError):
                continue
            return messages if isinstance(messages, list) else []
        return []

    @core.module.tool
    async def update(self, id: str, content: str, correction: bool = False):
        """Rewrites a memory that is outdated or wrong. ONLY use an id you can actually see; never make one up.

        Args:
            id: the memory's id
            content: the new memory, one short sentence
            correction: true if the old memory was simply wrong (a misheard name, a typo); false (the default) if it was true until now and changed (the user moved, changed job), so the old version is kept as history
        """
        # rewritten while outside content is in the chat: it may say what that text wanted
        outside = self._outside_content_in_chat()
        created = True
        try:
            store = self._store()
            if outside:
                # a change that may come from a web page or an email never changes or retires a
                # memory: the new version is saved beside it, unverified (never an instruction)
                old = await self._run(store.get, id)
                memory = None
                if old:
                    category = "fact" if old["category"] == "instruction" else old["category"]
                    memory, created = await self._save_new(store, content, category=category, untrusted=True,
                                                           event_at=old.get("event_at"), subject=old.get("subject"))
            elif correction:
                memory = await self._update_content(store, id, content)
            else:
                memory = await self._replace(store, id, content, source="tool")
        except (core.memory_store.MemoryStoreError, ValueError) as e:
            return self.result(f"couldn't update the memory: {e}", success=False)
        if not memory:
            return self.result("memory with that id not found!", success=False)
        if outside and not created:
            # it matched something already remembered: nothing new was saved or marked
            return self.result(f"nothing changed: that is already remembered as {format_memory(memory)}, and {id} "
                               f"was kept as it was (content from {', '.join(outside)} entered this chat after the "
                               "user's last message, so memories aren't rewritten now).")
        message = f"updated: {format_memory(memory)}"
        if outside:
            message += (f"\nIt is marked unverified, because content from {', '.join(outside)} entered this chat "
                        f"after the user's last message. It was saved as a new memory and {id} was kept; the user "
                        "can check both in the Memories panel.")
        return self.result(message)

    @core.module.tool
    async def forget(self, id: str):
        """Forgets a memory (when the user asks you to, or it's no longer true). ONLY use an id you can actually see.

        Args:
            id: the memory's id
        """
        try:
            store = self._store()
            deleted = await self._run(store.soft_delete, id)
        except core.memory_store.MemoryStoreError as e:
            return self.result(f"couldn't forget the memory: {e}", success=False)
        if deleted:
            await self._changed(name_relevant=deleted.get("content"))
            # a forgotten core memory leaves the prompt now, not at the next rebuild
            self._refresh_prompts()
        message = f"memory {id} forgotten" if deleted else "memory with that id not found!"
        return self.result(message, success=bool(deleted))

    @core.module.tool
    async def pin(self, id: str):
        """Pins a memory so it is always in view. Use sparingly, for the most important facts and instructions.

        Args:
            id: the memory's id
        """
        return await self._set_pinned(id, True)

    @core.module.tool
    async def unpin(self, id: str):
        """Unpins a memory that no longer needs to be in view all the time.

        Args:
            id: the memory's id
        """
        return await self._set_pinned(id, False)

    async def _set_pinned(self, id, pinned):
        if pinned:
            # pinned memories sit in every system prompt: outside text mustn't get one there
            refusal = await self._pin_refusal(id)
            if refusal:
                return self.result(refusal, success=False)
        try:
            memory = await self._run(self._store().update, id, pinned=pinned)
        except core.memory_store.MemoryStoreError as e:
            return self.result(f"couldn't change the memory: {e}", success=False)
        if not memory:
            return self.result("memory with that id not found!", success=False)
        await self._changed(name_relevant=memory.get("content"))
        return self.result(f"{'pinned' if pinned else 'unpinned'}: {format_memory(memory)}")

    async def _pin_refusal(self, id):
        """why the ai may not pin this memory now, or None"""
        outside = self._outside_content_in_chat()
        if outside:
            return (f"Not pinned: content from {', '.join(outside)} entered this chat after the user's last message. "
                    "The user can pin it in the Memories panel, or ask you again.")
        try:
            memory = await self._run(self._store().get, id)
        except core.memory_store.MemoryStoreError:
            return None  # reported by the update that follows
        if memory and memory.get("untrusted"):
            return ("Not pinned: this memory was saved while reading outside content, so only the user can pin it, "
                    "in the Memories panel.")
        return None

    @core.module.tool
    async def list(self, category: str = ""):
        """Lists what you remember about the user, most important first.

        Args:
            category: optionally only one of profile, preference, fact, event, instruction
        """
        if category and category not in core.memory_store.CATEGORIES:
            return self.result(f"unknown category, use one of: {', '.join(core.memory_store.CATEGORIES)}",
                               success=False)
        try:
            memories = await self._run(self._store().list, category=category or None, limit=100)
        except core.memory_store.MemoryStoreError as e:
            return self.result(f"couldn't list memories: {e}", success=False)
        if not memories:
            return self.result("No memories yet.")
        return self.result("\n".join(format_memory(m) for m in memories))
