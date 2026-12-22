#!/usr/bin/env python3
"""docs_get reads a part of a document, and a docs search hit says where in the document it is.

Why: on a bench of 510 long contracts an agent with only the KI tools read whole contracts page by page
(`docs_get` gave the whole text), 5.6-10.3 million tokens a run. Now a long document comes as an outline
and its first lines; a line range or a section is read on request; a hit names its line and section."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401

import doc_parts
import ki_core

CONTRACT = ["# ACME-SUPPLY-AGREEMENT", "", "Exhibit 10.1", "", "SUPPLY AGREEMENT", "",
            "This agreement is made between Acme and Beta.", "", "RECITALS", "",
            "A. Acme makes widgets.", "", "1. Definitions", "", "Words have meanings here.", "",
            "2. Term", "", "The term is five years from the Effective Date.", "",
            "2.1 Renewal", "", "It renews for one year unless either party ends it.", "",
            "3. Payment", "", "Net thirty days."]
GUIDE = ["# Guide", "", "## Install", "", "pip install it", "", "```", "# not a heading", "```", "",
         "## Configure", "", "### Ports", "", "Port 80.", "", "## Run", "", "Start it."]


class Headings(unittest.TestCase):
    def test_markdown_headings_and_no_fence(self):
        self.assertEqual(doc_parts.headings(GUIDE),
                         [(1, 1, "Guide"), (3, 2, "Install"), (11, 2, "Configure"), (13, 3, "Ports"), (17, 2, "Run")])

    def test_plain_headings_of_a_contract(self):
        texts = [t for _n, _l, t in doc_parts.headings(CONTRACT)]
        self.assertEqual(texts, ["ACME-SUPPLY-AGREEMENT", "Exhibit 10.1", "SUPPLY AGREEMENT", "RECITALS", "1. Definitions",
                                 "2. Term", "2.1 Renewal", "3. Payment"])
        self.assertNotIn("This agreement is made between Acme and Beta.", texts)

    def test_section_at_a_line(self):
        path, first, last = doc_parts.section_at(CONTRACT, 23)
        self.assertEqual(path, ["2. Term", "2.1 Renewal"])
        self.assertEqual((first, last), (21, 23))
        path, first, last = doc_parts.section_at(GUIDE, 15)
        self.assertEqual((path, first, last), (["Configure", "Ports"], 13, 15))
        self.assertIsNone(doc_parts.section_at(GUIDE, 1))       # the title only

    def test_find_section_by_text_or_path(self):
        self.assertEqual(doc_parts.find_section(CONTRACT, "2. term")[1:], (17, 23))
        self.assertEqual(doc_parts.find_section(CONTRACT, "2. Term › 2.1 Renewal")[1:], (21, 23))
        self.assertEqual(doc_parts.find_section(GUIDE, "Configure")[1:], (11, 15))
        self.assertEqual(doc_parts.find_section(GUIDE, "port")[1:], (13, 15))     # a prefix
        self.assertIsNone(doc_parts.find_section(GUIDE, "Deploy"))


class DocsGetParts(unittest.TestCase):
    """The file backend with no text in the index: docs_get reads the file from disk."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "contract.md")
        body = CONTRACT + [f"Filler line {n} with some words to make the document long." for n in range(300)]
        with open(self.path, "w") as f:
            f.write("\n".join(body) + "\n")
        self.short = os.path.join(tmp.name, "short.md")
        with open(self.short, "w") as f:
            f.write("\n".join(GUIDE) + "\n")
        stored = ("qmd://ki-api/{name}  #abc\n---\n\n(the server keeps no document text: the add-on "
                  "`docs-text` is off. Read the file in your own checkout: ki-api/{name}.)")
        files = {"contract.md": self.path, "short.md": self.short}
        for p in (mock.patch.object(ki_core.pg_docs, "enabled", return_value=True),
                  mock.patch.object(ki_core.pg_docs, "conn"),
                  mock.patch.object(ki_core.pg_docs, "get",
                                    side_effect=lambda db, spec, cwd=None, may_read=None: stored.format(name=spec.rsplit("/", 1)[-1])),
                  mock.patch.object(ki_core, "_doc_file", side_effect=lambda coll, rel: files.get(rel))):
            p.start()
            self.addCleanup(p.stop)

    def get(self, **args):
        path = args.pop("path", "qmd://ki-api/contract.md")
        return ki_core.docs_get(path, None, args)

    def test_a_long_document_comes_as_an_outline(self):
        out = self.get()
        self.assertIn("File: " + self.path, out)
        self.assertIn("327 lines", out)
        self.assertIn("17: 2. Term", out)          # outline entry: line and heading
        self.assertIn("  21: 2.1 Renewal", out)     # deeper, indented
        self.assertIn("1: # ACME-SUPPLY-AGREEMENT", out)   # the first lines
        self.assertIn("section=", out)              # how to ask for a part
        self.assertNotIn("Filler line 299", out)
        self.assertLess(len(out), 4000)

    def test_a_short_document_comes_whole(self):
        out = self.get(path="qmd://ki-api/short.md")
        self.assertIn("19: Start it.", out)
        self.assertNotIn("section=", out)

    def test_whole_and_the_setting_bring_the_old_answer(self):
        self.assertIn("327: Filler line 299", self.get(whole=True))
        with mock.patch.dict(os.environ, {"KI_DOCS_WHOLE_CHARS": "0"}):
            self.assertIn("327: Filler line 299", self.get())
        with mock.patch.dict(os.environ, {"KI_DOCS_WHOLE_CHARS": "100000"}):
            self.assertIn("327: Filler line 299", self.get())

    def test_a_line_range(self):
        out = self.get(line=17, lines=3)
        self.assertIn("lines 17-19 of 327", out)
        self.assertIn("17: 2. Term", out)
        self.assertIn("19: The term is five years", out)
        self.assertNotIn("21: 2.1 Renewal", out)
        self.assertIn("(more below: line 20)", out)

    def test_a_default_read_stops_at_the_character_budget(self):
        # a contract converted to text has a paragraph per line: 40 lines were up to 26,000 characters
        with mock.patch.dict(os.environ, {"KI_DOCS_PART_CHARS": "1000"}):
            out = self.get(line=28)
            asked = self.get(line=28, lines=40)
            section = self.get(section="3. Payment")
        self.assertIn("28: Filler line 0 ", out)
        self.assertLess(len(out), 1400)
        self.assertRegex(out, r"\(more below: line \d+\)")
        self.assertIn("67: Filler line 39 ", asked)          # lines asked for: no budget
        self.assertLess(len(section), 1400)
        self.assertIn("the section ends at line 327", section)

    def test_a_line_in_the_path_as_a_hit_writes_it(self):
        out = self.get(path="qmd://ki-api/contract.md:19", lines=1)
        self.assertIn("19: The term is five years", out)
        self.assertNotIn("17: 2. Term", out)
        out = self.get(path="qmd://ki-api/contract.md:17-19")
        self.assertIn("lines 17-19 of 327", out)

    def test_a_section(self):
        out = self.get(section="2. Term")
        self.assertIn("2. Term", out)
        self.assertIn("23: It renews for one year", out)
        self.assertNotIn("25: 3. Payment", out)
        out = self.get(section="RECITALS")
        self.assertIn("11: A. Acme makes widgets.", out)
        self.assertNotIn("13: 1. Definitions", out)

    def test_an_unknown_section_lists_the_headings(self):
        out = self.get(section="Warranty")
        self.assertIn("no section", out)
        self.assertIn("25: 3. Payment", out)


