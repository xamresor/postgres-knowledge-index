"""Tests for bin/parsers/ — one extraction plugin per format.

The rules under test are the ones that keep this from rotting into a pile of half-working parsers:

  * a **missing external tool** makes a format unsupported and *reported*, never a crash;
  * **priority** decides who tries first — a text layer before OCR, always;
  * every output carries **provenance**, so an OCR'd scan can never pass for authored text;
  * the tool version in that provenance is **validated** (poppler's `pdftotext` treats `--version` as
    a filename and prints an I/O error — that error once ended up in a header).
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import parsers
from parsers import pdf_ocr, pdf_text


class RegistryTest(unittest.TestCase):
    def test_pdf_prefers_the_text_layer_over_ocr(self):
        order = [m.__name__.rsplit(".", 1)[-1] for m in parsers.registry()[".pdf"]]
        self.assertEqual(order[0], "pdf_text", "OCR is a last resort, not a first choice")
        self.assertIn("pdf_ocr", order)

    def test_every_parser_declares_the_full_contract(self):
        for ext, modules in parsers.registry().items():
            for module in modules:
                with self.subTest(ext=ext, module=module.__name__):
                    self.assertTrue(module.EXTENSIONS)
                    self.assertIsInstance(module.REQUIRES, tuple)
                    self.assertIn(module.CONFIDENCE, (parsers.EXTRACTED, parsers.OCR))
                    self.assertTrue(callable(module.extract))

    def test_a_format_with_no_installed_tool_is_reported_not_crashed(self):
        with mock.patch.object(shutil, "which", return_value=None):
            self.assertIsNone(parsers.for_path(Path("x.pdf")))
        self.assertIn("pdftotext", parsers.MISSING_TOOLS.get(".pdf", ()))

    def test_unknown_extension_has_no_parser_and_no_complaint(self):
        self.assertIsNone(parsers.for_path(Path("x.sqlite")))
        self.assertNotIn(".sqlite", parsers.MISSING_TOOLS)

    def test_available_lists_only_what_can_run_now(self):
        available = parsers.available()
        for ext, name in available.items():
            module = next(m for m in parsers.registry()[ext]
                          if m.__name__.rsplit(".", 1)[-1] == name)
            for tool in module.REQUIRES:
                self.assertIsNotNone(shutil.which(tool), f"{ext}: {tool}")


class ProvenanceTest(unittest.TestCase):
    def test_header_names_the_source_tool_and_confidence(self):
        out = parsers.with_provenance("body text", Path("/tmp/deck.pdf"), pdf_text)
        self.assertTrue(out.startswith("---\n"))
        self.assertIn('extracted_from: "/tmp/deck.pdf"', out)
        self.assertIn('extracted_by: "pdf_text"', out)
        self.assertIn(f"confidence: {parsers.EXTRACTED}", out)
        self.assertIn("body text", out)

    def test_ocr_output_is_labelled_as_ocr(self):
        out = parsers.with_provenance("nolsy tex7", Path("/tmp/scan.pdf"), pdf_ocr)
        self.assertIn(f"confidence: {parsers.OCR}", out)

    def test_the_generated_marker_warns_against_editing(self):
        out = parsers.with_provenance("x", Path("/tmp/a.pdf"), pdf_text)
        self.assertIn("Do not edit", out)

    def test_tool_version_rejects_an_error_message(self):
        """The bug this pins: `pdftotext --version` prints an I/O error, which landed in a header."""
        fake = mock.Mock()
        fake.stdout = "I/O Error: Couldn't open file '--version': No such file 2.0\n"
        fake.stderr = ""
        good = mock.Mock(stdout="tool version 24.02.0\n", stderr="")
        with mock.patch("subprocess.run", side_effect=[fake, good]):
            self.assertEqual(parsers._tool_version("tool"), "tool version 24.02.0")

    def test_tool_version_falls_back_to_the_name(self):
        with mock.patch("subprocess.run", side_effect=OSError):
            self.assertEqual(parsers._tool_version("nope"), "nope")


def tool_prints(text: str) -> mock.Mock:
    """A stand-in for subprocess.run: parsers.run_tool reads the output from the stdout file."""
    def run(cmd, **kw):
        kw["stdout"].write(text.encode())
        return mock.Mock(returncode=0)
    return mock.Mock(side_effect=run)


class PdfTextTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("pdftotext"), "pdftotext not installed")
    def test_a_scan_like_pdf_is_refused_with_an_explanation(self):
        """Near-empty output means no text layer: say so instead of indexing an empty document."""
        with mock.patch("subprocess.run", tool_prints("  \f  ")):
            with self.assertRaises(parsers.ExtractError) as ctx:
                pdf_text.extract(Path("scan.pdf"))
        self.assertIn("scan", str(ctx.exception).lower())

    def test_a_real_text_layer_comes_through(self):
        with mock.patch("subprocess.run", tool_prints("A" * 200)):
            self.assertEqual(len(pdf_text.extract(Path("deck.pdf"))), 200)

    def test_layout_is_preserved(self):
        """Pricing decks put figures in columns; without -layout a number loses its row."""
        with mock.patch("subprocess.run", tool_prints("x" * 100)) as run:
            pdf_text.extract(Path("deck.pdf"))
        self.assertIn("-layout", run.call_args[0][0])


class OcrTest(unittest.TestCase):
    def test_languages_come_from_the_environment_with_a_safe_default(self):
        """A wrong language model produces confident nonsense rather than an error, so default eng."""
        with mock.patch.object(pdf_ocr, "_ocr_image", return_value="text") as ocr, \
             mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("KI_OCR_LANGS", None)
            pdf_ocr.extract(Path("a.png"))
            self.assertEqual(ocr.call_args[0][1], "eng")
        with mock.patch.object(pdf_ocr, "_ocr_image", return_value="text") as ocr, \
             mock.patch.dict("os.environ", {"KI_OCR_LANGS": "eng+lav"}):
            pdf_ocr.extract(Path("a.png"))
            self.assertEqual(ocr.call_args[0][1], "eng+lav")

    def test_empty_ocr_is_an_error_not_an_empty_document(self):
        with mock.patch.object(pdf_ocr, "_ocr_image", return_value="   "):
            with self.assertRaises(parsers.ExtractError):
                pdf_ocr.extract(Path("a.png"))


class FakePdf:
    """pdftoppm and tesseract for a PDF of `pages` pages: pdftoppm writes the page image, tesseract
    answers after a delay that makes later pages finish first. Counts the tesseract runs at once."""

    def __init__(self, pages: int, fail_page: int | None = None):
        import threading
        self.pages, self.fail_page = pages, fail_page
        self.lock = threading.Lock()
        self.now = self.peak = 0
        self.ocr_pages: list[int] = []
        self.envs: list[dict | None] = []

    def __call__(self, cmd, timeout, env=None):
        import re
        import time
        cmd = cmd[next((i for i, a in enumerate(cmd) if a in ("pdftoppm", "tesseract")), 0):]   # past the capped launcher run_tool uses under threads
        if cmd[0] == "pdftoppm":
            number = int(cmd[cmd.index("-f") + 1])
            if number > self.pages:
                raise parsers.ToolFailed("pdftoppm failed", 99, "Wrong page range given: first page > last")
            if number == self.fail_page:
                raise parsers.ToolFailed("pdftoppm failed", 1, "Syntax Error: broken page")
            Path(f"{cmd[-1]}-{number:03d}.png").write_bytes(b"png")
            return "", ""
        number = int(re.search(r"-(\d+)\.png$", cmd[1]).group(1))
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
            self.ocr_pages.append(number)
            self.envs.append(env)
        time.sleep(0.05 / number)
        with self.lock:
            self.now -= 1
        return f"text of page {number}", ""


class OcrPagesTest(unittest.TestCase):
    """KI_OCR_JOBS: the pages of one scan are read in parallel; the text keeps the page order."""

    def run_ocr(self, fake, **env):
        with mock.patch.object(pdf_ocr, "run_tool", fake), \
             mock.patch.object(pdf_ocr, "shutil_which", return_value="/usr/bin/pdftoppm"), \
             mock.patch.dict("os.environ", {k: str(v) for k, v in env.items()}):
            return pdf_ocr.extract(Path("scan.pdf"))

    def test_parallel_pages_keep_their_order(self):
        fake = FakePdf(7)
        text = self.run_ocr(fake, KI_OCR_JOBS=4)
        self.assertEqual([int(n) for n in __import__("re").findall(r"<!-- page (\d+) -->", text)], list(range(1, 8)))
        self.assertIn("text of page 7", text)
        self.assertGreater(fake.peak, 1, "pages were read one after another")
        self.assertLessEqual(fake.peak, 4)
        self.assertEqual(sorted(fake.ocr_pages), list(range(1, 8)))
        # one tesseract thread each: N parallel runs with N threads each would fight for the cores
        self.assertTrue(all(e and e.get("OMP_THREAD_LIMIT") == "1" for e in fake.envs))

    def test_one_job_is_sequential(self):
        fake = FakePdf(5)
        text = self.run_ocr(fake, KI_OCR_JOBS=1)
        self.assertEqual(fake.peak, 1)
        self.assertEqual(fake.ocr_pages, [1, 2, 3, 4, 5])
        self.assertIn("text of page 5", text)

    def test_the_page_budget_still_cuts(self):
        fake = FakePdf(10)
        text = self.run_ocr(fake, KI_OCR_JOBS=3, KI_OCR_MAX_PAGES=4)
        self.assertEqual(sorted(fake.ocr_pages), [1, 2, 3, 4], "no page over the budget is read")
        self.assertIn("text of page 4", text)
        self.assertNotIn("page 5 -->", text)
        self.assertIn("first 4 pages (KI_OCR_MAX_PAGES)", text)

    def test_a_document_that_ends_on_the_budget_says_nothing(self):
        text = self.run_ocr(FakePdf(4), KI_OCR_JOBS=3, KI_OCR_MAX_PAGES=4)
        self.assertNotIn("KI_OCR_MAX_PAGES", text)

    def test_a_broken_page_fails_the_document(self):
        with self.assertRaises(parsers.ToolFailed):
            self.run_ocr(FakePdf(6, fail_page=3), KI_OCR_JOBS=3)

    def test_jobs_default_and_bad_values(self):
        with mock.patch("os.cpu_count", return_value=12), mock.patch.dict("os.environ", {"KI_OCR_JOBS": ""}):
            self.assertEqual(pdf_ocr.ocr_jobs(), 4)
        with mock.patch("os.cpu_count", return_value=2), mock.patch.dict("os.environ", {"KI_OCR_JOBS": ""}):
            self.assertEqual(pdf_ocr.ocr_jobs(), 1)
        with mock.patch("os.cpu_count", return_value=None), mock.patch.dict("os.environ", {"KI_OCR_JOBS": ""}):
            self.assertEqual(pdf_ocr.ocr_jobs(), 1)
        for bad in ("x", "0", "-3"):
            with mock.patch("os.cpu_count", return_value=12), mock.patch.dict("os.environ", {"KI_OCR_JOBS": bad}):
                self.assertEqual(pdf_ocr.ocr_jobs(), 4 if bad == "x" else 1)


class RunToolInThreadsTest(unittest.TestCase):
    """While other threads run (the OCR pages), run_tool sets its caps without preexec_fn: they still hold."""

    def in_thread(self, fn):
        import threading
        out: dict = {}

        def call():
            try:
                out["value"] = fn()
            except BaseException as exc:  # noqa: BLE001
                out["error"] = exc
        workers = [threading.Thread(target=call), threading.Thread(target=lambda: __import__("time").sleep(0.3))]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        return out

    def test_output_and_memory_caps_hold(self):
        import sys
        out = self.in_thread(lambda: parsers.run_tool([sys.executable, "-c", "print('hi')"], timeout=30))
        self.assertEqual(out.get("value", ("",))[0].strip(), "hi", out)
        with mock.patch.dict("os.environ", {"KI_EXTRACT_MAX_MEM_MB": "100"}):
            out = self.in_thread(lambda: parsers.run_tool(
                [sys.executable, "-c", "b = bytearray(300 * 2**20)"], timeout=30))
        self.assertIsInstance(out.get("error"), parsers.ToolFailed, out)
        with mock.patch.dict("os.environ", {"KI_EXTRACT_MAX_OUTPUT_MB": "0.1"}):
            out = self.in_thread(lambda: parsers.run_tool(
                [sys.executable, "-c", "import sys; sys.stdout.write('w' * 400000)"], timeout=30))
        self.assertIn("KI_EXTRACT_MAX_OUTPUT_MB", out.get("value", ("",))[0], out)


class RealFileTest(unittest.TestCase):
    """End-to-end on a generated PDF, so the happy path is proven and not only mocked."""

    @unittest.skipUnless(shutil.which("pdftotext") and shutil.which("pdftoppm"),
                         "poppler not installed")
    def test_extraction_round_trip(self):
        # A minimal one-page PDF with a text layer, written by hand — no library needed.
        body = (b"%PDF-1.4\n"
                b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
                b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
                b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]"
                b"/Resources<</Font<</F1 4 0 R>>>>/Contents 5 0 R>>endobj\n"
                b"4 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
                b"5 0 obj<</Length 78>>stream\n"
                b"BT /F1 12 Tf 20 100 Td (ConnectPay setup fee 9900 EUR monthly minimum) Tj ET\n"
                b"endstream endobj\n"
                b"trailer<</Root 1 0 R>>\n")
        with tempfile.TemporaryDirectory() as d:
            pdf = Path(d) / "quote.pdf"
            pdf.write_bytes(body)
            out = parsers.extract(pdf)
        if out is None:                      # no parser could run in this environment
            self.skipTest("no pdf parser available")
        self.assertIn("9900", out, "the figure that matters must survive extraction")
        self.assertIn("extracted_by", out)


if __name__ == "__main__":
    unittest.main()
