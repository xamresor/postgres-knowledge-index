#!/usr/bin/env python3
"""Keyword search over docs: a plain question in `lex` mode is split into its words, and numbers written
with dots or dashes (`2021-43-01`, `4.1`) are found as one term.

Why: a retrieval check on 22 Latvian legal questions (45 long documents) found the right document in
the top 5 for 7 questions with `mode: lex`, against 20 for SQLite FTS5 with an OR query. The causes,
counted on the misses: every word of the question had to be in the document (a question word, another
word form or a glued number missing from it threw the document out), and a case number such as
`2021-43-01` was split into `2021`, `43`, `01`, three words found in half of the documents. Splitting
the question as `auto` mode does: 17 of 22. Number terms on top: 19 of 22.

The Postgres classes need KI_DATABASE_URL; the rest runs without a database.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import ki_core
import pg_lex
import query_build

try:
    import pg
    import pg_docs
    READY = bool(os.environ.get("KI_DATABASE_URL")) and pg.available()
except ImportError:
    READY = False


class JoinedNumbers(unittest.TestCase):
    def test_numbers_with_dots_dashes_and_slashes_join(self):
        self.assertEqual(pg_lex.joined_numbers("lieta Nr. 2021-43-01."), [("20214301", 2)])
        # positions are those of the first part, in the token stream of the same text
        self.assertEqual(pg_lex.joined_numbers("4.1 pants un 20.4 punkts"), [("41", 0), ("204", 4)])
        self.assertEqual(pg_lex.joined_numbers("no 03/11/2022"), [("03112022", 1)])

    def test_plain_numbers_and_words_with_digits_do_not(self):
        self.assertEqual(pg_lex.joined_numbers("8. panta 2022. gada"), [])
        self.assertEqual(pg_lex.joined_numbers("v2.1 and x4-5 and 4.1a"), [])
        self.assertEqual(pg_lex.joined_numbers("1 - 2 and 3 . 4"), [])

    def test_the_query_side_names_the_same_term(self):
        doc = query_build.build("Kurā datumā pasludināja spriedumu lietā Nr. 2021-43-01?", want_vector=False,
                                number_terms=True)
        self.assertIn("lex: 20214301", doc.split("\n"))
        self.assertIn("lex: 2021-43-01", doc.split("\n"), "the number as written stays: qmd finds it as a phrase")
        self.assertNotIn("lex: 20214301", query_build.build("lietā Nr. 2021-43-01?", want_vector=False).split("\n"))
        self.assertIn("lex: 41", query_build.build("par 4.1 pantu", number_terms=True).split("\n"))


class LexSplit(unittest.TestCase):
    Q = "Ar cik ilgu uzteikuma termiņu darbinieks var uzteikt darba līgumu?"

    def test_a_plain_question_is_split_into_its_words(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_LEX_SPLIT": ""}):
            searches, _ = ki_core._searches({"mode": "lex"}, self.Q)
        self.assertTrue(all(s["type"] == "lex" for s in searches))
        self.assertIn({"type": "lex", "query": "uzteikuma"}, searches)
        self.assertGreater(len(searches), 3)

    def test_off_keeps_the_question_as_one_query(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_LEX_SPLIT": "off"}):
            self.assertEqual(ki_core._searches({"mode": "lex"}, self.Q)[0], [{"type": "lex", "query": self.Q}])

    def test_query_syntax_is_the_callers_and_stays(self):
        for q in ("darba -līgums", "lex: darba\nlex: līgums", "darba"):
            with self.subTest(q=q):
                self.assertEqual(ki_core._searches({"mode": "lex"}, q)[0], [{"type": "lex", "query": q}])

    def test_a_quoted_title_is_a_phrase_next_to_the_words(self):
        """Questions quote the titles of laws: the quotes stay a phrase, the question is still split."""
        q = 'Kuras tiesas vērsās par likuma "Par iedzīvotāju ienākuma nodokli" 8. pantu?'
        searches, _ = ki_core._searches({"mode": "lex"}, q)
        self.assertIn({"type": "lex", "query": '"Par iedzīvotāju ienākuma nodokli"'}, searches)
        self.assertIn({"type": "lex", "query": "tiesas"}, searches)

    def test_bm25_server_mode_splits_too(self):
        """KI_DOCS_MODE=bm25 (no model on the server) sends every question as `lex`: it was one AND query."""
        with mock.patch.object(ki_core, "DOCS_MODE", "bm25"):
            searches, _ = ki_core._searches({}, self.Q)
        self.assertIn({"type": "lex", "query": "uzteikuma"}, searches)

    def test_the_qmd_cli_gets_a_keyword_document_without_a_model(self):
        with mock.patch.object(ki_core, "DOCS_MODE", "light"):
            cmd = ki_core._qmd_cmd({"mode": "lex"}, self.Q)
        self.assertEqual(cmd[1], "query")
        self.assertIn("lex: uzteikuma", cmd[2])
        self.assertNotIn("vec:", cmd[2])
        self.assertIn("--no-rerank", cmd)
        with mock.patch.dict(os.environ, {"KI_DOCS_LEX_SPLIT": "off"}):
            self.assertEqual(ki_core._qmd_cmd({"mode": "lex"}, self.Q)[1:3], ["search", self.Q])


DOCS = {
    # the case number once, as written in a ruling
    "ruling.md": "# Spriedums\n\nRīgā 2022. gada 3. novembrī, lieta Nr. 2021-43-01. Tiesa nosprieda.",
    # the same three numbers, apart: 2021. gads, 43. pants, 01 punkts
    "law.md": "# Likums\n\n2021. gada grozījumi; 43. pants; 01 punkts. Tiesa un lieta un spriedums.",
    "other.md": "# Cits\n\nDarba līgums un uzteikuma termiņš darbiniekam.",
}


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class NumberTermsInPostgres(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = f"ki_test_pg_lexwords_{os.getpid()}"
        cls.db = pg.connect(schema=cls.schema)
        pg.migrate(cls.db)
        cls.tmp = tempfile.TemporaryDirectory()
        for name, text in DOCS.items():
            with open(os.path.join(cls.tmp.name, name), "w", encoding="utf-8") as f:
                f.write(text)
        cls.env = mock.patch.dict(os.environ, {"KI_PG_SCHEMA": cls.schema, "KI_ADDONS": "none"})
        cls.env.start()

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.db.rollback()
        cls.db.execute(f'DROP SCHEMA IF EXISTS "{cls.schema}" CASCADE')
        cls.db.commit()
        cls.db.close()
        cls.tmp.cleanup()

    def sync(self, numbers: str) -> list[str]:
        logged: list[str] = []
        with mock.patch.dict(os.environ, {"KI_DOCS_NUMBER_TERMS": numbers}):
            pg_docs.sync_project(self.db, [("ki-x", self.tmp.name, True)], emb=None, log=logged.append)
        return logged

    def search(self, q: str) -> list[str]:
        with mock.patch.dict(os.environ, {"KI_DOCS_NUMBER_TERMS": "on"}):
            searches, _ = ki_core._searches({"mode": "lex"}, q)
        return [h["file"] for h in pg_docs.search(self.db, searches, ["ki-x"], 5)]

    def terms(self) -> set[str]:
        out = {r[0] for r in self.db.execute("SELECT term FROM doc_postings")}
        self.db.rollback()
        return out

    def test_on_off_and_the_rebuild_notices(self):
        self.sync("on")
        self.assertIn("20214301", self.terms())
        self.assertEqual(self.search("Kurā datumā pasludināja spriedumu lietā Nr. 2021-43-01?")[0], "ki-x/ruling.md")
        # the term is an index entry, not text: no positions without the add-on docs-text
        self.assertEqual(self.db.execute("SELECT count(*) FROM doc_postings WHERE cardinality(pos) > 0").fetchone()[0], 0)
        self.db.rollback()

        logged = self.sync("off")         # files unchanged, the rule changed: the build writes the terms again
        self.assertNotIn("20214301", self.terms())
        self.assertTrue(any("KI_DOCS_NUMBER_TERMS" in line for line in logged), logged)
        self.assertEqual(self.sync("off"), [], "a second build with the same rule rewrites nothing")

        logged = self.sync("on")
        self.assertIn("20214301", self.terms())
        self.assertTrue(any("KI_DOCS_NUMBER_TERMS" in line for line in logged), logged)

    def test_a_missing_word_no_longer_drops_the_document(self):
        self.sync("on")
        # "atlaišana" is in no document: the old AND query found nothing, the split one finds the page by
        # its other words
        with mock.patch.dict(os.environ, {"KI_DOCS_LEX_SPLIT": "off"}):
            self.assertEqual(self.search("Kāds uzteikuma termiņš atlaišana darba līgumā"), [])
        self.assertEqual(self.search("Kāds uzteikuma termiņš atlaišana darba līgumā")[0], "ki-x/other.md")


if __name__ == "__main__":
    unittest.main()
