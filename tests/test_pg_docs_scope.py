"""Docs search in Postgres: a small project beside a large one, and an embedding server that is slow or dead.

  * the ranking counts only the documents of the searched collections, for keywords and for vectors;
  * the vector of a question is made once per call, before the job slot, the connection and the time budget;
  * a failure is told in short: no internal address in the answer;
  * a document id means the copy the caller may read.
"""
from __future__ import annotations

import contextlib
import io
import os
import random
import tempfile
import threading
import time
import unittest
from unittest import mock

from _pgtest import PgCase
from test_pg_docs import FakeEmbedder

import access
import embed_client
import ki_core
import pg_docs

SHARED = "# Shared page\n\nThe same text in two projects.\n"


class Slow(FakeEmbedder):
    seconds = 0.0

    def embed_queries(self, texts):
        time.sleep(self.seconds)
        return super().embed_queries(texts)


class Scope(PgCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        docs = {"large": {f"n{i}.md": f"# Lighthouse {i}\n\nlighthouse lighthouse lighthouse {i}\n" for i in range(260)},
                "small": {"only.md": "# Harbour\n\n" + "boats and piers and ropes " * 30 + "one lighthouse\n"}}
        docs["large"]["shared.md"] = docs["small"]["shared.md"] = SHARED
        for project, files in docs.items():
            os.makedirs(os.path.join(tmp.name, project))
            for name, text in files.items():
                with open(os.path.join(tmp.name, project, name), "w", encoding="utf-8") as f:
                    f.write(text)
        cls.embedder = Slow()
        pg_docs.sync_stage(cls.db, tmp.name, None, cls.embedder, log=lambda *_: None)

    def setUp(self):
        self.emb = Slow()
        for p in (mock.patch.object(ki_core, "PROJECTS", {"large": [], "small": []}),
                  mock.patch.object(ki_core, "DOC_PROJECTS", {"large", "small"}),
                  mock.patch.object(ki_core, "HOME_PROJECTS", []), mock.patch.object(ki_core, "ALIASES", {}),
                  mock.patch.object(pg_docs, "embedder", lambda: self.emb),
                  mock.patch.dict(embed_client._BREAKERS, clear=True)):
            p.start()
            self.addCleanup(p.stop)

    def files(self, searches, fusion, collections=("ki-small",)):
        with mock.patch.dict(os.environ, {"KI_DOCS_FUSION": fusion}):
            return [h["file"] for h in pg_docs.search(self.db, searches, list(collections), 5, embedder=self.embedder)]

    def test_a_match_that_is_far_down_over_all_projects_is_found_in_its_own(self):
        ranked = [r[0] for r in pg_docs.bm25(self.db, '"lighthouse"')]
        mine = self.db.execute("SELECT id FROM doc_documents WHERE collection = 'ki-small' AND path = 'only.md'").fetchone()[0]
        self.db.rollback()
        self.assertGreaterEqual(ranked.index(mine), 250)
        for fusion in ("sum", "qmd"):
            with self.subTest(fusion):
                self.assertEqual(self.files([{"type": "lex", "query": "lighthouse"}], fusion), ["ki-small/only.md"])
        self.assertIn("ki-small/only.md", self.files([{"type": "vec", "query": "lighthouse"}], "sum"))

    def test_the_scores_are_those_of_the_whole_index(self):
        every = dict(pg_docs.bm25(self.db, '"lighthouse"'))
        for doc, score in pg_docs.bm25(self.db, '"lighthouse"', 5, ["ki-small"]):
            self.assertEqual(score, every[doc])
        self.db.rollback()

    def test_a_slow_embedder_does_not_use_up_the_time_of_the_search(self):
        self.emb.seconds = 0.6
        with mock.patch.dict(os.environ, {"KI_DOCS_TIMEOUT": "0.5"}):
            out = ki_core.search_docs({"q": "lighthouse harbour", "refuse": False})
            self.assertIn("qmd://ki-", out)
            self.assertNotIn("too broad", out)
            hits = pg_docs.search(self.db, [{"type": "vec", "query": "harbour"}], [], 5, embedder=self.emb)
        self.assertTrue(hits)

    def test_the_question_is_embedded_once_without_a_job_slot_or_a_connection(self):
        import pg_backend
        held = []
        real = pg_backend.conn
        opened = [0]

        @contextlib.contextmanager
        def counted():
            opened[0] += 1
            try:
                with real() as db:
                    yield db
            finally:
                opened[0] -= 1

        slots = threading.BoundedSemaphore(1)

        def embed(texts):
            free = slots.acquire(blocking=False)
            if free:
                slots.release()
            held.append((free, opened[0]))
            return FakeEmbedder.embed_queries(self.emb, texts)
        with mock.patch.object(ki_core, "DOCS_JOBS", slots), mock.patch.object(pg_docs, "conn", counted), \
                mock.patch.object(self.emb, "embed_queries", embed), \
                mock.patch.object(access, "contracts_open", return_value=True):
            out = ki_core.search_docs({"q": "lighthouse harbour", "refuse": False}, {"small"})   # two groups of collections
        self.assertIn("qmd://ki-small/only.md", out)
        self.assertEqual(held, [(True, 0)])

    def test_a_dead_embedder_costs_one_wait_and_the_answer_names_no_address(self):
        asked = []

        def dead(req, timeout):
            asked.append(req.full_url)
            raise TimeoutError("timed out")
        self.emb = embed_client.Embedder("http://embed.internal:9/v1", FakeEmbedder.model, timeout=2)
        log = io.StringIO()
        with mock.patch("urllib.request.urlopen", dead), contextlib.redirect_stderr(log), \
                mock.patch.object(access, "contracts_open", return_value=True):
            for allowed in ({"small"}, None):
                out = ki_core.search_docs({"q": "lighthouse harbour", "refuse": False}, allowed)
                self.assertIn("keyword (BM25) results below]", out)
                self.assertIn("qmd://ki-small/only.md", out)
                self.assertNotIn("embed.internal", out)
            out = ki_core.search_docs({"q": "lighthouse", "mode": "vec", "refuse": False}, {"small"})
        self.assertIn("(docs search failed: ", out)
        self.assertNotIn("embed.internal", out)
        self.assertEqual(len([u for u in asked if u.endswith("/embeddings")]), 1)
        self.assertIn("embed.internal", log.getvalue())

    def test_an_hnsw_index_does_not_hide_a_small_project(self):
        """The index gives the nearest chunks of all projects first (hnsw.ef_search = 40) and the project filter
        comes after it: with an iterative scan it goes on until the project has its hits."""
        rnd = random.Random(1)

        def vector(first):                                # all different: equal ones make islands in the index
            return str([first] + [rnd.gauss(0, 0.03) for _ in range(767)])
        near = [1.0] + [0.0] * 767
        with self.db.transaction(force_rollback=True):
            hashes = dict(self.db.execute("SELECT path, hash FROM doc_documents WHERE collection = 'ki-small'").fetchall())
            self.db.execute("DELETE FROM doc_chunks")
            rows = self.db.execute("SELECT DISTINCT hash FROM doc_documents WHERE hash <> %s", (hashes["shared.md"],)).fetchall()
            with self.db.cursor() as cur:
                cur.executemany("INSERT INTO doc_chunks VALUES (%s, 0, 0, 'm', %s::vector)",
                                [(h, vector(0.1 if h == hashes["only.md"] else 1.0)) for h, in rows])
            self.db.execute("CREATE INDEX t_hnsw ON doc_chunks USING hnsw (embedding vector_cosine_ops)")
            for off in ("seqscan", "sort", "hashjoin", "mergejoin", "bitmapscan"):    # make the planner take the index
                self.db.execute(f"SET LOCAL enable_{off} = off")
            hits = pg_docs.vec_search(self.db, near, "m", 5, ["ki-small"])
            self.assertEqual([h["displayPath"] for h in hits], ["ki-small/only.md"])
            self.assertEqual(self.db.execute("SELECT current_setting('hnsw.iterative_scan')").fetchone()[0], "relaxed_order")

    def test_without_the_index_nothing_is_set(self):
        pg_docs.vec_search(self.db, [1.0] + [0.0] * 767, "m", 5, ["ki-small"])
        self.assertIn(self.db.execute("SELECT current_setting('hnsw.iterative_scan', true)").fetchone()[0], (None, "", "off"))
        self.db.rollback()

    def test_a_database_error_is_told_in_short(self):
        def broken():
            raise RuntimeError('connection to server at "db.internal", port 5432 failed')
        log = io.StringIO()
        with mock.patch.object(pg_docs, "conn", broken), contextlib.redirect_stderr(log):
            for out in (ki_core.search_docs({"q": "lighthouse", "mode": "lex", "refuse": False}),
                        ki_core.docs_get("qmd://ki-small/only.md")):
                self.assertTrue(out.split("\n")[-1].startswith("("), out)
                self.assertNotIn("db.internal", out)
        self.assertEqual(log.getvalue().count("db.internal"), 2)

    def test_a_document_id_is_the_copy_the_caller_may_read(self):
        ids = dict(self.db.execute("SELECT collection, id FROM doc_documents WHERE path = 'shared.md'").fetchall())
        self.db.rollback()
        self.assertLess(ids["ki-large"], ids["ki-small"])
        docid = "#" + pg_docs.docid(pg_docs.hashlib.sha256(SHARED.encode()).hexdigest())
        self.assertIn("qmd://ki-small/shared.md", ki_core.docs_get(docid, {"small"}))
        self.assertIn("qmd://ki-large/shared.md", ki_core.docs_get(docid, {"large"}))
        self.assertIn("qmd://ki-large/shared.md", ki_core.docs_get(docid))
        with mock.patch.object(ki_core, "PROJECTS", {"large": [], "small": [], "other": []}):
            self.assertEqual(ki_core.docs_get(docid, {"other"}), "(document not found in your projects)")


if __name__ == "__main__":
    unittest.main()
