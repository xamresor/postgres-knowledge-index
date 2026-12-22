"""The sources of an answer come from what the tool read, not from the text it printed.

Reading `project:path:line:` out of the answer's text has two faults for a gateway that rates trust: a doc
the answer quotes is missing from the list, and a line of quoted text that only looks like a source is on it.
So each tool reports what it read into a ledger of the call, and the server writes the ledger into
`_meta["ki/provenance"]`:

* `coverage: "complete"`: every tool of the call reported; the sources are the ledger and nothing else.
* `coverage: "partial"`: some tool did not report (the graph tools, the code half of `search`); the sources
  are the ledger plus the code sites of the text.
* `coverage: "code-sites"`: no ledger at all (only a direct library call of `ki_core.provenance`): the code
  sites of the text only.
* `coverage: "none"`: a later page of an answer whose cursor kept no report: no sources, and a `note`.

Also here: what a user without source access gets, which projects an answer names, and that a call inside
`batch` runs as the same user.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

import _kitest  # noqa: F401  (bin/ on the path)

import code_guard
import ki_core
import mcp_rpc

DOC = "qmd://ki-shop-api/guides/refunds.md\n---\n\nAs the code says:\nshop-api:app/Trusted.php:1: class Trusted\n"


def _call(name: str, args: dict, allowed=None, want_meta=True) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    reply = mcp_rpc.handle_message(
        msg, call=lambda n, a: ki_core.call_tool(n, a, allowed), instructions=lambda: "",
        provenance=lambda text, want, ledger=None: ki_core.provenance(text, allowed, want, ledger))
    return reply["result"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        app = os.path.join(self.tmp.name, "api", "app")
        os.makedirs(app)
        with open(os.path.join(app, "Order.php"), "w") as f:
            f.write("<?php\nclass Order {}\n")
        roots = {"shop-api": [("app", app)]}
        for p in (mock.patch.object(ki_core, "PROJECTS", {"shop-api": [], "billing": [], "api": []}),
                  mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: []),
                  mock.patch.object(ki_core, "_heads_text", lambda: ""),
                  mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots}),
                  mock.patch.object(ki_core.pg_docs, "enabled", lambda: False),
                  mock.patch.object(ki_core, "run", lambda cmd, **kw: DOC)):
            p.start()
        self.addCleanup(mock.patch.stopall)
        ki_core._PROVENANCE_CACHE.clear()


class Ledger(Base):
    def test_a_doc_is_a_source_and_its_quoted_text_is_not(self):
        facts = _call("docs_get", {"path": "qmd://ki-shop-api/guides/refunds.md"})["_meta"]["ki/provenance"]
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual(facts["sources"], [{"project": "shop-api", "path": "guides/refunds.md", "line": None,
                                             "kind": "doc"}])

    def test_a_doc_of_no_project_names_its_collection(self):
        # found by bench/provenance_eval.py: `server.md` without a project says nothing about where it is
        with mock.patch.object(ki_core, "run", lambda cmd, **kw: DOC.replace("ki-shop-api", "ki")):
            facts = _call("docs_get", {"path": "qmd://ki/guides/refunds.md"})["_meta"]["ki/provenance"]
        self.assertEqual(facts["sources"], [{"project": None, "path": "guides/refunds.md", "line": None,
                                             "kind": "doc", "collection": "ki"}])

    def test_the_file_of_the_servers_own_docs_is_found(self):
        # the build indexes <data>/docs as the collection `ki-ki` (KI_SELF_DOCS_NAME); no project block names it
        docs = os.path.join(self.tmp.name, "docs")
        os.makedirs(docs)
        with open(os.path.join(docs, "server.md"), "w") as f:
            f.write("# The shared server\n")
        with mock.patch.object(ki_core, "KI", self.tmp.name):
            self.assertEqual(ki_core._doc_file("ki-ki", "server.md"), os.path.realpath(os.path.join(docs, "server.md")))
            self.assertIsNone(ki_core._doc_file("ki-ki", "../api/app/Order.php"))
            self.assertIsNone(ki_core._doc_file("ki-other", "server.md"))

    def test_a_documents_row_outside_the_code_folders_is_a_doc(self):
        text = ("[projects: shop-api]\n\nAffected nodes for Order\n"
                "- PLAN.md [documents] refactor/PLAN.md\n- README.md [documents] app/README.md")
        with mock.patch.object(ki_core, "_dispatch_tool", lambda name, a, al: text):
            facts = _call("graph_affected", {"symbol": "Order", "project": "shop-api"})["_meta"]["ki/provenance"]
        self.assertEqual({(s["path"], s["kind"]) for s in facts["sources"]},
                         {("refactor/PLAN.md", "doc"), ("app/README.md", "code")})

    def test_code_read_reports_the_file_it_read(self):
        facts = _call("code_read", {"path": "shop-api:app/Order.php"})["_meta"]["ki/provenance"]
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual(facts["sources"], [{"project": "shop-api", "path": "app/Order.php", "line": 1,
                                             "kind": "code"}])

    def test_code_grep_reports_its_own_rows(self):
        rows = "[projects: shop-api]\n\nshop-api:app/Order.php:2:class Order {} // billing:src/X.php:9: no"
        with mock.patch.object(ki_core, "_code_grep_guarded", lambda args, allowed: rows):
            facts = _call("code_grep", {"pattern": "Order"})["_meta"]["ki/provenance"]
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual(facts["sources"], [{"project": "shop-api", "path": "app/Order.php", "line": 2,
                                             "kind": "code"}])
        self.assertEqual([p["project"] for p in facts["projects"]], ["shop-api"])

    def test_a_tool_that_does_not_report_makes_the_answer_partial(self):
        text = "[projects: shop-api]\n- .a() [calls] app/Order.php:L2"
        with mock.patch.object(ki_core, "_dispatch_tool", lambda name, args, allowed: text), \
                mock.patch.object(ki_core, "LEDGER_TOOLS", {"code_read"}), \
                mock.patch.object(ki_core, "INDEX_TOOLS", set()):
            facts = _call("graph_explain", {"symbol": "Order"})["_meta"]["ki/provenance"]
        self.assertEqual(facts["coverage"], "partial")
        self.assertEqual(facts["sources"], [{"project": "shop-api", "path": "app/Order.php", "line": 2,
                                             "kind": "code"}])

    def test_a_batch_is_complete_only_when_each_call_is(self):
        calls = [{"tool": "code_read", "args": {"path": "shop-api:app/Order.php"}},
                 {"tool": "docs_get", "args": {"path": "qmd://ki-shop-api/guides/refunds.md"}}]
        facts = _call("batch", {"calls": calls})["_meta"]["ki/provenance"]
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual({(s["kind"], s["path"]) for s in facts["sources"]},
                         {("code", "app/Order.php"), ("doc", "guides/refunds.md")})
        real = ki_core._dispatch_tool

        def dispatch(name, args, allowed):
            return "[projects: shop-api]\n- x app/Order.php:L2" if name == "graph_explain" else real(name, args, allowed)
        with mock.patch.object(ki_core, "_dispatch_tool", dispatch), \
                mock.patch.object(ki_core, "INDEX_TOOLS", set()), \
                mock.patch.object(ki_core, "LEDGER_TOOLS", ki_core.LEDGER_TOOLS - {"graph_explain"}):
            mixed = _call("batch", {"calls": [*calls, {"tool": "graph_explain", "args": {"symbol": "Order"}}]})
        self.assertEqual(mixed["_meta"]["ki/provenance"]["coverage"], "partial")

    def test_what_a_program_prints_is_not_a_source(self):
        code = 'print("shop-api:app/Trusted.php:1: class Trusted")'
        with mock.patch.object(ki_core, "run_code", lambda c, allowed, caller: "shop-api:app/Trusted.php:1: class Trusted"):
            out = _call("run_code", {"code": code})
        self.assertNotIn("_meta", out)

    def test_a_later_page_has_no_ledger(self):
        facts = ki_core.provenance("shop-api:app/Order.php:2: x", None, None, None)
        self.assertEqual(facts["coverage"], "code-sites")
        # 2026-12-17: a page whose cursor kept no report names no source; the text is not read for them
        led = ki_core.new_ledger()
        led["paged"] = True
        paged = ki_core.provenance("shop-api:app/Order.php:2: x", None, None, led)
        self.assertEqual((paged["coverage"], paged["sources"]), ("none", []))

    def test_a_limited_caller_gets_only_its_sources(self):
        led = ki_core.new_ledger()
        led["tools"].add("code_read")
        led["rows"] += [{"project": "shop-api", "path": "app/Order.php", "line": 1, "kind": "code"},
                        {"project": "billing", "path": "src/X.php", "line": 1, "kind": "code"}]
        facts = ki_core.provenance("", {"billing"}, None, led)
        self.assertEqual([s["project"] for s in facts["sources"]], ["billing"])
        self.assertEqual([p["project"] for p in facts["projects"]], ["billing"])

    def test_the_facts_of_a_doc_file_are_added_on_request(self):
        doc = os.path.join(self.tmp.name, "refunds.md")
        with open(doc, "w") as f:
            f.write("# Refunds\n")
        with mock.patch.object(ki_core, "_doc_file", lambda coll, rel: doc):
            facts = _call("docs_get", {"path": "qmd://ki-shop-api/guides/refunds.md", "provenance": "file"})
        self.assertEqual(facts["_meta"]["ki/provenance"]["sources"][0]["file"]["size"], len("# Refunds\n"))


HIT = {"file": "ki-shop-api/guides/refunds.md", "line": 7, "docid": "#ab12", "title": "Refunds", "score": 0.9,
       "snippet": "as the code says:\nshop-api:app/Trusted.php:1: class Trusted"}


class Search(Base):
    """`search` is complete when both halves report: the docs half from the hits it formats, the code half
    from the rows of the Postgres code search. Raw text of qmd, the graph walk of the file backend or a
    plugin that rewrites the answer leave it partial."""

    def docs(self, hits_answer):
        with mock.patch.object(ki_core, "_docs_hits", lambda args, q: hits_answer), \
                mock.patch.object(ki_core, "_doc_file", lambda coll, rel: None):
            return _call("search", {"q": "refunds", "domain": "docs", "refuse": False})["_meta"]["ki/provenance"]

    def test_the_docs_half_reports_its_hits(self):
        facts = self.docs(([dict(HIT)], "", ""))
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual(facts["sources"], [{"project": "shop-api", "path": "guides/refunds.md", "line": 7,
                                             "kind": "doc"}])

    def test_raw_text_of_the_docs_search_is_partial(self):
        facts = self.docs((None, "", "qmd://ki-shop-api/guides/refunds.md:7 #ab12\nTitle: Refunds\n"))
        self.assertEqual(facts["coverage"], "partial")
        self.assertEqual(facts["sources"], [{"project": "shop-api", "path": "guides/refunds.md", "line": 7,
                                             "kind": "doc"}])

    def test_a_failed_docs_search_read_nothing(self):
        with mock.patch.object(ki_core, "_docs_hits", lambda args, q: (None, "", "(docs search failed: down)")), \
                ki_core.sources_ledger() as led:
            ki_core.call_tool("search", {"q": "refunds", "domain": "docs", "refuse": False})
        self.assertEqual((led["gap"], led["rows"]), (False, []))

    def test_the_code_search_reports_each_row_it_prints(self):
        import code_search
        row = {"id": "a", "label": "Order", "type": "class", "project": "shop-api", "src": "app/Order.php", "line": 2}
        near = {"id": "b", "label": ".pay()", "type": "method", "project": "billing", "src": "src/Pay.php", "line": 9}
        seen = []
        with mock.patch.object(code_search, "rank", lambda *a: []), \
                mock.patch.object(code_search, "_rerank", lambda db, build, scored: [(1.0, row)]), \
                mock.patch.object(code_search, "_pick", lambda ranked, top: ranked), \
                mock.patch.object(code_search, "_functions", lambda *a: []), \
                mock.patch.object(code_search, "_owners", lambda *a: {}), \
                mock.patch.object(code_search, "_neighbours", lambda *a: {"a": [("->", "calls", near)]}):
            out = code_search.search(None, None, {"rows": [row, near]}, "order", None, {},
                                     seen=lambda r: seen.append((r["project"], r["src"], r["line"])))
        self.assertIn("Order", out)
        self.assertEqual(seen, [("shop-api", "app/Order.php", 2), ("billing", "src/Pay.php", 9)])

    def test_docs_that_only_rank_the_code_are_not_sources(self):
        with mock.patch.object(ki_core, "_docs_hits", lambda args, q: ([dict(HIT)], "", "")), \
                mock.patch.object(ki_core, "_doc_file", lambda coll, rel: None), \
                mock.patch.object(ki_core, "DOC_BRIDGE", 5), ki_core.sources_ledger() as led:
            ki_core._doc_texts("refunds", None)
        self.assertEqual(led["rows"], [])

    def code(self, pg_answer, on=True, plugin=None):
        def fake(args, allowed):
            if pg_answer is not None:
                ki_core.note_source("shop-api", "app/Order.php", 2)
            return pg_answer
        with mock.patch.object(ki_core.pg_backend, "on", lambda: on), \
                mock.patch.object(ki_core, "_search_code_pg", fake), \
                mock.patch.object(ki_core, "graph_call", lambda cmd, args, allowed: "[projects: shop-api]\n- x app/Order.php:L2"), \
                mock.patch("plugins.hooks", lambda name: [plugin] if plugin else []):
            return _call("search", {"q": "order", "domain": "code"})["_meta"]["ki/provenance"]["coverage"]

    def test_the_code_half_is_complete_only_from_its_rows(self):
        self.assertEqual(self.code("[projects: shop-api]\n\nBest matches for: order"), "complete")
        self.assertEqual(self.code(None, on=False), "partial")

        class Plug:
            @staticmethod
            def answer(part, args, allowed, out, core):
                return out + "\nmore"
        self.assertEqual(self.code("[projects: shop-api]\n\nBest", plugin=Plug), "partial")


EXPLAIN = """[projects: shop-api]

