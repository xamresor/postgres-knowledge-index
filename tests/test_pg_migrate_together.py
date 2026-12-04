#!/usr/bin/env python3
"""Several server processes start at once on an empty schema (Kubernetes replicas, each runs
`pg.py migrate` before it serves). Every one must succeed, and each migration must run once.

Needs a database: KI_DATABASE_URL (see .env.pg) and psycopg; skipped without them.
"""
from __future__ import annotations

import os
import threading
import unittest

from _pgtest import READY

if READY:
    import pg


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class MigrateTogether(unittest.TestCase):
    def setUp(self):
        self.schema = f"ki_test_migrate_together_{os.getpid()}"
        self.addCleanup(self._drop)

    def _drop(self):
        db = pg.connect(schema="public")
        db.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        db.commit()
        db.close()

    def test_four_processes_migrate_one_empty_schema(self):
        n = 4
        start = threading.Barrier(n)
        errors, done = [], []

        def one():
            try:
                start.wait()
                db = pg.connect(schema=self.schema)
                try:
                    done.append(pg.migrate(db))
                finally:
                    db.close()
            except Exception as e:  # noqa: BLE001
                errors.append(f"{type(e).__name__}: {e}")
        ts = [threading.Thread(target=one) for _ in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(120)
        self.assertEqual(errors, [])
        applied = [name for names in done for name in names]
        self.assertEqual(sorted(applied), sorted(name for name, _ in pg.migrations()),
                         "each migration ran once, in one of the processes")


if __name__ == "__main__":
    unittest.main()
