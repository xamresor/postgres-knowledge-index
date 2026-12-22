#!/usr/bin/env python3
"""The graph tools answer from Postgres with the text they give from graph.json.

graph_explain, graph_affected, graph_routes, graph_path, repo_map (and `unused`), review_context and
the code half of `search` run graphify and bin/routes.py, review.py, repomap.py in the graph worker.
With KI_DATABASE_URL the worker takes its graph from the published build (bin/pg_graph.py) instead of
the file; everything after that is the same code. Each answer is compared with the file backend's,
for a local caller and for limited ones, with and without the warm worker.

Skipped without a database (see _pgtest.py) or without graphify's interpreter.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import unittest
from unittest import mock

from _pgtest import REAL_GRAPH, REAL_KI, PgCase

import access
import contracts
import datadict
import ki_core
import warm


def fixture() -> dict:
    """api + web + admin: classes with methods, a frontend call, a table, domain anchors, two names
    defined twice (an exact class pick and an ambiguous label)."""
    def n(i, repo, typ="code", src=None, **extra):
        return {"id": i, "label": i.split("::")[-1], "repo": repo, "type": typ, "file_type": "code",
                "source_file": src or f"{i.split('::')[1]}.x", "community": 1,
                "community_name": f"{repo} · things", **extra}

    def e(s, t, rel="calls", **extra):
        return {"source": s, "target": t, "relation": rel, "confidence": "EXTRACTED", "weight": 1.0,
                "source_file": "f.x", **extra}
    return {
        "directed": True, "multigraph": False, "graph": {}, "hyperedges": [],
        "nodes": [
            n("api::LoginController", "api", "controller", "app/Http/LoginController.php"),
            n("api::LoginController::login", "api", "method", "app/Http/LoginController.php", label=".login()"),
            n("api::AuthService", "api", "service", "app/Services/AuthService.php"),
            n("api::AuthService::check", "api", "method", "app/Services/AuthService.php", label=".check()"),
            n("api::UserRepo", "api", "class", "app/Repos/UserRepo.php"),
            n("api::User", "api", "model", "app/Models/User.php"),
            n("api::user_helper", "api", "symbol", "app/helpers.php", label="User"),
            n("api::Unused", "api", "class", "app/Unused.php"),
            n("api::Report", "api", "class", "app/Report.php"),
            n("api::Mailer", "api", "class", "app/Mailer.php"),
            n("web::LoginPage", "web", "file", "src/LoginPage.vue"),
            n("web::Store", "web", "file", "src/store.ts"),
            n("web::check", "web", "symbol", "src/check.ts", label=".check()"),
            n("admin::Secret", "admin", "class", "Secret.php"),
            n("db::users", "db", "db_table", "", label="users"),
            n("domain::Auth", "domain", "domain", ""),
            n("domain::Billing", "domain", "domain", ""),
        ],
        "links": [
            e("api::LoginController", "api::LoginController::login", "method"),
            e("api::AuthService", "api::AuthService::check", "method"),
            e("api::LoginController::login", "api::AuthService::check", _confirmed_by="ki-scip"),
            e("api::LoginController", "api::AuthService"),
            e("api::AuthService", "api::UserRepo"),
            e("api::UserRepo", "api::User", "references", _origin="ki-scip"),
            e("api::User", "db::users", "defines_table"),
            e("api::user_helper", "api::User", "calls"),
            e("web::LoginPage", "api::LoginController", "http_request", http_method="POST", http_uri="login"),
            e("web::LoginPage", "web::Store", "imports"),
            e("web::LoginPage", "web::check", "calls"),
            e("admin::Secret", "api::UserRepo"),
            e("admin::Secret", "db::users", "sql"),
            e("api::LoginController", "domain::Auth", "in_domain"),
            e("web::LoginPage", "domain::Auth", "in_domain"),
            e("admin::Secret", "domain::Auth", "in_domain"),
            e("api::Report", "domain::Billing", "in_domain"),
            e("api::Mailer", "domain::Billing", "in_domain"),
        ],
    }


PROJECTS = {"api": [], "web": [], "admin": []}
CONTRACTS = [{"project": "api", "method": "POST", "uri": "login", "name": "", "middleware": ["api"],
              "action": "App\\Http\\LoginController@login", "defined": "",
              "callers": [{"repo": "web", "at": "src/LoginPage.vue:L3"}]}]

CALLS = [
    ("graph_explain", {"symbol": "LoginController"}),
    ("graph_explain", {"symbol": "User"}),
    ("graph_explain", {"symbol": "AuthService.check"}),
    ("graph_explain", {"symbol": "check"}),
    ("graph_explain", {"symbol": "api:UserRepo"}),
    ("graph_explain", {"symbol": "NoSuchThing"}),
    ("graph_affected", {"symbol": "UserRepo"}),
    ("graph_affected", {"symbol": "users"}),
    ("graph_affected", {"symbol": "User"}),
    ("graph_routes", {"from": "LoginPage", "to": "UserRepo"}),
    ("graph_routes", {"from": "Report", "to": "Mailer"}),
    ("graph_path", {"from": "LoginPage", "to": "User"}),
    ("graph_path", {"from": "LoginPage", "to": "Secret"}),
    ("repo_map", {"project": "api"}),
    ("repo_map", {}),
    ("repo_map", {"unused": True}),
    ("repo_map", {"unused": True, "project": "api"}),
    ("review_context", {"files": ["app/Services/AuthService.php", "app/Repos/UserRepo.php:1-5"]}),
    ("review_context", {"diff": "diff --git a/app/Models/User.php b/app/Models/User.php\n"
                                "--- a/app/Models/User.php\n+++ b/app/Models/User.php\n@@ -1,2 +1,3 @@\n x\n+y\n"}),
    ("search", {"q": "login", "domain": "code"}),
    ("search", {"q": "user repo", "domain": "code", "project": "api"}),
]
CONTRACT_MODES = ("own", "all")     # the setting `contracts`: `own` is the default of a server
ALLOWED = [None, {"web"}, {"api", "web"}, ki_core.AllProjects({"api", "web", "admin"})]


#: What only the owner of a project may read in an answer: names, files and folders of `fixture()`. The endpoint
#: of an http_request edge shows to the other side under `contracts: all`, and nothing else of its project.
MARKERS = {
    "api": ("AuthService", "UserRepo", "app/Services", "app/Repos", "app/helpers", "app/Models", "app/Unused",
            "app/Report", "app/Mailer", "Mailer"),
    "web": ("store.ts", "check.ts", "src/check"),
    "admin": ("Secret", "admin::", "Secret.php"),
}
ENDPOINTS = {"api": ("LoginController", "app/Http"), "web": ("LoginPage",)}


def _check_nothing_hidden(case: unittest.TestCase, answer: str, args: dict, allowed, mode: str) -> None:
    """No marker of a project outside `allowed` is in the answer. A word of the question itself does not count:
    a refusal may repeat it (test_a_hidden_name_reads_like_a_name_that_does_not_exist)."""
    if allowed is None:
        return
    asked = json.dumps(args)
    for project in set(MARKERS) - set(allowed):
        hidden = MARKERS[project] + (ENDPOINTS.get(project, ()) if mode == "own" else ())
        for marker in hidden:
            if marker not in asked:
                case.assertNotIn(marker, answer, f"a caller limited to {sorted(allowed)} reads a name of {project}")


def _start_worker_in_pg_mode() -> None:
    """The warm worker keeps the environment it started with; a server has one for its whole life.
    Start it with KI_DATABASE_URL set, then it can answer both backends in turn."""
    if warm._graph is None or not warm._graph._alive():
        if warm._graph is not None:
            warm._graph.kill()
        warm.graph().run(["explain", "warmup", "--graph", "@pg"])


def _graphify_ok() -> bool:
    return warm.graphify_python() is not None


class _Tools(PgCase):
    """A sandbox data home with `graph` as graph.json; the same graph, contracts and staged code
    published to the class's schema."""

    graph: dict = {}
    projects: dict = PROJECTS
    ki_dir: str | None = None     # a real data home to read code and indexes from (read only)


    def _code_roots(self, ki: str, repos: str) -> dict:
        """Where the code lives, as the tools read it: cache/sources.json of the last build (the code read
        in place), else the stage folders of an old build or of a fixture."""
        src = os.path.join(ki, "cache", "sources.json")
        if os.path.isfile(src):
            import project_files
            tree = project_files.Tree.open(src)
            return {n: list(tree.roots(n)) for n in self.projects if tree.roots(n)}
        return {n: os.path.join(repos, n) for n in self.projects if os.path.isdir(os.path.join(repos, n))}

    def setUp(self):
        if not _graphify_ok():
            self.skipTest("graphify's interpreter was not found")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        d = self._tmp.name
        out = os.path.join(d, "graphify-out")
        os.makedirs(out)
        self.graph_file = os.path.join(out, "graph.json")
        if self.ki_dir:
            self.graph_file = os.path.join(self.ki_dir, "graphify-out", "graph.json")
            out = os.path.dirname(self.graph_file)
        else:
            with open(self.graph_file, "w") as f:
                json.dump(self.graph, f)
            with open(os.path.join(out, "contracts.json"), "w") as f:
                json.dump(CONTRACTS, f)
            os.makedirs(os.path.join(d, "repos", "api", "app"))
            with open(os.path.join(d, "repos", "api", "app", "Report.php"), "w") as f:
                f.write("<?php // uses Mailer\n")
        self.more_files(d)
        ki = self.ki_dir or d
        for target, name, value in (
                (access, "GRAPH", self.graph_file), (access, "FILTERED_DIR", os.path.join(d, "filtered")),
                (ki_core, "GRAPH", self.graph_file), (ki_core, "KI", ki), (ki_core, "PROJECTS", self.projects),
                (ki_core, "HOME_PROJECTS", []), (ki_core, "DOC_PROJECTS", set()),
                (contracts, "CONTRACTS", os.path.join(out, "contracts.json")),
                (contracts, "CONNECTIONS", os.path.join(out, "connections.json")),
                (contracts, "PROBLEMS", os.path.join(out, "problems.json"))):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        rg = shutil.which("rg") or os.environ.get("KI_TEST_RG")
        if rg and not shutil.which("rg"):    # code_grep's file backend finds ripgrep on PATH
            os.makedirs(os.path.join(d, "bin"))
            os.symlink(rg, os.path.join(d, "bin", "rg"))
            p = mock.patch.dict(os.environ, {"PATH": os.path.join(d, "bin") + os.pathsep + os.environ["PATH"]})
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {"KI_ADDONS": "code-grep"})   # off by default: no code in the database
        p.start()
        self.addCleanup(p.stop)
        import pg_publish
        repos = os.path.join(ki, "repos")
        pg_publish.publish(self.db, graph=self.graph_file, out=out,
                           repos=self._code_roots(ki, repos))

    def more_files(self, data: str) -> None:
        """For a subclass: files of the data home, written before the publish."""

    def both(self, tool: str, args: dict, allowed=None, mode: str = "all") -> tuple[str, str]:
        """(file answer, Postgres answer). The paging cursor is random per call: it is blanked. The
        setting `contracts` (`mode`: all / own) is held fixed: it belongs to the server state."""
        def call():
            try:
                out = ki_core.call_tool(tool, dict(args), allowed)
            except ki_core.ToolError as e:
                out = f"ToolError: {e}"
            return re.sub(r'cursor: "c_[A-Za-z0-9_-]+"', 'cursor: "c_*"', out)
        # Held fixed in the environment too (2026-12-18): the Postgres side answers from a worker PROCESS,
        # which a patch of this process does not reach. While the default was `all` the two agreed by luck;
        # with the default `own` (0.21.0) the worker hid what the file side showed.
        with mock.patch.object(access, "contracts_open", lambda: mode == "all"), \
                mock.patch.dict(os.environ, {"KI_CONTRACTS": mode}):
            with self.file_mode():
                want = call()
            return want, call()

    def every_tool(self, mode: str, callers=ALLOWED) -> None:
        """Every call of CALLS for every caller: both backends answer alike, and tell nothing of a project the
        caller may not see."""
        for tool, args in CALLS:
            for allowed in callers:
                with self.subTest(tool=tool, args=args, allowed=allowed, contracts=mode):
                    want, got = self.both(tool, args, allowed, mode)
                    _check_nothing_hidden(self, want, args, allowed, mode)
                    self.assertNotIn("graph worker error", got)
                    if _own_code_search(tool, args):     # what it hides: tests/test_pg_every_tool.py
                        _check_own_code_search(self, got, args, allowed, want)
                        continue
                    self.assertEqual(got, want)
                    _check_nothing_hidden(self, got, args, allowed, mode)


