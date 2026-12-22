#!/usr/bin/env python3
"""bin/privacy.py with Postgres: the retention prunes the usage tables and the code alerts in state_kv, and the
export and erase of one person reach every store, the OAuth rows and the imported totals."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from _kitest import BIN
from test_pg_state import READY, InSchema, table

if READY:
    import pg_state
    import settings
    import usage
    from psycopg.types.json import Jsonb

DAY = 86400
SKIP = unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")


def stamp(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts))


@SKIP
class PgRetention(InSchema, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"KI_HOME": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        for name in ("KI_RETENTION_DAYS", "KI_RETENTION_ARGS_DAYS"):
            os.environ.pop(name, None)
        self.path = os.path.join(self.tmp.name, "logs", "usage.json")

    @staticmethod
    def call(store, ts, user, arg):
        with pg_state.session() as db:
            db.execute('INSERT INTO usage_calls (store, ts, tool, "user", project, ok, seconds, arg) '
                       "VALUES (%s, %s, 'search', %s, 'all', true, 0.1, %s)", (store, ts, user, arg))

    @staticmethod
    def event(store, ts, user):
        with pg_state.session() as db:
            db.execute('INSERT INTO usage_events (store, ts, "user", action, detail) VALUES (%s, %s, %s, %s, %s)',
                       (store, ts, user, "sign-in", "d"))

    def test_pruning_in_postgres(self):
        now = time.time()
        self.call("usage", now - 20 * DAY, "ann", "too old")
        self.call("usage", now - 5 * DAY, "ann", "old question")
        self.call("usage", now - DAY, "bob", "fresh")
        self.event("usage", now - 20 * DAY, "ann")
        self.event("usage", now - DAY, "bob")
        with pg_state.session() as db:
            db.execute("INSERT INTO usage_legacy (store, snapshot) VALUES ('usage', %s)",
                       (Jsonb({"days": {"2025-01-02": {"search": 1}}, "users": {"ann": {"search": 1}},
                               "args": {"search": {"x": 1}}, "tools": {"search": {"calls": 1}}}),))
        pg_state.kv_set("code_alerts", json.dumps([f"{stamp(now - 40 * DAY)} user ann opened 300 x",
                                                   f"{stamp(now - DAY)} user bob opened 300 y"]))
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "10", "KI_RETENTION_ARGS_DAYS": "3"}):
            settings._cache.clear()
            u = usage.Usage(self.path)          # the start prunes
        self.assertEqual(type(u).__name__, "PgUsage")
        self.assertEqual(sorted(table('SELECT "user", arg FROM usage_calls')), [("ann", ""), ("bob", "fresh")])
        self.assertEqual(table('SELECT "user" FROM usage_events'), [("bob",)])
        snap = table("SELECT snapshot FROM usage_legacy")[0][0]
        self.assertEqual((snap["users"], snap["args"], snap["tools"]), ({}, {}, {"search": {"calls": 1}}))
        self.assertEqual([x.split()[3] for x in json.loads(pg_state.kv_get("code_alerts"))], ["bob"])

    def test_zero_keeps_everything(self):
        self.call("usage", time.time() - 900 * DAY, "ann", "x")
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "0"}):
            usage.Usage(self.path)
        self.assertEqual(len(table("SELECT 1 FROM usage_calls")), 1)

    def fill(self):
        now = time.time()
        self.call("usage", now - 60, "Ann", "payout job")
        self.call("usage-local", now - 50, "ann", "local question")
        self.call("usage", now - 40, "bob", "refund")
        self.event("usage", now - 30, "ann")
        self.event("usage", now - 20, "bob")
        with pg_state.session() as db:
            db.execute("INSERT INTO usage_legacy (store, snapshot) VALUES ('usage', %s)",
                       (Jsonb({"users": {"ann": {"search": 2}, "bob": {"search": 1}}}),))
            for kind, key, user in (("refresh", "r1", "ann"), ("access", "a1", "ann"), ("spent", "s1", "ann"),
                                    ("refresh", "r2", "bob")):
                db.execute("INSERT INTO oauth_tokens (kind, key, data) VALUES (%s, %s, %s)",
                           (kind, key, Jsonb({"user": user, "client_id": "c1", "tid": "t", "sealed": "secret",
                                              "exp": now + 100, "when": now})))
            db.execute("INSERT INTO oauth_clients (client_id, data) VALUES ('c1', %s)",
                       (Jsonb({"client_name": "Claude Code", "users": {"ann": int(now), "bob": int(now)}}),))
        pg_state.kv_set("code_alerts", json.dumps([f"{stamp(now)} user ann opened 300 x",
                                                   f"{stamp(now)} user bob opened 300 y"]))

    def test_export_and_erase_in_postgres(self):
        import privacy
        self.fill()
        out = subprocess.run([sys.executable, os.path.join(BIN, "privacy.py"), "export", "--user", "ann"],
                             capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual(sorted((c["store"], c["argument"]) for c in data["tool_calls"]),
                         [("usage", "payout job"), ("usage-local", "local question")])
        self.assertEqual(len(data["audit_events"]), 1)
        self.assertEqual(len(data["code_alerts"]), 1)
        self.assertEqual(len(data["oauth_tokens"]), 3)
        self.assertEqual(data["oauth_sign_ins"][0]["client_name"], "Claude Code")
        self.assertEqual(data["usage_totals_before_sqlite"][0]["calls_per_tool"], {"ann": {"search": 2}})
        self.assertNotIn("secret", out.stdout)
        self.assertNotIn("bob", out.stdout)

        n = privacy.erase("ann")
        self.assertEqual((n["tool_calls"], n["audit_events"], n["oauth_tokens"], n["oauth_sign_ins"],
                          n["code_alerts"], n["usage_totals_before_sqlite"]), (2, 1, 3, 1, 1, 1))
        self.assertEqual(table('SELECT "user" FROM usage_calls'), [("bob",)])
        self.assertEqual(table("SELECT data->'users' FROM oauth_clients")[0][0].keys(), {"bob"})
        self.assertEqual(table("SELECT data->>'user' FROM oauth_tokens"), [("bob",)])
        left = privacy.export("ann")
        for key in ("tool_calls", "audit_events", "code_alerts", "oauth_tokens", "oauth_sign_ins",
                    "usage_totals_before_sqlite"):
            self.assertEqual(left[key], [], key)
        self.assertEqual(len(privacy.export("bob")["tool_calls"]), 1)

    def test_admin_actions_that_name_the_account_in_postgres(self):
        import privacy
        with pg_state.session() as db:
            for i, (user, action, detail) in enumerate((("boss", "user save", "Ann"), ("boss", "setting", "ann"),
                                                        ("boss", "user add", "anna"))):
                db.execute('INSERT INTO usage_events (store, ts, "user", action, detail) VALUES (%s, %s, %s, %s, %s)',
                           ("usage", time.time() + i, user, action, detail))
        self.assertEqual([(e["action"], e["account"]) for e in privacy.export("ann")["admin_actions_on_account"]],
                         [("user save", "Ann")])
        self.assertEqual(privacy.erase("ann")["names_in_admin_actions"], 1)
        self.assertEqual(table("SELECT detail FROM usage_events ORDER BY ts"), [("[erased]",), ("ann",), ("anna",)])

    def test_a_failing_stage_is_named_and_the_rest_still_runs(self):
        import privacy
        self.fill()
        os.makedirs(privacy.alerts_file(), exist_ok=True)     # an alert log that exists but cannot be read
        n = privacy.erase("ann")
        self.assertEqual((n["tool_calls"], n["oauth_tokens"]), (2, 3))     # the database part is done
        self.assertIn("code-alerts.log", " ".join(n["errors"]))
        self.assertEqual(n["code_alerts"], 1)                               # the alerts in the database
        self.assertEqual([x.split()[3] for x in json.loads(pg_state.kv_get("code_alerts"))], ["bob"])
        os.rmdir(privacy.alerts_file())
        pg_state.kv_set("code_alerts", "{not json")
        out = subprocess.run([sys.executable, os.path.join(BIN, "privacy.py"), "export", "--user", "bob"],
                             capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("code alerts", out.stderr)
        self.assertNotIn("Traceback", out.stderr)

    def test_a_database_error_fails_the_erase_and_the_files_are_still_cleaned(self):
        import privacy
        self.fill()
        stale = os.path.join(self.tmp.name, "logs", "usage-old.json.imported")
        os.makedirs(os.path.dirname(stale), exist_ok=True)
        with open(stale, "w") as f:
            f.write("{}")
        with mock.patch.object(privacy, "_erase_pg", side_effect=RuntimeError("connection lost")):
            n = privacy.erase("ann")
        self.assertIn("connection lost", " ".join(n["errors"]))
        self.assertEqual((n["tool_calls"], n["imported_usage_files"]), (0, 1))

    def test_erase_waits_for_a_retention_that_changes_the_imported_totals(self):
        """The retention of a server rewrites the imported totals while the erase runs: the erase waits for it
        and takes the name out of the new snapshot, so the count it reports is true."""
        import threading
        import pg
        import privacy
        with pg_state.session() as db:
            db.execute("INSERT INTO usage_legacy (store, snapshot) VALUES ('usage', %s)",
                       (Jsonb({"users": {"ann": {"search": 2}}, "args": {"search": {"x": 1}}}),))
        other = pg.connect(schema=pg.SCHEMA)
        self.addCleanup(other.close)
        other.execute("SELECT snapshot FROM usage_legacy FOR UPDATE")    # a retention run holds the rows
        other.execute("UPDATE usage_legacy SET snapshot = %s",
                      (Jsonb({"users": {"ann": {"search": 2}}, "args": {}}),))
        got: dict = {}
        t = threading.Thread(target=lambda: got.update(privacy.erase("ann")))
        t.start()
        time.sleep(0.5)
        other.commit()
        t.join(30)
        self.assertEqual(got.get("usage_totals_before_sqlite"), 1)
        self.assertEqual(table("SELECT snapshot FROM usage_legacy")[0][0], {"users": {}, "args": {}})

    def test_a_sign_in_during_the_erase_is_kept(self):
        """A sign-in of another person lands on the client row while the erase runs (bin/oauth.py
        _touch_client_pg, one UPDATE): the erase waits for it and does not write an older copy over it."""
        import threading
        import pg
        import privacy
        now = int(time.time())
        with pg_state.session() as db:
            db.execute("INSERT INTO oauth_clients (client_id, data) VALUES ('c1', %s)",
                       (Jsonb({"client_name": "Claude Code", "users": {"ann": now, "bob": now}}),))
        other = pg.connect(schema=pg.SCHEMA)
        self.addCleanup(other.close)
        other.execute("UPDATE oauth_clients SET data = jsonb_set(data, '{users}', data->'users' || "
                      "jsonb_build_object('carl', %s::bigint)) WHERE client_id = 'c1'", (now,))
        got: dict = {}
        t = threading.Thread(target=lambda: got.update(privacy.erase("ann")))
        t.start()
        time.sleep(0.5)
        other.commit()
        t.join(30)
        self.assertEqual(got.get("oauth_sign_ins"), 1)
        self.assertEqual(table("SELECT data->'users' FROM oauth_clients")[0][0].keys(), {"bob", "carl"})

    def test_an_alert_during_a_rewrite_is_kept(self):
        import threading
        import code_guard
        import privacy
        entered, go = threading.Event(), threading.Event()

        def keep(line):
            entered.set()
            go.wait(5)
            return "ann" not in line
        pg_state.kv_set("code_alerts", json.dumps([f"{stamp(time.time())} user ann opened 300 x"]))
        t = threading.Thread(target=privacy._rewrite_alerts, args=(keep,))
        t.start()
        self.assertTrue(entered.wait(5))
        w = threading.Thread(target=code_guard.alert, args=("user bob opened 300 y",))
        with mock.patch("sys.stderr"):
            w.start()
            time.sleep(0.3)
            go.set()
            t.join(10)
            w.join(10)
        self.assertEqual([x.split()[3] for x in json.loads(pg_state.kv_get("code_alerts"))], ["bob"])


if __name__ == "__main__":
    unittest.main()
