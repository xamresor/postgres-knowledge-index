#!/usr/bin/env python3
""""Not found" when a question names a thing no document mentions, without its weak spots.

The rule: a question word that no document of the caller holds makes the answer weak. Three things must
not trigger it: a misspelt word (`postgress`), another form of a word the docs hold (`залога` for
`залог`), and a number. Needs KI_DATABASE_URL: the vocabulary lives in Postgres."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import docs_grade

try:
    import pg
    import pg_docs
    READY = bool(os.environ.get("KI_DATABASE_URL")) and pg.available()
except ImportError:
    READY = False

OPEN = {"server.md": "# Server\n\nThe server keeps its state in postgres. It listens on port 8790. "
                     "The doc-search worker reads the configuration at start.\n",
        "rent.md": "# Аренда\n\nЗалог возвращается после того, как аренда закончена и вещь принята.\n"}
HIDDEN = {"infra.md": "# Infra\n\nThe terraform state of the server lives in a bucket.\n"}
HIT = "qmd://ki-open/server.md:1 #abc123\nTitle: Server\nScore:  100%\n\ntext\n"
RENT = "qmd://ki-open/rent.md:1 #abc124\nTitle: Аренда\nScore:  100%\n\ntext\n"


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class Unknown(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = f"ki_test_refuse_{os.getpid()}"
        cls.db = pg.connect(schema=cls.schema)
        pg.migrate(cls.db)
        cls.tmp = tempfile.TemporaryDirectory()
        for folder, docs in (("open", OPEN), ("hidden", HIDDEN)):
            os.mkdir(os.path.join(cls.tmp.name, folder))
            for name, text in docs.items():
                with open(os.path.join(cls.tmp.name, folder, name), "w", encoding="utf-8") as f:
                    f.write(text)
            pg_docs.sync_project(cls.db, [(f"ki-{folder}", os.path.join(cls.tmp.name, folder), True)],
                                 emb=None, log=lambda *_: None)
        cls.db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.db.rollback()
        cls.db.execute(f'DROP SCHEMA IF EXISTS "{cls.schema}" CASCADE')
        cls.db.commit()
        cls.db.close()
        cls.tmp.cleanup()

    def grade(self, q: str, out: str = HIT, collections=("ki-open",), words_only: bool = False):
        index = pg_docs.PgIndex(self.db, list(collections) if collections else None)
        try:
            return docs_grade.grade(q, out, index, words_only=words_only)
        finally:
            self.db.rollback()

    def test_a_word_no_document_holds_makes_the_answer_weak(self):
        g = self.grade("where does the server keep its kubernetes configuration state")
        self.assertEqual(g.unknown, ["kubernetes"])
        self.assertTrue(g.weak)
        self.assertIn("kubernetes", g.label())

    def test_a_misspelt_word_is_not_unknown(self):
        g = self.grade("where does the server keep its postgress configuration state")
        self.assertEqual(g.unknown, [])
        self.assertFalse(g.weak)

    def test_another_form_of_a_known_word_is_not_unknown(self):
        g = self.grade("когда возвращают сумму залога после аренды вещи", RENT)
        self.assertNotIn("залога", g.unknown)
        self.assertNotIn("аренды", g.unknown)

    def test_a_longer_name_that_starts_with_a_known_word_is_unknown(self):
        # `postgresql` is `postgres` and two letters; `serverless` is not a form of `server`
        self.assertEqual(self.grade("where does the serverless worker keep its configuration state").unknown,
                         ["serverless"])
        self.assertEqual(self.grade("where does the server keep its postgresql configuration state").unknown, [])

    def test_a_number_is_not_unknown(self):
        g = self.grade("does the server listen on port 9999 or 2027.11 at start")
        self.assertEqual(g.unknown, [])

    def test_a_joined_name_is_unknown_only_when_a_part_is(self):
        self.assertEqual(self.grade("where does the search-doc worker read its configuration").unknown, [])
        self.assertEqual(self.grade("where does the doc-kubernetes worker read its configuration").unknown,
                         ["doc-kubernetes"])

    def test_a_word_of_a_hidden_project_is_unknown_to_a_limited_caller(self):
        q = "where does the server keep its terraform configuration state"
        self.assertEqual(self.grade(q).unknown, ["terraform"])
        self.assertEqual(self.grade(q, collections=("ki-open", "ki-hidden")).unknown, [])

    def test_words_only_judges_the_words_written_like_the_document(self):
        # the vectors answered alone: no coverage, but a word of the document's own script that the
        # documents never mention still turns the answer away; words of another script say nothing
        ru = self.grade("где сервер хранит состояние своей конфигурации после запуска", HIT, words_only=True)
        self.assertEqual(ru.unknown, [])
        self.assertFalse(ru.weak)
        mixed = self.grade("где сервер хранит состояние kubernetes после запуска воркера", HIT, words_only=True)
        self.assertEqual(mixed.unknown, ["kubernetes"])
        self.assertTrue(mixed.weak)
        # every word is known, the first hit holds none of them: a low coverage alone does not refuse here
        self.assertTrue(self.grade("the worker reads the configuration of the port at start", RENT).weak)
        low = self.grade("the worker reads the configuration of the port at start", RENT, words_only=True)
        self.assertFalse(low.weak)

    def test_the_rule_can_be_switched_off(self):
        with mock.patch.dict(os.environ, {"KI_REFUSE_UNKNOWN": "0"}):
            g = self.grade("where does the server keep its kubernetes configuration state")
        self.assertEqual(g.unknown, [])

    def test_the_vocabulary_follows_the_documents(self):
        path = os.path.join(self.tmp.name, "open", "new.md")
        q = "where does the server keep its kubernetes configuration state"
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("# K\n\nWe run kubernetes now.\n")
            pg_docs.sync_project(self.db, [("ki-open", os.path.join(self.tmp.name, "open"), True)],
                                 emb=None, log=lambda *_: None)
            self.db.commit()
            self.assertEqual(self.grade(q).unknown, [])
        finally:
            os.unlink(path)
            pg_docs.sync_project(self.db, [("ki-open", os.path.join(self.tmp.name, "open"), True)],
                                 emb=None, log=lambda *_: None)
            self.db.commit()
        self.assertEqual(self.grade(q).unknown, ["kubernetes"])


class FileIndex(unittest.TestCase):
    def test_an_index_without_a_vocabulary_never_says_unknown(self):
        class Plain:
            def size(self): return 3
            def df(self, match): return 0
            def doc_id(self, c, p): return 1
            def holds(self, doc, match): return False
        g = docs_grade.grade("where does the server keep its kubernetes state", HIT, Plain())
        self.assertEqual(g.unknown, [])


if __name__ == "__main__":
    unittest.main()
