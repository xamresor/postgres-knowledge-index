#!/usr/bin/env python3
"""How much source code a user of a shared server takes out (bin/code_guard.py): no source code for a
role, a daily quota of lines, an alert on bulk reading. A local server is never limited."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401

import code_guard
import ki_core
import settings


class Guard(unittest.TestCase):
    def setUp(self):
        code_guard.reset()
        self.addCleanup(code_guard.reset)
        env = mock.patch.dict(os.environ, {"KI_DATABASE_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = tmp.name
        p = mock.patch.object(code_guard.paths, "data_home", return_value=self.data)
        p.start()
        self.addCleanup(p.stop)

    def settings(self, lines="off", alert="200"):
        values = {"code_lines_per_day": lines, "code_files_alert_per_hour": alert}
        return mock.patch("settings.get", side_effect=lambda k: values.get(k, settings.REGISTRY[k].default))

    def test_local_server_is_never_limited(self):
        with self.settings(lines="500"):
            code_guard.charge({"a.php": 10_000})
            code_guard.check("code_read")          # no user: nothing raised
        self.assertTrue(code_guard.source_allowed())

    def test_no_source_code_refuses_and_says_what_still_works(self):
        with code_guard.caller("sam", source=False), self.assertRaises(code_guard.Refused) as e:
            code_guard.check("code_read")
        self.assertIn("graph_explain", str(e.exception))

    def test_daily_quota(self):
        with self.settings(lines="500"), code_guard.caller("ann"):
            code_guard.charge({"a.php": 300})
            code_guard.check("code_read")
            code_guard.charge({"b.php": 250})
            with self.assertRaises(code_guard.Refused) as e:
                code_guard.check("code_grep")
        self.assertIn("500 lines of code for today", str(e.exception))
        with self.settings(lines="500"), code_guard.caller("bob"):
            code_guard.check("code_read")          # the quota is per user

    def test_alert_once_per_user_and_hour(self):
        with self.settings(alert="50"), code_guard.caller("eve"), mock.patch("sys.stderr"):
            code_guard.charge({f"f{n}.php": 5 for n in range(40)}, now=1_000_000)
            self.assertEqual(code_guard.recent_alerts(), [])
            code_guard.charge({f"g{n}.php": 5 for n in range(20)}, now=1_000_010)
            code_guard.charge({f"h{n}.php": 5 for n in range(20)}, now=1_000_020)
        alerts = code_guard.recent_alerts()
        self.assertEqual(len(alerts), 1)
        self.assertIn("user eve opened 60 different code files", alerts[0])

    def test_off_means_no_limit_and_no_alert(self):
        with self.settings(lines="off", alert="off"), code_guard.caller("ann"):
            code_guard.charge({f"f{n}.php": 1000 for n in range(5000)})
            code_guard.check("code_read")
        self.assertEqual(code_guard.recent_alerts(), [])


class ThroughTheTools(unittest.TestCase):
    """The tools follow the policy of the caller: the list, the refusal, the counting."""
    def setUp(self):
        code_guard.reset()
        self.addCleanup(code_guard.reset)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.makedirs(os.path.join(tmp.name, "api/app"))
        self.file = os.path.join(tmp.name, "api/app/X.php")
        with open(self.file, "w") as f:
            f.write("".join(f"line {n}\n" for n in range(1, 101)))
        roots = {"api": [("app", os.path.join(tmp.name, "api/app"))]}
        for p in (mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots}),
                  mock.patch.object(ki_core, "PROJECTS", {"api": []}),
                  mock.patch.dict(os.environ, {"KI_DATABASE_URL": ""})):
            p.start()
            self.addCleanup(p.stop)

    def test_no_source_hides_and_refuses_the_code_tools(self):
        with code_guard.caller("sam", source=False):
            names = [t["name"] for t in ki_core.tools()]
            self.assertNotIn("code_read", names)
            self.assertNotIn("code_grep", names)
            self.assertIn("graph_explain", names)
            with self.assertRaises(ki_core.ToolError) as e:
                ki_core.call_tool("code_read", {"path": "api:app/X.php"}, {"api"}, "sam")
        self.assertIn("no source code", str(e.exception))

    def test_lines_read_count_against_the_quota(self):
        values = {"code_lines_per_day": "500", "code_files_alert_per_hour": "off", "contracts": "all"}
        with mock.patch("settings.get", side_effect=lambda k: values.get(k, settings.REGISTRY[k].default)), \
                code_guard.caller("ann"):
            for _ in range(5):
                ki_core.call_tool("code_read", {"path": "api:app/X.php", "lines": 100}, {"api"}, "ann")
            with self.assertRaises(ki_core.ToolError) as e:
                ki_core.call_tool("code_read", {"path": "api:app/X.php"}, {"api"}, "ann")
        self.assertIn("used up", str(e.exception))

    def batch(self, user: dict, source: bool, calls: list) -> str:
        """One `batch` through the team server's own message handler, as this user."""
        from test_oauth import ki_http
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "batch", "arguments": {"calls": calls}}}
        with mock.patch.object(ki_http, "USAGE", None), mock.patch.object(ki_http, "log", lambda m: None):
            reply = ki_http.handle_message(msg, ki_http.Identity(user, ["api"], source=source))
        return json.dumps(reply["result"])

    def test_a_batch_on_the_team_server_runs_as_its_user(self):
        """The calls of a batch run in pool threads: each one still as the user who sent the batch. They ran
        as a local caller once: a user without source access read code through `batch`."""
        calls = [{"tool": "code_read", "args": {"path": "api:app/X.php", "lines": 5}},
                 {"tool": "code_grep", "args": {"pattern": "line 4[0-9]"}},
                 {"tool": "file_info", "args": {"path": "api:app/X.php"}}]
        out = self.batch({"name": "sam"}, False, calls)
        self.assertNotIn("line 1", out)
        self.assertNotIn("line 42", out)
        self.assertNotIn("sha256", out)
        self.assertEqual(out.count("no source code"), 2)
        self.assertIn("line 1", self.batch({"name": "ann"}, True, calls))

    def test_lines_read_through_a_batch_count_against_the_quota(self):
        values = {"code_lines_per_day": "250", "code_files_alert_per_hour": "off", "contracts": "all"}
        read = {"tool": "code_read", "args": {"path": "api:app/X.php", "lines": 100}}
        with mock.patch("settings.get", side_effect=lambda k: values.get(k, settings.REGISTRY[k].default)):
            # with a quota the calls of a batch run in turn: each one sees what the one before it read
            out = self.batch({"name": "ann"}, True, [read, read, read, read])
            self.assertEqual(out.count("used up"), 1)       # 100 + 100 + 100 lines pass 250, the fourth is refused
            self.assertEqual(self.batch({"name": "ann"}, True, [read, read]).count("used up"), 2)

    def test_function_bodies_counted_from_the_answer(self):
        out = ("Source of the best matching functions:\n\nA.store()  /x/A.php:10-14\n```\na\nb\nc\n```\n"
               "\nB.run()  /x/B.php:3-4\n```\nd\n```\n")
        self.assertEqual(ki_core._bodies(out), {"/x/A.php": 3, "/x/B.php": 1})


