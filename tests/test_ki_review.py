#!/usr/bin/env python3
"""bin/ki-review: the diff of a branch, the KI answer as a comment, the shared-server call and the
Bitbucket post, all against fakes on loopback (no real KI server, no real Bitbucket)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _kitest import BIN  # noqa: E402, F401  (bin/ on the path)

loader = importlib.machinery.SourceFileLoader("ki_review", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "addons", "review", "ki-review"))
spec = importlib.util.spec_from_loader(loader.name, loader)
ki_review = importlib.util.module_from_spec(spec)
loader.exec_module(ki_review)

ANSWER = ("## Review context\n\nChanged: 1 file(s), 1 symbol(s) in the graph.\n\n### HTTP routes touched (1)\n"
          "- POST /orders  → OrderController@store  [changed]\n\nTrust: matched by name.")


class Fake(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Fake.seen.append((self.path, self.headers.get("Authorization"), body))
        if self.path == "/mcp":
            out = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": ANSWER}]}}
        else:
            out = {"links": {"html": {"href": "https://bitbucket.example/pr/7#comment-1"}}}
        data = json.dumps(out).encode()
        self.send_response(201 if self.path != "/mcp" else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})


class KiReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        Fake.seen.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = self.tmp.name
        git(self.repo, "init", "-q", "-b", "master")
        with open(os.path.join(self.repo, "a.php"), "w") as f:
            f.write("<?php\n")
        git(self.repo, "add", "a.php")
        git(self.repo, "commit", "-qm", "one")
        with open(os.path.join(self.repo, "a.php"), "a") as f:
            f.write("class A {}\n")
        git(self.repo, "commit", "-qam", "two")
        git(self.repo, "remote", "add", "origin", "git@bitbucket.org:shop/api.git")

    def run_cli(self, *argv, env=None):
        buf = io.StringIO()
        with redirect_stdout(buf), mock.patch.dict(os.environ, env or {}):
            rc = ki_review.main(["--repo", self.repo, "--base", "HEAD~1", *argv])
        return rc, buf.getvalue()

    def test_dry_run_sends_the_diff_and_prints_a_comment(self):
        seen = {}
        with mock.patch.object(ki_review, "ask_local", lambda a: seen.update(a) or ANSWER):
            rc, out = self.run_cli()
        self.assertEqual(rc, 0)
        self.assertIn("+class A {}", seen["diff"])
        self.assertTrue(out.startswith(ki_review.HEADER))
        self.assertIn("**HTTP routes touched (1)**", out)
        self.assertNotIn("## Review context", out)
        self.assertEqual(Fake.seen, [])          # nothing left the machine

    def test_shared_server_and_post(self):
        rc, out = self.run_cli("--ki-url", f"{self.base}/mcp", "--post", "bitbucket", "--pr", "7",
                               env={"KI_TOKEN": "kitok", "BITBUCKET_TOKEN": "bbtok", "BITBUCKET_API": self.base})
        self.assertEqual(rc, 0, out)
        (p1, a1, b1), (p2, a2, b2) = Fake.seen
        self.assertEqual((p1, a1, b1["params"]["name"]), ("/mcp", "Bearer kitok", "review_context"))
        self.assertEqual((p2, a2), ("/repositories/shop/api/pullrequests/7/comments", "Bearer bbtok"))
        self.assertIn("POST /orders", b2["content"]["raw"])
        self.assertIn("comment-1", out)

    def test_post_needs_pr_and_token(self):
        with mock.patch.object(ki_review, "ask_local", lambda a: ANSWER):
            self.assertEqual(self.run_cli("--post", "bitbucket")[0], 1)
            self.assertEqual(self.run_cli("--post", "bitbucket", "--pr", "7", env={"BITBUCKET_TOKEN": ""})[0], 1)

    def test_no_changes(self):
        rc, out = self.run_cli("--head", "HEAD~1")
        self.assertEqual(rc, 0)
        self.assertIn("no changes", out)

    def test_long_answers_are_cut(self):
        text = ki_review.as_comment("## Review context\n\n" + "x" * 50_000)
        self.assertLessEqual(len(text), ki_review.MAX_COMMENT)
        self.assertTrue(text.endswith(ki_review.FOOTER))


if __name__ == "__main__":
    unittest.main()
