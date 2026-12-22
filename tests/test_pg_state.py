#!/usr/bin/env python3
"""The server state in Postgres behaves like the state in files.

Most tests here are the existing test classes of the file backend run a second time with
KI_DATABASE_URL set: the stores pick the database, the tests stay the same. A test that looks at the
file itself (its mode, its lock, its temporary files) is replaced by the same rule checked on the tables.

Needs a database: KI_DATABASE_URL (see .env.pg). Without it, or without psycopg, the tests are skipped.
Each class works in a schema of its own and drops it at the end.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from _kitest import BIN

try:
    import pg
    import pg_state
    READY = bool(os.environ.get("KI_DATABASE_URL")) and pg.available()
except ImportError:
    READY = False

if READY:
    import addons
    import admin
    import settings
    import usage
    import test_admin
    import test_audit3_server
    import test_audit4_build
    import test_audit4_server
    import test_metrics
    import test_oauth
    import test_review_2026_11_23_server as review23
    import test_settings_page
    import test_usage
    import test_users
    users = test_users.users
else:  # the classes below still need a base to be defined
    test_admin = test_audit3_server = test_audit4_server = test_audit4_build = test_metrics = test_oauth = review23 = None
    test_settings_page = test_usage = test_users = users = None

ROOT = os.path.dirname(BIN)


def _base(mod, name):
    return getattr(mod, name) if mod is not None else unittest.TestCase


class InSchema:
    """Mixin: the class runs in a schema of its own, the tables empty before each test (unless
    `fresh_tables` is False: a class that fills the store once in setUpClass)."""
    fresh_tables = True

    @classmethod
    def setUpClass(cls):
        cls._schema = f"ki_state_{os.getpid()}_{cls.__name__.lower()}"[:60]
        cls._old_schema = pg.SCHEMA
        cls._old_env = os.environ.get("KI_PG_SCHEMA")
        pg.SCHEMA = cls._schema
        os.environ["KI_PG_SCHEMA"] = cls._schema   # for a child process (the users command line)
        pg_state.drop_connections()
        db = pg.connect(schema=cls._schema)
        pg.migrate(db)
        db.close()
        # A store that fell back to its file must never write into the checkout's own data folder.
        cls._files = tempfile.TemporaryDirectory()
        cls._file_patches = [mock.patch.object(addons, "state_file", lambda: os.path.join(cls._files.name, "a.json")),
                             mock.patch.object(settings, "state_file", lambda: os.path.join(cls._files.name, "s.json"))]
        for p in cls._file_patches:
            p.start()
        addons._cache.clear()
        settings._cache.clear()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        try:
            super().tearDownClass()
        finally:
            for p in cls._file_patches:
                p.stop()
            cls._files.cleanup()
            pg_state.drop_connections()
            db = pg.connect(schema=cls._schema)
            db.execute(f'DROP SCHEMA IF EXISTS "{cls._schema}" CASCADE')
            db.commit()
            db.close()
            pg.SCHEMA = cls._old_schema
            if cls._old_env is None:
                os.environ.pop("KI_PG_SCHEMA", None)
            else:
                os.environ["KI_PG_SCHEMA"] = cls._old_env

    def setUp(self):
        if self.fresh_tables:
            empty_tables()
        addons._cache.clear()
        settings._cache.clear()
        super().setUp()


def empty_tables():
    with pg_state.session() as db:
        db.execute("TRUNCATE " + ", ".join(t for t in pg_state.STATE_TABLES if t != "state_rev"))
        db.execute("UPDATE state_rev SET rev = rev + 1")   # every cache of a reader is stale now


def table(sql, *params):
    with pg_state.session() as db:
        return db.execute(sql, params).fetchall()


SKIP = unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")


# ------------------------------------------------------------------------------------------ usage
@SKIP
class UsageCounters(InSchema, _base(test_usage, "Counters")):
    def test_two_processes_add_up(self):
        with mock.patch.object(os.path, "isfile", lambda p: True if p.endswith(".sqlite") else os.path.exists(p)):
            super().test_two_processes_add_up()
        self.assertEqual(table("SELECT count(*) FROM usage_calls WHERE store = 'usage-local'")[0][0], 6)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "logs", "usage-local.sqlite")))

    def test_the_store_is_a_postgres_store(self):
        self.assertEqual(type(usage.Usage(self.path)).__name__, "PgUsage")

    def test_two_stores_keep_their_counters_apart(self):
        usage.Usage(self.path).record("search", "ann", {"q": "a"}, True, 0.1)
        other = usage.Usage(os.path.join(self.tmp.name, "logs", "usage.json"))
        self.assertEqual(other.snapshot()["tools"], {})

    def test_a_down_database_never_fails_a_call(self):
        u = usage.Usage(self.path)
        with mock.patch.dict(os.environ, {"KI_DATABASE_URL": "postgresql://ki@127.0.0.1:1/ki"}):
            pg_state.drop_connections()
            try:
                down = usage.Usage(self.path)           # the server starts without its database
                down.record("search", "ann", {"q": "a"}, True, 0.1)
                down.event("ann", "sign-in")
                with self.assertRaises(OSError) as e:   # a page that reads says so, clearly
                    down.snapshot()
                self.assertIn("not available", str(e.exception))
                self.assertNotIn("postgresql://", str(e.exception))
            finally:
                pg_state.drop_connections()
        u.record("search", "ann", {"q": "b"}, True, 0.1)
        self.assertEqual(usage.Usage(self.path).snapshot()["tools"]["search"]["calls"], 1)


@SKIP
class UsageKeysAndPruning(InSchema, _base(review23, "UsageKeysAndPruning")):
    def test_old_rows_go_while_the_server_runs(self):
        with pg_state.session() as db:
            db.execute("INSERT INTO usage_calls (store, ts, tool, \"user\", project, ok, seconds, arg) "
                       "VALUES ('usage', %s, 'search', 'ann', 'all', true, 0.1, 'old')",
                       (time.time() - (usage.USAGE_DAYS + 5) * 86400,))
        with mock.patch.object(usage, "PRUNE_EVERY", 0):
            self.u.record("search", "ann", {"q": "new"}, True, 0.1)
        self.assertEqual(self.u.snapshot()["args"]["search"], {"new": 1})


@SKIP
class UsageQuestionsAndAudit(InSchema, unittest.TestCase):
    """The parts of bin/usage.py that the admin pages read, each against the SQLite store."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def both(self):
        path = os.path.join(self.tmp.name, "usage.json")
        with mock.patch.dict(os.environ, {"KI_DATABASE_URL": ""}):
            lite = usage.Usage(path)
        return lite, usage.Usage(path)

    def test_every_reading_matches_sqlite(self):
        lite, pgu = self.both()
        self.assertEqual(type(lite).__name__, "Usage")
        clock = [time.time() - 3 * 86400]
        with mock.patch.object(usage.time, "time", lambda: clock[0]), \
                mock.patch.object(addons, "on", lambda name: True):
            for i, (tool, user, args, ok, s) in enumerate([
                    ("search", "ann", {"q": "payout"}, True, 0.2), ("search", "bob", {"q": "payout"}, True, 0.4),
                    ("search", "ann", {"q": "refund", "project": "api,web"}, False, 1.5),
                    ("code_grep", "bob", {"pattern": "TODO"}, True, 0.1),
                    ("graph_explain", "ann", {"symbol": "Order"}, True, 0.3),
                    ("review_context", "ann", {"diff": "x" * 99}, True, 3.0)] * 3):
                clock[0] += 3600 * 5 + i
                for u in (lite, pgu):
                    u.record(tool, user, args, ok, s)
                    u.event(user, "sign-in", f"n{i}")
        self.assertEqual(pgu.snapshot(), lite.snapshot())
        for name in ("search", "code_grep", "nothing"):
            self.assertEqual(pgu.p95(name), lite.p95(name))
        self.assertEqual(pgu.report(True), lite.report(True))
        self.assertEqual(pgu.report(False, only_user="ann"), lite.report(False, only_user="ann"))
        import audit   # the paid add-on audit reads the events and the single calls (addons/audit)
        self.assertEqual(len(audit.events(pgu, 50)), 18)
        self.assertEqual(audit.events(pgu, 50), audit.events(lite, 50))
        self.assertEqual(audit.events(pgu, 5, "bob"), audit.events(lite, 5, "bob"))
        self.assertEqual(audit.calls(pgu, 50), audit.calls(lite, 50))
        self.assertEqual(audit.calls(pgu, 50, "ann", "search", errors=True),
                         audit.calls(lite, 50, "ann", "search", errors=True))
        self.assertEqual(pgu.slow(5, since_hours=24 * 30), lite.slow(5, since_hours=24 * 30))
        self.assertEqual(pgu.own_args("bob"), lite.own_args("bob"))

    def test_an_old_json_file_is_imported_once(self):
        path = os.path.join(self.tmp.name, "usage-old.json")
        with open(path, "w") as f:
            json.dump({"since": "2026-11-01", "tools": {"search": {"calls": 4, "errors": 1, "seconds": 2.0}},
                       "recent": {"search": [0.4]}}, f)
        u = usage.Usage(path)
        self.assertEqual(u.p95("search"), 0.4)
        self.assertEqual(usage.Usage(path).snapshot()["tools"]["search"]["calls"], 4)
        self.assertTrue(os.path.exists(path + ".imported"))


@SKIP
class AdminAudit(InSchema, _base(test_admin, "Admin")):
    fresh_tables = False


@SKIP
class MetricsPage(InSchema, _base(test_metrics, "Metrics")):
    pass


# ------------------------------------------------------------------------------------------ settings, add-ons
@SKIP
class SettingsPage(InSchema, _base(test_settings_page, "SettingsPage")):
    def addons_on_file(self):
        """The base tests read addons.json: here the list is the table, and no file is written."""
        self.assertFalse(os.path.exists(self.addons_file))
        return {r[0] for r in table("SELECT name FROM addons")}

    def test_an_old_addons_json_with_admin_still_works(self):
        with pg_state.session() as db:
            db.execute("INSERT INTO addons VALUES ('admin'), ('metrics')")
            pg_state.bump(db, "addons")
        addons._cache.clear()
        self.assertEqual(addons.enabled(), {"metrics"})
        self.assertNotIn("admin", addons.known())


@SKIP
class SettingsLocal(InSchema, _base(test_settings_page, "LocalPages")):
    pass


