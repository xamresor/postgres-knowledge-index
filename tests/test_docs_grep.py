#!/usr/bin/env python3
"""docs_grep: the complete list of documents whose text matches a pattern, in both backends.

File mode reads the documents where `docs_get` reads them (the docs folder of each project); Postgres mode
lists the indexed documents from the docs tables and searches the stored text of the add-on `docs-text`,
or the files on this server when the add-on is off. Also: diacritics, access, holes (scans), paging,
the provenance ledger, redaction.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from _kitest import SearchEngine, exe

import docs_grep
import ki_core
import mcp_rpc

DOCS = {
    "legal": {
        "escrow.md": "# Software escrow\n\nThe source code escrow agent holds a copy.\nEscrow fees are paid yearly.\n",
        "riga.md": "# Riga office\n\nThis agreement is governed by the laws of Latvia.\nSigned in Rīga.\n",
        "sub/plain.md": "# Plain\n\nNothing to see here.\n",
        "keys.md": "# Keys\n\nescrow key AKIAABCDEFGHIJKLMNOP is old\n",
    },
    "hidden": {"other.md": "# Other\n\nescrow in a project the caller may not see\n"},
}


def _write(root: str) -> dict[str, str]:
    roots = {}
    for proj, files in DOCS.items():
        roots[proj] = os.path.join(root, proj)
        for rel, text in files.items():
            p = os.path.join(roots[proj], rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
    return roots


def _call_meta(args: dict, allowed=None) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "docs_grep", "arguments": args}}
    reply = mcp_rpc.handle_message(
        msg, call=lambda n, a: ki_core.call_tool(n, a, allowed), instructions=lambda: "",
        provenance=lambda text, want, ledger=None: ki_core.provenance(text, allowed, want, ledger))
    return reply["result"]


class Fold(unittest.TestCase):
    def test_letters_become_classes_of_their_accented_forms(self):
        out = docs_grep.fold_diacritics("Riga")
        self.assertRegex("Rīga", "^" + out + "$")
        self.assertRegex("Riga", "^" + out + "$")
        back = docs_grep.fold_diacritics("Rīga")
        self.assertRegex("Riga", "^" + back + "$")

    def test_escapes_groups_and_quantifiers_stay(self):
        self.assertEqual(docs_grep.fold_diacritics(r"\b\d{2,3}\p{L}(?i)(?P<n>x)")[:14], r"\b\d{2,3}\p{L}")
        self.assertIn("(?i)", docs_grep.fold_diacritics(r"(?i)a"))
        self.assertIn("(?P<n>", docs_grep.fold_diacritics(r"(?P<n>a)"))
        self.assertTrue(docs_grep.fold_diacritics("[a-c]").startswith("[a-c"))
        self.assertIn("ā", docs_grep.fold_diacritics("[a-c]"))
        self.assertIn("ā", docs_grep.fold_diacritics("[^a]"))

    def test_digits_and_symbols_are_untouched(self):
        self.assertEqual(docs_grep.fold_diacritics("12 + 3.4"), "12 + 3.4")


class _Base(unittest.TestCase):
    pg_mode = False

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.roots = _write(os.path.join(self.tmp, "docs"))
        blocks = [{"name": n, "docs": r} for n, r in self.roots.items()]
        for p in (mock.patch.object(ki_core, "PROJECTS", {"legal": [], "hidden": []}),
                  mock.patch.object(ki_core, "HOME_PROJECTS", []),
                  mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: blocks),
                  mock.patch.object(ki_core, "_heads_text", lambda: ""),
                  mock.patch.object(ki_core, "KI", self.tmp)):
            p.start()
            self.addCleanup(p.stop)     # not stopall: a Postgres class keeps its schema patch for the class
        if not self.pg_mode:
            p = mock.patch.object(ki_core.pg_docs, "enabled", lambda: False)
            p.start()
            self.addCleanup(p.stop)
        ki_core._HANDLES.clear()

    def grep(self, allowed=None, **args):
        return ki_core.call_tool("docs_grep", args, allowed)


class _Behaviour:
    """The same answers in both backends."""

    def test_list_mode_counts_documents_and_lines(self):
        out = self.grep(pattern="escrow", ignore_case=True, project="legal")
        self.assertIn("[docs_grep: 2 documents match, of 4 searched", out)
        self.assertIn("every indexed document in scope was searched", out)
        rows = [r for r in out.splitlines() if r.startswith("qmd://")]
        self.assertEqual([r.split(" ")[0] for r in rows], ["qmd://ki-legal/escrow.md", "qmd://ki-legal/keys.md"])
        self.assertIn("3 lines", rows[0])
        self.assertIn("Software escrow", rows[0])

    def test_case_matters_unless_ignore_case(self):
        out = self.grep(pattern="Escrow", project="legal")
        self.assertIn("1 document match", out)

    def test_lines_mode_shows_numbered_lines_capped_per_document(self):
        out = self.grep(pattern="escrow", ignore_case=True, project="legal", lines=True, limit=1)
        self.assertIn("qmd://ki-legal/escrow.md: 3 lines, 2 more not shown", out)
        self.assertIn("  L1: # Software escrow", out)
        self.assertNotIn("L3: The source", out)
        full = self.grep(pattern="escrow", ignore_case=True, project="legal", lines=True)
        self.assertIn("  L3: The source code escrow agent holds a copy.", full)
        self.assertIn("qmd://ki-legal/escrow.md: 3 lines\n", full)

    def test_diacritics_fold_both_ways_by_default(self):
        self.assertIn("qmd://ki-legal/riga.md", self.grep(pattern="Signed in Riga", project="legal"))
        out = self.grep(pattern="Rīga office", project="legal")
        self.assertIn("qmd://ki-legal/riga.md", out)
        self.assertIn("0 documents match", self.grep(pattern="Signed in Riga", project="legal", fold=False))

    def test_only_the_callers_projects(self):
        out = self.grep({"legal"}, pattern="escrow")
        self.assertNotIn("ki-hidden", out)
        with self.assertRaises(ki_core.ToolError):
            self.grep({"legal"}, pattern="escrow", project="hidden")
        self.assertIn("qmd://ki-hidden/other.md", self.grep(pattern="escrow"))

    def test_path_narrows(self):
        out = self.grep(pattern="Nothing|escrow", ignore_case=True, project="legal", path="sub")
        self.assertIn("[docs_grep: 1 document match, of 1 searched", out)

    def test_bad_pattern_is_an_error(self):
        with self.assertRaises(ki_core.ToolError):
            self.grep(pattern="(unclosed", project="legal")

    def test_secrets_are_redacted_in_lines(self):
        out = self.grep(pattern="escrow key", project="legal", lines=True)
        self.assertIn(ki_core.REDACTED, out)
        self.assertNotIn("AKIAABCDEFGHIJKLMNOP", out)

    def test_a_long_list_is_paged_and_every_page_says_the_total(self):
        for k in range(40):
            with open(self._mk(os.path.join(self.roots["legal"], "many", f"doc{k:02d}.md")), "w") as f:
                f.write(f"# Many {k}\n\nmarker word\n")
        self.resync()
        first = self.grep(pattern="marker", project="legal", page_length=1000)
        self.assertIn("[docs_grep: 40 documents match", first)
        self.assertIn("page 1 of", first.splitlines()[2])
        self.assertIn("more on page 2", first.splitlines()[2])
        pages = int(first.split("page 1 of ")[1].split(",")[0])
        last = self.grep(pattern="marker", project="legal", page_length=1000, page=pages)
        self.assertIn("[docs_grep: 40 documents match", last)
        self.assertIn("this page is the end", last.splitlines()[2])
        rows = []
        for p in range(1, pages + 1):
            rows += [r for r in self.grep(pattern="marker", project="legal", page_length=1000, page=p).splitlines()
                     if r.startswith("qmd://")]
        self.assertEqual(len(rows), 40)
        self.assertEqual(rows, sorted(rows))

    def test_the_ledger_names_each_document(self):
        res = _call_meta({"pattern": "escrow", "ignore_case": True, "project": "legal"})
        facts = res["_meta"]["ki/provenance"]
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual({(s["path"], s["line"], s["kind"]) for s in facts["sources"]},
                         {("escrow.md", None, "doc"), ("keys.md", None, "doc")})
        res = _call_meta({"pattern": "Escrow fees", "project": "legal", "lines": True})
        facts = res["_meta"]["ki/provenance"]
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual([(s["path"], s["line"], s["kind"]) for s in facts["sources"]], [("escrow.md", 4, "doc")])

    @staticmethod
    def _mk(path: str) -> str:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return path

    def resync(self):
        ki_core._HANDLES.clear()


class FileMode(_Base, _Behaviour):
    def test_a_scan_is_counted_apart(self):
        with open(os.path.join(self.roots["legal"], "scan.png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n")
        out = self.grep(pattern="escrow", ignore_case=True, project="legal")
        self.assertIn("1 not searchable", out)
        self.assertIn("scan without stored text: qmd://ki-legal/scan-png.md", out)

    @unittest.skipUnless(shutil.which("pdftotext"), "no pdftotext")
    def test_a_pdf_without_text_layer_is_a_scan_and_never_ocred(self):
        with open(os.path.join(self.roots["legal"], "blank.pdf"), "wb") as f:
            f.write(_BLANK_PDF)
        with mock.patch("parsers.pdf_ocr.extract", side_effect=AssertionError("OCR at answer time")):
            out = self.grep(pattern="escrow", ignore_case=True, project="legal")
        self.assertIn("scan without stored text: qmd://ki-legal/blank-pdf.md", out)

    def test_documents_past_the_time_budget_are_counted_not_dropped(self):
        with mock.patch.object(docs_grep, "timeout_seconds", lambda *_a: 0.0):
            out = self.grep(pattern="escrow", ignore_case=True, project="legal")
        self.assertIn("0 documents match, of 0 searched; 4 not searchable", out)
        self.assertIn("not searched: the time budget ran out: qmd://ki-legal/escrow.md", out)

    def test_switched_off(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_GREP": "off"}):
            self.assertNotIn("docs_grep", [t["name"] for t in ki_core.tools()])
        with mock.patch.dict(os.environ, {"KI_GREP": "off"}):       # with `grep` on, that tool searches documents
            self.assertIn("docs_grep", [t["name"] for t in ki_core.tools()])

    def test_no_documents_says_so(self):
        out = self.grep(pattern="escrow", project="legal", glob="*.nothing")
        self.assertIn("0 documents match, of 0 searched", out)


class FileModeRipgrep(SearchEngine, _Base, _Behaviour):
    engine = "rg"

    def test_this_engine_runs(self):
        self.assertTrue(docs_grep._cmd("x", False)[0].endswith("rg"))


class FileModeGrep(SearchEngine, _Base, _Behaviour):
    engine = "grep"

    def test_this_engine_runs(self):
        self.assertEqual(docs_grep._cmd("x", False)[0], "grep")


#: What an agent writes: words, classes, groups, borders, letters with accents, a long line, no match.
PATTERNS = ["escrow", "Escrow fees", "escrow|Latvia", "[Ee]scrow (agent|fees)", "^# ", "yearly\\.$", r"\bhere\b", "Rīga", "Riga",
            "S[a-i]gned", "a(greement|gent)", "e{2}s", "l[^ ]+w", "needle", "(source|escrow) code", r"\(c\)", "nothing-like-it",
            r"\w+ office", r"\s+agent", "[0-9]+ days", "colou?r"]


class Engines(unittest.TestCase):
    """ripgrep and `grep -E` over the same files: the same documents, lines and shown text. (`code_grep` has its
    parity test in tests/test_pg_code.py.)"""

    TEXTS = {**DOCS["legal"], "long.md": "word " * 100 + "needle " + "word " * 100 + "\nthe colour and the color\n",
             "crlf.md": "first\r\nescrow with a carriage return\r\n(c) 30 days\r\n", "no-newline.md": "escrow at the end",
             "a:12:b.md": "escrow in a file with colons\n"}

    def found(self, engine: str, pattern: str, ignore_case: bool) -> dict:
        case = type("Engine", (SearchEngine, unittest.TestCase), {"engine": engine, "runTest": lambda self: None})()
        self.addCleanup(case.doCleanups)
        case.setUp()
        try:
            docs_grep.check_pattern(pattern, ignore_case)
            got, late = docs_grep.grep_files(self.files, pattern, ignore_case, time.monotonic() + 30)
            text = docs_grep.grep_text(DOCS["legal"]["escrow.md"], pattern, ignore_case, time.monotonic() + 30)
        finally:
            case.doCleanups()
        self.assertEqual(late, set())
        return {**{os.path.basename(f): v for f, v in got.items()}, "<text>": text}

    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        self.files = []
        for rel, text in self.TEXTS.items():
            self.files.append(os.path.join(folder, os.path.basename(rel)))
            with open(self.files[-1], "wb") as f:
                f.write(text.encode())

    def test_the_same_lines(self):
        for pattern in PATTERNS:
            for ignore_case in (False, True):
                for fold in (False, True):
                    asked = docs_grep.fold_diacritics(pattern) if fold else pattern
                    with self.subTest(pattern=pattern, ignore_case=ignore_case, fold=fold):
                        self.assertEqual(self.found("grep", asked, ignore_case), self.found("rg", asked, ignore_case))

    def test_the_class_of_digits_works_in_both(self):
        """`\\d` is ripgrep's syntax, which the tool promises; `grep -E` has no such class."""
        self.assertEqual(self.found("rg", r"\d+ days", False)["crlf.md"][0][0], 3)
        self.assertEqual(self.found("grep", r"\d+ days", False), self.found("rg", r"\d+ days", False))

    def test_what_grep_does_not_know_is_rewritten(self):
        path = os.path.join(os.path.dirname(self.files[0]), "signs.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write("a.b-c\nx^y\nq[1]\nback\\slash\ntab\there\nЦена 5\nWORD\nword\n{brace}\n\"it's\"\nddd\n===\n")
        self.files.append(path)
        for pattern in (r"\D\d", r"[\d]+ days", r"[^\w\s]", r"[\w.-]+-c", r"[\]\[]", r"[\^]", r"[\^\-]", r"[^^a-z]", r"[]x]",
                        r"[\\]", r"\\s", r"\t", r"[\t]", r"\x41|\x{426}", r"\p{Cyrillic}+", "[а-я]{3}", "[ -я]+ 5", r"\p{Latin}+-c", r"\p{Lu}{3}", r"\P{L}\d", r"(?:Es|es)crow",
                        r"(?i)word", r"(?i:W)ord", r"(?P<n>word)", r"es.+?ow", r"colou??r", r"e{2}?s", r"\{b", r"\'s", r"it\'",
                        r"\Aword\z", r"\<word\>", r"[[:digit:]]\b", r"d{3}", r"[\x41-\x5a]{4}", r"\-c", r"\bagent\b"):
            for ignore_case in (False, True):
                with self.subTest(pattern=pattern, ignore_case=ignore_case):
                    want = self.found("rg", pattern, ignore_case)
                    self.assertGreater(len(want), 1)                    # more than the empty "<text>"
                    self.assertEqual(self.found("grep", pattern, ignore_case), want)

    def test_what_cannot_be_rewritten_is_an_error_and_not_an_empty_answer(self):
        for pattern in (r"\p{Thai}", r"(?=x)", r"(a)\1", r"[\D]", r"[a&&b]", r"(?x) a b", r"\n", r"\h", r"\b{start}x",
                        r"[+--]", r"[[:^digit:]]", r"\p{Han}", "[я-а]", "[ -я]" * 99):
            with self.subTest(pattern=pattern), self.assertRaises(docs_grep.BadPattern):
                self.found("grep", pattern, False)

    def test_a_line_that_is_not_utf8_is_shown_by_both(self):
        """ripgrep gives such a line as base64 (`bytes`, not `text`): the document matched with an empty line."""
        path = os.path.join(os.path.dirname(self.files[0]), "latin.md")
        with open(path, "wb") as f:
            f.write(b"caf\xe9 escrow in latin-1\n")
        self.files = [path]
        for engine in ("grep", "rg"):
            with self.subTest(engine=engine):
                self.assertIn("escrow in latin-1", self.found(engine, "escrow", False)["latin.md"][0][1])

    def test_a_bad_pattern_is_refused_by_both(self):
        for engine in ("rg", "grep"):
            for pattern in ("(unclosed", "[a-"):
                with self.subTest(engine=engine, pattern=pattern), self.assertRaises(docs_grep.BadPattern):
                    self.found(engine, pattern, False)


