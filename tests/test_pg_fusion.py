#!/usr/bin/env python3
"""KI_DOCS_FUSION=sum: one keyword list for the whole question (BM25 summed over its words) instead of
qmd's list per word. Measured 2026-11-24 (bench/pg_fusion_lab.py). Needs KI_DATABASE_URL."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

try:
    import pg
    import pg_docs
    READY = bool(os.environ.get("KI_DATABASE_URL")) and pg.available()
except ImportError:
    READY = False

DOCS = {
    # "deposit" three times: first in the one-word list of the first word, and nothing else of the question
    "deposit-only.md": "# Page one\n\ndeposit deposit deposit, and some more words to make this page longer.",
    "refund-only.md": "# Page two\n\nrefund refund refund, and some more words to make this page longer.",
    "both.md": "# Page three\n\nThe deposit goes back as a refund when everything ends well for both.",
    "other.md": "# Page four\n\nThe server listens on a port.",
}


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class Fusion(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = f"ki_test_fusion_{os.getpid()}"
        cls.db = pg.connect(schema=cls.schema)
        pg.migrate(cls.db)
        cls.tmp = tempfile.TemporaryDirectory()
        for name, text in DOCS.items():
            with open(os.path.join(cls.tmp.name, name), "w", encoding="utf-8") as f:
                f.write(text)
        pg_docs.sync_project(cls.db, [("ki-x", cls.tmp.name, True)], emb=None, log=lambda *_: None)
        cls.db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.db.rollback()
        cls.db.execute(f'DROP SCHEMA IF EXISTS "{cls.schema}" CASCADE')
        cls.db.commit()
        cls.db.close()
        cls.tmp.cleanup()

    SEARCHES = [{"type": "lex", "query": "deposit"}, {"type": "lex", "query": "refund"}]

    def first(self) -> str:
        return pg_docs.search(self.db, self.SEARCHES, ["ki-x"], limit=3)[0]["file"]

    def test_the_qmd_way_lets_the_first_word_win(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_FUSION": "qmd"}):
            self.assertEqual(self.first(), "ki-x/deposit-only.md")

    def test_default_puts_the_document_with_all_the_words_first(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_FUSION": ""}):
            self.assertEqual(self.first(), "ki-x/both.md")

    def test_sum_keeps_the_hit_shape(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_FUSION": "sum"}):
            hit = pg_docs.search(self.db, self.SEARCHES, ["ki-x"], limit=3, explain=True)[0]
        for key in ("file", "title", "score", "snippet", "line", "docid", "explain"):
            self.assertIn(key, hit)

    def test_keywords_count_when_their_best_page_holds_the_question(self):
        words = ["deposit", "refund"]
        hits = pg_docs.fts_sum_search(self.db, words, 20, ["ki-x"])
        self.assertTrue(pg_docs.keywords_count(self.db, words, hits, ["ki-x"]))

    def test_keywords_do_not_count_when_their_best_page_holds_little_of_it(self):
        # a question in another language: one stray word matches, the rest is in no page
        words = ["залог", "возвращается", "после", "аренды", "port"]
        hits = pg_docs.fts_sum_search(self.db, words, 20, ["ki-x"])
        self.assertEqual([h["displayPath"] for h in hits], ["ki-x/other.md"])
        self.assertFalse(pg_docs.keywords_count(self.db, words, hits, ["ki-x"]))

    def test_the_last_search_says_whether_keywords_counted(self):
        pg_docs.search(self.db, self.SEARCHES, ["ki-x"], limit=3)
        self.assertTrue(pg_docs.last_keywords_counted())

    def test_rrf_without_the_first_place_bonus(self):
        a = [{"file": "a"}, {"file": "b"}]
        b = [{"file": "b"}, {"file": "c"}]
        self.assertEqual([r["file"] for r in pg_docs.rrf([a, b], [1.0, 1.0], bonus=False)], ["b", "a", "c"])


if __name__ == "__main__":
    unittest.main()
