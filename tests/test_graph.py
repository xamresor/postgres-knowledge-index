"""Tests for bin/graph.py — the artefact contract: atomic writes, id format, shape validation.

The point of this module is that a crash must never leave a truncated `graph.json`, because the
pipeline has no recovery step: eight scripts rewrite the same file in place. So the atomicity and the
"refuse to write nonsense" guards are the behaviours under test, not conveniences.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest

from _kitest import BIN  # noqa: F401
import graph  # noqa: E402  (path set up by _kitest)


GRAPH = {"nodes": [{"id": "api::a.php::A", "label": "A"}], "links": []}


class NodeIdTest(unittest.TestCase):
    def test_build(self):
        self.assertEqual(graph.node_id("api", "app/Models/User.php", "User"),
                         "api::app/Models/User.php::User")
        self.assertEqual(graph.node_id("api", "docs/a.md"), "api::docs/a.md")

    def test_repo_file_splits_a_staged_path(self):
        self.assertEqual(graph.repo_file("/ki/repos/web/src/a.js", "/ki/repos"), ("web", "src/a.js"))

    def test_repo_of_is_the_cheap_question(self):
        self.assertEqual(graph.repo_of("web::src/api.ts::call()"), "web")


class VocabularyTest(unittest.TestCase):
    def test_relations_and_confidence_are_constants(self):
        """Typos become AttributeError instead of a silently wrong edge."""
        self.assertEqual(graph.Relation.HTTP_REQUEST, "http_request")
        self.assertEqual(graph.Confidence.INFERRED, "INFERRED")
        with self.assertRaises(AttributeError):
            _ = graph.Relation.HTTP_REQEUST  # noqa: B018  (deliberate typo)


class IoTest(unittest.TestCase):
    def test_save_load_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "graph.json")
            graph.save(GRAPH, path)
            self.assertEqual(graph.load(path), GRAPH)

    def test_save_leaves_no_temp_debris(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "graph.json")
            graph.save(GRAPH, path)
            self.assertEqual(os.listdir(d), ["graph.json"])

    def test_a_failed_serialization_leaves_the_previous_file_intact(self):
        """The reason this module exists: a crash mid-write must not truncate the artefact."""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "graph.json")
            graph.save(GRAPH, path)
            unserializable = {"nodes": [{"id": "x", "label": object()}], "links": []}
            with self.assertRaises(TypeError):
                graph.save(unserializable, path)
            self.assertEqual(graph.load(path), GRAPH, "old content must survive a failed write")
            self.assertEqual(os.listdir(d), ["graph.json"], "and no partial temp file may remain")

    def test_load_rejects_a_non_graph(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "graph.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"nodes": []}, fh)          # links missing -> truncated/foreign file
            with self.assertRaises(ValueError):
                graph.load(path)

    def test_save_refuses_a_non_graph(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "graph.json")
            with self.assertRaises(ValueError):
                graph.save({"nodes": []}, path)
            self.assertFalse(os.path.exists(path), "nothing may be written when the shape is wrong")

    def test_write_json_handles_plain_objects(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "labels.json")
            graph.write_json({"0": "api · billing"}, path, indent=0)
            self.assertEqual(graph.read_json(path), {"0": "api · billing"})


if __name__ == "__main__":
    unittest.main()


class TagRepo(unittest.TestCase):
    def test_a_one_project_graph_gets_the_merged_shape(self):
        # the linkers look nodes up by (repo, source_file); a one-project KI had no repo tags
        g = {"nodes": [{"id": "a_b", "label": "B", "source_file": "a/b.php"}],
             "links": [{"source": "a_b", "target": "a_b", "relation": "calls"}]}
        out = graph.tag_repo(g, "shop")
        self.assertEqual(out["nodes"][0]["id"], "shop::a_b")
        self.assertEqual(out["nodes"][0]["repo"], "shop")
        self.assertEqual((out["links"][0]["source"], out["links"][0]["target"]), ("shop::a_b", "shop::a_b"))


class Merge(unittest.TestCase):
    """bin/graph.py merge replaces `graphify merge-graphs`, which loads each graph as an undirected
    networkx Graph and writes every edge in whatever order networkx keeps it: on a real build 1358 of
    2519 AST `calls` edges came out callee -> caller, and graph_affected listed the callees."""

    def _write(self, d, name, g):
        p = os.path.join(d, name, "graphify-out", "graph.json")
        os.makedirs(os.path.dirname(p))
        graph.write_json(g, p)
        return p

    def test_the_caller_stays_the_source(self):
        # issue() calls hasSecret(), but hasSecret() comes first in the file and in the node list
        api = {"directed": False, "multigraph": False, "graph": {},
               "nodes": [{"id": "s_hassecret", "label": ".hasSecret()"}, {"id": "s_issue", "label": ".issue()"}],
               "links": [{"source": "s_issue", "target": "s_hassecret", "relation": "calls"}]}
        web = {"nodes": [{"id": "w_a", "label": "a()"}, {"id": "w_b", "label": "b()"}],
               "links": [{"source": "w_b", "target": "w_a", "relation": "calls"}]}
        with tempfile.TemporaryDirectory() as d:
            out = graph.merge([self._write(d, "api", api), self._write(d, "web", web)])
        pairs = {(e["source"], e["target"]) for e in out["links"]}
        self.assertEqual(pairs, {("api::s_issue", "api::s_hassecret"), ("web::w_b", "web::w_a")})

    def test_shape_matches_merge_graphs(self):
        g = {"nodes": [{"id": "x", "label": "X", "repo": "old"}], "links": [], "hyperedges": [],
             "built_at_commit": "abc"}
        with tempfile.TemporaryDirectory() as d:
            out = graph.merge([self._write(d, "api", g), self._write(d, "web", g)])
        self.assertEqual(set(out), {"directed", "multigraph", "graph", "nodes", "links"})
        self.assertFalse(out["directed"])
        self.assertEqual([(n["id"], n["repo"], n["local_id"]) for n in out["nodes"]],
                         [("api::x", "api", "x"), ("web::x", "web", "x")])

    def test_one_edge_per_pair_like_an_undirected_graph(self):
        # graphify's graphs are simple and undirected: a pair keeps one edge, the first one written
        g = {"nodes": [{"id": "a"}, {"id": "b"}],
             "links": [{"source": "a", "target": "b", "relation": "calls"},
                       {"source": "b", "target": "a", "relation": "references"}]}
        with tempfile.TemporaryDirectory() as d:
            out = graph.merge([self._write(d, "api", g), self._write(d, "web", {"nodes": [], "links": []})])
        self.assertEqual([(e["source"], e["target"], e["relation"]) for e in out["links"]],
                         [("api::a", "api::b", "calls")])
