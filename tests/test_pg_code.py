#!/usr/bin/env python3
"""code_grep from the table `code_files` answers like ripgrep over <data>/repos.

The file backend runs ripgrep in each project's folders. With KI_DATABASE_URL the same search runs as a
Postgres regular expression over the files bin/pg_publish.py stored. The fixture holds the cases where
the two could differ: path order, long lines, CRLF, binary and hidden files, the excluded folders,
globs, the 20-matches-per-file cap and the line limit. Skipped without a database or without ripgrep
(on PATH, or its binary in KI_TEST_RG): the target is ripgrep's answer, as in the Docker image.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from _pgtest import REAL_KI, PgCase

import ki_core
import pg_code

FILES = {
    "api": {
        "a/x": "foo one\n",
        "a-b/x": "foo two\n",
        "a.txt": "foo three\nbar\n",
        "B/u.txt": "Foo upper\n",
        "_x.txt": "x foo\n",
        "app/Http/LoginController.php": "<?php\nclass LoginController { // foo\n  function login() { return 'foo@bar'; }\n}\n",
        "app/Http/C/c.php": "foo in c\n" + "".join(f"foo {i}\n" for i in range(30)),
        "app/k.php": "$x = env('APP_FOO');\nfoobar\nbarfoo\n",
        "z.php": "x" * 296 + "foo\n" + "x" * 295 + "foo\n" + "y" * 400 + " foo\n",
        "crlf.txt": "foo crlf\r\nfoo$ \r\nend foo\r\n",
        "utf.txt": "é" * 10 + " foo\nzaļš foo\n",
        "bad.txt": b"caf\xe9 foo\n",
        "bin.dat": b"foo\x00binary\n",
        "nonl.txt": "last foo",
        "empty.txt": "",
        ".hidden": "foo hidden\n",
        ".env": "SECRET=foo\n",
        ".env.local": "SECRET=foo\n",
        "dir/.hidden/x.txt": "foo in hidden dir\n",
        "bootstrap/cache/routes.php": "foo cache\n",
        "pkg/bootstrap/cache/x.php": "foo nested cache\n",
        "graphify-out/graph.json": "foo graph\n",
        "sub/graphify-out/y.txt": "foo nested graphify-out\n",
        "nums.txt": "id 123 and 45\nword_1 x\n  foo indented\nfoo\tbar\n",
        "case.txt": "FOO bar\nfoo BAR\nFoo Bar\nfOO bAR\nabc ABC aBc\nКот и кот\nÄrger ärger\nx9 X9\n",
        "uni.txt": "привет мир\nhello мир 42\nΑθήνα greek\nשלום\nplain ascii 7\nÉcole École\n  \ttabbed\n",
    },
    "web": {
        "src/orders.ts": "export const foo = () => fetch('/v2/orders')\n",
        "src/a.vue": "<template>foo</template>\n",
    },
}

PATTERNS = ["foo", r"\bfoo\b", "^foo", "foo$", "fo+", "[Ff]oo", "(?i)FOO", "foo|bar", r"\d{3}", r"\d+",
            r"\w+@\w+", "é", r"\.php", "o.f", "x{3}", r"\s+foo", r"^\s+foo", r"foo\b", r"\Bfoo", "zaļš",
            r"env\('APP_\w+'\)", r"[[:digit:]]{2}", r"foo\t", r"\x66oo", "(?:foo|bar)+", "fo{1,2}", "f.?o",
            r"\$x", r"foo\$", r"\bword_\d\b", "end foo$", "[^a-z ]foo", r"\(", r"\{", r"\}", "f[o]o",
            # scoped flags and flags in the middle: ARE has none, the letters are folded by hand
            "(?i:foo) bar", "(?i:FOO) BAR", "foo (?i:bar)", "(?i:f)oo", "f(?i)oo", "(?i)foo(?-i) bar",
            "(?i)foo (?-i:BAR)", "((?i)foo) bar", "(?i:[a-c]{3})", "(?i:[^f]oo)", "(?i:кот)", "(?i:ärger)",
            "(?i:x)9", "(?-i:foo)", "(?i:fo+|ba.)", "(?s:foo) bar", "a(?i:b)c",
            # Unicode classes: the classes of the locale and blocks of code points
            r"\p{Cyrillic}+", r"\p{L}+ \p{Nd}+", r"\p{Lu}\p{Ll}+", r"\pL\d", r"\P{L}{3}", r"[\p{Cyrillic}\d]+",
            r"\p{Greek}+", r"\p{Hebrew}", r"\p{sc=Cyrillic} \p{Script=Cyrillic}", r"\p{Latin}+ \p{Latin}+",
            r"\p{Lowercase_Letter}{5}", r"^\p{White_Space}+\S"]


def write_tree(root: str, files: dict) -> None:
    for rel, body in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(body if isinstance(body, bytes) else body.encode("utf-8"))


class _Grep(PgCase):
    def setUp(self):
        rg = shutil.which("rg") or os.environ.get("KI_TEST_RG")
        if not rg or not os.access(rg, os.X_OK):
            self.skipTest("ripgrep is not on PATH (or set KI_TEST_RG to its binary)")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ki = os.path.join(self._tmp.name, "ki")
        p = mock.patch.dict(os.environ, {"KI_ADDONS": "code-grep"})   # off by default: no code in the database
        p.start()
        self.addCleanup(p.stop)
        if not shutil.which("rg"):    # the file backend finds rg on PATH
            tools = os.path.join(self._tmp.name, "bin")
            os.makedirs(tools)
            os.symlink(rg, os.path.join(tools, "rg"))
            p = mock.patch.dict(os.environ, {"PATH": tools + os.pathsep + os.environ.get("PATH", "")})
            p.start()
            self.addCleanup(p.stop)
        for name, files in FILES.items():
            write_tree(os.path.join(self.ki, "repos", name), files)
        for target, name, value in ((ki_core, "KI", self.ki), (ki_core, "PROJECTS", {"api": [], "web": []}),
                                    (ki_core, "HOME_PROJECTS", [])):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def publish(self, ki: str | None = None, names=None) -> None:
        import pg_publish
        repos = os.path.join(ki or self.ki, "repos")
        names = names or sorted(os.listdir(repos))
        pg_publish.publish(self.db, repos={n: os.path.join(repos, n) for n in names})

    def both(self, args: dict, allowed=None, count: bool = False) -> tuple[str, str]:
        def call():
            try:
                return ki_core.code_grep(dict(args), allowed, count)
            except ki_core.ToolError as e:
                return f"ToolError: {e}"
        with self.file_mode():
            want = call()
        return want, call()


class GrepParity(_Grep):
    def test_patterns(self):
        self.publish()
        for pattern in PATTERNS:
            for extra in ({}, {"ignore_case": True}):
                with self.subTest(pattern=pattern, **extra):
                    want, got = self.both({"pattern": pattern, "limit": 500, **extra})
                    self.assertEqual(got, want)

    def test_counts(self):
        self.publish()
        for pattern in PATTERNS:
            for extra in ({}, {"ignore_case": True}, {"limit": 3}, {"glob": "*.txt"}):
                with self.subTest(pattern=pattern, **extra):
                    want, got = self.both({"pattern": pattern, "limit": 500, **extra}, count=True)
                    self.assertEqual(got, want)

    def test_context_is_the_same(self):
        self.publish()
        args = {"pattern": "foo", "where": "code", "context": 2, "limit": 500, "glob": "app/**"}   # code_read refuses a nested graphify-out
        with self.file_mode():
            want = ki_core.call_tool("grep", dict(args))
        self.assertIn("-2- class LoginController", want.replace(":2:", "-2-"))
        self.assertEqual(ki_core.call_tool("grep", dict(args)), want)
        for short in ({"detail": False}, {"detail": False, "context": 0}):
            with self.file_mode():
                want = ki_core.call_tool("grep", {**args, **short})
            self.assertRegex(want, r"\n  \d+: ")
            self.assertEqual(ki_core.call_tool("grep", {**args, **short}), want)

    def test_globs(self):
        self.publish()
        for glob in ("*.php", "app/**", "app/*.php", "**/Http/*.php", "Http/*.php", "{a,z}.php", "*.{php,txt}",
                     "/app/*.php", "a*", "!*.php", "app", "app/", "src/*.ts", "*.vue", "?.txt", "[ab].txt",
                     "**/x", "!app/**", "!a", "**/*.txt", ".hidden", "dir/**", "**/.hidden/*", "!.hidden",
                     ".*", "*.env*", "!B/", "bootstrap/**", "**/cache/*", "[!a]*.txt", "\\_x.txt"):
            with self.subTest(glob=glob):
                want, got = self.both({"pattern": "foo|Foo", "glob": glob, "limit": 500})
                self.assertEqual(got, want)

    def test_a_glob_does_not_open_graphify_out(self):
        """Known difference: ripgrep's later `-g` wins over `-g !graphify-out/**`, so a glob that names
        files there searches graphify's caches. Postgres never stores them; every other line is equal."""
        self.publish()
        for glob in ("*", "**", "*.json", "graphify-out/**"):
            with self.subTest(glob=glob):
                want, got = self.both({"pattern": "foo", "glob": glob, "limit": 500})
                kept = [ln for ln in want.splitlines() if not ln.startswith("api:graphify-out/")]
                if kept[-1] == "":
                    kept.append("(no matches)")
                self.assertEqual(got.splitlines(), kept)

    def test_limits_and_projects(self):
        self.publish()
        for args, allowed in (({"pattern": "foo", "limit": 1}, None), ({"pattern": "foo", "limit": 5}, None),
                              ({"pattern": "foo", "limit": 37}, None), ({"pattern": "foo"}, None),
                              ({"pattern": "foo", "limit": 9999}, None), ({"pattern": "foo", "limit": 0}, None),
                              ({"pattern": "foo", "project": "web"}, None), ({"pattern": "foo"}, {"web"}),
                              ({"pattern": "foo", "project": "api,web", "limit": 3}, None),
                              ({"pattern": "nothing-here"}, None), ({"pattern": "foo", "project": "api"}, {"web"})):
            with self.subTest(args=args, allowed=allowed):
                want, got = self.both(args, allowed)
                self.assertEqual(got, want)

    def test_bad_patterns_are_refused_by_both(self):
        self.publish()
        for pattern in ("(", "[a", "a{2", "(?=x)foo", "(?<!x)foo", r"(f)\1", "", "x" * 501, r"\p{Nope}", r"\p{L", r"\p{^L}oo"):
            with self.subTest(pattern=pattern):
                want, got = self.both({"pattern": pattern})
                self.assertTrue(want.startswith("ToolError: code_grep:"), want)
                self.assertTrue(got.startswith("ToolError: code_grep:"), got)
                if pattern in ("", "x" * 501):
                    self.assertEqual(got, want)

    def test_a_class_or_flag_this_backend_cannot_write_is_refused_with_a_reason(self):
        for pattern, word in ((r"\p{Emoji}", "not supported (supported: L"), (r"[\P{L}]", "negated Unicode class"),
                              ("a(?x) b", "only at the start"), ("(?i:[A-z])", "write both cases"),
                              (r"(?i:\x41)", "write the letter"), ("(?R)x", "(?R) is not supported")):
            with self.subTest(pattern=pattern):
                with self.assertRaises(pg_code.Unsupported) as e:
                    pg_code.translate(pattern)
                self.assertIn(word, str(e.exception))

    def test_a_dense_pattern_reads_few_files(self):
        """Many files match: the answer needs `room` lines, so the first batch of files is enough."""
        many = {f"d{i:03d}/f.php": "foo\n" * 3 for i in range(200)}
        write_tree(os.path.join(self.ki, "repos", "api"), many)
        self.publish()
        asked = []
        real = self.db.execute

        def spy(sql, params=None, *a, **k):
            if isinstance(params, dict) and "paths" in params:
                asked.append(len(params["paths"]))
            return real(sql, params, *a, **k)
        self.addCleanup(self.db.rollback)     # the reads below open a transaction on the class connection
        with mock.patch.object(self.db, "execute", spy):
            few = pg_code.grep(self.db, "api", "foo", "d*/**", False, 10)
            dense, asked[:] = list(asked), []
            nothing = pg_code.grep(self.db, "api", "nothing-here", "d*/**", False, 10)
        self.db.rollback()
        self.assertEqual(len(few), 10)
        self.assertEqual(dense, [pg_code.BATCH])                  # 16 of the 200 files were read
        self.assertEqual(nothing, [])
        self.assertEqual(asked[:2], [pg_code.BATCH, pg_code.BATCH * 4])   # then all that is left
        self.assertEqual(len(asked), 3)
        self.assertGreaterEqual(sum(asked), 200)                  # a rare pattern still reads every file
        want, got = self.both({"pattern": "foo", "limit": 500})       # the batches keep ripgrep's order
        self.assertEqual(got, want)

    def test_no_indexed_code(self):
        # nothing published and no repos folder: the same note
        empty = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, empty)
        import pg_publish
        pg_publish.publish(self.db, repos={})
        with mock.patch.object(ki_core, "KI", empty):
            want, got = self.both({"pattern": "foo"})
        self.assertEqual(got, want)

    def test_a_new_publish_follows_the_files(self):
        self.publish()
        root = os.path.join(self.ki, "repos", "api")
        os.unlink(os.path.join(root, "a.txt"))
        with open(os.path.join(root, "a/x"), "w") as f:
            f.write("changed foo\n")
        write_tree(root, {"new/n.txt": "foo new\n"})
        self.publish()
        want, got = self.both({"pattern": "foo", "limit": 500})
        self.assertEqual(got, want)
        shutil.rmtree(os.path.join(self.ki, "repos", "web"))
        self.publish(names=["api"])
        want, got = self.both({"pattern": "foo", "limit": 500})
        self.assertEqual(got, want)