SLOW = """#!/bin/sh
# {program} that answers at once for the check of the pattern and for a first batch, then hangs
case "$*" in *late-*) exec sleep 30 ;; esac
exec {real} "$@"
"""


class _OutOfTime(SearchEngine, unittest.TestCase):
    """The time limit runs out while the program searches (not before the first file, as with a limit of 0)."""

    def setUp(self):
        super().setUp()
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder, True)
        real = shutil.which(self.engine)
        exe(os.path.join(self.folder, "bin", self.engine), SLOW.format(program=self.engine, real=real))
        p = mock.patch.dict(os.environ, {"PATH": os.path.join(self.folder, "bin") + os.pathsep + os.environ["PATH"]})
        p.start()
        self.addCleanup(p.stop)
        self.files = []
        for name in ("first.md", "late-1.md", "late-2.md"):
            self.files.append(os.path.join(self.folder, name))
            with open(self.files[-1], "w") as f:
                f.write("escrow\n")

    def test_what_was_found_stays_and_the_rest_is_late(self):
        started = time.monotonic()
        with mock.patch.object(docs_grep, "BATCH", 1):
            found, late = docs_grep.grep_files(self.files, "escrow", False, started + 1.5)
        self.assertLess(time.monotonic() - started, 10)             # the program was stopped, not waited for
        self.assertEqual(found, {self.files[0]: [(1, "escrow")]})
        self.assertEqual(late, set(self.files[1:]))

    def test_one_text_out_of_time_is_not_a_text_without_a_match(self):
        with mock.patch.object(docs_grep, "_cmd", lambda *a: [self.engine, "late-"]):
            self.assertIsNone(docs_grep.grep_text("escrow\n", "escrow", False, time.monotonic() + 0.5))

    def test_the_answer_names_the_documents_that_were_not_searched(self):
        blocks = [{"name": "legal", "docs": self.folder}]
        with mock.patch.object(ki_core, "PROJECTS", {"legal": []}), mock.patch.object(ki_core, "HOME_PROJECTS", []), \
                mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: blocks), \
                mock.patch.object(ki_core, "KI", self.folder), mock.patch.object(docs_grep, "BATCH", 1), \
                mock.patch.object(ki_core.pg_docs, "enabled", lambda: False), \
                mock.patch.object(docs_grep, "timeout_seconds", lambda *_a: 1.5):
            ki_core._HANDLES.clear()
            out = ki_core.call_tool("docs_grep", {"pattern": "escrow", "project": "legal"}, None)
        self.assertIn("1 document match, of 1 searched; 2 not searchable", out)
        self.assertIn("not searched: the time budget ran out: qmd://ki-legal/late-1.md", out)


class RipgrepOutOfTime(_OutOfTime):
    engine = "rg"


class GrepOutOfTime(_OutOfTime):
    engine = "grep"


del _OutOfTime      # a base class: the loader must not run it


_BLANK_PDF = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
              b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n")


if __name__ == "__main__":
    unittest.main()
