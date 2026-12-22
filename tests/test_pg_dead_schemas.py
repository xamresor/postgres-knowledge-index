#!/usr/bin/env python3
"""The clean-up at the start of tests/run_all.py: schemas of test processes that have ended are dropped, the one
of a living process stays. Which names count as dead: tests/test_test_guard.py. Skipped without a database."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest

import _kitest  # noqa: F401  (bin/ on the path)
from _pgtest import PgCase

import run_all


class DeadSchemas(PgCase):
    def exists(self, schema: str) -> bool:
        found = self.db.execute("SELECT to_regnamespace(%s) IS NOT NULL", (schema,)).fetchone()[0]
        self.db.rollback()
        return found

    def test_the_schema_of_an_ended_process_goes_and_ours_stays(self):
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()
        dead = f"ki_test_dead_{ended.pid}"
        self.db.execute(f"CREATE SCHEMA {dead}")
        self.db.execute(f"CREATE TABLE {dead}.t (a int)")
        self.db.commit()
        self.assertIn(dead, run_all.drop_dead_schemas(os.environ["KI_DATABASE_URL"]))
        self.assertFalse(self.exists(dead))
        self.assertTrue(self.exists(self.schema))

    def test_a_database_of_another_machine_is_left_alone(self):
        """Its processes are not ours, so a pid says nothing. The name does not resolve: a connection would fail."""
        self.assertEqual(run_all.drop_dead_schemas("postgresql://ki@db.example.invalid/ki"), [])


if __name__ == "__main__":
    unittest.main()
