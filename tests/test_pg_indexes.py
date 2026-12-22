#!/usr/bin/env python3
"""The contract indexes and route tables in Postgres answer like the JSON files.

contracts_search, connections and problems read graphify-out/contracts.json, connections.json and
problems.json in the file backend. With KI_DATABASE_URL they read the tables that bin/pg_publish.py
fills; the text of every answer must be the same. Skipped without a database (see _pgtest.py).
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from _pgtest import REAL_KI, PgCase

import contracts

ROWS = {
    "contracts": [
        {"project": "api", "method": "GET|HEAD", "uri": "v2/orders", "name": "orders.index",
         "action": "App\\Http\\Controllers\\OrderController@index", "middleware": ["api"], "defined": "",
         "callers": [{"repo": "web", "at": "src/orders.ts:L12"}, {"repo": "admin", "at": "a.ts:L3"}]},
        {"project": "api", "method": "POST", "uri": "v2/orders/{id}/pay", "name": "",
         "action": "App\\Http\\Controllers\\PayController@pay", "middleware": [], "defined": "", "callers": []},
        {"project": "admin", "method": "DELETE", "uri": "secret/{id}", "name": "secret.drop",
         "action": "Admin\\SecretController@drop", "middleware": ["auth"], "defined": "",
         "callers": [{"repo": "web", "at": "src/x.ts:L1"}]},
    ],
    "connections": [
        {"from": "web", "to": "api", "protocol": "http", "summary": "orders", "doc": "", "owner": "generated"},
        {"from": "admin", "to": "api", "protocol": "http", "summary": "pay", "doc": "qmd://ki-admin/c.md",
         "owner": "admin"},
        {"from": "api", "to": "mail", "protocol": "smtp", "summary": "mails", "doc": "", "owner": "api"},
    ],
    "problems": [
        {"project": "api", "kind": "no-contracts-dir", "where": "/srv/api/contracts/", "message": "No docs."},
        {"project": "web", "kind": "unknown-route", "where": "src/x.ts:L1",
         "message": "calls DELETE secret/{id} of admin, which admin does not document"},
    ],
}
FILES = {"contracts": "contracts.json", "connections": "connections.json", "problems": "problems.json"}


class _Indexes(PgCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = self._tmp.name
        for name, target in (("CONTRACTS", "contracts.json"), ("CONNECTIONS", "connections.json"),
                             ("PROBLEMS", "problems.json")):
            p = mock.patch.object(contracts, name, os.path.join(self.out, target))
            p.start()
            self.addCleanup(p.stop)

    def write(self, rows: dict) -> None:
        for kind, lst in rows.items():
            with open(os.path.join(self.out, FILES[kind]), "w", encoding="utf-8") as f:
                json.dump(lst, f)

    def publish(self, routes: dict | None = None) -> None:
        import pg_publish
        pg_publish.publish(self.db, out=self.out, routes=routes or {})

    def both(self, fn, *args):
        """(file answer, Postgres answer) of one contracts.py query; an exception counts as its text."""
        def call():
            try:
                return fn(*args)
            except Exception as e:  # noqa: BLE001
                return f"{type(e).__name__}: {e}"
        with self.file_mode():
            want = call()
        return want, call()

    QUERIES = [
        (contracts.contracts_search, "orders", None, 100_000, None, None),
        (contracts.contracts_search, "orders", None, 100_000, None, {"web"}),
        (contracts.contracts_search, "secret", None, 100_000, None, {"web"}),
        (contracts.contracts_search, "pay", None, 100_000, None, {"admin"}),
        (contracts.contracts_search, "nothing-like-this", None, 100_000, None, None),
        (contracts.connections, "", None, None),
        (contracts.connections, "api", None, {"web"}),
        (contracts.connections, "mail", None, {"admin"}),
        (contracts.problems, "", None, None, None, None),
        (contracts.problems, "web", {"web"}, None, None, {"web"}),
        (contracts.problems, "", {"api"}, None, [{"project": "api", "kind": "x", "where": "w", "message": "m"}], None),
    ]


class IndexParity(_Indexes):
    def test_not_built_is_the_same_error(self):
        # nothing published, no files: both backends say "not built yet"
        self.db.execute("DELETE FROM index_rows")
        self.db.execute("DELETE FROM meta WHERE key LIKE 'index:%%'")
        self.db.commit()
        for q in self.QUERIES:
            with self.subTest(q=q[:2]):
                want, got = self.both(*q)
                self.assertEqual(got, want)
                if not (q[0] is contracts.problems and q[4]):
                    self.assertIn("not built yet", want)

    def test_answers_are_the_file_answers(self):
        self.write(ROWS)
        self.publish()
        for q in self.QUERIES:
            with self.subTest(q=q[:2], args=q[1:]):
                want, got = self.both(*q)
                self.assertEqual(got, want)

    def test_an_empty_index_is_built(self):
        self.write({k: [] for k in ROWS})
        self.publish()
        for q in self.QUERIES:
            with self.subTest(q=q[:2]):
                want, got = self.both(*q)
                self.assertEqual(got, want)
                self.assertNotIn("not built yet", got)

    def test_a_new_publish_replaces_the_rows(self):
        self.write(ROWS)
        self.publish()
        self.write({k: v[:1] for k, v in ROWS.items()})
        self.publish()
        for q in self.QUERIES:
            want, got = self.both(*q)
            self.assertEqual(got, want)

    def test_load_index_gives_the_same_list(self):
        self.write(ROWS)
        self.publish()
        for kind, name in FILES.items():
            path = os.path.join(self.out, name)
            with self.file_mode():
                want = contracts.load_index(path)
            self.assertEqual(contracts.load_index(path), want)

    def test_ki_core_tools_give_the_same_text(self):
        import ki_core
        self.write(ROWS)
        self.publish()
        projects = {"api": [], "web": [], "admin": []}
        import access
        for is_open in (True, False):   # the setting `contracts` (all / own) is held fixed here
            with mock.patch.object(ki_core, "PROJECTS", projects), mock.patch.object(ki_core, "HOME_PROJECTS", []), \
                    mock.patch.object(access, "contracts_open", lambda is_open=is_open: is_open):
                self._tools_same()

    def _tools_same(self):
        import ki_core
        for tool, args in (("contracts_search", {"query": "orders"}), ("connections", {}),
                           ("connections", {"service": "api"}), ("problems", {}), ("problems", {"project": "web"})):
            for allowed in (None, {"web"}, {"api", "admin"}):
                with self.subTest(tool=tool, args=args, allowed=allowed):
                    want, got = self.both(ki_core.call_tool, tool, args, allowed)
                    self.assertEqual(got, want)


class RouteTables(_Indexes):
    def test_route_tables_round_trip(self):
        import pg_index
        api = [{"domain": None, "method": "GET|HEAD", "uri": "v2/x", "name": None, "action": "A@b",
                "middleware": ["api"], "path": None}]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(api, f)
        self.addCleanup(os.unlink, f.name)
        self.write(ROWS)
        self.publish({"api": f.name})
        self.assertEqual(pg_index.routes(self.db, "api"), api)
        self.assertIsNone(pg_index.routes(self.db, "web"))
        self.publish({})
        self.assertIsNone(pg_index.routes(self.db, "api"))   # a project without a table loses it


class Publish(_Indexes):
    """bin/pg_publish.py: one transaction for the whole build; a failure keeps the previous build."""

    def graph(self, nodes: list[str]) -> str:
        path = os.path.join(self.out, "graph.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"nodes": [{"id": n, "label": n, "repo": "api"} for n in nodes], "links": []}, f)
        return path

    def state(self):
        import pg_graph
        import pg_index
        view = pg_graph.view(self.db)
        return ([n["id"] for n in view["nodes"]], pg_index.load("contracts"), pg_index.routes(self.db, "api"))

    def test_a_failed_publish_keeps_everything(self):
        import pg
        import pg_publish
        routes = os.path.join(self.out, "routes.api.json")
        with open(routes, "w") as f:
            json.dump([{"uri": "a"}], f)
        self.write(ROWS)
        pg_publish.publish(self.db, graph=self.graph(["a", "b"]), out=self.out, routes={"api": routes})
        before = self.state()
        # a broken index file: nothing is written
        with open(os.path.join(self.out, "connections.json"), "w") as f:
            f.write("{broken")
        with self.assertRaises(ValueError):
            pg_publish.publish(self.db, graph=self.graph(["c"]), out=self.out, routes={})
        self.assertEqual(self.state(), before)
        # a graph that fails inside the transaction (one id twice): the indexes stay too
        self.write({k: [] for k in ROWS})
        with self.assertRaises(pg.psycopg.errors.UniqueViolation):
            pg_publish.publish(self.db, graph=self.graph(["c", "c"]), out=self.out, routes={})
        self.db.rollback()
        self.assertEqual(self.state(), before)

    def test_an_equal_signature_is_skipped(self):
        import pg_publish
        self.write(ROWS)
        first = pg_publish.publish(self.db, graph=self.graph(["a"]), out=self.out, sig="s1")
        self.assertIn("graph_build", first)
        self.assertEqual(pg_publish.publish(self.db, graph=self.graph(["b"]), out=self.out, sig="s1"),
                         {"skipped": "inputs unchanged"})
        self.assertEqual(self.state()[0], ["a"])
        pg_publish.publish(self.db, graph=self.graph(["b"]), out=self.out, sig="s2")
        self.assertEqual(self.state()[0], ["b"])


@unittest.skipUnless(os.path.isfile(os.path.join(REAL_KI, "graphify-out", "contracts.json")), "no built KI in this checkout")
class RealIndexes(_Indexes):
    def test_real_indexes(self):
        import pg_index
        real = os.path.join(REAL_KI, "graphify-out")
        rows = {}
        for kind, name in FILES.items():
            with open(os.path.join(real, name), encoding="utf-8") as f:
                rows[kind] = json.load(f)
        self.write(rows)
        routes = {}
        for fn in sorted(os.listdir(REAL_KI)):
            if fn.startswith("routes.") and fn.endswith(".json"):
                routes[fn[len("routes."):-len(".json")]] = os.path.join(REAL_KI, fn)
        self.publish(routes)
        projects = sorted({r["project"] for r in rows["contracts"]} | {c["repo"] for r in rows["contracts"]
                                                                       for c in r["callers"]})
        queries = [(contracts.contracts_search, w, None, 100_000, None, v)
                   for w in ("auth", "api/listings", "get", "zzz") for v in (None, {projects[0]}, set(projects[1:]))]
        queries += [(contracts.connections, s, None, v) for s in ("", projects[0]) for v in (None, {projects[-1]})]
        queries += [(contracts.problems, p, a, None, None, None) for p in ("", projects[0]) for a in (None, {projects[0]})]
        for q in queries:
            with self.subTest(q=q[:2], args=q[1:]):
                want, got = self.both(*q)
                self.assertEqual(got, want)
        for project, path in routes.items():
            with open(path, encoding="utf-8") as f:
                self.assertEqual(pg_index.routes(self.db, project), json.load(f))


if __name__ == "__main__":
    unittest.main()