def _check_trust_tags(case: _Tools) -> None:
    """Both modes print the same trust tags. A SCIP edge says `scip` where KI prints the list (a class
    picked by ID: bin/routes.py `neighbors`) and `ext` where graphify prints it (it knows only the
    confidence word), in both modes alike."""
    want, got = case.both("graph_explain", {"symbol": "User"})
    case.assertEqual(got, want)
    case.assertIn("  <-- UserRepo [references] scip f.x", got)
    want, got = case.both("graph_explain", {"symbol": "UserRepo"})
    case.assertEqual(got, want)
    case.assertIn("  --> User [references] ext\n", got)   # graphify prints a file only with a line
    want, got = case.both("graph_explain", {"symbol": "AuthService.check"})
    case.assertEqual(got, want)
    case.assertIn("  <-- .login() [calls] scip f.x", got)
    for out in (want, got):
        case.assertNotIn("[EXTRACTED]", out)


class GraphToolsOnce(_Tools):
    """Without the warm worker: the file backend runs graphify on a filtered copy, Postgres runs one
    worker process per call on the view."""
    graph = fixture()

    def test_every_tool_every_caller(self):
        self.every_tool("all")
        self.every_tool("own", [{"web"}])      # a process per call: the other callers are GraphToolsWarm's

    def test_trust_tags(self):
        _check_trust_tags(self)

    def test_no_filtered_file_is_written_in_postgres_mode(self):
        ki_core.call_tool("graph_explain", {"symbol": "LoginPage"}, {"web"})
        ki_core.call_tool("graph_path", {"from": "LoginPage", "to": "User"}, {"web", "api"})
        self.assertFalse(os.path.exists(access.FILTERED_DIR))

    def test_a_new_build_is_seen(self):
        self.assertIn("UserRepo", ki_core.call_tool("graph_explain", {"symbol": "AuthService"}, None))
        g = fixture()
        g["links"] = [e for e in g["links"] if e["target"] != "api::UserRepo"]
        with open(self.graph_file, "w") as f:
            json.dump(g, f)
        import pg_publish
        pg_publish.publish(self.db, graph=self.graph_file)
        want, got = self.both("graph_explain", {"symbol": "AuthService"})
        self.assertEqual(got, want)
        self.assertNotIn("UserRepo", got)

    def test_labels_and_tables_follow_the_build(self):
        with self.file_mode():
            rows, tables = ki_core.labels(ki_core.GRAPH), datadict.graph_tables(ki_core.GRAPH)
            index = ki_core._graph_index(ki_core.GRAPH)
        import pg_backend
        self.assertEqual(ki_core.labels(pg_backend.GRAPH), rows)
        self.assertEqual(ki_core._graph_index(pg_backend.GRAPH), index)
        self.assertEqual(datadict.graph_tables(pg_backend.GRAPH), tables)


