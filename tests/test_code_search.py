#!/usr/bin/env python3
"""search (domain code) in Postgres mode: symbols ranked by the question's words, docs as a bridge from
people's words to code names, short answers. bin/code_search.py on a small graph in memory."""
from __future__ import annotations

import os
import re
import tempfile
import unittest

from _kitest import BIN  # noqa: F401

import code_search as cs


class FakeDB:
    """Answers the two edge queries code_search makes: neighbours and links inside the pool."""
    def __init__(self, edges):
        self.edges = edges   # (source, target, relation)

    def execute(self, sql, params):
        if "relation = 'method'" in sql:   # methods of classes, or the class of methods
            build, ids = params
            if "AND source = ANY" in sql:
                return [(s, t) for s, t, r in self.edges if r == "method" and s in ids]
            return [(s, t) for s, t, r in self.edges if r == "method" and t in ids]
        build, rels, a, *rest = params
        if "source = ANY" not in sql:      # functions that use the top hits
            return [(s, t) for s, t, r in self.edges if r in rels and t in a]
        b = rest[0] if rest else a
        if "OR target" in sql:   # neighbours of the top hits
            return [(s, t, r) for s, t, r in self.edges if r in rels and (s in a or t in b)]
        return [(s, t) for s, t, r in self.edges if r in rels and s in a and t in b]


def node(nid, label, typ, src, line=1, project="api"):
    return (nid, project, label, typ, src, f"L{line}")


class Index(FakeDB):
    def __init__(self, nodes, edges=()):
        super().__init__(list(edges))
        self.nodes = nodes

    def execute(self, sql, params):
        if sql.startswith("SELECT id, project"):
            return self.nodes
        return super().execute(sql, params)


NODES = [
    node("c1", "ObjectInspectionCertificateController", "controller",
         "app/Components/Inspection/Controllers/ObjectInspectionCertificateController.php", 20),
    node("m1", ".store()", "method",
         "app/Components/Inspection/Controllers/ObjectInspectionCertificateController.php", 40),
    node("s1", "InspectionCertificateService", "service", "app/Components/Inspection/InspectionCertificateService.php", 12),
    node("f1", "InspectionCertificateService.php", "file", "app/Components/Inspection/InspectionCertificateService.php"),
    node("x1", "PaymentCardTransaction", "model", "app/Models/PaymentCardTransaction.php", 9),
    node("x2", ".card()", "method", "app/Models/PaymentCardTransaction.php", 30),
    node("g1", ".get()", "method", "app/Support/Thing.php", 5),
    node("v1", "Illuminate\\Database\\Eloquent\\Model", "symbol", ""),     # no file: never shown
    node("w1", "AddCertificateModal.vue", "template", "app/components/AddCertificateModal.vue", 1, "admin"),
]
EDGES = [("m1", "s1", "calls"), ("w1", "m1", "http_request")]


class Words(unittest.TestCase):
    def test_names_split_at_case_and_separators(self):
        self.assertEqual(cs.words("ObjectInspectionCertificateController"),
                         ["object", "inspection", "certificate", "controller"])
        self.assertEqual(cs.words("gift_list-follow.vue"), ["gift", "list", "follow", "vue"])
        self.assertEqual(cs.words("HTTPRequestParser"), ["http", "request", "parser"])

    def test_question_words_drop_stop_words_and_stem(self):
        self.assertEqual(cs.query_words("How are the certificates uploaded for a vehicle?"),
                         ["certificate", "upload", "vehicle"])


