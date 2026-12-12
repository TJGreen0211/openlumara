"""
Self-contained tests for core/embeddings.py (in-process EmbeddingGemma-300M
via onnxruntime, downloaded to data/embeddings/ and verified by sha256).

A fake `core` module is injected so the app is never bootstrapped. Downloads
are faked by patching _fetch, and inference by a fake tokenizer/session, so
the unit tests need no network and no model.

RealModelTest runs the actual model only if it is already downloaded (start the
app once, or set OL_EMBED_MODEL_DIR to a folder holding model_q4.onnx,
model_q4.onnx_data and tokenizer.json); otherwise it is skipped.

Run:  venv\\Scripts\\python tests\\test_embeddings.py
"""
import asyncio
import hashlib
import importlib.util
import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

LOGS = []
DATA_ROOT = tempfile.mkdtemp(prefix="openlumara_embed_")

_core_mod = types.ModuleType("core")
_core_mod.log = lambda category, msg: LOGS.append((category, msg))
_core_mod.detail_error = lambda e: f"{type(e).__name__}: {e}"


def _fake_data_path(subpath=None, user=None):
    base = os.path.join(DATA_ROOT, user) if user else DATA_ROOT
    return os.path.join(base, subpath) if subpath else base


_core_mod.get_data_path = _fake_data_path
sys.modules["core"] = _core_mod

_spec = importlib.util.spec_from_file_location("ol_embeddings_under_test", os.path.join(ROOT, "core", "embeddings.py"))
emb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(emb)
ONNX = emb.ONNX_FILE


def run(coro):
    return asyncio.run(coro)


def fake_files(contents: dict):
    """MODEL_FILES entries for tiny fake payloads"""
    return {name: (f"repo/{name}", len(data), hashlib.sha256(data).hexdigest()) for name, data in contents.items()}


class DownloadTests(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(emb.model_dir(), ignore_errors=True)
        self.payloads = {ONNX: b"onnx-bytes" * 100, "model_q4.onnx_data": b"weights" * 50,
                         "tokenizer.json": b'{"tok": 1}'}
        self.files_patch = mock.patch.object(emb, "MODEL_FILES", fake_files(self.payloads))
        self.files_patch.start()
        self.addCleanup(self.files_patch.stop)
        self.fetched = []

    def fake_fetch(self, overrides=None):
        overrides = overrides or {}

        def _fetch(url, tmp_path, name, expected_size):
            self.fetched.append((url, name))
            with open(tmp_path, "wb") as f:
                f.write(overrides.get(name, self.payloads[name]))
        return _fetch

    def test_model_dir_is_global_not_per_user(self):
        self.assertEqual(emb.model_dir(), os.path.join(DATA_ROOT, "embeddings", "embeddinggemma-300m"))
        self.assertTrue(os.path.isdir(emb.model_dir()))

    def test_install_downloads_and_verifies(self):
        with mock.patch.object(emb, "_fetch", self.fake_fetch()):
            emb._install()
        self.assertTrue(emb.is_installed())
        self.assertEqual({n for _, n in self.fetched}, {ONNX, "model_q4.onnx_data", "tokenizer.json"})
        # pinned revision of the onnx export in the url
        self.assertTrue(all(emb.MODEL_REVISION in url and emb.MODEL_REPO in url for url, _ in self.fetched))
        with open(os.path.join(emb.model_dir(), ONNX), "rb") as f:
            self.assertEqual(f.read(), self.payloads[ONNX])
        self.assertEqual([f for f in os.listdir(emb.model_dir()) if f.endswith(".part")], [])

    def test_install_skips_files_already_present(self):
        with mock.patch.object(emb, "_fetch", self.fake_fetch()):
            emb._install()
            self.fetched.clear()
            emb._install()
        self.assertEqual(self.fetched, [])

    def test_only_missing_files_are_downloaded(self):
        with mock.patch.object(emb, "_fetch", self.fake_fetch()):
            emb._install()
            os.remove(os.path.join(emb.model_dir(), "tokenizer.json"))
            self.fetched.clear()
            emb._install()
        self.assertEqual([n for _, n in self.fetched], ["tokenizer.json"])

    def test_checksum_mismatch_is_rejected_and_cleaned_up(self):
        bad = b"X" * len(self.payloads[ONNX])  # right size, wrong content
        with mock.patch.object(emb, "_fetch", self.fake_fetch({ONNX: bad})):
            with self.assertRaises(emb.EmbeddingsError) as ctx:
                emb._install()
        self.assertIn("checksum", str(ctx.exception))
        self.assertFalse(os.path.exists(os.path.join(emb.model_dir(), ONNX)))
        self.assertFalse(os.path.exists(os.path.join(emb.model_dir(), ONNX + ".part")))

    def test_size_mismatch_is_rejected(self):
        with mock.patch.object(emb, "_fetch", self.fake_fetch({"tokenizer.json": b"short"})):
            with self.assertRaises(emb.EmbeddingsError):
                emb._install()
        self.assertFalse(emb._installed("tokenizer.json"))

    def test_network_error_leaves_no_partial_file(self):
        def broken(url, tmp_path, name, expected_size):
            with open(tmp_path, "wb") as f:
                f.write(b"half")
            raise OSError("connection reset")

        with mock.patch.object(emb, "_fetch", broken):
            with self.assertRaises(OSError):
                emb._install()
        self.assertEqual(os.listdir(emb.model_dir()), [])

    def test_model_id_names_the_quantization(self):
        # vectors from fp32 and q4 differ slightly, so stores must see them as different models
        self.assertEqual(emb.MODEL_ID, "google/embeddinggemma-300m@q4")
        self.assertEqual(emb.MODEL_DIM, 768)
        self.assertEqual(emb.ONNX_FILE, "model_q4.onnx")

    def test_the_old_model_is_removed_once_the_new_one_is_ready(self):
        old = os.path.join(DATA_ROOT, "embeddings", "multilingual-e5-small")
        os.makedirs(old, exist_ok=True)
        with open(os.path.join(old, "model_qint8.onnx"), "wb") as f:
            f.write(b"x")
        engine = emb.Embedder()
        with mock.patch.object(emb, "is_installed", return_value=True), mock.patch.object(engine, "_load"):
            run(engine.ensure_ready())
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.isdir(emb.model_dir()))

    def test_wrong_size_existing_file_counts_as_missing(self):
        with open(os.path.join(emb.model_dir(), ONNX), "wb") as f:
            f.write(b"truncated")
        self.assertFalse(emb._installed(ONNX))


