#!/usr/bin/env python3
"""One short trust tag per edge in every answer: scip, ext, inf, der (bin/graph.py `trust_tag`).

The stored graph keeps `confidence` and `_origin` as they are; only the answer text changes. Lines that
KI prints itself (bin/routes.py `neighbors`, bin/pg_graph.py `neighbors`) know the edge and can say
`scip`. Lines that graphify prints carry only the confidence word: bin/ki_core.py `graphify_tags`
rewrites it to ext / inf / der.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import graph
import ki_core
import warm

try:
    import networkx  # noqa: F401
    HAVE_NX = True
except ImportError:
    HAVE_NX = False


class TrustTag(unittest.TestCase):
    def test_the_four_tags(self):
        self.assertEqual(graph.trust_tag({"confidence": "EXTRACTED"}), "ext")
        self.assertEqual(graph.trust_tag({"confidence": "INFERRED"}), "inf")
        self.assertEqual(graph.trust_tag({"confidence": "DERIVED"}), "der")
        self.assertEqual(graph.trust_tag({"confidence": "EXTRACTED", "_origin": "ki-scip"}), "scip")
        self.assertEqual(graph.trust_tag({"confidence": "EXTRACTED", "_confirmed_by": "ki-scip"}), "scip")

    def test_scip_needs_extracted(self):
        # a reference to another version of a package: from SCIP, but only a guess
        self.assertEqual(graph.trust_tag({"confidence": "INFERRED", "_origin": "ki-scip"}), "inf")

    def test_other_values_in_lower_case(self):
        self.assertEqual(graph.trust_tag({"confidence": "AMBIGUOUS"}), "ambiguous")
        self.assertEqual(graph.trust_tag({"confidence": "OCR"}), "ocr")
        self.assertEqual(graph.trust_tag({}), "")
        self.assertEqual(graph.trust_tag({"confidence": "EXTRACTED", "_origin": "ast"}), "ext")

    def test_the_word_alone(self):
        self.assertEqual(graph.confidence_tag("EXTRACTED"), "ext")
        self.assertEqual(graph.confidence_tag("INFERRED"), "inf")
        self.assertEqual(graph.confidence_tag("DERIVED"), "der")
        self.assertEqual(graph.confidence_tag("Odd"), "odd")


class GraphifyText(unittest.TestCase):
    """graphify's own lines, rewritten on edge lines only."""

    def test_explain_lines(self):
        text = ("Node: A\n  ID:        api::a\n  Source:    a.php L1\n\nConnections (4):\n"
                "  --> B [calls] [EXTRACTED] app/A.php:L3\n"
                "  <-- page.vue [http_request] [INFERRED] src/page.vue:L9\n"
                "  --> Billing [in_domain] [DERIVED]\n"
                "  --> T [fk] [AMBIGUOUS] db/t.sql:L1")
        self.assertEqual(ki_core.graphify_tags(text), (
            "Node: A\n  ID:        api::a\n  Source:    a.php L1\n\nConnections (4):\n"
            "  --> B [calls] ext app/A.php:L3\n"
            "  <-- page.vue [http_request] inf src/page.vue:L9\n"
            "  --> Billing [in_domain] der\n"
            "  --> T [fk] ambiguous db/t.sql:L1"))

    def test_explain_line_without_confidence(self):
        self.assertEqual(ki_core.graphify_tags("  --> B [calls] [] a.php:L1"), "  --> B [calls] a.php:L1")

    def test_query_lines(self):
        text = ("NODE A [src=a.php loc=L1 community=x]\n"
                "EDGE .index() --calls [EXTRACTED context=call]--> Order at=app/A.php:L20\n"
                "EDGE Product --inherits [EXTRACTED]--> Model at=app/P.php:L8\n"
                "EDGE page.vue --http_request [INFERRED]--> .index()")
        self.assertEqual(ki_core.graphify_tags(text), (
            "NODE A [src=a.php loc=L1 community=x]\n"
            "EDGE .index() --calls ext context=call--> Order at=app/A.php:L20\n"
            "EDGE Product --inherits ext--> Model at=app/P.php:L8\n"
            "EDGE page.vue --http_request inf--> .index()"))

    def test_path_line(self):
        text = ("Shortest path (3 hops):\n"
                "  page.vue --http_request [INFERRED]--> .index() <--method [EXTRACTED]-- C "
                "--calls/references [EXTRACTED/INFERRED]--> D")
        self.assertEqual(ki_core.graphify_tags(text), (
            "Shortest path (3 hops):\n"
            "  page.vue --http_request inf--> .index() <--method ext-- C --calls/references ext/inf--> D"))

    def test_paths_labels_and_other_text_stay(self):
        text = ("Node: Weird [EXTRACTED]\n  Source:    dir/[INFERRED]/a.php L1\n"
                "  --> X [calls] [EXTRACTED] dir/[INFERRED] x/a.php:L2\n"
                "NODE N [src=[EXTRACTED].php loc=L1 community=c]\n"
                "Trust: edges marked [EXTRACTED] in a sentence")
        self.assertEqual(ki_core.graphify_tags(text), (
            "Node: Weird [EXTRACTED]\n  Source:    dir/[INFERRED]/a.php L1\n"
            "  --> X [calls] ext dir/[INFERRED] x/a.php:L2\n"
            "NODE N [src=[EXTRACTED].php loc=L1 community=c]\n"
            "Trust: edges marked [EXTRACTED] in a sentence"))

    def test_lines_already_tagged_stay(self):
        text = "All connections (2):\n  --> B [calls] scip a.php:L1\n  <-- C [references] ext"
        self.assertEqual(ki_core.graphify_tags(text), text)


