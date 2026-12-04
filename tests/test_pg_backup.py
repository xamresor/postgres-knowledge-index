#!/usr/bin/env python3
"""Backup and restore, as docs/backup.md describes it: pg_dump of the KI's schema, pg_restore into an empty
schema of that name, and the restored KI answers as before.

The test publishes the fixture graph of test_pg_tools (graph, contracts, routes) and some server state
(a user, a setting, a registered sign-in client, a counter) into a schema of its own, then:

  1. asks the tools and takes a fingerprint of every table (rows, an md5 of the rows, the sequences);
  2. `pg_dump --format=custom --schema=<schema>`;
  3. renames the schema away and checks that the tools no longer answer the same (so step 5 cannot pass
     from a cache);
  4. `pg_restore --no-owner` into the same database: the schema comes back from the file;
  5. asks the same tools: the answers and the fingerprints equal step 1.

`make backup-test` runs only this module. Needs a database (KI_DATABASE_URL, see .env.pg), psycopg,
graphify's interpreter, and pg_dump / pg_restore of at least the server's major version (KI_PG_DUMP and
KI_PG_RESTORE name other ones). Skipped without them.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest

from _pgtest import READY

if READY:
    import pg_backend
    import pg_state
    import test_pg_tools as pgt
    import warm
    from psycopg.types.json import Jsonb
    Base = pgt._Tools
else:  # the class below still needs a base
    Base = unittest.TestCase

PG_DUMP = os.environ.get("KI_PG_DUMP", "pg_dump")
PG_RESTORE = os.environ.get("KI_PG_RESTORE", "pg_restore")

CALLS = [
    ("graph_explain", {"symbol": "AuthService"}),
    ("graph_affected", {"symbol": "UserRepo"}),
    ("graph_path", {"from": "LoginPage", "to": "User"}),
    ("contracts_search", {"query": "POST login"}),
    ("repo_map", {"project": "api"}),
]


def _major(text: str) -> int:
    m = re.search(r"(\d+)(?:\.\d+)?", text)
    return int(m.group(1)) if m else 0


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class DumpAndRestore(Base):
    graph = pgt.fixture() if READY else {}

    def setUp(self):
        for tool in (PG_DUMP, PG_RESTORE):
            if not shutil.which(tool):
                self.skipTest(f"{tool} is not installed (the Postgres client; KI_PG_DUMP / KI_PG_RESTORE)")
        server = int(self.db.execute("SHOW server_version_num").fetchone()[0]) // 10000
        self.db.rollback()
        for tool in (PG_DUMP, PG_RESTORE):
            client = _major(subprocess.run([tool, "--version"], capture_output=True, text=True).stdout)
            if client < server:
                self.skipTest(f"{tool} {client} is older than the server {server}: install the client of "
                              f"version {server} or newer")
        import pg
        old = pg.SCHEMA                    # bin/pg_state.py connects to pg.SCHEMA, read once at import
        pg.SCHEMA = self.schema
        self.addCleanup(setattr, pg, "SCHEMA", old)
        pg_state.drop_connections()
        super().setUp()
        self.url = os.environ["KI_DATABASE_URL"]
        self.moved = f"{self.schema}_old"
        self.addCleanup(self._drop_moved)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _drop_moved(self):
        self.db.rollback()
        self.db.execute(f'DROP SCHEMA IF EXISTS "{self.moved}" CASCADE')
        self.db.commit()

    def _fresh(self):
        """Forget every cache and connection: the next answer reads the database."""
        pg_backend.reset()
        pg_state.drop_connections()
        if warm._graph is not None:
            warm._graph.kill()
            warm._graph = None

    def answers(self) -> list[str]:
        self._fresh()
        out = []
        for tool, args in CALLS:
            try:
                text = pgt.ki_core.call_tool(tool, dict(args), None)
            except Exception as e:  # noqa: BLE001 — step 3 expects errors: the schema is gone
                text = f"{type(e).__name__}: {e}"
            out.append(re.sub(r'cursor: "c_[A-Za-z0-9_-]+"', 'cursor: "c_*"', text))
        return out

    def fingerprint(self, schema: str) -> dict:
        """table -> (rows, md5 of the sorted rows); sequence -> its last value."""
        db = self.db
        tables = [r[0] for r in db.execute("SELECT tablename FROM pg_tables WHERE schemaname = %s ORDER BY 1",
                                           (schema,))]
        out = {}
        for t in tables:
            out[t] = db.execute(f'SELECT count(*), md5(coalesce(string_agg(x::text, chr(10) ORDER BY x::text), \'\')) '
                                f'FROM "{schema}"."{t}" x').fetchone()
        for (seq,) in db.execute("SELECT sequencename FROM pg_sequences WHERE schemaname = %s", (schema,)).fetchall():
            out[f"seq:{seq}"] = db.execute(f'SELECT last_value FROM "{schema}"."{seq}"').fetchone()
        db.rollback()
        return out

    def add_state(self):
        with pg_state.session() as db:
            db.execute("INSERT INTO users (name, rec) VALUES ('ann', %s)",
                       (Jsonb({"projects": ["api"], "tokens": {"t1": {"hash": "0" * 64}}}),))
            db.execute("INSERT INTO settings (key, value) VALUES ('contracts', 'own')")
            db.execute("INSERT INTO oauth_clients (client_id, data) VALUES ('c1', %s)",
                       (Jsonb({"redirect_uris": ["http://127.0.0.1:1/cb"]}),))
            pg_state.kv_add("code_lines:ann:2026-12-03", 42)
            pg_state.log_line("builds", "2026-12-03 10:00:00 build exit=0")

    def run_tool(self, *args: str) -> None:
        p = subprocess.run(list(args), capture_output=True, text=True, timeout=300)
        # the connection string holds the password: never print the command, only what the tool said
        self.assertEqual(p.returncode, 0, f"{args[0]} failed: {p.stderr[-2000:]}")

    def test_a_dump_restores_into_an_empty_schema_and_answers_the_same(self):
        self.add_state()
        before, prints = self.answers(), self.fingerprint(self.schema)
        self.assertTrue(any("UserRepo" in a for a in before), before)
        self.assertEqual(prints["users"][0], 1)

        dump = os.path.join(self.tmp.name, "ki.dump")
        self.run_tool(PG_DUMP, "--format=custom", "--no-owner", f"--schema={self.schema}", f"--file={dump}",
                      f"--dbname={self.url}")

        self.db.execute(f'ALTER SCHEMA "{self.schema}" RENAME TO "{self.moved}"')
        self.db.commit()
        gone = self.answers()
        self.assertNotEqual(gone, before, "with the schema gone the tools must not answer from a cache")

        self.db.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')  # a connect may have made it empty
        self.db.commit()
        self.run_tool(PG_RESTORE, "--no-owner", "--exit-on-error", f"--dbname={self.url}", dump)

        self.assertEqual(self.answers(), before)
        self.assertEqual(self.fingerprint(self.schema), self.fingerprint(self.moved))
        self.assertEqual(self.fingerprint(self.schema), prints)


if __name__ == "__main__":
    unittest.main()
