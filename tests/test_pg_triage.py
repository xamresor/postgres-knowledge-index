#!/usr/bin/env python3
"""The triage add-on answers from Postgres with the text it gives from graph.json: the same fixture graph
(tests/test_triage.py) and contract rows published to the class's schema, compared for a local caller
and for limited ones. Skipped without a database (see _pgtest.py)."""
from __future__ import annotations

import json
import os
import tempfile
from unittest import mock

from _pgtest import PgCase

import access
import contracts
import ki_core
from test_review import ROUTES
from test_triage import GRAPH, PHP_TRACE, SENTRY_EVENT, load

CALLS = [
    ("triage_error", {"text": PHP_TRACE}),
    ("triage_error", {"text": json.dumps(SENTRY_EVENT)}),
    ("triage_ticket", {"text": "Creating an order fails: POST /api/orders returns 500. The OrderService looks fine."}),
]
ALLOWED = [None, {"api"}, {"web"}, {"api", "web"}]


class TriagePg(PgCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = os.path.join(tmp.name, "graphify-out")
        os.makedirs(out)
        graph_file = os.path.join(out, "graph.json")
        with open(graph_file, "w") as f:
            json.dump(GRAPH, f)
        with open(os.path.join(out, "contracts.json"), "w") as f:
            json.dump(ROUTES, f)
        for target, name, value in (
                (access, "GRAPH", graph_file), (access, "FILTERED_DIR", os.path.join(tmp.name, "filtered")),
                (ki_core, "GRAPH", graph_file), (ki_core, "KI", tmp.name),
                (ki_core, "PROJECTS", {"api": [], "web": [], "admin": []}),
                (ki_core, "code_roots", lambda names: {}),
                (contracts, "CONTRACTS", os.path.join(out, "contracts.json")),
                (access, "contracts_open", lambda: True)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        import pg_publish
        pg_publish.publish(self.db, graph=graph_file, out=out, repos={})
        self.plugin = load()

    def test_same_answer_in_both_modes(self):
        for tool, args in CALLS:
            for allowed in ALLOWED:
                with self.subTest(tool=tool, allowed=allowed):
                    with self.file_mode():
                        want = self.plugin.call(tool, dict(args), allowed, ki_core)
                    got = self.plugin.call(tool, dict(args), allowed, ki_core)
                    self.assertEqual(got, want)
        out = self.plugin.call("triage_error", {"text": PHP_TRACE}, None, ki_core)
        self.assertIn("1. api:OrderService.run()", out)
        self.assertIn("POST /orders  -> OrderController@store", out)


if __name__ == "__main__":
    import unittest
    unittest.main()