def _own_code_search(tool, args) -> bool:
    """search with domain code answers from bin/code_search.py in Postgres mode (ranked symbols), and
    from graphify's walk in file mode: the two answers differ on purpose, so they are not compared."""
    return tool == "search" and args.get("domain") == "code"


def _check_own_code_search(test, got, args, allowed, want=None):
    """The Postgres answer: ranked symbols, only from the projects the caller may see and asked for.
    A project outside the caller's view is refused the same way in both modes."""
    if allowed is not None and args.get("project") and args["project"] not in allowed:
        test.assertEqual(got, want)
        return
    test.assertIn("Best matches for:", got)
    test.assertNotIn("Traversal: BFS", got)
    may = set(allowed) if allowed is not None else None
    if args.get("project"):
        may = {args["project"]} if may is None else may & {args["project"]}
    if may is not None:
        for project in re.findall(r"^- .*? \(\w+, ([\w-]+)\)", got, re.M):
            test.assertIn(project, may)


class GraphToolsWarm(_Tools):
    """With the warm worker (the servers): one worker process serves both backends in turn."""
    graph = fixture()

    @staticmethod
    def restart_worker(mode: str) -> None:
        """The worker keeps the setting `contracts` it was started with."""
        warm._graph.kill()
        with mock.patch.dict(os.environ, {"KI_CONTRACTS": mode}):
            _start_worker_in_pg_mode()

    def setUp(self):
        super().setUp()
        p = mock.patch.object(warm, "ENABLED", True)
        p.start()
        self.addCleanup(p.stop)
        _start_worker_in_pg_mode()

    @classmethod
    def tearDownClass(cls):
        if warm._graph is not None:
            warm._graph.kill()
            warm._graph = None
        super().tearDownClass()

    def test_every_tool_every_caller(self):
        for mode in CONTRACT_MODES:
            self.restart_worker(mode)
            self.every_tool(mode, [*ALLOWED, {"api"}])

    def test_a_hidden_name_reads_like_a_name_that_does_not_exist(self):
        """A caller must not learn that a hidden symbol exists from the way it is refused."""
        self.restart_worker("own")
        for tool, arg in (("graph_explain", "symbol"), ("graph_affected", "symbol"), ("graph_path", "to"),
                          ("graph_routes", "to")):
            rest = {"from": "LoginPage"} if arg == "to" else {}
            with self.subTest(tool=tool):
                hidden = self.both(tool, {**rest, arg: "Secret"}, {"web"}, "own")
                unknown = self.both(tool, {**rest, arg: "Zzqqxx"}, {"web"}, "own")
                self.assertEqual([a.replace("Secret", "Zzqqxx") for a in hidden], list(unknown))

    def test_trust_tags(self):
        _check_trust_tags(self)

    def test_build_done_is_the_published_build(self):
        import pg_backend
        self.assertEqual(warm.GraphWorker.build_done(pg_backend.GRAPH), pg_backend.graph_build())


