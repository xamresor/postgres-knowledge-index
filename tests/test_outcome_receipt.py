"""How a call ended, and a receipt of what it answered: `_meta["ki/outcome"]` and `_meta["ki/receipt"]`.

* An answer that found nothing, a bad request, a fault inside a tool and a timeout are four different ends.
  A reader of the text can mix them up ("(no results ...)" against "(error: ...)"); a gateway cannot parse
  prose. So a result that is not a plain answer says its end as one word. A plain answer says nothing.
* "Nothing found" and "you may not see it" are the same end on purpose: no existence leak.
* With `KI_RECEIPT_KEY` set, every result carries a receipt: the hash of the text the caller got, the hash
  of its provenance, the tool, the time and a MAC with the server's key. The owner of the key can later
  check that an answer shown to them is the one this server gave. Without the key there is no receipt.
* The working copy of a source file: `provenance: "git"` says when the file differs from its last commit.
"""
from __future__ import annotations

import copy
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from _kitest import BIN

import ki_core
import mcp_rpc

_loader = importlib.machinery.SourceFileLoader("ki_mcp_outcome_test", os.path.join(BIN, "ki-mcp"))
ki_mcp = importlib.util.module_from_spec(importlib.util.spec_from_loader(_loader.name, _loader))
_loader.exec_module(ki_mcp)

CALL = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "code_grep", "arguments": {"pattern": "Order"}}}
ANSWER = "shop-api:app/Order.php:12: class Order"
KEY = "a-long-secret-of-the-server-0123456789"


def _http(call):
    return mcp_rpc.handle_message(CALL, call=call, instructions=lambda: "", log=lambda m: None,
                                  provenance=lambda text, want, led=None: ki_core.provenance(text, None, want, led))["result"]


def _stdio(call):
    with mock.patch.object(ki_core, "call_tool", call), mock.patch.dict(os.environ, {"KI_LOCAL_PATHS": "off"}):
        return ki_mcp.handle(CALL)["result"]


def _raise(exc):
    def call(name, args):
        raise exc
    return call


class Base(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(ki_core, "PROJECTS", {"shop-api": []}),
                  mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: [{"name": "shop-api"}]),
                  mock.patch.object(ki_core, "_heads_text", lambda: "")):
            p.start()
        self.addCleanup(mock.patch.stopall)
        os.environ.pop("KI_RECEIPT_KEY", None)
        ki_core._PROVENANCE_CACHE.clear()


class Outcome(Base):
    def test_the_words(self):
        self.assertEqual(ki_core.outcome(ANSWER), "ok")
        self.assertEqual(ki_core.outcome("(no results in your projects)"), "empty")
        self.assertEqual(ki_core.outcome("(document not found in your projects)"), "empty")
        self.assertEqual(ki_core.outcome("(no such file in the indexed code you may see: app/X.php)"), "empty")
        self.assertEqual(ki_core.outcome("(timed out)"), "timeout")
        self.assertEqual(ki_core.outcome("(error: the docs search is down)"), "error")
        self.assertEqual(ki_core.outcome("anything", fault="bad-request"), "bad-request")

    def test_an_answer_with_a_note_in_brackets_is_an_answer(self):
        self.assertEqual(ki_core.outcome(ANSWER + "\n(no docs indexed for: shop-api; only the code was searched)"), "ok")
        self.assertEqual(ki_core.outcome("(no results in your projects)\n" + ANSWER), "ok")

    def test_a_plain_answer_says_nothing(self):
        for server in (_http, _stdio):
            self.assertNotIn(ki_core.OUTCOME_KEY, server(lambda name, args: ANSWER).get("_meta", {}))

    def test_nothing_found_is_empty_and_not_an_error(self):
        for server in (_http, _stdio):
            got = server(lambda name, args: "(no results in your projects)")
            self.assertFalse(got["isError"])
            self.assertEqual(got["_meta"][ki_core.OUTCOME_KEY], {"version": 1, "status": "empty"})
            self.assertEqual(got["content"][0]["text"], "(no results in your projects)")     # the text stays

    def test_a_bad_request_and_a_fault_differ(self):
        for server in (_http, _stdio):
            bad = server(_raise(ki_core.ToolError("'pattern' is required")))
            fault = server(_raise(RuntimeError("boom")))
            self.assertTrue(bad["isError"] and fault["isError"])
            self.assertEqual(bad["_meta"][ki_core.OUTCOME_KEY]["status"], "bad-request")
            self.assertEqual(fault["_meta"][ki_core.OUTCOME_KEY]["status"], "error")
            self.assertNotIn(ki_core.PROVENANCE_KEY, bad["_meta"])

    def test_a_timeout_is_its_own_end(self):
        self.assertEqual(_http(lambda name, args: "(timed out)")["_meta"][ki_core.OUTCOME_KEY]["status"], "timeout")

    def test_a_project_the_caller_may_not_see_ends_like_an_unknown_one(self):
        unknown = _http(_raise(ki_core.ToolError("unknown or not allowed project: nope")))
        hidden = _http(_raise(ki_core.ToolError("unknown or not allowed project: billing")))
        self.assertEqual(unknown["_meta"], hidden["_meta"])


