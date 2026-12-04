#!/usr/bin/env python3
"""Access from the git host in Postgres mode: the snapshot is the row `host_access` of state_kv, not a file,
and a permission check reads it like the file (bin/host_access.py)."""
from __future__ import annotations

import io
import os
import tempfile
import threading
import time
from unittest import mock

from _pgtest import PgCase

import host_access


class SnapshotInPostgres(PgCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"KI_HOME": self.tmp.name, "KI_HOST_ACCESS": "on"})
        env.start()
        self.addCleanup(env.stop)
        import pg
        import pg_state
        schema = mock.patch.object(pg, "SCHEMA", self.schema)   # pg_state reads the schema from pg.SCHEMA
        schema.start()
        self.addCleanup(schema.stop)
        pg_state._down.update(until=0.0, why="")
        self.db.execute("DELETE FROM state_kv WHERE key = %s", (host_access.KV_KEY,))   # each test starts empty
        self.db.commit()
        host_access.forget()
        self.addCleanup(host_access.forget)

    def test_the_snapshot_is_a_row_and_no_file(self):
        now = time.time()
        snap = {"version": 1, "ran": now, "projects": {"api": {
            "kind": "github", "host": "github.com", "path": "acme/api", "public": False, "gone": False,
            "members": [{"logins": ["octocat"]}], "ok": now, "tried": now, "error": ""}}}
        self.assertIsNone(host_access.current())                      # none yet: no host grant
        host_access.write_snapshot(snap)
        self.assertFalse(os.path.exists(host_access.snapshot_path()))
        self.assertEqual(host_access.read_snapshot(), snap)
        host_access.forget()
        self.assertEqual(host_access.effective([], "ann@example.com", ["github:octocat"], ["api", "web"]), ["api"])
        os.environ["KI_HOST_ACCESS_MODE"] = "host-only"
        self.assertEqual(host_access.effective("*", "bob@example.com", [], ["api", "web"]), ["web"])

    def test_a_run_waits_for_a_run_of_another_replica(self):
        """Two replicas have two disks: a file lock would not keep them apart, the database lock does."""
        import pg
        cfg = os.path.join(self.tmp.name, "ki.projects.toml")
        synced = os.path.join(self.tmp.name, "synced-projects.json")
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("")
        other = pg.connect(schema=self.schema)
        other.autocommit = True
        self.addCleanup(other.close)
        other.execute("SELECT pg_advisory_lock(hashtext(%s || current_schema()))", (host_access.PG_LOCK,))
        done = threading.Event()

        def go():
            host_access.run(cfg, synced, env=dict(os.environ), out=io.StringIO(), events=lambda *a: None)
            done.set()
        threading.Thread(target=go, daemon=True).start()
        self.assertFalse(done.wait(1.0))                     # the other replica holds the lock
        other.execute("SELECT pg_advisory_unlock(hashtext(%s || current_schema()))", (host_access.PG_LOCK,))
        self.assertTrue(done.wait(10))
        self.assertTrue(host_access.read_snapshot()["ran"])