@SKIP
class SettingsStore(InSchema, unittest.TestCase):
    def test_a_save_is_a_row_and_counts_in_the_generation(self):
        before = settings.generation()
        settings.set_value("contracts", "own")
        self.assertEqual(table("SELECT key, value FROM settings"), [("contracts", "own")])
        self.assertEqual(settings.get("contracts"), "own")
        self.assertEqual(settings.source("contracts"), ("file", None))
        self.assertNotEqual(settings.generation(), before)
        again = settings.generation()
        settings.set_value("contracts", "own")          # a save with the same value: a new generation too
        self.assertNotEqual(settings.generation(), again)

    def test_another_process_changes_a_setting_without_a_restart(self):
        self.assertEqual(settings.get("contracts"), "own")   # the default since 0.21.0
        with pg_state.session() as db:                  # what a second server would do
            db.execute("INSERT INTO settings VALUES ('contracts', 'all')")
            pg_state.bump(db, "settings")
        with mock.patch.object(settings, "PG_TTL", 0):
            self.assertEqual(settings.get("contracts"), "all")

    def test_the_env_wins_and_locks(self):
        with mock.patch.dict(os.environ, {"KI_CONTRACTS": "own"}):
            with self.assertRaises(settings.Locked):
                settings.set_value("contracts", "all")
            self.assertEqual(settings.get("contracts"), "own")
        self.assertEqual(table("SELECT * FROM settings"), [])

    def test_a_bad_value_in_the_table_reads_as_the_closed_choice(self):
        with pg_state.session() as db:
            db.execute("INSERT INTO settings VALUES ('contracts', 'evrybody'), ('nonsense', 'x')")
            pg_state.bump(db, "settings")
        settings._cache.clear()
        self.assertEqual(settings.get("contracts"), "own")
        self.assertEqual([r["key"] for r in settings.rows()], list(settings.REGISTRY))   # "nonsense" is not one

    def test_a_down_database_keeps_the_last_values_or_closes(self):
        settings.set_value("contracts", "all")
        self.assertEqual(settings.get("contracts"), "all")
        with mock.patch.dict(os.environ, {"KI_DATABASE_URL": "postgresql://ki@127.0.0.1:1/ki"}), \
                mock.patch.object(settings, "PG_TTL", 0), mock.patch.object(addons, "PG_TTL", 0):
            pg_state.drop_connections()
            try:
                self.assertEqual(settings.get("contracts"), "all")   # the last value read
                settings._cache.clear()
                self.assertEqual(settings.get("contracts"), "own")   # none known: the closed choice
                with self.assertRaises(OSError):
                    settings.set_value("contracts", "all")
                addons._cache.clear()
                os.environ.pop("KI_ADDONS", None)
                self.assertEqual(addons.enabled(), set())
                with mock.patch("plugins.is_access", lambda name: True), self.assertRaises(OSError):
                    addons.enabled()                             # an access plugin is installed: never without it
            finally:
                pg_state.drop_connections()


