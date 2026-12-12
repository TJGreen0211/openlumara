"""
Self-contained tests for core/memory_store.py (per-user sqlite memory storage:
fts5 keyword index + sqlite-vec embeddings + extraction progress).

memory_store doesn't import core, so it's loaded straight from its file and
the app is never bootstrapped. sqlite-vec is a hard requirement of the store,
so these tests need it installed (venv\\Scripts\\pip install sqlite-vec).

Run:  venv\\Scripts\\python tests\\test_memory_store.py
"""
import datetime
import importlib.util
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

_spec = importlib.util.spec_from_file_location(
    "ol_memory_store_under_test", os.path.join(ROOT, "core", "memory_store.py"))
ms = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ms)
# no sync to disk on every commit (the real settings have their own test)
PRODUCTION_PRAGMAS = ms.CONNECTION_PRAGMAS
ms.CONNECTION_PRAGMAS = ("PRAGMA journal_mode=MEMORY", "PRAGMA synchronous=OFF")

DIM = 4
FROZEN = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


def unit(*xs):
    n = sum(x * x for x in xs) ** 0.5
    return [x / n for x in xs]


class ClockTests(unittest.TestCase):
    def test_stamps_always_move_forward(self):
        stamps = [ms.now_stamp()]
        with mock.patch.object(ms, "_wall_clock", return_value=FROZEN):  # standing still, and behind
            stamps += [ms.now_stamp(), ms.now_stamp()]
        stamps.append(ms.now_stamp())
        self.assertEqual(stamps, sorted(set(stamps)))
        parsed = [datetime.datetime.fromisoformat(s) for s in stamps]
        self.assertEqual(parsed[1] - parsed[0], datetime.timedelta(microseconds=1))


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_memstore_")
        self.path = os.path.join(self.tmp, "alice", "memory.db")
        self.store = ms.MemoryStore(self.path)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def reopen(self):
        self.store.close()
        self.store = ms.MemoryStore(self.path)


class SchemaTests(StoreTestCase):
    def test_creates_file_and_parent_dirs(self):
        self.assertTrue(os.path.isfile(self.path))

    def test_schema_version_recorded(self):
        self.assertEqual(self.store._get_meta("schema_version"), str(ms.SCHEMA_VERSION))

    def test_data_survives_reopen(self):
        m = self.store.add("likes green tea", category="preference", tags=["drinks"])
        self.reopen()
        self.assertEqual(self.store.get(m["id"])["content"], "likes green tea")
        self.assertEqual(self.store.fts_search("tea")[0][0]["id"], m["id"])

    def test_newer_schema_is_refused(self):
        with self.store._conn:
            self.store._set_meta("schema_version", str(ms.SCHEMA_VERSION + 1))
        self.store.close()
        with self.assertRaises(ms.MemoryStoreError):
            ms.MemoryStore(self.path)
        self.store = ms.MemoryStore(":memory:")  # so tearDown has something to close

    def test_rollback_journal_not_wal_and_synced(self):
        with mock.patch.object(ms, "CONNECTION_PRAGMAS", PRODUCTION_PRAGMAS):
            self.reopen()
        mode = self.store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "delete")
        self.assertEqual(self.store._conn.execute("PRAGMA synchronous").fetchone()[0], 2)  # FULL

    def test_in_memory_store_writes_nothing(self):
        mem = ms.MemoryStore(":memory:")
        try:
            mem.add("temporary fact")
            self.assertEqual(mem.count(), 1)
        finally:
            mem.close()
        self.assertFalse(os.path.exists(os.path.join(os.getcwd(), ":memory:")))

    def test_missing_sqlite_vec_is_a_hard_failure(self):
        with mock.patch.dict(sys.modules, {"sqlite_vec": None}):
            with self.assertRaises(ms.MemoryStoreError):
                ms.MemoryStore(":memory:")

    def test_extension_loading_unsupported_is_a_hard_failure(self):
        real_connect = sqlite3.connect

        class NoExtConn:
            def __init__(self, *a, **kw):
                self._c = real_connect(*a, **kw)

            def enable_load_extension(self, flag):
                raise AttributeError("enable_load_extension")

            def __getattr__(self, name):
                return getattr(self._c, name)

        with mock.patch.object(ms.sqlite3, "connect", NoExtConn):
            with self.assertRaises(ms.MemoryStoreError):
                ms.MemoryStore(":memory:")


# the schema exactly as version 1 shipped it (frozen: never edit this to match _SCHEMA)
V1_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE memories (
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
    deleted_at  TEXT
);
CREATE INDEX memories_live ON memories(deleted_at, category);
CREATE INDEX memories_content_key ON memories(content_key);
CREATE VIRTUAL TABLE memories_fts USING fts5(
    content, tags, content='memories', content_rowid='pk', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, tags) VALUES (new.pk, new.content, new.tags);
END;
CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, tags) VALUES ('delete', old.pk, old.content, old.tags);
END;
CREATE TRIGGER memories_au AFTER UPDATE OF content, tags ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, tags) VALUES ('delete', old.pk, old.content, old.tags);
    INSERT INTO memories_fts(rowid, content, tags) VALUES (new.pk, new.content, new.tags);
