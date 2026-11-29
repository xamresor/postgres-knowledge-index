"""KI_VECTOR_KEY: the secret rotation of the doc-search vectors (bin/vector_key.py, bin/pg_docs.py).

Needs the Postgres of .env.pg (skipped without). Fake embeddings, a small corpus, one schema per case.
"""
from __future__ import annotations

import hashlib
import math
import random
import os
import shutil
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import vector_key
from test_pg_docs import FTS5, QUESTIONS, FakeEmbedder, write_corpus

try:
    import pg
    import pg_docs
    READY = bool(os.environ.get("KI_DATABASE_URL")) and pg.available()
except ImportError:
    READY = False

KEY_A, KEY_B = "test-key-alpha", "test-key-beta"
DIMS = vector_key.DIMS


class Embedder(FakeEmbedder):
    """The bag of words plus a small noise that depends on the whole text: no two documents tie, so the
    order of the hits is fixed by the vectors and not by float noise."""

    def vector(self, text: str) -> list[float]:
        v = super().vector(text)
        rng = random.Random(hashlib.md5(text.encode()).digest())
        v = [x + 0.05 * rng.gauss(0, 1) / math.sqrt(self.dims) for x in v]
        n = math.sqrt(sum(x * x for x in v))
        return [x / n for x in v]


class Matrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.mkdtemp()
        cls.env = mock.patch.dict(os.environ, {"KI_HOME": cls.home})
        cls.env.start()
        vector_key._CACHE.clear()
        cls.q = vector_key.matrix(KEY_A)

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        vector_key._CACHE.clear()
        shutil.rmtree(cls.home, ignore_errors=True)

    def test_orthogonal(self):
        q = self.q
        self.assertEqual((len(q), len(q[0])), (DIMS, DIMS))
        for i in range(0, DIMS, 53):                  # Q Q^T = I on a sample of row pairs
            for j in range(0, DIMS, 59):
                d = sum(a * b for a, b in zip(q[i], q[j]))
                self.assertAlmostEqual(d, 1.0 if i == j else 0.0, delta=1e-9)

    def test_deterministic_and_keyed(self):
        small = vector_key.build_matrix(KEY_A, 12)
        self.assertEqual(small, vector_key.build_matrix(KEY_A, 12))
        self.assertNotEqual(small, vector_key.build_matrix(KEY_B, 12))

    def test_rotation_keeps_lengths_and_angles(self):
        a, b = Embedder().vector("webhook retries"), Embedder().vector("private items after login")
        ra, rb = vector_key.rotate(a, KEY_A), vector_key.rotate(b, KEY_A)
        dot = lambda x, y: sum(p * r for p, r in zip(x, y))
        self.assertAlmostEqual(dot(ra, ra), 1.0, places=9)
        self.assertAlmostEqual(dot(ra, rb), dot(a, b), places=9)
        self.assertNotEqual(ra, a)

    def test_cache_file_is_private(self):
        path = vector_key._cache_path(vector_key.fingerprint(KEY_A))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        vector_key._CACHE.clear()
        self.assertEqual(vector_key.matrix(KEY_A), self.q)      # read back from the file

    def test_no_key_is_a_no_op(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("KI_VECTOR_KEY", None)
            v = [0.5] * DIMS
            self.assertIs(vector_key.rotate(v), v)
            self.assertEqual(vector_key.fingerprint(), "")

    def test_fingerprint(self):
        self.assertEqual(len(vector_key.fingerprint(KEY_A)), 16)
        self.assertNotEqual(vector_key.fingerprint(KEY_A), vector_key.fingerprint(KEY_B))


@unittest.skipUnless(READY and FTS5, "no database")
class Search(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.mkdtemp()
        cls.env = mock.patch.dict(os.environ, {"KI_HOME": cls.home, "KI_DOCS_FUSION": "sum"})
        cls.env.start()
        os.environ.pop("KI_VECTOR_KEY", None)
        vector_key._CACHE.clear()
        cls.tmp = tempfile.mkdtemp()
        roots = write_corpus(os.path.join(cls.tmp, "docs"))
        cls.stage = os.path.join(cls.tmp, "stage")
        for name, root in roots.items():
            shutil.copytree(root, os.path.join(cls.stage, name))
        cls.dbs: dict[str, object] = {}
        cls.emb = Embedder()
        for tag, key in (("plain", ""), ("keyed", KEY_A)):
            schema = f"ki_test_vk_{tag}_{os.getpid()}"
            db = pg.connect(schema=schema)
            pg.migrate(db)
            cls.dbs[tag] = db
            cls.build(db, key)

    @classmethod
    def build(cls, db, key):
        with mock.patch.dict(os.environ, {"KI_VECTOR_KEY": key} if key else {}):
            if not key:
                os.environ.pop("KI_VECTOR_KEY", None)
            pg_docs.sync_stage(db, cls.stage, None, cls.emb, log=lambda *_: None)

    @classmethod
    def tearDownClass(cls):
        for tag, db in cls.dbs.items():
            db.rollback()
            db.execute(f'DROP SCHEMA IF EXISTS "ki_test_vk_{tag}_{os.getpid()}" CASCADE')
            db.commit()
            db.close()
        cls.env.stop()
        vector_key._CACHE.clear()
        shutil.rmtree(cls.tmp, ignore_errors=True)
        shutil.rmtree(cls.home, ignore_errors=True)

    def run_search(self, tag, key, q, kind="vec"):
        searches = [{"type": kind, "query": q}]
        if kind == "vec":
            searches.append({"type": "lex", "query": q})
        with mock.patch.dict(os.environ, {"KI_VECTOR_KEY": key} if key else {}):
            if not key:
                os.environ.pop("KI_VECTOR_KEY", None)
            return pg_docs.search(self.dbs[tag], searches, [], 50, embedder=self.emb)

    def test_same_results_with_and_without_key(self):
        seen = 0
        for q in QUESTIONS:
            a, b = self.run_search("plain", "", q), self.run_search("keyed", KEY_A, q)
            with self.subTest(q=q):
                self.assertEqual([h["file"] for h in a], [h["file"] for h in b])
                for x, y in zip(a, b):
                    self.assertAlmostEqual(x["score"], y["score"], delta=1e-6)
            seen += len(a)
        self.assertGreater(seen, 0)

    def test_raw_vector_distances_equal(self):
        v = self.emb.vector("private items after login")
        with mock.patch.dict(os.environ, {"KI_VECTOR_KEY": KEY_A}):
            rv = vector_key.rotate(v)
        plain = pg_docs.vec_search(self.dbs["plain"], v, self.emb.model, 50, ["ki-alpha"])
        keyed = pg_docs.vec_search(self.dbs["keyed"], rv, self.emb.model, 50, ["ki-alpha"])
        self.assertEqual([h["file"] for h in plain], [h["file"] for h in keyed])
        for x, y in zip(plain, keyed):
            self.assertAlmostEqual(x["score"], y["score"], delta=1e-6)

    def stored(self, tag):
        rows = self.dbs[tag].execute("SELECT hash, seq, embedding::text FROM doc_chunks ORDER BY hash, seq").fetchall()
        self.dbs[tag].rollback()
        return rows

    def test_stored_vectors_differ_when_keyed(self):
        a, b = self.stored("plain"), self.stored("keyed")
        self.assertEqual([r[:2] for r in a], [r[:2] for r in b])
        self.assertTrue(a)
        self.assertTrue(all(x[2] != y[2] for x, y in zip(a, b)))
        self.assertEqual(pg_docs.stored_key_fp(self.dbs["keyed"]), vector_key.fingerprint(KEY_A))
        self.assertEqual(pg_docs.stored_key_fp(self.dbs["plain"]), "")

    def test_wrong_key_or_missing_key_is_refused(self):
        for key in (KEY_B, ""):
            with self.subTest(key=key), self.assertRaisesRegex(vector_key.VectorKeyError, "another KI_VECTOR_KEY.*ki build"):
                self.run_search("keyed", key, "webhook retries")
        with self.assertRaisesRegex(vector_key.VectorKeyError, "ki build"):
            self.run_search("plain", KEY_A, "webhook retries")

    def test_keyword_search_needs_no_key(self):
        self.assertTrue(self.run_search("keyed", "", "webhook retries", kind="lex"))

    def test_a_build_with_a_new_key_rotates_everything(self):
        schema = f"ki_test_vk_rekey_{os.getpid()}"
        db = pg.connect(schema=schema)
        try:
            pg.migrate(db)
            self.build(db, KEY_A)
            first = db.execute("SELECT embedding::text FROM doc_chunks ORDER BY hash, seq").fetchall()
            n = len(first)
            self.build(db, KEY_B)
            second = db.execute("SELECT embedding::text FROM doc_chunks ORDER BY hash, seq").fetchall()
            self.assertEqual(len(second), n)
            self.assertNotEqual(first, second)
            self.assertEqual(pg_docs.stored_key_fp(db), vector_key.fingerprint(KEY_B))
            with mock.patch.dict(os.environ, {"KI_VECTOR_KEY": KEY_B}):
                hits = pg_docs.search(db, [{"type": "vec", "query": "webhook retries"}], [], 3, embedder=self.emb)
            self.assertTrue(hits)
            self.build(db, "")           # and back to no key
            self.assertEqual(pg_docs.stored_key_fp(db), "")
            self.assertEqual(db.execute("SELECT embedding::text FROM doc_chunks ORDER BY hash, seq").fetchall(),
                             [(r[2],) for r in self.stored("plain")])
        finally:
            db.rollback()
            db.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            db.commit()
            db.close()


if __name__ == "__main__":
    unittest.main()
