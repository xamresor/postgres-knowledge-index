#!/usr/bin/env python3
"""Docs search in Postgres answers like qmd.

What is checked, cheapest first:
  * the word split and the Porter stemmer equal SQLite FTS5 `porter unicode61` (the stdlib sqlite3 is the
    reference, no database needed);
  * qmd's text helpers (path names, titles, chunks, snippets, query strings) give qmd's results;
  * BM25 with the field weights equals FTS5 `bm25(1.5, 4.0, 1.0)` on the same rows;
  * on a small fixture corpus, the keyword search, `get` and the hit layout equal the real `qmd` CLI
    (skipped when qmd is not installed);
  * the build: an unchanged file is not embedded again, a deleted one leaves the search, a reader sees the
    old docs whole while a project is written;
  * the wiring in bin/ki_core.py: modes, scope, access, contract collections, explain, fallbacks;
  * with an embedding endpoint (KI_EMBED_URL): one vector equals qmd's stored vector of the same chunk.

Needs a database for most classes: KI_DATABASE_URL (see .env.pg). Without it, or without psycopg, those
classes are skipped. Each class works in a schema of its own and drops it at the end.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import pg_lex

try:
    import pg
    import pg_docs
    import embed_client
    READY = bool(os.environ.get("KI_DATABASE_URL")) and pg.available()
except ImportError:
    READY = False


def _has_fts5() -> bool:
    try:
        sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(a)")
        return True
    except sqlite3.Error:
        return False


FTS5 = _has_fts5()
QMD = shutil.which("qmd")
# An index that the real qmd built, as the reference (tests/real/README.md). KI_TEST_QMD_INDEX names another.
REAL_INDEX = os.environ.get("KI_TEST_QMD_INDEX") or os.path.join(os.path.dirname(BIN), "tests", "real",
                                                                 "qmd-index.sqlite")

# ---------------------------------------------------------------------------------------- fixture
LONG = "\n\n".join(
    f"## Section {i}\n\n" + " ".join(f"word{i}x{j} configuration of the indexer" for j in range(40))
    for i in range(6)) + "\n\n```\ncode fence line one\n\n## not a heading inside a fence\n```\n\nTail paragraph."

CORPUS = {
    "alpha": {
        "README.md": "# Alpha service\n\nAlpha answers on port 8893. The setting KI_AUTH_CACHE_SECONDS keeps\n"
                     "an answer of the permission webhook for 60 seconds.\n\nSee graph.json and doc-search.\n",
        "guide/setup.md": "# Setup guide\n\nInstall with `make install`. Running the indexer twice is safe.\n\n"
                          "## Configuration\n\nThe configurations live in ki.projects.toml.\n",
        "notes_v2.md": "Notes without a heading.\n\nThe multi-agent memory is shared; agents run in parallel.\n",
        "ru.md": "# Порт клетки\n\nСервис doc-search работает на порту 8893. Ключ API хранится в Vault?\n"
                 "Нет: в файле .env.\n",
        "long.md": "# Long document\n\n" + LONG,
        "emoji.md": "# Lock 🔒 private\n\nOnly after login 🔒 the private items show. Ünïcödé façade naïve.\n",
        "crlf.md": "# Windows file\r\n\r\nLines end with CRLF here.\r\nSecond line about webhooks.\r\n",
        "empty.md": "   \n\n",
    },
    "beta": {
        "index.md": "# Beta\n\nBeta calls the alpha API over HTTP. Webhook retries: three.\n",
        "contracts/beta-alpha.md": "---\nfrom: beta\nto: alpha\nprotocol: http\nsummary: orders\n---\n"
                                   "# Beta to alpha\n\nGET /v2/orders returns the orders of a user.\n",
    },
}

QUESTIONS = [
    "which setting keeps an answer of the permission webhook",
    "on which port does doc-search run",
    "how to configure the indexer",
    "multi-agent memory",
    "graph.json",
    "порт клетки doc-search",
    "private items after login",
    "webhook retries",
    "orders of a user",
    "terraform state backend",
]


def write_corpus(root: str, corpus: dict = CORPUS) -> dict[str, str]:
    """Each project's docs folder under `root` -> {project: folder}."""
    out = {}
    for project, files in corpus.items():
        for rel, text in files.items():
            path = os.path.join(root, project, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
        out[project] = os.path.join(root, project)
    return out


class FakeEmbedder:
    """A deterministic stand-in for the endpoint: a bag of hashed word stems, 768 numbers, unit length.
    Counts the texts it was asked for, so a test can tell what was embedded."""
    model = "fake-bag-of-words"
    dims = 768

    def __init__(self):
        self.calls: list[str] = []

    def vector(self, text: str) -> list[float]:
        v = [0.0] * self.dims
        for t in pg_lex.tokenize(text):
            v[int(hashlib.md5(t.encode()).hexdigest(), 16) % self.dims] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    def embed_queries(self, texts):
        self.calls += texts
        return [self.vector(t) for t in texts]

    def embed_docs(self, items):
        self.calls += [t for t, _title in items]
        return [self.vector(t) for t, _title in items]


# ============================================================================= no database needed
@unittest.skipUnless(FTS5, "the stdlib sqlite3 has no FTS5")
class Tokenizer(unittest.TestCase):
    """pg_lex.tokenize == FTS5 porter unicode61, token by token."""

    def fts5_tokens(self, text: str) -> list[str]:
        con = sqlite3.connect(":memory:")
        con.execute("CREATE VIRTUAL TABLE t USING fts5(a, tokenize='porter unicode61')")
        con.execute("CREATE VIRTUAL TABLE v USING fts5vocab(t, 'instance')")
        con.execute("INSERT INTO t VALUES (?)", (text,))
        return [r[0] for r in con.execute("SELECT term FROM v ORDER BY offset")]

    def test_fixture_texts(self):
        for files in CORPUS.values():
            for rel, text in files.items():
                with self.subTest(rel=rel):
                    self.assertEqual(pg_lex.tokenize(text), self.fts5_tokens(text))

    def test_hard_words(self):
        text = ("йод ЁЖ Ā Čēšķ ņ ǖ ﬁx éclair ́abc ÀÉÎ Straße İstanbul ΑΘΗΝΑ кошки running "
                "configurations doc_search doc-search graph.json ki's 3.14 x² ⅷ ①② 🔒lock tests ies "
                "caresses ponies cats relational hopping hoping agreed generalization sky happy "
                "conditional rational valency hesitancy digitizer conformably radically differently "
                "vilely analogously vietnamization predication operator feudalism decisiveness hopefulness "
                "callousness formality sensitivity sensibility triplicate formative formalize electricity "
                "electrical hopeful goodness revival allowance inference airliner gyroscopic adjustable "
                "defensible irritant replacement adjustment dependent adoption homologou communism activate "
                "angulariti homologous effective bowdlerize probate rate cease controll roll filing failing "
                "sized bled motoring sing conflated troubled tanned falling hissing fizzed fail file "
                "a ab abc øæđłħıŀ ÆØÅ ŉ ǅ ﬀ Ⅻ ¼ ٣ ۳ 〇 ㊀ \u00ad soft\u00adhyphen tab\tsep nbsp\u00a0sep")
        self.assertEqual(pg_lex.tokenize(text), self.fts5_tokens(text))

    def test_latin_letters_one_by_one(self):
        """Every letter of Latin-1, Latin Extended A/B and Latin Extended Additional, alone and in a word."""
        for lo, hi in ((0xC0, 0x250), (0x1E00, 0x1F00), (0x370, 0x530)):
            text = " ".join(f"{chr(c)} x{chr(c)}y" for c in range(lo, hi))
            with self.subTest(block=hex(lo)):
                self.assertEqual(pg_lex.tokenize(text), self.fts5_tokens(text))

    @unittest.skipUnless(os.path.isfile(REAL_INDEX), "no reference qmd index (tests/real)")
    def test_real_corpus_vocabulary(self):
        """Every document of the real index tokenizes like FTS5 tokenized it."""
        con = sqlite3.connect(f"file:{REAL_INDEX}?mode=ro", uri=True)
        rows = con.execute("SELECT c.doc FROM documents d JOIN content c ON c.hash = d.hash "
                           "WHERE d.active = 1").fetchall()
        bad = [doc[:60] for (doc,) in rows if pg_lex.tokenize(doc) != self.fts5_tokens(doc)]
        self.assertEqual(bad, [])


class Fts5Query(unittest.TestCase):
    """pg_lex.fts5_query == qmd store.js buildFTS5Query (its own documented examples)."""

    def test_examples(self):
        cases = {
            "performance -sports": '"performance"* NOT "sports"*',
            '"machine learning"': '"machine learning"',
            "multi-agent memory": '"multi agent" AND "memory"*',
            "DEC-0054": '"dec 0054"',
            "-multi-agent": None,
            "graph.json": '"graphjson"*',
            "ki_auth_cache": '"ki_auth_cache"*',
            "   ": None,
            "gpt-4 -\"rate limit\"": '"gpt 4" NOT "rate limit"',
            "ki's": "\"ki's\"*",
            "Порт": '"порт"*',
        }
        for q, want in cases.items():
            with self.subTest(q=q):
                self.assertEqual(pg_lex.fts5_query(q), want)

    def test_parse_match(self):
        pos, neg = pg_lex.parse_match('"multi agent" AND "memory"* NOT "sports"*')
        self.assertEqual(pos, [(("multi", "agent"), False), (("memori",), True)])
        self.assertEqual(neg, [(("sport",), True)])
        pos, _ = pg_lex.parse_match('"ki_auth_cache"*')
        self.assertEqual(pos, [(("ki", "auth", "cach"), True)])


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class TextHelpers(unittest.TestCase):
    """qmd's path names, titles, chunks and snippets."""

    def test_handelize(self):
        h = pg_docs.handelize
        self.assertEqual(h("my_note.md"), "my-note.md")
        self.assertEqual(h("guide/setup.md"), "guide/setup.md")
        self.assertEqual(h("ROADMAP_P1_P3.md"), "ROADMAP-P1-P3.md")
        self.assertEqual(h("a b/c.d.e.md"), "a-b/c-d-e.md")
        self.assertEqual(h("x___y.md"), "x/y.md")
        self.assertEqual(h("🔒 lock.md"), "1f512-lock.md")
        self.assertEqual(h("Порт клетки.md"), "Порт-клетки.md")

    def test_extract_title(self):
        t = pg_docs.extract_title
        self.assertEqual(t("# Alpha\n\ntext", "a.md"), "Alpha")
        self.assertEqual(t("intro\n## Second\n", "a.md"), "Second")
        self.assertEqual(t("# Notes\n\n## Real\n", "a.md"), "Real")
        self.assertEqual(t("no heading", "dir/file.name.md"), "file.name")
        self.assertEqual(t("# Windows\r\n", "w.md"), "Windows")

    def test_chunks_cover_the_text_and_never_cut_a_fence(self):
        text = CORPUS["alpha"]["long.md"]
        chunks = pg_docs.chunk_document(text, 600, 90, 150)
        self.assertGreater(len(chunks), 3)
        self.assertEqual(chunks[0][1], 0)
        units = pg_docs.to_units(text)
        for body, pos in chunks:
            self.assertEqual(pg_docs.to_units(body), units[pos:pos + len(pg_docs.to_units(body))])
        last_body, last_pos = chunks[-1]
        self.assertEqual(last_pos + len(pg_docs.to_units(last_body)), len(units))

    @unittest.skipUnless(os.path.isfile(REAL_INDEX), "no reference qmd index (tests/real)")
    def test_embedding_chunks_start_where_qmds_start(self):
        """The chunk positions of every active document equal qmd's content_vectors.pos. Needs the
        endpoint's token counts: qmd splits a chunk again when it holds over 900 tokens."""
        if not _endpoint_up() or embed_client.from_env().count_tokens(["probe"]) is None:
            self.skipTest("the endpoint cannot count tokens (llama.cpp /tokenize, or KI_EMBED_COUNT_TOKENS=ollama)")
        count = embed_client.from_env().count_tokens
        con = sqlite3.connect(f"file:{REAL_INDEX}?mode=ro", uri=True)
        bad = []
        for h, doc in con.execute("SELECT DISTINCT d.hash, c.doc FROM documents d JOIN content c "
                                  "ON c.hash = d.hash WHERE d.active = 1"):
            want = [r[0] for r in con.execute("SELECT pos FROM content_vectors WHERE hash = ? ORDER BY seq",
                                              (h,))]
            got = [pos for _t, pos in pg_docs.chunk_for_embedding(doc, count)]
            if want and got != want:
                bad.append(h[:6])
        self.assertEqual(bad, [])

    def test_snippet_header(self):
        body = "line one\nline two\nthe webhook keeps it\nline four\nline five\nline six\n"
        line, snip = pg_docs.extract_snippet(body, "webhook", 300)
        self.assertEqual(line, 3)
        self.assertEqual(snip, "@@ -2,4 @@ (1 before, 2 after)\nline two\nthe webhook keeps it\nline four\nline five")

    def test_rrf(self):
        a = [{"file": "x"}, {"file": "y"}]
        b = [{"file": "y"}, {"file": "z"}]
        fused = pg_docs.rrf([a, b], [2.0, 1.0])
        scores = {r["file"]: r["score"] for r in fused}
        self.assertAlmostEqual(scores["x"], 2 / 61 + 0.05)
        self.assertAlmostEqual(scores["y"], 2 / 62 + 1 / 61 + 0.05)
        self.assertAlmostEqual(scores["z"], 1 / 62 + 0.02)
        self.assertEqual([r["file"] for r in fused], ["y", "x", "z"])


# ================================================================================ with a database
class _Db(unittest.TestCase):
    """A schema of its own, the fixture corpus synced into it."""
    embedder_cls = FakeEmbedder

    @classmethod
    def setUpClass(cls):
        # these classes compare with qmd: its way of joining the lists and its chunks, not the defaults
        # and they read the text back: the add-on `docs-text` is on (off by default, the core keeps no text)
        cls._fusion = mock.patch.dict(os.environ, {"KI_DOCS_FUSION": "qmd", "KI_CHUNKING": "qmd", "KI_ADDONS": "docs-text"})
        cls._fusion.start()
        cls.addClassCleanup(cls._fusion.stop)
        cls.schema = f"ki_test_docs_{cls.__name__.lower()}_{os.getpid()}"
        cls.db = pg.connect(schema=cls.schema)
        pg.migrate(cls.db)
        cls.tmp = tempfile.mkdtemp()
        cls.roots = write_corpus(os.path.join(cls.tmp, "docs"))
        cls.stage = os.path.join(cls.tmp, "stage")
        cls.cstage = os.path.join(cls.tmp, "cstage")
        cls.restage()
        cls.embedder = cls.embedder_cls()
        pg_docs.sync_stage(cls.db, cls.stage, cls.cstage, cls.embedder)

    @classmethod
    def restage(cls):
        """What bin/ki does before the sync: each project's docs in a folder of the stage, the contract
        docs alone in the contract stage."""
        shutil.rmtree(cls.stage, ignore_errors=True)
        shutil.rmtree(cls.cstage, ignore_errors=True)
        for name, root in cls.roots.items():
            shutil.copytree(root, os.path.join(cls.stage, name))
            os.makedirs(os.path.join(cls.cstage, name, "contracts"), exist_ok=True)
            cdir = os.path.join(root, "contracts")
            if os.path.isdir(cdir):
                for f in os.listdir(cdir):
                    shutil.copy(os.path.join(cdir, f), os.path.join(cls.cstage, name, "contracts", f))

    @classmethod
    def tearDownClass(cls):
        cls.db.rollback()
        cls.db.execute(f'DROP SCHEMA IF EXISTS "{cls.schema}" CASCADE')
        cls.db.commit()
        cls.db.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def lex_doc(self, q: str) -> list[dict]:
        import query_build
        return [{"type": "lex", "query": line[4:].strip()} for line in query_build.build(q).split("\n")
                if line.startswith("lex:")]


@unittest.skipUnless(READY, "no database or no psycopg")
class TextOff(_Db):
    """The add-on `docs-text` is off (the default): the index holds no text and no word positions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.addons = mock.patch.dict(os.environ, {"KI_ADDONS": "none"})
        cls.addons.start()
        cls.addClassCleanup(cls.addons.stop)
        pg_docs.sync_stage(cls.db, cls.stage, cls.cstage, cls.embedder)   # a rebuild with the add-on off

    def test_rebuild_removed_text_and_positions(self):
        self.assertEqual(self.db.execute("SELECT count(*) FROM doc_content WHERE doc <> ''").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM doc_postings WHERE cardinality(pos) > 0").fetchone()[0], 0)
        self.assertGreater(self.db.execute("SELECT count(*) FROM doc_postings").fetchone()[0], 0)

    def test_hits_have_no_snippet(self):
        hits = pg_docs.search(self.db, [{"type": "lex", "query": "webhook"}], None, 5)
        self.assertTrue(hits)
        for h in hits:
            self.assertEqual(h["snippet"], "")
            self.assertTrue(h["file"] and h["title"])

    def test_phrase_degrades_to_its_words(self):
        hits = pg_docs.search(self.db, [{"type": "lex", "query": '"permission webhook"'}], None, 5)
        self.assertTrue(any("alpha/README.md" in h["file"] for h in hits))

    def test_get_names_the_add_on(self):
        out = pg_docs.get(self.db, "qmd://ki-alpha/guide/setup.md:3:2")
        self.assertIn("docs-text", out)
        self.assertIn("ki-alpha/guide/setup.md", out)
        self.assertIn("Title: Setup guide", out)     # the title, as a search hit shows it; no text
        self.assertNotIn("make install", out)
        self.assertNotIn("# Setup guide", out)


@unittest.skipUnless(READY and FTS5, "no database, psycopg or FTS5")
class Bm25(_Db):
    """The SQL BM25 equals FTS5 bm25(documents_fts, 1.5, 4.0, 1.0) over the same active rows."""

    def mirror(self) -> sqlite3.Connection:
        con = sqlite3.connect(":memory:")
        con.execute("CREATE VIRTUAL TABLE documents_fts USING fts5(filepath, title, body, "
                    "tokenize='porter unicode61')")
        rows = self.db.execute("SELECT d.id, d.collection || '/' || d.path, d.title, c.doc FROM doc_documents d "
                               "JOIN doc_content c ON c.hash = d.hash WHERE d.active ORDER BY d.id").fetchall()
        self.db.rollback()
        con.executemany("INSERT INTO documents_fts (rowid, filepath, title, body) VALUES (?, ?, ?, ?)", rows)
        return con

    def test_scores_and_order(self):
        con = self.mirror()
        queries = ["webhook", "configuration", "8893", "doc-search", "multi-agent memory", "порт",
                   "alpha", "ki_auth_cache", '"permission webhook"', "webhook -beta", "md", "g"]
        for q in queries:
            match = pg_lex.fts5_query(q)
            want = con.execute("SELECT d.rowid, bm25(documents_fts, 1.5, 4.0, 1.0) FROM documents_fts d "
                               "WHERE documents_fts MATCH ? ORDER BY 2, 1", (match,)).fetchall()
            got = pg_docs.bm25(self.db, match)
            with self.subTest(q=q, match=match):
                self.assertEqual([r[0] for r in got], [r[0] for r in want])
                for (_, a), (_, b) in zip(got, want):
                    self.assertAlmostEqual(a, b, places=9)

    LONG_QUERIES = [
        # 20+ words, a repeated word, a hyphenated phrase, a negation: still FTS5's answer
        "the configuration of the indexer word0x1 word0x2 indexer of the configuration and word1x3 "
        "word2x4 configuration the indexer of section tail",
        "multi-agent memory is shared agents run in parallel the memory and the agents of the memory run",
        "configuration indexer the of word -tail",
    ]

    def test_long_queries_equal_fts5(self):
        con = self.mirror()
        for q in self.LONG_QUERIES:
            match = pg_lex.fts5_query(q)
            want = con.execute("SELECT d.rowid, bm25(documents_fts, 1.5, 4.0, 1.0) FROM documents_fts d "
                               "WHERE documents_fts MATCH ? ORDER BY 2, 1", (match,)).fetchall()
            got = pg_docs.bm25(self.db, match)
            with self.subTest(q=q):
                self.assertEqual([r[0] for r in got], [r[0] for r in want])
                for (_, a), (_, b) in zip(got, want):
                    self.assertAlmostEqual(a, b, places=9)

    def statements(self, match: str) -> list[str]:
        seen = []
        real = self.db.execute

        def spy(sql, *a, **k):
            seen.append(str(sql))
            return real(sql, *a, **k)
        with mock.patch.object(self.db, "execute", side_effect=spy):
            pg_docs.bm25(self.db, match)
        self.db.rollback()
        return seen

    def test_one_pass_over_the_postings_for_all_words(self):
        # One CTE per word, joined, ran for many minutes with 20 words on 22k chunks. The single words of a
        # query are read in one pass: the SQL does not grow with their number.
        short = self.statements(pg_lex.fts5_query("webhook configuration indexer"))
        long = self.statements(pg_lex.fts5_query(" ".join(f"word{i}x{i}" for i in range(24))))
        self.assertEqual(len(short), len(long))
        self.assertEqual(sum(s.count("doc_postings") for s in short), sum(s.count("doc_postings") for s in long))
        self.assertLessEqual(sum(s.count("doc_postings") for s in long), 1)


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class LongQueries(_Db):
    """A keyword query keeps at most KI_DOCS_MAX_WORDS words; a search stops at KI_DOCS_TIMEOUT."""

    def test_words_over_the_cap_are_dropped_shortest_first_and_named(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_MAX_WORDS": "3"}):
            hits = pg_docs.search(self.db, [{"type": "lex", "query": "of the permission webhook answer"}], None, 5)
            self.assertEqual(pg_docs.last_dropped_words(), ["of", "the"])
            self.assertEqual([h["file"] for h in hits][:1], ["ki-alpha/README.md"])
            pg_docs.search(self.db, [{"type": "lex", "query": "permission webhook"}], None, 5)
            self.assertEqual(pg_docs.last_dropped_words(), [])
        match, dropped = pg_docs.cap_words(pg_lex.fts5_query("aa bbbb aa c dd -eee"), 2)
        self.assertEqual((match, dropped), ('"aa"* AND "bbbb"* AND "aa"* NOT "eee"*', ["c", "dd"]))

    def test_the_default_cap_is_generous(self):
        self.assertGreaterEqual(pg_docs.max_words(), 24)
        with mock.patch.dict(os.environ, {"KI_DOCS_MAX_WORDS": "junk"}):
            self.assertGreaterEqual(pg_docs.max_words(), 24)

    def test_a_slow_search_stops_at_the_timeout(self):
        real = pg_docs.bm25

        def slow(conn, match, limit=None):
            conn.execute("SELECT pg_sleep(5)")
            return real(conn, match, limit)
        with mock.patch.dict(os.environ, {"KI_DOCS_TIMEOUT": "0.3"}), mock.patch.object(pg_docs, "bm25", slow):
            import time
            t = time.monotonic()
            with self.assertRaises(pg_docs.TimedOut) as cm:
                pg_docs.search(self.db, [{"type": "lex", "query": "webhook"}], None, 5)
            self.assertLess(time.monotonic() - t, 3)
        self.assertIn("KI_DOCS_TIMEOUT", str(cm.exception))
        # the connection is usable again, without the short limit
        self.assertTrue(pg_docs.search(self.db, [{"type": "lex", "query": "webhook"}], None, 5))


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class Sync(_Db):
    def test_collections_and_counts(self):
        st = pg_docs.status(self.db)
        self.assertEqual(st["ki-alpha"]["docs"], 7)        # empty.md is skipped, as qmd skips it
        self.assertEqual(st["ki-beta"]["docs"], 2)
        self.assertEqual(st["ki_contracts-beta"]["docs"], 1)
        self.assertEqual(st["ki_contracts-alpha"]["docs"], 0)
        self.assertFalse(st["ki_contracts-beta"]["default"])
        self.assertTrue(st["ki-alpha"]["default"])
        self.assertGreater(st["ki-alpha"]["chunks"], 7)    # long.md has several chunks

    def test_the_admin_pages_count_the_tables_not_a_qmd_index(self):
        """admin.docs_facts in Postgres mode: the counts of the docs tables. A qmd index that lies around
        (~/.cache/qmd of the user, another corpus) is not read: its numbers would land in the index
        history and in /metrics."""
        import admin
        import pg_backend
        other = os.path.join(self.tmp, "other-qmd.sqlite")
        con = sqlite3.connect(other)
        con.execute("CREATE TABLE documents (collection text, hash text, active int)")
        con.execute("CREATE TABLE content_vectors (hash text)")
        con.executemany("INSERT INTO documents VALUES ('ki-alpha', ?, 1)", [(str(i),) for i in range(999)])
        con.commit()
        con.close()
        want = pg_docs.status(self.db)
        with mock.patch.dict(os.environ, {"KI_PG_SCHEMA": self.schema}), \
                mock.patch.object(admin, "_qmd_index", return_value=other):
            pg_backend.reset()
            try:
                facts = admin.docs_facts()
            finally:
                pg_backend.reset()
        strip = lambda c: c[len("ki-"):] if c.startswith("ki-") else c  # noqa: E731
        self.assertIsNone(facts["path"])
        self.assertEqual(dict(facts["docs"]), {strip(c): s["docs"] for c, s in want.items() if s["docs"]})
        self.assertEqual(dict(facts["chunks"]), {strip(c): s["chunks"] for c, s in want.items() if s["chunks"]})
        self.assertEqual(dict(facts["docs"])["alpha"], 7)

    def test_paths_titles_docids(self):
        rows = dict(self.db.execute("SELECT path, title FROM doc_documents WHERE collection = 'ki-alpha'"))
        self.db.rollback()
        self.assertIn("notes-v2.md", rows)
        self.assertEqual(rows["notes-v2.md"], "notes_v2")
        self.assertEqual(rows["guide/setup.md"], "Setup guide")
        h = hashlib.sha256(CORPUS["alpha"]["README.md"].encode()).hexdigest()
        out = pg_docs.get(self.db, f"#{h[:6]}")
        self.assertTrue(out.startswith(f"qmd://ki-alpha/README.md  #{h[:6]}\n---\n\n1: # Alpha service"))

    def test_unchanged_files_are_not_embedded_again_and_deleted_ones_leave(self):
        self.embedder.calls.clear()
        pg_docs.sync_stage(self.db, self.stage, self.cstage, self.embedder)
        self.assertEqual(self.embedder.calls, [])
        # change one file, delete another
        with open(os.path.join(self.stage, "beta", "index.md"), "w", encoding="utf-8") as f:
            f.write("# Beta\n\nBeta now talks gRPC.\n")
        os.unlink(os.path.join(self.stage, "alpha", "crlf.md"))
        try:
            pg_docs.sync_stage(self.db, self.stage, self.cstage, self.embedder)
            self.assertEqual(self.embedder.calls, ["# Beta\n\nBeta now talks gRPC.\n"])
            hits = pg_docs.search(self.db, [{"type": "lex", "query": "crlf"}], [], 10)
            self.assertEqual(hits, [])
            hits = pg_docs.search(self.db, [{"type": "lex", "query": "grpc"}], [], 10)
            self.assertEqual([h["file"] for h in hits], ["ki-beta/index.md"])
            active = self.db.execute("SELECT active FROM doc_documents WHERE path = 'crlf.md'").fetchone()
            self.db.rollback()
            self.assertEqual(active, (False,))
        finally:
            self.restage()
            pg_docs.sync_stage(self.db, self.stage, self.cstage, self.embedder)
        hits = pg_docs.search(self.db, [{"type": "lex", "query": "crlf"}], [], 10)
        self.assertEqual([h["file"] for h in hits], ["ki-alpha/crlf.md"])

    def test_a_reader_sees_the_old_docs_whole_while_a_project_is_written(self):
        reader = pg.connect(schema=self.schema)
        paused, go = threading.Event(), threading.Event()
        real = pg_docs._write_document

        def slow(*a, **k):
            real(*a, **k)
            paused.set()
            go.wait(10)
        os.unlink(os.path.join(self.stage, "alpha", "emoji.md"))
        with open(os.path.join(self.stage, "alpha", "new.md"), "w", encoding="utf-8") as f:
            f.write("# Newcomer\n\nzebra crossing\n")
        try:
            with mock.patch.object(pg_docs, "_write_document", slow):
                writer = pg.connect(schema=self.schema)
                self.addCleanup(writer.close)
                t = threading.Thread(target=pg_docs.sync_stage,
                                     args=(writer, self.stage, self.cstage, self.embedder))
                t.start()
                self.assertTrue(paused.wait(10))
                # mid-write: the old alpha docs, nothing of the new state
                self.assertEqual(len(pg_docs.search(reader, [{"type": "lex", "query": "zebra"}], [], 10)), 0)
                self.assertEqual(len(pg_docs.search(reader, [{"type": "lex", "query": "façade"}], [], 10)), 1)
                go.set()
                t.join(20)
            self.assertEqual(len(pg_docs.search(reader, [{"type": "lex", "query": "zebra"}], [], 10)), 1)
            self.assertEqual(len(pg_docs.search(reader, [{"type": "lex", "query": "façade"}], [], 10)), 0)
        finally:
            go.set()
            reader.close()
            self.restage()
            pg_docs.sync_stage(self.db, self.stage, self.cstage, self.embedder)

    def test_a_project_that_left_the_stage_is_removed(self):
        extra = os.path.join(self.stage, "gamma")
        os.makedirs(extra)
        with open(os.path.join(extra, "g.md"), "w", encoding="utf-8") as f:
            f.write("# Gamma\n\nquokka\n")
        pg_docs.sync_stage(self.db, self.stage, self.cstage, self.embedder)
        self.assertIn("ki-gamma", pg_docs.status(self.db))
        shutil.rmtree(extra)
        pg_docs.sync_stage(self.db, self.stage, self.cstage, self.embedder)
        self.assertNotIn("ki-gamma", pg_docs.status(self.db))
        self.assertEqual(pg_docs.search(self.db, [{"type": "lex", "query": "quokka"}], [], 10), [])


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class Search(_Db):
    def test_hit_shape(self):
        hits = pg_docs.search(self.db, self.lex_doc("which setting keeps an answer of the permission webhook"),
                              [], 5)
        self.assertTrue(hits)
        h = hits[0]
        self.assertEqual(set(h), {"file", "title", "score", "snippet", "line", "docid"})
        self.assertEqual(h["file"], "ki-alpha/README.md")
        self.assertEqual(h["score"], 1.0)
        self.assertTrue(h["docid"].startswith("#") and len(h["docid"]) == 7)
        self.assertTrue(h["snippet"].startswith("@@ -"))
        self.assertEqual([x["score"] for x in hits[:3]], [1.0, 0.5, 0.33][:len(hits[:3])])

    def test_collections_limit_min_score(self):
        q = self.lex_doc("webhook retries orders")
        everything = pg_docs.search(self.db, q, [], 10)
        self.assertNotIn("ki_contracts-beta", {h["file"].split("/")[0] for h in everything})  # not default
        beta = pg_docs.search(self.db, q, ["ki-beta"], 10)
        self.assertTrue(beta and all(h["file"].startswith("ki-beta/") for h in beta))
        contracts = pg_docs.search(self.db, q, ["ki_contracts-beta"], 10)
        self.assertEqual([h["file"] for h in contracts], ["ki_contracts-beta/contracts/beta-alpha.md"])
        self.assertEqual(len(pg_docs.search(self.db, q, [], 1)), 1)
        self.assertTrue(all(h["score"] >= 0.5 for h in pg_docs.search(self.db, q, [], 10, min_score=0.5)))

    def test_vector_and_hybrid(self):
        vec = pg_docs.search(self.db, [{"type": "vec", "query": "private items after login"}], [], 5,
                             embedder=self.embedder)
        self.assertEqual(vec[0]["file"], "ki-alpha/emoji.md")
        hyb = pg_docs.search(self.db, self.lex_doc("port doc-search") +
                             [{"type": "vec", "query": "port doc-search"}], [], 5, embedder=self.embedder)
        self.assertTrue(hyb)
        # no embedder: the vec lines are skipped, as qmd skips them without vectors
        self.assertEqual(pg_docs.search(self.db, [{"type": "vec", "query": "login"}], [], 5), [])

    def test_explain(self):
        hits = pg_docs.search(self.db, self.lex_doc("webhook retries") + [{"type": "vec", "query": "webhook"}],
                              [], 3, explain=True, embedder=self.embedder)
        ex = hits[0]["explain"]
        self.assertEqual(set(ex), {"ftsScores", "vectorScores", "rrf", "rerankScore", "blendedScore"})
        self.assertEqual(ex["rrf"]["rank"], 1)
        self.assertGreater(ex["rrf"]["totalScore"], 0)

    def test_get_forms(self):
        good = pg_docs.get(self.db, "qmd://ki-alpha/guide/setup.md")
        self.assertTrue(good.startswith("qmd://ki-alpha/guide/setup.md  #"))
        self.assertIn("\n---\n\n1: # Setup guide\n", good)
        self.assertEqual(pg_docs.get(self.db, "ki-alpha/guide/setup.md"), good)
        self.assertEqual(pg_docs.get(self.db, "qmd://ki-alpha/setup.md"), good)        # path ending
        self.assertEqual(pg_docs.get(self.db, "setup.md"), good)                       # file name
        part = pg_docs.get(self.db, "qmd://ki-alpha/guide/setup.md:3:2")
        self.assertTrue(part.endswith("---\n\n3: Install with `make install`. Running the indexer twice is safe.\n4:"))
        self.assertEqual(pg_docs.get(self.db, "nothing-like-it.md"), "[stderr] Document not found: nothing-like-it.md")
        self.assertEqual(pg_docs.get(self.db, "#ffffff"), "[stderr] Document not found: #ffffff")


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class GradeIndex(_Db):
    """docs_grade in Postgres mode counts like the sqlite Index over the same rows."""

    def sqlite_index(self, path: str):
        import docs_grade
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE documents (id INTEGER PRIMARY KEY, collection TEXT, path TEXT, active INT)")
        con.execute("CREATE VIRTUAL TABLE documents_fts USING fts5(filepath, title, body, "
                    "tokenize='porter unicode61')")
        rows = self.db.execute("SELECT d.id, d.collection, d.path, d.title, c.doc, d.active FROM doc_documents d "
                               "JOIN doc_content c ON c.hash = d.hash ORDER BY d.id").fetchall()
        self.db.rollback()
        for i, coll, p, title, doc, active in rows:
            con.execute("INSERT INTO documents VALUES (?, ?, ?, ?)", (i, coll, p, int(active)))
            if active:
                con.execute("INSERT INTO documents_fts (rowid, filepath, title, body) VALUES (?, ?, ?, ?)",
                            (i, f"{coll}/{p}", title, doc))
        con.commit()
        con.close()
        return docs_grade

    @unittest.skipUnless(FTS5, "no FTS5")
    def test_same_counts(self):
        path = os.path.join(self.tmp, "grade.sqlite")
        docs_grade = self.sqlite_index(path)
        words = ["webhook", "port", "doc-search", "graph.json", "ki_auth_cache", "terraform", "beta", "порт"]
        for scope in (dict(collections=None, skip_prefix="ki_contracts-"), dict(collections=["ki-beta"]),
                      dict(collections=["ki-alpha", "ki_contracts-beta"]), dict(collections=[])):
            want = docs_grade.Index(path, **scope)
            got = pg_docs.PgIndex(self.db, **scope)
            with self.subTest(scope=scope):
                self.assertEqual(got.size(), want.size())
                for w in words:
                    m = docs_grade.fts_query(w)
                    self.assertEqual(got.df(m), want.df(m), w)
                for coll, p in (("ki-alpha", "README.md"), ("ki-beta", "index.md"), ("ki-x", "y.md")):
                    a, b = got.doc_id(coll, p), want.doc_id(coll, p)
                    self.assertEqual(a is None, b is None)
                    if a is not None:
                        for w in words:
                            m = docs_grade.fts_query(w)
                            self.assertEqual(got.holds(a, m), want.holds(b, m), (p, w))
            want.close()
            got.close()


@unittest.skipUnless(READY and QMD, "no database or no qmd")
class AgainstQmd(_Db):
    """The real qmd CLI over the same staged folders: keyword hits, their layout and `get`."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.qdir = os.path.join(cls.tmp, "qmd")
        os.makedirs(os.path.join(cls.qdir, "cfg"))
        cls.env = {**os.environ, "INDEX_PATH": os.path.join(cls.qdir, "index.sqlite"),
                   "QMD_CONFIG_DIR": os.path.join(cls.qdir, "cfg"), "NO_COLOR": "1"}
        for name in sorted(os.listdir(cls.stage)):
            cls.qmd("collection", "add", os.path.join(cls.stage, name), "--name", f"ki-{name}")
        for name in sorted(os.listdir(cls.cstage)):
            cls.qmd("collection", "add", os.path.join(cls.cstage, name), "--name", f"ki_contracts-{name}")
            cls.qmd("collection", "exclude", f"ki_contracts-{name}")
        cls.qmd("update")

    @classmethod
    def qmd(cls, *args: str) -> str:
        p = subprocess.run(["qmd", *args], cwd=cls.qdir, env=cls.env, capture_output=True, text=True, timeout=120)
        return p.stdout

    def qmd_hits(self, doc: str, *extra: str) -> list[dict]:
        out = self.qmd("query", doc, "--no-rerank", "--format", "json", "-n", "10", *extra)
        m = re.search(r"(?m)^\[", out)
        return json.loads(out[m.start():]) if m else []

    def test_keyword_query_documents(self):
        import query_build
        for q in QUESTIONS:
            doc = "\n".join(l for l in query_build.build(q).split("\n") if not l.startswith("vec:"))
            want = self.qmd_hits(doc)
            searches = [{"type": l[:3], "query": l[4:].strip()} for l in doc.split("\n") if l.startswith("lex:")]
            intent = next((l[7:].strip() for l in doc.split("\n") if l.startswith("intent:")), None)
            got = pg_docs.search(self.db, searches, [], 10, intent=intent)
            with self.subTest(q=q):
                self.assertEqual([h["file"] for h in got], [h["file"][len("qmd://"):] for h in want])
                for g, w in zip(got, want):
                    self.assertEqual((g["docid"], g["score"], g["line"], g["title"], g["snippet"]),
                                     (w["docid"], w["score"], w["line"], w["title"], w["snippet"]))

    def test_one_collection(self):
        doc = "lex: webhook\nlex: retries"
        want = self.qmd_hits(doc, "-c", "ki-beta")
        got = pg_docs.search(self.db, [{"type": "lex", "query": "webhook"}, {"type": "lex", "query": "retries"}],
                             ["ki-beta"], 10)
        self.assertEqual([h["file"] for h in got], [h["file"][len("qmd://"):] for h in want])

    def test_whole_sentence_keyword_search(self):
        """One lex line with several words: qmd joins them with AND."""
        # A qmd patched to join the words with OR (a local build for better recall) answers a word that is
        # nowhere with the docs of the other word. There its list is wider: ours must be inside it, in its
        # order, and "nothing matches" must stay empty.
        joins_with_or = bool(self.qmd_hits("lex: alpha zzqqneverwritten"))
        for q in ("permission webhook", "doc-search port", "alpha port 8893", "nothing matches this"):
            want = [h["file"][len("qmd://"):] for h in self.qmd_hits(f"lex: {q}")]
            got = [h["file"] for h in pg_docs.search(self.db, [{"type": "lex", "query": q}], [], 10)]
            with self.subTest(q=q):
                if joins_with_or:
                    self.assertEqual(got, [f for f in want if f in got])
                    self.assertEqual(bool(got), bool(want))
                else:
                    self.assertEqual(got, want)

    def test_paths_and_docids_equal_qmds_index(self):
        con = sqlite3.connect(self.env["INDEX_PATH"])
        want = sorted(con.execute("SELECT collection, path, title, hash FROM documents WHERE active = 1"))
        got = sorted(self.db.execute("SELECT collection, path, title, hash FROM doc_documents WHERE active"))
        self.db.rollback()
        self.assertEqual(got, want)

    def test_get(self):
        for spec in ("qmd://ki-alpha/guide/setup.md", "ki-alpha/README.md", "qmd://ki-alpha/setup.md",
                     "setup.md", "qmd://ki-alpha/long.md:5:3", "crlf.md", "qmd://ki-beta/contracts/beta-alpha.md",
                     "nothing.md"):
            # read as bin/warm.py run_capped reads it: bytes, no newline translation
            p = subprocess.run(["qmd", "get", spec], cwd=self.qdir, env=self.env, capture_output=True, timeout=60)
            out, err = p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
            want = (out + (("\n[stderr] " + err) if p.returncode and err else "")).strip()
            with self.subTest(spec=spec):
                self.assertEqual(pg_docs.get(self.db, spec), want)
        h = pg_docs.search(self.db, [{"type": "lex", "query": "webhook"}], [], 1)[0]["docid"]
        p = subprocess.run(["qmd", "get", h], cwd=self.qdir, env=self.env, capture_output=True, text=True)
        self.assertEqual(pg_docs.get(self.db, h), p.stdout.strip())


# ================================================================================ ki_core wiring
@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class KiCoreWiring(_Db):
    def setUp(self):
        import ki_core
        import access
        self.ki_core, self.access = ki_core, access
        patches = [
            mock.patch.dict(os.environ, {"KI_PG_SCHEMA": self.schema}),
            mock.patch.object(ki_core, "PROJECTS", {"alpha": [], "beta": [], "web": []}),
            mock.patch.object(ki_core, "DOC_PROJECTS", {"alpha", "beta"}),
            mock.patch.object(ki_core, "HOME_PROJECTS", []),
            mock.patch.object(ki_core, "ALIASES", {}),
            mock.patch.object(pg_docs, "embedder", lambda: self.embedder),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        import pg_backend
        pg_backend.reset()
        self.addCleanup(pg_backend.reset)

    def test_search_text_layout(self):
        out = self.ki_core.search_docs({"q": "which setting keeps an answer of the permission webhook",
                                        "refuse": False})
        self.assertTrue(out.startswith("[projects: all]\n\nqmd://ki-alpha/README.md:"))
        self.assertRegex(out, r"(?m)^Title: Alpha service\nScore:  100%\n\n@@ -\d+,\d+ @@")

    def test_modes(self):
        for mode in ("auto", "lex", "vec", "hybrid"):
            with self.subTest(mode=mode):
                out = self.ki_core.search_docs({"q": "private items after login", "mode": mode, "refuse": False})
                self.assertIn("qmd://ki-alpha/emoji.md", out)

    def test_project_scope_limit_and_explain(self):
        out = self.ki_core.search_docs({"q": "webhook retries", "project": "beta", "refuse": False})
        self.assertTrue(out.startswith("[projects: beta]"))
        self.assertNotIn("ki-alpha", out)
        out = self.ki_core.search_docs({"q": "webhook", "limit": 1, "refuse": False})
        self.assertEqual(out.count("\nScore:"), 1)
        out = self.ki_core.search_docs({"q": "webhook retries", "explain": True, "refuse": False})
        self.assertRegex(out, r"Explain: fts=\[[\d., ]+\] vec=\[")

    def test_local_caller_never_sees_contract_collections(self):
        out = self.ki_core.search_docs({"q": "orders of a user", "refuse": False})
        self.assertNotIn("ki_contracts-", out)

    def test_limited_caller(self):
        with mock.patch.object(self.access, "contracts_open", return_value=True):
            out = self.ki_core.search_docs({"q": "orders of a user GET", "refuse": False}, {"alpha"})
            self.assertIn("qmd://ki_contracts-beta/contracts/beta-alpha.md", out)
            self.assertNotIn("qmd://ki-beta/", out)
        with mock.patch.object(self.access, "contracts_open", return_value=False):
            out = self.ki_core.search_docs({"q": "orders of a user GET", "refuse": False}, {"alpha"})
            self.assertNotIn("ki_contracts-beta", out)
            self.assertNotIn("qmd://ki-beta/", out)

    def test_docs_get(self):
        out = self.ki_core.docs_get("qmd://ki-alpha/guide/setup.md")
        self.assertIn("1: # Setup guide", out)
        self.assertEqual(self.ki_core.docs_get("qmd://ki-beta/index.md", {"alpha"}),
                         "(document not found in your projects)")
        self.assertEqual(self.ki_core.docs_get("index.md", {"alpha"}), "(document not found in your projects)")
        self.assertIn("1: # Setup guide", self.ki_core.docs_get("setup.md", {"alpha"}))

    def test_a_timed_out_search_tells_how_to_narrow_it(self):
        def slow(conn, match, limit=None):
            conn.execute("SELECT pg_sleep(5)")
        with mock.patch.dict(os.environ, {"KI_DOCS_TIMEOUT": "0.3"}), mock.patch.object(pg_docs, "bm25", slow):
            out = self.ki_core.search_docs({"q": "webhook retries", "mode": "lex"})
        self.assertIn("stopped after 0.3 s", out)
        self.assertIn("KI_DOCS_TIMEOUT", out)
        self.assertIn("fewer", out)
        self.assertNotIn("Traceback", out)
        self.assertNotIn("canceling statement", out)

    def test_dropped_words_are_named_in_the_answer(self):
        # one keyword query as written (KI_DOCS_LEX_SPLIT=off): the cap of pg_docs cuts its words
        with mock.patch.dict(os.environ, {"KI_DOCS_MAX_WORDS": "2", "KI_DOCS_LEX_SPLIT": "off"}):
            out = self.ki_core.search_docs({"q": "of the permission webhook", "mode": "lex", "refuse": False})
        self.assertIn("qmd://ki-alpha/README.md", out)
        self.assertIn("KI_DOCS_MAX_WORDS", out)
        self.assertRegex(out, r"left out[^\n]*\bof\b[^\n]*\bthe\b")

    def test_a_question_searched_word_by_word_keeps_the_word_cap(self):
        # 2026-12-22: a plain lex question is split into its words (KI_DOCS_LEX_SPLIT, the default); the
        # cap then counts the keyword lines, the longest stay, and the answer names the ones left out
        with mock.patch.dict(os.environ, {"KI_DOCS_MAX_WORDS": "2"}):
            out = self.ki_core.search_docs({"q": "port permission webhook", "mode": "lex", "refuse": False})
        self.assertIn("qmd://ki-alpha/README.md", out)
        self.assertIn("KI_DOCS_MAX_WORDS", out)
        self.assertRegex(out, r"left out: port\b")
        with mock.patch.dict(os.environ, {"KI_DOCS_MAX_WORDS": "32"}):
            out = self.ki_core.search_docs({"q": "port permission webhook", "mode": "lex", "refuse": False})
        self.assertNotIn("KI_DOCS_MAX_WORDS", out)

    def test_docs_get_reads_a_part_of_the_stored_text(self):
        # 2026-12-22: a line range, a section, the path:line a hit writes; the add-on docs-text keeps the text
        out = self.ki_core.docs_get("qmd://ki-alpha/guide/setup.md", None, {"line": 5, "lines": 1})
        self.assertIn("5: ## Configuration", out)
        self.assertNotIn("1: # Setup guide", out)
        self.assertIn("lines 5-5 of", out)
        out = self.ki_core.docs_get("qmd://ki-alpha/guide/setup.md:3", None, {"lines": 1})
        self.assertIn("3: Install with", out)
        self.assertNotIn("5: ## Configuration", out)
        out = self.ki_core.docs_get("qmd://ki-alpha/guide/setup.md", None, {"section": "Configuration"})
        self.assertIn("7: The configurations live", out)
        self.assertNotIn("3: Install with", out)

    def test_docs_get_gives_a_long_stored_document_as_an_outline(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_WHOLE_CHARS": "1000"}):
            out = self.ki_core.docs_get("qmd://ki-alpha/long.md")
            whole = self.ki_core.docs_get("qmd://ki-alpha/long.md", None, {"whole": True})
        self.assertIn("a long document", out)
        self.assertIn("1: # Long document", out)
        self.assertLess(len(out), len(whole))
        self.assertNotIn("a long document", whole)

    def test_grade_reads_postgres(self):
        out = self.ki_core.search_docs({"q": "terraform state backend workspaces"})
        self.assertIn("[not found:", out)
        self.assertIn("terraform", out)

    def test_full_mode_says_the_reranker_is_missing(self):
        with mock.patch.object(self.ki_core, "DOCS_MODE", "full"):
            out = self.ki_core.search_docs({"q": "webhook retries", "refuse": False})
        self.assertIn("reranker is not supported", out)
        self.assertIn("qmd://", out)

    def test_bm25_mode_needs_no_embedder(self):
        with mock.patch.object(self.ki_core, "DOCS_MODE", "bm25"), \
                mock.patch.object(pg_docs, "embedder", side_effect=AssertionError("no model in bm25 mode")):
            out = self.ki_core.search_docs({"q": "webhook", "refuse": False})
        self.assertIn("qmd://", out)

    def test_endpoint_down_falls_back_to_keywords(self):
        # the model of the stored vectors, at an address where nothing listens
        broken = embed_client.Embedder("http://127.0.0.1:9/v1", FakeEmbedder.model, timeout=2)
        with mock.patch.object(pg_docs, "embedder", lambda: broken):
            out = self.ki_core.search_docs({"q": "webhook retries", "refuse": False})
            self.assertIn("keyword (BM25) results below]", out)
            self.assertIn("qmd://", out)
            out = self.ki_core.search_docs({"q": "webhook retries", "mode": "vec", "refuse": False})
            self.assertIn("(docs search failed: ", out)

    def test_without_a_database_url_nothing_changes(self):
        with mock.patch.dict(os.environ, {"KI_DATABASE_URL": ""}), \
                mock.patch.object(self.ki_core.warm, "qmd", return_value=None), \
                mock.patch.object(self.ki_core, "run", return_value="(timed out)") as run:
            self.ki_core.search_docs({"q": "webhook", "refuse": False})
            self.ki_core.docs_get("x.md")
        self.assertTrue(all(c.args[0][0] == "qmd" for c in run.call_args_list))


# ================================================================================ real embeddings
def _endpoint_up() -> bool:
    if not READY or not os.environ.get("KI_EMBED_URL"):
        return False
    try:
        embed_client.from_env().embed_queries(["ping"])
        return True
    except Exception:  # noqa: BLE001
        return False


@unittest.skipUnless(_endpoint_up() and os.path.isfile(REAL_INDEX), "no embedding endpoint or no real index")
class RealVectors(unittest.TestCase):
    """A chunk vector from the endpoint equals qmd's stored vector of the same chunk (sqlite-vec blob)."""

    def stored(self, con, hash_seq: str) -> list[float]:
        import struct
        chunk, offset = con.execute("SELECT chunk_id, chunk_offset FROM vectors_vec_rowids WHERE id = ?",
                                    (hash_seq,)).fetchone()
        blob = con.execute("SELECT vectors FROM vectors_vec_vector_chunks00 WHERE rowid = ?", (chunk,)).fetchone()[0]
        return list(struct.unpack_from("<768f", blob, offset * 768 * 4))

    def test_short_chunks(self):
        con = sqlite3.connect(f"file:{REAL_INDEX}?mode=ro", uri=True)
        rows = con.execute("SELECT d.path, d.hash, c.doc FROM documents d JOIN content c ON c.hash = d.hash "
                           "JOIN content_vectors v ON v.hash = d.hash WHERE d.active = 1 AND v.total_chunks = 1 "
                           "AND length(c.doc) < 1200 ORDER BY d.path LIMIT 5").fetchall()
        e = embed_client.from_env()
        vecs = e.embed_docs([(doc, pg_docs.extract_title(doc, path)) for path, _h, doc in rows])
        for (path, h, _doc), v in zip(rows, vecs):
            w = self.stored(con, f"{h}_0")
            cos = sum(a * b for a, b in zip(v, w)) / math.sqrt(sum(a * a for a in v) * sum(b * b for b in w))
            with self.subTest(path=path):
                self.assertGreaterEqual(cos, 0.999)


if __name__ == "__main__":
    unittest.main()
