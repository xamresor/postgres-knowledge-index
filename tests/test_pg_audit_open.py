#!/usr/bin/env python3
"""Open items of the security audit 2026-11-26 that need Postgres.

Item 10: a user changed or revoked through another process (or the command line) holds on this process
at once, not after the 60 seconds of the verdict cache. Needs KI_DATABASE_URL (see .env.pg)."""
from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)
from test_oauth import ki_http
from test_pg_state import SKIP, InSchema, empty_tables

import ki_core

_spec = importlib.util.spec_from_file_location(
    "ki_plugin_users_open", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                         "contrib", "users", "plugin.py"))
users = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(users)


@SKIP
class RevokeAcrossProcesses(InSchema, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self.tmp.name, "users.json")
        self.mine, self.theirs = users.Store(path), users.Store(path)   # two processes, one table
        self.key = self.mine.add("ann", ["api"])
        plugin = mock.Mock(spec=["permissions", "revision"])
        plugin.permissions = lambda token, projects, core: self.mine.permissions(token, projects)
        plugin.revision = users.revision
        self.auth = ki_http.Authenticator(url="http://127.0.0.1:1/local/permissions")
        self.auth.access = plugin
        p = mock.patch.object(ki_http, "is_self_url", lambda url: True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(ki_core, "PROJECTS", {"api": "/x"})
        p.start()
        self.addCleanup(p.stop)

    def test_a_revoke_through_another_process_holds_before_the_cache_runs_out(self):
        with mock.patch.object(ki_http, "REV_CHECK_SECONDS", 0):
            self.assertEqual(self.auth.check(f"Bearer {self.key}").user["name"], "ann")   # cached for 60 s
            self.theirs.revoke("ann")                                           # the other process
            with self.assertRaises(ki_http.AuthError) as e:
                self.auth.check(f"Bearer {self.key}")
        self.assertEqual(e.exception.status, 401)

    def test_the_cache_still_answers_while_nothing_changed(self):
        with mock.patch.object(ki_http, "REV_CHECK_SECONDS", 0):
            self.auth.check(f"Bearer {self.key}")        # the first use notes last_used: the counter moves once
            self.auth.check(f"Bearer {self.key}")
            before = self.auth.upstream_calls
            self.auth.check(f"Bearer {self.key}")
            self.auth.check(f"Bearer {self.key}")
        self.assertEqual(self.auth.upstream_calls, before)


if __name__ == "__main__":
    unittest.main()
