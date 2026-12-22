#!/usr/bin/env python3
"""A long tool call as an MCP task (extension `io.modelcontextprotocol/tasks`, revision 2026-07-28; bin/mcp_tasks.py)
and the progress of a waiting call over HTTP, on both servers: bin/ki-mcp (stdio) and bin/ki-http.

The long tool is `docs_scan` of the add-on `docs-cards` with the stand-in model tests/fake_scan_model.py (no paid
call). Skipped without a database, except the class at the end."""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime
from http.server import ThreadingHTTPServer
from unittest import mock

from _pgtest import PgCase

import ki_core
import mcp_tasks

import test_ki_http
import test_pg_docs_scan as scans
from test_ki_http import FakeIdentity, ki_http, load_script
from test_pg_docs_cards import load_plugin

import cards_scan  # noqa: E402  (addons/docs-cards, on the path through test_docs_cards)

ki_mcp = load_script("ki-mcp")
EXT = "io.modelcontextprotocol/tasks"
CAPS = {"io.modelcontextprotocol/clientCapabilities": {"extensions": {EXT: {}}}}
SLOW = {"KI_HTTP_PROGRESS": "on", "FAKE_SCAN_SLEEP": "0.4", "KI_SCAN_JOBS": "1"}
USERS = {   # token -> the answer of the permission webhook
    "ann": (200, {"user": {"id": 1, "username": "ann"}, "projects": ["acme"]}),
    "bob": (200, {"user": {"id": 2, "username": "bob"}, "projects": ["acme"]}),
    "eve": (200, {"user": {"id": 3, "username": "eve"}, "projects": "*"}),
}


def message(method: str, params: dict | None = None, mid=1) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}


def scan_call(caps: bool = True, meta: dict | None = None, **args) -> dict:
    args = {"topic": "most favored nation", "definition": scans.DEFINITION, "hints": [scans.HINT],
            "project": "acme", **args}
    return message("tools/call", {"name": "docs_scan", "arguments": args,
                                  "_meta": {**(CAPS if caps else {}), **(meta or {})}})


def task_call(method: str, tid, caps: bool = True, **more) -> dict:
    return message(f"tasks/{method}", {"taskId": tid, **more, "_meta": CAPS if caps else {}})