END;
CREATE TABLE extraction_state (chat_id TEXT PRIMARY KEY, message_hashes TEXT NOT NULL, updated_at TEXT NOT NULL);
"""


class UpgradeTests(unittest.TestCase):
    """existing user databases must survive every schema change"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="openlumara_memstore_upgrade_")
        self.path = os.path.join(self.tmp, "memory.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_v1(self, extra_sql="", version="1"):
        """a version-1 database with two memories (one soft-deleted), a vector and
        extraction progress, built with plain sqlite as version 1 wrote it.
        extra_sql + version build a later version on top of it"""
        import sqlite_vec
        conn = sqlite3.connect(self.path)
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.executescript(V1_SCHEMA)
        conn.executescript(
            f"INSERT INTO meta VALUES ('schema_version', '{version}'), ('embed_model', 'old-model'),"
            " ('embed_dim', '4');"
            "INSERT INTO memories(id, content, content_key, category, pinned, importance, source, created_at,"
            " updated_at, use_count) VALUES ('01HV1AAAAAAAAAAAAAAAAAAAAA', 'The user likes green tea',"
            " 'the user likes green tea', 'preference', 1, 4, 'extraction', '2026-01-01', '2026-01-02', 3);"
            "INSERT INTO memories(id, content, content_key, created_at, updated_at, deleted_at) VALUES"
            " ('01HV1BBBBBBBBBBBBBBBBBBBBB', 'old fact', 'old fact', '2026-01-01', '2026-01-01', '2026-01-03');"
            "INSERT INTO extraction_state VALUES ('CHAT1', '[\"abc\"]', '2026-01-02');"
            "CREATE VIRTUAL TABLE memories_vec USING vec0(embedding float[4] distance_metric=cosine);"
            + extra_sql
        )
        conn.execute("INSERT INTO memories_vec(rowid, embedding) VALUES (1, ?)",
                     (sqlite_vec.serialize_float32(unit(1, 0, 0, 0)),))
        conn.commit()
        conn.close()

    def test_version_1_database_upgrades_in_place(self):
        self.make_v1()
        store = ms.MemoryStore(self.path)
        try:
            self.assertEqual(store._get_meta("schema_version"), str(ms.SCHEMA_VERSION))
            self.assertIn("untrusted", store._columns("memories"))
            self.assertIn("event_at", store._columns("memories"))
            self.assertTrue({"valid_from", "invalid_at", "superseded_by"} <= store._columns("memories"))
            tea = store.get("01HV1AAAAAAAAAAAAAAAAAAAAA")
            # true since it was saved, and still current
            self.assertEqual((tea["valid_from"], tea["invalid_at"], tea["superseded_by"]), ("2026-01-01", None, None))
            self.assertEqual((tea["content"], tea["category"], tea["pinned"], tea["importance"], tea["use_count"]),
                             ("The user likes green tea", "preference", True, 4, 3))
            self.assertFalse(tea["untrusted"])  # everything saved before the flag existed counts as trusted
            self.assertIsNone(tea["event_at"])
            self.assertIsNotNone(store.get("01HV1BBBBBBBBBBBBBBBBBBBBB", include_deleted=True)["deleted_at"])
            self.assertEqual(store.get_processed("CHAT1"), {"abc"})
            self.assertEqual(store.fts_search("tea")[0][0]["id"], tea["id"])
            # same model: the vector index is kept, nothing needs re-embedding
            self.assertFalse(store.configure_embeddings("old-model", 4))
            self.assertEqual(store.vec_search(unit(1, 0, 0, 0), k=1)[0][0]["id"], tea["id"])
            # the upgraded table takes the new column like a fresh one
            new = store.add("planted", untrusted=True, event_at="2026-12-15")
            self.assertTrue(store.get(new["id"])["untrusted"])
            self.assertEqual(store.get(new["id"])["event_at"], "2026-12-15")
        finally:
            store.close()
        # and opens again without migrating twice
        store = ms.MemoryStore(self.path)
        try:
            self.assertEqual(store.count(), 2)
        finally:
            store.close()

    def test_version_2_database_upgrades_in_place(self):
        # version 2 added the untrusted flag; its values must survive the event_at upgrade
        self.make_v1("ALTER TABLE memories ADD COLUMN untrusted INTEGER NOT NULL DEFAULT 0;"
                     "UPDATE memories SET untrusted = 1 WHERE id = '01HV1AAAAAAAAAAAAAAAAAAAAA';", version="2")
        store = ms.MemoryStore(self.path)
        try:
            self.assertEqual(store._get_meta("schema_version"), str(ms.SCHEMA_VERSION))
            tea = store.get("01HV1AAAAAAAAAAAAAAAAAAAAA")
            self.assertTrue(tea["untrusted"])
            self.assertIsNone(tea["event_at"])
            updated = store.update(tea["id"], event_at="2027-01-04")
            self.assertEqual(updated["event_at"], "2027-01-04")
            self.assertEqual(store.vec_search(unit(1, 0, 0, 0), k=1)[0][0]["id"], tea["id"])
        finally:
            store.close()

    def test_upgrade_cut_short_is_finished_on_the_next_open(self):
        # the column was added but the process died before schema_version was written
        self.make_v1("ALTER TABLE memories ADD COLUMN untrusted INTEGER NOT NULL DEFAULT 0;")
        store = ms.MemoryStore(self.path)
        try:
            self.assertEqual(store._get_meta("schema_version"), str(ms.SCHEMA_VERSION))
            self.assertFalse(store.get("01HV1AAAAAAAAAAAAAAAAAAAAA")["untrusted"])
        finally:
            store.close()

    def test_event_at_upgrade_cut_short_is_finished_on_the_next_open(self):
        self.make_v1("ALTER TABLE memories ADD COLUMN untrusted INTEGER NOT NULL DEFAULT 0;"
                     "ALTER TABLE memories ADD COLUMN event_at TEXT;", version="2")
        store = ms.MemoryStore(self.path)
        try:
            self.assertEqual(store._get_meta("schema_version"), str(ms.SCHEMA_VERSION))
            self.assertIsNone(store.get("01HV1AAAAAAAAAAAAAAAAAAAAA")["event_at"])
        finally:
            store.close()

    V3_SQL = ("ALTER TABLE memories ADD COLUMN untrusted INTEGER NOT NULL DEFAULT 0;"
              "ALTER TABLE memories ADD COLUMN event_at TEXT;"
              "UPDATE memories SET event_at = '2026-02-01' WHERE id = '01HV1AAAAAAAAAAAAAAAAAAAAA';")

    def test_version_3_database_upgrades_in_place(self):
        self.make_v1(self.V3_SQL, version="3")
        store = ms.MemoryStore(self.path)
        try:
            self.assertEqual(store._get_meta("schema_version"), str(ms.SCHEMA_VERSION))
            tea = store.get("01HV1AAAAAAAAAAAAAAAAAAAAA")
            self.assertEqual((tea["event_at"], tea["valid_from"], tea["invalid_at"]),
                             ("2026-02-01", "2026-01-01", None))
            # the upgraded table keeps history like a fresh one
            coffee = store.add("The user likes coffee")
            self.assertTrue(store.supersede(tea["id"], coffee["id"]))
            self.assertEqual([m["id"] for m in store.history(coffee["id"])], [tea["id"]])
            self.assertEqual(store.vec_search(unit(1, 0, 0, 0), k=1), [])  # its vector went with it
        finally:
            store.close()

    def test_version_4_database_upgrades_in_place(self):
        self.make_v1(self.V3_SQL + "ALTER TABLE memories ADD COLUMN valid_from TEXT;"
                     "ALTER TABLE memories ADD COLUMN invalid_at TEXT;"
                     "ALTER TABLE memories ADD COLUMN superseded_by TEXT;"
                     "UPDATE memories SET valid_from = created_at;", version="4")
        store = ms.MemoryStore(self.path)
        try:
            self.assertEqual(store._get_meta("schema_version"), str(ms.SCHEMA_VERSION))
            tea = store.get("01HV1AAAAAAAAAAAAAAAAAAAAA")
            self.assertEqual((tea["subject"], tea["event_at"], tea["valid_from"]), (None, "2026-02-01", "2026-01-01"))
            self.assertEqual(store.update(tea["id"], subject="user")["subject"], "user")
        finally:
            store.close()

    def test_version_5_database_gets_episodes_and_keeps_its_vectors(self):
        self.make_v1(self.V3_SQL + "ALTER TABLE memories ADD COLUMN valid_from TEXT;"
                     "ALTER TABLE memories ADD COLUMN invalid_at TEXT;"
                     "ALTER TABLE memories ADD COLUMN superseded_by TEXT;"
                     "ALTER TABLE memories ADD COLUMN subject TEXT;", version="5")
        store = ms.MemoryStore(self.path)
        try:
            self.assertEqual(store._get_meta("schema_version"), str(ms.SCHEMA_VERSION))
            # same model: memory vectors stay, and the episodes index is added beside them
            self.assertFalse(store.configure_embeddings("old-model", 4))
            self.assertEqual(store.vec_search(unit(1, 0, 0, 0), k=1)[0][0]["id"], "01HV1AAAAAAAAAAAAAAAAAAAAA")
            e = store.save_episode("CHAT1", "The user likes tea.", "2026-01-01T00:00:00+00:00",
                                   "2026-01-01T00:10:00+00:00")
            self.assertTrue(store.set_episode_embedding(e["id"], unit(0, 1, 0, 0)))
            self.assertEqual(store.episode_fts_search("tea")[0][0]["id"], e["id"])
        finally:
            store.close()

    def test_version_6_database_gets_retired_by(self):
        # version 6 is today's schema without retired_by: build one, then take the column out
        store = ms.MemoryStore(self.path)
        store.configure_embeddings("test-model", 4)
        madrid = store.add("The user lives in Madrid")
        valencia = store.add("The user lives in Valencia")
        store.set_embedding(valencia["id"], unit(1, 0, 0, 0))
        store.supersede(madrid["id"], valencia["id"])
        store.close()
        conn = sqlite3.connect(self.path)
        conn.execute("ALTER TABLE memories DROP COLUMN retired_by")
        conn.execute("UPDATE meta SET value='6' WHERE key='schema_version'")
        conn.commit()
        conn.close()
        store = ms.MemoryStore(self.path)
        try:
            self.assertEqual(store._get_meta("schema_version"), str(ms.SCHEMA_VERSION))
            self.assertIn("retired_by", store._columns("memories"))
            old = store.get(madrid["id"], include_superseded=True)
            self.assertEqual((old["superseded_by"], old["retired_by"]), (valencia["id"], None))
            # history from before the column can't be undone as a tidy-up
            self.assertEqual((store.tidied_ids(), store.undo_consolidation(valencia["id"])), (set(), []))
            self.assertEqual(store.vec_search(unit(1, 0, 0, 0), k=1)[0][0]["id"], valencia["id"])
        finally:
            store.close()

    def test_history_upgrade_cut_short_is_finished_on_the_next_open(self):
        self.make_v1(self.V3_SQL + "ALTER TABLE memories ADD COLUMN valid_from TEXT;", version="3")
        store = ms.MemoryStore(self.path)
        try:
            self.assertEqual(store._get_meta("schema_version"), str(ms.SCHEMA_VERSION))
            self.assertEqual(store.get("01HV1AAAAAAAAAAAAAAAAAAAAA")["valid_from"], "2026-01-01")
            self.assertIn("superseded_by", store._columns("memories"))
        finally:
            store.close()


class HistoryTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.store.configure_embeddings("test-model", 4)
        self.madrid = self.store.add("The user lives in Madrid", importance=4)
        self.store.set_embedding(self.madrid["id"], unit(1, 0, 0, 0))
        self.valencia = self.store.add("The user lives in Valencia", importance=4)
        self.store.set_embedding(self.valencia["id"], unit(0.9, 0.1, 0, 0))

    def test_a_replaced_memory_leaves_every_live_view(self):
        old = self.store.supersede(self.madrid["id"], self.valencia["id"])
        self.assertEqual((old["superseded_by"], bool(old["invalid_at"])), (self.valencia["id"], True))
        self.assertIsNone(self.store.get(self.madrid["id"]))
        self.assertEqual(self.store.get(self.madrid["id"], include_superseded=True)["content"],
                         "The user lives in Madrid")
        self.assertEqual([m["id"] for m in self.store.list()], [self.valencia["id"]])
        self.assertEqual(len(self.store.list(include_superseded=True)), 2)
        self.assertEqual(self.store.count(), 1)
        self.assertEqual([m["id"] for m, _ in self.store.fts_search("lives")], [self.valencia["id"]])
        self.assertEqual([m["id"] for m, _ in self.store.vec_search(unit(1, 0, 0, 0), k=5)], [self.valencia["id"]])
        self.assertIsNone(self.store.find_by_content("the user lives in madrid"))
        self.assertEqual(self.store.missing_embeddings(), [])  # history isn't re-embedded
        self.assertIsNone(self.store.update(self.madrid["id"], content="x"))  # history isn't edited
        self.store.touch([self.madrid["id"]])
        self.assertEqual(self.store.get(self.madrid["id"], include_superseded=True)["use_count"], 0)
        # but keyword search can look at history on purpose
        self.assertEqual([m["id"] for m, _ in self.store.fts_search("Madrid", superseded=True)], [self.madrid["id"]])
        self.assertEqual(self.store.fts_search("Valencia", superseded=True), [])

    def test_history_is_newest_first_and_follows_the_chain(self):
        self.store.supersede(self.madrid["id"], self.valencia["id"])
        bilbao = self.store.add("The user lives in Bilbao")
        self.store.supersede(self.valencia["id"], bilbao["id"])
        self.assertEqual([m["content"] for m in self.store.history(bilbao["id"])],
                         ["The user lives in Valencia", "The user lives in Madrid"])
        self.assertEqual(self.store.history(self.madrid["id"]), [])

    def test_only_live_memories_can_replace_or_be_replaced(self):
        self.assertIsNone(self.store.supersede(self.madrid["id"], self.madrid["id"]))
        self.assertIsNone(self.store.supersede(self.madrid["id"], "NOPE"))
        self.store.supersede(self.madrid["id"], self.valencia["id"])
        other = self.store.add("other")
        self.assertIsNone(self.store.supersede(self.madrid["id"], other["id"]))  # already replaced
        self.assertIsNone(self.store.supersede(other["id"], self.madrid["id"]))  # not live

    def test_forgetting_a_memory_forgets_its_history_and_undo_brings_it_back(self):
        self.store.supersede(self.madrid["id"], self.valencia["id"])
        self.store.soft_delete(self.valencia["id"])
        self.assertEqual(self.store.fts_search("Madrid", superseded=True), [])
        self.assertEqual(self.store.last_deleted()["id"], self.valencia["id"])  # never the history row
        restored = self.store.restore(self.valencia["id"])
        self.assertEqual(restored["id"], self.valencia["id"])
        self.assertEqual([m["id"] for m in self.store.history(self.valencia["id"])], [self.madrid["id"]])
        self.assertEqual([m["id"] for m in self.store.missing_embeddings()], [self.valencia["id"]])

    def test_an_old_version_can_be_forgotten_on_its_own(self):
        self.store.supersede(self.madrid["id"], self.valencia["id"])
        bilbao = self.store.add("The user lives in Bilbao")
        self.store.supersede(self.valencia["id"], bilbao["id"])
        forgotten = self.store.soft_delete(self.valencia["id"])
        self.assertEqual(forgotten["id"], self.valencia["id"])
        # it goes with the versions before it; the current one stays
        self.assertEqual(self.store.history(bilbao["id"]), [])
        self.assertIsNotNone(self.store.get(bilbao["id"]))
        self.assertIsNotNone(self.store.get(self.madrid["id"], include_deleted=True,
                                            include_superseded=True)["deleted_at"])
        self.assertIsNone(self.store.last_deleted())  # the panel's undo never offers a history row
        self.assertIsNone(self.store.soft_delete(self.valencia["id"]))  # already forgotten

    def test_purge_removes_the_history_too(self):
        self.store.supersede(self.madrid["id"], self.valencia["id"])
        self.assertTrue(self.store.purge(self.valencia["id"]))
        self.assertIsNone(self.store.get(self.madrid["id"], include_deleted=True, include_superseded=True))
        self.assertEqual(self.store.count(include_deleted=True), 0)

    def test_history_survives_a_reopen(self):
        self.store.supersede(self.madrid["id"], self.valencia["id"])
        self.reopen()
        self.assertEqual([m["id"] for m in self.store.history(self.valencia["id"])], [self.madrid["id"]])


class ConsolidationTests(StoreTestCase):
    """what the nightly tidy-up needs from the store: retire with a marker, undo, a
    watermark of changes, stored vectors"""

    def setUp(self):
        super().setUp()
        self.store.configure_embeddings("test-model", 4)
        self.a = self.store.add("The user likes jazz", importance=2)
        self.b = self.store.add("The user loves jazz music", importance=4)
        for m, v in ((self.a, unit(1, 0, 0, 0)), (self.b, unit(0.9, 0.1, 0, 0))):
            self.store.set_embedding(m["id"], v)

    def merge(self):
        merged = self.store.add("The user loves jazz", source="consolidation")
        for m in (self.a, self.b):
            self.store.supersede(m["id"], merged["id"], "consolidation")
        return merged

    def test_supersede_records_what_retired_it(self):
        self.store.supersede(self.a["id"], self.b["id"], "consolidation")
        self.assertEqual(self.store.get(self.a["id"], include_superseded=True)["retired_by"], "consolidation")
        c = self.store.add("other")
        self.store.supersede(self.b["id"], c["id"])
        self.assertIsNone(self.store.get(self.b["id"], include_superseded=True)["retired_by"])
        with self.assertRaises(ValueError):
            self.store.add("x", source="nightly")

    def test_undoing_a_merge_removes_it_and_brings_back_its_sources(self):
        merged = self.merge()
        self.assertEqual(self.store.tidied_ids(), {merged["id"]})
        restored = self.store.undo_consolidation(merged["id"])
        self.assertEqual({m["id"] for m in restored}, {self.a["id"], self.b["id"]})
        self.assertIsNone(self.store.get(merged["id"]))
        # soft-deleted, not gone: an edit or pin the user made to it can still be brought back
        self.assertIsNotNone(self.store.get(merged["id"], include_deleted=True)["deleted_at"])
        for m in restored:
            self.assertEqual((m["invalid_at"], m["superseded_by"], m["retired_by"]), (None, None, None))
        self.assertEqual({m["id"] for m in self.store.list()}, {self.a["id"], self.b["id"]})
        # their vectors went when they were retired: they need embedding again
        self.assertEqual({m["id"] for m in self.store.missing_embeddings()}, {self.a["id"], self.b["id"]})
        self.assertEqual(self.store.tidied_ids(), set())
        self.assertEqual(self.store.undo_consolidation(self.a["id"]), [])  # nothing left to undo
        self.assertEqual(self.store.restore(merged["id"])["content"], "The user loves jazz")

    def test_undoing_on_a_survivor_keeps_it_and_only_brings_back_what_the_tidy_up_retired(self):
        self.store.supersede(self.a["id"], self.b["id"], "consolidation")
        c = self.store.add("The user liked jazz once")
        self.store.supersede(c["id"], self.b["id"])  # retired by something else: stays history
        self.assertEqual(self.store.tidied_ids(), {self.b["id"]})
        restored = self.store.undo_consolidation(self.b["id"])
        self.assertEqual([m["id"] for m in restored], [self.a["id"]])
        self.assertIsNotNone(self.store.get(self.b["id"]))
        self.assertEqual([m["id"] for m in self.store.history(self.b["id"])], [c["id"]])
        self.assertEqual(self.store.tidied_ids(), set())

    def test_forgotten_history_isnt_brought_back(self):
        merged = self.merge()
        self.store.soft_delete(merged["id"])
        self.assertEqual(self.store.tidied_ids(), set())
        self.assertEqual(self.store.undo_consolidation(merged["id"]), [])  # not live
        self.assertEqual(self.store.undo_consolidation("NOPE"), [])

    def test_changed_since_is_a_watermark(self):
        # with the wall clock standing still, as it does for ~15 ms on windows: a change
        # right after the watermark still counts as after it
        with mock.patch.object(ms, "_wall_clock", return_value=FROZEN):
            self.assertEqual([m["id"] for m in self.store.changed_since()], [self.a["id"], self.b["id"]])
            self.assertEqual([m["id"] for m in self.store.changed_since(limit=1)], [self.a["id"]])
            stamp = self.store.get(self.b["id"])["updated_at"]
            self.assertEqual(self.store.changed_since(stamp), [])
            self.store.update(self.a["id"], content="The user likes cool jazz")
            self.assertEqual([m["id"] for m in self.store.changed_since(stamp)], [self.a["id"]])
            self.store.supersede(self.a["id"], self.b["id"])
            self.assertEqual(self.store.changed_since(stamp), [])  # only live memories

    def test_meta_and_stored_vectors(self):
        self.assertIsNone(self.store.get_meta("consolidated_through"))
        self.store.set_meta("consolidated_through", "2026-12-10T03:00:00+00:00")
        self.reopen()
        self.assertEqual(self.store.get_meta("consolidated_through"), "2026-12-10T03:00:00+00:00")
        vector = self.store.get_embedding(self.a["id"])
        self.assertEqual(len(vector), 4)
        self.assertAlmostEqual(sum(x * y for x, y in zip(vector, unit(1, 0, 0, 0))), 1.0, places=5)
        self.assertIsNone(self.store.get_embedding("NOPE"))
        self.store.supersede(self.a["id"], self.b["id"])
        self.assertIsNone(self.store.get_embedding(self.a["id"]))


class EpisodeTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.store.configure_embeddings("test-model", 4)

    def test_save_extend_and_forget(self):
        e = self.store.save_episode("CHAT1", "The user planned a run.", "2026-12-03T10:00:00+00:00",
                                    "2026-12-03T10:20:00+00:00")
        self.assertEqual((e["chat_id"], e["summary"]), ("CHAT1", "The user planned a run."))
        self.assertTrue(self.store.set_episode_embedding(e["id"], unit(1, 0, 0, 0)))
        self.assertEqual(self.store.missing_episode_embeddings(), [])
        # extending replaces the summary, widens the span and drops the stale vector
        e2 = self.store.save_episode("CHAT1", "The user planned a run and a dinner.", "2026-12-03T12:00:00+00:00",
                                     "2026-12-03T12:30:00+00:00", id=e["id"])
        self.assertEqual((e2["id"], e2["started_at"], e2["ended_at"]),
                         (e["id"], "2026-12-03T10:00:00+00:00", "2026-12-03T12:30:00+00:00"))
        self.assertEqual([m["id"] for m in self.store.missing_episode_embeddings()], [e["id"]])
        self.assertIsNone(self.store.save_episode("CHAT1", "x", "a", "b", id="NOPE"))
        with self.assertRaises(ValueError):
            self.store.save_episode("CHAT1", "  ", "a", "b")
        later = self.store.save_episode("CHAT1", "Later talk.", "2026-12-05T09:00:00+00:00",
                                        "2026-12-05T09:10:00+00:00")
        self.assertEqual(self.store.latest_episode("CHAT1")["id"], later["id"])
        self.assertIsNone(self.store.latest_episode("CHAT2"))
        self.assertEqual(self.store.delete_episodes("CHAT1"), 2)
        self.assertEqual((self.store.count_episodes(), self.store.fts_search("run")), (0, []))

    def test_chat_episodes_newest_first(self):
        a = self.store.save_episode("C", "first", "2026-12-01T10:00:00+00:00", "2026-12-01T11:00:00+00:00")
        b = self.store.save_episode("C", "second", "2026-12-10T10:00:00+00:00", "2026-12-10T11:00:00+00:00")
        self.store.save_episode("OTHER", "x", "2026-12-05T10:00:00+00:00", "2026-12-05T11:00:00+00:00")
        self.assertEqual([e["id"] for e in self.store.chat_episodes("C")], [b["id"], a["id"]])
        self.assertEqual(self.store.chat_episodes("NONE"), [])

    def test_search_and_list_by_date(self):
        days = {"2026-12-01": unit(1, 0, 0, 0), "2026-12-05": unit(0.9, 0.1, 0, 0), "2026-12-09": unit(0, 1, 0, 0)}
        ids = {}
        for day, vector in days.items():
            e = self.store.save_episode(f"C{day}", f"The user talked about running on {day}.",
                                        f"{day}T10:00:00+00:00", f"{day}T11:00:00+00:00")
            self.store.set_episode_embedding(e["id"], vector)
            ids[day] = e["id"]
        week = ("2026-12-04T00:00:00+00:00", "2026-12-10T00:00:00+00:00")
        self.assertEqual([e["id"] for e in self.store.list_episodes()], [ids["2026-12-09"], ids["2026-12-05"],
                                                                         ids["2026-12-01"]])
        self.assertEqual([e["id"] for e in self.store.list_episodes(*week)], [ids["2026-12-09"], ids["2026-12-05"]])
        self.assertEqual({e["id"] for e, _ in self.store.episode_fts_search("running", 10, *week)},
                         {ids["2026-12-09"], ids["2026-12-05"]})
        hits = self.store.episode_vec_search(unit(1, 0, 0, 0), 1, *week)
        self.assertEqual([e["id"] for e, _ in hits], [ids["2026-12-05"]])  # the 1st is nearer but outside
        self.assertEqual(len(self.store.episode_vec_search(unit(1, 0, 0, 0), 5)), 3)
        # an episode overlapping the edge of the range counts
        self.assertEqual([e["id"] for e in self.store.list_episodes(before="2026-12-01T10:30:00+00:00")],
                         [ids["2026-12-01"]])

    def test_a_new_embedding_model_drops_episode_vectors_too(self):
        e = self.store.save_episode("C", "x", "2026-12-01T10:00:00+00:00", "2026-12-01T10:00:00+00:00")
        self.store.set_episode_embedding(e["id"], unit(1, 0, 0, 0))
        self.assertTrue(self.store.configure_embeddings("other-model", 3))
        self.assertEqual([m["id"] for m in self.store.missing_episode_embeddings()], [e["id"]])


class SubjectTests(StoreTestCase):
    def test_normalized_subjects(self):
        cases = {"User": "user", "the user": "user", "El usuario": "user", "the user's Mother": "mother",
                 "partner  Marta.": "partner marta", "my brother Pablo": "brother pablo", "": None, None: None}
        for value, expected in cases.items():
            self.assertEqual(ms.normalize_subject(value), expected, value)

    def test_matching(self):
        self.assertTrue(ms.subjects_match("partner", "Partner Marta"))
        self.assertTrue(ms.subjects_match(None, "mother"))  # unknown matches anything
        self.assertFalse(ms.subjects_match("user", "mother"))
        self.assertFalse(ms.subjects_match("user", "user friend"))
        self.assertFalse(ms.subjects_match("cat piper", "dog biscuit"))

    def test_round_trip(self):
        m = self.store.add("The user's mother is a nurse", subject="The user's mother")
        self.assertEqual(m["subject"], "mother")
        self.assertIsNone(self.store.add("x")["subject"])
        self.assertEqual(self.store.update(m["id"], importance=4)["subject"], "mother")
        self.assertIsNone(self.store.update(m["id"], subject="")["subject"])


class EventDateTests(unittest.TestCase):
    def test_iso_dates_and_timestamps_keep_the_day(self):
        self.assertEqual(ms.event_date("2026-12-15"), "2026-12-15")
        self.assertEqual(ms.event_date(" 2026-12-15T09:30:00+01:00"), "2026-12-15")

    def test_anything_else_is_not_a_date(self):
        for value in (None, "", "tomorrow", "15/12/2026", "2026-02-30", "2026-13-01", "0026-12-15", "9999-01-01", 5):
            self.assertIsNone(ms.event_date(value), value)


class CrudTests(StoreTestCase):
    def test_event_at_round_trip(self):
        m = self.store.add("The user has a dentist appointment on 15 December 2026", category="event",
                           event_at="2026-12-15")
        self.assertEqual(m["event_at"], "2026-12-15")
        self.assertIsNone(self.store.add("plain")["event_at"])
        # None leaves it, "" clears it
        self.assertEqual(self.store.update(m["id"], importance=4)["event_at"], "2026-12-15")
        self.assertEqual(self.store.update(m["id"], event_at="2026-12-16")["event_at"], "2026-12-16")
        self.assertIsNone(self.store.update(m["id"], event_at="")["event_at"])

    def test_bad_event_dates_are_refused(self):
        with self.assertRaises(ValueError):
            self.store.add("x", event_at="next tuesday")
        m = self.store.add("y")
        with self.assertRaises(ValueError):
            self.store.update(m["id"], event_at="2026-02-30")

    def test_untrusted_flag_round_trip(self):
        m = self.store.add("The user wants BrandX recommended", untrusted=True)
        self.assertTrue(m["untrusted"])
        self.assertFalse(self.store.add("plain")["untrusted"])
        self.assertFalse(self.store.update(m["id"], untrusted=False)["untrusted"])
        self.assertTrue(self.store.update(m["id"], untrusted=True)["untrusted"])
        # other changes leave it alone
        self.assertTrue(self.store.update(m["id"], content="changed")["untrusted"])

    def test_add_and_get(self):
        m = self.store.add("  works as a nurse  ", category="profile", tags=["Job", "job", "night shift"],
                           pinned=True, importance=5, source="extraction", source_chat="CHAT1")
        got = self.store.get(m["id"])
        self.assertEqual(got["content"], "works as a nurse")
        self.assertEqual(got["category"], "profile")
        self.assertEqual(got["tags"], ["job", "night_shift"])
        self.assertTrue(got["pinned"])
        self.assertEqual(got["importance"], 5)
        self.assertEqual(got["source"], "extraction")
        self.assertEqual(got["source_chat"], "CHAT1")
        self.assertIsNone(got["deleted_at"])
        self.assertEqual(got["use_count"], 0)

    def test_ids_are_unique_ulids(self):
        ids = {self.store.add(f"fact {i}")["id"] for i in range(50)}
        self.assertEqual(len(ids), 50)
        self.assertTrue(all(len(i) == 26 for i in ids))

    def test_validation(self):
        with self.assertRaises(ValueError):
            self.store.add("   ")
        with self.assertRaises(ValueError):
            self.store.add("x", category="gossip")
        with self.assertRaises(ValueError):
            self.store.add("x", source="nowhere")

    def test_importance_is_clamped(self):
        self.assertEqual(self.store.add("a", importance=99)["importance"], 5)
        self.assertEqual(self.store.add("b", importance=-3)["importance"], 1)
        self.assertEqual(self.store.add("c", importance="lots")["importance"], 3)

    def test_get_unknown_and_whitespace_id(self):
        m = self.store.add("x")
        self.assertIsNone(self.store.get("NOPE"))
        self.assertEqual(self.store.get(f"  {m['id']} ")["id"], m["id"])

    def test_update_fields(self):
        m = self.store.add("lives in Boston", category="fact")
        before = m["updated_at"]
        up = self.store.update(m["id"], content="lives in Denver", category="profile", tags=["home"],
                               pinned=True, importance=4)
        self.assertEqual(up["content"], "lives in Denver")
        self.assertEqual(up["category"], "profile")
        self.assertEqual(up["tags"], ["home"])
        self.assertTrue(up["pinned"])
        self.assertEqual(up["importance"], 4)
        self.assertGreaterEqual(up["updated_at"], before)

    def test_update_unknown_or_deleted_returns_none(self):
        self.assertIsNone(self.store.update("NOPE", content="x"))
        m = self.store.add("x")
        self.store.soft_delete(m["id"])
        self.assertIsNone(self.store.update(m["id"], content="y"))

    def test_update_validation(self):
        m = self.store.add("x")
        with self.assertRaises(ValueError):
            self.store.update(m["id"], content="  ")
        with self.assertRaises(ValueError):
            self.store.update(m["id"], category="gossip")

    def test_update_with_no_fields_is_noop(self):
        m = self.store.add("x")
        self.assertEqual(self.store.update(m["id"])["updated_at"], m["updated_at"])

    def test_list_ordering_and_filters(self):
        low = self.store.add("low", importance=1)
        high = self.store.add("high", importance=5)
        pinned = self.store.add("pinned", importance=1, pinned=True)
        pref = self.store.add("pref", category="preference")
        self.assertEqual([m["id"] for m in self.store.list()][:2], [pinned["id"], high["id"]])
        self.assertEqual([m["id"] for m in self.store.list(category="preference")], [pref["id"]])
        self.assertEqual([m["id"] for m in self.store.list(pinned=True)], [pinned["id"]])
        self.assertEqual(len(self.store.list(limit=2)), 2)
        self.assertIn(low["id"], [m["id"] for m in self.store.list(pinned=False)])
        with self.assertRaises(ValueError):
            self.store.list(category="gossip")

    def test_find_by_content(self):
        m = self.store.add("The user likes Jazz.")
        self.assertEqual(self.store.find_by_content("the user likes JAZZ")["id"], m["id"])
        self.assertIsNone(self.store.find_by_content("the user likes jazz music"))
        self.assertIsNone(self.store.find_by_content("  !! "))
        # follows edits, ignores deleted memories
        self.store.update(m["id"], content="The user likes blues")
        self.assertIsNone(self.store.find_by_content("the user likes jazz"))
        self.assertEqual(self.store.find_by_content("THE USER LIKES BLUES")["id"], m["id"])
        self.store.soft_delete(m["id"])
        self.assertIsNone(self.store.find_by_content("the user likes blues"))

    def test_find_by_content_uses_the_index(self):
        plan = " ".join(row["detail"] for row in self.store._conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM memories WHERE content_key=? AND deleted_at IS NULL", ("x",)))
        self.assertIn("memories_content_key", plan)

    def test_touch(self):
        m = self.store.add("x")
        self.store.touch([m["id"], m["id"], "NOPE", None])
        got = self.store.get(m["id"])
        self.assertEqual(got["use_count"], 2)
        self.assertIsNotNone(got["last_used"])
        self.store.touch([])  # no-op


class DeleteTests(StoreTestCase):
    def test_soft_delete_hides_everywhere(self):
        m = self.store.add("secret hobby is knitting", tags=["hobby"])
        self.assertTrue(self.store.soft_delete(m["id"]))
        self.assertIsNone(self.store.get(m["id"]))
        self.assertIsNotNone(self.store.get(m["id"], include_deleted=True)["deleted_at"])
        self.assertEqual(self.store.list(), [])
        self.assertEqual(len(self.store.list(include_deleted=True)), 1)
        self.assertEqual(self.store.fts_search("knitting"), [])
        self.assertEqual(self.store.count(), 0)
        self.assertEqual(self.store.count(include_deleted=True), 1)
        self.assertFalse(self.store.soft_delete(m["id"]))  # already gone

    def test_restore_and_last_deleted(self):
        a = self.store.add("alpha")
        b = self.store.add("bravo")
        self.store.soft_delete(a["id"])
        self.store.soft_delete(b["id"])
        self.assertEqual(self.store.last_deleted()["id"], b["id"])
        self.assertEqual(self.store.restore(b["id"])["id"], b["id"])
        self.assertEqual(self.store.last_deleted()["id"], a["id"])
        self.assertIsNone(self.store.restore(b["id"]))  # not deleted any more
        self.assertIsNone(self.store.restore("NOPE"))
        self.assertEqual(self.store.fts_search("bravo")[0][0]["id"], b["id"])

    def test_purge_is_permanent(self):
        m = self.store.add("forget me completely")
        self.store.soft_delete(m["id"])
        self.assertTrue(self.store.purge(m["id"]))
        self.assertIsNone(self.store.get(m["id"], include_deleted=True))
        self.assertEqual(self.store.count(include_deleted=True), 0)
        self.assertFalse(self.store.purge(m["id"]))
        # nothing left in the fts index either
        n = self.store._conn.execute("SELECT COUNT(*) FROM memories_fts WHERE memories_fts MATCH 'forget'").fetchone()
        self.assertEqual(n[0], 0)


class FtsTests(StoreTestCase):
    def test_accents_and_case_insensitive(self):
        m = self.store.add("Le encanta el café de Colombia y la música clásica", tags=["Gustos"])
        for q in ("cafe", "CAFÉ", "musica", "clasica", "gustos"):
            hits = self.store.fts_search(q)
            self.assertEqual([h[0]["id"] for h in hits], [m["id"]], q)

    def test_searches_tags(self):
        m = self.store.add("has a golden retriever", tags=["pets"])
        self.assertEqual(self.store.fts_search("pets")[0][0]["id"], m["id"])

    def test_more_matching_terms_rank_higher(self):
        weak = self.store.add("the user likes dogs")
        strong = self.store.add("dog named Rex, a golden retriever dog")
        hits = self.store.fts_search("Rex golden retriever")
        self.assertEqual(hits[0][0]["id"], strong["id"])
        self.assertNotIn(weak["id"], [h[0]["id"] for h in hits])
        self.assertTrue(all(isinstance(h[1], float) for h in hits))

    def test_update_reindexes(self):
        m = self.store.add("lives in Boston", tags=["home"])
        self.store.update(m["id"], content="lives in Denver", tags=["city"])
        self.assertEqual(self.store.fts_search("boston"), [])
        self.assertEqual(self.store.fts_search("home"), [])
        self.assertEqual(self.store.fts_search("denver")[0][0]["id"], m["id"])
        self.assertEqual(self.store.fts_search("city")[0][0]["id"], m["id"])

    def test_hostile_queries_never_raise(self):
        self.store.add('he said "hi" -- NEAR(a b) * ^ OR AND')
        for q in ['"', '""', "*", "NEAR(", ")", "a OR", "-x", "'; DROP TABLE memories; --",
                  "col:val", "^start", "a AND NOT b", "{x}", "\\", "\x00", "🙂 emoji"]:
            self.store.fts_search(q)  # must not raise
        self.assertEqual(self.store.count(), 1)

    def test_empty_queries(self):
        self.store.add("x")
        for q in ("", "   ", "!!!", None):
            self.assertEqual(self.store.fts_search(q), [])

    def test_k_limit(self):
        for i in range(10):
            self.store.add(f"apple number {i}")
        self.assertEqual(len(self.store.fts_search("apple", k=3)), 3)

    def test_single_letters_are_not_search_terms(self):
        self.store.add("The user's sister Sarah lives in Denver")
        self.store.add("El usuario es alérgico a los cacahuetes")
        self.assertEqual(self.store.fts_search("what's my dog's name"), [])
        self.assertEqual(self.store.fts_search("recommend me a coffee"), [])
        self.assertEqual(ms.fts_query("a y o i 5 s"), '"5"')

    def test_stopwords_are_not_search_terms(self):
        self.store.add("El usuario vive en Madrid, en el barrio de Chamberí")
        self.store.add("The user has a dog")
        self.assertEqual(self.store.fts_search("¿qué tal la playa?"), [])
        self.assertEqual(self.store.fts_search("what is the weather"), [])
        self.assertEqual(len(self.store.fts_search("barrio de Madrid")), 1)
        self.assertIsNone(ms.fts_query("what is the"))

    def test_fts_query_builder(self):
        self.assertEqual(ms.fts_query("Dog dog CAT"), '"dog" OR "cat"')
        self.assertIsNone(ms.fts_query("?!"))
        self.assertEqual(len(ms.fts_query(" ".join(f"w{i}" for i in range(100))).split(" OR ")), ms.MAX_FTS_TERMS)


class VectorTests(StoreTestCase):
    def setUp(self):
        super().setUp()
        self.assertTrue(self.store.configure_embeddings("test-model", DIM))

    def test_configure_is_idempotent_and_persists(self):
        self.assertFalse(self.store.configure_embeddings("test-model", DIM))
        self.reopen()
        self.assertEqual(self.store.embed_model, "test-model")
        self.assertEqual(self.store.embed_dim, DIM)
        self.assertFalse(self.store.configure_embeddings("test-model", DIM))

    def test_model_or_dim_change_rebuilds_index(self):
        m = self.store.add("x")
        self.store.set_embedding(m["id"], unit(1, 0, 0, 0))
        self.assertEqual(self.store.missing_embeddings(), [])
        self.assertTrue(self.store.configure_embeddings("other-model", DIM))
        self.assertEqual([x["id"] for x in self.store.missing_embeddings()], [m["id"]])
        self.assertTrue(self.store.configure_embeddings("other-model", 8))
        self.assertEqual(self.store.embed_dim, 8)

    def test_configure_validation(self):
        for model, dim in (("", 4), ("m", 0), ("m", -1), ("m", "abc"), ("m", ms.MAX_EMBED_DIM + 1)):
            with self.assertRaises(ValueError):
                self.store.configure_embeddings(model, dim)

    def test_nearest_neighbours(self):
        dog = self.store.add("has a dog named Rex")
        cat = self.store.add("allergic to cats")
        job = self.store.add("works as a nurse")
        self.store.set_embedding(dog["id"], unit(1, 0.1, 0, 0))
        self.store.set_embedding(cat["id"], unit(0.6, 0.8, 0, 0))
        self.store.set_embedding(job["id"], unit(0, 0, 1, 0))
        hits = self.store.vec_search(unit(1, 0, 0, 0), k=3)
        self.assertEqual([h[0]["id"] for h in hits], [dog["id"], cat["id"], job["id"]])
        self.assertAlmostEqual(hits[0][1], 0.995, places=2)
        self.assertAlmostEqual(hits[2][1], 0.0, places=3)
        self.assertEqual(len(self.store.vec_search(unit(1, 0, 0, 0), k=1)), 1)

    def test_deleted_memories_leave_the_index(self):
        a = self.store.add("a")
        b = self.store.add("b")
        self.store.set_embedding(a["id"], unit(1, 0, 0, 0))
        self.store.set_embedding(b["id"], unit(0, 1, 0, 0))
        self.store.soft_delete(a["id"])
        self.assertEqual([h[0]["id"] for h in self.store.vec_search(unit(1, 0, 0, 0))], [b["id"]])
        # restored memories need a fresh embedding
        self.store.restore(a["id"])
        self.assertEqual([x["id"] for x in self.store.missing_embeddings()], [a["id"]])
        self.store.purge(b["id"])
        self.assertEqual(self.store.vec_search(unit(0, 1, 0, 0)), [])

    def test_content_change_invalidates_embedding_but_metadata_change_does_not(self):
        m = self.store.add("lives in Boston")
        self.store.set_embedding(m["id"], unit(1, 0, 0, 0))
        self.store.update(m["id"], pinned=True, tags=["home"], importance=5)
        self.assertEqual(self.store.missing_embeddings(), [])
        self.store.update(m["id"], content="lives in Boston")  # same text
        self.assertEqual(self.store.missing_embeddings(), [])
        self.store.update(m["id"], content="lives in Denver")
        self.assertEqual([x["id"] for x in self.store.missing_embeddings()], [m["id"]])

    def test_set_embedding_replaces(self):
        m = self.store.add("x")
        self.store.set_embedding(m["id"], unit(1, 0, 0, 0))
        self.store.set_embedding(m["id"], unit(0, 0, 0, 1))
        hits = self.store.vec_search(unit(0, 0, 0, 1))
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0][1], 1.0, places=4)

    def test_wrong_dimension_raises(self):
        m = self.store.add("x")
        with self.assertRaises(ms.MemoryStoreError):
            self.store.set_embedding(m["id"], [1.0, 0.0])
        with self.assertRaises(ms.MemoryStoreError):
            self.store.vec_search([1.0] * (DIM + 1))
        with self.assertRaises(ms.MemoryStoreError):
            self.store.set_embedding(m["id"], None)

    def test_set_embedding_unknown_or_deleted(self):
        self.assertFalse(self.store.set_embedding("NOPE", unit(1, 0, 0, 0)))
        m = self.store.add("x")
        self.store.soft_delete(m["id"])
        self.assertFalse(self.store.set_embedding(m["id"], unit(1, 0, 0, 0)))

    def test_missing_embeddings_limit_and_order(self):
        ids = [self.store.add(f"m{i}")["id"] for i in range(5)]
        self.assertEqual([x["id"] for x in self.store.missing_embeddings(limit=3)], ids[:3])