@SKIP
class AddonsStore(InSchema, unittest.TestCase):
    def test_on_off_and_the_names_of_missing_plugins_stay(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("KI_ADDONS", None)
            addons.set_enabled("metrics", True)
            with pg_state.session() as db:
                db.execute("INSERT INTO addons VALUES ('someplugin')")   # installed, its folder away a moment
                pg_state.bump(db, "addons")
            self.assertEqual(addons.set_enabled("audit", True), {"metrics", "audit", "someplugin"})
            self.assertEqual(addons.enabled(), {"metrics", "audit"})
            addons.set_enabled("metrics", False)
            self.assertEqual(sorted(r[0] for r in table("SELECT name FROM addons")), ["audit", "someplugin"])
            with mock.patch.dict(os.environ, {"KI_ADDONS": "metrics"}):
                self.assertEqual(addons.enabled(), {"metrics"})
            with mock.patch.dict(os.environ, {"KI_ADDONS": "none"}):
                self.assertEqual(addons.enabled(), set())

    def test_two_threads_do_not_lose_a_switch(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("KI_ADDONS", None)
            names = ["metrics", "audit", "code-grep", "datadict", "scip", "tool-multicall"]
            threads = [threading.Thread(target=addons.set_enabled, args=(n, True)) for n in names]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(r[0] for r in table("SELECT name FROM addons")), sorted(names))

    def test_the_command_line_switches_in_the_database(self):
        env = {**os.environ}
        env.pop("KI_ADDONS", None)
        out = subprocess.run([sys.executable, os.path.join(BIN, "addons.py"), "on", "metrics"], env=env,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(table("SELECT name FROM addons"), [("metrics",)])

    def test_ki_addon_switches_and_lists_in_the_database_when_python3_has_no_psycopg(self):
        """`bin/ki addon` runs addons.py; bin/ki's own python3 (the system one) has no psycopg. It takes
        KI_PG_PYTHON (else the checkout's .venv) instead, so `on` writes the row and `list` reads it."""
        with tempfile.TemporaryDirectory() as home:
            plain = _python_without_psycopg(home)
            env = {**os.environ, "KI_HOME": home, "KI_PG_PYTHON": sys.executable,
                   "PATH": os.path.dirname(plain) + os.pathsep + os.environ.get("PATH", "")}
            env.pop("KI_ADDONS", None)
            ki = os.path.join(BIN, "ki")
            on = subprocess.run(["bash", ki, "addon", "on", "metrics"], env=env, capture_output=True,
                                text=True, timeout=60)
            self.assertEqual(on.returncode, 0, on.stderr)
            self.assertEqual(table("SELECT name FROM addons"), [("metrics",)])
            listed = subprocess.run(["bash", ki, "addon", "list"], env=env, capture_output=True, text=True,
                                    timeout=60)
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertRegex(listed.stdout, r"(?m)^metrics\s+on\b")
            self.assertFalse(os.path.exists(os.path.join(home, "addons.json")))


# ------------------------------------------------------------------------------------------ OAuth clients
class _ClientsAsRows(dict):
    """A client list that writes each client a test puts in by hand as a row too. With the database the
    row decides (finding 6 of the audit of 2026-11-27): a client only in the memory of a process is one that
    another process deleted, and gets nothing."""

    def __setitem__(self, cid, rec):
        from psycopg.types.json import Jsonb
        with pg_state.session() as db:
            db.execute("INSERT INTO oauth_clients VALUES (%s, %s) ON CONFLICT (client_id) DO UPDATE "
                       "SET data = EXCLUDED.data", (cid, Jsonb(rec)))
        super().__setitem__(cid, rec)


class HandMadeClientsAsRows:
    """Mixin: every server of the test keeps its clients in a _ClientsAsRows list."""

    def setUp(self):
        import oauth
        load = oauth.Server._load_clients
        p = mock.patch.object(oauth.Server, "_load_clients", lambda srv: _ClientsAsRows(load(srv)))
        p.start()
        self.addCleanup(p.stop)
        super().setUp()


@SKIP
class OAuthFlow(InSchema, _base(test_oauth, "OAuthFlow")):
    pass


@SKIP
class OAuthClientUsers(InSchema, HandMadeClientsAsRows, _base(test_oauth, "ClientUsers")):
    pass


@SKIP
class OAuthRevoked(InSchema, _base(test_audit3_server, "OAuthRevoked")):
    pass


@SKIP
class OAuthLimits(InSchema, HandMadeClientsAsRows, _base(review23, "OAuthLimits")):
    pass


@SKIP
class OAuthClientsTable(InSchema, unittest.TestCase):
    def server(self):
        import oauth
        return oauth.Server({"KI_LOGIN_URL": "http://hooks/login"}, lambda t: None, "/nonexistent/oauth-clients.json")

    def test_register_revoke_and_a_restart(self):
        srv = self.server()
        c = srv.register({"redirect_uris": ["http://127.0.0.1:5000/cb"], "client_name": "Claude"})
        self.assertEqual(table("SELECT client_id FROM oauth_clients"), [(c["client_id"],)])
        self.assertEqual(self.server().clients[c["client_id"]]["client_name"], "Claude")
        self.assertTrue(srv.revoke(c["client_id"]))
        self.assertEqual(table("SELECT client_id FROM oauth_clients"), [])

    def test_a_client_that_cannot_be_saved_is_not_registered(self):
        srv = self.server()
        with mock.patch.dict(os.environ, {"KI_DATABASE_URL": "postgresql://ki@127.0.0.1:1/ki"}):
            pg_state.drop_connections()
            try:
                import oauth
                with self.assertRaises(oauth.OAuthError) as e:
                    srv.register({"redirect_uris": ["http://127.0.0.1:5000/cb"]})
                self.assertEqual(e.exception.status, 503)
            finally:
                pg_state.drop_connections()
        self.assertEqual(srv.clients, {})

    def test_a_server_that_started_during_an_outage_deletes_nothing(self):
        kept = self.server().register({"redirect_uris": ["http://127.0.0.1:5000/cb"]})["client_id"]
        with mock.patch.dict(os.environ, {"KI_DATABASE_URL": "postgresql://ki@127.0.0.1:1/ki"}):
            pg_state.drop_connections()
            try:
                srv = self.server()               # it sees no client
            finally:
                pg_state.drop_connections()
        self.assertEqual(srv.clients, {})
        srv.register({"redirect_uris": ["http://127.0.0.1:5001/cb"]})
        self.assertIn(kept, [r[0] for r in table("SELECT client_id FROM oauth_clients")])


@SKIP
class OAuthTokensTable(InSchema, unittest.TestCase):
    """A restart of the server asks nobody to sign in again: the tokens are rows of `oauth_tokens`, sealed
    like the entries of the file."""
    UP = "kbs_the-token-of-the-login-webhook"

    def server(self, clock=None):
        import oauth
        return oauth.Server({"KI_LOGIN_URL": "http://hooks/login"}, lambda t: None, "/nonexistent/oauth-clients.json",
                            tokens_file="/nonexistent/oauth-tokens.json", **({"now": clock} if clock else {}))

    def signed_in(self, srv):
        cid = srv.register({"redirect_uris": ["http://127.0.0.1:5000/cb"]})["client_id"]
        srv._seen(cid, "ann")
        return cid, srv._issue(self.UP, cid, "ann")

    def refresh(self, srv, cid, rt):
        return srv.token({"grant_type": "refresh_token", "client_id": cid, "refresh_token": rt})

    def test_tokens_work_after_a_restart_and_a_refresh_rotates_the_rows(self):
        import oauth
        cid, got = self.signed_in(self.server())
        self.assertEqual(sorted(k for (k,) in table("SELECT kind FROM oauth_tokens")), ["access", "refresh"])
        again = self.server()                                            # the restart
        self.assertEqual(again.resolve(got["access_token"]), self.UP)
        new = self.refresh(again, cid, got["refresh_token"])
        self.assertEqual(table("SELECT key FROM oauth_tokens WHERE kind = 'refresh'"),
                         [(oauth._sha(new["refresh_token"]),)])
        self.assertEqual(table("SELECT key FROM oauth_tokens WHERE kind = 'spent'"),
                         [(oauth._sha(got["refresh_token"]),)])
        self.assertEqual(self.server().resolve(new["access_token"]), self.UP)

    def test_the_rows_hold_nothing_that_signs_in(self):
        cid, got = self.signed_in(self.server())
        new = self.refresh(self.server(), cid, got["refresh_token"])
        text = json.dumps(table("SELECT kind, key, data FROM oauth_tokens"))
        for secret in (self.UP, got["refresh_token"], got["access_token"], new["refresh_token"], new["access_token"]):
            self.assertNotIn(secret, text)

    def test_a_used_token_that_comes_again_ends_the_sign_in_in_the_table(self):
        import oauth
        t = [1_000_000.0]
        srv = self.server(lambda: t[0])
        cid, got = self.signed_in(srv)
        new = self.refresh(srv, cid, got["refresh_token"])
        t[0] += 3600
        with self.assertRaises(oauth.OAuthError):
            self.refresh(self.server(lambda: t[0]), cid, got["refresh_token"])   # after a restart too
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE kind <> 'spent'"), [(0,)])
        self.assertIsNone(self.server(lambda: t[0]).resolve(new["access_token"]))

    def test_a_revoked_client_leaves_no_rows(self):
        srv = self.server()
        cid, got = self.signed_in(srv)
        self.assertTrue(srv.revoke(cid))
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens"), [(0,)])
        self.assertIsNone(self.server().resolve(got["access_token"]))

    def test_an_outage_refuses_the_refresh_and_keeps_the_sign_in(self):
        import oauth
        srv = self.server()
        cid, got = self.signed_in(srv)
        rows = table("SELECT kind, key FROM oauth_tokens ORDER BY 1, 2")
        with mock.patch.dict(os.environ, {"KI_DATABASE_URL": "postgresql://ki@127.0.0.1:1/ki"}):
            pg_state.drop_connections()
            try:
                with self.assertRaises(oauth.OAuthError) as e:               # not saved: no new pair
                    self.refresh(srv, cid, got["refresh_token"])
                self.assertEqual(e.exception.status, 503)
                self.assertEqual(srv.resolve(got["access_token"]), self.UP)   # a token in hand goes on
                blind = self.server()                                         # started during the outage
            finally:
                pg_state.drop_connections()
        self.assertEqual((blind.refresh, blind.access), ({}, {}))
        self.assertEqual(table("SELECT kind, key FROM oauth_tokens ORDER BY 1, 2"), rows)   # nothing deleted
        new = self.refresh(srv, cid, got["refresh_token"])                    # the database is back: the same token
        self.assertEqual(self.server().resolve(new["access_token"]), self.UP)

    def test_a_row_of_a_client_this_server_does_not_know_is_never_deleted(self):
        from psycopg.types.json import Jsonb
        with pg_state.session() as db:
            db.execute("INSERT INTO oauth_tokens VALUES ('refresh', 'key-of-another-server', %s)",
                       (Jsonb({"sealed": "00", "tid": "t", "client_id": "ki-registered-elsewhere"}),))
        srv = self.server()
        cid, got = self.signed_in(srv)
        self.refresh(srv, cid, got["refresh_token"])
        self.assertTrue(srv.revoke(cid))
        self.assertEqual(table("SELECT key FROM oauth_tokens"), [("key-of-another-server",)])

    LEGACY = "legacy-refresh-token"

    def legacy_row(self, cid):
        return {"token": self.UP, "client_id": cid, "user": "ann", "created": 1.0}

    def test_a_row_of_the_format_before_sealing_is_sealed_at_the_start(self):
        import oauth
        from psycopg.types.json import Jsonb
        cid = self.server().register({"redirect_uris": ["http://127.0.0.1:5000/cb"]})["client_id"]
        with pg_state.session() as db:
            db.execute("INSERT INTO oauth_tokens VALUES ('refresh', %s, %s)", (self.LEGACY, Jsonb(self.legacy_row(cid))))
        srv = self.server()
        self.assertEqual(table("SELECT key FROM oauth_tokens WHERE kind = 'refresh'"), [(oauth._sha(self.LEGACY),)])
        self.assertNotIn(self.UP, json.dumps(table("SELECT data FROM oauth_tokens")))
        new = self.refresh(srv, cid, self.LEGACY)
        self.assertEqual(self.server().resolve(new["access_token"]), self.UP)

    def test_a_legacy_row_that_changed_or_went_meanwhile_is_not_written_back(self):
        """Round 2, item 3: the start read a legacy row, another process then ended that sign-in."""
        from psycopg.types.json import Jsonb
        srv = self.server()
        cid = srv.register({"redirect_uris": ["http://127.0.0.1:5000/cb"]})["client_id"]
        stale = self.legacy_row(cid)
        srv._convert_legacy_pg({("refresh", self.LEGACY): stale})          # the row is gone
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens"), [(0,)])
        changed = {**stale, "user": "bob"}
        with pg_state.session() as db:
            db.execute("INSERT INTO oauth_tokens VALUES ('refresh', %s, %s)", (self.LEGACY, Jsonb(changed)))
        srv._convert_legacy_pg({("refresh", self.LEGACY): stale})          # the row changed
        self.assertEqual(table("SELECT key, data->>'user' FROM oauth_tokens"), [(self.LEGACY, "bob")])


class _Watched:
    """A connection whose statements pass `before(sql)` and `after(sql)` of a test."""

    def __init__(self, db, before, after):
        self._db, self._before, self._after = db, before, after

    def execute(self, sql, *args, **kw):
        if self._before:
            self._before(sql)
        cur = self._db.execute(sql, *args, **kw)
        if self._after:
            self._after(sql)
        return cur

    def __getattr__(self, name):
        return getattr(self._db, name)


@contextlib.contextmanager
def sql_hook(before=None, after=None):
    """Every statement through pg_state.session, in any thread, passes the hooks: a test pauses a call
    inside its transaction, or breaks one statement."""
    real = pg_state.session

    @contextlib.contextmanager
    def session():
        with real() as db:
            yield _Watched(db, before, after)
    with mock.patch.object(pg_state, "session", session):
        yield


@contextlib.contextmanager
def outage():
    """The database does not answer for the block."""
    with mock.patch.dict(os.environ, {"KI_DATABASE_URL": "postgresql://ki@127.0.0.1:1/ki"}):
        pg_state.drop_connections()
        try:
            yield
        finally:
            pg_state.drop_connections()


class _Refused(Exception):
    status = 401


def _in_thread(name, fn, out):
    def run():
        try:
            out[name] = fn()
        except Exception as e:  # noqa: BLE001
            out[name] = e
    t = threading.Thread(target=run, name=name)
    t.start()
    return t


@SKIP
class OAuthTwoProcesses(InSchema, unittest.TestCase):
    """Two server processes on one database (finding 6 of the audit of 2026-11-27). Each process reads the
    rows at its start; after that the database decides: a refresh token works once over both processes, a
    revoke on one ends the tokens on the other, and no process writes a revoked client back."""
    UP = "kbs_the-token-of-the-login-webhook"

    def setUp(self):
        super().setUp()
        import oauth
        self.oauth = oauth
        self.t = [1_000_000.0]
        # Every check asks the database. The test of the cache sets its own time.
        p = mock.patch.object(oauth, "PG_RECHECK", 0, create=True)
        p.start()
        self.addCleanup(p.stop)
        self.a = self.server()
        self.cid = self.a.register({"redirect_uris": ["http://127.0.0.1:5000/cb"]})["client_id"]
        self.a._seen(self.cid, "ann")
        self.first = self.a._issue(self.UP, self.cid, "ann")
        self.b = self.server()        # started after the sign-in: it holds the same rows in memory

    def server(self, check=None):
        return self.oauth.Server({"KI_LOGIN_URL": "http://hooks/login"}, check or (lambda t: None),
                                 "/nonexistent/oauth-clients.json", tokens_file="/nonexistent/oauth-tokens.json",
                                 now=lambda: self.t[0])

    def refresh(self, srv, rt):
        return srv.token({"grant_type": "refresh_token", "client_id": self.cid, "refresh_token": rt})

    def test_a_refresh_token_used_on_one_process_is_spent_on_the_other(self):
        new = self.refresh(self.a, self.first["refresh_token"])
        self.t[0] += 3600                                                 # long after the overlap
        with self.assertRaises(self.oauth.OAuthError) as e:
            self.refresh(self.b, self.first["refresh_token"])
        self.assertEqual((e.exception.status, e.exception.error), (400, "invalid_grant"))
        # The reuse ended the whole sign-in, also the pair that process A gave.
        self.assertIsNone(self.a.resolve(new["access_token"]))
        with self.assertRaises(self.oauth.OAuthError):
            self.refresh(self.a, new["refresh_token"])
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE kind <> 'spent'"), [(0,)])
        self.assertEqual(table("SELECT data->>'ended', data ? 'sealed' FROM oauth_tokens WHERE kind = 'spent'"),
                         [("true", False)])

    def test_inside_the_overlap_the_pairs_count_over_both_processes(self):
        self.refresh(self.a, self.first["refresh_token"])
        got = [self.refresh(srv, self.first["refresh_token"]) for srv in (self.b, self.a, self.b)]
        self.assertEqual(len({g["refresh_token"] for g in got}), 3)       # three overlap pairs in all
        with self.assertRaises(self.oauth.OAuthError):
            self.refresh(self.a, self.first["refresh_token"])            # the fourth: no more
        self.assertEqual(table("SELECT (data->>'pairs')::int FROM oauth_tokens WHERE kind = 'spent'"),
                         [(self.oauth.OVERLAP_PAIRS,)])

    def test_a_used_token_ends_the_sign_in_when_the_first_use_was_on_the_other_process(self):
        new = self.refresh(self.b, self.first["refresh_token"])
        self.t[0] += 3600
        with self.assertRaises(self.oauth.OAuthError):
            self.refresh(self.a, self.first["refresh_token"])             # A knew it only as a live token
        self.assertIsNone(self.b.resolve(new["access_token"]))
        self.assertIsNone(self.a.resolve(new["access_token"]))

    def test_a_pair_made_on_one_process_works_on_the_other(self):
        new = self.refresh(self.a, self.first["refresh_token"])
        self.assertEqual(self.b.resolve(new["access_token"]), self.UP)
        again = self.refresh(self.b, new["refresh_token"])
        self.assertEqual(self.a.resolve(again["access_token"]), self.UP)

    def test_two_processes_that_refresh_one_token_at_once_take_it_once(self):
        go = threading.Event()
        slow = self.server(check=lambda t: go.wait(10))
        out: dict[str, object] = {}

        def run(name, srv):
            try:
                out[name] = self.refresh(srv, self.first["refresh_token"])
            except Exception as e:  # noqa: BLE001
                out[name] = e
        first = threading.Thread(target=run, args=("slow", slow))
        first.start()
        time.sleep(0.3)                                    # the slow process holds the token now
        second = threading.Thread(target=run, args=("b", self.b))
        second.start()
        time.sleep(0.3)
        self.assertNotIn("b", out)                         # it waits for the slow process
        go.set()
        first.join(10)
        second.join(10)
        self.assertIsInstance(out["slow"], dict)
        self.assertIsInstance(out["b"], dict)              # the second session of the overlap
        self.assertEqual(table("SELECT (data->>'pairs')::int FROM oauth_tokens WHERE kind = 'spent'"), [(1,)])
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE kind = 'refresh'"), [(2,)])

    def test_a_client_revoked_on_one_process_ends_on_the_other(self):
        new = self.refresh(self.b, self.first["refresh_token"])
        self.assertEqual(self.b.resolve(new["access_token"]), self.UP)
        self.assertTrue(self.a.revoke(self.cid))
        self.assertIsNone(self.b.resolve(new["access_token"]))
        self.assertIsNone(self.b.resolve(self.first["access_token"]))
        with self.assertRaises(self.oauth.OAuthError) as e:
            self.refresh(self.b, new["refresh_token"])
        self.assertEqual(e.exception.status, 401)
        with self.assertRaises(self.oauth.OAuthError):
            self.b.start({"client_id": self.cid, "redirect_uri": "http://127.0.0.1:5000/cb",
                          "response_type": "code", "code_challenge_method": "S256", "code_challenge": "x"})
        self.assertNotIn(self.cid, self.b.clients_snapshot())

    def test_the_other_process_never_writes_a_revoked_client_back(self):
        with mock.patch.object(self.oauth, "PG_RECHECK", 3600, create=True):   # B trusts its memory
            self.b.resolve(self.first["access_token"])
            self.assertTrue(self.a.revoke(self.cid))
            self.b._seen(self.cid, "bob")                                  # a sign-in that finishes on B
            with self.assertRaises(self.oauth.OAuthError):
                self.b._issue(self.UP, self.cid, "bob")
            with self.assertRaises(self.oauth.OAuthError):
                self.refresh(self.b, self.first["refresh_token"])
        self.assertEqual(table("SELECT count(*) FROM oauth_clients"), [(0,)])
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens"), [(0,)])

    def test_a_revoke_reaches_the_other_process_within_the_cache_time(self):
        with mock.patch.object(self.oauth, "PG_RECHECK", 0.3, create=True):
            self.assertEqual(self.b.resolve(self.first["access_token"]), self.UP)   # B checked it just now
            self.assertTrue(self.a.revoke(self.cid))
            time.sleep(0.35)
            self.assertIsNone(self.b.resolve(self.first["access_token"]))

    def test_a_check_of_an_access_token_runs_its_sql_without_the_shared_lock(self):
        """Finding 9: another thread takes `self.lock` while resolve() is inside its SQL, and resolve()
        still answers. If resolve() held the lock there, the other thread could not take it."""
        in_sql, lock_taken, sql_done = threading.Event(), threading.Event(), threading.Event()

        def after(sql):
            if threading.current_thread().name == "resolve" and "oauth_tokens" in sql:
                in_sql.set()
                lock_taken.wait(3)

        def holder():
            in_sql.wait(5)
            if self.b.lock.acquire(timeout=3):
                try:
                    lock_taken.set()
                    sql_done.wait(5)
                finally:
                    self.b.lock.release()
        out: dict = {}
        h = threading.Thread(target=holder)
        h.start()
        with sql_hook(after=after):
            def resolve():
                try:
                    return self.b.resolve(self.first["access_token"])
                finally:
                    sql_done.set()
            _in_thread("resolve", resolve, out).join(10)
        h.join(10)
        self.assertTrue(lock_taken.is_set())        # the lock was free while the SQL ran
        self.assertEqual(out["resolve"], self.UP)

    def test_an_end_of_the_sign_in_meets_an_overlap_pair_in_the_making_and_ends_it_too(self):
        """Round 2, item 1: a reuse of an old token ends the sign-in while another call makes an overlap
        pair from a newer used token of the same sign-in. The pair must not survive."""
        second = self.refresh(self.a, self.first["refresh_token"])
        self.t[0] += 3600
        self.refresh(self.a, second["refresh_token"])             # `second` is used now, inside its overlap
        inside = threading.Event()

        def after(sql):
            if threading.current_thread().name == "overlap" and "kind = 'spent' AND key = %s FOR UPDATE" in sql:
                inside.set()
                time.sleep(0.6)                                   # the pair is in the making
        out: dict = {}
        with sql_hook(after=after):
            t = _in_thread("overlap", lambda: self.refresh(self.a, second["refresh_token"]), out)
            self.assertTrue(inside.wait(5))
            with self.assertRaises(self.oauth.OAuthError):
                self.refresh(self.b, self.first["refresh_token"])  # long after its overlap: the sign-in ends
            t.join(10)
        pair = out["overlap"]
        if isinstance(pair, dict):
            self.assertIsNone(self.b.resolve(pair["access_token"]))
            with self.assertRaises(self.oauth.OAuthError):
                self.refresh(self.a, pair["refresh_token"])
        else:
            self.assertIsInstance(pair, self.oauth.OAuthError)
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE kind IN ('refresh', 'access')"), [(0,)])

    def test_a_lease_left_by_a_dead_process_is_taken_over_after_its_time(self):
        key = self.oauth._sha(self.first["refresh_token"])
        with pg_state.session() as db:
            db.execute("UPDATE oauth_tokens SET data = data || jsonb_build_object('taking', 'dead', "
                       "'taking_until', %s::float8) WHERE kind = 'refresh' AND key = %s",
                       (self.t[0] + self.oauth.TAKING_WAIT, key))
        with mock.patch.object(self.oauth, "TAKING_WAIT", 0.3):
            with self.assertRaises(self.oauth.OAuthError) as e:
                self.refresh(self.b, self.first["refresh_token"])   # the lease still runs: wait, then 503
        self.assertEqual(e.exception.status, 503)
        self.t[0] += 16                                             # past the 15 s of the dead lease
        new = self.refresh(self.b, self.first["refresh_token"])
        self.assertEqual(self.a.resolve(new["access_token"]), self.UP)

    def test_a_refused_token_whose_row_cannot_be_deleted_answers_503_and_stays_refused(self):
        def refuse(_):
            raise _Refused()
        srv = self.server(check=refuse)
        key = self.oauth._sha(self.first["refresh_token"])

        def before(sql):
            if sql.startswith("DELETE FROM oauth_tokens WHERE kind = 'refresh' AND key = %s") and "taking" in sql:
                raise pg_state.Unavailable("down")
        with sql_hook(before=before):
            with self.assertRaises(self.oauth.OAuthError) as e:
                self.refresh(srv, self.first["refresh_token"])
        self.assertEqual(e.exception.status, 503)
        self.assertIn(key, srv.refresh)                              # memory as the database: still there
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE kind = 'refresh'"), [(1,)])
        self.t[0] += 16                                              # the lease ended: the refusal comes again
        with self.assertRaises(self.oauth.OAuthError) as e:
            self.refresh(srv, self.first["refresh_token"])
        self.assertEqual(e.exception.status, 400)
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE kind = 'refresh'"), [(0,)])

    def test_during_an_outage_memory_answers_only_for_a_short_time(self):
        """Round 2, item 4: PG_OUTAGE_GRACE after the last good check, and a failed read is no check."""
        at = self.first["access_token"]
        self.assertEqual(self.b.resolve(at), self.UP)               # a good check now
        with outage():
            self.assertEqual(self.b.resolve(at), self.UP)           # inside the grace
            with mock.patch.object(self.oauth, "PG_OUTAGE_GRACE", 0.2, create=True):
                time.sleep(0.25)
                self.assertIsNone(self.b.resolve(at))               # the failed reads above set no stamp
        fresh = self.server()                                       # holds the row from its start, never checked
        self.assertIn(self.oauth._sha(at), fresh.access)
        with outage():
            self.assertIsNone(fresh.resolve(at))                    # memory does not answer for it

    def test_a_read_that_meets_an_end_of_the_sign_in_does_not_fill_the_cache_again(self):
        """Round 2, item 5."""
        at = self.first["access_token"]
        real = self.b._fetch_access_pg

        def racing(key):
            row = real(key)
            if row is not None:                                     # resolve may read twice (round 3, item E)
                self.b._end_sign_in_pg(row["tid"], row["client_id"])    # another thread ends the sign-in meanwhile
            return row
        with mock.patch.object(self.oauth, "PG_RECHECK", 3600, create=True):
            with mock.patch.object(self.b, "_fetch_access_pg", racing):
                self.b.resolve(at)
            self.assertIsNone(self.b.resolve(at))                   # the cache does not hold the stale row

    def test_two_new_pairs_at_once_keep_the_limit_of_the_client(self):
        """Round 2, item 6: the count and the insert of two calls do not interleave."""
        inside = threading.Event()

        def after(sql):
            if threading.current_thread().name == "first" and sql.startswith("SELECT count(*) FROM oauth_tokens"):
                inside.set()
                time.sleep(0.5)
        out: dict = {}
        with mock.patch.object(self.oauth, "TOKENS_PER_CLIENT", 2), sql_hook(after=after):
            t1 = _in_thread("first", lambda: self.a._issue("up-1", self.cid, "ann"), out)
            self.assertTrue(inside.wait(5))
            t2 = _in_thread("second", lambda: self.b._issue("up-2", self.cid, "ann"), out)
            t1.join(10)
            t2.join(10)
        self.assertIsInstance(out["first"], dict)
        self.assertIsInstance(out["second"], dict)
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE kind = 'access'"), [(2,)])

    def test_a_leased_row_is_never_pruned_and_an_ended_lease_is(self):
        key = self.oauth._sha(self.first["refresh_token"])

        def lease(until):
            with pg_state.session() as db:
                db.execute("UPDATE oauth_tokens SET data = data || jsonb_build_object('taking', 'x', "
                           "'taking_until', %s::float8) WHERE kind = 'refresh' AND key = %s", (until, key))
        with mock.patch.object(self.oauth, "TOKENS_PER_CLIENT", 1):
            lease(self.t[0] + 15)
            # Round 3, item H: a leased row counts, and it is never pruned. No room: 503, try again.
            with self.assertRaises(self.oauth.OAuthError) as e:
                self.a._issue("up-2", self.cid, "ann")
            self.assertEqual(e.exception.status, 503)
            self.assertIn((key,), table("SELECT key FROM oauth_tokens WHERE kind = 'refresh'"))
            lease(self.t[0] - 1)                                    # its owner died long ago
            self.a._issue("up-3", self.cid, "ann")
            self.assertNotIn((key,), table("SELECT key FROM oauth_tokens WHERE kind = 'refresh'"))

    def test_a_huge_number_in_a_row_breaks_neither_the_sweep_nor_a_new_pair(self):
        """Round 2, item 9: 1e400 is a jsonb number that overflows float8."""
        akey = self.oauth._sha(self.first["access_token"])
        with pg_state.session() as db:
            db.execute("UPDATE oauth_tokens SET data = jsonb_set(data, '{exp}', '1e400'::jsonb) "
                       "WHERE kind = 'access' AND key = %s", (akey,))
            db.execute("INSERT INTO oauth_tokens VALUES ('access', 'ended-long-ago', jsonb_build_object("
                       "'sealed', '00', 'tid', 'x', 'client_id', %s::text, 'exp', 1, 'created', 1e400))", (self.cid,))
        self.a._swept = 0.0
        self.a._end_dropped()                                       # the sweep
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE key = 'ended-long-ago'"), [(0,)])
        with mock.patch.object(self.oauth, "TOKENS_PER_CLIENT", 3):
            new = self.refresh(self.a, self.first["refresh_token"])   # replaces the 1e400 access token
        self.assertEqual(self.b.resolve(new["access_token"]), self.UP)

    def test_an_upstream_logout_that_fails_is_kept_and_done_by_any_process(self):
        """Round 2, item 8: the pending logout is a row written with the deletion of the tokens."""
        def broken(_):
            raise OSError("the users store is down")
        self.a.on_drop = self.a.on_drop_tid = broken
        self.assertTrue(self.a.revoke(self.cid))
        tid = self.oauth._sha(self.UP)
        self.assertEqual(table("SELECT tid FROM oauth_logouts"), [(tid,)])
        ended: list = []
        self.b.on_drop = self.b.on_drop_tid = ended.append
        self.b._end_dropped()
        self.assertEqual(ended, [tid])
        self.assertEqual(table("SELECT count(*) FROM oauth_logouts"), [(0,)])

    # ---------------------------------------------------------------- round 3: one upstream token, many sign-ins
    def second_client(self):
        cid = self.a.register({"redirect_uris": ["http://127.0.0.1:5001/cb"]})["client_id"]
        self.a._seen(cid, "ann")
        return cid

    def test_an_end_of_the_sign_in_meets_a_pair_of_another_client_with_the_same_token(self):
        """Round 3, item A: the users plugin gives the same upstream token to a second sign-in (the token
        typed as the password), so one `tid` spans two clients. The end must reach the pair in the making
        of the other client."""
        other = self.second_client()
        b1 = self.a._issue(self.UP, other, "ann")       # a code: before A's refresh, it would reset A's history
        second = self.refresh(self.a, self.first["refresh_token"])
        self.t[0] += 3600
        b2 = self.b.token({"grant_type": "refresh_token", "client_id": other, "refresh_token": b1["refresh_token"]})
        inside = threading.Event()

        def after(sql):
            if threading.current_thread().name == "overlap" and "kind = 'spent' AND key = %s FOR UPDATE" in sql:
                inside.set()
                time.sleep(0.6)
        out: dict = {}
        with sql_hook(after=after):
            t = _in_thread("overlap", lambda: self.b.token({"grant_type": "refresh_token", "client_id": other,
                                                             "refresh_token": b1["refresh_token"]}), out)
            self.assertTrue(inside.wait(5))
            with self.assertRaises(self.oauth.OAuthError):
                self.refresh(self.a, self.first["refresh_token"])    # client A: reuse, the sign-in ends
            t.join(10)
        self.assertIsNotNone(second and b2)
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE kind IN ('refresh', 'access')"), [(0,)])

    def test_a_new_code_after_an_end_is_a_new_sign_in_and_the_old_token_stays_refused(self):
        """Round 3, item B."""
        second = self.refresh(self.a, self.first["refresh_token"])
        self.t[0] += 3600
        with self.assertRaises(self.oauth.OAuthError):
            self.refresh(self.b, self.first["refresh_token"])         # the end
        fresh = self.a._issue(self.UP, self.cid, "ann")               # a code exchange: the same upstream token
        again = self.refresh(self.b, fresh["refresh_token"])
        self.assertEqual(self.a.resolve(again["access_token"]), self.UP)
        with self.assertRaises(self.oauth.OAuthError):
            self.refresh(self.a, second["refresh_token"])             # still refused
        with self.assertRaises(self.oauth.OAuthError):
            self.refresh(self.a, self.first["refresh_token"])
        self.assertEqual(self.a.resolve(again["access_token"]), self.UP)   # and the refusals ended nothing new
        self.assertEqual(table("SELECT count(*) FROM oauth_logouts"), [(0,)])

    def test_a_legacy_row_of_an_ended_sign_in_is_deleted_not_sealed(self):
        """Round 3, item C: a legacy row has no `tid`, so an end missed it."""
        from psycopg.types.json import Jsonb
        tid = self.oauth._sha(self.UP)
        legacy = {"token": self.UP, "client_id": self.cid, "user": "ann", "created": 1.0}
        for marker in ("ended", "logout"):
            with pg_state.session() as db:
                db.execute("DELETE FROM oauth_tokens")
                db.execute("DELETE FROM oauth_logouts")
                if marker == "ended":
                    db.execute("INSERT INTO oauth_tokens VALUES ('spent', 'old', %s)",
                               (Jsonb({"tid": tid, "client_id": self.cid, "when": 1.0, "ended": True}),))
                else:
                    db.execute("INSERT INTO oauth_logouts (tid) VALUES (%s)", (tid,))
                db.execute("INSERT INTO oauth_tokens VALUES ('refresh', 'legacy-rt', %s)", (Jsonb(legacy),))
            self.a._convert_legacy_pg({("refresh", "legacy-rt"): legacy})
            self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE kind = 'refresh'"), [(0,)], marker)

    def test_a_pending_logout_never_ends_a_sign_in_that_came_back_meanwhile(self):
        """Round 3, item D: a worker picked the pending tid, then a new code with the same upstream token
        made a pair. The worker must not log that sign-in out."""
        tid = self.oauth._sha(self.UP)
        with pg_state.session() as db:
            db.execute("DELETE FROM oauth_tokens")
            db.execute("INSERT INTO oauth_logouts (tid) VALUES (%s)", (tid,))
        ended: list = []
        self.b.on_drop = self.b.on_drop_tid = ended.append
        came_back: dict = {}

        def after(sql):
            if (threading.current_thread().name == "worker" and sql.startswith("SELECT tid FROM oauth_logouts")
                    and not came_back):
                _in_thread("sign-in", lambda: self.a._issue(self.UP, self.cid, "ann"), came_back).join(10)
        with sql_hook(after=after):
            _in_thread("worker", self.b._logouts_pg, {}).join(15)
        self.assertIsInstance(came_back.get("sign-in"), dict)
        self.assertEqual(ended, [])
        self.assertEqual(self.a.resolve(came_back["sign-in"]["access_token"]), self.UP)

    def test_a_read_that_keeps_meeting_invalidations_answers_nothing(self):
        """Round 3, item E: a read during which cached rows were dropped is read again; when that happens
        again, the answer is None."""
        at = self.first["access_token"]
        real = self.b._fetch_access_pg
        calls = []

        def racing(key, always):
            calls.append(key)
            row = real(key)
            if always or len(calls) == 1:
                with self.b.lock:
                    self.b._invalidate()
            return row
        with mock.patch.object(self.b, "_fetch_access_pg", lambda k: racing(k, True)):
            self.assertIsNone(self.b.resolve(at))
        calls.clear()
        with mock.patch.object(self.b, "_fetch_access_pg", lambda k: racing(k, False)):
            self.assertEqual(self.b.resolve(at), self.UP)               # the second read was clean
        self.assertEqual(len(calls), 2)

    def test_a_new_pair_is_not_cached_when_rows_were_dropped_during_its_transaction(self):
        """Round 3, item F."""
        def after(sql):
            if sql.startswith("INSERT INTO oauth_tokens (kind, key, data) VALUES ('refresh'"):
                with self.a.lock:
                    self.a._invalidate()                                 # another thread ended something
        with sql_hook(after=after):
            got = self.a._issue("up-2", self.cid, "ann")
        akey = self.oauth._sha(got["access_token"])
        self.assertNotIn(akey, self.a.access)
        self.assertNotIn(akey, self.a._checked)
        self.assertEqual(self.a.resolve(got["access_token"]), "up-2")     # the database answers

    def test_a_slow_failed_read_does_not_stretch_the_outage_grace(self):
        """Round 3, item G."""
        at = self.first["access_token"]
        self.assertEqual(self.b.resolve(at), self.UP)                    # a good check now

        def slow(key):
            time.sleep(0.3)
            raise pg_state.Unavailable("down")
        with mock.patch.object(self.oauth, "PG_OUTAGE_GRACE", 0.2), \
                mock.patch.object(self.b, "_fetch_access_pg", slow):
            self.assertIsNone(self.b.resolve(at))

    def test_the_sweep_never_waits_for_a_row_that_another_call_holds(self):
        """Round 3, item I: the sweep skips locked rows (a deadlock with a new pair needs a wait)."""
        with pg_state.session() as db:
            for key in ("ended-1", "ended-2"):
                db.execute("INSERT INTO oauth_tokens VALUES ('access', %s, jsonb_build_object('sealed', '00', "
                           "'tid', %s::text, 'client_id', %s::text, 'exp', 1))", (key, key, self.cid))
        other = pg.connect(schema=pg.SCHEMA)
        try:
            other.execute("SELECT 1 FROM oauth_tokens WHERE key = 'ended-1' FOR UPDATE")   # held, not committed
            self.a._swept = 0.0
            out: dict = {}
            t = _in_thread("sweep", self.a._sweep_pg, out)
            t.join(3)
            self.assertFalse(t.is_alive())                               # it did not wait
            self.assertEqual(table("SELECT key FROM oauth_tokens WHERE key LIKE 'ended-%%'"), [("ended-1",)])
        finally:
            other.rollback()
            other.close()

    # ---------------------------------------------------------------- final review
    def test_a_stale_replay_does_not_end_the_sign_in_that_replaced_it(self):
        """Final review, item 1: a replay read its old `spent` row, then a new code with the same upstream
        token reset that history and made a fresh pair. The replay must end nothing."""
        self.refresh(self.a, self.first["refresh_token"])
        self.t[0] += 3600
        read, go = threading.Event(), threading.Event()

        def after(sql):
            if (threading.current_thread().name == "replay"
                    and sql.startswith("SELECT data FROM oauth_tokens WHERE kind = 'spent' AND key = %s")
                    and "FOR UPDATE" not in sql and not read.is_set()):
                read.set()
                go.wait(5)
        out: dict = {}
        with sql_hook(after=after):
            t = _in_thread("replay", lambda: self.refresh(self.b, self.first["refresh_token"]), out)
            self.assertTrue(read.wait(5))
            fresh = self.a._issue(self.UP, self.cid, "ann")               # the new sign-in (a code)
            go.set()
            t.join(10)
        self.assertIsInstance(out["replay"], self.oauth.OAuthError)
        self.assertEqual(out["replay"].status, 400)
        self.assertEqual(self.a.resolve(fresh["access_token"]), self.UP)
        self.refresh(self.a, fresh["refresh_token"])                     # still alive

    def test_a_failed_logout_survives_an_outage_at_its_release_and_is_done_later(self):
        """Final review, item 2: the row is claimed with a lease, deleted only after the logout worked."""
        tid = self.oauth._sha(self.UP)
        with pg_state.session() as db:
            db.execute("DELETE FROM oauth_tokens")
            db.execute("INSERT INTO oauth_logouts (tid) VALUES (%s)", (tid,))

        down = threading.Event()

        def broken(_):
            down.set()                                                    # from now on the database is down too
            raise OSError("the users store is down")
        self.a.on_drop = None
        self.a.on_drop_tid = broken

        def before(sql):
            if down.is_set():
                raise pg_state.Unavailable("down")                        # no write after the failed logout
        with mock.patch.object(self.oauth, "LOGOUT_LEASE", 0.3, create=True), sql_hook(before=before):
            self.a._logout_hint = True
            self.a._logouts_pg()
        self.assertEqual(table("SELECT tid FROM oauth_logouts"), [(tid,)])     # not lost
        time.sleep(0.4)                                                   # the lease ran out
        ended: list = []
        self.b.on_drop = None
        self.b.on_drop_tid = ended.append
        self.b._logout_hint = True
        self.b._logouts_pg()
        self.assertEqual(ended, [tid])
        self.assertEqual(table("SELECT count(*) FROM oauth_logouts"), [(0,)])

    def test_the_outage_fallback_never_answers_from_an_entry_dropped_during_the_read(self):
        """Final review, item 3."""
        at = self.first["access_token"]
        self.assertEqual(self.b.resolve(at), self.UP)                   # a good check: inside the grace

        def ended_then_down(key):
            with self.b.lock:
                self.b._invalidate()                                     # another thread ended a sign-in
            raise pg_state.Unavailable("down")
        with mock.patch.object(self.oauth, "PG_RECHECK", 0), \
                mock.patch.object(self.b, "_fetch_access_pg", ended_then_down):
            self.assertIsNone(self.b.resolve(at))

    def test_a_code_and_the_sweep_do_not_deadlock_on_a_pending_logout(self):
        """Final review, item 4: the code path touches oauth_logouts only after all its token rows. The
        code is paused right after that statement; the sweep runs meanwhile on a row the code wants to
        prune. In the old order the two waited for each other and Postgres aborted one."""
        tid = self.oauth._sha(self.UP)
        with pg_state.session() as db:
            db.execute("DELETE FROM oauth_tokens")          # the sign-in holds no live row: only the ended one
            db.execute("INSERT INTO oauth_logouts (tid) VALUES (%s)", (tid,))
            db.execute("INSERT INTO oauth_tokens VALUES ('access', 'ended-r', jsonb_build_object('sealed', '00', "
                       "'tid', %s::text, 'client_id', %s::text, 'exp', 1, 'created', 1))", (tid, self.cid))
        paused = threading.Event()

        def after(sql):
            if threading.current_thread().name == "code" and sql.startswith("DELETE FROM oauth_logouts WHERE tid"):
                paused.set()
                time.sleep(0.5)
        out: dict = {}
        self.a._swept = 0.0
        with mock.patch.object(self.oauth, "TOKENS_PER_CLIENT", 1), sql_hook(after=after):
            code = _in_thread("code", lambda: self.a._issue(self.UP, self.cid, "ann"), out)
            self.assertTrue(paused.wait(5))
            sweep = _in_thread("sweep", self.a._sweep_pg, out)
            code.join(15)
            sweep.join(15)
        self.assertIsInstance(out["code"], dict)                         # not aborted
        self.assertGreater(self.a._swept, 0.0)                           # the sweep did not fail either
        self.assertEqual(table("SELECT count(*) FROM oauth_tokens WHERE key = 'ended-r'"), [(0,)])

    def test_the_client_count_holds_over_two_processes(self):
        """Round 2, item 10: the limit is counted in the database, not in the memory of one process."""
        with mock.patch.object(self.oauth, "PG_RECHECK", 3600, create=True), \
                mock.patch.object(self.oauth, "MAX_CLIENTS", 2):
            other = self.a.register({"redirect_uris": ["http://127.0.0.1:5000/cb"]})["client_id"]
            self.a._seen(other, "bob")                              # every client in use now
            with self.assertRaises(self.oauth.OAuthError) as e:
                self.b.register({"redirect_uris": ["http://127.0.0.1:5000/cb"]})   # B still counts one
        self.assertEqual(e.exception.status, 503)
        self.assertEqual(table("SELECT count(*) FROM oauth_clients"), [(2,)])


@SKIP
class UsersStore(InSchema, _base(test_users, "StoreTest")):
    def test_a_key_is_shown_once_and_only_its_hash_is_kept(self):
        key = self.store.add("Ann", ["api"])
        self.assertTrue(key.startswith(users.KEY_PREFIX))
        raw = json.dumps(table("SELECT rec FROM users"))
        self.assertNotIn(key, raw)
        self.assertNotIn(key[8:], raw)
        self.assertFalse(os.path.exists(self.path))
        (token,) = self.store.all()["ann"]["tokens"].values()
        self.assertEqual((token["start"], token["label"]), (key[:8], "first key"))
        self.assertNotIn("hash", token)

    def test_a_password_signs_in_and_makes_a_sign_in_token(self):
        with mock.patch("builtins.open", side_effect=self._open_users_as_table):
            super().test_a_password_signs_in_and_makes_a_sign_in_token()

    def test_a_reset_link_works_once_and_for_a_short_time(self):
        with mock.patch("builtins.open", side_effect=self._open_users_as_table):
            super().test_a_reset_link_works_once_and_for_a_short_time()

    _real_open = open

    def _open_users_as_table(self, path, *a, **kw):
        """The file tests read users.json to check what is stored: give them the table instead."""
        if path == self.path:
            return io.StringIO(json.dumps({"users": dict(table("SELECT name, rec FROM users"))}))
        return UsersStore._real_open(path, *a, **kw)

    def test_a_file_of_the_first_version_keeps_its_key(self):
        """The first version of users.json comes in through the import, which upgrades it."""
        d = tempfile.mkdtemp(dir=self.tmp.name)
        os.makedirs(os.path.join(d, "logs"))
        with open(os.path.join(d, "users.json"), "w", encoding="utf-8") as f:
            json.dump({"users": {"ann": {"projects": ["api"], "admin": False, "disabled": False,
                                         "key_hash": users._hash("kbk_old"), "key_start": "kbk_old",
                                         "key_issued": 1.0, "last_used": None}}}, f)
        pg_state.import_files(d, d, out=io.StringIO())
        self.assertEqual(self.store.permissions("kbk_old", ["api"])[0], 200)
        self.assertEqual(list(self.store.all()["ann"]["tokens"].values())[0]["label"], "first key")

    def test_a_second_process_sees_the_change(self):
        key = self.store.add("ann", ["api"])
        other = users.Store(self.path)
        self.assertEqual(other.permissions(key, ["api"])[0], 200)
        other.revoke("ann")
        self.assertEqual(self.store.permissions(key, ["api"])[0], 401)

    def test_two_stores_that_save_at_once_do_not_break_each_other(self):
        self.store.add("ann", ["api"])
        other = users.Store(self.path)
        ready, go = threading.Event(), threading.Event()

        def theirs():
            with other._changing():
                ready.set()
                go.wait(5)
                other._users["ann"]["projects"] = ["api", "web"]
                other._save()
        t = threading.Thread(target=theirs)
        t.start()
        self.assertTrue(ready.wait(5))
        mine = threading.Thread(target=lambda: self.store.add("cid", ["api"]))
        mine.start()
        mine.join(0.5)
        self.assertTrue(mine.is_alive(), "the second change waits for the first")
        go.set()
        t.join(5)
        mine.join(5)
        self.assertEqual(self.store.all()["ann"]["projects"], ["api", "web"])
        self.assertIn("cid", other.all())

    def test_the_reset_counter_survives_a_restart(self):
        self.store.add("ann@example.com", ["api"], key=False)
        for _ in range(users.reset_per_day()):
            self.clock[0] += users.RESET_EVERY + 1
            self.store.start_reset("ann@example.com")
        again = users.Store(self.path, now=lambda: self.clock[0] + users.RESET_EVERY + 1)
        with self.assertRaises(users.UserError):
            again.start_reset("ann@example.com")

    def test_a_down_database_is_an_outage_not_a_refusal(self):
        key = self.store.add("ann", ["api"])
        with mock.patch.dict(os.environ, {"KI_DATABASE_URL": "postgresql://ki@127.0.0.1:1/ki"}):
            pg_state.drop_connections()
            try:
                down = users.Store(self.path)
                with mock.patch.object(users, "store", lambda core=None: down):
                    self.assertEqual(users.login({"username": "ann", "password": "one long password"}, None)[0], 503)
                    self.assertEqual(users.permissions(key, ["api"], None)[0], 503)
            finally:
                pg_state.drop_connections()


@SKIP
class UsersHttp(InSchema, _base(test_users, "HttpTest")):
    fresh_tables = False


@SKIP
class UsersFailedSave(InSchema, _base(test_audit4_server, "FailedSave")):
    def test_a_failed_write_in_the_database_rolls_back(self):
        key = self.store.add("ann", ["api"])
        real = pg_state.bump

        def broken(db, name):
            real(db, name)
            raise pg_state.psycopg.errors.DiskFull("could not extend file")
        with mock.patch.object(pg_state, "bump", broken):
            with self.assertRaises(OSError):
                self.store.revoke("ann")
        self.assertEqual(self.store.permissions(key, ["api"])[0], 200)
        self.assertTrue(self.store.all()["ann"]["tokens"])
        self.assertTrue(users.Store(self.store.path).all()["ann"]["tokens"])


@SKIP
class UsersTouch(InSchema, _base(test_audit3_server, "TouchOnBrokenDisk")):
    pass


@SKIP
class UsersQuotas(InSchema, _base(test_audit3_server, "SignInQuotas")):
    pass


@SKIP
class UsersUnderLoad(InSchema, _base(review23, "UsersStoreUnderLoad")):
    def test_the_command_line_waits_for_a_save_of_the_server(self):
        self.store.add("bob", ["api"])
        script = os.path.join(ROOT, "contrib", "users", "plugin.py")
        with self.store._changing():
            cli = subprocess.Popen([sys.executable, script, "--file", self.path, "revoke", "bob"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            time.sleep(1.0)
            self.assertIsNone(cli.poll(), "the command line must wait for the lock")
            self.store._users["ann"]["projects"] = ["api", "web"]
            self.store._save()
        out, err = cli.communicate(timeout=30)
        self.assertEqual(cli.returncode, 0, err)
        rows = dict(table("SELECT name, rec FROM users"))
        self.assertEqual(rows["ann"]["projects"], ["api", "web"])
        self.assertEqual(rows["bob"]["tokens"], {})


# ------------------------------------------------------------------------------------------ build history
@SKIP
class BuildHistory(InSchema, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.patch = mock.patch.object(admin.ki_core, "KI", self.tmp.name)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def cli(self, *args, stdin=None):
        return subprocess.run([sys.executable, os.path.join(BIN, "pg_state.py"), *args], input=stdin,
                              capture_output=True, text=True, timeout=30)

    def test_the_admin_pages_read_the_rows(self):
        for line in ("2026-11-20 03:00:01 exit=0 120s full", "2026-11-21 03:00:01 exit=1 30s full"):
            self.assertEqual(self.cli("log", "builds", line).returncode, 0)
        self.cli("log", "refresh", "2026-11-21 03:00:02 exit=1 31s /srv/api@abc")
        self.assertEqual(admin.builds(), [("11-20 03:00", 120.0, False), ("11-21 03:00", 30.0, True)])
        s = admin.status(None)
        self.assertEqual(s["builds"], ["2026-11-21 03:00:02 exit=1 31s /srv/api@abc"])
        self.assertEqual(len(s["failed"]), 1)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "logs")))

    def test_without_builds_lines_the_refresh_lines_count(self):
        self.cli("log", "refresh", "2026-11-21 03:00:02 exit=0 31s /srv/api@abc")
        self.assertEqual(admin.builds(), [("11-21 03:00", 31.0, False)])

    def test_a_config_error_is_logged_once(self):
        for _ in range(3):
            self.cli("log", "refresh", f"2026-11-21 03:0{_}:00 exit=1 config error: bad", "--unless-last")
        self.assertEqual(len(pg_state.tail("refresh", 10)), 1)

    def test_heads(self):
        self.assertEqual(self.cli("heads", "get").returncode, 1)
        self.cli("heads", "set", stdin="/srv/api abc\nconfig 123\n")
        got = self.cli("heads", "get")
        self.assertEqual((got.returncode, got.stdout), (0, "/srv/api abc\nconfig 123\n"))

    def test_index_history_keeps_sixty_points(self):
        for i in range(65):
            hist = admin._history({"built": f"2026-11-{i:02d}", "nodes": i})
        self.assertEqual(len(hist), 60)
        self.assertEqual(hist[-1]["nodes"], 64)
        self.assertEqual(admin._history({"built": "2026-11-64", "nodes": 99})[-1]["nodes"], 64)

    def test_the_index_page_shows_table_sizes(self):
        page = admin.index_page("", "x", None).decode()
        self.assertIn("server state", page)
        self.assertIn("Storage per index", page)

    def test_a_down_database_is_a_clear_message_on_the_pages(self):
        with mock.patch.dict(os.environ, {"KI_DATABASE_URL": "postgresql://ki@127.0.0.1:1/ki"}):
            pg_state.drop_connections()
            try:
                down = usage.Usage(os.path.join(self.tmp.name, "usage.json"))
                import audit
                for page in (admin.index_page("", "x", down), admin.usage_page("", "x", down),
                             audit.page("", down)[2].encode(),
                             admin.settings_page("", "x"),
                             admin.status_page("", "x", admin.status(None), {"name": "boss"})):
                    self.assertIn("database is not available", page.decode())
                import metrics
                self.assertIn("ki_cursors", metrics.render(down, None))   # /metrics keeps answering
                self.assertEqual(admin.builds(), [])
            finally:
                pg_state.drop_connections()

    def test_ki_writes_its_build_lines_to_the_table(self):
        """bin/ki keep_graph: the line goes to the table, not the file."""
        script = (f'BUILD_START=$(( $(date +%s) - 7 )); BUILD_KIND=test; STEP_TIMES=" | 3s stage"; '
                  f"KI_DATA={self.tmp.name}; KI={ROOT}; PY={sys.executable}; "
                  + _function("keep_graph") + "\ntrue\nkeep_graph\n")
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(pg_state.tail("builds", 1)[0], r"exit=0 [0-9]+s test$")
        self.assertRegex(pg_state.tail("steps", 1)[0], r"exit=0 test \| 3s stage$")
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "logs", "builds.log")))

    def test_ki_writes_its_build_lines_to_the_table_when_python3_has_no_psycopg(self):
        """bin/ki runs `python3` as $PY; the system one has no psycopg. The lines still go to the table:
        keep_graph takes KI_PG_PYTHON (else the checkout's .venv) for pg_state.py, as publish_pg does."""
        plain = _python_without_psycopg(self.tmp.name)
        script = (f'BUILD_START=$(( $(date +%s) - 7 )); BUILD_KIND=test; STEP_TIMES=" | 3s stage"; '
                  f"KI_DATA={self.tmp.name}; KI={ROOT}; PY={plain}; "
                  + _function("keep_graph") + "\ntrue\nkeep_graph\n")
        env = {**os.environ, "KI_PG_PYTHON": sys.executable}
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(pg_state.tail("builds", 1)[0], r"exit=0 [0-9]+s test$")
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "logs", "builds.log")))