@unittest.skipUnless(os.path.isfile(REAL_GRAPH), "no built graph in this checkout")
class RealGraphTools(_Tools):
    """The real graph of this checkout (read only), through the warm worker."""
    ki_dir = REAL_KI
    projects = ki_core.load_projects(os.path.join(REAL_KI, "ki.projects.toml"))

    def setUp(self):
        super().setUp()
        p = mock.patch.object(warm, "ENABLED", True)
        p.start()
        self.addCleanup(p.stop)
        _start_worker_in_pg_mode()

    @classmethod
    def tearDownClass(cls):
        if warm._graph is not None:
            warm._graph.kill()
            warm._graph = None
        super().tearDownClass()

    def test_real_graph(self):
        with open(REAL_GRAPH, encoding="utf-8") as f:
            g = json.load(f)
        repos = sorted({n.get("repo") for n in g["nodes"]} - {"db", "domain", None, ""})
        calls = [
            ("graph_explain", {"symbol": "AuthController"}), ("graph_explain", {"symbol": "Category"}),
            ("graph_affected", {"symbol": "Category"}), ("graph_affected", {"symbol": "AuthController"}),
            ("graph_routes", {"from": "AuthController", "to": "User"}),
            ("graph_path", {"from": "AuthController", "to": "Category"}),
            ("repo_map", {"project": "renget-api"}), ("repo_map", {}),
            ("repo_map", {"unused": True, "project": "sereda-admin"}),
            ("review_context", {"files": ["app/Http/Controllers/Api/AuthController.php"]}),
            ("search", {"q": "listing price", "domain": "code"}),
            ("contracts_search", {"query": "auth"}), ("connections", {}), ("problems", {}),
            ("code_grep", {"pattern": r"Route::\w+", "limit": 200}),
        ]
        for tool, args in calls:
            for allowed in (None, {"renget-web"}, {"renget-api", "renget-web"}, set(repos[:2])):
                with self.subTest(tool=tool, args=args, allowed=allowed):
                    t0 = time.monotonic()
                    want, got = self.both(tool, args, allowed)
                    if _own_code_search(tool, args):   # Postgres mode has its own code search: other text
                        _check_own_code_search(self, got, args, allowed, want)
                    else:
                        self.assertEqual(got, want)
                    self.assertLess(time.monotonic() - t0, 120)


if __name__ == "__main__":
    unittest.main()
