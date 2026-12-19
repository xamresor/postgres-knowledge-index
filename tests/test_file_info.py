"""`file_info`: everything the server knows about one file, asked by its path or by a route.

A gateway, a reviewer or an agent asks about one file directly instead of waiting for it to turn up in an
answer: the project and its branch, the last commit (who claims it, whether it is signed), the size and
sha256 of the file now, when the index was built, what the file defines and which HTTP routes it serves.
The same facts go into `_meta["ki/provenance"]` of the result, whatever the argument `provenance` says.

* A path is read only inside the code folders of the projects the caller may see.
* A route names the file of its controller; several routes may name several files.
* The tool prints no code, so a user without source access may still call it.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from unittest import mock

import _kitest  # noqa: F401  (bin/ on the path)

import ki_core
import mcp_rpc

ROUTES = [
    {"project": "shop-api", "method": "POST", "uri": "v2/orders", "name": "orders.store",
     "action": "App\\Http\\Controllers\\OrderController@store", "middleware": ["auth"],
     "defined": "routes/api.php:10", "callers": [{"repo": "shop-web", "at": "src/a.ts:3"}]},
    {"project": "shop-api", "method": "GET", "uri": "v2/users", "name": "users.index",
     "action": "App\\Http\\Controllers\\UserController@index", "middleware": [],
     "defined": "routes/api.php:20", "callers": []},
    {"project": "billing", "method": "GET", "uri": "v2/orders/paid", "name": "",
     "action": "PaidController@index", "middleware": [], "defined": "", "callers": []},
]
LABELS = [
    ("OrderController", "controller", "shop-api", "app/Http/Controllers/OrderController.php", "n1"),
    (".store()", "method", "shop-api", "app/Http/Controllers/OrderController.php", "n2"),
    ("UserController", "controller", "shop-api", "app/Http/Controllers/UserController.php", "n3"),
    ("PaidController", "controller", "billing", "src/PaidController.php", "n4"),
]


def _git(folder: str, *argv: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", "-C", folder, "-c", "user.name=Ann Dev", "-c", "user.email=ann@example.com",
                           "-c", "commit.gpgsign=false", *argv], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


class FileInfo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "api")
        ctl = os.path.join(self.repo, "app", "Http", "Controllers")
        os.makedirs(ctl)
        for name in ("OrderController", "UserController"):
            with open(os.path.join(ctl, name + ".php"), "w") as f:
                f.write(f"<?php\nclass {name} {{}}\n")
        with open(os.path.join(self.repo, "app", ".env"), "w") as f:
            f.write("KEY=1\n")
        _git(self.repo, "init", "-q")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "controllers")
        self.head = _git(self.repo, "rev-parse", "HEAD")
        roots = {"shop-api": [("app", os.path.join(self.repo, "app"))]}
        for p in (mock.patch.object(ki_core, "PROJECTS", {"shop-api": [], "billing": [], "shop-web": []}),
                  mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: [{"name": "shop-api"}]),
                  mock.patch.object(ki_core, "_heads_text", lambda: ""),
                  mock.patch.object(ki_core, "_last_build_lines", lambda: ["2026-12-15 08:00:00 exit=0 41s"]),
                  mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots}),
                  mock.patch.object(ki_core, "_visible_routes", self.routes),
                  mock.patch.object(ki_core, "labels", lambda graph=None: LABELS)):
            p.start()
        self.addCleanup(mock.patch.stopall)
        ki_core._PROVENANCE_CACHE.clear()

    @staticmethod
    def routes(allowed):
        """As ki_core._visible_routes: the caller's projects, callers from other projects dropped."""
        return [{**r, "callers": [c for c in r["callers"] if allowed is None or c["repo"] in allowed]}
                for r in ROUTES if allowed is None or r["project"] in allowed]

    def test_a_path_gives_every_fact_of_the_file(self):
        out = ki_core.file_info({"path": "shop-api:app/Http/Controllers/OrderController.php"}, None)
        self.assertTrue(out.startswith("shop-api:app/Http/Controllers/OrderController.php\n"), out)
        for part in (f"git: {self.head}", "author (claimed) Ann Dev <ann@example.com>", "signature none",
                     "sha256 ", "index: KI " + ki_core.VERSION + " · built 2026-12-15 08:00:00",
                     "defines: OrderController (controller), .store() (method)",
                     "POST v2/orders → App\\Http\\Controllers\\OrderController@store · 1 caller"):
            self.assertIn(part, out)
        self.assertNotIn("v2/users", out)
        self.assertNotIn("class OrderController {}", out)          # no code text

    def test_a_path_as_the_answers_write_it(self):
        for path in ("app/Http/Controllers/OrderController.php", "shop-api:app/Http/Controllers/OrderController.php:2",
                     os.path.join(self.repo, "app", "Http", "Controllers", "OrderController.php")):
            out = ki_core.file_info({"path": path}, None)
            self.assertTrue(out.startswith("shop-api:app/Http/Controllers/OrderController.php\n"), path)

    def test_a_path_with_a_line_adds_who_wrote_that_line(self):
        out = ki_core.file_info({"path": "shop-api:app/Http/Controllers/OrderController.php:2"}, None)
        self.assertIn(f"line 2: {self.head}", out)
        self.assertIn("author (claimed) Ann Dev <ann@example.com>", out.split("line 2: ")[1])
        self.assertNotIn("line 2:", ki_core.file_info({"path": "shop-api:app/Http/Controllers/OrderController.php"}, None))

    def test_a_route_names_the_file_of_its_controller(self):
        out = ki_core.file_info({"route": "POST v2/orders"}, None)
        self.assertTrue(out.startswith("shop-api:app/Http/Controllers/OrderController.php\n"), out)
        self.assertNotIn("UserController.php", out)

    def test_a_route_query_with_several_files_lists_each(self):
        out = ki_core.file_info({"route": "v2"}, {"shop-api"})
        self.assertIn("shop-api:app/Http/Controllers/OrderController.php\n", out)
        self.assertIn("shop-api:app/Http/Controllers/UserController.php\n", out)
        self.assertNotIn("PaidController", out)                     # another project's route

    def test_a_file_without_a_checkout_says_what_gives_one(self):
        """A git project keeps no checkout with history unless `keep_repo` is on: then no commit, no blame.
        The answer names the setting. A plain folder is told nothing of the kind: it has no such setting."""
        plain = tempfile.TemporaryDirectory()
        self.addCleanup(plain.cleanup)
        os.makedirs(os.path.join(plain.name, "app"))
        with open(os.path.join(plain.name, "app", "One.php"), "w") as f:
            f.write("<?php\nclass One {}\n")
        roots = {"shop-api": [("app", os.path.join(plain.name, "app"))]}
        with mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots}):
            local = ki_core.file_info({"path": "shop-api:app/One.php"}, None)
            with mock.patch.object(ki_core, "_project_blocks",
                                   lambda cfg=None: [{"name": "shop-api", "git": "https://git.example.com/a.git"}]):
                ki_core._PROVENANCE_CACHE.clear()
                kept_off = ki_core.file_info({"path": "shop-api:app/One.php"}, None)
        self.assertIn("git: (no git checkout of this file on the server)", local)
        self.assertNotIn("keep_repo", local)
        self.assertIn("git: (no git checkout of this file on the server; `keep_repo = true` in the project's "
                      "block keeps one, with the commit and the signature of each file)", kept_off)

    def test_what_is_not_there(self):
        self.assertIn("no such file", ki_core.file_info({"path": "shop-api:app/Gone.php"}, None))
        self.assertIn("no such file", ki_core.file_info({"path": "shop-api:app/.env"}, None))
        self.assertIn("no such file", ki_core.file_info({"path": "shop-api:app/../../x"}, None))
        self.assertIn("no route", ki_core.file_info({"route": "DELETE v9/nothing"}, None))
        # a route whose controller file the server does not hold: the route, and that the file is not here
        self.assertIn("the server does not hold", ki_core.file_info({"route": "v2/orders/paid"}, None))

    def test_a_caller_sees_only_its_projects(self):
        self.assertIn("no such file",
                      ki_core.file_info({"path": "shop-api:app/Http/Controllers/OrderController.php"}, {"billing"}))
        out = ki_core.file_info({"path": "shop-api:app/Http/Controllers/OrderController.php"}, {"shop-api"})
        self.assertIn("0 callers", out)                             # the caller from shop-web is not counted

    def test_path_or_route_is_required_and_only_one(self):
        for args in ({}, {"path": "a.php", "route": "GET x"}):
            with self.assertRaises(ki_core.ToolError):
                ki_core.file_info(args, None)

    def test_the_tool_is_offered_where_the_code_is(self):
        self.assertTrue(ki_core.tool_on("file_info"))
        with mock.patch.object(ki_core, "code_roots", lambda names: {}):
            self.assertFalse(ki_core.tool_on("file_info"))
        import code_guard
        with mock.patch.object(code_guard, "source_allowed", lambda: False):
            self.assertTrue(ki_core.tool_on("file_info"))           # it prints no code

    def test_the_result_carries_every_fact_as_data(self):
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "file_info", "arguments": {"path": "shop-api:app/Http/Controllers/OrderController.php"}}}
        reply = mcp_rpc.handle_message(call, call=lambda name, args: ki_core.call_tool(name, args),
                                       instructions=lambda: "",
                                       provenance=lambda text, want, led=None: ki_core.provenance(text, None, want, led))
        facts = reply["result"]["_meta"]["ki/provenance"]
        src = facts["sources"][0]
        self.assertEqual((src["project"], src["path"], src["line"]),
                         ("shop-api", "app/Http/Controllers/OrderController.php", None))
        self.assertEqual(src["git"]["commit"], self.head)
        self.assertIn("sha256", src["file"])
        self.assertEqual(facts["index"]["built"], "2026-12-15 08:00:00")


if __name__ == "__main__":
    unittest.main()