class OtherLetters(unittest.TestCase):
    """Letters outside ASCII are letters. Accents are folded, as the search over documents folds them, so a
    question typed without them finds the name; the letters of other scripts stay as they are."""

    def test_a_word_is_not_cut_at_a_letter_with_an_accent(self):
        self.assertEqual(cs.words("cenrādis"), cs.words("cenradis"))
        self.assertEqual(len(cs.words("cenrādis")), 1)
        self.assertEqual(cs.words("Überweisung"), cs.words("ueberweisung uberweisung")[1:])
        self.assertEqual(cs.words("naïve"), ["naive"])
        self.assertEqual(cs.words("Łódź smørrebrød"), ["lodz", "smorrebrod"])      # as docs_grep folds them

    def test_case_changes_split_in_every_script(self):
        self.assertEqual(cs.words("CenrādisĒkaŽurnāls"), cs.words("CenradisEkaZurnals"))
        self.assertEqual(cs.words("ЗаказСервис"), ["заказ", "сервис"])
        self.assertEqual(cs.words("заказ_клиента-2.php"), ["заказ", "клиента", "php"])
        self.assertEqual(cs.words("ÜBERWeisung"), cs.words("UBERWeisung"))

    def test_an_accent_written_as_a_character_of_its_own(self):
        self.assertEqual(cs.words("cenra\u0304dis"), cs.words("cenrādis"))        # a file name of macOS
        self.assertEqual(cs.words("мои\u0306"), ["мой"])

    def test_ascii_names_split_as_before(self):
        for name in ("HTTPRequestParser2Go", "x_y-Zebra9", "getURLs", "A1B2", "___", ""):
            old = [cs.stem(w.lower()) for part in re.split(r"[^A-Za-z0-9]+", name) for w in cs._CAMEL.findall(part)
                   if len(w) >= 2 and not w.isdigit()]
            self.assertEqual(cs.words(name), old, name)

    def test_the_words_of_a_question_in_russian(self):
        self.assertEqual(cs.query_words("как работает оплата заказа"), ["работает", "оплата", "заказа"])

    def test_the_symbol_is_found_with_and_without_the_accents(self):
        idx = cs.build_index(Index([node("a", "CenrādisController", "controller", "app/Cenrādis/CenrādisController.php"),
                                    node("b", "RadisController", "controller", "app/Radis/RadisController.php"),
                                    node("c", "Заказ", "class", "app/Заказ.php")]), 1)
        for q in ("cenrādis", "cenradis", "CENRĀDIS"):
            self.assertEqual([r["id"] for _, r in cs.rank(idx, q, None)], ["a"], q)
        self.assertEqual([r["id"] for _, r in cs.rank(idx, "где заказ", None)], ["c"])

    def test_a_document_names_the_symbol(self):
        idx = cs.build_index(Index([node("a", "CenrādisServiss", "class", "app/CenrādisServiss.php"),
                                    node("b", "ЗаказСервис", "class", "app/ЗаказСервис.php"),
                                    node("c", ".cenu_grupa()", "method", "app/CenrādisServiss.php")]), 1)
        for text, want in (("Raksta `CenrādisServiss`.", [0]), ("CenradisServiss.php", [0]), ("см. ЗаказСервис", [1]),
                           ("CenrādisServiss::cenu_grupa", [0, 2]), ("cenrādis", [])):
            self.assertEqual(sorted(cs.doc_seeds(idx, [text], None)), want, text)


class Ranking(unittest.TestCase):
    def setUp(self):
        self.db = Index(NODES, EDGES)
        self.idx = cs.build_index(self.db, 1)

    def test_rare_name_words_beat_common_ones(self):
        top = [r["label"] for _, r in cs.rank(self.idx, "inspection certificate upload", None)[:3]]
        self.assertIn("InspectionCertificateService", top)
        self.assertIn("ObjectInspectionCertificateController", top)

    def test_symbols_without_a_file_never_show(self):
        labels = [r["label"] for r in self.idx["rows"]]
        self.assertNotIn("Illuminate\\Database\\Eloquent\\Model", labels)

    def test_class_before_its_file(self):
        hits = cs._pick(cs.rank(self.idx, "inspection certificate service", None), 10)
        labels = [r["label"] for _, r in hits]
        self.assertIn("InspectionCertificateService", labels)
        self.assertNotIn("InspectionCertificateService.php", labels)   # same file already shown

    def test_projects_narrow(self):
        hits = cs.rank(self.idx, "certificate modal", {"admin"})
        self.assertTrue(hits)
        self.assertTrue(all(r["project"] == "admin" for _, r in hits))

    def test_no_word_matches_is_none(self):
        self.assertIsNone(cs.search(self.db, 1, self.idx, "zzz qqq", None, {}))

    def test_docs_bridge_people_words_to_code_names(self):
        # "roadworthy" is not in the code; the doc that matches the question names the service.
        doc = "# Roadworthy check\nUploads go through `InspectionCertificateService::store`.\n"
        plain = [r["label"] for _, r in cs.rank(self.idx, "roadworthy card", None)[:1]]
        bridged = [r["label"] for _, r in cs.rank(self.idx, "roadworthy card", None,
                                                   cs.doc_seeds(self.idx, [doc], None))[:4]]
        self.assertEqual(plain, [".card()"])
        self.assertIn("InspectionCertificateService", bridged)   # within the shown answer, not first