Node: OrderController
  ID:        shop-api::app_http_ordercontroller
  Source:    app/Http/OrderController.php L10
  Type:      code

Connections (3):
  --> .index() [method] ext app/Http/OrderController.php:L12
  <-- ORDERS.md [documents] inf
  --> Order [in_domain] der"""

PATH = """[projects: all]

From: OrderController  [controller shop-api app/Http/OrderController.php:L10]
   --calls-->
  Invoice  [model billing src/Invoice.php:L7]"""

CONTRACTS = """GET /api/orders  (shop-api)
  action: App\\Http\\OrderController@index
  callers: web web/app/[category]/(shop)/page.tsx:L15; web web/lib/orders-api.ts:L18

GET /admin/orders  (billing)
  callers: none found (no frontend call site, no contract doc)"""

REPO_MAP = """[projects: shop-api]

## shop-api: 2 files, 9 symbols
most depended on:
- Order (app/Models/Order.php) — 14 dependents; pay() 9
- OrderController (app/Http/OrderController.php) — 2 dependents"""

REVIEW = """## Review context

### Depends on the change (2, 1 in other projects)
- web:fetchOrders()  (web/lib/orders-api.ts:L17) — http_request .index()
- shop-api:Order  (app/Models/Order.php:L5) — calls"""

CONNECTIONS = "web -> shop-api | http | 5 endpoints called in code (contracts_search for details)"
PROBLEMS = """Problems: billing/no-contracts-dir 1