def _python_without_psycopg(folder: str) -> str:
    """A `python3` that cannot import psycopg (the interpreter without its site-packages), as the
    system python3 of a machine that has psycopg only in the .venv of the checkout."""
    path = os.path.join(folder, "plain-python", "python3")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
    os.chmod(path, 0o755)
    probe = subprocess.run([path, "-c", "import psycopg"], capture_output=True)
    assert probe.returncode != 0, "the plain python3 imports psycopg"
    return path


def _function(name: str) -> str:
    """The text of one shell function of bin/ki, with step_end, so a test can run it alone."""
    with open(os.path.join(BIN, "ki"), encoding="utf-8") as f:
        text = f.read()
    out = []
    for fn in ("step_end", name):
        start = text.index(f"{fn}() {{")
        out.append(text[start:text.index("\n}\n", start) + 3])
    return "\n".join(out)


@SKIP
class KiRefresh(InSchema, _base(test_audit4_build, "KiRefresh")):
    """bin/ki-refresh with its refresh lines and heads in the tables: the file tests, run again."""

    def setUp(self):
        super().setUp()
        for f in ("pg_state.py", "pg.py", "ki_env.py"):
            import shutil
            shutil.copy2(os.path.join(BIN, f), self.bin)
        # ki-refresh runs `python3`: the one of the venv, which has psycopg.
        self.env["PATH"] = os.path.dirname(sys.executable) + os.pathsep + self.env.get("PATH", "")

    def test_force_while_a_build_runs_exits_75_with_busy(self):
        real = test_audit4_build.read
        refresh = lambda path: "\n".join(pg_state.tail("refresh", 10)) \
            if path.endswith("refresh.log") else real(path)  # noqa: E731
        with mock.patch.object(test_audit4_build, "read", refresh):
            super().test_force_while_a_build_runs_exits_75_with_busy()
        self.assertFalse(os.path.exists(os.path.join(self.home, "logs", "refresh.log")))

    def test_the_heads_are_a_row_and_a_down_database_builds_nothing(self):
        self.assertEqual(self.run_refresh().returncode, 0)
        self.assertEqual(self.builds(), 1)
        self.assertIn("config ", pg_state.kv_get("heads") or "")
        self.assertFalse(os.path.exists(os.path.join(self.home, "logs", "heads.txt")))
        self.assertRegex(pg_state.tail("refresh", 1)[0], r"exit=0 ")
        with pg_state.session() as db:
            db.execute("DELETE FROM state_kv WHERE key = 'heads'")
        down = {**self.env, "KI_DATABASE_URL": "postgresql://ki@127.0.0.1:1/ki"}
        p = subprocess.run(["bash", os.path.join(self.bin, "ki-refresh")], env=down, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertEqual(self.builds(), 1)                # no build every minute while it is down
        self.assertEqual(self.run_refresh().returncode, 0)
        self.assertEqual(self.builds(), 2)                # back, no heads: a build

    def test_a_python3_without_psycopg_uses_the_venv_of_the_checkout(self):
        """Cron and systemd put the system python3 first on PATH; it has no psycopg. ki-refresh takes the
        .venv of its checkout for pg_state.py, so it reads the heads instead of seeing a down database."""
        plain = _python_without_psycopg(self.d)
        venv = os.path.join(self.pkg, ".venv", "bin", "python")
        os.makedirs(os.path.dirname(venv))
        with open(venv, "w", encoding="utf-8") as f:     # a symlink would lose the venv's site-packages
            f.write(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        os.chmod(venv, 0o755)
        self.env["PATH"] = os.path.dirname(plain) + os.pathsep + self.env["PATH"]
        self.env.pop("KI_PG_PYTHON", None)
        p = self.run_refresh()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.builds(), 1)
        self.assertIn("config ", pg_state.kv_get("heads") or "")
        self.assertFalse(os.path.exists(os.path.join(self.home, "logs", "heads.txt")))
        self.assertEqual(self.run_refresh().returncode, 0)
        self.assertEqual(self.builds(), 1)                # the heads were read: no second build

    def test_a_broken_config_is_logged_once(self):
        with open(os.path.join(self.home, "ki.projects.toml"), "w") as f:
            f.write('[[project]]\nname = "one\n')
        for _ in range(2):
            p = self.run_refresh()
            self.assertNotEqual(p.returncode, 0)
            self.assertNotIn("Traceback", p.stdout + p.stderr)
        lines = pg_state.tail("refresh", 10)
        self.assertEqual(len(lines), 1)
        self.assertIn("ki.projects.toml", lines[0])


# ------------------------------------------------------------------------------------------ import
@SKIP
class Import(InSchema, unittest.TestCase):
    def test_the_files_of_a_data_folder_come_in_once(self):
        with tempfile.TemporaryDirectory() as d:
            logs = os.path.join(d, "logs")
            os.makedirs(logs)
            with mock.patch.dict(os.environ, {"KI_DATABASE_URL": ""}):
                lite = usage.Usage(os.path.join(logs, "usage.json"))
                with mock.patch.object(addons, "on", lambda n: True):
                    lite.record("search", "ann", {"q": "payout"}, True, 0.5)
                    lite.record("search", "bob", {"q": "refund"}, False, 1.5)
                    lite.event("ann", "sign-in")
                lite.db.close()
            files = {
                "settings.json": {"contracts": "own", "unknown": "x"},
                "addons.json": ["metrics", "audit"],
                "logs/oauth-clients.json": {"ki-1": {"client_id": "ki-1", "redirect_uris": ["http://127.0.0.1/cb"]}},
                "logs/oauth-tokens.json": {"refresh": {"h1": {"sealed": "00", "tid": "t", "client_id": "ki-1", "created": 1.0}},
                                           "access": {"h2": {"sealed": "00", "tid": "t", "client_id": "ki-1", "exp": 9e12}},
                                           "spent": {"h0": {"tid": "t", "client_id": "ki-1", "when": 1.0}}},
                "users.json": {"users": {"ann": {"projects": ["api"], "admin": True, "disabled": False,
                                                 "created": 1.0, "last_used": None, "tokens": {}}}},
                "logs/index-history.json": [{"built": "2026-11-20 10:00", "nodes": 5}],
            }
            for name, value in files.items():
                with open(os.path.join(d, name), "w") as f:
                    json.dump(value, f)
            with open(os.path.join(logs, "builds.log"), "w") as f:
                f.write("2026-11-20 03:00:01 exit=0 120s full\n2026-11-21 03:00:01 exit=0 100s full\n")
            with open(os.path.join(logs, "refresh.log"), "w") as f:
                f.write("2026-11-21 03:00:02 exit=0 101s /srv/api@abc\n")
            with open(os.path.join(logs, "heads.txt"), "w") as f:
                f.write("/srv/api abc\n")
            first = io.StringIO()
            pg_state.import_files(d, d, out=first)
            counts = self.counts()
            second = io.StringIO()
            pg_state.import_files(d, d, out=second, again=True)   # a forced second run adds nothing twice
            self.assertEqual(self.counts(), counts)
            self.assertIn("0 calls", second.getvalue())
        self.assertEqual(counts, {"usage_calls": 2, "usage_events": 1, "settings": 1,
                                  "addons": 2, "oauth_clients": 1, "oauth_tokens": 3, "users": 1, "build_log": 3,
                                  "index_history": 1, "state_kv": 2})
        u = usage.Usage(os.path.join(d, "logs", "usage.json"))
        self.assertEqual(u.snapshot()["tools"]["search"], {"calls": 2, "errors": 1, "seconds": 2.0})
        self.assertEqual(settings.get("contracts"), "own")
        with mock.patch.dict(os.environ):
            os.environ.pop("KI_ADDONS", None)
            self.assertEqual(addons.enabled(), {"metrics", "audit"})
        self.assertEqual(admin.builds()[-1], ("11-21 03:00", 100.0, False))
        self.assertTrue(users.Store("x").all()["ann"]["admin"])

    def counts(self):
        return {t: table(f"SELECT count(*) FROM {t}")[0][0] for t in pg_state.STATE_TABLES
                if t != "state_rev" and table(f"SELECT count(*) FROM {t}")[0][0]}


@SKIP
class ImportOnce(InSchema, unittest.TestCase):
    """Finding 7 of the audit of 2026-11-27: a second import after the switch must not bring back a user,
    a client or a used token that was deleted in the database since."""

    def setUp(self):
        super().setUp()
        with pg_state.session() as db:
            db.execute("TRUNCATE state_import")
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        d = self.dir.name
        os.makedirs(os.path.join(d, "logs"))
        with open(os.path.join(d, "users.json"), "w") as f:
            json.dump({"users": {"ann": {"projects": ["api"], "admin": True, "disabled": False, "created": 1.0,
                                         "last_used": None, "tokens": {}}}}, f)
        with open(os.path.join(d, "logs", "oauth-clients.json"), "w") as f:
            json.dump({"ki-1": {"client_id": "ki-1", "redirect_uris": ["http://127.0.0.1/cb"]}}, f)
        with open(os.path.join(d, "logs", "oauth-tokens.json"), "w") as f:
            # The last two rows hold numbers that are no finite float: the import leaves them out.
            f.write('{"refresh": {"h1": {"sealed": "00", "tid": "t", "client_id": "ki-1", "created": 1.0},'
                    ' "h9": {"sealed": "00", "tid": "t", "client_id": "ki-1", "created": 1e400}},'
                    ' "access": {"h2": {"sealed": "00", "tid": "t", "client_id": "ki-1", "exp": "soon"}},'
                    ' "spent": {}}')

    def cli(self, *more):
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err), mock.patch.object(sys, "stdout", io.StringIO()):
            code = pg_state.main(["import", "--data", self.dir.name, "--config", self.dir.name, *more])
        return code, err.getvalue()

    def delete_ann_and_the_client(self):
        with pg_state.session() as db:
            db.execute("DELETE FROM users WHERE name = 'ann'")
            db.execute("DELETE FROM oauth_clients")

    def test_a_second_import_is_refused_and_says_why(self):
        self.assertEqual(self.cli(), (0, ""))
        self.delete_ann_and_the_client()                     # an admin deleted them after the switch
        code, err = self.cli()
        self.assertEqual(code, 4)
        self.assertIn("imported", err)
        self.assertIn("--again", err)
        self.assertIn("deleted", err)                        # the message says why
        self.assertEqual(table("SELECT count(*) FROM users"), [(0,)])
        self.assertEqual(table("SELECT count(*) FROM oauth_clients"), [(0,)])
        with self.assertRaises(pg_state.AlreadyImported):
            pg_state.import_files(self.dir.name, self.dir.name, out=io.StringIO())

    def test_a_refused_import_restores_no_user_no_client_and_no_used_token(self):
        self.assertEqual(self.cli()[0], 0)
        self.assertEqual(table("SELECT kind, key FROM oauth_tokens"), [("refresh", "h1")])   # h9 and h2 left out
        with pg_state.session() as db:                       # after the switch:
            db.execute("DELETE FROM users WHERE name = 'ann'")                    # a user deleted
            db.execute("DELETE FROM oauth_clients WHERE client_id = 'ki-1'")      # a client revoked
            db.execute("DELETE FROM oauth_tokens WHERE kind = 'refresh' AND key = 'h1'")   # a token used
            db.execute("INSERT INTO oauth_tokens VALUES ('spent', 'h1', '{\"tid\": \"t\", \"when\": 2}'::jsonb)")
        self.assertEqual(self.cli()[0], 4)
        self.assertEqual(table("SELECT count(*) FROM users"), [(0,)])
        self.assertEqual(table("SELECT count(*) FROM oauth_clients"), [(0,)])
        self.assertEqual(table("SELECT kind FROM oauth_tokens"), [("spent",)])

    def test_two_imports_at_once_run_one_after_the_other_and_the_second_is_refused(self):
        """Round 2, item 2: the check, the writes and the mark are one transaction under one lock."""
        inside = threading.Event()

        def after(sql):
            if threading.current_thread().name == "first" and "FROM state_import" in sql:
                inside.set()
                time.sleep(0.5)
        out: dict = {}
        with sql_hook(after=after):
            t1 = _in_thread("first", lambda: pg_state.import_files(self.dir.name, self.dir.name, out=io.StringIO()), out)
            self.assertTrue(inside.wait(5))
            t2 = _in_thread("second", lambda: pg_state.import_files(self.dir.name, self.dir.name, out=io.StringIO()), out)
            t1.join(10)
            t2.join(10)
        self.assertIsInstance(out["first"], dict)
        self.assertIsInstance(out["second"], pg_state.AlreadyImported)
        self.assertEqual(table("SELECT runs FROM state_import"), [(1,)])

    def test_again_imports_on_purpose(self):
        self.assertEqual(self.cli()[0], 0)
        self.delete_ann_and_the_client()
        self.assertEqual(self.cli("--again")[0], 0)
        self.assertEqual(table("SELECT name FROM users"), [("ann",)])

    def test_a_file_that_cannot_be_read_stops_the_import(self):
        """A broken users.json was skipped without a word and the import marked as done."""
        for name in ("users.json", "addons.json", os.path.join("logs", "oauth-clients.json")):
            path = os.path.join(self.dir.name, name)
            before = open(path, "rb").read() if os.path.exists(path) else None
            with self.subTest(name):
                with open(path, "w") as f:
                    f.write('{"half": ')
                code, err = self.cli()
                self.assertEqual(code, 2)
                self.assertIn(os.path.basename(name), err)
                for left in ("state_import", "users", "oauth_clients", "oauth_tokens"):
                    self.assertEqual(table(f"SELECT count(*) FROM {left}"), [(0,)], left)
            if before is None:
                os.unlink(path)
            else:
                with open(path, "wb") as f:
                    f.write(before)
        self.assertEqual(self.cli()[0], 0)                   # repaired: the next run does it all
        self.assertEqual(table("SELECT name FROM users"), [("ann",)])

    def test_a_failed_import_is_not_marked_done(self):
        with mock.patch.object(pg_state, "_mark_imported", side_effect=pg_state.Unavailable("down")):
            self.assertEqual(self.cli()[0], 3)
        self.assertEqual(table("SELECT count(*) FROM state_import"), [(0,)])
        self.assertEqual(table("SELECT count(*) FROM users"), [(0,)])          # nothing half done
        self.assertEqual(table("SELECT count(*) FROM oauth_clients"), [(0,)])
        self.assertEqual(self.cli()[0], 0)                   # the next run may finish the work

    def test_the_migration_marks_a_database_that_holds_state_already(self):
        with pg_state.session() as db:
            db.execute("INSERT INTO users VALUES ('ann', '{}'::jsonb)")
            db.execute("DROP TABLE state_import")
            db.execute("DELETE FROM migrations WHERE name LIKE '033_%'")
        db = pg.connect(schema=pg.SCHEMA)
        try:
            pg.migrate(db)
        finally:
            db.close()
        self.assertEqual(table("SELECT count(*) FROM state_import"), [(1,)])
        self.assertEqual(self.cli()[0], 4)


