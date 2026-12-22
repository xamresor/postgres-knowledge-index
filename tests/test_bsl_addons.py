#!/usr/bin/env python3
"""The paid add-ons against a small fake core: co-change from a real git history, api-breaking on a diff.

The add-ons live in addons/ of this repository (BSL 1.1, addons/LICENSE).
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _kitest  # noqa: E402,F401  (the test guard: every module loads it)

CORE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(CORE, "bin"))
import code_guard  # noqa: E402

HERE = CORE


def load(name):
    folder = os.path.join(HERE, "addons", name)
    if folder not in sys.path:
        sys.path.append(folder)      # an add-on may import its own modules
    spec = importlib.util.spec_from_file_location(name, os.path.join(folder, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ToolError(ValueError):
    pass


def git(repo, *a):
    subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})


def visible_routes(rows, allowed):
    """What the core gives an add-on (ki_core._visible_routes): the routes of the caller's projects, without the
    callers of the others."""
    return [{**r, "callers": [c for c in r["callers"] if allowed is None or c["repo"] in allowed]}
            for r in rows if allowed is None or r["project"] in allowed]


FIELD_DIFF = ("+++ b/api/app/Http/Resources/OrderResource.php\n@@ -1,2 +1,1 @@\n"
              "-            'total_cents' => $this->total_cents,\n")
ROUTE_DIFF = ("+++ b/api/routes/api.php\n@@ -1,2 +1,1 @@\n"
              "-Route::get('api/orders', [OrderController::class, 'index']);\n")


class Addons(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = self.tmp.name
        self.repo = os.path.join(d, "shop")
        for sub in ("api/app/Models", "api/app/Http/Resources", "web/src"):
            os.makedirs(os.path.join(self.repo, sub))
        git(self.repo, "init", "-q", "-b", "main")
        files = ["api/app/Models/Order.php", "api/app/Http/Resources/OrderResource.php", "web/src/orders.ts"]
        for i in range(4):                      # the three always change together
            for f in files:
                with open(os.path.join(self.repo, f), "a") as fh:
                    fh.write(f"// {i}\n")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", f"c{i}")
        with open(os.path.join(self.repo, "web/src/orders.ts"), "a") as fh:
            fh.write("const total = order.total_cents;\n")
        cfg = os.path.join(d, "ki.projects.toml")
        with open(cfg, "w") as f:
            f.write(f'[[project]]\nname = "api"\ncode = ["{self.repo}/api/app"]\n'
                    f'[[project]]\nname = "web"\ncode = ["{self.repo}/web/src"]\n')
        os.makedirs(os.path.join(d, "out"))
        # no <data>/repos: the code is read where it lives, through the core's code_roots (cache/sources.json)
        hidden = os.path.join(d, "admin", "src")
        os.makedirs(hidden)
        with open(os.path.join(hidden, "hidden.ts"), "w") as fh:
            fh.write("const total = order.total_cents;\n")
        roots = {"web": [("src", os.path.join(self.repo, "web", "src"))], "admin": [("src", hidden)]}
        paths = types.SimpleNamespace(config_file=lambda name: cfg)
        self.core = types.SimpleNamespace(
            GRAPH=os.path.join(d, "out", "graph.json"), KI=d, paths=paths, ToolError=ToolError,
            code_roots=lambda names: {n: roots[n] for n in names if n in roots},
            _visible_routes=lambda allowed: visible_routes([
                {"project": "api", "method": "GET", "uri": "api/orders",
                 "callers": [{"repo": "web", "at": "src/orders.ts:L1"}, {"repo": "admin", "at": "src/hidden.ts:L7"}]}],
                allowed))

    def test_co_change_finds_a_kept_git_repository_through_the_sources_map(self):
        """A git project names its code relative to the repository (`code = ["app"]`); with `keep_repo`
        the build writes where the repository lives into cache/sources.json, and the history is read there."""
        d = self.tmp.name
        with open(self.core.paths.config_file("ki.projects.toml"), "w") as f:
            f.write('[[project]]\nname = "api"\ngit = "https://example.com/shop.git"\ncode = ["api/app"]\n'
                    'keep_repo = true\n')
        os.makedirs(os.path.join(d, "cache"))
        with open(os.path.join(d, "cache", "sources.json"), "w") as f:
            json.dump({"data": d, "projects": {"api": [["app", f"{self.repo}/api/app"]]}}, f)
        self.assertEqual(load("co-change")._code_dirs(self.core), {"api": [f"{self.repo}/api/app"]})

    def test_co_change_and_gaps(self):
        cc = load("co-change")
        cc.build(self.core)
        out = cc.call("co_change", {"file": "Models/Order.php"}, None, self.core)
        self.assertIn("web:src/orders.ts", out)
        self.assertIn("[other project]", out)
        gaps = cc.call("co_change_gaps", {"files": ["api/app/Models/Order.php"]}, None, self.core)
        self.assertIn("web:src/orders.ts", gaps)
        self.assertNotIn("web:", cc.call("co_change", {"file": "Models/Order.php"}, {"api"}, self.core))

    def test_api_breaking_finds_the_frontend_reader(self):
        ab = load("api-breaking")
        diff = ("+++ b/api/app/Http/Resources/OrderResource.php\n@@ -1,2 +1,1 @@\n"
                "-            'total_cents' => $this->total_cents,\n")
        out = ab.call("api_breaking", {"diff": diff}, None, self.core)
        self.assertIn("field `total_cents`", out)
        self.assertIn("web:src/orders.ts", out)

    def test_api_breaking_names_the_callers_of_a_removed_route(self):
        out = load("api-breaking").call("api_breaking", {"diff": ROUTE_DIFF}, None, self.core)
        self.assertIn("route GET /api/orders removed or changed; called from: web src/orders.ts:L1; admin src/hidden.ts:L7", out)

    def test_api_breaking_tells_a_limited_caller_nothing_of_the_other_projects(self):
        ab = load("api-breaking")
        for diff in (FIELD_DIFF, ROUTE_DIFF, FIELD_DIFF + ROUTE_DIFF):
            everything = ab.call("api_breaking", {"diff": diff}, None, self.core)
            self.assertIn("admin", everything)                       # the hidden frontend does use both
            out = ab.call("api_breaking", {"diff": diff}, {"api", "web"}, self.core)
            self.assertIn("web", out)
            for hidden in ("admin", "hidden.ts"):
                self.assertNotIn(hidden, out)
        # a frontend team: the route belongs to a project it may not see, so nothing is said about its callers
        out = ab.call("api_breaking", {"diff": ROUTE_DIFF}, {"web"}, self.core)
        self.assertIn("no frontend call site found", out)
        self.assertNotIn("admin", out)
        self.assertIn("no breaking use found", ab.call("api_breaking", {"diff": FIELD_DIFF}, {"admin"}, self.core))

    def test_api_breaking_skips_what_the_build_leaves_out(self):
        """The frontend is searched in place, so the folders the build leaves out are left out here too."""
        for skipped in ("node_modules/lib", ".next/standalone/.next/server", ".nuxt/dist", "coverage/lcov"):
            nm = os.path.join(self.repo, "web", "src", *skipped.split("/"))
            os.makedirs(nm)
            with open(os.path.join(nm, "index.js"), "w") as fh:
                fh.write("x.total_cents;\n")
        diff = ("+++ b/api/app/Http/Resources/OrderResource.php\n@@ -1,2 +1,1 @@\n"
                "-            'total_cents' => $this->total_cents,\n")
        out = load("api-breaking").call("api_breaking", {"diff": diff}, None, self.core)
        self.assertIn("web:src/orders.ts", out)
        for name in ("node_modules", ".next", ".nuxt", "coverage"):
            self.assertNotIn(name, out)

    def test_api_breaking_prints_code_under_the_source_guard(self):
        ab = load("api-breaking")
        code, place = "const total = order.total_cents;", "web:src/orders.ts:5"
        self.addCleanup(code_guard.reset)
        with code_guard.caller("sam", source=False):
            out = ab.call("api_breaking", {"diff": FIELD_DIFF}, {"api", "web"}, self.core)
        self.assertNotIn(code, out)
        self.assertIn(f"    {place}\n", out)              # where, not what
        with mock.patch.object(code_guard, "lines_per_day", lambda: 1), \
                mock.patch.object(code_guard.ki_env, "pg_configured", lambda: False), code_guard.caller("ann"):
            first = ab.call("api_breaking", {"diff": FIELD_DIFF}, {"api", "web"}, self.core)
            self.assertIn(f"{place}:{code}", first)       # its one line of the day, counted
            second = ab.call("api_breaking", {"diff": FIELD_DIFF}, {"api", "web"}, self.core)
        self.assertNotIn(code, second)
        self.assertIn("your 1 lines of code for today are used up", second)

    def test_api_breaking_has_a_cap_on_the_lines(self):
        for i in range(30):
            with open(os.path.join(self.repo, "web", "src", f"many{i}.ts"), "w") as fh:
                fh.write("x.total_cents;\n" * 5)
        ab = load("api-breaking")
        for asked, most in ((100_000, 50), (3, 3), (-1, 1)):
            out = ab.call("api_breaking", {"diff": FIELD_DIFF, "limit": asked}, {"api", "web"}, self.core)
            self.assertEqual(out.count("\n    web:"), most)

    def test_api_breaking_has_a_cap_on_the_lines_of_code_of_one_answer(self):
        keys = [f"field_{c}" for c in "abcdefghijkl"]
        for i in range(10):
            with open(os.path.join(self.repo, "web", "src", f"many{i}.ts"), "w") as fh:
                fh.write(("USED " + " ".join(f"x.{k};" for k in keys) + "\n") * 5)
        diff = "+++ b/api/app/Http/Resources/OrderResource.php\n" + "".join(f"-    '{k}' => 1,\n" for k in keys)
        out = load("api-breaking").call("api_breaking", {"diff": diff, "limit": 50}, {"api", "web"}, self.core)
        places = [ln for ln in out.splitlines() if ln.startswith("    web:")]
        self.assertEqual(len(places), 12 * 50)                   # every place is named
        self.assertEqual(sum("USED" in ln for ln in places), 500)      # the code of the first 500 only

    def test_the_tools_that_only_read_say_so(self):
        """The read-only key (KI_READ_TOKEN) may call them; a pass of docs_scan writes and costs model calls."""
        hints = {t["name"]: (t.get("annotations") or {}).get("readOnlyHint")
                 for name in ("co-change", "api-breaking", "triage", "docs-cards") for t in load(name).TOOLS}
        self.assertEqual({n for n, hint in hints.items() if hint}, {
            "co_change", "co_change_gaps", "api_breaking", "triage_error", "triage_ticket", "docs_filter"})
        self.assertIsNone(hints["docs_scan"])

    def test_api_breaking_says_when_a_frontend_has_no_code_to_search(self):
        """A caller whose code is not on disk (a git project without keep_repo) must not read as 'nothing breaks'."""
        self.core.code_roots = lambda names: {}
        diff = ("+++ b/api/app/Http/Resources/OrderResource.php\n@@ -1,2 +1,1 @@\n"
                "-            'total_cents' => $this->total_cents,\n")
        out = load("api-breaking").call("api_breaking", {"diff": diff}, None, self.core)
        self.assertIn("not searched", out)
        self.assertIn("web", out)


if __name__ == "__main__":
    unittest.main()