class Base(PgCase):
    write, sync, calls, server = scans.Scan.write, scans.Scan.sync, scans.Scan.calls, scans.Scan.server

    def setUp(self):
        scans.Scan.setUp(self)
        env = mock.patch.dict(os.environ, {"KI_LOCAL_PATHS": "off", "KI_SCAN_WAIT": "30"})
        env.start()
        self.addCleanup(env.stop)
        self.start_server()
        self.addCleanup(self.join)

    def start_server(self):
        """This process as a server: the plugin joins the tool list, the projects are those of self.stage."""
        tools, plugin = list(ki_core.TOOLS), load_plugin()
        for name, value in (("TOOLS", tools), ("PLUGIN_TOOLS", dict(ki_core.PLUGIN_TOOLS)),
                            ("LEDGER_TOOLS", set(ki_core.LEDGER_TOOLS)), ("_refresh_projects", lambda: None)):
            p = mock.patch.object(ki_core, name, value)
            p.start()
            self.addCleanup(p.stop)
        for t in plugin.TOOLS:
            ki_core.register_plugin_tool(plugin, t)
        p = mock.patch.object(ki_core, "TOOLS_BY_NAME", {t["name"]: t for t in tools})
        p.start()
        self.addCleanup(p.stop)
        held = self.server()
        held.__enter__()
        self.addCleanup(held.__exit__, None, None, None)

    @staticmethod
    def join():
        for t in list(cards_scan._THREADS.values()):
            t.join(60)

    def until_done(self, send, tid, seconds=60):
        """Poll as a client does -> (the terminal task, every status seen)."""
        seen, end = [], time.monotonic() + seconds
        while time.monotonic() < end:
            got = send(task_call("get", tid))["result"]
            seen.append(got["status"])
            if got["status"] not in ("working", "input_required"):
                return got, seen
            time.sleep(0.1)
        self.fail(f"the task did not end: {seen[-1:]}")

    def jobs(self) -> int:
        n = self.db.execute("SELECT count(*) FROM doc_scan_jobs").fetchone()[0]
        self.db.rollback()
        return n

    # what both transports must do; `send(message) -> answer`
    def flow(self, send):
        # The environment stays as it is until the pass has ended: patch.dict empties and refills it on the way out, and
        # a model command that starts in that moment fails with "Bad address" or runs without its variables (seen
        # under load: the expansion call failed, the answer said so, and one candidate was not found).
        with mock.patch.dict(os.environ, SLOW):
            t0 = time.monotonic()
            made = send(scan_call())["result"]
            self.assertLess(time.monotonic() - t0, 2)          # no wait: KI_SCAN_WAIT is 30 here
            self.assertEqual((made["resultType"], made["status"]), ("task", "working"))
            self.assertNotIn("content", made)
            self.assertGreaterEqual(len(made["taskId"]), 32)
            self.assertIsInstance(made["ttlMs"], int)
            self.assertIsInstance(made["pollIntervalMs"], int)
            first = send(task_call("get", made["taskId"]))["result"]
            self.assertEqual((first["resultType"], first["status"]), ("complete", "working"))
            self.assertNotIn("result", first)
            self.assertEqual((first["taskId"], first["createdAt"]), (made["taskId"], made["createdAt"]))
            done, seen = self.until_done(send, made["taskId"])
        self.assertEqual(done["status"], "completed")
        self.assertIn("working", seen)
        self.assertGreaterEqual(datetime.fromisoformat(done["lastUpdatedAt"]), datetime.fromisoformat(done["createdAt"]))
        self.assertFalse(done["result"]["isError"])
        self.assertIn("4 documents say yes to 'most_favored_nation'", done["result"]["content"][0]["text"])
        self.assertIn("ki/provenance", done["result"]["_meta"])    # the whole result of a call, not only its text
        self.calls()
        again = send(task_call("get", made["taskId"]))["result"]
        self.assertEqual(again["result"]["content"], done["result"]["content"])
        self.assertEqual((self.calls(), self.jobs()), ([], 1))     # reading the result starts nothing
        # the same as the call without tasks gives now
        plain = send(scan_call(caps=False))["result"]
        self.assertEqual(plain["content"], done["result"]["content"])
        return made["taskId"]

    def refused(self, answer, code=-32602):
        self.assertEqual(answer["error"]["code"], code, answer)
        return answer["error"]