class Receipt(Base):
    def test_without_a_key_there_is_no_receipt(self):
        for server in (_http, _stdio):
            self.assertNotIn(ki_core.RECEIPT_KEY, server(lambda name, args: ANSWER).get("_meta", {}))

    def test_a_short_key_gives_no_receipt(self):
        with mock.patch.dict(os.environ, {"KI_RECEIPT_KEY": "short"}):
            self.assertNotIn(ki_core.RECEIPT_KEY, _http(lambda name, args: ANSWER).get("_meta", {}))

    def test_with_a_key_every_result_has_one_and_it_checks(self):
        with mock.patch.dict(os.environ, {"KI_RECEIPT_KEY": KEY}):
            for server in (_http, _stdio):
                for call in (lambda name, args: ANSWER, lambda name, args: "(no results in your projects)",
                             _raise(ki_core.ToolError("'pattern' is required"))):
                    got = server(call)
                    rec = got["_meta"][ki_core.RECEIPT_KEY]
                    self.assertEqual(rec["tool"], "code_grep")
                    self.assertEqual(rec["ki"], ki_core.VERSION)
                    self.assertEqual(len(rec["text_sha256"]), 64)
                    self.assertEqual(ki_core.receipt_check(got, KEY), "ok")
                    self.assertEqual(ki_core.receipt_check(json.loads(json.dumps(got)), KEY), "ok")   # after the wire

    def test_the_receipt_names_the_end_and_the_provenance(self):
        with mock.patch.dict(os.environ, {"KI_RECEIPT_KEY": KEY}):
            full = _http(lambda name, args: ANSWER)["_meta"][ki_core.RECEIPT_KEY]
            empty = _http(lambda name, args: "(no results in your projects)")["_meta"][ki_core.RECEIPT_KEY]
        self.assertEqual((full["status"], empty["status"]), ("ok", "empty"))
        self.assertEqual(len(full["provenance_sha256"]), 64)
        self.assertNotIn("provenance_sha256", empty)

    def test_a_changed_answer_does_not_check(self):
        with mock.patch.dict(os.environ, {"KI_RECEIPT_KEY": KEY}):
            got = _http(lambda name, args: ANSWER)
        text = copy.deepcopy(got)
        text["content"][0]["text"] = ANSWER.replace("Order", "Refund")
        self.assertEqual(ki_core.receipt_check(text, KEY), "text changed")
        facts = copy.deepcopy(got)
        facts["_meta"][ki_core.PROVENANCE_KEY]["sources"][0]["path"] = "app/Other.php"
        self.assertEqual(ki_core.receipt_check(facts, KEY), "provenance changed")
        tool = copy.deepcopy(got)
        tool["_meta"][ki_core.RECEIPT_KEY]["tool"] = "code_read"
        self.assertEqual(ki_core.receipt_check(tool, KEY), "bad mac")
        self.assertEqual(ki_core.receipt_check(got, KEY + "x"), "another key")
        bare = copy.deepcopy(got)
        del bare["_meta"][ki_core.RECEIPT_KEY]
        self.assertEqual(ki_core.receipt_check(bare, KEY), "no receipt")

    def test_the_key_never_leaves(self):
        with mock.patch.dict(os.environ, {"KI_RECEIPT_KEY": KEY}):
            got = json.dumps(_http(lambda name, args: ANSWER))
        self.assertNotIn(KEY, got)

    def test_the_command_checks_a_saved_answer(self):
        with mock.patch.dict(os.environ, {"KI_RECEIPT_KEY": KEY}):
            got = _http(lambda name, args: ANSWER)
        tool = os.path.join(BIN, "ki-receipt")
        env = {**os.environ, "KI_RECEIPT_KEY": KEY}
        good = subprocess.run([tool], input=json.dumps({"jsonrpc": "2.0", "id": 1, "result": got}), text=True,
                              capture_output=True, env=env)
        self.assertEqual((good.returncode, good.stdout.split()[0]), (0, "ok"))
        got["content"][0]["text"] += " // edited"
        bad = subprocess.run([tool], input=json.dumps(got), text=True, capture_output=True, env=env)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("text changed", bad.stdout)
        self.assertEqual(subprocess.run([tool], input="{}", text=True, capture_output=True,
                                        env={k: v for k, v in env.items() if k != "KI_RECEIPT_KEY"}).returncode, 2)


