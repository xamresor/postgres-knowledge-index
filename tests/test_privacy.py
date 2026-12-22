#!/usr/bin/env python3
"""bin/privacy.py with the file backend: the retention setting, pruning of every log of personal data, and the
GDPR export and erase of one person (`ki privacy`)."""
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

import settings  # noqa: E402

DAY = 86400


def stamp(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = os.path.join(self.tmp.name, "logs")
        os.makedirs(self.logs)
        env = mock.patch.dict(os.environ, {"KI_HOME": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        for name in ("KI_RETENTION_DAYS", "KI_RETENTION_ARGS_DAYS", "KI_USAGE_FILE"):
            os.environ.pop(name, None)
        settings._cache.clear()
        self.addCleanup(settings._cache.clear)

    def usage(self, name: str = "usage"):
        from usage import Usage
        u = Usage(os.path.join(self.logs, f"{name}.json"))
        self.addCleanup(u.db.close)
        return u

    @staticmethod
    def row(u, ts, user, arg="q", tool="search"):
        u.db.execute("INSERT INTO calls (ts, tool, user, project, ok, seconds, arg) VALUES (?,?,?,?,?,?,?)",
                     (ts, tool, user, "all", 1, 0.1, arg))

    @staticmethod
    def event(u, ts, user, action="sign-in"):
        u.db.execute("INSERT INTO events (ts, user, action, detail) VALUES (?,?,?,?)", (ts, user, action, "d"))


class RetentionSetting(Base):
    def test_default_is_90_and_zero_keeps_forever(self):
        import privacy
        self.assertEqual(privacy.retention_days(), 90)
        self.assertEqual(privacy.args_days(), 0)
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "0"}):
            self.assertEqual(privacy.retention_days(), 0)
            self.assertIsNone(privacy.cutoff())
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "30"}):
            self.assertAlmostEqual(privacy.cutoff(1_000_000_000), 1_000_000_000 - 30 * DAY)

    def test_a_bad_value_reads_as_the_default(self):
        import privacy
        for bad in ("-3", "abc", "1.5"):
            with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": bad}):
                self.assertEqual(privacy.retention_days(), 90, bad)

    def test_the_page_value_any_whole_number_from_1_or_0(self):
        settings.set_value("retention_days", "45")
        self.assertEqual(settings.get("retention_days"), "45")
        settings.set_value("retention_days", "0")
        self.assertEqual(settings.get("retention_days"), "0")
        for bad in ("-1", "x", ""):
            with self.assertRaises(ValueError):
                settings.set_value("retention_days", bad)
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "7"}):
            with self.assertRaises(settings.Locked):
                settings.set_value("retention_days", "8")

    def test_the_settings_page_says_what_is_kept(self):
        import admin
        settings.set_value("retention_days", "30")
        settings.set_value("retention_args_days", "7")
        html = admin.settings_page("", "csrf").decode()
        self.assertIn("Kept:", html)
        self.assertIn("for 30 days", html)
        self.assertIn("blanked after 7 days", html)
        self.assertIn('type="number" name="value"', html)
        self.assertIn("ki privacy erase --user", html)

    def test_oauth_forgets_used_tokens_with_the_retention(self):
        import oauth
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "30"}):
            self.assertEqual(oauth.spent_days(), 30)
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "0"}):
            self.assertEqual(oauth.spent_days(), oauth.SPENT_DAYS)
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "365"}):
            self.assertEqual(oauth.spent_days(), oauth.SPENT_DAYS)


