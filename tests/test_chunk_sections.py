#!/usr/bin/env python3
"""Chunks by section (the default since 2026-11-28; KI_CHUNKING=qmd gives qmd's 900-token chunks back).

A chunk is one section, or a few paragraphs of it, with the heading path in front. No database needed.
"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

try:
    import pg_docs
except ImportError:      # psycopg is missing: the module cannot load
    pg_docs = None

DOC = """# Server

Intro line about the server.

## Ports

The API listens on 8790.

It can be moved with KI_HTTP_PORT.

### Proxy

Put nginx in front.

## Code

```bash
# not a heading
ki-http --port 9000

still inside the fence
```

After the fence.
"""


@unittest.skipUnless(pg_docs, "no psycopg")
class Sections(unittest.TestCase):
    def test_each_chunk_starts_with_its_heading_path(self):
        chunks = [t for t, _ in pg_docs.chunk_sections(DOC, target=80, low=0)]
        self.assertTrue(any(c.startswith("Server › Ports\n\n") and "8790" in c for c in chunks), chunks)
        self.assertTrue(any(c.startswith("Server › Ports › Proxy\n\n") and "nginx" in c for c in chunks), chunks)

    def test_a_heading_inside_a_code_fence_is_not_a_heading(self):
        chunks = [t for t, _ in pg_docs.chunk_sections(DOC, target=80, low=0)]
        fence = [c for c in chunks if "ki-http --port 9000" in c]
        self.assertEqual(len(fence), 1)
        self.assertIn("# not a heading", fence[0])
        self.assertIn("still inside the fence", fence[0])     # the blank line did not split the fence
        self.assertTrue(fence[0].startswith("Server › Code\n\n"))

    def test_paragraphs_of_a_section_are_packed_up_to_the_target(self):
        one = [t for t, _ in pg_docs.chunk_sections(DOC, target=1200, low=0) if t.startswith("Server › Ports\n")]
        self.assertEqual(len(one), 1)
        self.assertIn("8790", one[0])
        self.assertIn("KI_HTTP_PORT", one[0])
        two = [t for t, _ in pg_docs.chunk_sections(DOC, target=30, low=0) if t.startswith("Server › Ports\n")]
        self.assertEqual(len(two), 2)

    def test_a_short_section_joins_the_chunk_before_it(self):
        chunks = [t for t, _ in pg_docs.chunk_sections(DOC, target=1200, low=200)]
        proxy = [c for c in chunks if "nginx" in c]
        self.assertEqual(len(proxy), 1)
        self.assertIn("8790", proxy[0])            # joined to the Ports chunk
        self.assertIn("Proxy", proxy[0])           # and its own heading is kept in the text

    def test_a_long_table_is_cut_by_rows_and_keeps_its_header(self):
        rows = "\n".join(f"| KI_VAR_{i} | value {i} | what variable {i} does |" for i in range(60))
        doc = f"# Config\n\n| Variable | Default | Description |\n|---|---|---|\n{rows}\n"
        chunks = [t for t, _ in pg_docs.chunk_sections(doc, target=400, low=0)]
        self.assertGreater(len(chunks), 3)
        for c in chunks:
            self.assertIn("| Variable | Default | Description |\n|---|---|---|", c)
            self.assertLessEqual(len(c), 400 + 120)
        self.assertEqual(sum(c.count("| KI_VAR_") for c in chunks), 60)     # every row once

    def test_all_text_is_kept_and_positions_grow(self):
        chunks = pg_docs.chunk_sections(DOC, target=80, low=0)
        joined = "\n".join(t for t, _ in chunks)
        for piece in ("Intro line", "8790", "KI_HTTP_PORT", "nginx", "ki-http --port 9000", "After the fence."):
            self.assertIn(piece, joined)
        positions = [p for _, p in chunks]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(DOC[positions[0]:].lstrip()[:5], "Intro")

    def test_a_document_without_headings_or_text_still_gives_a_chunk(self):
        self.assertEqual(pg_docs.chunk_sections("just one line"), [("just one line", 0)])
        self.assertEqual(len(pg_docs.chunk_sections("# Only a title\n")), 1)
        self.assertEqual(len(pg_docs.chunk_sections("")), 1)


@unittest.skipIf(pg_docs is None, "psycopg is missing")
class Default(unittest.TestCase):
    def _env(self, value):
        env = {k: v for k, v in os.environ.items() if k != "KI_CHUNKING"}
        if value is not None:
            env["KI_CHUNKING"] = value
        return mock.patch.dict(os.environ, env, clear=True)

    def test_sections_is_the_default(self):
        with self._env(None):
            self.assertEqual(pg_docs.embedding_chunks(DOC), pg_docs.chunk_sections(DOC))
        with self._env("sections"):
            self.assertEqual(pg_docs.embedding_chunks(DOC), pg_docs.chunk_sections(DOC))

    def test_qmd_brings_the_old_chunks_back(self):
        with self._env("qmd"):
            self.assertEqual(pg_docs.embedding_chunks(DOC), pg_docs.chunk_for_embedding(DOC))
        with self._env("QMD"):
            self.assertEqual(pg_docs.embedding_chunks(DOC), pg_docs.chunk_for_embedding(DOC))
        self.assertNotEqual(pg_docs.chunk_sections(DOC), pg_docs.chunk_for_embedding(DOC))


if __name__ == "__main__":
    unittest.main()