def fixture(hub_size: int = 22) -> dict:
    """Small: one node of each trust. Hub: more than graphify's 20 connections, one of them from SCIP."""
    def n(i, typ="class"):
        return {"id": f"api::{i}", "label": i, "repo": "api", "type": typ, "source_file": f"{i}.php",
                "source_location": "L1", "community": 1, "community_name": "api · x"}

    def e(s, t, rel="calls", conf="EXTRACTED", **kw):
        return {"source": f"api::{s}", "target": f"api::{t}", "relation": rel, "confidence": conf,
                "weight": 1.0, "source_file": f"{s}.php", "source_location": "L2", **kw}
    nodes = [n("Small"), n("ByScip"), n("Confirmed"), n("ByName"), n("Plain"), n("Hub"), n("Domainish", "domain")]
    links = [e("Small", "ByScip", _origin="ki-scip"),
             e("Small", "Confirmed", _confirmed_by="ki-scip"),
             e("Small", "ByName", "http_request", "INFERRED"),
             e("Small", "Plain", "references"),
             e("Small", "Domainish", "in_domain", "DERIVED"),
             e("Hub", "ByScip", "references", _origin="ki-scip")]
    for i in range(hub_size):
        nodes.append(n(f"Leaf{i}"))
        links.append(e(f"Leaf{i}", "Hub"))
    return {"directed": True, "multigraph": False, "graph": {}, "nodes": nodes, "links": links,
            "hyperedges": []}


@unittest.skipUnless(HAVE_NX, "networkx is not installed")
class NeighborsText(unittest.TestCase):
    """bin/routes.py `neighbors`: KI's own list of every connection."""

    def test_tags_from_the_edge(self):
        import routes
        out = routes.neighbors(fixture(), "api::Small")
        self.assertIn("  --> ByScip [calls] scip Small.php:L2", out)
        self.assertIn("  --> Confirmed [calls] scip Small.php:L2", out)
        self.assertIn("  --> ByName [http_request] inf Small.php:L2", out)
        self.assertIn("  --> Plain [references] ext Small.php:L2", out)
        self.assertIn("  --> Domainish [in_domain] der Small.php:L2", out)
        self.assertNotIn("[EXTRACTED]", out)
        self.assertNotIn("[INFERRED]", out)

    def test_an_edge_without_confidence_has_no_tag(self):
        import routes
        g = fixture()
        del g["links"][3]["confidence"]
        self.assertIn("  --> Plain [references] Small.php:L2", routes.neighbors(g, "api::Small"))


@unittest.skipUnless(warm.graphify_python(), "graphify is not installed")
class ToolAnswers(unittest.TestCase):
    """The answers of the tools in file mode, through the real graphify."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        path = os.path.join(self._tmp.name, "graph.json")
        with open(path, "w") as f:
            json.dump(fixture(), f)
        import access
        for target, name, value in ((ki_core, "GRAPH", path), (access, "GRAPH", path),
                                    (access, "FILTERED_DIR", os.path.join(self._tmp.name, "filtered")),
                                    (ki_core, "KI", self._tmp.name), (ki_core, "PROJECTS", {"api": []}),
                                    (ki_core, "HOME_PROJECTS", []), (ki_core, "DOC_PROJECTS", set()),
                                    (warm, "ENABLED", False)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_explain_printed_by_graphify(self):
        out = ki_core.call_tool("graph_explain", {"symbol": "Small"}, None)
        self.assertIn("Connections (5):", out)
        # graphify knows only the confidence word: a SCIP edge shows as ext here
        self.assertIn("  --> ByScip [calls] ext Small.php:L2", out)
        self.assertIn("  --> ByName [http_request] inf Small.php:L2", out)
        self.assertIn("  --> Domainish [in_domain] der Small.php:L2", out)
        self.assertNotIn("[EXTRACTED]", out)

    def test_explain_with_every_connection_printed_by_ki(self):
        out = ki_core.call_tool("graph_explain", {"symbol": "Hub"}, None)
        self.assertIn("All connections (23):", out)
        self.assertIn("  --> ByScip [references] scip Hub.php:L2", out)
        self.assertIn("  <-- Leaf0 [calls] ext Leaf0.php:L2", out)
        self.assertNotIn("[EXTRACTED]", out)

    def test_code_search(self):
        out = ki_core.call_tool("search", {"q": "Small", "domain": "code"}, None)
        self.assertIn("EDGE Small --http_request inf--> ByName", out)
        self.assertNotIn("[EXTRACTED", out)
        self.assertNotIn("[INFERRED", out)


class Words(unittest.TestCase):
    """What the agent is told about the tags."""

    def test_instructions_carry_the_legend(self):
        text = ki_core.instructions(["api"])
        self.assertIn("scip checked by a compiler index, ext from the syntax, inf matched by name and can be "
                      "wrong, der derived by KI", text)
        self.assertNotIn("EXTRACTED", text)
        self.assertNotIn("INFERRED", text)

    def test_no_tool_description_names_the_old_words(self):
        for tool in ki_core.tools():
            with self.subTest(tool=tool["name"]):
                self.assertNotIn("EXTRACTED", tool["description"])
                self.assertNotIn("INFERRED", tool["description"])

    @unittest.skipUnless(HAVE_NX, "networkx is not installed")
    def test_graph_routes_note(self):
        import routes
        self.assertNotIn("INFERRED", routes.find(fixture(), "Small", "ByName"))

    def test_review_note(self):
        import review
        out = review.analyze(fixture(), {"Small.php": {1}}, [], "api")
        self.assertIn("inf edges", out)
        self.assertNotIn("INFERRED", out)


if __name__ == "__main__":
    unittest.main()