class DocsGetFromQmd(unittest.TestCase):
    """The file backend with qmd: `qmd get` answers the whole numbered text, docs_get cuts the part."""

    def test_a_part_of_qmd_s_answer(self):
        body = "\n".join(f"{n}: {t}" for n, t in enumerate(GUIDE, 1))
        answer = f"qmd://ki-api/guide.md  #abc\nFolder Context: the api docs\n---\n\n{body}"
        with mock.patch.object(ki_core.pg_docs, "enabled", return_value=False), \
                mock.patch.object(ki_core, "run", return_value=answer) as run:
            out = ki_core.docs_get("qmd://ki-api/guide.md:13", None, {"lines": 3})
            whole = ki_core.docs_get("qmd://ki-api/guide.md", None, {})
        self.assertEqual(run.call_args.args[0], ["qmd", "get", "qmd://ki-api/guide.md"])
        self.assertIn("Folder Context: the api docs", out)
        self.assertIn("13: ### Ports\n14: \n15: Port 80.", out)
        self.assertNotIn("17: ## Run", out)
        self.assertEqual(whole, answer)          # a short document: the answer as qmd gave it


class SearchHitsSayWhere(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "contract.md")
        with open(self.path, "w") as f:
            f.write("\n".join(CONTRACT) + "\n")
        p = mock.patch.object(ki_core, "_doc_file", side_effect=lambda coll, rel: self.path)
        p.start()
        self.addCleanup(p.stop)

    def test_hit_without_a_line_gets_the_best_line_and_its_section(self):
        hits = "qmd://ki-api/contract.md:1 #abc\nTitle: ACME\nScore:  100%\n\n"
        out = ki_core._doc_paths(hits, "renews one year")
        self.assertIn("qmd://ki-api/contract.md:23 #abc", out)
        self.assertIn("Section: 2. Term › 2.1 Renewal (lines 21-23)", out)

    def test_hit_with_a_line_keeps_it(self):
        hits = "qmd://ki-api/contract.md:19 #abc\nTitle: ACME\nScore:  100%\n\n"
        out = ki_core._doc_paths(hits, "renews one year")
        self.assertIn("qmd://ki-api/contract.md:19 #abc", out)
        self.assertIn("Section: 2. Term (lines 17-23)", out)

    def test_a_section_that_is_most_of_a_long_document_is_not_named(self):
        with open(self.path, "w") as f:
            f.write("\n".join(["# T", "", "AGREEMENT", ""] + [f"clause {n} text" for n in range(60)]) + "\n")
        out = ki_core._doc_paths("qmd://ki-api/contract.md:30 #abc\nTitle: T\n", "clause")
        self.assertNotIn("Section:", out)

    def test_the_setting_turns_the_section_line_off(self):
        hits = "qmd://ki-api/contract.md:19 #abc\nTitle: ACME\nScore:  100%\n\n"
        with mock.patch.dict(os.environ, {"KI_DOCS_HIT_SECTION": "off"}):
            self.assertNotIn("Section:", ki_core._doc_paths(hits, "renews"))

    def test_a_vector_chunk_position_becomes_the_line(self):
        text = "\n".join(CONTRACT) + "\n"
        hit = {"file": "ki-api/contract.md", "line": 1, "chunkPos": text.index("It renews")}
        ki_core._locate_hits([hit])
        self.assertEqual(hit["line"], 23)
        self.assertNotIn("chunkPos", hit)