class RetiredModelTests(unittest.TestCase):
    def test_a_failed_cleanup_never_stops_the_model(self):
        engine = emb.Embedder()
        with mock.patch.object(emb, "is_installed", return_value=True), mock.patch.object(engine, "_load"), \
                mock.patch.object(emb, "model_dir", side_effect=OSError("disk gone")):
            self.assertTrue(run(engine.ensure_ready()))
        self.assertTrue(engine.ready)
        self.assertTrue(any("couldn't remove" in msg for _, msg in LOGS))


class OnnxruntimeVersionTests(unittest.TestCase):
    def test_an_old_onnxruntime_gets_a_clear_error(self):
        fake = types.ModuleType("onnxruntime")
        fake.__version__ = "1.17.3"
        engine = emb.Embedder()
        with mock.patch.dict(sys.modules, {"onnxruntime": fake, "tokenizers": types.ModuleType("tokenizers")}):
            with self.assertRaises(emb.EmbeddingsError) as ctx:
                engine._load()
        self.assertIn("1.20 or newer", str(ctx.exception))


class ModelFilesTests(unittest.TestCase):
    def test_the_graphs_weights_file_keeps_its_name(self):
        # model_q4.onnx refers to its weights as model_q4.onnx_data, next to it
        self.assertEqual({os.path.basename(path) for path, _, _ in emb.MODEL_FILES.values()}, set(emb.MODEL_FILES))
        self.assertEqual(sum(size for _, size, _ in emb.MODEL_FILES.values()) >> 20, 207)
        self.assertTrue(all(len(sha) == 64 for _, _, sha in emb.MODEL_FILES.values()))


class FakeEncoding:
    def __init__(self, ids, mask):
        self.ids, self.attention_mask = ids, mask


class FakeTokenizer:
    """token count = word count, padded to the longest text in the batch"""
    def __init__(self):
        self.seen = []

    def encode_batch(self, texts):
        self.seen.append(list(texts))
        lengths = [len(t.split()) for t in texts]
        width = max(lengths)
        return [FakeEncoding(list(range(1, n + 1)) + [0] * (width - n), [1] * n + [0] * (width - n))
                for n in lengths]


