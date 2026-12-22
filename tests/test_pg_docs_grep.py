#!/usr/bin/env python3
"""docs_grep in Postgres mode: the same behaviour as tests/test_docs_grep.py, with the documents listed from
the docs tables. With the add-on `docs-text` the stored text is searched in SQL; without it the files on this
server are read. Needs KI_DATABASE_URL (a schema of its own per class)."""
from __future__ import annotations

import os
import shutil
import unittest
from unittest import mock

import _pgtest
import test_docs_brief
from test_docs_grep import _Base, _Behaviour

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



if __name__ == "__main__":
    unittest.main()