class _Sleepy:
    """A connection whose search of the code lines takes 20 seconds."""

    def __init__(self, db):
        self.db, self.transaction = db, db.transaction

    def execute(self, sql, *args):
        slow = "(SELECT 0 FROM pg_sleep(20)) = 0 AND "
        return self.db.execute(sql.replace("WHERE f.project", f"WHERE {slow}f.project"), *args)


class OutOfTime(_Grep):
    """The time limit runs out while the statement runs: it is cancelled, and the connection stays usable."""

    def test_the_search_is_cancelled_and_the_answer_says_so(self):
        import pg_code
        self.publish()
        real_grep, real_count = pg_code.grep, pg_code.count
        with mock.patch.object(pg_code, "TIMEOUT_MS", 500), \
                mock.patch.object(pg_code, "grep", lambda db, *a: real_grep(_Sleepy(db), *a)), \
                mock.patch.object(pg_code, "count", lambda db, *a: real_count(_Sleepy(db), *a)):
            for count in (False, True):
                with self.subTest(count=count):
                    started = time.monotonic()
                    out = ki_core.code_grep({"pattern": "foo", "project": "api"}, None, count)
                    self.assertIn("api: (search timed out", out)
                    self.assertGreaterEqual(time.monotonic() - started, 0.4)
                    self.assertLess(time.monotonic() - started, 10)
        self.assertIn("foo", ki_core.code_grep({"pattern": "foo", "project": "api"}, None))
        self.assertEqual(self.db.execute("SHOW statement_timeout").fetchone()[0], "0")
        self.db.rollback()