class Answer(unittest.TestCase):
    def test_answer_has_file_line_code_and_connections(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "app", "Components", "Inspection")
            os.makedirs(src)
            with open(os.path.join(src, "InspectionCertificateService.php"), "w") as f:
                f.write("<?php\n" * 11 + "final class InspectionCertificateService\n")
            db = Index(NODES, EDGES)
            idx = cs.build_index(db, 1)
            out = cs.search(db, 1, idx, "inspection certificate", None, {"api": [("app", os.path.join(tmp, "app"))]})
        self.assertIn(f"{src}/InspectionCertificateService.php:12", out)
        self.assertIn("| final class InspectionCertificateService", out)
        self.assertIn("Connections of", out)
        self.assertLess(len(out), 4000)


class Bodies(unittest.TestCase):
    """The source of a function: from its first line to the brace that closes its body."""
    def write(self, text):
        f = tempfile.NamedTemporaryFile("w", suffix=".php", delete=False)
        f.write(text)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_braces_in_strings_comments_and_defaults_do_not_count(self):
        path = self.write("<?php\nclass A {\n"
                          "    public function f(array $o = [], $cb = null) {\n"
                          "        $s = '}';  // }\n"
                          "        /* { */ $t = \"{$s}\";\n"
                          "        if ($o) { return 1; }\n"
                          "    }\n"
                          "    public function g() {}\n}\n")
        code, last = cs.body(path, 3)
        self.assertEqual(last, 7)
        self.assertEqual(code[-1].strip(), "}")

    def test_js_default_object_parameter(self):
        path = self.write("function load(opts = {}) {\n  return fetch(opts)\n}\nconst x = 1\n")
        self.assertEqual(cs.body(path, 1)[1], 3)

    def test_declaration_without_body_is_its_signature(self):
        path = self.write("<?php\ninterface I {\n    public function f(int $a): void;\n}\n")
        code, last = cs.body(path, 3)
        self.assertEqual((len(code), last), (1, 3))

    def test_long_function_is_cut(self):
        path = self.write("function f() {\n" + "  x()\n" * 100 + "}\n")
        code, last = cs.body(path, 1, max_lines=10)
        self.assertEqual((len(code), last), (10, 102))