class FakeSession:
    """the model pools itself: its "sentence_embedding" for a text of n tokens is
    [n, 1, 0, ...] (not unit length, so normalizing shows up)"""
    def __init__(self):
        self.calls = 0
        self.outputs = []

    def run(self, outputs, feeds):
        import numpy as np
        self.calls += 1
        self.outputs.append(outputs)
        assert set(feeds) == {"input_ids", "attention_mask"}
        pooled = np.zeros((feeds["input_ids"].shape[0], emb.MODEL_DIM), dtype=np.float32)
        pooled[:, 0] = feeds["attention_mask"].sum(axis=1)
        pooled[:, 1] = 1.0
        return [pooled]


class EngineTests(unittest.TestCase):
    def make_ready_engine(self):
        engine = emb.Embedder()
        engine._tokenizer = FakeTokenizer()
        engine._session = FakeSession()
        engine._input_names = ("input_ids", "attention_mask")
        engine.status = "ready"
        return engine

    def test_not_ready_raises(self):
        engine = emb.Embedder()
        with self.assertRaises(emb.EmbeddingsError) as ctx:
            run(engine.embed_queries(["hi"]))
        self.assertIn("not ready", str(ctx.exception))
        engine.status, engine.error = "failed", "boom"
        with self.assertRaises(emb.EmbeddingsError) as ctx:
            run(engine.embed_passages(["hi"]))
        self.assertIn("boom", str(ctx.exception))

    def test_prefixes(self):
        engine = self.make_ready_engine()
        run(engine.embed_queries(["  where is my dog  "]))
        run(engine.embed_passages(["has a dog"]))
        self.assertEqual(engine._tokenizer.seen, [["task: search result | query: where is my dog"],
                                                  ["title: none | text: has a dog"]])

    def test_uses_the_models_pooled_output_and_normalizes(self):
        import numpy as np
        engine = self.make_ready_engine()
        # with the 4-word document prefix: 5 and 7 tokens (the shorter is padded to 7)
        a, b = run(engine.embed_passages(["one", "one two three"]))
        self.assertEqual(engine._session.outputs, [["sentence_embedding"]])
        self.assertEqual(len(a), emb.MODEL_DIM)
        for vec, tokens in ((a, 5), (b, 7)):
            expected = np.zeros(emb.MODEL_DIM)
            expected[0], expected[1] = tokens, 1.0
            expected /= np.linalg.norm(expected)
            np.testing.assert_allclose(vec, expected, atol=1e-6)
            self.assertAlmostEqual(float(np.linalg.norm(vec)), 1.0, places=5)

    def test_batching(self):
        engine = self.make_ready_engine()
        texts = [f"text {i}" for i in range(emb.BATCH_SIZE * 2 + 3)]
        vectors = run(engine.embed_passages(texts))
        self.assertEqual(len(vectors), len(texts))
        self.assertEqual(engine._session.calls, 3)

    def test_empty_and_bad_input(self):
        engine = self.make_ready_engine()
        self.assertEqual(run(engine.embed_queries([])), [])
        with self.assertRaises(TypeError):
            run(engine.embed_queries("a bare string"))

    def test_inference_errors_are_wrapped(self):
        engine = self.make_ready_engine()
        engine._session.run = mock.Mock(side_effect=RuntimeError("onnx exploded"))
        with self.assertRaises(emb.EmbeddingsError):
            run(engine.embed_queries(["x"]))


