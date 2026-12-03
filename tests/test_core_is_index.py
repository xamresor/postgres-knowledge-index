#!/usr/bin/env python3
"""The core is an index, nothing more (CONTRIBUTING.md, hard rule of 2026-11-28).

Publish the demo fixture (graph, routes, contracts, docs, code) into Postgres with NO add-ons, read every
text, jsonb and array column of every table in the schema, and check that no line of 30 or more
characters of a source or doc file of the fixture is in any value. The same build with the add-ons
`code-grep` and `docs-text` on must hold such lines: that proves the check can see a leak.

A failure names the table and column, and the line. Needs a database (KI_DATABASE_URL); skipped without.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from _pgtest import ROOT, PgCase

DEMO = os.path.join(ROOT, "examples", "demo")
SRC = os.path.join(DEMO, "src")
MIN_LINE = 30
TEXT_TYPES = ("text", "character varying", "jsonb", "json", "ARRAY", "tsvector")


def fixture_lines() -> dict[str, str]:
    """Every stripped line of MIN_LINE+ characters of a file under the demo src/ -> the file it is from."""
    out: dict[str, str] = {}
    for root, _dirs, files in os.walk(SRC):
        for f in files:
            path = os.path.join(root, f)
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh.read().splitlines():
                    line = line.strip()
                    if len(line) >= MIN_LINE:
                        out.setdefault(line, os.path.relpath(path, SRC))
    return out


class CoreIsIndex(PgCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not shutil.which("php"):
            raise unittest.SkipTest("php is needed for the demo route table")
        cls.tmp = tempfile.mkdtemp()
        cls.lines = fixture_lines()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)
        super().tearDownClass()

    def build(self, addons: str) -> None:
        import contracts
        import pg
        import pg_docs
        import pg_publish
        pg.migrate(self.db)
        out = os.path.join(self.tmp, "out")
        os.makedirs(out, exist_ok=True)
        graph = os.path.join(DEMO, "graphify-out", "graph.json")
        routes = subprocess.run(["php", "artisan", "route:list", "--json"], cwd=os.path.join(SRC, "shop-api"),
                                capture_output=True, text=True, check=True).stdout
        rfile = os.path.join(out, "routes.shop-api.json")
        with open(rfile, "w") as f:
            f.write(routes)
        with open(graph, encoding="utf-8") as f:
            g = json.load(f)
        rows = contracts.build_contracts(g, {"shop-api": json.loads(routes)})
        conns = contracts.build_connections({"shop-api": os.path.join(SRC, "shop-api", "docs")}, rows)
        for name, data in (("contracts.json", rows), ("connections.json", conns), ("problems.json", [])):
            with open(os.path.join(out, name), "w") as f:
                json.dump(data, f)
        stage = os.path.join(self.tmp, "stage")
        shutil.rmtree(stage, ignore_errors=True)
        shutil.copytree(os.path.join(SRC, "shop-api", "docs"), os.path.join(stage, "shop-api"))
        with mock.patch.dict(os.environ, {"KI_ADDONS": addons}):
            pg_publish.publish(self.db, graph=graph, out=out, routes={"shop-api": rfile},
                               repos={p: os.path.join(SRC, p) for p in ("shop-api", "shop-web")})
            pg_docs.sync_stage(self.db, stage)

    def leaks(self) -> list[tuple[str, str, str, str]]:
        """(table, column, source file, line) of every fixture line found in a stored value."""
        db = self.db
        cols = db.execute(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = %s "
            "AND data_type = ANY(%s) ORDER BY 1, 2", (self.schema, list(TEXT_TYPES))).fetchall()
        found = []
        for table, col in cols:
            seen = set()
            for (value,) in db.execute(f'SELECT "{col}"::text FROM "{table}"').fetchall():
                if not value:
                    continue
                for line, src in self.lines.items():
                    if line in seen:
                        continue
                    # a jsonb value shows a line escaped; look for both forms
                    if line in value or json.dumps(line)[1:-1] in value:
                        seen.add(line)
                        found.append((table, col, src, line))
        db.rollback()
        return found

    def test_no_text_without_add_ons(self):
        self.build("none")
        found = self.leaks()
        self.assertEqual(found, [], "the core keeps text:\n" + "\n".join(
            f"  {t}.{c}  <- {s}: {l[:80]}" for t, c, s, l in found))

    def test_the_check_sees_text_with_the_add_ons(self):
        self.build("code-grep,docs-text")
        tables = {(t, c) for t, c, _s, _l in self.leaks()}
        self.assertIn(("code_files", "content"), tables)
        self.assertIn(("doc_content", "doc"), tables)

    def test_switching_off_and_rebuilding_removes_the_text(self):
        self.build("code-grep,docs-text")
        self.assertTrue(self.leaks())
        self.build("none")
        self.assertEqual(self.leaks(), [])
        empty = self.db.execute("SELECT count(*) FROM doc_postings WHERE cardinality(pos) > 0").fetchone()[0]
        self.assertEqual(empty, 0)
        self.build("docs-text")      # on again: the text and positions come back
        n = self.db.execute("SELECT count(*) FROM doc_content WHERE doc <> ''").fetchone()[0]
        p = self.db.execute("SELECT count(*) FROM doc_postings WHERE cardinality(pos) > 0").fetchone()[0]
        self.db.rollback()
        self.assertGreater(n, 0)
        self.assertGreater(p, 0)


if __name__ == "__main__":
    unittest.main()
