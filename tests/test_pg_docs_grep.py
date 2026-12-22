#!/usr/bin/env python3
"""docs_grep in Postgres mode: the same behaviour as tests/test_docs_grep.py, with the documents listed from
the docs tables. With the add-on `docs-text` the stored text is searched in SQL; without it the files on this
server are read. Needs KI_DATABASE_URL (a schema of its own per class)."""
from __future__ import annotations

import os
import shutil
import time
import unittest
from unittest import mock

import _pgtest
import test_docs_brief
from _kitest import SearchEngine
from test_docs_grep import _Base, _Behaviour

import docs_grep
import ki_core

try:
    import pg
    import pg_docs
except ImportError:      # no psycopg
    pass

PG_READY = _pgtest.READY


@unittest.skipUnless(PG_READY, "no KI_DATABASE_URL or no psycopg")
class _PgBase(_Base):
    pg_mode = True
    text_on = True

    @classmethod
    def setUpClass(cls):
        import pg_backend
        cls.schema = f"ki_test_docsgrep_{cls.__name__.lower()}_{os.getpid()}"
        cls._env = mock.patch.dict(os.environ, {"KI_PG_SCHEMA": cls.schema, "KI_EMBED_URL": "",
                                                "KI_ADDONS": "docs-text" if cls.text_on else "none"})
        cls._env.start()
        pg_backend.reset()
        cls.db = pg.connect(schema=cls.schema)
        pg.migrate(cls.db)

    @classmethod
    def tearDownClass(cls):
        import pg_backend
        pg_backend.reset()
        cls.db.rollback()
        cls.db.execute(f'DROP SCHEMA IF EXISTS "{cls.schema}" CASCADE')
        cls.db.commit()
        cls.db.close()
        cls._env.stop()

    def setUp(self):
        super().setUp()
        self.resync()

    def resync(self):
        ki_core._HANDLES.clear()
        stage = os.path.join(self.tmp, "stage")
        shutil.rmtree(stage, ignore_errors=True)
        for name, root in self.roots.items():
            shutil.copytree(root, os.path.join(stage, name), ignore=shutil.ignore_patterns("*.png", "*.pdf"))
        pg_docs.sync_stage(self.db, stage, None, None, log=lambda *a: None)


class PgStoredText(_PgBase, _Behaviour):
    """The add-on `docs-text` on: the stored text is searched in SQL, the files are not read."""

    def test_the_files_are_not_read(self):
        shutil.rmtree(os.path.join(self.tmp, "docs"))
        out = self.grep(pattern="escrow", ignore_case=True, project="legal")
        self.assertIn("2 documents match, of 4 searched", out)


class PgUnified(_PgBase, test_docs_brief._Unified):
    """Brief answers and the list of documents through `grep`, over the stored text."""


class PgFilesOnDisk(_PgBase, _Behaviour):
    """The add-on `docs-text` off: the index lists the documents, the files on this server hold the text."""
    text_on = False

    def test_without_files_and_without_stored_text_it_names_the_add_on(self):
        shutil.rmtree(os.path.join(self.tmp, "docs"))
        out = self.grep(pattern="escrow", project="legal")
        self.assertIn("docs-text", out)
        self.assertIn("no document text", out)


class PgFilesOnDiskRipgrep(SearchEngine, _PgBase, _Behaviour):
    text_on = False
    engine = "rg"


class PgFilesOnDiskGrep(SearchEngine, _PgBase, _Behaviour):
    text_on = False
    engine = "grep"


class _Sleepy:
    """A connection whose search of the stored lines takes 20 seconds."""

    def __init__(self, db):
        self.db, self.transaction = db, db.transaction

    def execute(self, sql, *args):
        return self.db.execute(sql.replace("SELECT d.id, l.n,", "SELECT d.id, l.n + (SELECT 0 FROM pg_sleep(20)),"), *args)


class OutOfTime(_PgBase):
    """The time limit runs out while Postgres searches the stored text (not before the statement starts)."""

    def test_the_statement_is_cancelled_and_the_connection_goes_on(self):
        ids = [r[0] for r in self.db.execute("SELECT id FROM doc_documents ORDER BY id").fetchall()]
        self.db.rollback()
        started = time.monotonic()
        self.assertIsNone(docs_grep.grep_stored(_Sleepy(self.db), ids, "escrow", False, started + 0.5))
        self.assertGreaterEqual(time.monotonic() - started, 0.4)      # it ran, and was stopped
        self.assertLess(time.monotonic() - started, 10)
        self.assertTrue(docs_grep.grep_stored(self.db, ids, "escrow", False, time.monotonic() + 30))
        self.assertEqual(self.db.execute("SHOW statement_timeout").fetchone()[0], "0")
        self.db.rollback()

    def test_the_answer_says_that_nothing_was_searched(self):
        real = docs_grep.grep_stored
        with mock.patch.object(docs_grep, "grep_stored", lambda db, *a: real(_Sleepy(db), *a)), \
                mock.patch.object(docs_grep, "timeout_seconds", lambda *_a: 0.5):
            out = self.grep(pattern="escrow", project="legal")
        self.assertIn("0 documents match, of 0 searched; 4 not searchable", out)
        self.assertIn("the time budget ran out", out)


if __name__ == "__main__":
    unittest.main()