class ChunkPositionReachesTheHit(unittest.TestCase):
    """Postgres, add-on docs-text off: a hit has no text, but the vector chunk that found it has a position."""

    def test_fusion_keeps_the_chunk_position_of_the_vector_list(self):
        fused = ki_core.pg_docs.rrf([[{"file": "qmd://c/a.md"}], [{"file": "qmd://c/a.md", "chunkPos": 120}]], [2.0, 1.0])
        self.assertEqual(fused[0]["chunkPos"], 120)

    def test_a_hit_without_text_carries_it(self):
        hit = ki_core.pg_docs._hit_without_text({"displayPath": "c/a.md", "title": "A", "hash": "ab" * 32,
                                                 "chunkPos": 120}, 1, False, {})
        self.assertEqual((hit["line"], hit["chunkPos"]), (1, 120))


class ToolText(unittest.TestCase):
    def test_docs_get_schema_names_the_cheap_path(self):
        tool = ki_core.TOOLS_BY_NAME["docs_get"]
        props = tool["inputSchema"]["properties"]
        for key in ("path", "line", "lines", "section", "whole"):
            self.assertIn(key, props)
        self.assertIn("section", tool["description"])
        self.assertIn("docs_get", ki_core.TOOLS_BY_NAME["search"]["description"])


if __name__ == "__main__":
    unittest.main()