class Stdio(Base):
    def test_start_status_result(self):
        self.flow(ki_mcp.handle)

    def test_over_the_pipe(self):
        with mock.patch.dict(os.environ, SLOW), mock.patch("sys.stdout", io.StringIO()) as out:
            ki_mcp.serve([json.dumps(scan_call()), json.dumps(message("ping", mid=2))])
        by_id = {m["id"]: m for m in map(json.loads, out.getvalue().splitlines())}
        self.assertEqual(by_id[1]["result"]["resultType"], "task")
        self.assertEqual(by_id[2]["result"], {})

    def test_a_client_that_does_not_ask_gets_no_task(self):
        got = ki_mcp.handle(scan_call(caps=False))["result"]
        self.assertNotIn("resultType", got)
        self.assertIn("4 documents say yes", got["content"][0]["text"])
        n = self.db.execute("SELECT count(*) FROM doc_scan_jobs WHERE tasks <> '{}'").fetchone()[0]
        self.assertEqual(n, 0)
        # an earlier request that declared the extension does not count for the next one
        with mock.patch.dict(os.environ, {**SLOW, "KI_SCAN_WAIT": "0"}):
            self.assertEqual(ki_mcp.handle(scan_call(topic="second"))["result"]["resultType"], "task")
            got = ki_mcp.handle(scan_call(caps=False, topic="second"))["result"]
            self.assertIn("is running", got["content"][0]["text"])

    def test_what_needs_no_pass_is_answered_at_once(self):
        ki_mcp.handle(scan_call(caps=False))
        got = ki_mcp.handle(scan_call())["result"]              # kept verdicts: the plain result
        self.assertIn("4 documents say yes", got["content"][0]["text"])
        self.assertEqual(self.jobs(), 1)
        got = ki_mcp.handle(scan_call(topic=""))["result"]       # a bad call: its error, no task
        self.assertTrue(got["isError"])
        other = message("tools/call", {"name": "docs_filter", "arguments": {"project": "acme"}, "_meta": CAPS})
        self.assertIn("content", ki_mcp.handle(other)["result"])

    def test_the_id_is_long_and_the_table_keeps_only_its_hash(self):
        with mock.patch.dict(os.environ, SLOW):
            ids = {ki_mcp.handle(scan_call())["result"]["taskId"] for _ in range(3)}   # one pass, three handles
        self.assertEqual((len(ids), self.jobs()), (3, 1))
        stored = json.dumps(self.db.execute("SELECT tasks FROM doc_scan_jobs").fetchone()[0])
        self.db.rollback()
        for tid in ids:
            self.assertGreaterEqual(len(tid), 43)                # 256 random bits
            self.assertNotIn(tid, stored)

    def test_unknown_ids(self):
        for method in ("get", "cancel", "update"):
            for tid in ("nope", "", None, 7, ["x"], "%", "'"):
                self.refused(ki_mcp.handle(task_call(method, tid)))
        job = ki_mcp.handle(scan_call(caps=False)) and self.db.execute("SELECT id FROM doc_scan_jobs").fetchone()[0]
        self.db.rollback()
        self.refused(ki_mcp.handle(task_call("get", str(job))))   # the number of a pass is no handle

    def test_an_expired_task_is_unknown(self):
        tid = ki_mcp.handle(scan_call())["result"]["taskId"]
        with mock.patch.object(mcp_tasks, "TTL", 0.0):
            self.refused(ki_mcp.handle(task_call("get", tid)))

    def test_a_task_method_without_the_capability(self):
        for method in ("get", "cancel", "update"):
            err = self.refused(ki_mcp.handle(task_call(method, "x", caps=False)), -32021)
            self.assertEqual(err["data"], {"requiredCapabilities": {"extensions": {EXT: {}}}})

    def test_cancel(self):
        with mock.patch.dict(os.environ, SLOW), mock.patch.object(cards_scan, "BEAT", 0.2):   # it reads the flag each beat
            tid = ki_mcp.handle(scan_call())["result"]["taskId"]
            self.assertEqual(ki_mcp.handle(task_call("cancel", tid))["result"], {"resultType": "complete"})
            done, _seen = self.until_done(ki_mcp.handle, tid)
        self.assertEqual(done["status"], "cancelled")
        self.assertNotIn("result", done)
        self.assertEqual(ki_mcp.handle(task_call("cancel", tid))["result"], {"resultType": "complete"})

    def test_a_task_goes_on_answering_when_its_add_on_is_switched_off(self):
        with mock.patch.dict(os.environ, SLOW), mock.patch.object(cards_scan, "BEAT", 0.2):
            tid = ki_mcp.handle(scan_call())["result"]["taskId"]
            with mock.patch.object(ki_core, "plugin_off", lambda n: "docs-cards" if n in ki_core.PLUGIN_TOOLS else None):
                self.assertNotIn(EXT, ki_mcp.handle(message("server/discover"))["result"]["capabilities"]["extensions"])
                self.assertEqual(ki_mcp.handle(task_call("get", tid))["result"]["status"], "working")
                self.refused(ki_mcp.handle(task_call("get", "nope")))
                self.assertEqual(ki_mcp.handle(task_call("cancel", tid))["result"], {"resultType": "complete"})
                done, _seen = self.until_done(ki_mcp.handle, tid)
                self.assertEqual(done["status"], "cancelled")
                again = ki_mcp.handle(scan_call())["result"]         # no new work starts
                self.assertTrue(again["isError"])
                self.assertEqual(self.jobs(), 1)

    def test_cancel_after_the_end_changes_nothing(self):
        tid = ki_mcp.handle(scan_call())["result"]["taskId"]
        self.until_done(ki_mcp.handle, tid)
        ki_mcp.handle(task_call("cancel", tid))
        self.assertEqual(ki_mcp.handle(task_call("get", tid))["result"]["status"], "completed")

    def test_update_is_acknowledged(self):
        tid = ki_mcp.handle(scan_call())["result"]["taskId"]     # no task here asks for input: nothing to match
        self.assertEqual(ki_mcp.handle(task_call("update", tid, inputResponses={"a": {}}))["result"],
                         {"resultType": "complete"})

    def test_another_process_answers_for_the_task(self):
        with mock.patch.dict(os.environ, SLOW):
            tid = ki_mcp.handle(scan_call())["result"]["taskId"]
            with mock.patch.object(cards_scan, "OWNER", "elsewhere:1"), mock.patch.object(cards_scan, "_THREADS", {}):
                self.assertEqual(ki_mcp.handle(task_call("get", tid))["result"]["status"], "working")
                done, _seen = self.until_done(ki_mcp.handle, tid)
        self.assertIn("4 documents say yes", done["result"]["content"][0]["text"])

    def test_a_second_worker_process_gives_the_state_and_the_result(self):
        code = ("import json, sys, test_pg_mcp_tasks as t\n"
                "case = t.Stdio(); case.stage = sys.argv[1]; case.start_server()\n"
                "done, seen = case.until_done(t.ki_mcp.handle, sys.argv[2])\n"
                "print(json.dumps([seen[0], done, t.cards_scan.OWNER]))\n")
        with mock.patch.dict(os.environ, {"FAKE_SCAN_SLEEP": "1.5", "KI_SCAN_JOBS": "1"}):
            tid = ki_mcp.handle(scan_call())["result"]["taskId"]
            other = subprocess.run([sys.executable, "-c", code, self.stage, tid], capture_output=True, text=True,
                                   cwd=os.path.dirname(os.path.abspath(__file__)), timeout=60)
        self.assertEqual(other.returncode, 0, other.stderr[-2000:])
        first, done, owner = json.loads(other.stdout.splitlines()[-1])
        self.assertNotEqual(owner, cards_scan.OWNER)
        self.assertEqual((first, done["status"]), ("working", "completed"))
        self.assertIn("4 documents say yes", done["result"]["content"][0]["text"])

    def test_a_pass_whose_server_stopped_ends_its_task(self):
        with mock.patch.dict(os.environ, SLOW):
            tid = ki_mcp.handle(scan_call())["result"]["taskId"]
        self.join()
        self.db.execute("UPDATE doc_scan_jobs SET status = 'running', finished_at = NULL, owner = 'elsewhere:1', "
                        "beat_at = now() - interval '10 minutes'")
        self.db.commit()
        got = ki_mcp.handle(task_call("get", tid))["result"]
        self.assertEqual(got["status"], "completed")             # `failed` is for JSON-RPC errors only
        self.assertIn("lost: no sign of life", got["result"]["content"][0]["text"])

    def test_a_dry_run_and_a_limited_pass(self):
        tid = ki_mcp.handle(scan_call(dry_run=True))["result"]["taskId"]
        done, _seen = self.until_done(ki_mcp.handle, tid)
        self.assertIn("[docs_scan dry run: 7 candidates", done["result"]["content"][0]["text"])
        self.assertEqual(self.jobs(), 1)
        with mock.patch.dict(os.environ, {"KI_SCAN_MAX_CALLS": "2", "KI_SCAN_JOBS": "1"}):
            tid = ki_mcp.handle(scan_call())["result"]["taskId"]
            done, _seen = self.until_done(ki_mcp.handle, tid)
        self.assertIn("stopped: KI_SCAN_MAX_CALLS=2", done["result"]["content"][0]["text"])
        self.assertEqual(self.jobs(), 2)

    def test_a_running_pass_of_another_kind_is_not_taken_for_the_answer(self):
        with mock.patch.dict(os.environ, SLOW):
            ki_mcp.handle(scan_call())
            with mock.patch.dict(os.environ, {"KI_SCAN_WAIT": "0"}):
                for more in ({"dry_run": True}, {"definition": "Quite another topic."}, {"hints": ["x"]},
                             {"continue": True}):
                    got = ki_mcp.handle(scan_call(**more))["result"]      # as without tasks
                    self.assertIn("is running", got["content"][0]["text"], more)
        self.join()

    def test_a_new_definition_since_is_said(self):
        tid = ki_mcp.handle(scan_call())["result"]["taskId"]
        self.until_done(ki_mcp.handle, tid)
        ki_mcp.handle(scan_call(caps=False, definition="A party gets the lowest price."))
        got = ki_mcp.handle(task_call("get", tid))["result"]
        self.assertIn("got a new definition after this task", got["result"]["content"][0]["text"])

    def test_the_arguments_of_the_call_shape_the_result(self):
        props = ki_core.TOOLS_BY_NAME["docs_scan"]["inputSchema"]["properties"]     # what every tool of a server has
        props.update(page_length={"type": "integer"}, provenance={"type": "string"})
        tid = ki_mcp.handle(scan_call(show_no=True, page_length=1000, provenance="index"))["result"]["taskId"]
        done, _seen = self.until_done(ki_mcp.handle, tid)
        text = done["result"]["content"][0]["text"]
        self.assertIn("[page 1", text)
        self.assertIn("[provenance:", text)

    def test_discover_names_the_extension_and_initialize_stays(self):
        caps = ki_mcp.handle(message("server/discover"))["result"]["capabilities"]
        self.assertEqual(caps["extensions"][EXT], {})
        self.assertIn("io.modelcontextprotocol/skills", caps["extensions"])
        with mock.patch.object(ki_core, "warm_qmd", lambda: None):
            caps = ki_mcp.handle(message("initialize"))["result"]["capabilities"]
        self.assertNotIn(EXT, caps["extensions"])

    def test_switched_off(self):
        with mock.patch.dict(os.environ, {"KI_MCP_TASKS": "off"}):
            self.assertNotIn(EXT, ki_mcp.handle(message("server/discover"))["result"]["capabilities"]["extensions"])
            self.refused(ki_mcp.handle(task_call("get", "x")), -32601)
            self.assertIn("4 documents say yes", ki_mcp.handle(scan_call())["result"]["content"][0]["text"])


