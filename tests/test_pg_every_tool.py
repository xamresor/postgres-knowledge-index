#!/usr/bin/env python3
"""Every tool, one caller limited to one project: nothing of another project is in any answer.

The other access tests ask what a caller may see tool by tool, and the parity tests compare the two backends:
a leak that both backends have is equal on both sides. Here each hidden thing carries a word that exists
nowhere else, and the word must be in no answer:

  zorblax     a project without any contract, and the inside of every hidden project (names, files, code, docs):
              hidden whatever the setting `contracts` says
  quuxpoint   a project whose API the caller's frontend calls: its name, its routes, its contract docs show
              under `contracts: all` and stay hidden under `own` (the default)

Two checks keep the test honest: a caller who may see everything does find the words with the same calls, and
a tool without a call in CALLS fails the run, so a new tool cannot be forgotten.

Skipped without a database (see _pgtest.py) or without graphify's interpreter.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import unittest
from unittest import mock

from _kitest import ADDONS, CONTRIB, write
from _pgtest import ROOT
from test_ki_review import ki_review
from test_pg_tools import CONTRACT_MODES, _Tools

import access
import code_guard
import contracts
import graph as graph_io
import ki_core
import pg_docs
import pg_graph
import project_map
import warm

VISIBLE, SERVED, PRIVATE = "web", "quuxpoint", "zorblax"
INSIDE, CONTRACT = "zorblax", "quuxpoint"        # the words; compared without case
PROJECTS = {VISIBLE: [], SERVED: [], PRIVATE: []}
FOLDER = {VISIBLE: "src", SERVED: "app", PRIVATE: "src"}          # the code folder of each project

CODE = {
    "web/src/PaymentPage.vue": "axios.get('v2/payments')\nconst total = payment.total_cents;\n",
    "web/src/payment.ts": "export function paymentStore() {\n  const payment = 1\n  return payment\n}\n",
    "quuxpoint/app/QuuxpointPaymentController.php": "<?php // payment, zorblax inside\n",
    "quuxpoint/app/ZorblaxPaymentService.php": "<?php // payment zorblax\n",
    "quuxpoint/app/QuuxpointPayments.vue": "axios.get('v2/payments')\nconst total = payment.total_cents;\n",
    "zorblax/src/ZorblaxPaymentVault.ts": "const zorblax = payment.total_cents;\n",
    "zorblax/src/charge.ts": "export function charge() {\n  const zorblax = paymentStore()\n  return zorblax\n}\n",
}
DOCS = {
    "web/payment.md": "# Payment page\n\nThe payment page shows the payment of an order.\n",
    "quuxpoint/zorblax-payment.md": "# Zorblax payment\n\nHow the payment is kept: zorblax.\n",
    "quuxpoint/contracts/quuxpoint-bank.md": "---\nfrom: quuxpoint\nto: bank\nprotocol: https\n"
                                             "summary: payment to the bank\n---\nThe payment of quuxpoint.\n",
    "zorblax/zorblax-payment.md": "# Zorblax vault\n\nThe payment vault: zorblax.\n",
}
ROUTES = {"quuxpoint": [
    {"method": "GET", "uri": "v2/payments", "name": "quuxpoint.payments", "middleware": ["quuxpoint-guard"],
     "action": "App\\QuuxpointPaymentController@index", "path": "routes/quuxpoint.php:3"},
    {"method": "POST", "uri": "v2/quuxpoint/payments", "name": "quuxpoint.pay", "middleware": [],
     "action": "App\\QuuxpointPaymentController@store", "path": "routes/quuxpoint.php:4"}]}


#: One community over every project: the build names it after the paths of all its members, hidden ones too.
COMMUNITY = "web · payment + ZorblaxVault"
HELPERS = [f"web::help{i}" for i in range(6)]      # the caller's project holds most of the shared domain


def _node(nid: str, label: str, repo: str, typ: str, src: str) -> dict:
    return {"id": nid, "label": label, "repo": repo, "type": typ, "file_type": "code", "source_file": src,
            "source_location": "L1", "community": 1, "community_name": COMMUNITY}


def _edge(source: str, target: str, relation: str = "calls", **extra) -> dict:
    return {"source": source, "target": target, "relation": relation, "confidence": "EXTRACTED", "weight": 1.0,
            "source_file": "f.x", "source_location": "L1", **extra}


GRAPH = {
    "directed": True, "multigraph": False, "graph": {}, "hyperedges": [],
    "nodes": [
        _node("web::page", "PaymentPage", "web", "file", "src/PaymentPage.vue"),
        _node("web::store", "paymentStore()", "web", "function", "src/payment.ts"),
        _node("quuxpoint::ctl", "QuuxpointPaymentController", "quuxpoint", "controller",
              "app/QuuxpointPaymentController.php"),
        _node("quuxpoint::svc", "ZorblaxPaymentService", "quuxpoint", "service", "app/ZorblaxPaymentService.php"),
        _node("zorblax::vault", "ZorblaxPaymentVault", "zorblax", "class", "src/ZorblaxPaymentVault.ts"),
        _node("quuxpoint::page", "QuuxpointPayments", "quuxpoint", "file", "app/QuuxpointPayments.vue"),
        _node("zorblax::charge", "charge()", "zorblax", "function", "src/charge.ts"),      # calls into the visible project
        *(_node(h, f"paymentHelper{i}()", "web", "function", "src/help.ts") for i, h in enumerate(HELPERS)),
        _node("db::payments", "payments", "db", "db_table", ""),
        _node("domain::Payment", "Payment", "domain", "domain", ""),
    ],
    "links": [
        _edge("web::page", "web::store", "imports"),
        _edge("web::page", "quuxpoint::ctl", "http_request", http_method="GET", http_uri="v2/payments",
              source_file="src/PaymentPage.vue"),
        _edge("quuxpoint::page", "quuxpoint::ctl", "http_request", http_method="GET", http_uri="v2/payments",
              source_file="app/QuuxpointPayments.vue"),
        _edge("quuxpoint::ctl", "quuxpoint::svc"),
        _edge("quuxpoint::svc", "db::payments", "sql"),
        _edge("zorblax::vault", "web::store", "calls", source_file="src/ZorblaxPaymentVault.ts"),
        # as the add-on `scip` writes it: an edge that a compiler index gave
        _edge("zorblax::charge", "web::store", "calls", source_file="src/charge.ts", _origin=graph_io.SCIP_ORIGIN),
        _edge("zorblax::vault", "db::payments", "sql"),
        _edge("web::store", "db::payments", "sql"),
        _edge(HELPERS[0], "quuxpoint::svc"),
        *(_edge(n, "domain::Payment", "in_domain") for n in
          ("web::page", "web::store", "quuxpoint::ctl", "quuxpoint::svc", "quuxpoint::page",
           "zorblax::vault", "zorblax::charge", *HELPERS)),
    ],
}

DIFF = ("diff --git a/src/payment.ts b/src/payment.ts\n--- a/src/payment.ts\n+++ b/src/payment.ts\n"
        "@@ -1,1 +1,2 @@\n export const paymentStore = 1;\n+x\n")
ROUTE_DIFF = ("--- a/routes/api.php\n+++ b/routes/api.php\n@@ -1,2 +1,1 @@\n"
              "-Route::get('v2/payments', [PaymentController::class, 'index']);\n"
              "+++ b/app/Http/Resources/PaymentResource.php\n@@ -1,2 +1,1 @@\n"
              "-            'total_cents' => $this->total_cents,\n")

#: tool -> its calls. A question that names a hidden thing may be repeated in the refusal (`echo_free`); every
#: other word in an answer comes from the index.
CALLS: dict[str, list[dict]] = {
    "search": [{"q": "payment", "domain": "docs"}, {"q": "payment", "domain": "docs", "project": "all"},
               {"q": "vault bank", "domain": "docs", "refuse": False},
               {"q": "payment vault", "domain": "docs", "refuse": False, "explain": True}],
    "grep": [{"pattern": "payment", "ignore_case": True}, {"pattern": "payment", "mode": "files"},
             {"pattern": "payment", "mode": "count", "where": "docs"}],
    "code_grep": [{"pattern": "payment"}, {"pattern": "payment", "project": "all"}],
    "docs_grep": [{"pattern": "payment"}, {"pattern": "payment", "lines": True},
                  {"pattern": "payment", "docs": ["payment", "zorblax-payment"]}],
    "docs_get": [{"path": "payment.md"}, {"path": "qmd://ki-web/ki-map/payment.md"},
                 {"path": "qmd://ki-zorblax/zorblax-payment.md"},
                 {"path": "qmd://ki-quuxpoint/zorblax-payment.md"},
                 {"path": "qmd://ki_contracts-quuxpoint/contracts/quuxpoint-bank.md"}],
    "code_read": [{"path": "src/payment.ts"}, {"path": "src/charge.ts"}, {"path": "zorblax:src/charge.ts"},
                  {"path": "zorblax:src/ZorblaxPaymentVault.ts"}],
    "file_info": [{"path": "src/payment.ts"}, {"path": "src/charge.ts"}, {"path": "zorblax:src/charge.ts"},
                  {"route": "payments"}],
    "graph_explain": [{"symbol": "paymentStore"}, {"symbol": "payments"}, {"symbol": "PaymentPage"},
                      {"symbol": "Payment"}, {"symbol": "Payment", "project": "all"}],
    "graph_affected": [{"symbol": "paymentStore"}, {"symbol": "payments"}],
    "graph_path": [{"from": "PaymentPage", "to": "payments"}],
    "graph_routes": [{"from": "PaymentPage", "to": "payments"}],
    "repo_map": [{}, {"project": "all"}, {"unused": True}],
    "review_context": [{"files": ["src/payment.ts"]}, {"diff": DIFF}],
    "contracts_search": [{"query": "payments"}, {"query": "payment"}, {"query": "v2/payments"}],
    "connections": [{}, {"service": "web"}, {"service": "bank"}],
    "problems": [{}, {"project": "web"}],
    "version": [{}],
    "batch": [{"calls": [{"tool": "graph_explain", "args": {"symbol": "payments"}},
                         {"tool": "grep", "args": {"pattern": "payment"}}]}],
    "run_code": [{"code": "return ki('graph_explain', {symbol: 'payments'}) + ki('grep', {pattern: 'payment'})"}],
    "co_change": [{"file": "payment.ts"}, {"file": "PaymentPage.vue"}],
    "co_change_gaps": [{"files": ["src/payment.ts"]}],
    "api_breaking": [{"diff": ROUTE_DIFF}],
    "inbox_list": [{}],
    "inbox_put": [{"name": "note.md", "text": "a payment"}],
    "triage_error": [{"text": "Error: x\n    at paymentStore (src/payment.ts:1:1)\n"},
                     {"text": "Error: x\n    at charge (src/charge.ts:2:1)\n"}],
    "triage_ticket": [{"text": "The payment page shows a wrong payment, see /v2/payments"}],
}
#: The code half of `search`, in a test of its own: the connections and the functions with their source.
CODE_SEARCH = [{"q": "payment", "domain": "code"}, {"q": "payment store", "domain": "code", "functions": 5},
               {"q": "payment", "domain": "both", "project": "all"}]
#: Tools whose limited callers are tested where their data is made (a card or a topic needs a model stand-in).
ELSEWHERE = {"docs_filter": "test_pg_docs_cards", "docs_scan": "test_pg_docs_scan"}
#: Tools that name no project's things to anybody: nothing to find for a caller who sees everything.
SILENT = {"version"}
PLUGINS = ("co-change", "api-breaking", "triage", "docs-cards", "inbox")
NEEDS_NODE = {"run_code"}
#: Tools that need no document index: they answer from files too.
IN_FILES = {"graph_explain", "graph_affected", "graph_path", "graph_routes", "repo_map", "review_context", "code_grep",
            "code_read", "file_info", "contracts_search", "connections", "problems", "co_change", "co_change_gaps",
            "api_breaking", "triage_error", "triage_ticket"}
#: The file backend asks qmd, a program with an index of its own, for these two (test_access_plugin.py, test_ki_core.py).
NEEDS_QMD = {"search", "docs_get"}


def load_plugin(name: str):
    import sys
    folder = os.path.join(CONTRIB if name in ("inbox", "users") else ADDONS, name)
    if folder not in sys.path:
        sys.path.append(folder)
    spec = importlib.util.spec_from_file_location("ki_plugin_every_" + name.replace("-", "_"),
                                                  os.path.join(folder, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def folder(data: str, project: str) -> str:
    return os.path.join(data, "repos", project, FOLDER[project])


def echo_free(answer: str, args: dict) -> str:
    """The answer without the strings of the question, in small letters."""
    asked = [t for v in args.values() for t in (v if isinstance(v, list) else [v]) if isinstance(t, str)]
    out = answer.lower()
    for text in sorted(asked, key=len, reverse=True):
        out = out.replace(text.lower(), "")
    return out


class EveryTool(_Tools):
    graph = GRAPH
    projects = PROJECTS

    def more_files(self, data: str) -> None:
        shutil.rmtree(os.path.join(data, "repos"))
        for rel, text in CODE.items():
            write(os.path.join(data, "repos", rel), text)
        write(os.path.join(data, "cache", "sources.json"), json.dumps(
            {"data": data, "projects": {p: [[FOLDER[p], folder(data, p)]] for p in PROJECTS}}))
        docs = {p: os.path.join(data, "docs", p) for p in PROJECTS}
        for rel, text in DOCS.items():
            write(os.path.join(data, "docs", rel), text)
        rows = contracts.build_contracts(GRAPH, ROUTES)
        conns = contracts.build_connections(docs, rows)
        calls = {VISIBLE: (SERVED, [folder(data, VISIBLE)])}
        out = os.path.join(data, "graphify-out")
        for name, value in (("contracts", rows), ("connections", conns),
                            ("problems", contracts.build_problems(docs, calls, ROUTES, conns))):
            write(os.path.join(out, f"{name}.json"), json.dumps(value))
        pairs = [["web:src/payment.ts", "web:src/PaymentPage.vue", 5, 0.9],
                 ["web:src/payment.ts", "zorblax:src/ZorblaxPaymentVault.ts", 5, 0.9],
                 ["quuxpoint:app/ZorblaxPaymentService.php", "web:src/PaymentPage.vue", 5, 0.9]]
        write(os.path.join(out, "cochange.json"), json.dumps(
            {"built": "2026-01-01 00:00", "since": "18.months", "pairs": pairs,
             "changes": {f: 5 for p in pairs for f in p[:2]}}))

    def setUp(self):
        super().setUp()
        data = self._tmp.name
        blocks = [{"name": p, "docs": os.path.join(data, "docs", p), "code": [folder(data, p)]} for p in PROJECTS]
        for p in (mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: blocks),
                  mock.patch.object(ki_core, "DOC_PROJECTS", set(PROJECTS)),
                  mock.patch.object(ki_core, "COLLECTION", "ki"),
                  mock.patch.dict(os.environ, {"KI_EMBED_URL": "", "KI_COLLECTION": "ki",
                                                "KI_INBOX_PROJECT": PRIVATE,
                                                "KI_ADDONS": "code-grep,code-mode,tool-multicall,docs-text"})):
            p.start()
            self.addCleanup(p.stop)

        contracts.stage_contracts(os.path.join(data, "contract-stage"),
                                  {p: os.path.join(data, "docs", p) for p in PROJECTS})
        self.build_map()
        self.plugins = {}
        for name in PLUGINS:
            plugin = load_plugin(name)
            self.plugins.update({t["name"]: plugin for t in plugin.TOOLS})

    def sync_docs(self) -> None:
        data = self._tmp.name
        pg_docs.sync_stage(self.db, os.path.join(data, "docs"), os.path.join(data, "contract-stage"), None,
                           log=lambda *_: None)

    def build_map(self) -> None:
        """What `ki docs` does after the staging: the map of the code, then the doc index."""
        data = self._tmp.name
        with contextlib.redirect_stdout(None):
            project_map.main(["project_map.py", os.path.join(data, "map"), os.path.join(data, "docs")])
        self.sync_docs()

    def ask(self, tool: str, args: dict, allowed) -> str:
        try:
            if tool in self.plugins:
                return self.plugins[tool].call(tool, dict(args), allowed, ki_core)
            return ki_core.call_tool(tool, dict(args), allowed)
        except ki_core.ToolError as e:
            return f"ToolError: {e}"       # a refusal is an answer too

    def calls(self):
        for tool, many in CALLS.items():
            if tool in NEEDS_NODE and not (shutil.which("node") and os.path.isdir(
                    os.path.join(ROOT, "sandbox", "node_modules"))):
                continue
            yield tool, many

    def contracts_mode(self, mode: str):
        return mock.patch.dict(os.environ, {"KI_CONTRACTS": mode})

    def test_no_tool_is_forgotten(self):
        self.assertEqual({t["name"] for t in ki_core.TOOLS} | set(self.plugins), set(CALLS) | set(ELSEWHERE))

    def finds_the_words(self, without=frozenset()) -> None:
        with self.contracts_mode("all"):
            for tool, many in self.calls():
                if tool in SILENT | without:
                    continue
                with self.subTest(tool=tool):
                    text = "\n".join(echo_free(self.ask(tool, a, None), a) for a in many)
                    self.assertTrue(INSIDE in text or CONTRACT in text, text[:1500])

    def test_a_caller_of_every_project_finds_the_words(self):
        """The same calls do reach the hidden things: without this the next test would pass on empty answers."""
        self.finds_the_words()

    def test_the_file_backend_finds_the_words_and_hides_them(self):
        """Both checks without the database: the answers come from graph.json, the contract files and the disk."""
        with self.file_mode():
            self.finds_the_words(without=NEEDS_QMD)
            for mode in CONTRACT_MODES:
                with self.contracts_mode(mode):
                    for tool, many in self.calls():
                        for args in many if tool not in NEEDS_QMD else []:
                            self.limited(tool, args, mode)

    def limited(self, tool: str, args: dict, mode: str) -> None:
        with self.subTest(tool=tool, args=args, contracts=mode):
            out = self.ask(tool, args, {VISIBLE})
            words = (INSIDE, CONTRACT) if mode == "own" else (INSIDE,)
            self.assertEqual([w for w in words if w in echo_free(out, args)], [], out[:2500])

    def test_the_code_search_shows_no_hidden_neighbour_and_no_hidden_source(self):
        """The best matches are cut to the caller's projects; so must be what they are connected to, and the
        functions whose source is printed because they use a match."""
        for mode in CONTRACT_MODES:
            with self.contracts_mode(mode):
                for args in CODE_SEARCH:
                    self.limited("search", args, mode)

    def test_a_limited_caller_finds_none_of_them(self):
        for mode in CONTRACT_MODES:
            with self.contracts_mode(mode):
                self.build_map()
                self.assertEqual(access.contracts_open(), mode == "all")
                for tool, many in self.calls():
                    for args in many:
                        self.limited(tool, args, mode)


    def test_the_map_of_a_shared_domain_is_a_page_of_each_project(self):
        page = "qmd://ki-web/ki-map/payment.md"
        out = self.ask("docs_get", {"path": page}, {VISIBLE})
        self.assertIn("paymentHelper0()", out)
        self.assertNotIn("http", out)
        with self.contracts_mode("all"):
            self.build_map()
            out = self.ask("docs_get", {"path": page}, {VISIBLE})
            self.assertIn("QuuxpointPaymentController", out)      # the endpoint its page calls, and nothing behind it
            self.assertNotIn(INSIDE, out.lower())

    def test_a_rebuild_takes_the_old_map_pages_out_of_the_index(self):
        """Up to 0.23.2 a page held the symbols of every project of its domain: the next build must replace it."""
        docs = os.path.join(self._tmp.name, "docs")
        write(os.path.join(docs, "web", "ki-map", "payment.md"), "# Payment\n\nZorblaxPaymentVault\n")
        write(os.path.join(docs, "web", "ki-map", "vault.md"), "# Vault\n\nZorblaxPaymentVault\n")
        self.sync_docs()
        calls = [("docs_get", {"path": "qmd://ki-web/ki-map/vault.md"}), ("grep", {"pattern": "VaULT", "ignore_case": True}),
                 ("search", {"q": "zorblaxpaymentvault", "domain": "docs", "refuse": False})]
        for tool, args in calls:
            self.assertIn("ZorblaxPaymentVault", self.ask(tool, args, {VISIBLE}))
        self.build_map()
        for tool, args in calls:
            with self.subTest(tool=tool):
                self.assertNotIn("ZorblaxPaymentVault", self.ask(tool, args, {VISIBLE}))

    def test_a_community_with_hidden_members_has_no_name(self):
        for symbol in ("paymentStore", "payments", "Payment"):       # a function, a table, a domain anchor
            for backend in (contextlib.nullcontext, self.file_mode):
                with self.subTest(symbol=symbol, backend=backend.__name__), backend():
                    self.assertIn(COMMUNITY, self.ask("graph_explain", {"symbol": symbol}, None))
                    out = self.ask("graph_explain", {"symbol": symbol}, {VISIBLE})
                    self.assertIn("community 1", out)
                    self.assertNotIn("Zorblax", out)

    def test_a_score_trace_does_not_move_with_hidden_documents(self):
        args = {"q": "payment order", "domain": "docs", "explain": True, "refuse": False}
        before, all_before = self.ask("search", args, {VISIBLE}), self.ask("search", args, None)
        self.assertIn("Explain: vec=", before)
        self.assertIn("Explain: fts=[0.", all_before)
        for i in range(6):
            write(os.path.join(self._tmp.name, "docs", PRIVATE, f"n{i}.md"), "# order\n\norder\n")
        self.sync_docs()
        self.assertEqual(self.ask("search", args, {VISIBLE}), before)

    def test_a_user_without_source_access_gets_no_line_of_code_and_no_server_path(self):
        code = {line.strip() for text in CODE.values() for line in text.splitlines() if len(line.strip()) > 14}
        for backend in ("postgres", "files"):
            for tool, many in self.calls():
                if backend == "files" and tool not in IN_FILES:
                    continue
                for args in many + (CODE_SEARCH if tool == "search" else []):
                    for allowed in (None, {VISIBLE}):
                        with self.subTest(tool=tool, args=args, allowed=allowed, backend=backend), \
                                self.file_mode() if backend == "files" else contextlib.nullcontext(), \
                                code_guard.caller("bob", source=False):
                            out = self.ask(tool, args, allowed)
                            # the one line under each match of a code search is the documented exception
                            text = re.sub(r"(?m)^    \| .*$", "", out) if tool == "search" else out
                            asked = json.dumps(args)
                            self.assertEqual([c for c in code if c in text and c not in asked], [], out[:1500])
                            self.assertNotIn(self._tmp.name, out)

    def test_a_cursor_ends_with_the_source_access(self):
        write(os.path.join(folder(self._tmp.name, VISIBLE), "big.ts"),
              "".join(f"const line{i} = payment + {i};\n" for i in range(60)))
        args = {"path": "src/big.ts", "page_length": 1000}
        with code_guard.caller("bob"):
            first = ki_core.call_tool("code_read", args, {VISIBLE}, "bob")
            cursor = {"cursor": re.search(r'cursor: "(c_[^"]+)"', first).group(1)}
            self.assertIn("payment + ", ki_core.call_tool("code_read", cursor, {VISIBLE}, "bob"))
        with code_guard.caller("bob", source=False), \
                mock.patch.object(ki_core, "tool_on", lambda name: True), self.assertRaises(ki_core.ToolError) as e:
            ki_core.call_tool("code_read", cursor, {VISIBLE}, "bob")
        self.assertIn("expired", str(e.exception))

    def test_the_data_dictionary_of_a_hidden_project_is_not_read(self):
        """The add-on has no tool: it adds to `search`, `graph_explain` and `problems`."""
        plugin = load_plugin("datadict")
        for project in (VISIBLE, PRIVATE):
            write(os.path.join(self._tmp.name, "datadict", f"{project}.toml"),
                  f'[[table]]\nname = "payments"\nterm = "payment of {project}"\nnotes = "the ledger of {project}"\n')
        explained = self.ask("graph_explain", {"symbol": "payments"}, {VISIBLE})
        with mock.patch.dict(os.environ, {"KI_DATADICT_DIR": os.path.join(self._tmp.name, "datadict")}):
            for allowed, seen in ((None, True), ({VISIBLE}, False)):
                with self.subTest(allowed=allowed):
                    text = (plugin.answer("search_code", {"q": "payment"}, allowed, "", ki_core)
                            + plugin.answer("graph_explain", {"symbol": "payments"}, allowed, explained, ki_core)
                            + json.dumps(plugin.problems(allowed, ki_core)))
                    self.assertIn("ledger of web", text)
                    self.assertEqual("zorblax" in text.lower(), seen, text)

    def test_an_edge_of_a_compiler_index_is_hidden_like_any_other(self):
        """The add-on `scip` has no tool: it adds edges to the graph. The list of every connection of a node, which
        `graph_explain` prints for a busy one, marks them `scip`."""
        self.assertIn("charge() [calls] scip", pg_graph.neighbors(self.db, "web::store"))
        shown = pg_graph.neighbors(self.db, "web::store", {VISIBLE})
        self.assertIn("PaymentPage [imports]", shown)
        self.assertNotIn("scip", shown)

    def test_the_fast_engine_walks_the_graph_of_the_caller(self):
        """The add-on `fast-routes` answers `graph_routes` with an engine of its own: the paths of the core's."""
        python = warm.graphify_python()
        if subprocess.run([python, "-c", "import rustworkx"], capture_output=True).returncode:
            self.skipTest("no rustworkx in graphify's environment")
        args = CALLS["graph_routes"][0]
        calls = [(allowed, mode) for allowed in (None, {VISIBLE}) for mode in CONTRACT_MODES]

        def answers():
            out = []
            for allowed, mode in calls:
                with self.contracts_mode(mode):
                    out.append(self.ask("graph_routes", args, allowed))
            return out
        core = answers()
        # an engine that says so on the way: a switch that did nothing would give the same answers too
        used = os.path.join(self._tmp.name, "used")
        engine = os.path.join(self._tmp.name, "engine.py")
        write(engine, f"exec(open({os.path.join(ADDONS, 'fast-routes', 'rx_routes.py')!r}).read())\n_real = cheapest\n"
                      f"def cheapest(*a):\n    open({used!r}, 'a').write('x')\n    return _real(*a)\n")
        with mock.patch.object(warm, "_route_engine", lambda: engine):
            fast = answers()
        self.assertTrue(os.path.exists(used))
        self.assertEqual(fast, core)
        self.assertIn(INSIDE, fast[0].lower())
        for (allowed, mode), out in zip(calls, fast, strict=True):
            if allowed:
                with self.subTest(contracts=mode):
                    self.assertNotIn(INSIDE, echo_free(out, args))

    def test_the_review_comment_is_the_answer_of_its_token(self):
        """The add-on `review` is a client: it asks the server with a token and posts what comes back."""
        for allowed, seen in ((None, True), ({VISIBLE}, False)):
            def server(req, timeout=0, allowed=allowed):
                asked = json.loads(req.data)["params"]
                text = ki_core.call_tool(asked["name"], asked["arguments"], allowed)
                return io.BytesIO(json.dumps({"result": {"content": [{"type": "text", "text": text}]}}).encode())
            with self.subTest(allowed=allowed), mock.patch("urllib.request.urlopen", server):
                comment = ki_review.as_comment(ki_review.ask_remote("https://ki.example/mcp", "token", {"diff": DIFF}))
                self.assertIn("paymentStore", comment)
                self.assertEqual(INSIDE in comment.lower(), seen, comment)

    def test_a_person_s_own_page_and_grant_name_no_other_project(self):
        """The add-on `users` has no tool: its grant decides what the tools show, its page `/me` is for everybody."""
        users = load_plugin("users")
        with self.file_mode(), mock.patch.object(users, "STORE", users.Store(os.path.join(self._tmp.name, "users.json"))):
            store = users.STORE
            key = store.add("ann", [VISIBLE])
            store.add("zorblax-admin", "*", admin=True)
            status, grant = users.permissions(key, sorted(PROJECTS), ki_core)
            self.assertEqual((status, grant["projects"]), (200, [VISIBLE]))
            page = users.page({"method": "GET", "path": "/me", "form": {}, "base": "", "csrf": "c", "user": "ann",
                               "admin": False, "now": 0.0}, ki_core)
        for text in (json.dumps(grant), str(page)):
            self.assertNotIn(INSIDE, text.lower())
            self.assertNotIn(CONTRACT, text.lower())

    def test_the_pages_over_every_call_are_for_admins(self):
        """The audit log names projects and questions of everybody: no tool, one tab, and the tab is for admins."""
        for name in ("audit", "metrics"):
            plugin = load_plugin(name)
            self.assertEqual(plugin.TOOLS, [])
            self.assertEqual({who for _label, _path, who, *_ in getattr(plugin, "TABS", [])} - {"admin"}, set())
        self.assertEqual(load_plugin("audit").TABS[0][2], "admin")

    def test_the_metrics_page_names_no_project_to_a_stranger(self):
        """The page holds counts per project, for the operator: from elsewhere it needs KI_METRICS_TOKEN."""
        plugin = load_plugin("metrics")
        status, _headers, body = plugin.http({"method": "GET", "ip": "192.0.2.7", "headers": {}}, ki_core)
        self.assertEqual(status, 401)
        self.assertNotIn(INSIDE, str(body))


if __name__ == "__main__":
    unittest.main()