if READY:
    import test_sso
else:
    test_sso = None


@SKIP
class UsersSsoStore(InSchema, _base(test_sso, "StoreSsoTest")):
    """Single sign-on against the users table: the same answers as the file store."""


@SKIP
class UsersSsoReviewStore(InSchema, _base(test_sso, "ReviewStoreTest")):
    """Account linking, group denial and SCIM replace rules against the users table."""


@SKIP
class UsersSsoReviewPlugin(InSchema, _base(test_sso, "ReviewPluginTest")):
    """A failed SCIM PATCH rolls back in Postgres too; SSO-only fails closed."""


@SKIP
class UsersSsoRound3(InSchema, _base(test_sso, "Round3StoreTest")):
    """Round 3: trusted e-mail for a new account, qualified SCIM paths, the callback under one transaction."""


@SKIP
class UsersSsoHttp(InSchema, _base(test_sso, "HttpSsoTest")):
    """Both browser sign-ins and SCIM with the users and the SCIM groups in Postgres."""
    fresh_tables = False

    def test_scim_groups_live_in_the_database(self):
        with mock.patch.dict(os.environ, {"KI_SCIM_TOKEN": test_sso.SCIM_TOKEN}):
            status, group = self.scim("POST", "/Groups", {"displayName": "pg-group"})
            self.assertEqual(status, 201, group)
            (value,) = [r[0] for r in table("SELECT value FROM state_kv WHERE key = 'users.groups'")]
            self.assertIn(group["id"], json.loads(value))
            other = test_sso.users.Store(os.path.join(self._files.name, "unused.json"))   # another process
            self.assertEqual(other.scim_groups("nobody"), [])
            self.assertIn(group["id"], other._groups)
            self.assertFalse(os.path.exists(os.path.join(self._files.name, "unused.json")))
            self.assertEqual(self.scim("DELETE", f"/Groups/{group['id']}")[0], 204)