if __name__ == "__main__":
    unittest.main()


class FromTheUsersPlugin(unittest.TestCase):
    """The flag travels: users plugin record -> permission answer -> ki-http identity."""
    def test_no_source_user_is_told_to_the_server(self):
        import importlib.util
        import json
        spec = importlib.util.spec_from_file_location(
            "ki_plugin_users_guard", os.path.join(os.path.dirname(BIN), "contrib", "users", "plugin.py"))
        users = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(users)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"KI_DATABASE_URL": ""}):
            store = users.Store(os.path.join(tmp, "users.json"))
            key_sam = store.add("sam", ["api"], source=False)
            key_ann = store.add("ann", ["api"])
            status, sam = store.permissions(key_sam, ["api"])
            _, ann = store.permissions(key_ann, ["api"])
            store.update("sam", source=True)
            _, sam_again = store.permissions(key_sam, ["api"])
        self.assertEqual((status, sam["source"]), (200, False))
        self.assertNotIn("source", ann)
        self.assertNotIn("source", sam_again)
        from test_oauth import ki_http
        self.assertFalse(ki_http.Authenticator._verdict(200, json.dumps(sam).encode(), ["api"]).source)
        self.assertTrue(ki_http.Authenticator._verdict(200, json.dumps(ann).encode(), ["api"]).source)


class WholeServer(unittest.TestCase):
    def test_env_takes_source_away_also_locally(self):
        with mock.patch.dict(os.environ, {"KI_NO_SOURCE": "1"}):
            self.assertFalse(code_guard.source_allowed())
            with self.assertRaises(code_guard.Refused):
                code_guard.check("code_read")
        self.assertTrue(code_guard.source_allowed())