class Http(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(test_ki_http.FAKE_ME, USERS)
        p.start()
        self.addCleanup(p.stop)
        hook = test_ki_http.serve(ThreadingHTTPServer(("127.0.0.1", 0), FakeIdentity))
        auth = ki_http.Authenticator(url=f"http://127.0.0.1:{hook.server_address[1]}/me", ttl=0)
        self.srv = test_ki_http.serve(ki_http.make_server("127.0.0.1", 0, auth, None, oauth_env={}, admins=set(),
                                                          access=False))
        for s in (hook, self.srv):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)

    @contextlib.contextmanager
    def request(self, body, user="ann", accept="application/json, text/event-stream"):
        c = http.client.HTTPConnection(*self.srv.server_address, timeout=60)
        try:
            c.request("POST", "/mcp", json.dumps(body), {"Authorization": f"Bearer {user}", "Accept": accept,
                                                         "Content-Type": "application/json"})
            yield c.getresponse()
        finally:
            c.close()

    def send(self, body, user="ann", status=200):
        with self.request(body, user) as r:
            self.assertEqual(r.status, status)
            self.assertEqual(r.headers["Content-Type"], "application/json")
            return json.loads(r.read())

    def test_start_status_result(self):
        self.flow(self.send)

    def test_only_the_caller_who_started_it(self):
        with mock.patch.dict(os.environ, SLOW):
            tid = self.send(scan_call())["result"]["taskId"]
            unknown = self.refused(self.send(task_call("get", "nope")))
            for user in ("bob", "eve"):                            # the same project, every project
                for method in ("get", "cancel", "update"):
                    self.assertEqual(self.refused(self.send(task_call(method, tid), user)), unknown)
            self.refused(ki_mcp.handle(task_call("get", tid)))      # nor a local caller
            done, _seen = self.until_done(self.send, tid)
        self.assertEqual(done["status"], "completed")              # nobody's cancel stopped it
        for user in ("bob", "eve"):
            self.refused(self.send(task_call("get", tid), user))

    def test_a_grant_that_ended_ends_the_task(self):
        tid = self.send(scan_call())["result"]["taskId"]
        self.until_done(self.send, tid)
        less = {"ann": (200, {"user": {"id": 1, "username": "ann"}, "projects": ["other"]})}
        with mock.patch.dict(test_ki_http.FAKE_ME, less):
            self.refused(self.send(task_call("get", tid)))
        self.assertEqual(self.send(task_call("get", tid))["result"]["status"], "completed")

    def test_a_scan_without_a_project_keeps_the_projects_it_had(self):
        tid = self.send(scan_call(project=""))["result"]["taskId"]
        self.until_done(self.send, tid)
        more = {"ann": (200, {"user": {"id": 1, "username": "ann"}, "projects": ["acme", "other"]})}
        with mock.patch.dict(test_ki_http.FAKE_ME, more):
            text = self.send(task_call("get", tid))["result"]["result"]["content"][0]["text"]
        self.assertIn("projects: acme]", text)

    def test_missing_capability_is_http_400(self):
        self.refused(self.send(task_call("get", "x", caps=False), status=400), -32021)

    def events(self, r) -> tuple[list[dict], int]:
        """The messages of an event stream and the number of its comment lines."""
        self.assertEqual((r.status, r.headers["Content-Type"]), (200, "text/event-stream"))
        self.assertEqual(r.headers["X-Accel-Buffering"], "no")
        messages, comments = [], 0
        for block in r.read().decode().split("\n\n"):
            if block.startswith("data: "):
                messages.append(json.loads(block[6:]))
            elif block.startswith(":"):
                comments += 1
            else:
                self.assertEqual(block, "")
        return messages, comments

    def test_a_waiting_call_streams_its_progress(self):
        with mock.patch.dict(os.environ, SLOW), mock.patch.object(ki_http, "PROGRESS_EVERY", 0.3):
            with self.request(scan_call(caps=False, meta={"progressToken": "p1"})) as r:
                got, comments = self.events(r)
        *progress, last = got
        self.assertGreaterEqual(len(progress), 2)
        self.assertEqual(comments, 0)
        for m in progress:
            self.assertEqual((m["method"], m["params"]["progressToken"]), ("notifications/progress", "p1"))
            self.assertNotIn("id", m)
        numbers = [m["params"]["progress"] for m in progress]
        self.assertEqual(numbers, sorted(set(numbers)))
        self.assertEqual(last["id"], 1)
        self.assertIn("4 documents say yes", last["result"]["content"][0]["text"])

    def test_without_a_token_the_stream_only_stays_alive(self):
        with mock.patch.dict(os.environ, SLOW), mock.patch.object(ki_http, "PROGRESS_EVERY", 0.3):
            with self.request(scan_call(caps=False)) as r:
                got, comments = self.events(r)
        self.assertEqual(len(got), 1)
        self.assertGreaterEqual(comments, 2)

    def test_no_stream_when_nobody_takes_it_or_nothing_waits(self):
        token = {"progressToken": "p1"}
        with mock.patch.dict(os.environ, SLOW), mock.patch.object(ki_http, "PROGRESS_EVERY", 0.3):
            with self.request(scan_call(caps=False, meta=token), accept="application/json") as r:
                self.assertEqual(r.headers["Content-Type"], "application/json")
                self.assertIn("4 documents say yes", json.loads(r.read())["result"]["content"][0]["text"])
            self.send(scan_call(caps=False, meta=token))                    # kept: no wait, plain JSON
            with mock.patch.dict(os.environ, {"KI_HTTP_PROGRESS": "off"}):
                self.send(scan_call(caps=False, meta=token, topic="another one"))

    def test_a_client_that_leaves_ends_the_wait_not_the_pass(self):
        ended = threading.Event()
        real = cards_scan.run

        def run(*a, **k):
            try:
                return real(*a, **k)
            finally:
                ended.set()

        with mock.patch.dict(os.environ, {"FAKE_SCAN_SLEEP": "1.5", "KI_SCAN_JOBS": "1", "KI_HTTP_PROGRESS": "on"}), \
                mock.patch.object(ki_http, "PROGRESS_EVERY", 0.1), mock.patch.object(cards_scan, "run", run):
            with self.request(scan_call(caps=False)) as r:
                r.readline()
                r.close()
            self.assertTrue(ended.wait(6), "the request still waits for a client that left")
            running = self.db.execute("SELECT status FROM doc_scan_jobs").fetchone()[0]
            self.db.rollback()
        self.assertEqual(running, "running")
        self.join()