@SKIP
class SsoStateAcrossReplicas(InSchema, unittest.TestCase):
    """A sign-in started on one replica ends on another: the state lives in state_kv and works once."""

    def test_one_replica_starts_another_takes_the_callback_once(self):
        import urllib.parse
        sso = test_sso.sso
        meta = {"issuer": test_sso.ISS, "authorization_endpoint": test_sso.ISS + "/auth",
                "token_endpoint": test_sso.ISS + "/t", "jwks_uri": test_sso.ISS + "/k"}
        cfg = {"issuer": test_sso.ISS, "client_id": test_sso.AUD, "redirect_uri": "https://ki.example.com/sso/callback",
               "scopes": "openid"}

        def replica():
            return sso.Provider(dict(cfg), fetch=lambda url, data=None, headers=None: (200, json.dumps(meta).encode()),
                                states=sso.PgStates(pg_state))

        def rows():
            return table("SELECT key, value FROM state_kv WHERE key LIKE %s", "sso.state:%")

        a, b = replica(), replica()
        url, browser = a.start("page")
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
        self.assertEqual(len(rows()), 1)
        self.assertNotIn(state, json.dumps(rows()))        # the key is a hash of the state
        self.assertEqual(b.take_state(state, browser)["purpose"], "page")
        with self.assertRaisesRegex(sso.SSOError, "unknown"):
            a.take_state(state, browser)
        a.start("page")                                     # an old one goes at the next start
        with pg_state.session() as db:
            db.execute("UPDATE state_kv SET updated_at = now() - interval '1 hour' WHERE key LIKE 'sso.state:%'")
        a.start("page")
        self.assertEqual(len(rows()), 1)

    def test_the_plugin_uses_the_shared_states_with_postgres(self):
        env = {"KI_SSO_ISSUER": test_sso.ISS, "KI_SSO_CLIENT_ID": test_sso.AUD, "KI_PUBLIC_URL": "https://ki.example.com"}
        with mock.patch.dict(os.environ, env), mock.patch.object(test_sso.users, "mail_config", lambda core=None: {}):
            self.assertIsInstance(test_sso.users.provider().states, test_sso.sso.PgStates)


