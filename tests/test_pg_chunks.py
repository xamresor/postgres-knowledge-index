#!/usr/bin/env python3
"""The default chunking (by section, since 2026-11-28) with the add-on `docs-text` off. Needs KI_DATABASE_URL."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)
from test_chunk_sections import DOC

try:
    import pg
    import pg_docs
    READY = bool(os.environ.get("KI_DATABASE_URL")) and pg.available()
except ImportError:
    READY = False


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class WithTextOff(unittest.TestCase):
    """Chunks are cut from the files at build time: with the add-on `docs-text` off (the default, no
    document text stored) the stored vectors are still the section chunks."""

    @classmethod
    def setUpClass(cls):
        from test_pg_docs import FakeEmbedder
        cls.env = mock.patch.dict(os.environ, {"KI_ADDONS": "none"})
        cls.env.start()
        os.environ.pop("KI_CHUNKING", None)
        cls.schema = f"ki_test_chunks_off_{os.getpid()}"
        cls.db = pg.connect(schema=cls.schema)
        pg.migrate(cls.db)
        cls.tmp = tempfile.TemporaryDirectory()
        with open(os.path.join(cls.tmp.name, "a.md"), "w", encoding="utf-8") as f:
            f.write(DOC)
        pg_docs.sync_project(cls.db, [("ki-x", cls.tmp.name, True)], emb=FakeEmbedder(), log=lambda *_: None)
        cls.db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.db.rollback()
        cls.db.execute(f'DROP SCHEMA IF EXISTS "{cls.schema}" CASCADE')
        cls.db.commit()
        cls.db.close()
        cls.tmp.cleanup()

    def test_text_is_not_stored_but_chunks_are_sections(self):
        stored = self.db.execute("SELECT count(*) FROM doc_content WHERE doc <> ''").fetchone()[0]
        self.assertEqual(stored, 0)
        got = sorted(r[0] for r in self.db.execute("SELECT pos FROM doc_chunks"))
        self.assertEqual(got, sorted(p for _, p in pg_docs.chunk_sections(DOC)))


if __name__ == "__main__":
    unittest.main()
