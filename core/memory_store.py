"""
per-user long-term memory storage: one sqlite file per user (data/{username}/memory.db)

- memories: the source of truth (soft deletes via deleted_at). a memory that stopped
  being true is kept as history: invalid_at + superseded_by point to what replaced it.
  "live" means neither deleted nor replaced; everything except history() and
  include_superseded=True sees live memories only
- memories_fts: fts5 keyword index over content + tags, kept in sync by triggers
- memories_vec: sqlite-vec index of the embeddings (cosine), rowid = memories.pk.
  only created once configure_embeddings() knows the model + dimension
- extraction_state: per chat, the fingerprints of the messages already learned
  from, so automatic extraction only ever reads messages that are new or edited
- episodes: short dated summaries of conversations (a chat's talk on one day or so),
  with their own fts index (episodes_fts) and vector index (episodes_vec, same model)

schema versions (upgraded in place by _init_schema(), never downgraded):
1: the tables above
2: memories.untrusted: saved by the AI after outside content (web pages, mail,
   files...) entered the chat, so it may have been planted there (see the memory
   module's memory_remember). such memories never become core instructions
3: memories.event_at: the day a dated memory happens or happened (ISO date,
   "2026-12-15"), resolved from what the user said ("next tuesday") at extraction
4: memories.valid_from / invalid_at / superseded_by: history instead of overwriting.
   a changed fact becomes a new memory and the old one is retired (supersede()), so
   "where did I live before?" can still be answered (history())
5: memories.subject: who or what the memory is about ("user", "mother", "cat piper"),
   normalized by normalize_subject(). NULL (everything saved before) means unknown,
   which matches any subject
6: the episodes tables (conversation summaries for searching past chats)

sqlite-vec is required: if it can't be loaded the store refuses to open
(MemoryStoreError), there is no keyword-only fallback.

this file deliberately doesn't import core, so it can be unit tested on its own.
all methods are blocking; callers on the event loop should use asyncio.to_thread().
"""
import datetime
import json
import os
import re
import sqlite3
import struct
import threading

import ulid

SCHEMA_VERSION = 7

CATEGORIES = ("profile", "preference", "fact", "event", "instruction")
SOURCES = ("tool", "extraction", "user", "consolidation")

MAX_EMBED_DIM = 8192
MAX_FTS_TERMS = 32

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)

# function words that carry no meaning on their own. without these a spanish
# message like "¿qué tal la playa?" keyword-matches nearly every spanish memory
# through "la"/"el"/"de" (and english ones through "the"/"what"/"is")
STOPWORDS = frozenset("""
a about after again all also am an and any are as at be because been before being but by can could did do
does doing down for from had has have having he her here hers him his how i if in into is it its just me
more most my no nor not now of off on once only or other our out over own same she should so some such
than that the their them then there these they this those through to too under until up very was we were
what when where which while who whom why will with would you your yours
al algo como con cual cuando de del desde donde el ella ellas ellos en era es esa ese eso esta este esto
estoy fue ha hay la las le les lo los mas me mi mis muy no nos o para pero por que qué quien se si sin sobre
son su sus tal te tu tus un una uno unos y ya yo cómo cuál cuándo dónde quién
""".split())

_COLUMNS = (
    "pk, id, content, category, tags, pinned, importance, source, source_chat, "
    "created_at, updated_at, last_used, use_count, deleted_at, untrusted, event_at, "
    "valid_from, invalid_at, superseded_by, subject, retired_by"
)

# a live memory: not deleted and not replaced by a newer one (see the schema notes)
_LIVE = "deleted_at IS NULL AND invalid_at IS NULL"
_LIVE_M = "m.deleted_at IS NULL AND m.invalid_at IS NULL"


def content_key(text: str) -> str:
    """normalized form of a memory's text (lowercase words only), so exact repeats
    can be found with one indexed lookup ("The user likes JAZZ." == "the user likes jazz")"""
    return " ".join(_TOKEN_RE.findall(str(text or "").lower()))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS memories (
    pk          INTEGER PRIMARY KEY,
    id          TEXT UNIQUE NOT NULL,
    content     TEXT NOT NULL,
    content_key TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT 'fact',
    tags        TEXT NOT NULL DEFAULT '',
    pinned      INTEGER NOT NULL DEFAULT 0,
    importance  INTEGER NOT NULL DEFAULT 3,
    source      TEXT NOT NULL DEFAULT 'tool',
    source_chat TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    last_used   TEXT,
    use_count   INTEGER NOT NULL DEFAULT 0,
    deleted_at  TEXT,
    untrusted   INTEGER NOT NULL DEFAULT 0,
    event_at    TEXT,
    valid_from  TEXT,
    invalid_at  TEXT,
    superseded_by TEXT,
    subject     TEXT,
    retired_by  TEXT
);

CREATE INDEX IF NOT EXISTS memories_live ON memories(deleted_at, category);
CREATE INDEX IF NOT EXISTS memories_content_key ON memories(content_key);
CREATE INDEX IF NOT EXISTS memories_superseded_by ON memories(superseded_by);

