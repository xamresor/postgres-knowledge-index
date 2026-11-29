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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _kitest  # noqa: E402,F401  (the test guard: every module loads it)

CORE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(CORE, "bin"))
HERE = CORE


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, "addons", name, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ToolError(ValueError):
    pass


def git(repo, *a):
    subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})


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
        roots = {"web": [("src", os.path.join(self.repo, "web", "src"))]}
        paths = types.SimpleNamespace(config_file=lambda name: cfg)
        self.core = types.SimpleNamespace(
            GRAPH=os.path.join(d, "out", "graph.json"), KI=d, paths=paths, ToolError=ToolError,
            code_roots=lambda names: {n: roots[n] for n in names if n in roots},
            _visible_routes=lambda allowed: [{"project": "api", "method": "GET", "uri": "api/orders",
                                              "callers": [{"repo": "web", "at": "src/orders.ts:L1"}]}])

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
