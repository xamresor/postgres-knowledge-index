#!/usr/bin/env python3
"""bin/parsers/plain_text.py: text documents on the standard library only (.txt .rst .adoc .org .html
.ipynb, and .csv .tsv), and the build that hands them to the docs index."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _kitest import BIN

import lang_coverage
import parsers
from parsers import plain_text
from test_ki_build import SAFE_GRAPHIFY, _exe

EXTS = (".txt", ".rst", ".adoc", ".org", ".html", ".htm", ".ipynb", ".csv", ".tsv")


class PlainTextTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.d = Path(self._tmp.name)

    def doc(self, name: str, text: str | bytes) -> Path:
        p = self.d / name
        p.write_bytes(text if isinstance(text, bytes) else text.encode())
        return p

    def test_one_parser_for_every_text_format_and_no_tool(self):
        table = parsers.registry()
        for ext in EXTS:
            with self.subTest(ext=ext):
                self.assertIs(table[ext][0], plain_text)
        self.assertEqual(plain_text.REQUIRES, ())
        self.assertEqual(plain_text.CONFIDENCE, parsers.EXTRACTED)
        with mock.patch.object(shutil, "which", return_value=None):
            self.assertIs(parsers.for_path(Path("x.txt")), plain_text)

    def test_txt_comes_through(self):
        self.assertIn("The quick brown fox", plain_text.extract(self.doc("a.txt", "The quick brown fox\n")))

    def test_bad_bytes_and_a_bom_do_not_stop_it(self):
        out = plain_text.extract(self.doc("a.txt", b"\xef\xbb\xbfhello \xff world\n"))
        self.assertTrue(out.startswith("hello"))
        self.assertIn("world", out)

    def test_rst_headings_become_markdown_headings(self):
        out = plain_text.extract(self.doc("a.rst", "Title\n=====\n\nIntro.\n\nSetup\n-----\n\nRun it.\n"))
        self.assertIn("# Title\n", out)
        self.assertIn("## Setup\n", out)
        self.assertNotIn("=====", out)
        self.assertIn("Run it.", out)

    def test_asciidoc_and_org_headings(self):
        adoc = plain_text.extract(self.doc("a.adoc", "= Title\n\n== Setup\n\nRun it.\n"))
        self.assertIn("# Title\n", adoc)
        self.assertIn("## Setup\n", adoc)
        org = plain_text.extract(self.doc("a.org", "* Title\n** Setup\nRun it.\n"))
        self.assertIn("# Title\n", org)
        self.assertIn("## Setup\n", org)

    def test_html_keeps_text_and_headings_drops_scripts(self):
        out = plain_text.extract(self.doc("a.html", "<html><head><title>Manual</title><style>p{}</style>"
                                          "<script>var secret = 1;</script></head><body><h2>Setup</h2>"
                                          "<p>Run <b>it</b> now.</p><ul><li>one</li><li>two</li></ul>"
                                          "</body></html>"))
        self.assertIn("# Manual", out)
        self.assertIn("## Setup", out)
        self.assertIn("Run it now.", out)
        self.assertIn("one", out)
        self.assertNotIn("secret", out)
        self.assertNotIn("p{}", out)

    def test_notebook_gives_its_markdown_cells_only(self):
        nb = {"cells": [{"cell_type": "markdown", "source": ["# Analysis\n", "Why we do it.\n"]},
                        {"cell_type": "code", "source": "import pandas as pd\nsecret_value = 42\n"},
                        {"cell_type": "markdown", "source": "## Result\n"}]}
        out = plain_text.extract(self.doc("a.ipynb", json.dumps(nb)))
        self.assertIn("# Analysis", out)
        self.assertIn("## Result", out)
        self.assertNotIn("secret_value", out)

    @mock.patch.dict(os.environ, {"KI_TABLE_ROWS": "0"})
    def test_csv_and_tsv_give_only_column_names_when_rows_are_off(self):
        out = plain_text.extract(self.doc("people.csv", "name,email,city\nAnna,anna@x.lv,Riga\nBo,bo@y.lv,Cesis\n"))
        self.assertIn("name, email, city", out)
        self.assertIn("2 rows", out)
        self.assertNotIn("anna@x.lv", out)
        self.assertNotIn("Riga", out)
        tsv = plain_text.extract(self.doc("t.tsv", "id\tvalue\n1\tsecret\n"))
        self.assertIn("id, value", tsv)
        self.assertNotIn("secret", tsv)

    def test_an_empty_document_is_an_error(self):
        for name, text in (("e.txt", " \n\n"), ("e.ipynb", '{"cells": []}'), ("e.csv", "")):
            with self.subTest(name=name), self.assertRaises(parsers.ExtractError):
                plain_text.extract(self.doc(name, text))

    def test_a_broken_notebook_is_an_error_not_a_crash(self):
        with self.assertRaises(parsers.ExtractError):
            plain_text.extract(self.doc("b.ipynb", "{not json"))

    def test_the_coverage_report_rates_them_as_text(self):
        docs = self.d / "docs"
        docs.mkdir()
        (docs / "notes.txt").write_text("x\n")
        (docs / "guide.rst").write_text("x\n")
        rep = lang_coverage.report({"p": {"code": [], "docs": [str(docs)]}})
        rows = {r["ext"]: r for r in rep["p"]["rows"]}
        self.assertEqual(rows[".txt"]["levels"], ["text"])
        self.assertEqual(rows[".rst"]["levels"], ["text"])
        self.assertEqual(rep["p"]["unparsed"], 0)


class ExtensionsList(unittest.TestCase):
    def test_bin_extract_lists_every_extension_of_the_registry(self):
        p = subprocess.run(["python3", os.path.join(BIN, "extract"), "--extensions"],
                           capture_output=True, text=True, check=True)
        listed = set(p.stdout.split())
        self.assertEqual(listed, {e.lstrip(".") for e in parsers.registry()})
        self.assertTrue({"txt", "rst", "pdf", "docx"} <= listed)


class TestDataIsNotDocs(unittest.TestCase):
    """A docs folder is often the repository root. Text formats in test data, fixtures and build output
    (a scraped page saved for a test, a generated report) are not documentation: they stay out. Markdown
    and the tool formats (PDF, DOCX) are not touched by this rule."""

    def run_extract(self, root: Path, into: Path, files: list[Path]) -> None:
        subprocess.run([os.path.join(BIN, "extract"), "--into", str(into), "--root", str(root), "--prune", "--from0"],
                       input="\0".join(map(str, files)).encode(), check=True, capture_output=True)

    def test_text_files_in_test_and_output_folders_are_left_out(self):
        with tempfile.TemporaryDirectory() as d:
            root, into = Path(d, "repo"), Path(d, "stage")
            into.mkdir()
            keep = ["docs/guide.txt", "notes.html", "demo/site/index.html"]
            drop = ["genome/x/test/fixtures/page.html", "tests/data/sample.txt", "out/cells/report.html",
                    "dist/index.html", "node_modules/pkg/readme.txt", "app/__fixtures__/a.csv", "build/log.txt"]
            files = []
            for rel in keep + drop:
                f = root / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("<h1>Title</h1><p>words here</p>" if rel.endswith("html") else "a,b\n1,2\n")
                files.append(f)
            self.run_extract(root, into, files)
            staged = sorted(str(p.relative_to(into)) for p in into.rglob("*.md"))
            self.assertEqual(staged, sorted(k + ".md" for k in keep))

    def test_a_file_that_moved_into_such_a_folder_loses_its_extract(self):
        with tempfile.TemporaryDirectory() as d:
            root, into = Path(d, "repo"), Path(d, "stage")
            into.mkdir()
            (root / "tests").mkdir(parents=True)
            old = into / "tests" / "sample.txt.md"
            old.parent.mkdir()
            old.write_text("---\nsource: tests/sample.txt\n---\nold\n")
            (into / ".ki-extracted.json").write_text(json.dumps({"tests/sample.txt.md": {"size": 1, "mtime_ns": 1}}))
            f = root / "tests" / "sample.txt"
            f.write_text("words\n")
            self.run_extract(root, into, [f])
            self.assertFalse(old.exists())


class BuildStagesTextDocs(unittest.TestCase):
    def test_a_txt_and_an_rst_reach_the_docs_index(self):
        with tempfile.TemporaryDirectory() as d:
            home, fake, docs = (os.path.join(d, x) for x in ("ki", "fakebin", "docs"))
            for p in (home, fake, docs):
                os.makedirs(p)
            for name, text in (("guide.md", "# Guide\n"), ("notes.txt", "Plain notes here.\n"),
                               ("setup.rst", "Setup\n=====\n\nRun it.\n"), ("data.csv", "a,b\n1,2\n")):
                with open(os.path.join(docs, name), "w") as f:
                    f.write(text)
            _exe(os.path.join(fake, "graphify"), SAFE_GRAPHIFY)
            seen = os.path.join(d, "seen.txt")
            _exe(os.path.join(fake, "qmd"), "#!/bin/sh\n[ \"$1\" = update ] && "
                 "(cd \"$KI_HOME/.build-docs/docs/manual\" && find . -type f -name '*.md' | sort) > \"$FAKE_SEEN\"\nexit 0\n")
            with open(os.path.join(home, "ki.projects.toml"), "w") as f:
                f.write(f'[[project]]\nname = "manual"\ndocs = "{docs}"\n')
            env = {**os.environ, "KI_HOME": home, "FAKE_SEEN": seen, "KI_QMD_BACKEND": "none",
                   "KI_ADDONS": "none", "PATH": fake + os.pathsep + os.environ["PATH"]}
            p = subprocess.run(["bash", os.path.join(BIN, "ki"), "docs"], env=env,
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(p.returncode, 0, p.stderr[-800:])
            with open(seen) as f:
                staged = f.read().split()
        self.assertEqual(staged, ["./data.csv.md", "./guide.md", "./notes.txt.md", "./setup.rst.md"])


if __name__ == "__main__":
    unittest.main()