-- no porter stemmer: it's english-only and mangles other languages (we have
-- spanish speaking users). remove_diacritics makes "cafe" match "café"
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, tags,
    content='memories', content_rowid='pk',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, tags) VALUES (new.pk, new.content, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, tags) VALUES ('delete', old.pk, old.content, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content, tags ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, tags) VALUES ('delete', old.pk, old.content, old.tags);
    INSERT INTO memories_fts(rowid, content, tags) VALUES (new.pk, new.content, new.tags);
END;

-- a conversation summary. started_at / ended_at: the first and last message it covers
CREATE TABLE IF NOT EXISTS episodes (
    pk         INTEGER PRIMARY KEY,
    id         TEXT UNIQUE NOT NULL,
    chat_id    TEXT NOT NULL,
    summary    TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at   TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS episodes_chat ON episodes(chat_id, ended_at);
CREATE INDEX IF NOT EXISTS episodes_ended ON episodes(ended_at);

CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
    summary,
    content='episodes', content_rowid='pk',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON episodes BEGIN
    INSERT INTO episodes_fts(rowid, summary) VALUES (new.pk, new.summary);
END;

CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON episodes BEGIN
    INSERT INTO episodes_fts(episodes_fts, rowid, summary) VALUES ('delete', old.pk, old.summary);
END;

CREATE TRIGGER IF NOT EXISTS episodes_au AFTER UPDATE OF summary ON episodes BEGIN
    INSERT INTO episodes_fts(episodes_fts, rowid, summary) VALUES ('delete', old.pk, old.summary);
    INSERT INTO episodes_fts(rowid, summary) VALUES (new.pk, new.summary);
END;

-- message_hashes: json list of short per-message fingerprints
CREATE TABLE IF NOT EXISTS extraction_state (
    chat_id        TEXT PRIMARY KEY,
    message_hashes TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
"""


class MemoryStoreError(Exception):
    """the store can't be opened or used (missing sqlite-vec, newer schema, bad embedding, ...)"""


# rollback journal (not WAL): auto_backup zips the raw files in data/, and a WAL database
# keeps recent commits in a separate -wal file. the unit tests swap in a journal kept in
# memory and no syncing: the sync to disk on every commit was most of their run time
CONNECTION_PRAGMAS = ("PRAGMA journal_mode=DELETE", "PRAGMA synchronous=FULL")

_clock_lock = threading.Lock()
_last_stamp = None


def _wall_clock():
    return datetime.datetime.now(datetime.timezone.utc)


def now_stamp() -> str:
    """the store's clock: the time now, always later than any stamp it gave before. the
    wall clock can stand still for a while (~15 ms on windows' python 3.12) or step back,
    and two changes that get the same updated_at look simultaneous to a watermark
    ("changed since ...")"""
    global _last_stamp
    now = _wall_clock()
    with _clock_lock:
        if _last_stamp is not None and now <= _last_stamp:
            now = _last_stamp + datetime.timedelta(microseconds=1)
        _last_stamp = now
    return now.isoformat()


def fts_query(text: str):
    """turn arbitrary user text into a safe fts5 query: every word becomes a
    quoted term, OR'd together. quoting means punctuation, operators (NEAR, -,
    *, ^) and stray quotes can never produce an fts5 syntax error.
    returns None if the text has no searchable words"""
    terms = []
    for token in _TOKEN_RE.findall(str(text or "").lower()):
        # single letters are noise in both english and spanish ("what's" -> "s",
        # "a", "y", "o") and match nearly everything; single digits are kept
        if len(token) == 1 and not token.isdigit():
            continue
        if token in STOPWORDS:
            continue
        if token not in terms:
            terms.append(token)
        if len(terms) >= MAX_FTS_TERMS:
            break
    if not terms:
        return None
    return " OR ".join(f'"{t}"' for t in terms)


def _normalize_tags(tags):
    """tags are stored as one space separated string (indexed by fts5).
    multi-word tags get joined with underscores so they stay one tag"""
    if not tags:
        return ""
    if isinstance(tags, str):
        tags = [tags]
    seen = []
    for tag in tags:
        tag = "_".join(str(tag).strip().lower().split())
        if tag and tag not in seen:
            seen.append(tag)
    return " ".join(seen)


def _check_category(category):
    if category not in CATEGORIES:
        raise ValueError(f"unknown memory category '{category}' (expected one of: {', '.join(CATEGORIES)})")
    return category


def event_date(value):
    """an ISO date ("2026-12-15") from value, or None if it isn't one. a full timestamp
    keeps only its date; years outside 1900-2200 are taken as a mistake"""
    match = re.match(r"\s*(\d{4})-(\d{2})-(\d{2})", str(value or ""))
    if not match:
        return None
    try:
        day = datetime.date(*(int(part) for part in match.groups()))
    except ValueError:
        return None
    return day.isoformat() if 1900 <= day.year <= 2200 else None


def _check_event_date(value):
    """'' or None clears the date; anything else must be an ISO date"""
    if value in (None, ""):
        return None
    day = event_date(value)
    if day is None:
        raise ValueError(f"invalid event date {value!r} (expected YYYY-MM-DD)")
    return day


# what the user is called as a subject, in the languages extraction writes
_USER_SUBJECTS = {"user", "the user", "me", "i", "myself", "usuario", "el usuario", "la usuaria", "usuaria", "yo"}
_SUBJECT_PREFIX = re.compile(r"^(?:the\s+)?(?:user'?s|usuario|del usuario)\s+|^(?:the|el|la|los|las|mi|my)\s+")


def normalize_subject(value):
    """who a memory is about, as a lower-case key: "user" for the user, otherwise the
    relation and/or name ("mother", "partner marta", "cat piper"). None if empty"""
    text = " ".join(str(value or "").lower().replace("’", "'").split()).strip(" .,:;!?\"'")
    if not text:
        return None
    if text in _USER_SUBJECTS:
        return "user"
    text = _SUBJECT_PREFIX.sub("", text, count=1).strip()
    return (text or "user")[:60]


def subjects_match(a, b) -> bool:
    """true if two subjects may be the same: equal, one names more of the other ("partner"
    and "partner marta"), or either is unknown (None)"""
    a, b = normalize_subject(a), normalize_subject(b)
    if a is None or b is None or a == b:
        return True
    words_a, words_b = set(a.split()), set(b.split())
    return "user" not in (a, b) and (words_a <= words_b or words_b <= words_a)


def _clamp_importance(importance):
    try:
        importance = int(importance)
    except (TypeError, ValueError):
        importance = 3
    return max(1, min(5, importance))


def _row_to_dict(row):
    return {
        "id": row["id"],
        "content": row["content"],
        "category": row["category"],
        "tags": row["tags"].split() if row["tags"] else [],
        "pinned": bool(row["pinned"]),
        "importance": row["importance"],
        "source": row["source"],
        "source_chat": row["source_chat"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_used": row["last_used"],
        "use_count": row["use_count"],
        "deleted_at": row["deleted_at"],
        "untrusted": bool(row["untrusted"]),
        "event_at": row["event_at"],
        "valid_from": row["valid_from"] or row["created_at"],
        "invalid_at": row["invalid_at"],
        "superseded_by": row["superseded_by"],
        "subject": row["subject"],
        "retired_by": row["retired_by"],
    }


class MemoryStore:
    def __init__(self, path: str):
        """open (or create) a memory database. path ':memory:' gives a throwaway
        in-memory store (used for --tmp mode)"""
        self.path = path
        self._lock = threading.RLock()

        try:
            import sqlite_vec
        except ImportError as e:
            raise MemoryStoreError("the sqlite-vec package is not installed") from e
        self._serialize = sqlite_vec.serialize_float32

        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row

        try:
            self._conn.enable_load_extension(True)
            sqlite_vec.load(self._conn)
            self._conn.enable_load_extension(False)
        except (AttributeError, sqlite3.Error) as e:
            # AttributeError: python builds without extension loading support
            self._conn.close()
            raise MemoryStoreError(f"could not load the sqlite-vec extension: {e}") from e

        for pragma in CONNECTION_PRAGMAS:
            self._conn.execute(pragma)

        try:
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    # ------------------
    # setup
    # ------------------
    def _init_schema(self):
        with self._lock:
            version = None
            has_meta = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone()
            if has_meta:
                row = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                version = int(row["value"]) if row else None

            if version is not None and version > SCHEMA_VERSION:
                raise MemoryStoreError(
                    f"memory database {self.path} has schema version {version}, "
                    f"but this version of openlumara only understands up to {SCHEMA_VERSION}"
                )

            if version is not None:
                self._migrate(version)
            # one transaction: one sync to disk instead of one per table, and a crash never
            # leaves half a schema
            self._conn.executescript("BEGIN;\n" + _SCHEMA + "\nCOMMIT;")
            with self._conn:
                self._set_meta("schema_version", str(SCHEMA_VERSION))

    def _columns(self, table):
        return {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def _migrate(self, version):
        """upgrade an existing database from `version` to SCHEMA_VERSION, one step at a
        time. each step checks before it changes anything, so a step that was cut short
        (eg. the process died before schema_version was written) is safe to run again"""
        if version < 2:
            if "untrusted" not in self._columns("memories"):
                with self._conn:
                    self._conn.execute("ALTER TABLE memories ADD COLUMN untrusted INTEGER NOT NULL DEFAULT 0")
        if version < 3:
            if "event_at" not in self._columns("memories"):
                with self._conn:
                    self._conn.execute("ALTER TABLE memories ADD COLUMN event_at TEXT")
        if version < 4:
            columns = self._columns("memories")
            with self._conn:
                for column in ("valid_from", "invalid_at", "superseded_by"):
                    if column not in columns:
                        self._conn.execute(f"ALTER TABLE memories ADD COLUMN {column} TEXT")
                # what existed before history was kept has been true since it was saved
                self._conn.execute("UPDATE memories SET valid_from = created_at WHERE valid_from IS NULL")
        if version < 5:
            if "subject" not in self._columns("memories"):
                with self._conn:
                    self._conn.execute("ALTER TABLE memories ADD COLUMN subject TEXT")
        # version 6 only adds tables, which _SCHEMA creates (and configure_embeddings
        # adds episodes_vec next to an existing memories_vec)
        if version < 7:
            if "retired_by" not in self._columns("memories"):
                with self._conn:
                    self._conn.execute("ALTER TABLE memories ADD COLUMN retired_by TEXT")
        # next: `if version < 8: ...`

    def _get_meta(self, key):
        row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key, value):
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value)
        )

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    # ------------------
    # embeddings config
    # ------------------
    @property
    def embed_model(self):
        with self._lock:
            return self._get_meta("embed_model")

    @property
    def embed_dim(self):
        with self._lock:
            dim = self._get_meta("embed_dim")
            return int(dim) if dim else None

    def _vec_table_exists(self, name="memories_vec"):
        return self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?", (name,)
        ).fetchone() is not None

    def _create_vec_table(self, name, dim):
        self._conn.execute(f"CREATE VIRTUAL TABLE {name} USING vec0(embedding float[{dim}] distance_metric=cosine)")

    def configure_embeddings(self, model: str, dim: int) -> bool:
        """make sure the vector index matches the embedding model in use.

        vectors from different models (or sizes) can't be compared, so when the
        model or dimension changes the whole index is dropped and rebuilt empty.
        returns True if that happened (every memory then needs re-embedding,
        see missing_embeddings()), False if the index was already up to date.
        the episodes' index (episodes_vec) follows the same model"""
        if not model:
            raise ValueError("embedding model name is required")
        try:
            dim = int(dim)
        except (TypeError, ValueError):
            raise ValueError(f"invalid embedding dimension: {dim!r}")
        if not 1 <= dim <= MAX_EMBED_DIM:
            raise ValueError(f"invalid embedding dimension: {dim}")

        with self._lock:
            if (self._vec_table_exists() and self._get_meta("embed_model") == model
                    and self._get_meta("embed_dim") == str(dim)):
                if not self._vec_table_exists("episodes_vec"):
                    # a database from before episodes: its memory vectors are still good
                    with self._conn:
                        self._create_vec_table("episodes_vec", dim)
                return False

            with self._conn:
                for name in ("memories_vec", "episodes_vec"):
                    self._conn.execute(f"DROP TABLE IF EXISTS {name}")
                    self._create_vec_table(name, dim)
                self._set_meta("embed_model", model)
                self._set_meta("embed_dim", str(dim))
            return True

    def _require_vec(self):
        if not self._vec_table_exists():
            raise MemoryStoreError("embeddings are not configured yet (call configure_embeddings first)")

    def _check_vector(self, vector):
        dim = self.embed_dim
        if vector is None or len(vector) != dim:
            got = None if vector is None else len(vector)
            raise MemoryStoreError(f"embedding has dimension {got}, expected {dim}")
        return self._serialize([float(x) for x in vector])

    # ------------------
    # memories
    # ------------------
    def _get_row(self, id, include_deleted=False, include_superseded=False):
        sql = f"SELECT {_COLUMNS} FROM memories WHERE id=?"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        if not include_superseded:
            sql += " AND invalid_at IS NULL"
        return self._conn.execute(sql, (str(id).strip(),)).fetchone()

    def _earlier_rows(self, id):
        """the versions a memory replaced, newest first (deleted ones included)"""
        return self._conn.execute(
            "WITH RECURSIVE chain(pk, id, depth) AS ("
            " SELECT pk, id, 1 FROM memories WHERE superseded_by = ?"
            " UNION ALL SELECT m.pk, m.id, chain.depth + 1 FROM memories m JOIN chain ON m.superseded_by = chain.id"
            " WHERE chain.depth < 100)"
            f" SELECT {', '.join('m.' + c.strip() for c in _COLUMNS.split(','))} FROM chain"
            " JOIN memories m ON m.pk = chain.pk ORDER BY chain.depth",
            (str(id).strip(),)
        ).fetchall()

    def add(self, content: str, category: str = "fact", tags=None, pinned: bool = False,
            importance: int = 3, source: str = "tool", source_chat: str = None, untrusted: bool = False,
            event_at: str = None, subject: str = None) -> dict:
        """store a new memory and return it. untrusted: saved after outside content
        entered the chat; event_at: the ISO date it happens on; subject: who it's about
        (see the schema notes)"""
        content = str(content or "").strip()
        if not content:
            raise ValueError("memory content can't be empty")
        _check_category(category)
        if source not in SOURCES:
            raise ValueError(f"unknown memory source '{source}'")
        event_at = _check_event_date(event_at)

        now = now_stamp()
        memory_id = str(ulid.ULID())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO memories(id, content, content_key, category, tags, pinned, importance, source, "
                "source_chat, created_at, updated_at, untrusted, event_at, valid_from, subject) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (memory_id, content, content_key(content), category, _normalize_tags(tags), int(bool(pinned)),
                 _clamp_importance(importance), source, source_chat, now, now, int(bool(untrusted)), event_at, now,
                 normalize_subject(subject))
            )
            return _row_to_dict(self._get_row(memory_id))

    def find_by_content(self, content: str):
        """the live memory whose text equals content after normalization, or None"""
        key = content_key(content)
        if not key:
            return None
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_COLUMNS} FROM memories WHERE content_key=? AND {_LIVE} LIMIT 1", (key,)
            ).fetchone()
            return _row_to_dict(row) if row else None

    def get(self, id: str, include_deleted: bool = False, include_superseded: bool = False):
        """get one memory by id, or None. a replaced memory only with include_superseded"""
        with self._lock:
            row = self._get_row(id, include_deleted, include_superseded)
            return _row_to_dict(row) if row else None

    def supersede(self, old_id: str, new_id: str, by: str = None):
        """retire a live memory because new_id (another live memory) replaced it: it
        stops being recalled or listed but stays as history. by: what retired it, when
        that can be undone ("consolidation", see undo_consolidation). returns the retired
        memory, or None if either isn't live (or they're the same)"""
        with self._lock:
            old, new = self._get_row(old_id), self._get_row(new_id)
            if old is None or new is None or old["pk"] == new["pk"]:
                return None
            with self._conn:
                self._conn.execute("UPDATE memories SET invalid_at=?, superseded_by=?, retired_by=? WHERE pk=?",
                                   (now_stamp(), new["id"], by, old["pk"]))
                # history isn't searched by meaning: its vector would only take up search slots
                if self._vec_table_exists():
                    self._conn.execute("DELETE FROM memories_vec WHERE rowid=?", (old["pk"],))
            return _row_to_dict(self._get_row(old_id, include_superseded=True))

    def undo_consolidation(self, id: str) -> list:
        """undo what the nightly tidy-up did to a live memory: the memories it retired
        into this one come back. a memory the tidy-up wrote itself (a merge, a rewording)
        is soft-deleted (restore() can still bring it back, edits and pin included), and
        everything it replaced comes back. returns the restored memories (they need
        embedding again)"""
        with self._lock:
            row = self._get_row(id)
            if row is None:
                return []
            made_by_it = row["source"] == "consolidation"
            sql = f"SELECT {_COLUMNS} FROM memories WHERE superseded_by=? AND deleted_at IS NULL"
            if not made_by_it:
                sql += " AND retired_by='consolidation'"
            earlier = self._conn.execute(sql, (row["id"],)).fetchall()
            if not earlier:
                return []
            with self._conn:
                self._conn.executemany(
                    "UPDATE memories SET invalid_at=NULL, superseded_by=NULL, retired_by=NULL, updated_at=? "
                    "WHERE pk=?", [(now_stamp(), r["pk"]) for r in earlier])
                if made_by_it:
                    if self._vec_table_exists():
                        self._conn.execute("DELETE FROM memories_vec WHERE rowid=?", (row["pk"],))
                    self._conn.execute("UPDATE memories SET deleted_at=? WHERE pk=?", (now_stamp(), row["pk"]))
            return [_row_to_dict(self._get_row(r["id"])) for r in earlier]

    def tidied_ids(self) -> set:
        """ids of live memories the tidy-up made or retired others into (undoable)"""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT id FROM memories WHERE source='consolidation' AND {_LIVE} UNION "
                "SELECT superseded_by FROM memories WHERE retired_by='consolidation' AND deleted_at IS NULL "
                "AND invalid_at IS NOT NULL"
            ).fetchall()
            return {r[0] for r in rows}

    def changed_since(self, stamp: str = None, limit: int = 200) -> list:
        """live memories added or changed after stamp (an ISO time; None: all), oldest
        change first"""
        sql = f"SELECT {_COLUMNS} FROM memories WHERE {_LIVE}"
        params = []
        if stamp:
            sql += " AND updated_at > ?"
            params.append(stamp)
        sql += " ORDER BY updated_at, pk LIMIT ?"
        params.append(int(limit))
        with self._lock:
            return [_row_to_dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def get_meta(self, key):
        with self._lock:
            return self._get_meta(key)

    def set_meta(self, key, value):
        with self._lock, self._conn:
            self._set_meta(key, value)

    def history(self, id: str) -> list:
        """the earlier versions a live memory replaced, newest first (not deleted ones)"""
        with self._lock:
            return [_row_to_dict(r) for r in self._earlier_rows(id) if r["deleted_at"] is None]

    def update(self, id: str, content: str = None, category: str = None, tags=None,
               pinned: bool = None, importance: int = None, untrusted: bool = None, event_at: str = None,
               subject: str = None):
        """change fields of a live memory. returns the updated memory, or None if
        it doesn't exist. changing the content drops its embedding (it's stale
        now), so it shows up in missing_embeddings() until re-embedded.
        event_at, subject: None leaves it, "" clears it"""
        fields = {}
        if content is not None:
            content = str(content).strip()
            if not content:
                raise ValueError("memory content can't be empty")
            fields["content"] = content
            fields["content_key"] = content_key(content)
        if category is not None:
            fields["category"] = _check_category(category)
        if tags is not None:
            fields["tags"] = _normalize_tags(tags)
        if pinned is not None:
            fields["pinned"] = int(bool(pinned))
        if importance is not None:
            fields["importance"] = _clamp_importance(importance)
        if untrusted is not None:
            fields["untrusted"] = int(bool(untrusted))
        if event_at is not None:
            fields["event_at"] = _check_event_date(event_at)
        if subject is not None:
            fields["subject"] = normalize_subject(subject)

        with self._lock:
            row = self._get_row(id)
            if row is None:
                return None
            if not fields:
                return _row_to_dict(row)

            fields["updated_at"] = now_stamp()
            assignments = ", ".join(f"{k}=?" for k in fields)
            with self._conn:
                self._conn.execute(f"UPDATE memories SET {assignments} WHERE pk=?", (*fields.values(), row["pk"]))
                if "content" in fields and fields["content"] != row["content"] and self._vec_table_exists():
                    self._conn.execute("DELETE FROM memories_vec WHERE rowid=?", (row["pk"],))
            return _row_to_dict(self._get_row(id))

    def soft_delete(self, id: str):
        """hide a memory from everything (recall, search, lists) but keep it so it
        can be restored. its embedding is dropped and recreated on restore. the
        versions it replaced go with it: forgetting where the user lives must not
        leave their old addresses in the history. an old version (shown by
        memory_search with include_history) can be forgotten on its own, with the
        versions before it; the current one stays.
        Returns the deleted memory, or None when it was already hidden.
        """
        with self._lock:
            row = self._get_row(id, include_superseded=True)
            if row is None:
                return None
            deleted = _row_to_dict(row)
            now = now_stamp()
            earlier = [r["pk"] for r in self._earlier_rows(id) if r["deleted_at"] is None]
            with self._conn:
                self._conn.execute("UPDATE memories SET deleted_at=? WHERE pk=?", (now, row["pk"]))
                self._conn.executemany("UPDATE memories SET deleted_at=? WHERE pk=?", [(now, pk) for pk in earlier])
                if self._vec_table_exists():
                    self._conn.execute("DELETE FROM memories_vec WHERE rowid=?", (row["pk"],))
            return deleted

    def restore(self, id: str):
        """undo a soft delete (with the history that was deleted along with it).
        returns the restored memory or None"""
        with self._lock:
            row = self._get_row(id, include_deleted=True)
            if row is None or row["deleted_at"] is None:
                return None
            earlier = [r["pk"] for r in self._earlier_rows(id) if r["deleted_at"] == row["deleted_at"]]
            with self._conn:
                self._conn.execute(
                    "UPDATE memories SET deleted_at=NULL, updated_at=? WHERE pk=?", (now_stamp(), row["pk"])
                )
                self._conn.executemany("UPDATE memories SET deleted_at=NULL WHERE pk=?", [(pk,) for pk in earlier])
            return _row_to_dict(self._get_row(id, include_superseded=True))

    def last_deleted(self):
        """the most recently soft-deleted memory (for undo), or None"""
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_COLUMNS} FROM memories WHERE deleted_at IS NOT NULL AND invalid_at IS NULL "
                "ORDER BY deleted_at DESC, pk DESC LIMIT 1"
            ).fetchone()
            return _row_to_dict(row) if row else None

    def purge(self, id: str) -> bool:
        """permanently delete a memory (live, soft-deleted or replaced) and every
        version it replaced. can't be undone"""
        with self._lock:
            row = self._get_row(id, include_deleted=True, include_superseded=True)
            if row is None:
                return False
            pks = [row["pk"]] + [r["pk"] for r in self._earlier_rows(id)]
            with self._conn:
                for pk in pks:
                    if self._vec_table_exists():
                        self._conn.execute("DELETE FROM memories_vec WHERE rowid=?", (pk,))
                    self._conn.execute("DELETE FROM memories WHERE pk=?", (pk,))
            return True

    def list(self, category: str = None, pinned: bool = None, include_deleted: bool = False,
             limit: int = None, include_superseded: bool = False) -> list:
        """list memories, most important first (then most recently updated)"""
        where, params = [], []
        if not include_deleted:
            where.append("deleted_at IS NULL")
        if not include_superseded:
            where.append("invalid_at IS NULL")
        if category is not None:
            where.append("category=?")
            params.append(_check_category(category))
        if pinned is not None:
            where.append("pinned=?")
            params.append(int(bool(pinned)))

        sql = f"SELECT {_COLUMNS} FROM memories"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY pinned DESC, importance DESC, updated_at DESC, pk DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))

        with self._lock:
            return [_row_to_dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def count(self, include_deleted: bool = False) -> int:
        sql = "SELECT COUNT(*) FROM memories WHERE invalid_at IS NULL"
        if not include_deleted:
            sql += " AND deleted_at IS NULL"
        with self._lock:
            return self._conn.execute(sql).fetchone()[0]

    def touch(self, ids):
        """mark memories as used (they were recalled into a prompt)"""
        ids = [str(i).strip() for i in (ids or []) if i]
        if not ids:
            return
        now = now_stamp()
        with self._lock, self._conn:
            self._conn.executemany(
                f"UPDATE memories SET last_used=?, use_count=use_count+1 WHERE id=? AND {_LIVE}",
                [(now, i) for i in ids]
            )

    # ------------------
    # search
    # ------------------
    def fts_search(self, query: str, k: int = 30, superseded: bool = False) -> list:
        """keyword search (bm25 ranked) over live memories, or with superseded=True over
        the replaced ones (history) instead.
        returns [(memory, score)] best first; a higher score is a better match"""
        match = fts_query(query)
        if match is None:
            return []
        which = "m.deleted_at IS NULL AND m.invalid_at IS NOT NULL" if superseded else _LIVE_M
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {', '.join('m.' + c.strip() for c in _COLUMNS.split(','))}, "
                "bm25(memories_fts) AS rank "
                "FROM memories_fts JOIN memories m ON m.pk = memories_fts.rowid "
                f"WHERE memories_fts MATCH ? AND {which} "
                "ORDER BY rank LIMIT ?",
                (match, int(k))
            ).fetchall()
        # bm25() is lower-is-better (negative), flip it so callers can treat higher as better
        return [(_row_to_dict(r), -r["rank"]) for r in rows]

    def vec_search(self, vector, k: int = 30) -> list:
        """nearest-neighbour search over live memories by embedding.
        returns [(memory, similarity)] best first, similarity = 1 - cosine distance"""
        with self._lock:
            self._require_vec()
            blob = self._check_vector(vector)
            # deleted and replaced memories have no vector, so every hit is live
            rows = self._conn.execute(
                f"SELECT {', '.join('m.' + c.strip() for c in _COLUMNS.split(','))}, v.distance "
                "FROM (SELECT rowid, distance FROM memories_vec WHERE embedding MATCH ? AND k = ?) v "
                "JOIN memories m ON m.pk = v.rowid "
                f"WHERE {_LIVE_M} ORDER BY v.distance",
                (blob, int(k))
            ).fetchall()
        return [(_row_to_dict(r), 1.0 - r["distance"]) for r in rows]

    def set_embedding(self, id: str, vector) -> bool:
        """store (or replace) the embedding of a live memory"""
        with self._lock:
            self._require_vec()
            blob = self._check_vector(vector)
            row = self._get_row(id)
            if row is None:
                return False
            with self._conn:
                self._conn.execute("DELETE FROM memories_vec WHERE rowid=?", (row["pk"],))
                self._conn.execute("INSERT INTO memories_vec(rowid, embedding) VALUES (?, ?)", (row["pk"], blob))
            return True

    def get_embedding(self, id: str):
        """the stored embedding of a live memory, or None"""
        with self._lock:
            row = self._get_row(id)
            if row is None or not self._vec_table_exists():
                return None
            found = self._conn.execute("SELECT embedding FROM memories_vec WHERE rowid=?", (row["pk"],)).fetchone()
        if found is None:
            return None
        blob = found[0]
        return list(struct.unpack(f"{len(blob) // 4}f", blob))

    def missing_embeddings(self, limit: int = 100) -> list:
        """live memories that have no embedding yet (new, edited, restored, or
        everything after the embedding model changed)"""
        with self._lock:
            if not self._vec_table_exists():
                sql = f"SELECT {_COLUMNS} FROM memories WHERE {_LIVE} ORDER BY pk LIMIT ?"
            else:
                sql = (f"SELECT {_COLUMNS} FROM memories WHERE {_LIVE} "
                       "AND pk NOT IN (SELECT rowid FROM memories_vec) ORDER BY pk LIMIT ?")
            return [_row_to_dict(r) for r in self._conn.execute(sql, (int(limit),)).fetchall()]

    # ------------------
    # episodes (conversation summaries)
    # ------------------
    @staticmethod
    def _episode(row):
        return {key: row[key] for key in ("id", "chat_id", "summary", "started_at", "ended_at", "created_at",
                                          "updated_at")}

    def save_episode(self, chat_id: str, summary: str, started_at: str, ended_at: str, id: str = None) -> dict:
        """add a conversation summary, or with id replace that one's summary and widen its
        time span. the summary's embedding is dropped (see missing_episode_embeddings()).
        returns the episode, or None if id doesn't exist"""
        summary = str(summary or "").strip()
        if not summary:
            raise ValueError("episode summary can't be empty")
        now = now_stamp()
        with self._lock, self._conn:
            if id is None:
                id = str(ulid.ULID())
                self._conn.execute(
                    "INSERT INTO episodes(id, chat_id, summary, started_at, ended_at, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)", (id, str(chat_id), summary, started_at, ended_at, now, now))
            else:
                row = self._conn.execute("SELECT * FROM episodes WHERE id=?", (id,)).fetchone()
                if row is None:
                    return None
                self._conn.execute(
                    "UPDATE episodes SET summary=?, started_at=?, ended_at=?, updated_at=? WHERE pk=?",
                    (summary, min(row["started_at"], started_at), max(row["ended_at"], ended_at), now, row["pk"]))
                if self._vec_table_exists("episodes_vec"):
                    self._conn.execute("DELETE FROM episodes_vec WHERE rowid=?", (row["pk"],))
            return self._episode(self._conn.execute("SELECT * FROM episodes WHERE id=?", (id,)).fetchone())

    def get_episode(self, id: str):
        with self._lock:
            row = self._conn.execute("SELECT * FROM episodes WHERE id=?", (str(id).strip(),)).fetchone()
            return self._episode(row) if row else None

    def latest_episode(self, chat_id: str):
        """the chat's most recent episode, or None"""
        with self._lock:
            row = self._conn.execute("SELECT * FROM episodes WHERE chat_id=? ORDER BY ended_at DESC, pk DESC "
                                     "LIMIT 1", (str(chat_id),)).fetchone()
            return self._episode(row) if row else None

    def chat_episodes(self, chat_id: str) -> list:
        """all of a chat's episodes, newest first"""
        with self._lock:
            return [self._episode(r) for r in self._conn.execute(
                "SELECT * FROM episodes WHERE chat_id=? ORDER BY ended_at DESC, pk DESC", (str(chat_id),)).fetchall()]

    def delete_episodes(self, chat_id: str) -> int:
        """forget a chat's summaries (the chat was deleted or started over). returns how many"""
        with self._lock, self._conn:
            pks = [r["pk"] for r in self._conn.execute("SELECT pk FROM episodes WHERE chat_id=?", (str(chat_id),))]
            for pk in pks:
                if self._vec_table_exists("episodes_vec"):
                    self._conn.execute("DELETE FROM episodes_vec WHERE rowid=?", (pk,))
                self._conn.execute("DELETE FROM episodes WHERE pk=?", (pk,))
            return len(pks)

    @staticmethod
    def _span_filter(after, before, prefix=""):
        """sql + params for episodes that overlap [after, before] (ISO times, either may be None)"""
        where, params = [], []
        if after:
            where.append(f"{prefix}ended_at >= ?")
            params.append(str(after))
        if before:
            where.append(f"{prefix}started_at <= ?")
            params.append(str(before))
        return where, params

    def list_episodes(self, after: str = None, before: str = None, limit: int = 50) -> list:
        """episodes overlapping [after, before], newest first"""
        where, params = self._span_filter(after, before)
        sql = "SELECT * FROM episodes" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY ended_at DESC, pk DESC LIMIT ?"
        with self._lock:
            return [self._episode(r) for r in self._conn.execute(sql, (*params, int(limit))).fetchall()]

    def count_episodes(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]

    def episode_fts_search(self, query: str, k: int = 20, after: str = None, before: str = None) -> list:
        """keyword search over episode summaries. returns [(episode, score)] best first"""
        match = fts_query(query)
        if match is None:
            return []
        where, params = self._span_filter(after, before, "e.")
        sql = ("SELECT e.*, bm25(episodes_fts) AS rank FROM episodes_fts JOIN episodes e ON e.pk = episodes_fts.rowid "
               "WHERE episodes_fts MATCH ?" + "".join(f" AND {w}" for w in where) + " ORDER BY rank LIMIT ?")
        with self._lock:
            rows = self._conn.execute(sql, (match, *params, int(k))).fetchall()
        return [(self._episode(r), -r["rank"]) for r in rows]

    def episode_vec_search(self, vector, k: int = 20, after: str = None, before: str = None) -> list:
        """nearest episodes by embedding, within [after, before].
        returns [(episode, similarity)] best first"""
        with self._lock:
            if not self._vec_table_exists("episodes_vec"):
                raise MemoryStoreError("embeddings are not configured yet (call configure_embeddings first)")
            blob = self._check_vector(vector)
            where, params = self._span_filter(after, before, "e.")
            # the date filter runs after the nearest-neighbour search, so ask for more
            pool = int(k) * 4 if where else int(k)
            rows = self._conn.execute(
                "SELECT e.*, v.distance FROM (SELECT rowid, distance FROM episodes_vec WHERE embedding MATCH ? "
                "AND k = ?) v JOIN episodes e ON e.pk = v.rowid"
                + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY v.distance LIMIT ?",
                (blob, pool, *params, int(k))
            ).fetchall()
        return [(self._episode(r), 1.0 - r["distance"]) for r in rows]

    def set_episode_embedding(self, id: str, vector) -> bool:
        with self._lock:
            if not self._vec_table_exists("episodes_vec"):
                raise MemoryStoreError("embeddings are not configured yet (call configure_embeddings first)")
            blob = self._check_vector(vector)
            row = self._conn.execute("SELECT pk FROM episodes WHERE id=?", (str(id),)).fetchone()
            if row is None:
                return False
            with self._conn:
                self._conn.execute("DELETE FROM episodes_vec WHERE rowid=?", (row["pk"],))
                self._conn.execute("INSERT INTO episodes_vec(rowid, embedding) VALUES (?, ?)", (row["pk"], blob))
            return True

    def missing_episode_embeddings(self, limit: int = 100) -> list:
        """episodes that have no embedding yet"""
        with self._lock:
            if not self._vec_table_exists("episodes_vec"):
                sql = "SELECT * FROM episodes ORDER BY pk LIMIT ?"
            else:
                sql = "SELECT * FROM episodes WHERE pk NOT IN (SELECT rowid FROM episodes_vec) ORDER BY pk LIMIT ?"
            return [self._episode(r) for r in self._conn.execute(sql, (int(limit),)).fetchall()]

    # ------------------
    # extraction progress
    # ------------------
    def get_processed(self, chat_id: str):
        """fingerprints of a chat's messages that were already learned from, as a
        set, or None if this chat was never processed"""
        with self._lock:
            row = self._conn.execute(
                "SELECT message_hashes FROM extraction_state WHERE chat_id=?", (chat_id,)
            ).fetchone()
        if row is None:
            return None
        try:
            return set(json.loads(row["message_hashes"]))
        except (ValueError, TypeError):
            return set()  # unreadable record: treat everything as new

    def set_processed(self, chat_id: str, fingerprints):
        """record the fingerprints of all of a chat's current messages as processed"""
        payload = json.dumps(sorted(set(fingerprints)))
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO extraction_state(chat_id, message_hashes, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(chat_id) DO UPDATE SET message_hashes=excluded.message_hashes, "
                "updated_at=excluded.updated_at",
                (chat_id, payload, now_stamp())
            )

    def delete_processed(self, chat_id: str):
        """forget a chat's extraction progress (eg. the chat was deleted)"""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM extraction_state WHERE chat_id=?", (chat_id,))