# ------------------------------------------------------------------------------ several replicas
@SKIP
class CodeLinesAcrossReplicas(InSchema, unittest.TestCase):
    """bin/code_guard.py counts the lines of code a user got today in `state_kv`, so the daily limit holds
    over every server process (several Kubernetes replicas). The count must be one atomic add: a read, then
    a write, loses the lines of a process that wrote in between."""

    def test_concurrent_charges_are_all_counted(self):
        import code_guard
        threads, each, lines = 8, 25, 3
        start = threading.Barrier(threads)
        errors = []

        def one_process():
            try:
                start.wait()
                for _ in range(each):
                    code_guard._shared_lines("ann", "2026-12-03", lines)
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        ts = [threading.Thread(target=one_process) for _ in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        self.assertEqual(errors, [])
        self.assertEqual(pg_state.kv_get("code_lines:ann:2026-12-03"), str(threads * each * lines))

    def test_kv_add_starts_from_zero_and_returns_the_total(self):
        self.assertEqual(pg_state.kv_add("n", 5), 5)
        self.assertEqual(pg_state.kv_add("n", 0), 5)
        self.assertEqual(pg_state.kv_add("n", 2), 7)
        self.assertEqual(pg_state.kv_get("n"), "7")


if __name__ == "__main__":
    unittest.main()
