#!/usr/bin/env python3
"""grep: one exact search over code and documents, with modes and context (bin/grep_tool.py)."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401

import code_guard
import grep_tool
import ki_core

KEY = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\nshort\n-----END PRIVATE KEY-----"
CODE = {"app/Pay.php": "<?php\n// top\nfunction pay() {\n    return INVOICE;\n}\n// end\n",
        "app/Many.php": "INVOICE\n" * 30, "keys.txt": f"a\nINVOICE\n{KEY}\nz\n", ".env": "INVOICE=1\n"}
DOCS = {"contracts/a.md": "# Līgums A\n\nfirst\nINVOICE nr 7\nlast\n", "b.md": "# B\n\nnothing\n",
        "prices.csv": "nr,sum\nINVOICE-9,120\n"}


class Grep(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for kind, files in (("code/shop", CODE), ("docs", DOCS), ("only", DOCS)):
            for rel, text in files.items():
                p = os.path.join(tmp.name, kind, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w", encoding="utf-8") as f:
                    f.write(text)
        root = os.path.join(tmp.name, "code/shop")
        blocks = [{"name": "shop", "code": [root], "docs": os.path.join(tmp.name, "docs")},
                  {"name": "papers", "docs": os.path.join(tmp.name, "only")}]
        for patch in (mock.patch.object(ki_core, "KI", tmp.name),
                      mock.patch.object(ki_core, "PROJECTS", {"shop": [], "papers": []}),
                      mock.patch.object(ki_core, "_project_blocks", lambda: blocks),
                      mock.patch.object(ki_core, "code_roots", lambda names: {"shop": [("shop", root)]} if "shop" in names else {}),
                      mock.patch.dict(os.environ, {"KI_ADDONS": "none", "KI_DATABASE_URL": ""})):
            patch.start()
            self.addCleanup(patch.stop)

    def grep(self, allowed=None, **args):
        return ki_core.call_tool("grep", {"pattern": "INVOICE", **args}, allowed)

    def test_code_and_documents_in_one_answer(self):
        out = self.grep(project="shop")
        self.assertIn("[grep: code: 22 lines in 3 files; 2 documents match, of 3 searched", out)
        self.assertIn("=== code ===\n", out)
        self.assertIn("shop:shop/app/Pay.php:4: return INVOICE;", out)
        self.assertIn("=== docs ===\n", out)
        self.assertIn("  L4: INVOICE nr 7", out)
        self.assertNotIn(".env", out)

    def test_files_and_count(self):
        out = self.grep(project="shop", mode="files")
        self.assertIn("shop:shop/app/Many.php\n", out)
        self.assertNotIn("line", out.split("=== code ===")[1])
        out = self.grep(project="shop", mode="count", where="code")
        self.assertIn("shop:shop/app/Many.php  30 lines", out)          # content stops at 20 a file, count does not
        self.assertIn("shop:shop/app/Pay.php  1 line", out)
        self.assertIn("stopped at the limit of files", self.grep(where="code", mode="files", limit=1))

    def test_without_ripgrep(self):
        with mock.patch.object(ki_core.shutil, "which", lambda name: None):
            out = self.grep(project="shop", mode="count", where="code")
        self.assertIn("shop:shop/app/Many.php  30 lines", out)
        self.assertEqual(out.count("shop:"), 3)                         # `grep -c` names files with 0 too

    def test_context_around_a_match(self):
        out = self.grep(project="shop", where="code", context=1, glob="*.php")
        self.assertIn("shop:shop/app/Pay.php-3- function pay() {\nshop:shop/app/Pay.php:4: return INVOICE;\n"
                      "shop:shop/app/Pay.php-5- }", out)
        out = self.grep(project="papers", where="docs", context=1, glob="*.md")
        self.assertIn("  L3- first\n  L4: INVOICE nr 7\n  L5- last", out)

    def test_context_never_shows_a_private_key(self):
        out = self.grep(where="code", glob="keys.txt", context=5)
        self.assertNotIn("MIIE", out)
        self.assertNotIn("short", out)
        self.assertIn("shop/keys.txt-7- z", out)

    def test_context_lines_count_for_the_quota(self):
        with mock.patch.object(code_guard, "charge") as charge:
            self.grep(project="shop", where="code", glob="Pay.php", context=1)
        self.assertEqual([c.args[0] for c in charge.call_args_list],
                         [{"shop:shop/app/Pay.php": 1}, {"shop:shop/app/Pay.php": 2}])

    def test_the_spellings_of_other_greps(self):
        out = ki_core.call_tool("grep", {"pattern": "invoice", "-i": True, "output_mode": "files_with_matches",
                                         "head_limit": 1, "where": "code"}, None)
        self.assertIn("[grep: code: 1 file (stopped", out)
        with self.assertRaises(ki_core.ToolError):
            self.grep(mode="sorted")

    def test_documents_only(self):
        out = self.grep({"papers"})
        self.assertNotIn("code", out)
        self.assertIn("[grep: 2 documents match, of 3 searched", out)
        self.assertIn("INVOICE-9", out)

    def test_only_the_callers_projects(self):
        self.assertNotIn("shop:", self.grep({"papers"}))
        with self.assertRaises(ki_core.ToolError):
            self.grep({"papers"}, project="shop")

    def test_no_source_access_still_searches_documents(self):
        with code_guard.caller("sam", source=False):
            self.assertTrue(ki_core.tool_on("grep"))
            out = self.grep(project="shop")
            self.assertIn("code: not searched", out)
            self.assertNotIn("Pay.php", out)
            self.assertIn("INVOICE nr 7", out)
            with self.assertRaises(ki_core.ToolError):
                self.grep(where="code")

    def test_the_header_of_an_extracted_document_is_not_its_text(self):
        self.assertNotIn("orders.srt", self.grep(where="docs", project="papers"))
        folder = os.path.join(ki_core.KI, "only")
        with open(os.path.join(folder, "orders.srt"), "w") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\nhello there\n")
        self.assertIn("orders-srt.md", self.grep(pattern="hello", where="docs", project="papers"))
        for pattern in ("extracted_at", "confidence", "20[0-9]{2}-[0-9]{2}-[0-9]{2}", "Generated from"):
            self.assertNotIn("orders", self.grep(pattern=pattern, where="docs", project="papers"), pattern)

    def test_a_bad_pattern_names_this_tool(self):
        with self.assertRaises(ki_core.ToolError) as e:
            self.grep(pattern="(open")
        self.assertTrue(str(e.exception).startswith("grep: bad pattern"), e.exception)

    def test_the_list_has_grep_and_the_released_name(self):
        names = {t["name"] for t in ki_core.tools()}
        self.assertLessEqual({"grep", "code_grep"}, names)
        self.assertNotIn("docs_grep", names)
        self.assertIn("documents match", ki_core.call_tool("docs_grep", {"pattern": "INVOICE"}))
        with mock.patch.dict(os.environ, {"KI_GREP": "off"}):
            names = {t["name"] for t in ki_core.tools()}
            self.assertIn("docs_grep", names)
            self.assertNotIn("grep", names)

    def test_the_count_line_stands_on_every_page(self):
        out = self.grep(pattern=".", project="shop", page=2, page_length=1000)
        self.assertIn("[grep: code: ", out)
        self.assertIn("page 2 of", out)


class Windows(unittest.TestCase):
    def test_overlapping_places_join(self):
        got = grep_tool.windows(list("abcdefgh"), [2, 4], 1)
        self.assertEqual([(n, hit) for n, hit, _ in got], [(1, False), (2, True), (3, False), (4, True), (5, False)])


if __name__ == "__main__":
    unittest.main()