class AddonOff(_Grep):
    def count(self) -> int:
        n = self.db.execute("SELECT count(*) FROM code_files").fetchone()[0]
        self.db.rollback()
        return n

    def test_off_keeps_no_code_in_the_database_and_on_fills_it_again(self):
        self.publish()
        self.assertGreater(self.count(), 0)
        with mock.patch.dict(os.environ, {"KI_ADDONS": "none"}):
            self.publish()
        self.assertEqual(self.count(), 0)
        self.publish()
        self.assertGreater(self.count(), 0)


@unittest.skipUnless(os.path.isfile(os.path.join(REAL_KI, "cache", "sources.json")), "no built KI in this checkout")
class RealGrep(_Grep):
    def test_real_repos(self):
        """The projects of this checkout, read where they live (cache/sources.json of its last build)."""
        import pg_publish
        import project_files
        tree = project_files.Tree.open(os.path.join(REAL_KI, "cache", "sources.json"))
        names = sorted(tree.projects)
        pg_publish.publish(self.db, repos={n: list(tree.roots(n)) for n in names})
        with mock.patch.object(ki_core, "KI", REAL_KI), \
                mock.patch.object(ki_core, "PROJECTS", {n: [] for n in names}):
            for args in ({"pattern": "Route::", "limit": 500}, {"pattern": r"\bfunction\s+\w+\(", "limit": 500},
                         {"pattern": "TODO"}, {"pattern": "(?i)password", "limit": 300},
                         {"pattern": r"env\(", "glob": "*.php", "limit": 500},
                         {"pattern": "import", "glob": "**/*.ts", "limit": 500},
                         {"pattern": "fetch", "ignore_case": True, "limit": 200},
                         {"pattern": r"^\s*$", "limit": 50}, {"pattern": "class", "project": "renget-api"}):
                with self.subTest(args=args):
                    want, got = self.both(args)
                    self.assertEqual(got, want)


if __name__ == "__main__":
    unittest.main()
