#!/usr/bin/env python3
"""Reading a PDF or office document at answer time (ki_core `_doc_paths`, `docs_get`, `_doc_texts`).

The build extracts each document once (bin/extract, OCR for a scan). What an answer may do then:
  * the index keeps the text (Postgres with the add-on `docs-text`, or the file backend's qmd index):
    nothing is extracted at answer time; the hit's snippet and `docs_get` come from the index;
  * the index keeps no text (Postgres, add-on off): a scan is never OCR-ed at answer time, the answer
    names the file and says its text needs `docs-text`; another PDF or office file is extracted, within a
    time budget per call (KI_DOCS_EXTRACT_BUDGET), a timeout is remembered in the process, and hits past
    the first page of the answer are not extracted.
No external tool runs here: the extraction subprocess is a fake.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _kitest import BIN

import ki_core
import parsers

_loader = importlib.machinery.SourceFileLoader("ki_extract_cli", os.path.join(BIN, "extract"))
extract_cli = importlib.util.module_from_spec(importlib.util.spec_from_loader("ki_extract_cli", _loader))
sys.modules["ki_extract_cli"] = extract_cli
_loader.exec_module(extract_cli)


class FakeExtract:
    """Stands in for `subprocess.run([python, bin/extract, ...])`. `scans` exit 3 under --no-ocr,
    `slow` time out, the rest print a text."""

    def __init__(self, scans=(), slow=(), clock=None):
        self.scans, self.slow, self.calls, self.clock = set(scans), set(slow), [], clock

    def __call__(self, cmd, **kw):
        path = cmd[-1]
        self.calls.append((list(cmd), kw.get("timeout")))
        name = os.path.basename(path)
        if name in self.slow:
            if self.clock:
                self.clock.t += kw.get("timeout") or 0     # a timeout takes its time
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        if name in self.scans and "--no-ocr" in cmd:
            return subprocess.CompletedProcess(cmd, 3, "", f"skip {name}: needs OCR\n")
        return subprocess.CompletedProcess(cmd, 0, f"---\nextracted_by: \"pdf_text\"\n---\n\nthe {name} says refunds take ten days\n", "")

    def names(self):
        return [os.path.basename(c[-1]) for c, _ in self.calls]


class _Docs(unittest.TestCase):
    FILES = ["scan.pdf", "a.pdf", "b.pdf", "c.pdf", "photo.png", "notes.md"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.docs = os.path.join(tmp.name, "docs")
        os.makedirs(self.docs)
        for f in self.FILES:
            with open(os.path.join(self.docs, f), "w") as fh:
                fh.write("# Notes\nrefunds take ten days\n" if f.endswith(".md") else "%PDF binary")
        blocks = [{"name": "api", "docs": self.docs}]
        for p in (mock.patch.object(ki_core, "_project_blocks", return_value=blocks),
                  mock.patch.object(ki_core, "COLLECTION", "ki"),
                  mock.patch.dict(os.environ, {"KI_DOCS_EXTRACT_BUDGET": "10"})):
            p.start()
            self.addCleanup(p.stop)
        ki_core._HANDLES.clear()
        ki_core._EXTRACT_CACHE.clear()
        self.addCleanup(ki_core._EXTRACT_CACHE.clear)

    def hits(self, *names):
        return "\n".join(f"qmd://ki-api/{ki_core.pg_docs.handelize(n + ('' if n.endswith('.md') else '.md'))}:1 #abc\n"
                         f"Title: {n}\n" for n in names)

    def run_paths(self, out, fake, kept=False, q="refunds"):
        with mock.patch.object(ki_core, "_index_keeps_text", return_value=kept), \
                mock.patch.object(ki_core.subprocess, "run", side_effect=fake):
            return ki_core._doc_paths(out, q)


class TextKept(_Docs):
    def test_no_extraction_at_answer_time(self):
        fake = FakeExtract(scans={"scan.pdf"})
        out = self.run_paths(self.hits("scan.pdf", "a.pdf", "notes.md"), fake, kept=True)
        self.assertEqual(fake.calls, [])
        self.assertIn("File: " + os.path.realpath(os.path.join(self.docs, "scan.pdf")), out)
        self.assertIn("File: " + os.path.realpath(os.path.join(self.docs, "a.pdf")), out)
        self.assertIn("  2: refunds take ten days", out)       # a Markdown file is still read from disk


class TextNotKept(_Docs):
    def test_a_scan_is_never_ocred_and_the_answer_says_why(self):
        fake = FakeExtract(scans={"scan.pdf"})
        out = self.run_paths(self.hits("scan.pdf"), fake)
        self.assertEqual(len(fake.calls), 1)
        self.assertIn("--no-ocr", fake.calls[0][0])
        self.assertIn("File: " + os.path.realpath(os.path.join(self.docs, "scan.pdf")), out)
        self.assertIn("scanned document", out)
        self.assertIn("docs-text", out)
        # known as a scan now: no second look while the file is unchanged
        self.run_paths(self.hits("scan.pdf"), fake)
        self.assertEqual(len(fake.calls), 1)

    def test_an_image_is_a_scan_without_a_look(self):
        fake = FakeExtract()
        out = self.run_paths(self.hits("photo.png"), fake)
        self.assertEqual(fake.calls, [])
        self.assertIn("scanned document", out)

    def test_a_text_pdf_is_extracted_without_ocr(self):
        fake = FakeExtract()
        out = self.run_paths(self.hits("a.pdf"), fake)
        self.assertEqual(fake.names(), ["a.pdf"])
        self.assertIn("--no-ocr", fake.calls[0][0])
        self.assertIn("~ the a.pdf says refunds take ten days", out)

    def test_one_time_budget_per_call_and_a_timeout_is_remembered(self):
        clock = _Clock()
        fake = FakeExtract(slow={"a.pdf"}, clock=clock)
        with mock.patch.dict(os.environ, {"KI_DOCS_EXTRACT_BUDGET": "2"}), \
                mock.patch.object(ki_core.time, "monotonic", clock):
            out = self.run_paths(self.hits("a.pdf", "b.pdf", "c.pdf"), fake)
        self.assertEqual(fake.names(), ["a.pdf"])               # the budget went to a.pdf
        self.assertLessEqual(fake.calls[0][1], 2)
        self.assertIn("time budget", out)
        self.assertIn("KI_DOCS_EXTRACT_BUDGET", out)
        fake2 = FakeExtract(slow={"a.pdf"})
        with mock.patch.dict(os.environ, {"KI_DOCS_EXTRACT_BUDGET": "2"}):
            self.run_paths(self.hits("a.pdf", "b.pdf"), fake2)
        self.assertEqual(fake2.names(), ["b.pdf"])              # a.pdf timed out with the whole budget

    def test_hits_past_the_first_page_are_not_extracted(self):
        fake = FakeExtract()
        with mock.patch.object(ki_core, "PAGE_CHARS", 150):
            self.run_paths(self.hits("a.pdf", "b.pdf", "c.pdf"), fake)
        self.assertEqual(fake.names(), ["a.pdf"])

    def test_docs_get_of_a_scan(self):
        stored = ("qmd://ki-api/scan-pdf.md  #abc\nTitle: Scanned contract\n---\n\n(the server keeps no document "
                  "text: the add-on `docs-text` is off. Read the file in your own checkout: ki-api/scan-pdf.md.)")
        fake = FakeExtract(scans={"scan.pdf"})
        with mock.patch.object(ki_core.pg_docs, "enabled", return_value=True), \
                mock.patch.object(ki_core.pg_docs, "conn"), \
                mock.patch.object(ki_core.pg_docs, "get", return_value=stored), \
                mock.patch.object(ki_core, "_index_keeps_text", return_value=False), \
                mock.patch.object(ki_core.subprocess, "run", side_effect=fake):
            out = ki_core.docs_get("qmd://ki-api/scan-pdf.md", None)
        self.assertTrue(all("--no-ocr" in c for c, _ in fake.calls))
        self.assertIn("qmd://ki-api/scan-pdf.md", out)
        self.assertIn("Title: Scanned contract", out)
        self.assertIn("File: " + os.path.realpath(os.path.join(self.docs, "scan.pdf")), out)
        self.assertIn("scanned document", out)
        self.assertIn("docs-text", out)

    def test_docs_get_of_a_text_pdf(self):
        stored = ("qmd://ki-api/a-pdf.md  #abc\nTitle: A\n---\n\n(the server keeps no document text: the add-on "
                  "`docs-text` is off.)")
        fake = FakeExtract()
        with mock.patch.object(ki_core.pg_docs, "enabled", return_value=True), \
                mock.patch.object(ki_core.pg_docs, "conn"), \
                mock.patch.object(ki_core.pg_docs, "get", return_value=stored), \
                mock.patch.object(ki_core, "_index_keeps_text", return_value=False), \
                mock.patch.object(ki_core.subprocess, "run", side_effect=fake):
            out = ki_core.docs_get("qmd://ki-api/a-pdf.md", None)
        self.assertIn("the a.pdf says refunds take ten days", out)


class _Clock:
    """time.monotonic that moves only when a fake extraction times out."""
    t = 1000.0

    def __call__(self):
        return self.t


class ExtractNoOcr(unittest.TestCase):
    """`bin/extract --no-ocr <file>`: the text-layer parsers only; exit 3 when only OCR could read it."""

    def test_scan_exits_3_without_running_ocr(self):
        ocr_calls = []

        class Text:
            __name__ = "parsers.pdf_text"
            REQUIRES = ()
            CONFIDENCE = parsers.EXTRACTED

            @staticmethod
            def extract(path):
                raise parsers.ExtractError("no text layer")

        class Ocr:
            __name__ = "parsers.pdf_ocr"
            REQUIRES = ()
            CONFIDENCE = parsers.OCR

            @staticmethod
            def extract(path):
                ocr_calls.append(path)
                return "ocr text"
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp, "scan.pdf")
            pdf.write_bytes(b"%PDF")
            with mock.patch.object(parsers, "runnable", return_value=[Text, Ocr]):
                self.assertEqual(extract_cli.main(["--no-ocr", str(pdf)]), 3)
                self.assertEqual(ocr_calls, [])
                self.assertEqual(extract_cli.main([str(pdf)]), 0)      # without the flag: OCR as before
                self.assertEqual(len(ocr_calls), 1)
            with mock.patch.object(parsers, "runnable", return_value=[Ocr]):
                self.assertEqual(extract_cli.main(["--no-ocr", str(pdf)]), 3)


if __name__ == "__main__":
    unittest.main()
