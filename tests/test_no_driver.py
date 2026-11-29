#!/usr/bin/env python3
"""KI_DATABASE_URL set but no psycopg: every entry point stops with a clear error.

Before 2026-11-27 the servers then served the file backend without a word (`pg_backend.on()` is False
without psycopg): a unit started with the system python3 looked healthy and answered from stale files.
An unreachable database at start is a different case and keeps its behaviour: the servers start, a tool
call answers an error text and the state modules count an outage (see the last test).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

from _kitest import BIN

ROOT = os.path.dirname(BIN)
DOWN = "postgresql://nobody@127.0.0.1:1/nothing"     # nothing listens on port 1


class NoDriver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # A python3 that cannot import psycopg: the interpreter without its site-packages.
        self.plain = os.path.join(self.tmp.name, "python3")
        with open(self.plain, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
        os.chmod(self.plain, 0o755)
        self.assertNotEqual(subprocess.run([self.plain, "-c", "import psycopg"], capture_output=True).returncode, 0)
        self.env = {**os.environ, "KI_DATABASE_URL": DOWN, "KI_HOME": os.path.join(self.tmp.name, "home"),
                    "KI_PG_PYTHON": self.plain,
                    "PATH": self.tmp.name + os.pathsep + os.environ.get("PATH", "")}

    def run_bin(self, args, stdin=""):
        try:
            return subprocess.run(args, env=self.env, input=stdin, capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            self.fail(f"{args[1:2]} kept running (it serves instead of stopping)")

    def assert_stops(self, p, program):
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn(f"{program}: ", p.stderr)
        self.assertIn("psycopg", p.stderr)
        self.assertIn("KI_DATABASE_URL", p.stderr)
        self.assertNotIn(DOWN, p.stderr)                 # the connection string is never printed

    def test_ki_api_stops(self):
        self.assert_stops(self.run_bin([self.plain, os.path.join(BIN, "ki-api"), "--port", "0"]), "ki-api")

    def test_ki_http_stops(self):
        self.assert_stops(self.run_bin([self.plain, os.path.join(BIN, "ki-http")]), "ki-http")

    def test_ki_mcp_stops(self):
        init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
        self.assert_stops(self.run_bin([self.plain, os.path.join(BIN, "ki-mcp")], stdin=init), "ki-mcp")

    def test_bin_ki_stops(self):
        self.assert_stops(self.run_bin(["bash", os.path.join(BIN, "ki"), "--version"]), "ki")

    def test_ki_refresh_stops(self):
        self.assert_stops(self.run_bin(["bash", os.path.join(BIN, "ki-refresh")]), "ki-refresh")

    def test_without_the_variable_nothing_changes(self):
        env = {k: v for k, v in self.env.items() if k != "KI_DATABASE_URL"}
        p = subprocess.run(["bash", os.path.join(BIN, "ki"), "--version"], env=env, capture_output=True,
                           text=True, timeout=20)
        self.assertEqual(p.returncode, 0, p.stderr)


@unittest.skipUnless(subprocess.run([sys.executable, "-c", "import psycopg"], capture_output=True).returncode == 0,
                     "psycopg is not installed in this interpreter")
class DatabaseDownAtStart(unittest.TestCase):
    """The driver is there, the database does not answer: the server starts and answers an error per
    call (today's behaviour, kept on purpose: the database may come back without a restart)."""

    def test_ki_mcp_starts_and_a_tool_call_is_an_error_answer(self):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "graph_explain", "arguments": {"symbol": "Rental"}}}]
        env = {**os.environ, "KI_DATABASE_URL": DOWN, "PGCONNECT_TIMEOUT": "2"}
        p = subprocess.run([sys.executable, os.path.join(BIN, "ki-mcp")], env=env, capture_output=True, text=True,
                           input="".join(json.dumps(m) + "\n" for m in msgs), timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        answers = {a["id"]: a for a in map(json.loads, p.stdout.splitlines())}
        self.assertIn("serverInfo", answers[1]["result"])
        self.assertTrue(answers[2]["result"]["isError"])
        self.assertNotIn(DOWN, p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