class Pruning(Base):
    def test_old_calls_and_events_go_args_are_blanked_counts_stay(self):
        u = self.usage()
        now = time.time()
        self.row(u, now - 20 * DAY, "ann", "too old")
        self.row(u, now - 5 * DAY, "ann", "old question")
        self.row(u, now - 1 * DAY, "bob", "fresh question")
        self.event(u, now - 20 * DAY, "ann")
        self.event(u, now - 1 * DAY, "bob")
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "10", "KI_RETENTION_ARGS_DAYS": "3"}):
            u._prune()
        rows = sorted(u.db.execute("SELECT user, arg FROM calls").fetchall())
        self.assertEqual(rows, [("ann", ""), ("bob", "fresh question")])
        self.assertEqual(u.db.execute("SELECT user FROM events").fetchall(), [("bob",)])
        self.assertEqual(u.snapshot()["tools"]["search"]["calls"], 2)

    def test_zero_keeps_everything(self):
        u = self.usage()
        self.row(u, time.time() - 900 * DAY, "ann")
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "0"}):
            u._prune()
        self.assertEqual(u.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 1)

    def test_code_alerts_older_than_the_retention_go(self):
        import privacy
        now = time.time()
        with open(privacy.alerts_file(), "w") as f:
            f.write(f"{stamp(now - 40 * DAY)} user ann opened 300 different code files in the hour x\n"
                    f"{stamp(now - 1 * DAY)} user bob opened 250 different code files in the hour y\n")
        with mock.patch.dict(os.environ, {"KI_RETENTION_DAYS": "30"}):
            self.usage()._prune()
        with open(privacy.alerts_file()) as f:
            self.assertEqual([x.split()[3] for x in f.read().splitlines()], ["bob"])

    def test_old_imported_totals_lose_names_and_arguments(self):
        u = self.usage()
        old = {"since": "2025-01-01", "days": {"2025-01-02": {"search": 3}},
               "tools": {"search": {"calls": 3, "errors": 0, "seconds": 1.0}},
               "users": {"ann": {"search": 3}}, "args": {"search": {"payout": 3}}}
        u.db.execute("INSERT INTO legacy (snapshot) VALUES (?)", (json.dumps(old),))
        u._prune()
        snap = json.loads(u.db.execute("SELECT snapshot FROM legacy").fetchone()[0])
        self.assertEqual(snap["users"], {})
        self.assertEqual(snap["args"], {})
        self.assertEqual(snap["tools"]["search"]["calls"], 3)

    def test_the_prune_command(self):
        u = self.usage()
        self.row(u, time.time() - 200 * DAY, "ann")
        out = subprocess.run([sys.executable, os.path.join(BIN, "privacy.py"), "prune"], capture_output=True,
                             text=True, env={**os.environ, "KI_RETENTION_DAYS": "100"}, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(u.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 0)


class EraseAndExport(Base):
    def fill(self):
        now = time.time()
        server, local = self.usage("usage"), self.usage("usage-local")
        self.row(server, now - 60, "Ann", "payout job")
        self.row(server, now - 50, "bob", "refund")
        self.row(local, now - 40, "ann", "local question")
        self.event(server, now - 30, "ann", "sign-in")
        self.event(server, now - 20, "bob", "sign-in")
        server.db.execute("INSERT INTO legacy (snapshot) VALUES (?)",
                          (json.dumps({"users": {"ann": {"search": 2}, "bob": {"search": 1}}}),))
        import privacy
        with open(privacy.alerts_file(), "w") as f:
            f.write(f"{stamp(now)} user ann opened 300 different code files in the hour x\n"
                    f"{stamp(now)} user bob opened 300 different code files in the hour x\n")
        with open(os.path.join(self.logs, "oauth-tokens.json"), "w") as f:
            json.dump({"refresh": {"k1": {"user": "ann", "client_id": "c1", "tid": "t", "sealed": "s"},
                                   "k2": {"user": "bob", "client_id": "c1", "tid": "t2", "sealed": "s"}},
                       "access": {"a1": {"user": "ann", "client_id": "c1", "exp": now + 100, "tid": "t", "sealed": "s"}},
                       "spent": {"s1": {"user": "ann", "client_id": "c1", "when": now - 10, "tid": "t"}}}, f)
        with open(os.path.join(self.logs, "oauth-clients.json"), "w") as f:
            json.dump({"c1": {"client_name": "Claude Code", "users": {"ann": int(now), "bob": int(now)}}}, f)
        return server, local

    def test_export_lists_everything_about_one_person_and_no_secret(self):
        self.fill()
        out = subprocess.run([sys.executable, os.path.join(BIN, "privacy.py"), "export", "--user", "ann"],
                             capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertEqual(sorted(c["argument"] for c in data["tool_calls"]), ["local question", "payout job"])
        self.assertEqual([e["action"] for e in data["audit_events"]], ["sign-in"])
        self.assertEqual(len(data["code_alerts"]), 1)
        self.assertEqual(data["usage_totals_before_sqlite"][0]["calls_per_tool"], {"ann": {"search": 2}})
        self.assertEqual(sorted(t["kind"] for t in data["oauth_tokens"]), ["access", "refresh", "spent"])
        self.assertEqual(data["oauth_sign_ins"][0]["client_name"], "Claude Code")
        self.assertNotIn('"sealed"', out.stdout)
        self.assertNotIn("bob", out.stdout)

    def test_erase_deletes_one_person_everywhere_and_nobody_else(self):
        import privacy
        server, local = self.fill()
        n = privacy.erase("ann")
        self.assertEqual(n["tool_calls"], 2)
        self.assertEqual(n["audit_events"], 1)
        self.assertEqual(n["code_alerts"], 1)
        self.assertEqual(n["oauth_tokens"], 3)
        self.assertEqual(n["oauth_sign_ins"], 1)
        self.assertEqual(n["usage_totals_before_sqlite"], 1)
        self.assertEqual(server.db.execute("SELECT user FROM calls").fetchall(), [("bob",)])
        self.assertEqual(local.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 0)
        self.assertEqual(server.db.execute("SELECT user FROM events").fetchall(), [("bob",)])
        left = privacy.export("ann")
        for key in ("tool_calls", "audit_events", "code_alerts", "usage_totals_before_sqlite", "oauth_sign_ins",
                    "oauth_tokens"):
            self.assertEqual(left[key], [], key)
        self.assertEqual(len(privacy.export("bob")["tool_calls"]), 1)
        self.assertEqual(len(privacy.export("bob")["oauth_tokens"]), 1)

    def test_admin_actions_that_name_the_account(self):
        import privacy
        u = self.usage()
        now = time.time()
        for i, (user, action, detail) in enumerate((
                ("boss", "user save", "Bob.Smith"), ("?", "password set", "bob.smith"), ("boss", "user add", "bob.smithers"),
                ("boss", "setting", "bob.smith"), ("bob.smith", "sign-in", ""))):
            u.db.execute("INSERT INTO events (ts, user, action, detail) VALUES (?,?,?,?)", (now + i, user, action, detail))
        data = privacy.export("bob.smith")
        self.assertEqual([(e["action"], e["account"]) for e in data["admin_actions_on_account"]],
                         [("user save", "Bob.Smith"), ("password set", "bob.smith")])
        self.assertNotIn("boss", json.dumps(data))             # who did it is about the admin
        n = privacy.erase("bob.smith")
        self.assertEqual((n["audit_events"], n["names_in_admin_actions"]), (1, 2))
        self.assertEqual(u.db.execute("SELECT user, action, detail FROM events ORDER BY ts").fetchall(),
                         [("boss", "user save", "[erased]"), ("?", "password set", "[erased]"),
                          ("boss", "user add", "bob.smithers"), ("boss", "setting", "bob.smith")])
        self.assertEqual(privacy.export("bob.smith")["admin_actions_on_account"], [])

    def test_every_action_that_names_an_account_is_known(self):
        """The actions of the users plugin as its code writes them: a new one must join NAMED_ACTIONS."""
        import re

        import privacy
        with open(os.path.join(BIN, "..", "contrib", "users", "plugin.py"), encoding="utf-8") as f:
            text = f.read()
        fixed = set(re.findall(r'audit(?:"\])?\("([^"]+)", name', text))
        page = text[text.index("The Users tab."):text.index('req["audit"](f"user {action}"')]
        words = set(re.findall(r'action == "(\w+)"', page)) | {
            w for group in re.findall(r"action in \(([^)]*)\)", page) for w in re.findall(r'"(\w+)"', group)}
        self.assertEqual(fixed | {f"user {w}" for w in words - {"hostsync"}}, set(privacy.NAMED_ACTIONS))

    def test_erase_needs_a_name(self):
        import privacy
        with self.assertRaises(ValueError):
            privacy.erase(" ")

    def test_the_ki_command(self):
        self.fill()
        ki = os.path.join(BIN, "ki")
        out = subprocess.run([ki, "privacy", "erase", "--user", "bob"], capture_output=True, text=True,
                             env=dict(os.environ), timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(json.loads(out.stdout)["deleted"]["tool_calls"], 1)

    def fake_server(self):
        """A process that looks like ki-http of this data folder: `ki-http` on its command line, the usage
        store open."""
        import privacy
        p = subprocess.Popen([sys.executable, "-c", "import sys, time; f = open(sys.argv[2], 'rb'); "
                              "print('up', flush=True); time.sleep(60)", "ki-http", privacy._server_store()],
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(p.stdout.readline().strip(), "up")
        return p

    def test_file_mode_erase_refuses_while_ki_http_runs_on_this_folder(self):
        import privacy
        self.fill()
        server = self.fake_server()
        self.assertEqual(privacy.running_server(), server.pid)
        out = subprocess.run([sys.executable, os.path.join(BIN, "privacy.py"), "erase", "--user", "ann"],
                             capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("ki-http runs", out.stderr)
        self.assertEqual(len(privacy.export("ann")["oauth_tokens"]), 3)        # nothing was deleted
        out = subprocess.run([sys.executable, os.path.join(BIN, "privacy.py"), "erase", "--user", "ann", "--force"],
                             capture_output=True, text=True, env=dict(os.environ), timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("restart it now", out.stderr)
        self.assertEqual(privacy.export("ann")["oauth_tokens"], [])

    def test_a_ki_http_of_another_folder_does_not_count(self):
        import privacy
        p = subprocess.Popen([sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)",
                              "ki-http"], stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        p.stdout.readline()
        self.assertIsNone(privacy.running_server())

    def test_a_failed_account_removal_is_an_error_not_a_success(self):
        import privacy
        self.fill()

        class Broken:
            def all(self):
                return {"ann": {"projects": []}}

            def remove(self, name):
                raise OSError("disk full")
        mod = mock.Mock(store=lambda: Broken())
        with mock.patch.object(privacy, "_account_plugin", return_value=mod):
            n = privacy.erase("ann", account=True)
            self.assertEqual((n["account"], n["tool_calls"]), (0, 2))
            self.assertIn("disk full", n["account_error"])
            with mock.patch.object(privacy, "erase", return_value=dict(n)), \
                    mock.patch("sys.stdout"), mock.patch("sys.stderr") as err:
                self.assertEqual(privacy.main(["erase", "--user", "ann", "--account"]), 1)
            self.assertIn("NOT removed", "".join(c.args[0] for c in err.write.call_args_list))

    def test_imported_json_usage_files_are_removed(self):
        import privacy
        old = {"tools": {"search": {"calls": 1}}, "users": {"ann": {"search": 1}}, "args": {"search": {"q": 1}}}
        with open(os.path.join(self.logs, "usage.json"), "w") as f:
            json.dump(old, f)
        self.usage("usage")                          # imports it, the retention removes the copy
        self.assertEqual(privacy.imported_files(), [])
        self.assertFalse(os.path.exists(os.path.join(self.logs, "usage.json")))
        stale = os.path.join(self.logs, "usage-local.json.imported")      # left by an older version
        with open(stale, "w") as f:
            json.dump(old, f)
        n = privacy.erase("ann")
        self.assertEqual(n["imported_usage_files"], 1)
        self.assertFalse(os.path.exists(stale))


    def test_an_unreadable_oauth_file_or_a_kept_imported_copy_fails_the_erase(self):
        import privacy
        self.fill()
        with open(os.path.join(self.logs, "oauth-tokens.json"), "w") as f:
            f.write("{not json")                                        # broken, not missing: not "nothing"
        os.makedirs(os.path.join(self.logs, "usage-x.json.imported"))   # cannot be removed as a file
        n = privacy.erase("ann")
        self.assertEqual(n["tool_calls"], 2)                            # the rest was done and is counted
        self.assertEqual(n["oauth_sign_ins"], 1)
        errors = " ".join(n["errors"])
        self.assertIn("oauth-tokens.json", errors)
        self.assertIn("usage-x.json.imported", errors)
        with mock.patch.object(privacy, "erase", return_value=dict(n)), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr") as err:
            self.assertEqual(privacy.main(["erase", "--user", "ann"]), 1)
        self.assertIn("oauth-tokens.json", "".join(c.args[0] for c in err.write.call_args_list))

    def test_a_missing_oauth_file_is_nothing_to_erase(self):
        import privacy
        n = privacy.erase("ann")
        self.assertEqual((n["oauth_tokens"], n["oauth_sign_ins"]), (0, 0))
        self.assertNotIn("errors", n)

    def test_a_users_plugin_that_cannot_load_fails_an_erase_with_account(self):
        import plugins
        import privacy
        self.fill()
        with mock.patch.object(plugins, "installed", return_value={"users": "/x/plugin.py"}), \
                mock.patch.object(plugins, "load", side_effect=ImportError("broken plugin")):
            n = privacy.erase("ann", account=True)
            self.assertIn("broken plugin", n["account_error"])
            self.assertEqual(n["tool_calls"], 2)
            self.assertNotIn("account_error", privacy.erase("bob"))      # without --account it is not asked



class Failures(Base):
    """A file or a store that exists but fails is never taken for empty: the erase names it, does the rest,
    shows the counts and exits 1; the export names it and exits 1 without a traceback."""

    fill = EraseAndExport.fill

    def errs(self, err) -> str:
        return "".join(c.args[0] for c in err.write.call_args_list)

    def main_erase(self, n, *args) -> tuple[int, str]:
        import privacy
        with mock.patch.object(privacy, "erase", return_value=dict(n)), \
                mock.patch("sys.stdout") as out, mock.patch("sys.stderr") as err:
            code = privacy.main(["erase", "--user", "ann", *args])
        return code, self.errs(err), "".join(c.args[0] for c in out.write.call_args_list)

    def test_an_unreadable_alert_log_fails_the_erase_and_the_rest_runs(self):
        import privacy
        self.fill()
        os.remove(privacy.alerts_file())
        os.makedirs(privacy.alerts_file())                  # exists, cannot be read as a file
        n = privacy.erase("ann")
        self.assertEqual((n["tool_calls"], n["oauth_tokens"]), (2, 3))
        self.assertIn("code-alerts.log", " ".join(n["errors"]))
        code, err, out = self.main_erase(n)
        self.assertEqual(code, 1)
        self.assertIn("code-alerts.log", err)
        self.assertIn('"tool_calls": 2', out)

    def test_a_failed_write_is_reported_and_the_later_stages_still_run(self):
        import privacy
        self.fill()
        stale = os.path.join(self.logs, "usage-old.json.imported")
        with open(stale, "w") as f:
            f.write("{}")
        real = privacy._write_json

        def broken(path, data):
            if path.endswith("oauth-tokens.json"):
                raise OSError(28, "No space left on device")
            return real(path, data)

        class Accounts:
            gone: list = []

            def all(self):
                return {"ann": {"projects": []}}

            def remove(self, name):
                self.gone.append(name)
        mod = mock.Mock(store=lambda: Accounts())
        with mock.patch.object(privacy, "_write_json", side_effect=broken), \
                mock.patch.object(privacy, "_account_plugin", return_value=mod):
            n = privacy.erase("ann", account=True)
        self.assertIn("oauth-tokens.json", " ".join(n["errors"]))
        self.assertEqual(n["oauth_tokens"], 0)              # not written: not counted as deleted
        self.assertEqual((n["oauth_sign_ins"], n["code_alerts"], n["imported_usage_files"], n["account"]),
                         (1, 1, 1, 1))
        self.assertEqual(Accounts.gone, ["ann"])
        self.assertEqual(self.main_erase(n, "--account")[0], 1)

    def test_a_database_error_fails_the_erase_of_that_store_only(self):
        import privacy
        server, local = self.fill()
        server.db.execute("CREATE TRIGGER no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'locked "
                          "by policy'); END")
        n = privacy.erase("ann")
        self.assertIn("locked by policy", " ".join(n["errors"]))
        self.assertIn("usage.sqlite", " ".join(n["errors"]))
        self.assertEqual(n["tool_calls"], 1)                # the other store; this one rolled back
        self.assertEqual(server.db.execute("SELECT COUNT(*) FROM calls WHERE user = 'Ann'").fetchone()[0], 1)
        self.assertEqual(self.main_erase(n)[0], 1)

    def test_broken_imported_totals_fail_the_erase(self):
        import privacy
        server, _ = self.fill()
        server.db.execute("INSERT INTO legacy (snapshot) VALUES ('{not json')")
        n = privacy.erase("ann")
        self.assertIn("usage.sqlite", " ".join(n["errors"]))

    def test_an_old_store_without_events_or_legacy_tables_is_no_error(self):
        import sqlite3
        import privacy
        path = os.path.join(self.logs, "usage-old.sqlite")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE calls (ts REAL, tool TEXT, user TEXT, project TEXT, ok INTEGER, seconds REAL, "
                   "arg TEXT)")
        db.execute("INSERT INTO calls VALUES (1, 'search', 'ann', 'all', 1, 0.1, 'q')")
        db.commit()
        db.close()
        self.assertEqual(len(privacy.export("ann")["tool_calls"]), 1)
        n = privacy.erase("ann")
        self.assertEqual(n["tool_calls"], 1)
        self.assertNotIn("errors", n)

    def export_cli(self) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, os.path.join(BIN, "privacy.py"), "export", "--user", "ann"],
                              capture_output=True, text=True, env=dict(os.environ), timeout=60)

    def test_export_of_a_corrupt_file_names_it_and_exits_1(self):
        import privacy
        self.fill()
        with open(os.path.join(self.logs, "oauth-tokens.json"), "w") as f:
            f.write("{not json")
        out = self.export_cli()
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("oauth-tokens.json", out.stderr)
        self.assertNotIn("Traceback", out.stderr)
        self.assertEqual(out.stdout, "")
        os.remove(os.path.join(self.logs, "oauth-tokens.json"))
        with open(os.path.join(self.logs, "usage-bad.sqlite"), "w") as f:
            f.write("this is not a database, but it is long enough to be read as a header" * 20)
        out = self.export_cli()
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("usage-bad.sqlite", out.stderr)
        self.assertNotIn("Traceback", out.stderr)
        os.remove(os.path.join(self.logs, "usage-bad.sqlite"))
        os.remove(privacy.alerts_file())
        os.makedirs(privacy.alerts_file())
        out = self.export_cli()
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("code-alerts.log", out.stderr)
        self.assertNotIn("Traceback", out.stderr)

    def test_export_names_the_host_logins_of_the_account(self):
        import privacy

        class Accounts:
            def all(self):
                return {"ann": {"projects": ["api"], "host_logins": ["gitlab:ann"], "tokens": {}}}
        with mock.patch.object(privacy, "_account_plugin", return_value=mock.Mock(store=lambda: Accounts())):
            self.assertEqual(privacy.export("ann")["account"]["host_logins"], ["gitlab:ann"])

    def test_export_fails_when_the_users_plugin_cannot_be_loaded_or_read(self):
        import privacy
        with mock.patch.object(privacy, "_account_plugin", side_effect=ImportError("broken plugin")):
            with self.assertRaises(privacy.ExportError):
                privacy.export("ann")

        class Broken:
            def all(self):
                raise OSError("users.json unreadable")
        with mock.patch.object(privacy, "_account_plugin", return_value=mock.Mock(store=lambda: Broken())):
            with self.assertRaises(privacy.ExportError):
                privacy.export("ann")


class LegacyTransaction(Base):
    """The imported totals are read, changed and written back by the retention of a server (usage._prune) and
    by an erase, in other processes: each holds a write transaction, so neither writes a stale snapshot."""

    @staticmethod
    def ten_days_ago() -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(time.time() - 10 * DAY))

    def legacy(self, u, snap):
        u.db.execute("DELETE FROM legacy")
        u.db.execute("INSERT INTO legacy (snapshot) VALUES (?)", (json.dumps(snap),))

    def test_a_retention_run_does_not_bring_back_an_erased_name(self):
        import threading
        import privacy
        u = self.usage()
        self.legacy(u, {"days": {self.ten_days_ago(): {"search": 1}}, "users": {"ann": {"search": 1}, "bob": {"search": 1}},
                        "args": {"search": {"q": 1}}})
        retention = self.usage()                   # another handle, as another process would have
        os.environ["KI_RETENTION_ARGS_DAYS"] = "1"  # from now on the arguments of these totals are too old
        settings._cache.clear()
        entered, go = threading.Event(), threading.Event()
        real = privacy.legacy_strip

        def slow(snap, now=None):
            entered.set()
            go.wait(5)
            return real(snap, now)
        with mock.patch.object(privacy, "legacy_strip", slow):
            t = threading.Thread(target=retention._prune)
            t.start()
            self.assertTrue(entered.wait(5))
            got: dict = {}
            e = threading.Thread(target=lambda: got.update(privacy.erase("ann")))
            e.start()
            time.sleep(0.4)
            go.set()
            t.join(15)
            e.join(15)
        snap = json.loads(u.db.execute("SELECT snapshot FROM legacy").fetchone()[0])
        self.assertEqual(snap["users"], {"bob": {"search": 1}})
        self.assertEqual(snap["args"], {})
        self.assertEqual(got.get("usage_totals_before_sqlite"), 1)

    def test_an_erase_does_not_bring_back_arguments_the_retention_removed(self):
        import threading
        import privacy
        u = self.usage()
        self.legacy(u, {"days": {self.ten_days_ago(): {"search": 1}}, "users": {"ann": {"search": 1}, "bob": {"search": 1}},
                        "args": {"search": {"q": 1}}})
        entered, go = threading.Event(), threading.Event()
        real = privacy._same
        state = {"first": True}

        def slow(a, b):
            if state["first"]:
                state["first"] = False
                entered.set()
                go.wait(5)
            return real(a, b)
        os.environ["KI_RETENTION_ARGS_DAYS"] = "1"
        settings._cache.clear()
        with mock.patch.object(privacy, "_same", slow):
            e = threading.Thread(target=privacy.erase, args=("ann",))
            e.start()
            self.assertTrue(entered.wait(5))
            from usage import Usage
            t = threading.Thread(target=lambda: Usage(os.path.join(self.logs, "usage.json")).db.close())
            t.start()
            time.sleep(0.4)
            go.set()
            e.join(15)
            t.join(15)
        snap = json.loads(u.db.execute("SELECT snapshot FROM legacy").fetchone()[0])
        self.assertEqual(snap["users"], {"bob": {"search": 1}})
        self.assertEqual(snap["args"], {})


class AlertLock(Base):
    def test_an_alert_written_during_a_rewrite_waits_and_stays(self):
        import code_guard
        import privacy
        import threading
        now = time.time()
        with open(privacy.alerts_file(), "w") as f:
            f.write(f"{stamp(now)} user ann opened 300 x\n")
        entered, go = threading.Event(), threading.Event()

        def keep(line):
            entered.set()
            go.wait(5)
            return "ann" not in line
        t = threading.Thread(target=privacy._rewrite_alerts, args=(keep,))
        t.start()
        self.assertTrue(entered.wait(5))
        w = threading.Thread(target=code_guard.alert, args=("user bob opened 300 y",))
        with mock.patch("sys.stderr"):
            w.start()
            time.sleep(0.3)
            go.set()
            t.join(5)
            w.join(5)
        with open(privacy.alerts_file()) as f:
            self.assertEqual([x.split()[3] for x in f.read().splitlines()], ["bob"])


if __name__ == "__main__":
    unittest.main()
