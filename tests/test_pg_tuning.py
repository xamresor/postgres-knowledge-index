#!/usr/bin/env python3
"""Per-project tunable settings in Postgres mode (bin/tuning.py): the join of keyword and vector results
follows the searched project's `docs_fusion`, a document is cut by its project's `chunking`, a changed
chunking is embedded again even when the number of pieces stays the same, and the build signature lives in
state_kv. Needs KI_DATABASE_URL."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

try:
    import pg
    import pg_docs
    import pg_state
    import tuning
    READY = bool(os.environ.get("KI_DATABASE_URL")) and pg.available()
except ImportError:
    READY = False

DOCS = {   # as tests/test_pg_fusion.py: the qmd way puts deposit-only.md first, `sum` puts both.md first
    "deposit-only.md": "# Page one\n\ndeposit deposit deposit, and some more words to make this page longer.",
    "refund-only.md": "# Page two\n\nrefund refund refund, and some more words to make this page longer.",
    "both.md": "# Page three\n\nThe deposit goes back as a refund when everything ends well for both.",
    "other.md": "# Page four\n\nThe server listens on a port.",
}
# One section: both ways of cutting give one piece, but not the same text
ONE = "# Title\n\nA short page about invoices and how they are paid.\n"


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class PerProject(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = f"ki_test_tuning_{os.getpid()}"
        cls.home = tempfile.TemporaryDirectory()
        env = {k: v for k, v in os.environ.items() if k not in {t.env for t in tuning.REGISTRY.values()}}
        cls.env = mock.patch.dict(os.environ, {**env, "KI_HOME": cls.home.name, "KI_PG_SCHEMA": cls.schema,
                                               "KI_ADDONS": "none"}, clear=True)
        cls.env.start()
        cls._old_schema = pg.SCHEMA
        pg.SCHEMA = cls.schema
        pg_state.drop_connections()   # a backoff or a pooled connection of an earlier class must not stay
        import settings
        settings._cache.clear()
        cls.db = pg.connect(schema=cls.schema)
        pg.migrate(cls.db)
        cls.db.commit()
        cls.docs = tempfile.TemporaryDirectory()
        for name, text in DOCS.items():
            with open(os.path.join(cls.docs.name, name), "w", encoding="utf-8") as f:
                f.write(text)
        pg_docs.sync_project(cls.db, [("ki-x", cls.docs.name, True), ("ki-y", cls.docs.name, True)],
                             emb=None, log=lambda *_: None)
        cls.db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.db.rollback()
        cls.db.execute(f'DROP SCHEMA IF EXISTS "{cls.schema}" CASCADE')
        cls.db.commit()
        cls.db.close()
        pg_state.drop_connections()
        pg.SCHEMA = cls._old_schema
        cls.env.stop()
        cls.docs.cleanup()
        cls.home.cleanup()

    def config(self, text: str) -> None:
        with open(os.path.join(self.home.name, "ki.projects.toml"), "w", encoding="utf-8") as f:
            f.write(text)
        tuning.reset()

    def first(self, collection: str) -> str:
        searches = [{"type": "lex", "query": "deposit"}, {"type": "lex", "query": "refund"}]
        return pg_docs.search(self.db, searches, [collection], limit=3)[0]["file"]

    def test_fusion_follows_the_project(self):
        self.config('[[project]]\nname = "x"\n[project.settings]\ndocs_fusion = "qmd"\n\n[[project]]\nname = "y"\n')
        self.assertEqual(self.first("ki-x"), "ki-x/deposit-only.md")
        self.assertEqual(self.first("ki-y"), "ki-y/both.md")
        # the env variable is the server value: the project's own value still wins
        with mock.patch.dict(os.environ, {"KI_DOCS_FUSION": "sum"}):
            self.assertEqual(self.first("ki-x"), "ki-x/deposit-only.md")
        with mock.patch.dict(os.environ, {"KI_DOCS_FUSION": "qmd"}):
            self.assertEqual(self.first("ki-y"), "ki-y/deposit-only.md")

    def test_changed_chunking_is_embedded_again(self):
        from test_pg_docs import FakeEmbedder
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with open(os.path.join(folder.name, "one.md"), "w", encoding="utf-8") as f:
            f.write(ONE)
        sec, qmd = pg_docs.chunk_sections(ONE), pg_docs.chunk_for_embedding(ONE)
        self.assertEqual((len(sec), len(qmd)), (1, 1))
        self.assertNotEqual(sec[0][0], qmd[0][0])
        self.config('[[project]]\nname = "c"\n[project.settings]\nchunking = "sections"\n')
        emb = FakeEmbedder()
        pg_docs.sync_project(self.db, [("ki-c", folder.name, True)], emb=emb, log=lambda *_: None, project="c")
        self.db.commit()
        tuning.mark_built(["c"])
        self.assertEqual(len(emb.calls), 1)
        emb.calls.clear()
        pg_docs.sync_project(self.db, [("ki-c", folder.name, True)], emb=emb, log=lambda *_: None, project="c")
        self.assertEqual(emb.calls, [])          # nothing changed: nothing embedded
        self.config('[[project]]\nname = "c"\n[project.settings]\nchunking = "qmd"\n')
        self.assertEqual(tuning.changed("c", fresh=True), [("chunking", "sections", "qmd")])
        self.assertIn("rebuild needed", tuning.stale_note(["ki-c"]))
        pg_docs.sync_project(self.db, [("ki-c", folder.name, True)], emb=emb, log=lambda *_: None, project="c")
        self.db.commit()
        self.assertEqual(emb.calls, [pg_docs.chunk_for_embedding(ONE)[0][0]])
        tuning.mark_built(["c"])
        self.assertEqual(tuning.changed("c", fresh=True), [])
        self.assertEqual(tuning.stale_note(["ki-c"]), "")

    def test_signature_is_a_state_row(self):
        self.config('[[project]]\nname = "s"\n')
        tuning.mark_built(["s"])
        raw = pg_state.kv_get("build_settings:s")
        self.assertIn('"chunking"', raw)
        self.assertFalse(os.path.exists(os.path.join(self.home.name, "cache", "build-settings.json")))


if __name__ == "__main__":
    unittest.main()
