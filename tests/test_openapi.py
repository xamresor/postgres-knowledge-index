#!/usr/bin/env python3
"""bin/openapi.py: an OpenAPI (or Swagger 2) file as the route table of a project that is not Laravel.

Its paths become rows of the same shape as `php artisan route:list --json`, so the HTTP edges
(bin/link_http.py), the contracts and the Postgres route tables work for any backend with a spec. The
handler of an operation is named by `x-handler` or `operationId` and found among the functions of the
backend's graph by name.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest

from _kitest import BIN

import contracts
import openapi
from test_ki_build import SAFE_GRAPHIFY, _exe

SPEC = {
    "openapi": "3.0.3",
    "info": {"title": "Items", "version": "1"},
    "servers": [{"url": "https://items.example.com/api/v1"}],
    "paths": {
        "/items": {
            "get": {"operationId": "list_items"},
            "post": {"operationId": "create_item", "x-handler": "app/items.py:create_item"},
            "parameters": [{"name": "trace", "in": "header"}],
        },
        "/items/{item_id}": {"get": {"operationId": "read_item"}, "delete": {}},
    },
}

#: bin/ki runs bin/openapi.py with `python3`; a YAML spec needs PyYAML there (not in the test's venv).
HAVE_YAML = subprocess.run(["python3", "-c", "import yaml"], capture_output=True).returncode == 0

YAML_SPEC = """openapi: 3.1.0
info: {title: Items, version: "1"}
paths:
  /orders/{id}:
    get:
      operationId: read_order
