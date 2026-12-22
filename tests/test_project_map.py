#!/usr/bin/env python3
"""The project map (bin/project_map.py): one page per domain written from the graph, and doc hits that
name the file to open (ki_core._doc_file / _doc_paths), also for the map and for documents in code folders."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN, write  # noqa: F401

import ki_core
import project_map as pm


def n(nid, label, typ, src="", line=None, project="api"):
    return {"id": nid, "project": project, "label": label, "type": typ, "src": src, "line": line}


def graph():
    nodes = {x["id"]: x for x in [
        n("d1", "Inspection", "domain"), n("d2", "Vehicle", "domain"),
        n("c1", "ObjectInspectionCertificateController", "controller", "app/M/ObjectInspectionCertificateController.php", 25),
        n("c1s", ".store()", "method", "app/M/ObjectInspectionCertificateController.php", 50),
        n("s1", "InspectionCertificateService", "service", "app/M/InspectionCertificateService.php", 31),
        n("s1s", ".store()", "method", "app/M/InspectionCertificateService.php", 60),
        n("m1", "InspectionCertificate", "model", "app/M/InspectionCertificate.php", 51),
        n("r1", "InspectionCertificateStoreRequest", "request", "app/M/InspectionCertificateStoreRequest.php", 13),
        n("x1", "CertificatePdfParser", "class", "app/M/CertificatePdfParser.php", 25),
        n("t1", "inspection_certificates", "db_table"),
        n("v1", "Vehicle", "model", "app/Models/Vehicle.php", 10),
        n("v1f", ".find()", "method", "app/Models/Vehicle.php", 20),
    ]}
    dom = {k: "d1" for k in ("c1", "c1s", "s1", "s1s", "m1", "r1", "x1")}
    dom.update({"v1": "d2", "v1f": "d2"})
    return {"nodes": nodes, "dom": dom, "owner": {"c1s": "c1", "s1s": "s1", "v1f": "v1"},
            "methods": {"c1": ["c1s"], "s1": ["s1s"], "v1": ["v1f"]}, "tables": {"m1": {"t1"}},
            "links": [("c1s", "s1s", "calls"), ("s1s", "v1f", "calls")],
            "contracts": [{"method": "POST", "uri": "v2/objects/{object}/inspection-certificates", "project": "api",
                           "action": "App\\M\\ObjectInspectionCertificateController@store",
                           "callers": [{"repo": "admin", "at": "app/stores/inspectionCertificates.js:L51"}]}]}


class Pages(unittest.TestCase):
    def setUp(self):
        self.pages = dict(pm.pages(graph(), contracts=True)["api"])
        self.page = self.pages["inspection.md"]

    def test_page_per_domain_with_enough_symbols(self):
        self.assertIn("inspection.md", self.pages)
        self.assertNotIn("vehicle.md", self.pages)          # 2 symbols: below MIN_MEMBERS

    def test_route_with_its_frontend_caller(self):
        self.assertIn("POST v2/objects/{object}/inspection-certificates -> ObjectInspectionCertificateController@store; "
                      "called from admin app/stores/inspectionCertificates.js:L51", self.page)

    def test_classes_by_kind_with_file_line_methods_and_table(self):
        self.assertIn("## Controllers\n- ObjectInspectionCertificateController (api) "
                      "app/M/ObjectInspectionCertificateController.php:25; methods store", self.page)
        self.assertIn("InspectionCertificate (api) app/M/InspectionCertificate.php:51; table inspection_certificates", self.page)

    def test_plain_words_and_links_to_other_domains(self):
        words = next(line for line in self.page.splitlines() if line.startswith("Words: "))
        self.assertIn("inspection", words)
        self.assertIn("certificate", words)
        self.assertIn("## Calls into other domains\n- Vehicle: Vehicle.find()", self.page)

    def test_a_frontend_of_another_project_is_named_only_with_open_contracts(self):
        page = dict(pm.pages(graph())["api"])["inspection.md"]
        self.assertIn("inspection-certificates -> ObjectInspectionCertificateController@store\n", page)
        self.assertNotIn("admin", page)

    def test_a_shared_domain_gives_each_project_a_page_of_its_own(self):
        g = graph()
        for i in range(6):
            g["nodes"][f"w{i}"] = n(f"w{i}", f"certificateForm{i}()", "function", f"src/form{i}.ts", 1, "web")
            g["dom"][f"w{i}"] = "d1"
        g["nodes"]["t2"] = n("t2", "ledger", "db_table", project="db")
        g["nodes"]["d3"] = n("d3", "ApiVault", "domain", project="domain")
        g["dom"]["t2"] = "d3"             # the domain of the table comes from a class of `api`
        g["links"] += [("w0", "c1", "http_request"), ("w1", "s1", "calls"), ("w2", "t2", "sql")]
        for contracts in (False, True):
            with self.subTest(contracts=contracts):
                by_project = {p: dict(ps) for p, ps in pm.pages(g, contracts).items()}
                web, api = by_project["web"]["inspection.md"], by_project["api"]["inspection.md"]
                self.assertIn("certificateForm0()", web)
                self.assertNotIn("certificateForm1", api)
                for inside in ("InspectionCertificateService", "InspectionCertificateStoreRequest", "app/M", "ApiVault",
                               "inspection_certificates"):
                    self.assertNotIn(inside, web)
                self.assertEqual("- project api, over HTTP: ObjectInspectionCertificateController\n" in web, contracts)
                self.assertEqual("- project web, over HTTP: certificateForm0()\n" in api, contracts)
                if not contracts:
                    self.assertNotIn("Controller", web)

    def test_names_with_other_letters(self):
        g = graph()
        g["nodes"]["d1"]["label"] = "Cenrādis un ēka"
        g["nodes"]["x1"]["label"] = "CenrādisParser"
        page = dict(pm.pages(g)["api"])["cenrādis-un-ēka.md"]
        words = next(line for line in page.splitlines() if line.startswith("Words: "))
        self.assertIn(" cenrādis", words)
        self.assertEqual(pm._slug("Склад"), "склад")           # two domains in Cyrillic had one file, `domain.md`

    def test_write_keeps_a_copy_and_stages_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, stage = os.path.join(tmp, "map"), os.path.join(tmp, "stage")
            report = pm.write(out, pm.pages(graph()), stage)
            self.assertEqual(report, ["[api] map: 1 domain pages"])
            self.assertTrue(os.path.isfile(os.path.join(out, "api", "inspection.md")))
            self.assertTrue(os.path.isfile(os.path.join(stage, "api", "ki-map", "inspection.md")))

    def test_write_takes_the_old_pages_of_every_project_away(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, stage = os.path.join(tmp, "map"), os.path.join(tmp, "stage")
            for old in ("api/ki-map/gone.md", "web/ki-map/inspection.md", "web/README.md"):
                write(os.path.join(stage, old), "# Old\n")
            pm.write(out, pm.pages(graph()), stage)
            left = {os.path.relpath(os.path.join(d, f), stage) for d, _, fs in os.walk(stage) for f in fs}
            self.assertEqual(left, {"api/ki-map/inspection.md", "web/README.md"})


class DocFiles(unittest.TestCase):
    """A doc hit names the file on disk: the index holds no text and renames paths (qmd handelize)."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        docs, code = os.path.join(self.tmp, "docs"), os.path.join(self.tmp, "app")
        for path, text in [("docs/_releases/7.26.1/deployment.md", "# Deploy\nrun the migrations first\n"),
                           ("app/Fuel/Acme/Documentation/VendorGate API v1.8.pdf", "%PDF"),
                           ("app/Fuel/README.md", "# Fuel\nthe card import runs nightly\n"),
                           ("data/map/api/inspection.md", "# Inspection: map\nWords: inspection certificate\n")]:
            os.makedirs(os.path.dirname(os.path.join(self.tmp, path)), exist_ok=True)
            with open(os.path.join(self.tmp, path), "w") as f:
                f.write(text)
        blocks = [{"name": "api", "docs": docs, "code": [code]}]
        for p in (mock.patch.object(ki_core, "_project_blocks", return_value=blocks),
                  mock.patch.object(ki_core, "KI", os.path.join(self.tmp, "data")),
                  mock.patch.object(ki_core, "COLLECTION", "ki")):
            p.start()
            self.addCleanup(p.stop)
        ki_core._HANDLES.clear()

    def test_renamed_docs_path(self):
        self.assertEqual(ki_core._doc_file("ki-api", "releases/7-26-1/deployment.md"),
                         os.path.realpath(os.path.join(self.tmp, "docs/_releases/7.26.1/deployment.md")))

    def test_extracted_pdf_in_code_folder_names_the_pdf(self):
        got = ki_core._doc_file("ki-api", "ki-in-code/1-app/Fuel/Acme/Documentation/VendorGate-API-v1-8-pdf.md")
        self.assertEqual(got, os.path.realpath(os.path.join(self.tmp, "app/Fuel/Acme/Documentation/VendorGate API v1.8.pdf")))

    def test_code_folder_gives_documents_only(self):
        with open(os.path.join(self.tmp, "app/Fuel/Client.php"), "w") as f:
            f.write("<?php class Client {}\n")
        self.assertIsNone(ki_core._doc_file("ki-api", "ki-in-code/1-app/Fuel/Client.php"))
        self.assertIsNone(ki_core._doc_file("ki-api", "ki-in-code/1-app/Fuel/Client.php.md"))

    def test_map_page(self):
        self.assertEqual(ki_core._doc_file("ki-api", "ki-map/inspection.md"),
                         os.path.realpath(os.path.join(self.tmp, "data/map/api/inspection.md")))

    def test_no_escape_and_no_other_collection(self):
        self.assertIsNone(ki_core._doc_file("ki-api", "../../etc/passwd"))
        self.assertIsNone(ki_core._doc_file("ki-api", "ki-in-code/9-app/x.md"))
        self.assertIsNone(ki_core._doc_file("other-api", "releases/7-26-1/deployment.md"))

    def test_hit_gets_its_file_and_best_lines(self):
        out = ki_core._doc_paths("qmd://ki-api/ki-in-code/1-app/Fuel/README.md:1 #abc\nTitle: Fuel\n", "card import")
        self.assertIn("File: " + os.path.realpath(os.path.join(self.tmp, "app/Fuel/README.md")), out)
        self.assertIn("  2: the card import runs nightly", out)

    def test_map_folder_makes_a_docs_project(self):
        with mock.patch.object(ki_core, "_project_blocks", return_value=[{"name": "api", "code": ["/x"]}]):
            self.assertTrue(ki_core._has_docs("api"))
            self.assertFalse(ki_core._has_docs("web"))


if __name__ == "__main__":
    unittest.main()
