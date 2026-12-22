#!/usr/bin/env python3
"""The graph in Postgres answers like the graph in graph.json.

Needs a database: KI_DATABASE_URL (see .env.pg). Without it, or without psycopg, the tests are skipped.
Each run works in a schema of its own and drops it at the end.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import access

try:
    import pg
    import pg_graph
    READY = bool(os.environ.get("KI_DATABASE_URL")) and pg.available()
except ImportError:
    READY = False

REAL_GRAPH = os.path.join(os.path.abspath(os.environ.get("KI_TEST_REAL_KI") or os.path.dirname(BIN)),
                          "graphify-out", "graph.json")


def fixture() -> dict:
    """api + web + admin, a table, a domain anchor, one cross-project request and one dangling name."""
    def n(i, repo, typ="code", **extra):
        return {"id": i, "label": i.split("::")[1], "repo": repo, "type": typ,
                "source_file": f"{i.replace('::', '/')}.x", "community": 1,
                "community_name": f"{repo} · things", **extra}

    def e(s, t, rel="calls", **extra):
        return {"source": s, "target": t, "relation": rel, "confidence": "EXTRACTED", "weight": 1.0, **extra}
    return {
        "directed": False, "multigraph": True, "graph": {"x": 1}, "built_at_commit": "abc",
        "nodes": [
            n("api::OrderController", "api", "controller"), n("api::Order", "api", "model"),
            n("api::Mailer", "api"), n("web::orders", "web", "file"), n("web::cart", "web", "file"),
            n("admin::Secret", "admin"), n("admin::Panel", "admin", "file"),
            n("db::orders", "db", "db_table"), n("db::secrets", "db", "db_table"),
            n("domain::Billing", "domain", "domain"),
            {"id": "api::nolabel", "repo": "api", "type": "code", "source_file": ""},
        ],
        "links": [
            e("api::OrderController", "api::Order", source_file="app/C.php", source_location="L10"),
            e("web::orders", "api::OrderController", "http_request", http_method="GET", http_uri="v2/orders"),
            e("admin::Panel", "api::OrderController", "http_request", http_method="POST", http_uri="v2/orders"),
            e("api::Order", "db::orders", "defines_table"),
            e("admin::Secret", "db::secrets", "defines_table"),
            e("admin::Secret", "admin::Panel"),
            e("api::Order", "domain::Billing", "in_domain"),
            e("api::Mailer", "domain::Billing", "in_domain"),
            e("web::cart", "web::orders", "imports"),
            e("api::Order", "api::Order", "calls"),
            e("api::nolabel", "api::Order", "references"),
        ],
        "hyperedges": [{"x": 1}],
    }


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class PgGraph(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = f"ki_test_{os.getpid()}"
        cls.db = pg.connect(schema=cls.schema)
        pg.migrate(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.db.execute(f'DROP SCHEMA IF EXISTS "{cls.schema}" CASCADE')
        cls.db.commit()
        cls.db.close()

    def load(self, g: dict) -> int:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(g, f)
        try:
            return pg_graph.load(self.db, f.name)
        finally:
            os.unlink(f.name)

    def test_whole_graph_comes_back_as_it_went_in(self):
        g = fixture()
        self.load(g)
        self.assertEqual(pg_graph.view(self.db), g)

    def test_a_new_build_replaces_the_old_one(self):
        first = self.load(fixture())
        g = fixture()
        g["nodes"] = g["nodes"][:3]
        g["links"] = g["links"][:1]
        second = self.load(g)
        self.assertGreater(second, first)
        self.assertEqual(pg_graph.current(self.db), second)
        self.assertEqual(pg_graph.view(self.db), g)
        self.assertEqual(self.db.execute("SELECT count(*) FROM builds").fetchone()[0], 1)

    def test_a_failed_load_keeps_the_published_build(self):
        build = self.load(fixture())
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write('{"nodes": [{"id": "a"}, {"id": "a"}], "links": []}')   # one id twice: the load fails
        try:
            with self.assertRaises(pg.psycopg.errors.UniqueViolation):
                pg_graph.load(self.db, f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(pg_graph.current(self.db), build)
        self.assertEqual(pg_graph.view(self.db), fixture())

    def test_view_of_a_limited_caller_is_filter_graph(self):
        g = fixture()
        self.load(g)
        for allowed in ({"web"}, {"api"}, {"api", "web"}, {"admin"}, {"nobody"}, set()):
            for keep in (True, False):
                with self.subTest(allowed=sorted(allowed), keep=keep):
                    self.assertEqual(pg_graph.view(self.db, allowed, keep),
                                     access.filter_graph(fixture(), allowed, keep))

    def test_routes_view_has_no_domain_anchors(self):
        self.load(fixture())
        want = access.strip_domains(access.filter_graph(fixture(), {"api"}, True))
        self.assertEqual(pg_graph.view(self.db, {"api"}, True, routes=True), want)
        self.assertEqual(pg_graph.view(self.db, routes=True), access.strip_domains(fixture()))

    def test_neighbors_text_is_the_file_answer(self):
        import routes
        g = fixture()
        self.load(g)
        for node in ("api::OrderController", "api::Order", "db::orders", "api::nolabel", "no::such"):
            with self.subTest(node=node):
                self.assertEqual(pg_graph.neighbors(self.db, node), routes.neighbors(g, node))
        limited = access.filter_graph(fixture(), {"web"}, True)
        self.assertEqual(pg_graph.neighbors(self.db, "api::OrderController", {"web"}, True),
                         routes.neighbors(limited, "api::OrderController"))
        self.assertEqual(pg_graph.neighbors(self.db, "admin::Secret", {"web"}, True), "")

    def test_neighbors_print_the_trust_tag(self):
        import routes
        g = fixture()
        g["links"] += [
            {"source": "api::Mailer", "target": "api::Order", "relation": "references", "confidence": "EXTRACTED",
             "_origin": "ki-scip", "source_file": "app/M.php", "source_location": "L3"},
            {"source": "api::Mailer", "target": "api::OrderController", "relation": "calls",
             "confidence": "EXTRACTED", "_confirmed_by": "ki-scip"},
            {"source": "api::Mailer", "target": "web::cart", "relation": "documents", "confidence": "INFERRED"}]
        self.load(g)
        out = pg_graph.neighbors(self.db, "api::Mailer")
        self.assertEqual(out, routes.neighbors(g, "api::Mailer"))
        self.assertIn("  --> Order [references] scip app/M.php:L3", out)
        self.assertIn("  --> OrderController [calls] scip", out)
        self.assertIn("  --> cart [documents] inf", out)
        self.assertIn("  --> Billing [in_domain] ext", out)
        self.assertNotIn("[EXTRACTED]", out)

    @unittest.skipUnless(os.path.isfile(REAL_GRAPH), "no built graph in this checkout")
    def test_real_graph_round_trip_and_views(self):
        import routes
        with open(REAL_GRAPH, encoding="utf-8") as f:
            g = json.load(f)
        pg_graph.load(self.db, REAL_GRAPH)
        self.assertEqual(pg_graph.view(self.db), g)
        repos = sorted({n.get("repo") for n in g["nodes"]} - {"db", "domain", "", None})
        for allowed in ({repos[0]}, set(repos[:2])):
            for keep in (True, False):
                with open(REAL_GRAPH, encoding="utf-8") as f:
                    want = access.filter_graph(json.load(f), allowed, keep)
                self.assertEqual(pg_graph.view(self.db, allowed, keep), want)
        for n in g["nodes"][::400]:
            self.assertEqual(pg_graph.neighbors(self.db, n["id"]), routes.neighbors(g, n["id"]))


if __name__ == "__main__":
    unittest.main()