"""


class RouteTable(unittest.TestCase):
    def test_paths_become_route_rows(self):
        rows = openapi.routes(SPEC)
        got = sorted((r["method"], r["uri"], r["name"], r["action"]) for r in rows)
        self.assertEqual(got, [
            ("DELETE", "api/v1/items/{item_id}", "", ""),
            ("GET", "api/v1/items", "list_items", "list_items"),
            ("GET", "api/v1/items/{item_id}", "read_item", "read_item"),
            ("POST", "api/v1/items", "create_item", "app/items.py:create_item"),
        ])
        for r in rows:
            self.assertEqual(r["source"], "openapi")
            self.assertEqual(r["middleware"], [])

    def test_swagger_2_base_path(self):
        spec = {"swagger": "2.0", "basePath": "/v2", "paths": {"/pets": {"get": {"operationId": "pets"}}}}
        self.assertEqual([(r["method"], r["uri"]) for r in openapi.routes(spec)], [("GET", "v2/pets")])

    def test_a_relative_server_url_and_no_server(self):
        spec = dict(SPEC, servers=[{"url": "/api"}])
        self.assertIn("api/items", {r["uri"] for r in openapi.routes(spec)})
        spec = {k: v for k, v in SPEC.items() if k != "servers"}
        self.assertIn("items", {r["uri"] for r in openapi.routes(spec)})

    def test_a_laravel_route_table_is_left_as_it_is(self):
        data = b'[{"method": "GET|HEAD", "uri": "api/x", "action": "App\\\\Http\\\\Controllers\\\\X@y"}]'
        self.assertEqual(openapi.route_table_bytes(data, "routes.json"), data)

    def test_a_json_spec_becomes_a_route_table(self):
        out = json.loads(openapi.route_table_bytes(json.dumps(SPEC).encode(), "openapi.json"))
        self.assertIsInstance(out, list)
        self.assertEqual(len(out), 4)

    def test_a_json_object_that_is_no_spec_is_refused(self):
        with self.assertRaises(openapi.SpecError):
            openapi.route_table_bytes(b'{"hello": 1}', "x.json")

    @unittest.skipUnless(HAVE_YAML, "PyYAML is not installed for python3")
    def test_a_yaml_spec(self):
        with tempfile.TemporaryDirectory() as d:
            spec = os.path.join(d, "openapi.yaml")
            with open(spec, "w") as f:
                f.write(YAML_SPEC)
            p = subprocess.run(["python3", os.path.join(BIN, "openapi.py"), spec], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual([(r["method"], r["uri"], r["name"]) for r in out], [("GET", "orders/{id}", "read_order")])

    def test_a_route_table_written_in_yaml_becomes_json(self):
        # bin/ki checks that the result is a JSON list; the YAML bytes themselves were passed on and refused.
        # A subprocess with python3, as bin/ki runs it (the test interpreter may have no PyYAML).
        if not HAVE_YAML:
            self.skipTest("PyYAML is not installed for python3")
        rows = [{"method": "GET|HEAD", "uri": "api/orders", "action": "App\\OrderController@index"}]
        text = "- method: GET|HEAD\n  uri: api/orders\n  action: App\\OrderController@index\n"
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import openapi; "
                "sys.stdout.buffer.write(openapi.route_table_bytes(sys.stdin.buffer.read(), 'routes.yaml'))")
        p = subprocess.run(["python3", "-c", code, BIN], input=text.encode(), capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), rows)

    def test_yaml_without_pyyaml_says_what_to_do(self):
        import builtins
        real = builtins.__import__

        def no_yaml(name, *a, **kw):
            if name == "yaml":
                raise ImportError("no yaml")
            return real(name, *a, **kw)

        from unittest import mock
        with mock.patch.object(builtins, "__import__", no_yaml), self.assertRaises(openapi.SpecError) as e:
            openapi.route_table_bytes(YAML_SPEC.encode(), "openapi.yml")
        self.assertIn("JSON", str(e.exception))

    def test_contracts_read_the_rows(self):
        rows = contracts.build_contracts({"nodes": [], "links": []}, {"items": openapi.routes(SPEC)})
        self.assertIn(("GET", "api/v1/items/{item_id}", "read_item"),
                      {(c["method"], c["uri"], c["name"]) for c in rows})


class HttpEdges(unittest.TestCase):
    """A frontend call reaches the Python function that the spec names, through link_http.py."""

    def run_link(self, spec: dict, nodes: list[dict]) -> list[dict]:
        with tempfile.TemporaryDirectory() as d:
            web = os.path.join(d, "web", "src")
            os.makedirs(web)
            with open(os.path.join(web, "items.js"), "w") as f:
                f.write("export const list = () => api.get('/items')\n"
                        "export const add = (x) => api.post('/items', x)\n")
            graph = {"directed": True, "multigraph": False, "graph": {}, "links": [], "nodes": nodes + [
                {"id": "web::src_items_js", "label": "items.js", "repo": "web", "source_file": "src/items.js"}]}
            gpath, rpath = os.path.join(d, "graph.json"), os.path.join(d, "routes.api.json")
            with open(gpath, "w") as f:
                json.dump(graph, f)
            with open(rpath, "w") as f:
                json.dump(openapi.routes(spec), f)
            p = subprocess.run(["python3", os.path.join(BIN, "link_http.py"), "--from", "web", gpath, rpath, "api", web],
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(gpath) as f:
                return [e for e in json.load(f)["links"] if e.get("relation") == "http_request"]

    @staticmethod
    def fn(name: str, sf: str, line: int = 3) -> dict:
        return {"id": f"api::{sf}::{name}", "label": f"{name}()", "repo": "api", "source_file": sf,
                "source_location": f"L{line}"}

    def test_operation_id_finds_the_function(self):
        edges = self.run_link(SPEC, [self.fn("list_items", "app/items.py"), self.fn("create_item", "app/items.py", 9)])
        got = {(e["http_method"], e["target"]) for e in edges}
        self.assertEqual(got, {("GET", "api::app/items.py::list_items"), ("POST", "api::app/items.py::create_item")})
        for e in edges:
            self.assertEqual(e["source"], "web::src_items_js")
            self.assertEqual(e["confidence"], "INFERRED")

    def test_x_handler_picks_the_file_when_the_name_is_not_unique(self):
        edges = self.run_link(SPEC, [self.fn("create_item", "app/items.py"), self.fn("create_item", "app/admin.py")])
        self.assertEqual([e["target"] for e in edges if e["http_method"] == "POST"], ["api::app/items.py::create_item"])

    def test_an_ambiguous_name_gives_no_edge(self):
        edges = self.run_link(SPEC, [self.fn("list_items", "app/items.py"), self.fn("list_items", "app/old.py")])
        self.assertEqual([e for e in edges if e["http_method"] == "GET"], [])

    def test_a_method_label_counts_too(self):
        node = dict(self.fn("list_items", "app/items.py"), label=".list_items()")
        self.assertEqual(len([e for e in self.run_link(SPEC, [node]) if e["http_method"] == "GET"]), 1)

    def test_a_laravel_closure_is_still_no_target(self):
        """`Closure` in a Laravel table is no function name: only rows from a spec are looked up by name."""
        with tempfile.TemporaryDirectory() as d:
            rows = [{"method": "GET|HEAD", "uri": "items", "action": "Closure"}]
            path = os.path.join(d, "r.json")
            with open(path, "w") as f:
                json.dump(rows, f)
            import link_http
            self.assertEqual(link_http.load_routes(path), {})


class BuildReadsTheSpec(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        d = self.d = self._tmp.name
        self.home, self.fake, self.src = (os.path.join(d, x) for x in ("ki", "fakebin", "src"))
        for p in (self.home, self.fake, self.src):
            os.makedirs(p)
        with open(os.path.join(self.src, "a.py"), "w") as f:
            f.write("x = 1\n")
        _exe(os.path.join(self.fake, "graphify"), SAFE_GRAPHIFY)
        _exe(os.path.join(self.fake, "qmd"), "#!/bin/sh\nexit 0\n")
        self.env = {**os.environ, "KI_HOME": self.home, "FAKE_LOG": os.path.join(d, "calls.log"),
                    "KI_ADDONS": "none", "PATH": self.fake + os.pathsep + os.environ["PATH"]}
        self.env.pop("KI_ROUTES_DIR", None)

    def build(self, routes: str, **extra) -> subprocess.CompletedProcess:
        with open(os.path.join(self.home, "ki.projects.toml"), "w") as f:
            f.write(f'[[project]]\nname = "one"\ncode = ["{self.src}"]\nroutes = "{routes}"\n')
        return subprocess.run(["bash", os.path.join(BIN, "ki"), "graph"], env={**self.env, **extra},
                              capture_output=True, text=True, timeout=120)

    def table(self) -> list:
        with open(os.path.join(self.home, "routes.one.json")) as f:
            return json.load(f)

    def test_a_json_spec_in_routes(self):
        spec = os.path.join(self.d, "openapi.json")
        with open(spec, "w") as f:
            json.dump(SPEC, f)
        p = self.build(spec)
        self.assertEqual(p.returncode, 0, p.stderr[-800:])
        self.assertIn(("GET", "api/v1/items/{item_id}"), {(r["method"], r["uri"]) for r in self.table()})

    @unittest.skipUnless(HAVE_YAML, "PyYAML is not installed for python3")
    def test_a_yaml_spec_in_routes(self):
        spec = os.path.join(self.d, "openapi.yaml")
        with open(spec, "w") as f:
            f.write(YAML_SPEC)
        p = self.build(spec)
        self.assertEqual(p.returncode, 0, p.stderr[-800:])
        self.assertEqual([r["uri"] for r in self.table()], ["orders/{id}"])

    def test_a_spec_in_the_routes_dir(self):
        rdir = os.path.join(self.d, "routes")
        os.makedirs(rdir)
        with open(os.path.join(rdir, "one.json"), "w") as f:
            json.dump(SPEC, f)
        app = os.path.join(self.d, "app")
        os.makedirs(app)
        p = self.build(app, KI_ROUTES_DIR=rdir)
        self.assertEqual(p.returncode, 0, p.stderr[-800:])
        self.assertEqual(len(self.table()), 4)

    def test_a_broken_spec_keeps_the_previous_table_and_says_why(self):
        spec = os.path.join(self.d, "openapi.json")
        with open(spec, "w") as f:
            f.write('{"hello": 1}')
        with open(os.path.join(self.home, "routes.one.json"), "w") as f:
            f.write('[{"uri": "a"}]')
        p = self.build(spec)
        self.assertIn("previous route table", p.stderr)
        self.assertIn("not an OpenAPI", p.stderr)
        self.assertEqual(self.table(), [{"uri": "a"}])


class RefreshWatchesTheSpec(unittest.TestCase):
    def test_a_yaml_spec_named_in_routes_is_a_refresh_input(self):
        import shutil
        with tempfile.TemporaryDirectory() as d:
            pkg_bin = os.path.join(d, "pkg", "bin")
            os.makedirs(pkg_bin)
            for f in ("ki-refresh", "paths.py", "ki_env.py"):
                shutil.copy2(os.path.join(BIN, f), pkg_bin)
            with open(os.path.join(d, "pkg", "VERSION"), "w") as f:
                f.write("1.0.0\n")
            log = os.path.join(d, "ki.log")
            _exe(os.path.join(pkg_bin, "ki"), f'#!/bin/sh\necho "$*" >> "{log}"\n')
            home, code, spec = os.path.join(d, "ki"), os.path.join(d, "code"), os.path.join(d, "openapi.yaml")
            os.makedirs(home)
            os.makedirs(code)
            with open(spec, "w") as f:
                f.write(YAML_SPEC)
            with open(os.path.join(home, "ki.projects.toml"), "w") as f:
                f.write(f'[[project]]\nname = "one"\ncode = ["{code}"]\nroutes = "{spec}"\n')
            env = {**os.environ, "KI_HOME": home}
            env.pop("KI_ROUTES_DIR", None)

            def tick() -> int:
                subprocess.run(["bash", os.path.join(pkg_bin, "ki-refresh")], env=env, capture_output=True,
                               text=True, timeout=60)
                with open(log) as f:
                    return len(f.read().splitlines())

            self.assertEqual(tick(), 1)
            self.assertEqual(tick(), 1)
            with open(spec, "a") as f:
                f.write("  /more:\n    get: {}\n")
            self.assertEqual(tick(), 2)


if __name__ == "__main__":
    unittest.main()