class Functions(unittest.TestCase):
    """The answer shows the source of the functions most worth reading, within the size budget."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        src = os.path.join(self.tmp.name, "app", "Components", "Inspection")
        os.makedirs(os.path.join(src, "Controllers"))
        with open(os.path.join(src, "InspectionCertificateService.php"), "w") as f:
            f.write("<?php\n" * 11 + "final class InspectionCertificateService\n{\n"
                    + "    public function __construct() {\n    }\n"
                    + "    public function store($file)\n    {\n        $x = 1;\n        return $x;\n    }\n}\n")
        nodes = NODES + [node("s1m", ".store()", "method", "app/Components/Inspection/InspectionCertificateService.php", 16),
                         node("s1c", ".__construct()", "method", "app/Components/Inspection/InspectionCertificateService.php", 14)]
        edges = EDGES + [("s1", "s1m", "method"), ("s1", "s1c", "method")]
        self.db = Index(nodes, edges)
        self.idx = cs.build_index(self.db, 1)
        self.roots = {"api": [("app", os.path.join(self.tmp.name, "app"))]}

    def test_method_of_the_best_class_shown_not_the_constructor(self):
        out = cs.search(self.db, 1, self.idx, "inspection certificate service", None, self.roots)
        self.assertIn("InspectionCertificateService.store()", out)
        self.assertIn("return $x;", out)
        self.assertNotIn("__construct()  ", out)

    def test_zero_functions_shows_none(self):
        out = cs.search(self.db, 1, self.idx, "inspection certificate service", None, self.roots, functions=0)
        self.assertNotIn("Source of the best matching functions", out)

    def test_budget_drops_connections_first(self):
        full = cs.search(self.db, 1, self.idx, "inspection certificate", None, self.roots)
        small = cs.search(self.db, 1, self.idx, "inspection certificate", None, self.roots, budget=len(full) - 50)
        self.assertIn("Connections of", full)
        self.assertLess(len(small), len(full))
        self.assertIn("return $x;", small)


class ContractsByMeaning(unittest.TestCase):
    """contracts_search with people's words: no route holds them, the best matching controllers' routes do."""
    def test_controller_routes_stand_in_for_the_words(self):
        from unittest import mock
        import contracts
        import ki_core
        import pg_backend
        idx = cs.build_index(Index(NODES, EDGES), 1)

        def fake_search(q, path, limit, conn_path, visible):
            if q == "ObjectInspectionCertificateController":
                return "POST /v1/objects/{id}/inspection-certificates  (api)"
            return contracts.NO_MATCH
        doc = "Roadworthy certificates are uploaded by `ObjectInspectionCertificateController`."
        with mock.patch.object(pg_backend, "on", return_value=True), \
                mock.patch.object(pg_backend, "_cached", return_value=idx), \
                mock.patch.object(ki_core, "_doc_texts", return_value=[doc]), \
                mock.patch.object(ki_core, "_contract_view", return_value=None), \
                mock.patch.object(contracts, "contracts_search", side_effect=fake_search):
            out = ki_core.call_tool("contracts_search", {"query": "roadworthy certificate"}, None)
        self.assertIn("no route holds every word", out)
        self.assertIn("### ObjectInspectionCertificateController", out)
        self.assertIn("inspection-certificates", out)


class DocBridge(unittest.TestCase):
    """KI_DOC_BRIDGE: how many documents a code search reads for names; 0 = no document is searched at all."""

    def texts(self, bridge: int) -> tuple[list[str], list[dict]]:
        from unittest import mock
        import ki_core
        asked = []

        def search_docs(args, allowed, paths=True):
            asked.append(args)
            return "".join(f"qmd://ki-shop/{i}.md:1 #abc\n" for i in range(args["limit"]))
        with mock.patch.object(ki_core, "DOC_BRIDGE", bridge), mock.patch.object(ki_core, "search_docs", search_docs), \
                mock.patch.object(ki_core, "_doc_file", lambda coll, rel: f"/docs/{rel}"), \
                mock.patch.object(ki_core, "_read_doc_state", lambda path, **_k: (f"text of {path}", None)):
            return ki_core._doc_texts("refund", None), asked

    def test_that_many_documents_are_read(self):
        texts, asked = self.texts(2)
        self.assertEqual(texts, ["text of /docs/0.md", "text of /docs/1.md"])
        self.assertEqual([a["limit"] for a in asked], [2])

    def test_zero_searches_no_document(self):
        self.assertEqual(self.texts(0), ([], []))

    def test_the_variable_sets_it(self):
        import subprocess
        import sys
        for value, want in (("0", "0"), ("7", "7"), (None, "5")):
            env = {k: v for k, v in os.environ.items() if k != "KI_DOC_BRIDGE"}
            if value is not None:
                env["KI_DOC_BRIDGE"] = value
            out = subprocess.run([sys.executable, "-c", "import ki_core; print(ki_core.DOC_BRIDGE)"],
                                 env={**env, "PYTHONPATH": BIN}, capture_output=True, text=True, timeout=60)
            self.assertEqual(out.stdout.strip(), want, out.stderr)


class BothHalves(unittest.TestCase):
    """search (both): when no document answers, the code half comes first."""
    def run_both(self, docs_answer):
        from unittest import mock
        import ki_core
        with mock.patch.object(ki_core, "search_docs", return_value=docs_answer), \
                mock.patch.object(ki_core, "search_code", return_value="Best matches for: x"), \
                mock.patch.object(ki_core, "_docs_skipped", return_value=None):
            return ki_core.call_tool("search", {"q": "inspection certificate upload"}, None)

    def test_refused_docs_go_after_the_code(self):
        out = self.run_both("[projects: all]\n\n[not found: no document answers this well enough.]\nqmd://c/a.md:1\n")
        self.assertTrue(out.startswith("=== code ==="))
        self.assertIn("=== docs (no document answers this well; nearest hits) ===", out)

    def test_found_docs_stay_first(self):
        self.assertTrue(self.run_both("[projects: all]\n\nqmd://c/a.md:1 #1\n").startswith("=== docs ==="))


if __name__ == "__main__":
    unittest.main()