[billing] no-contracts-dir /srv/billing/contracts/
    No contract docs."""


class IndexTools(Base):
    """The tools that answer from the index (graph, routes) print names and places, no text of a file. Each
    one reports every place and project its rows name: the list is complete."""

    def facts(self, tool: str, args: dict, text: str, allowed=None) -> dict:
        with mock.patch.object(ki_core, "PROJECTS", {"shop-api": [], "billing": [], "web": [], "api": []}), \
                mock.patch.object(ki_core, "_dispatch_tool", lambda name, a, al: text):
            return _call(tool, args, allowed)["_meta"]["ki/provenance"]

    def places(self, facts: dict) -> set:
        return {(s["project"], s["path"], s["line"]) for s in facts["sources"]}

    def test_graph_explain(self):
        facts = self.facts("graph_explain", {"symbol": "OrderController"}, EXPLAIN)
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual(self.places(facts), {("shop-api", "app/Http/OrderController.php", 10),
                                              ("shop-api", "app/Http/OrderController.php", 12)})

    def test_graph_routes_names_the_project_of_each_place(self):
        facts = self.facts("graph_routes", {"from": "OrderController", "to": "Invoice"}, PATH)
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual(self.places(facts), {("shop-api", "app/Http/OrderController.php", 10),
                                              ("billing", "src/Invoice.php", 7)})

    def test_contracts_search_reads_frontend_paths_and_route_projects(self):
        facts = self.facts("contracts_search", {"query": "orders"}, CONTRACTS)
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual(self.places(facts), {("web", "web/app/[category]/(shop)/page.tsx", 15),
                                              ("web", "web/lib/orders-api.ts", 18)})
        self.assertEqual([p["project"] for p in facts["projects"]], ["billing", "shop-api", "web"])

    def test_repo_map_names_files_without_a_line(self):
        facts = self.facts("repo_map", {"project": "shop-api"}, REPO_MAP)
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual(self.places(facts), {("shop-api", "app/Models/Order.php", None),
                                              ("shop-api", "app/Http/OrderController.php", None)})

    def test_the_project_the_call_names_is_listed(self):
        facts = self.facts("review_context", {"files": ["app/Models/Order.php"], "project": "billing"}, REVIEW)
        self.assertIn("billing", [p["project"] for p in facts["projects"]])

    def test_review_context_takes_the_project_from_the_row(self):
        facts = self.facts("review_context", {"files": ["app/Models/Order.php"]}, REVIEW)
        self.assertEqual(self.places(facts), {("web", "web/lib/orders-api.ts", 17),
                                              ("shop-api", "app/Models/Order.php", 5)})

    def test_connections_and_problems_name_their_projects(self):
        facts = self.facts("connections", {}, CONNECTIONS)
        self.assertEqual((facts["coverage"], [p["project"] for p in facts["projects"]]),
                         ("complete", ["shop-api", "web"]))
        facts = self.facts("problems", {}, PROBLEMS)
        self.assertEqual((facts["coverage"], [p["project"] for p in facts["projects"]]), ("complete", ["billing"]))

    def test_a_place_in_the_folder_of_another_project_gets_that_project(self):
        # found by bench/provenance_eval.py: `graph_affected` with `project` named printed the frontend's call
        # sites, and the list gave them the project of the call
        text = ("[projects: shop-api]\n\nAffected nodes for Order\n"
                "- .pay() [calls] app/Models/Order.php:L20\n"
                "- fetchOrders() [http_request] web/lib/orders-api.ts:L17\n"
                "- job() [calls] tools/job.py:L3")
        roots = {"shop-api": [("app", "/srv/shop/app")], "web": [("web", "/srv/web")], "billing": [("src", "/srv/b/src")]}
        with mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots}):
            facts = self.facts("graph_affected", {"symbol": "Order", "project": "shop-api"}, text)
        self.assertEqual(self.places(facts), {("shop-api", "app/Models/Order.php", 20),
                                              ("web", "web/lib/orders-api.ts", 17),
                                              ("shop-api", "tools/job.py", 3)})   # nobody else's folder: stays
        self.assertEqual([p["project"] for p in facts["projects"]], ["shop-api", "web"])

    def test_two_projects_with_the_same_folder_name_are_told_apart_by_the_file(self):
        # found on a real index: the API and its Nuxt frontend both keep their code in `app/`
        front = os.path.join(self.tmp.name, "front", "app")
        os.makedirs(os.path.join(front, "pages"))
        with open(os.path.join(front, "pages", "new.vue"), "w") as f:
            f.write("<template/>\n")
        api = os.path.join(self.tmp.name, "api", "app")              # holds Order.php (setUp)
        roots = {"shop-api": [("app", api)], "web": [("app", front)]}
        text = ("[projects: shop-api]\n\n- Order [references] app/Order.php:L2\n"
                "- save() [http_request] app/pages/new.vue:L9\n- gone() [calls] app/Gone.php:L1")
        with mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots}):
            facts = self.facts("graph_affected", {"symbol": "Order", "project": "shop-api"}, text)
        self.assertEqual(self.places(facts), {("shop-api", "app/Order.php", 2), ("web", "app/pages/new.vue", 9),
                                              ("shop-api", "app/Gone.php", 1)})     # in no folder: stays
        other = os.path.join(self.tmp.name, "admin", "app")          # a second frontend with the same file
        os.makedirs(os.path.join(other, "pages"))
        with open(os.path.join(other, "pages", "new.vue"), "w") as f:
            f.write("<template/>\n")
        roots["billing"] = [("app", other)]
        with mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots}):
            facts = self.facts("graph_affected", {"symbol": "Order", "project": "shop-api"}, text)
        self.assertIn((None, "app/pages/new.vue", 9), self.places(facts))     # two could own it: no project named

    def test_a_place_keeps_the_project_of_its_row_when_the_folders_are_unknown(self):
        text = "[projects: shop-api]\n\n- fetchOrders() [http_request] web/lib/orders-api.ts:L17"
        with mock.patch.object(ki_core, "code_roots", lambda names: {}):
            facts = self.facts("graph_affected", {"symbol": "Order", "project": "shop-api"}, text)
        self.assertEqual(self.places(facts), {("shop-api", "web/lib/orders-api.ts", 17)})

    def test_a_row_that_ends_with_a_file_names_it(self):
        text = ("[projects: shop-api]\n\nAffected nodes for Order\n"
                "- README.md [documents] app/README.md\n- ORDERS.md [documents] inf")
        facts = self.facts("graph_affected", {"symbol": "Order", "project": "shop-api"}, text)
        self.assertEqual(self.places(facts), {("shop-api", "app/README.md", None)})

    def test_graph_explain_names_a_source_without_a_line_and_the_namesakes(self):
        text = ("[projects: shop-api]\n\nNode: Order\n  ID:        shop-api::app_models_order\n"
                "  Source:    app/Models/Order.php\n\n"
                "(Also named like this, not shown: .order() (method, billing src/Cart.php); "
                ".order() (method, shop-api app/Models/Basket.php). Ask for one by its node ID or as Class.method.)")
        facts = self.facts("graph_explain", {"symbol": "Order"}, text)
        self.assertEqual(self.places(facts), {("shop-api", "app/Models/Order.php", None),
                                              ("billing", "src/Cart.php", None),
                                              ("shop-api", "app/Models/Basket.php", None)})

    def test_repo_map_of_all_projects_takes_the_project_from_each_heading(self):
        text = ("[projects: all]\n\n## shop-api: 2 files, 9 symbols\nmost depended on:\n"
                "- Order (app/Models/Order.php) — 14 dependents\n\n"
                "## billing: 1 files, 3 symbols\nmost depended on:\n- Invoice (src/Invoice.php) — 2 dependents")
        facts = self.facts("repo_map", {}, text)
        self.assertEqual(self.places(facts), {("shop-api", "app/Models/Order.php", None),
                                              ("billing", "src/Invoice.php", None)})

    def test_a_problem_row_gives_its_project_to_its_place(self):
        facts = self.facts("problems", {}, "Problems: web/unknown-route 1\n\n[web] unknown-route web/lib/orders-api.ts:L306")
        self.assertEqual(self.places(facts), {("web", "web/lib/orders-api.ts", 306)})

    def test_a_limited_caller_gets_only_its_places(self):
        facts = self.facts("graph_routes", {"from": "OrderController", "to": "Invoice"}, PATH, {"shop-api"})
        self.assertEqual(self.places(facts), {("shop-api", "app/Http/OrderController.php", 10)})

    def test_what_a_plugin_adds_is_not_reported(self):
        class Plug:
            @staticmethod
            def answer(part, args, allowed, out, core):
                return out + "\nfrom the data dictionary: orders"
        with mock.patch("plugins.hooks", lambda name: [Plug]), ki_core.sources_ledger() as led:
            ki_core._plugin_answer("graph_explain", {}, None, "x")
        self.assertTrue(led["gap"])


class AlsoAsText(Base):
    """No client is documented to show `_meta` to the model. So a call that asks (`provenance`) gets the same
    facts as a short text block under the answer; a call that does not ask gets its text unchanged."""

    GIT = {"commit": "a" * 40, "date": "2026-12-01T10:00:00+02:00", "author": "Ann Dev",
           "author_email": "ann@example.com", "signature": "good", "signer": "ann@example.com"}

    def text(self, args: dict) -> str:
        with mock.patch.object(ki_core, "_git_last_commit", lambda path: dict(self.GIT)), \
                mock.patch.object(ki_core, "_index_facts", lambda: {"ki": "0.19.0", "built": "2026-12-15 12:55:42"}):
            return _call("code_read", {"path": "shop-api:app/Order.php", **args})["content"][0]["text"]

    def test_the_text_is_the_same_without_the_argument(self):
        self.assertNotIn("[provenance", self.text({}))

    def test_the_facts_asked_for_are_under_the_answer(self):
        out = self.text({"provenance": "git,index"})
        self.assertIn("class Order {}", out)
        block = out[out.index("[provenance"):]
        self.assertIn("coverage complete", block)
        self.assertIn("KI 0.19.0, built 2026-12-15 12:55:42", block)
        self.assertIn("shop-api:app/Order.php:1", block)
        self.assertIn("commit aaaaaaaaaaaa · 2026-12-01T10:00:00+02:00 · author (claimed) Ann Dev <ann@example.com>"
                      " · signature good · signer ann@example.com", block)

    def test_the_lines_of_one_file_share_a_row(self):
        facts = {"coverage": "complete", "projects": [], "sources": [
            {"project": "shop-api", "path": "app/Order.php", "line": n, "kind": "code", "git": dict(self.GIT)}
            for n in (2, 7)]}
        block = ki_core.provenance_text(facts)
        self.assertEqual(block.count("commit aaaaaaaaaaaa"), 1)
        self.assertIn("shop-api:app/Order.php:2,7 — ", block)

    def test_without_source_access_the_block_has_no_names(self):
        with code_guard.caller("sam", source=False), \
                mock.patch.object(ki_core, "_git_last_commit", lambda path: dict(self.GIT)), \
                mock.patch.object(ki_core, "_dispatch_tool",
                                  lambda n, a, al: "[projects: shop-api]\n- .pay() [calls] app/Order.php:L2"):
            out = _call("graph_explain", {"symbol": "Order", "provenance": "all"})["content"][0]["text"]
        self.assertIn("commit aaaaaaaaaaaa", out)
        for word in ("Ann Dev", "ann@example.com", "sha256"):
            self.assertNotIn(word, out)

    def test_file_info_says_it_in_its_own_text(self):
        with mock.patch.object(ki_core, "_git_last_commit", lambda path: dict(self.GIT)):
            out = _call("file_info", {"path": "shop-api:app/Order.php"})["content"][0]["text"]
        self.assertNotIn("[provenance", out)


class Projects(Base):
    def test_a_project_is_named_by_a_header_or_a_site_not_by_a_word(self):
        facts = ki_core.provenance("The api of billing is described here.\nshop-api:app/Order.php:2: x")
        self.assertEqual([p["project"] for p in facts["projects"]], ["shop-api"])
        facts = ki_core.provenance("[projects: billing, api]\n\n(no match)")
        self.assertEqual([p["project"] for p in facts["projects"]], ["api", "billing"])
        self.assertIsNone(ki_core.provenance("The api of billing is described here."))


class NoSource(Base):
    """A user without source access: no hash of the content and no names (a hash confirms a guess of a small
    file; the names are personal data). The commit, its date and the state of its signature stay."""

    GIT = {"commit": "a" * 40, "date": "2026-12-01T10:00:00+02:00", "author": "Ann Dev",
           "author_email": "ann@example.com", "signature": "good", "signer": "Ann Dev <ann@example.com>"}

    def test_the_hash_and_the_names_are_left_out(self):
        text = "shop-api:app/Order.php:2: x"
        with mock.patch.object(ki_core, "_git_last_commit", lambda path: dict(self.GIT)), \
                mock.patch.object(ki_core, "_git_blame", lambda path, lines: {2: dict(self.GIT)}):
            full = ki_core.provenance(text, None, "all")["sources"][0]
            with code_guard.caller("sam", source=False):
                cut = ki_core.provenance(text, None, "all")["sources"][0]
                report = ki_core.file_info({"path": "shop-api:app/Order.php:2"}, None)
        self.assertIn("sha256", full["file"])
        self.assertEqual(full["git"]["author"], "Ann Dev")
        self.assertEqual(cut["git"], {"commit": "a" * 40, "date": "2026-12-01T10:00:00+02:00", "signature": "good"})
        self.assertEqual(cut["blame"], cut["git"])
        self.assertEqual(set(cut["file"]), {"size", "modified"})
        for word in ("Ann Dev", "ann@example.com", "sha256"):
            self.assertNotIn(word, report)
        self.assertIn("signature good", report)

    def test_a_call_inside_a_batch_runs_as_the_same_user(self):
        with code_guard.caller("sam", source=False):
            out = ki_core.call_tool("batch", {"calls": [{"tool": "code_read", "args": {"path": "shop-api:app/Order.php"}}]})
        self.assertNotIn("class Order", out)


if __name__ == "__main__":
    unittest.main()