class EnsureReadyTests(unittest.TestCase):
    def test_installs_once_under_concurrency_then_ready(self):
        engine = emb.Embedder()
        installs, loads = [], []

        with mock.patch.object(emb, "is_installed", side_effect=lambda: bool(installs)), \
                mock.patch.object(emb, "_install", side_effect=lambda: installs.append(1)), \
                mock.patch.object(engine, "_load", side_effect=lambda: loads.append(1)):
            async def go():
                return await asyncio.gather(*(engine.ensure_ready() for _ in range(5)))
            self.assertEqual(run(go()), [True] * 5)

        self.assertEqual((len(installs), len(loads)), (1, 1))
        self.assertTrue(engine.ready)
        self.assertIsNone(engine.error)

    def test_failure_is_reported_then_retry_succeeds(self):
        engine = emb.Embedder()
        attempts = []

        def flaky_install():
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError("no internet")

        with mock.patch.object(emb, "is_installed", return_value=False), \
                mock.patch.object(emb, "_install", side_effect=flaky_install), \
                mock.patch.object(engine, "_load"):
            with self.assertRaises(emb.EmbeddingsError):
                run(engine.ensure_ready())
            self.assertEqual(engine.status, "failed")
            self.assertIn("no internet", engine.error)
            self.assertTrue(run(engine.ensure_ready()))
        self.assertTrue(engine.ready)

    def test_survives_a_new_event_loop(self):
        # an in-process restart runs a fresh asyncio loop; the install lock must not be stale
        engine = emb.Embedder()

        async def hold_lock_forever():
            await engine._install_lock().acquire()  # bound to loop #1, never released

        with mock.patch.object(emb, "is_installed", return_value=True), mock.patch.object(engine, "_load"):
            run(hold_lock_forever())
            # loop #2. a stale lock would hang: the timeout only turns that into a failure
            self.assertTrue(run(asyncio.wait_for(engine.ensure_ready(), timeout=30)))

    def test_skips_download_when_installed(self):
        engine = emb.Embedder()
        with mock.patch.object(emb, "is_installed", return_value=True), \
                mock.patch.object(emb, "_install") as install, mock.patch.object(engine, "_load"):
            run(engine.ensure_ready())
        install.assert_not_called()

    def test_get_returns_singleton(self):
        self.assertIs(emb.get(), emb.get())


def _real_model_dir():
    override = os.environ.get("OL_EMBED_MODEL_DIR")
    if override:
        return override
    return os.path.join(ROOT, "data", "embeddings", "embeddinggemma-300m")


@unittest.skipUnless(
    all(os.path.isfile(os.path.join(_real_model_dir(), f)) for f in emb.MODEL_FILES),
    "real model not downloaded (start the app once, or set OL_EMBED_MODEL_DIR)")
class RealModelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = emb.Embedder()
        # never delete anything next to the real model (that's the app's job)
        with mock.patch.object(emb, "model_dir", _real_model_dir), mock.patch.object(emb, "_remove_retired_models"):
            run(cls.engine.ensure_ready())

    def test_bilingual_recall(self):
        import numpy as np
        memories = [
            "The user has a golden retriever named Rex",
            "El usuario trabaja como enfermera en un hospital",
            "Al usuario le encanta el café colombiano",
        ]
        docs = np.array(run(self.engine.embed_passages(memories)))
        # (query, expected memory, max rank allowed): the right memory first, in
        # either language (e5-small only managed the top 2 across languages)
        queries = [
            ("what is my dog called?", 0, 1),
            ("¿cómo se llama mi perro?", 0, 1),
            ("what do I do for a living?", 1, 1),
            ("¿qué café me gusta?", 2, 1),
        ]
        q = np.array(run(self.engine.embed_queries([text for text, _, _ in queries])))
        self.assertEqual(docs.shape, (3, emb.MODEL_DIM))
        np.testing.assert_allclose(np.linalg.norm(docs, axis=1), 1.0, atol=1e-5)
        for (text, expected, max_rank), vec in zip(queries, q):
            ranking = list(np.argsort(-(docs @ vec)))
            self.assertLess(ranking.index(expected), max_rank, text)

    def test_matches_the_model_cards_ranking(self):
        import numpy as np
        query = run(self.engine.embed_queries(["Which planet is known as the Red Planet?"]))[0]
        docs = run(self.engine.embed_passages([
            "Venus is often called Earth's twin because of its similar size and proximity.",
            "Mars, known for its reddish appearance, is often referred to as the Red Planet.",
            "Jupiter, the largest planet in our solar system, has a prominent red spot.",
            "Saturn, famous for its rings, is sometimes mistaken for the Red Planet.",
        ]))
        scores = np.array(docs) @ np.array(query)
        # fp32 on the model card: 0.301 0.636 0.493 0.489; q4 is within ~0.03
        np.testing.assert_allclose(scores, [0.301, 0.636, 0.493, 0.489], atol=0.05)
        self.assertEqual(int(np.argmax(scores)), 1)

    def test_long_text_is_truncated_not_rejected(self):
        vec = run(self.engine.embed_passages(["palabra " * 5000]))[0]
        self.assertEqual(len(vec), emb.MODEL_DIM)


def tearDownModule():
    shutil.rmtree(DATA_ROOT, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
