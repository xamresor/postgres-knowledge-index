#!/usr/bin/env python3
"""`ki graph` and `ki docs` through to Postgres: the real bin/ki with a fake graphify, a data home and a schema
of its own, and the published build read back from the tables.

The other build tests run without a database and the publish tests call bin/pg_publish.py directly, so the
step between them (bin/ki `publish_pg`: which files, which interpreter, which signature, what a failure
does) ran only on a live server. KI_TEST_GUARD goes to the processes bin/ki starts: bin/pg.py refuses the live
schema there too.

Skipped without a database (see _pgtest.py).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from _kitest import BIN, exe, node, write
from _pgtest import PgCase

#: `update` copies the graph the test wrote for the project; the other commands do nothing.
GRAPHIFY = r"""#!/bin/sh
echo "$*" >> "$FAKE_LOG"
case "$1" in
  --version) echo "graphify 0.0.0-fake" ;;
  update) mkdir -p "$GRAPHIFY_OUT"; cp "$FAKE_GRAPHS/$(basename "$(dirname "$GRAPHIFY_OUT")").json" "$GRAPHIFY_OUT/graph.json" ;;
esac
exit 0
"""
CONTROLLER = "Http/Controllers/OrderController.php"
METHODS = ("index", "store", "show", "update", "cancel", "refund")


def api_graph(extra: tuple[str, ...] = ()) -> dict:
    """The graph graphify would write for the `api` project: a controller with its methods, and a service."""
    path = f"app/{CONTROLLER}"
    nodes = [node("ctl", "OrderController", "", path, 3, file_type="code"),
             node("svc", "OrderService", "", "app/Services/OrderService.php", 3, file_type="code")]
    links = [{"source": "ctl", "target": "svc", "relation": "calls", "confidence": "EXTRACTED",
              "source_file": path, "source_location": "L5"}]
    for i, name in enumerate(METHODS + extra):
        nodes.append(node(f"ctl_{name}", f".{name}()", "", path, 5 + i, file_type="code"))
        links.append({"source": "ctl", "target": f"ctl_{name}", "relation": "method", "confidence": "EXTRACTED",
                      "source_file": path, "source_location": f"L{5 + i}"})
    return {"directed": True, "multigraph": False, "graph": {}, "nodes": nodes, "links": links}


class Build(PgCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = d = tmp.name
        self.home, self.graphs = os.path.join(d, "ki"), os.path.join(d, "graphs")
        exe(os.path.join(d, "bin", "graphify"), GRAPHIFY)
        write(os.path.join(d, "api", "app", CONTROLLER),
              "<?php\nnamespace App\\Http\\Controllers;\nclass OrderController {\n"
              + "".join(f"    public function {m}() {{}}\n" for m in METHODS) + "}\n")
        write(os.path.join(d, "api", "app", "Services", "OrderService.php"), "<?php\n\nclass OrderService {}\n")
        write(os.path.join(d, "api", "docs", "orders.md"), "# Orders\n\nHow an order is refunded.\n")
        write(os.path.join(d, "web", "src", "orders.ts"), "export const load = () => axios.get('/v1/orders')\n")
        write(os.path.join(d, "routes.json"), json.dumps([
            {"method": "GET|HEAD", "uri": "v1/orders", "name": "orders.index", "middleware": ["api"],
             "action": "App\\Http\\Controllers\\OrderController@index"}]))
        self.graph("api", api_graph())
        self.graph("web", {"directed": True, "multigraph": False, "graph": {}, "links": [],
                           "nodes": [node("orders", "orders.ts", "", "src/orders.ts", 1, file_type="code")]})
        write(os.path.join(self.home, "ki.projects.toml"),
              f'[[project]]\nname = "api"\ncode = ["{d}/api/app"]\ndocs = "{d}/api/docs"\nroutes = "{d}/routes.json"\n\n'
              f'[[project]]\nname = "web"\ncode = ["{d}/web/src"]\ncalls = ["{d}/web/src"]\nserves = "api"\n')
        self.db.rollback()
        for table in ("meta", "builds", "index_rows", "doc_collections"):
            self.db.execute(f"DELETE FROM {table}")
        self.db.commit()

    def graph(self, project: str, g: dict) -> None:
        write(os.path.join(self.graphs, f"{project}.json"), json.dumps(g))

    def ki(self, command: str, **extra) -> subprocess.CompletedProcess:
        env = {**os.environ, "KI_HOME": self.home, "KI_PG_PYTHON": sys.executable, "KI_ADDONS": "none",
               "KI_EMBED_URL": "", "KI_EMBED_BACKEND": "none", "KI_QMD_BACKEND": "none", "KI_COLLECTION": "ki",
               "FAKE_LOG": os.path.join(self.d, "calls.log"),
               "FAKE_GRAPHS": self.graphs, "PATH": os.path.join(self.d, "bin") + os.pathsep + os.environ["PATH"]}
        env.pop("KI_ROUTES_DIR", None)
        self.assertEqual(env["KI_PG_SCHEMA"], self.schema)      # never the default, which is the live one
        self.assertEqual(env["KI_TEST_GUARD"], "1")
        return subprocess.run(["bash", os.path.join(BIN, "ki"), command], env={**env, **extra},
                              capture_output=True, text=True, timeout=180)

    def ok(self, p: subprocess.CompletedProcess) -> str:
        self.assertEqual(p.returncode, 0, p.stdout[-1500:] + p.stderr[-1500:])
        return p.stdout

    def rows(self, sql: str, *args) -> list:
        out = self.db.execute(sql, args).fetchall()
        self.db.rollback()
        return out

    def labels(self) -> set[str]:
        return {r[0] for r in self.rows("SELECT label FROM nodes WHERE build_id = "
                                        "(SELECT value::int FROM meta WHERE key = 'graph_build')")}


class Graph(Build):
    def test_the_build_is_in_the_database_and_a_change_replaces_it(self):
        out = self.ok(self.ki("graph"))
        self.assertIn("Publishing the build into Postgres", out)
        self.assertEqual(self.labels(), {"OrderController", "OrderService", "orders.ts", "orders.md", "Order",
                                         *(f".{m}()" for m in METHODS)})
        self.assertIn(("web::orders", "api::ctl_index", "http_request"),
                      self.rows("SELECT source, target, relation FROM edges"))
        contract = self.rows("SELECT row FROM index_rows WHERE kind = 'contracts'")[0][0]
        self.assertEqual((contract["uri"], contract["callers"]), ("v1/orders", [{"at": "src/orders.ts:L1", "repo": "web"}]))
        self.assertEqual({k for (k,) in self.rows("SELECT DISTINCT kind FROM index_rows")},
                         {"contracts", "connections", "problems"})
        self.assertEqual(self.rows("SELECT DISTINCT project FROM route_rows"), [("api",)])
        self.assertEqual(self.rows("SELECT count(*) FROM code_files"), [(0,)])     # no add-on: no code text
        # and what a server answers from it
        import ki_core
        with mock.patch.object(ki_core, "PROJECTS", {"api": [], "web": []}):
            self.assertIn("web src/orders.ts:L1", ki_core.call_tool("contracts_search", {"query": "v1/orders"}))

        # an unchanged run keeps the build, a change replaces it
        first = self.rows("SELECT value FROM meta WHERE key = 'graph_build'")
        self.assertIn("inputs unchanged", self.ok(self.ki("graph")))
        self.assertEqual(self.rows("SELECT value FROM meta WHERE key = 'graph_build'"), first)
        self.graph("api", api_graph(extra=("archive",)))
        with open(os.path.join(self.d, "api", "app", CONTROLLER), "a", encoding="utf-8") as f:
            f.write("// archive\n")
        self.ok(self.ki("graph"))
        self.assertIn(".archive()", self.labels())
        self.assertEqual(self.rows("SELECT count(*) FROM builds WHERE kind = 'graph'"), [(1,)])     # the old one is gone

    def test_a_failed_publish_fails_the_build_keeps_the_old_one_and_is_tried_again(self):
        self.ok(self.ki("graph"))
        self.graph("api", api_graph(extra=("archive",)))
        with open(os.path.join(self.d, "api", "app", CONTROLLER), "a", encoding="utf-8") as f:
            f.write("// archive\n")
        broken = os.path.join(self.d, "python-without-a-database")
        exe(broken, f'#!/bin/sh\ncase "$1" in *pg_publish.py) exit 1 ;; esac\nexec "{sys.executable}" "$@"\n')
        p = self.ki("graph", KI_PG_PYTHON=broken)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("the database keeps the previous build", p.stderr)
        self.assertNotIn(".archive()", self.labels())
        out = self.ok(self.ki("graph"))
        self.assertIn("Inputs unchanged", out)                   # no second merge, only the publish
        self.assertIn(".archive()", self.labels())

    def code(self) -> dict[str, str]:
        return dict(self.rows("SELECT path, content FROM code_files WHERE project = 'api'"))

    def test_the_code_text_leaves_the_database_with_the_add_on(self):
        """The core keeps no code: a build after the switch must clear the copy, also when no input changed."""
        self.ok(self.ki("graph", KI_ADDONS="code-grep"))
        self.assertIn("class OrderController", self.code()[f"app/{CONTROLLER}"])
        self.ok(self.ki("graph", KI_ADDONS="none"))
        self.assertEqual(sorted(self.code()), [])

    def test_the_code_text_comes_with_the_add_on_switched_on_later(self):
        self.ok(self.ki("graph", KI_ADDONS="none"))
        self.ok(self.ki("graph", KI_ADDONS="code-grep"))
        self.assertIn(f"app/{CONTROLLER}", self.code())


class ProjectMap(Build):
    """KI_MAP: the build writes one page per domain from the published graph; `0` = none."""

    def setUp(self):
        super().setUp()
        self.ok(self.ki("graph"))

    def documents(self) -> set[str]:
        return {r[0] for r in self.rows("SELECT path FROM doc_documents WHERE active")}

    def test_the_switch(self):
        self.ok(self.ki("docs", KI_MAP="0"))
        self.assertEqual(self.documents(), {"orders.md"})
        self.assertFalse(os.path.exists(os.path.join(self.home, "map")))

        self.ok(self.ki("docs"))
        self.assertEqual(self.documents(), {"orders.md", "ki-map/order.md"})
        with open(os.path.join(self.home, "map", "api", "order.md"), encoding="utf-8") as f:
            page = f.read()
        self.assertIn("OrderController", page)
        self.assertIn("GET v1/orders", page)

        self.ok(self.ki("docs", KI_MAP="0"))          # switched off later, its pages leave the index
        self.assertEqual(self.documents(), {"orders.md"})


if __name__ == "__main__":
    unittest.main()
