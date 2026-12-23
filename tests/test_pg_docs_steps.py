"""bin/pg_docs.py on a first or long build: words before vectors, vectors stored as they come, progress."""
from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from _pgtest import PgCase
from test_pg_docs import FakeEmbedder

import embed_client  # noqa: E402
import pg_docs  # noqa: E402


class Steps(PgCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.stage = tmp.name
        for project in ("alpha", "beta"):
            os.makedirs(os.path.join(self.stage, project))
            for i in range(12):
                self.write(project, i, f"# Note {i}\n\nThe {project} document number {i} speaks of lighthouses.\n")
        for table in ("doc_collections", "doc_content", "doc_documents"):
            self.db.execute(f"TRUNCATE {table} CASCADE")
        self.db.commit()
        self.lines: list[str] = []

    def write(self, project: str, i: int, text: str) -> None:
        with open(os.path.join(self.stage, project, f"n{i}.md"), "w", encoding="utf-8") as f:
            f.write(text)

    def count(self, sql: str) -> int:
        n = self.db.execute(sql).fetchone()[0]
        self.db.rollback()
        return n

    def sync(self, emb) -> dict:
        return pg_docs.sync_stage(self.db, self.stage, None, emb, self.lines.append)

    def test_every_new_document_is_in_before_the_first_vector(self):
        seen = []

        class Watch(FakeEmbedder):
            def embed_docs(_self, items):
                seen.append(self.count("SELECT count(*) FROM doc_documents WHERE active"))
                return super().embed_docs(items)

        out = self.sync(Watch())
        self.assertEqual(seen[0], 24)            # both projects, not only the first
        for st in out.values():
            self.assertEqual((st["indexed"], st["unchanged"], st["embedded"]), (12, 0, 12))
        self.assertEqual(self.count("SELECT count(*) FROM doc_chunks"), 24)
        self.assertTrue(any("answer keyword search now" in l for l in self.lines), self.lines)

    def test_a_build_that_stops_goes_on_where_it_was(self):
        class Dies(FakeEmbedder):
            def embed_docs(self, items):
                if len(self.calls) >= 8:
                    raise embed_client.EmbedError("gone")
                return super().embed_docs(items)

        self.sync(Dies())
        self.assertEqual(self.count("SELECT count(*) FROM doc_chunks"), 8)
        self.assertTrue(any("4 of 12 chunks got no vectors" in l for l in self.lines), self.lines)
        rest = FakeEmbedder()
        self.sync(rest)
        self.assertEqual(len(rest.calls), 16)    # only what was missing
        self.assertEqual(self.count("SELECT count(*) FROM doc_chunks"), 24)

    def test_a_changed_document_keeps_its_old_version_until_its_vectors_are_there(self):
        self.sync(FakeEmbedder())
        self.write("alpha", 0, "# Note 0\n\nNow about windmills.\n")
        seen = []

        class Watch(FakeEmbedder):
            def embed_docs(_self, items):
                seen.append(self.count("SELECT count(*) FROM doc_postings WHERE term LIKE 'windmil%'"))
                return super().embed_docs(items)

        self.sync(Watch())
        self.assertEqual(seen, [0])
        self.assertGreater(self.count("SELECT count(*) FROM doc_postings WHERE term LIKE 'windmil%'"), 0)
        self.assertEqual(self.count("SELECT count(*) FROM doc_chunks"), 24)

    LONG = [f"## Day {i}\n\n" + f"Entry {i} of the log speaks of harbour number {i}. " * 12 for i in range(20)]

    def test_an_edit_embeds_only_the_chunks_it_changed(self):
        """A long log that gets a line a day was embedded whole every time (2026-12-23: minutes on a home server)."""
        self.write("alpha", 0, "# Log\n\n" + "\n\n".join(self.LONG))
        self.sync(FakeEmbedder())
        before = dict(self.db.execute("SELECT text_key, embedding::text FROM doc_chunks").fetchall())
        self.db.rollback()
        total = self.count("SELECT count(*) FROM doc_chunks")
        self.write("alpha", 0, "# Log\n\n" + "\n\n".join([*self.LONG, "## Day 20\n\n" + "A windmill came. " * 40]))
        emb = FakeEmbedder()
        out = self.sync(emb)
        self.assertEqual((len(emb.calls), out["alpha"]["embedded"]), (1, 1))
        self.assertEqual(self.count("SELECT count(*) FROM doc_chunks"), total + 1)
        after = dict(self.db.execute("SELECT text_key, embedding::text FROM doc_chunks").fetchall())
        self.db.rollback()
        self.assertEqual({k: v for k, v in after.items() if k in before}, before)     # to the last digit

    def test_a_chunk_that_moved_keeps_its_vector_and_gets_its_new_place(self):
        self.write("alpha", 0, "# Log\n\n" + "\n\n".join(self.LONG))
        self.sync(FakeEmbedder())
        self.write("alpha", 0, "# Log\n\n" + "\n\n".join(["## Day 20\n\n" + "A windmill came. " * 40, *self.LONG]))
        emb = FakeEmbedder()
        self.sync(emb)
        self.assertEqual(len(emb.calls), 1)
        with open(os.path.join(self.stage, "alpha", "n0.md"), encoding="utf-8") as f:
            want = [pos for _t, pos in pg_docs.embedding_chunks(f.read(), None, "alpha")]
        got = [r[0] for r in self.db.execute("SELECT k.pos FROM doc_chunks k JOIN doc_documents d ON d.hash = k.hash "
                                             "WHERE d.path = 'n0.md' AND d.active AND d.collection LIKE '%alpha' "
                                             "ORDER BY k.seq")]
        self.db.rollback()
        self.assertEqual(got, want)

    def test_vectors_of_an_older_index_get_their_keys_without_embedding(self):
        self.write("alpha", 0, "# Log\n\n" + "\n\n".join(self.LONG))
        self.sync(FakeEmbedder())
        self.db.execute("UPDATE doc_chunks SET text_key = NULL")
        self.db.commit()
        emb = FakeEmbedder()
        self.sync(emb)
        self.assertEqual(emb.calls, [])
        self.assertEqual(self.count("SELECT count(*) FROM doc_chunks WHERE text_key IS NULL"), 0)

    def test_the_key_of_a_chunk_depends_on_the_secret(self):
        """With KI_VECTOR_KEY a stolen database must not confirm a guessed sentence."""
        with mock.patch.dict(os.environ, {"KI_VECTOR_KEY": ""}):
            plain = pg_docs.text_key("m", "title", "text")
        with mock.patch.dict(os.environ, {"KI_VECTOR_KEY": "secret"}):
            self.assertNotEqual(pg_docs.text_key("m", "title", "text"), plain)
        self.assertNotEqual(pg_docs.text_key("m", "other", "text"), pg_docs.text_key("m", "title", "text"))

    def test_a_long_run_says_how_far_it_is(self):
        with mock.patch.object(pg_docs, "PROGRESS_SECONDS", 0.0):
            self.sync(FakeEmbedder())
        self.assertTrue(any("embeddings: 8 of 12 chunks, about 1 min left" in l for l in self.lines), self.lines)


    def test_the_command_says_it_on_stderr(self):
        """`ki update` sends the stdout of the docs step to /dev/null."""
        def stage(conn, stage, contracts=None, emb=None, log=print):
            log("far along")
            return {}

        err, out = io.StringIO(), io.StringIO()
        with mock.patch.object(pg_docs, "sync_stage", stage), mock.patch.object(pg_docs.pg, "connect"), \
                mock.patch.object(pg_docs, "embedder", lambda: None), \
                mock.patch("sys.argv", ["pg_docs.py", "sync", self.stage]), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            self.assertEqual(pg_docs.main(), 0)
        self.assertIn("far along", err.getvalue())
        self.assertNotIn("far along", out.getvalue())


if __name__ == "__main__":
    unittest.main()
