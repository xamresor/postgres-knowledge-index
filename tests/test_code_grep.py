#!/usr/bin/env python3
"""code_grep: exact text over the indexed code, only the caller's projects, bad patterns refused."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from _kitest import exe

import ki_core


class CodeGrep(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for proj, rel, text in (("api", "config/billing.php", "'key' => env('BILLING_SECRET'),\n"),
                                ("api", "graphify-out/cache.php", "BILLING_SECRET in a cache\n"),
                                ("web", "src/pay.ts", "const k = 'BILLING_SECRET';\n"),
                                ("web", "src/stores/SOSAlarm.js", "export const useSOSAlarmStore = 1;\n"),
                                ("api", "bootstrap/cache/routes-v7.php", "BILLING_SECRET route cache\n")):
            p = os.path.join(self.tmp.name, "repos", proj, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(text)
        for patch in (mock.patch.object(ki_core, "KI", self.tmp.name),
                      mock.patch.object(ki_core, "PROJECTS", {"api": [], "web": []}),
                      mock.patch.dict(os.environ, {"KI_ADDONS": "code-grep"})):
            patch.start()
            self.addCleanup(patch.stop)

    def grep(self, allowed=None, **args):
        return ki_core.call_tool("code_grep", args, allowed)

    def test_a_path_glob_works_with_and_without_ripgrep(self):
        for rg in (shutil.which("rg"), None):
            with mock.patch.object(ki_core.shutil, "which", lambda name, _r=rg: _r):
                out = self.grep(pattern="SOS|sos_alarm", glob="src/stores/*")
                self.assertIn("web:src/stores/SOSAlarm.js:1:", out, rg)
                self.assertIn("(no matches)", self.grep(pattern="SOS", glob="lib/*"))

    def test_generated_laravel_caches_are_skipped(self):
        for rg in (shutil.which("rg"), None):
            with mock.patch.object(ki_core.shutil, "which", lambda name, _r=rg: _r):
                self.assertNotIn("bootstrap/cache", self.grep(pattern="BILLING_SECRET"))

    def test_finds_text_in_every_visible_project(self):
        out = self.grep(pattern="BILLING_[A-Z]+")
        self.assertIn("api:config/billing.php:1:", out)
        self.assertIn("web:src/pay.ts:1:", out)
        self.assertNotIn("graphify-out", out)

    def test_only_the_callers_projects(self):
        out = self.grep({"api"}, pattern="BILLING_SECRET")
        self.assertIn("api:config/billing.php", out)
        self.assertNotIn("web:", out)
        with self.assertRaises(ki_core.ToolError):
            self.grep({"api"}, pattern="x", project="web")

    def test_glob_case_limit(self):
        self.assertNotIn("api:", self.grep(pattern="billing_secret", ignore_case=True, glob="*.ts"))
        self.assertIn("stopped at 1 lines", self.grep(pattern="BILLING", limit=1))
        self.assertIn("(no matches)", self.grep(pattern="NOTHING_LIKE_THIS"))

    def test_indentation_is_cut_and_path_names_a_folder(self):
        # Seen on a C# project: deep indentation made each answer twice as long; agents pass `path`
        p = os.path.join(self.tmp.name, "repos", "web", "src", "deep", "Deep.cs")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write("namespace X {\n                    var token = BILLING_DEEP;\n}\n")
        for rg in (shutil.which("rg"), None):
            with mock.patch.object(ki_core.shutil, "which", lambda name, _r=rg: _r):
                out = self.grep(pattern="BILLING_DEEP", path="src/deep")
                self.assertIn("web:src/deep/Deep.cs:2: var token = BILLING_DEEP;", out, rg)
                self.assertIn("(no matches)", self.grep(pattern="BILLING_DEEP", path="src/stores"))

    def test_bad_pattern_and_option_injection(self):
        with self.assertRaises(ki_core.ToolError):
            self.grep(pattern="(unclosed")
        self.assertIn("(no matches)", self.grep(pattern="--version"))   # a pattern, never an option

    def test_the_pattern_means_the_same_without_ripgrep(self):
        """`grep -E` reads `\\d` as the letter d and `(?:` as something else, and says nothing: "(no matches)"."""
        rg = shutil.which("rg") or os.environ.get("KI_TEST_RG")
        if not rg:
            self.skipTest("ripgrep is not on PATH (or set KI_TEST_RG to its binary)")
        p = os.path.join(self.tmp.name, "repos", "web", "src", "signs.ts")
        for name, data in (("latin.ts", b"caf\xe9 = 'latin-1';\n"), ("logo.ts", b"\0\0 latin-1 port = 8080;\n")):
            with open(os.path.join(os.path.dirname(p), name), "wb") as f:
                f.write(data)
        with open(p, "w", encoding="utf-8") as f:
            f.write("const port = 8080;\nconst id = 'a.b-c';\nЦена 5\nddd\ntab\there\nx^y [1] back\\slash\n{brace}\nWORD\n"
                    "foo(bar, baz)\nĀbols\n")
        for pattern in (r"\d{4}", r"port = \d+", r"[\d]+;", r"\D\d", r"[^\w\s]b", r"(?:port|id) =", r"co.+?t", r"(?i)word",
                        r"(?P<n>port)", r"\t", r"\x41|\x{426}", r"\p{Cyrillic}+", r"\p{Lu}\w+", r"\bid\b", r"\{b", r"[\]\[]", r"[\\^]",
                        r"\\s", r"foo\([^)]*\)", r"BILLING_\w+", r"\W5", "Ц", "ābols", r"\s+here", "x|ddd", "latin-1"):
            for args in ({}, {"ignore_case": True}, {"glob": "*.ts"}):
                for count in (False, True):
                    with self.subTest(pattern=pattern, count=count, **args):
                        with mock.patch.object(ki_core.shutil, "which", lambda name: rg):
                            want = ki_core.code_grep({"pattern": pattern, **args}, None, count)
                        with mock.patch.object(ki_core.shutil, "which", lambda name: None):
                            got = ki_core.code_grep({"pattern": pattern, **args}, None, count)
                        self.assertEqual(sorted(got.splitlines()), sorted(want.splitlines()))
                        if pattern != "ābols" or args.get("ignore_case"):
                            self.assertNotIn("(no matches)", got)

    def test_what_grep_cannot_search_is_an_error_and_not_an_empty_answer(self):
        for pattern in (r"\p{Thai}", r"(a)\1", r"[\D]", r"[a&&b]", r"(?x) a b", r"\h", "(?=x)", "(unclosed"):
            with self.subTest(pattern=pattern), mock.patch.object(ki_core.shutil, "which", lambda name: None), \
                    self.assertRaisesRegex(ki_core.ToolError, "code_grep: bad pattern: "):
                self.grep(pattern=pattern)

    def test_without_ripgrep(self):
        with mock.patch.object(ki_core.shutil, "which", lambda name: None):
            self.assertIn("api:config/billing.php", self.grep(pattern="BILLING_SECRET"))


    def test_a_search_that_runs_out_of_time_keeps_its_matches_and_says_so(self):
        """The program is stopped while it runs: it gave one line and hangs. The other project is searched."""
        real = shutil.which("grep")
        for program in ("rg", "grep"):
            folder = os.path.join(self.tmp.name, "slow-" + program)
            exe(os.path.join(folder, program), "#!/bin/sh\ncase \"$PWD\" in */api) "
                "echo './config/billing.php:1:BILLING_SECRET'; exec sleep 30 ;; esac\n"
                f"exec {real} -rEnH -e BILLING_SECRET .\n")
            which = lambda name, *_a, _p=program, _f=folder, **_k: os.path.join(_f, name) if name == _p else None  # noqa: E731
            started = time.monotonic()
            with self.subTest(program=program), mock.patch.object(ki_core.shutil, "which", which), \
                    mock.patch.object(ki_core, "GREP_TIMEOUT", 1), \
                    mock.patch.dict(os.environ, {"PATH": folder + os.pathsep + os.environ["PATH"]}):
                out = self.grep(pattern="BILLING_SECRET")
                self.assertLess(time.monotonic() - started, 10)
                self.assertIn("api:config/billing.php:1:BILLING_SECRET", out)
                self.assertIn("api: (search timed out", out)
                self.assertIn("web:src/pay.ts:1:", out)


class CodeGrepOffByDefault(unittest.TestCase):
    """The add-on `code-grep` is off unless it is switched on: no tool, no call, no word in the instructions."""

    def setUp(self):
        p = mock.patch.dict(os.environ, {"KI_ADDONS": "none"})
        p.start()
        self.addCleanup(p.stop)
        # a server without the code: not the checkout's own data folder, which may hold a developer's build
        q = mock.patch.object(ki_core, "_local_code", lambda: False)
        q.start()
        self.addCleanup(q.stop)

    def test_not_listed(self):
        self.assertNotIn("code_grep", [t["name"] for t in ki_core.tools()])

    def test_a_call_is_refused_and_names_the_add_on(self):
        with self.assertRaises(ki_core.ToolError) as cm:
            ki_core.call_tool("code_grep", {"pattern": "x"})
        self.assertIn("code-grep", str(cm.exception))

    def test_instructions_do_not_mention_it(self):
        self.assertNotIn("code_grep", ki_core.instructions())

    def test_run_code_description_does_not_list_it(self):
        desc = ki_core.TOOLS_BY_NAME["run_code"]["description"]
        self.assertNotIn("'code_grep'|", desc)

    def test_switched_on(self):
        with mock.patch.dict(os.environ, {"KI_ADDONS": "code-grep"}):
            self.assertIn("code_grep", [t["name"] for t in ki_core.tools()])
            self.assertIn("SQL or error text", ki_core.instructions())    # the hint names `grep` since 2026-12-22
            self.assertIn("-> grep (", ki_core.instructions())


if __name__ == "__main__":
    unittest.main()