def _git(folder: str, *argv: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_AUTHOR_DATE": "2026-12-01T10:00:00+02:00", "GIT_COMMITTER_DATE": "2026-12-01T10:00:00+02:00"}
    return subprocess.run(["git", "-C", folder, "-c", "user.name=Ann Dev", "-c", "user.email=ann@example.com",
                           "-c", "commit.gpgsign=false", *argv], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


class WorkingCopy(unittest.TestCase):
    """`provenance: "git"`: a file that differs from its last commit says so. A gateway that trusts the main
    branch must know when the text it rates was never committed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "api")
        os.makedirs(os.path.join(self.repo, "app"))
        self.file = os.path.join(self.repo, "app", "Order.php")
        with open(self.file, "w") as f:
            f.write("<?php\nclass Order {}\n")
        _git(self.repo, "init", "-q")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "order")
        roots = {"shop-api": [("app", os.path.join(self.repo, "app"))]}
        for p in (mock.patch.object(ki_core, "PROJECTS", {"shop-api": []}),
                  mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: [{"name": "shop-api"}]),
                  mock.patch.object(ki_core, "_heads_text", lambda: ""),
                  mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots})):
            p.start()
        self.addCleanup(mock.patch.stopall)
        ki_core._PROVENANCE_CACHE.clear()

    def _git_of(self, path="app/Order.php", want="git"):
        return ki_core.provenance(f"shop-api:{path}:2: class Order {{}}", want=want)["sources"][0].get("git")

    def test_a_file_as_its_last_commit_says_nothing_more(self):
        self.assertNotIn("state", self._git_of())

    def test_an_edited_file_is_modified(self):
        with open(self.file, "a") as f:
            f.write("// local edit\n")
        got = self._git_of()
        self.assertEqual(got["state"], "modified")
        self.assertEqual(len(got["commit"]), 40)             # the last commit is still named

    def test_a_staged_edit_is_modified_too(self):
        with open(self.file, "a") as f:
            f.write("// staged\n")
        _git(self.repo, "add", "-A")
        self.assertEqual(self._git_of()["state"], "modified")

    def test_a_file_git_never_saw_is_untracked(self):
        with open(os.path.join(self.repo, "app", "New.php"), "w") as f:
            f.write("<?php\nclass New {}\n")
        self.assertEqual(self._git_of("app/New.php"), {"state": "untracked"})

    def test_a_user_without_source_access_still_sees_the_state(self):
        with open(self.file, "a") as f:
            f.write("// local edit\n")
        import code_guard  # noqa: PLC0415
        with mock.patch.object(code_guard, "source_allowed", lambda: False):
            got = self._git_of()
        self.assertEqual(got["state"], "modified")
        self.assertNotIn("author", got)

    def test_the_text_block_says_it(self):
        with open(self.file, "a") as f:
            f.write("// local edit\n")
        facts = ki_core.provenance("shop-api:app/Order.php:2: class Order {}", want="git")
        self.assertIn("working copy modified", ki_core.provenance_text(facts))

    def test_without_git_asked_there_is_no_state(self):
        with open(self.file, "a") as f:
            f.write("// local edit\n")
        self.assertIsNone(self._git_of(want="file"))


if __name__ == "__main__":
    unittest.main()