class NoTaskTools(unittest.TestCase):
    """A server without a tool that can be a task (no database needed)."""

    def test_nothing_is_offered(self):
        with mock.patch.object(ki_core, "PLUGIN_TOOLS", {}):
            caps = ki_mcp.handle(message("server/discover"))["result"]["capabilities"]
            self.assertNotIn(EXT, caps.get("extensions", {}))
            self.assertEqual(ki_mcp.handle(task_call("get", "x"))["error"]["code"], -32601)

    def test_the_capability_is_read_from_the_request_and_never_trusted_to_be_well_formed(self):
        self.assertTrue(mcp_tasks.declared({"_meta": CAPS}))
        for bad in (None, [], {}, {"_meta": None}, {"_meta": []}, {"_meta": {mcp_tasks.CLIENT_CAPS: []}},
                    {"_meta": {mcp_tasks.CLIENT_CAPS: {"extensions": [EXT]}}},
                    {"_meta": {mcp_tasks.CLIENT_CAPS: {"extensions": {EXT: None}}}},
                    {"_meta": {mcp_tasks.CLIENT_CAPS: {"tasks": {}}}}, {"task": {"ttl": 1}}):
            self.assertFalse(mcp_tasks.declared(bad), bad)


if __name__ == "__main__":
    unittest.main()