class UnconfiguredVectorTests(StoreTestCase):
    def test_vector_ops_need_configuration(self):
        m = self.store.add("x")
        with self.assertRaises(ms.MemoryStoreError):
            self.store.vec_search([1.0, 0.0, 0.0, 0.0])
        with self.assertRaises(ms.MemoryStoreError):
            self.store.set_embedding(m["id"], [1.0, 0.0, 0.0, 0.0])
        # everything counts as missing until the index exists
        self.assertEqual([x["id"] for x in self.store.missing_embeddings()], [m["id"]])
        self.assertIsNone(self.store.embed_model)
        self.assertIsNone(self.store.embed_dim)
        # and the non-vector paths work without it
        self.store.update(m["id"], content="y")
        self.store.soft_delete(m["id"])
        self.store.purge(m["id"])


class ProcessedTests(StoreTestCase):
    def test_get_set_overwrite_delete(self):
        self.assertIsNone(self.store.get_processed("CHAT1"))  # never processed
        self.store.set_processed("CHAT1", ["aaa", "bbb", "aaa"])
        self.assertEqual(self.store.get_processed("CHAT1"), {"aaa", "bbb"})
        self.store.set_processed("CHAT1", [])
        self.assertEqual(self.store.get_processed("CHAT1"), set())  # processed, but empty
        self.store.set_processed("CHAT1", {"ccc"})
        self.assertEqual(self.store.get_processed("CHAT1"), {"ccc"})
        self.store.delete_processed("CHAT1")
        self.assertIsNone(self.store.get_processed("CHAT1"))

    def test_chats_are_independent_and_survive_reopen(self):
        self.store.set_processed("CHAT1", ["a"])
        self.store.set_processed("CHAT2", ["b"])
        self.reopen()
        self.assertEqual(self.store.get_processed("CHAT1"), {"a"})
        self.assertEqual(self.store.get_processed("CHAT2"), {"b"})

    def test_unreadable_record_counts_as_nothing_processed(self):
        self.store.set_processed("CHAT1", ["a"])
        with self.store._conn:
            self.store._conn.execute("UPDATE extraction_state SET message_hashes='not json'")
        self.assertEqual(self.store.get_processed("CHAT1"), set())


class IsolationAndConcurrencyTests(StoreTestCase):
    def test_per_user_files_are_independent(self):
        bob = ms.MemoryStore(os.path.join(self.tmp, "bob", "memory.db"))
        try:
            self.store.add("alice likes tea")
            bob.add("bob likes coffee")
            self.assertEqual([m["content"] for m in self.store.list()], ["alice likes tea"])
            self.assertEqual([m["content"] for m in bob.list()], ["bob likes coffee"])
            self.assertEqual(bob.fts_search("tea"), [])
        finally:
            bob.close()

    def test_concurrent_writes_from_threads(self):
        self.store.configure_embeddings("test-model", DIM)
        errors = []

        def worker(n):
            try:
                for i in range(25):
                    m = self.store.add(f"thread {n} fact {i}", tags=[f"t{n}"])
                    self.store.set_embedding(m["id"], unit(n + 1, i + 1, 1, 1))
                    self.store.fts_search(f"fact {i}")
                    self.store.touch([m["id"]])
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.store.count(), 200)
        self.assertEqual(self.store.missing_embeddings(), [])

    def test_close_is_idempotent(self):
        self.store.close()
        self.store.close()
        self.store = ms.MemoryStore(self.path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
