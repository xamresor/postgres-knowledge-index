#!/usr/bin/env python3
"""What an agent's run over documents costs: brief answers, short names, a check of many documents in one call.

Why: an agent that answered 37 questions over 510 contracts read 235,000 characters of `search` answers and
191,000 of `docs_grep` in one run, most of them paths, titles and scores, and confirmed listed documents one
docs_get at a time. The settings docs_brief and docs_check (both off by default) and the argument `detail`."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import threading
import time
import unittest
from unittest import mock

from _kitest import BIN

import doc_names
import ki_core
import surface

import test_docs_grep
from test_docs_grep import _Base

BRIEF = mock.patch.dict(os.environ, {"KI_DOCS_BRIEF": "on"})
CHECK = mock.patch.dict(os.environ, {"KI_DOCS_CHECK": "on"})
NO_CHECK = mock.patch.dict(os.environ, {"KI_DOCS_CHECK": "off"})      # the default is on since 0.23.1


class ShortNames(unittest.TestCase):
    docs = [("ki-a", "deals/acme-supply-ex-10-2.md"), ("ki-a", "readme.md"), ("ki-a", "sub/readme.md"),
            ("ki-b", "deals/only.md"), ("ki-b", "notes/plan.md"), ("ki-a", "notes/plan.md"), ("ki-b", "t.txt")]

    def setUp(self):
        self.names = doc_names.Names(self.docs)

    def test_every_short_name_leads_back_to_its_document(self):
        for coll, path in self.docs:
            short = self.names.short(coll, path)
            self.assertEqual(self.names.resolve(short), f"qmd://{coll}/{path}", short)

    def test_the_shortest_that_is_unambiguous(self):
        self.assertEqual(self.names.short("ki-a", "deals/acme-supply-ex-10-2.md"), "acme-supply-ex-10-2")
        self.assertEqual(self.names.short("ki-a", "sub/readme.md"), "sub/readme")
        self.assertEqual(self.names.short("ki-a", "notes/plan.md"), "qmd://ki-a/notes/plan.md")

    def test_with_md_any_case_and_the_name_of_the_file_on_disk(self):
        want = "qmd://ki-a/deals/acme-supply-ex-10-2.md"
        for name in ("acme-supply-ex-10-2.md", "ACME-Supply-ex-10-2", "deals/acme-supply-ex-10-2", "acme_supply-ex-10.2",
                     want):
            self.assertEqual(self.names.resolve(name), want, name)
        self.assertIsNone(self.names.resolve("nothing"))
        self.assertIsNone(self.names.resolve("#abc123"))

    def test_an_ambiguous_name_lists_its_candidates(self):
        with self.assertRaises(doc_names.Ambiguous) as e:
            self.names.resolve("plan")
        self.assertIn("ki-a/notes/plan.md", str(e.exception))
        self.assertIn("ki-b/notes/plan.md", str(e.exception))

    def test_a_glob_that_matches_nothing_is_read_as_a_name(self):
        docs = [{"coll": c, "path": p} for c, p in self.docs]
        paths = lambda glob, asked=None: [d["path"] for d in doc_names.narrow(docs, glob, asked or glob)]  # noqa: E731
        self.assertEqual(paths("only"), ["deals/only.md"])
        self.assertEqual(paths("deals/**", "deals"), ["deals/acme-supply-ex-10-2.md", "deals/only.md"])
        self.assertEqual(paths("*ACME_Supply*"), ["deals/acme-supply-ex-10-2.md"])
        self.assertEqual(paths("*.txt"), ["t.txt"])
        self.assertEqual(paths("*nothing*"), [])


class Grep(_Base):
    def test_the_full_form_is_the_default(self):
        self.assertIn('qmd://ki-legal/escrow.md  3 lines  "Software escrow"', self.grep(pattern="escrow", ignore_case=True, project="legal"))

    def test_brief_names_each_document_once(self):
        full = self.grep(pattern="escrow", ignore_case=True, project="legal")
        with BRIEF:
            out = self.grep(pattern="escrow", ignore_case=True, project="legal")
            self.assertEqual(self.grep(pattern="escrow", ignore_case=True, project="legal", detail=True), full)
        self.assertEqual(self.grep(pattern="escrow", ignore_case=True, project="legal", detail=False), out)
        self.assertEqual(out.split("\n")[3:], ["escrow (3)", "keys (1)"])
        self.assertIn("[docs_grep: 2 documents match, of 4 searched", out)
        self.assertLess(len(out), len(full))

    def test_brief_lines_carry_the_short_name(self):
        out = self.grep(pattern="laws of", lines=True, detail=False)
        self.assertIn("\nriga: 1 line\n  L3: This agreement is governed by the laws of Latvia.", out)
        self.assertNotIn("qmd://", out)

    def test_the_length_of_a_line_is_a_setting(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_GREP_LINE_CHARS": "60"}):
            path = os.path.join(self.roots["legal"], "long.md")
            with open(path, "w") as f:
                f.write("word " * 50 + "needle " + "word " * 50 + "\n")
            line = self.grep(pattern="needle", lines=True).split("\n")[-1]
        self.assertIn("needle", line)
        self.assertLess(len(line), 75)

    def test_brief_reports_the_same_sources(self):
        def sources(**args):
            meta = test_docs_grep._call_meta({"pattern": "escrow", "ignore_case": True, "lines": True, "project": "legal", **args})
            facts = meta["_meta"]["ki/provenance"]
            return facts["coverage"], facts["sources"]
        self.assertEqual(sources(detail=False), sources(detail=True))

    # ---------------------------------------------------------------- many documents in one call
    def test_a_list_of_documents_gets_one_line_each(self):
        with CHECK:
            out = self.grep(pattern="escrow", ignore_case=True, docs=["escrow", "riga.md", "keys", "nowhere"])
        self.assertIn("[docs_grep: 2 of 4 listed documents match, 1 do not, 1 names not resolved", out)
        self.assertIn("- escrow: L1: # Software escrow  (also L3, L4)", out)
        self.assertIn("- riga.md: no match", out)
        self.assertIn("- keys: L3: escrow key", out)
        self.assertIn('- "nowhere": no document of this name', out)
        self.assertNotIn("AKIA", out)

    def test_a_listed_document_that_could_not_be_read_is_no_no_match(self):
        with CHECK, mock.patch.object(test_docs_grep.docs_grep, "timeout_seconds", lambda *a: -1.0):
            out = self.grep(pattern="escrow", docs=["escrow"])
        self.assertIn("1 could not be searched", out)
        self.assertIn("- escrow: not searched", out)
        self.assertNotIn("no match", out)

    def test_the_list_never_reaches_a_hidden_project(self):
        with CHECK:
            out = self.grep(allowed={"legal"}, pattern="escrow", docs=["other", "qmd://ki-hidden/other.md", "escrow"])
        self.assertIn("2 names not resolved", out)
        self.assertNotIn("may not see", out)

    def test_switched_off_the_argument_is_not_there(self):
        released = mock.patch.dict(os.environ, {"KI_GREP": "off", "KI_DOCS_CHECK": "off"})  # docs_grep is listed only without `grep`
        released.start()
        self.addCleanup(released.stop)
        tool = lambda: next(t for t in ki_core.tools() if t["name"] == "docs_grep")  # noqa: E731
        self.assertNotIn("docs", tool()["inputSchema"]["properties"])
        with self.assertRaisesRegex(ki_core.ToolError, "unknown argument 'docs'"):
            self.grep(pattern="x", docs=["escrow"])
        with CHECK:
            self.assertIn("docs", tool()["inputSchema"]["properties"])
            for bad in ([], [1], ["x"] * 201):
                with self.assertRaises(ki_core.ToolError):
                    self.grep(pattern="x", docs=bad)

    # ---------------------------------------------------------------- names in docs_get
    def test_docs_get_takes_a_name_with_a_line(self):
        asked = []
        with mock.patch.object(ki_core, "run", lambda cmd, **kw: asked.append(cmd[-1]) or
                               "qmd://ki-legal/riga.md  #abc\n---\n\n1: # Riga office\n2: \n3: This agreement"):
            out = ki_core.docs_get("riga:3", {"legal"}, {})
        self.assertEqual(asked, ["qmd://ki-legal/riga.md"])
        self.assertIn("lines 3-3 of 3", out)

    def test_docs_get_never_guesses(self):
        for proj in ("legal", "hidden"):
            with open(os.path.join(self.roots[proj], "same.md"), "w") as f:
                f.write("# Same\n")
        out = ki_core.docs_get("same", None, {})
        self.assertIn("names 2 documents: ki-hidden/same.md, ki-legal/same.md", out)
        with mock.patch.object(ki_core, "run", lambda cmd, **kw: f"{cmd[-1]}  #abc\n---\n\n1: # Same"):
            self.assertIn("1: # Same", ki_core.docs_get("same", {"legal"}, {}))     # one of them for this caller


class _Unified:
    """The same through the tool an agent sees: `grep` (bin/grep_tool.py)."""

    def ask(self, allowed=None, **args):
        return ki_core.call_tool("grep", {"pattern": "escrow", "ignore_case": True, "project": "legal", **args}, allowed)

    def test_the_full_form_is_the_default(self):
        self.assertIn("qmd://ki-legal/escrow.md: 3 lines", self.ask())
        self.assertIn('qmd://ki-legal/escrow.md  "Software escrow"', self.ask(mode="files"))

    def test_brief_in_each_mode(self):
        full = {m: self.ask(mode=m) for m in ("content", "files", "count")}
        with BRIEF:
            out = {m: self.ask(mode=m) for m in full}
            for m in full:
                self.assertEqual(self.ask(mode=m, detail=True), full[m])
        for m in full:
            self.assertEqual(self.ask(mode=m, detail=False), out[m])
            self.assertNotIn("qmd://", out[m])
            self.assertLess(len(out[m]), len(full[m]))
        self.assertIn("\nescrow: 3 lines\n  L1: # Software escrow\n", out["content"])
        self.assertEqual(out["files"].split("\n")[3:], ["escrow", "keys"])
        self.assertIn("one line per document; ", out["files"])
        self.assertEqual(out["count"].split("\n")[3:], ["escrow (3)", "keys (1)"])

    def test_brief_with_context_keeps_the_lines_around(self):
        out = self.ask(pattern="laws of", context=1, detail=False)
        self.assertIn("\nriga: 1 line\n", out)
        self.assertIn("  L3: This agreement is governed by the laws of Latvia.", out)
        self.assertIn("  L2- ", out)

    def test_a_document_that_cannot_be_read_stays_named(self):
        with mock.patch.object(test_docs_grep.docs_grep, "timeout_seconds", lambda *a: -1.0):
            out = self.ask(mode="files", detail=False)
        self.assertIn("Not searchable (4):", out)
        self.assertRegex(out, r"\n[^\n]+: escrow(\n|$)")

    def test_the_length_of_a_line(self):
        with open(os.path.join(self.roots["legal"], "long.md"), "w") as f:
            f.write("before " * 60 + "\n" + "word " * 50 + "needle " + "word " * 50 + "\n")
        self.resync()
        with mock.patch.dict(os.environ, {"KI_DOCS_GREP_LINE_CHARS": "60"}):
            lines = [x for x in self.ask(pattern="needle", context=1).split("\n") if x.startswith("  L")]
        self.assertIn("needle", lines[1])
        self.assertEqual(len(lines), 3)       # the match and one line on each side
        self.assertLess(max(map(len, lines)), 75)

    def test_a_cut_header_line_is_still_no_text(self):
        # the lines KI writes over an extracted document, longer than the window: the window hid what they are
        long = "/very/long/folder" * 30
        with open(os.path.join(self.roots["legal"], "made.md"), "w") as f:
            f.write(f'---\nextracted_from: "{long}/needle.pdf"\n---\n<!-- Generated from {"n" * 400} needle.pdf. '
                    "Do not edit: rebuild instead. -->\n\ntext\n")
        self.resync()
        self.assertIn("0 documents match", self.ask(pattern="needle"))

    def test_a_list_of_documents_gets_the_answer_of_docs_grep(self):
        names = ["escrow", "riga.md", "keys", "nowhere"]
        with CHECK:
            out = self.ask(docs=names)
            old = self.grep(pattern="escrow", ignore_case=True, project="legal", docs=names)
            self.assertEqual(self.ask(docs=names, mode="count", where="docs"), out)
            with self.assertRaisesRegex(ki_core.ToolError, "documents only"):
                self.ask(docs=names, where="code")
            for bad in ([], [1]):
                with self.assertRaisesRegex(ki_core.ToolError, "^grep: 'docs'"):
                    self.ask(docs=bad)
        self.assertEqual(out, old.replace("[docs_grep: ", "[grep: "))
        self.assertIn("- escrow: L1: # Software escrow  (also L3, L4)", out)

    def test_the_list_never_reaches_a_hidden_project(self):
        with CHECK:
            out = self.ask(allowed={"legal"}, docs=["other", "qmd://ki-hidden/other.md", "escrow"])
        self.assertIn("2 names not resolved", out)

    def test_switched_off_the_list_is_not_there(self):
        tool = lambda: next(t for t in ki_core.tools() if t["name"] == "grep")["inputSchema"]["properties"]  # noqa: E731
        with NO_CHECK:
            self.assertNotIn("docs", tool())
            self.assertIn("detail", tool())
            with self.assertRaisesRegex(ki_core.ToolError, "unknown argument 'docs'"):
                self.ask(docs=["escrow"])
        with CHECK:
            self.assertIn("docs", tool())

    def test_a_batch_takes_it(self):
        with CHECK, mock.patch.object(ki_core, "tool_on", lambda name: name not in ("code_grep", "code_read")):
            out = ki_core.call_tool("batch", {"calls": [
                {"tool": "grep", "args": {"pattern": "escrow", "docs": ["keys"]}},
                {"tool": "grep", "args": {"pattern": "laws of", "mode": "files", "detail": False}}]})
        self.assertIn("- keys: L3: escrow key", out)
        self.assertIn("\nriga", out)
        self.assertNotIn("(error", out)

    def test_brief_reports_the_same_sources(self):
        def sources(**args):
            msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "grep", "arguments": {"pattern": "escrow", "ignore_case": True, "project": "legal", **args}}}
            facts = test_docs_grep.mcp_rpc.handle_message(
                msg, call=lambda n, a: ki_core.call_tool(n, a, None), instructions=lambda: "",
                provenance=lambda text, want, ledger=None: ki_core.provenance(text, None, want, ledger)
            )["result"]["_meta"]["ki/provenance"]
            return facts["coverage"], facts["sources"]
        self.assertTrue(sources()[1])
        self.assertEqual(sources(detail=False), sources(detail=True))


class Unified(_Base, _Unified):
    def resync(self):
        ki_core._HANDLES.clear()


LONG = "Filler clause without a word that matters. " * 30
CONTRACT = "\n".join(["# Acme supply", "", "1. PARTIES", "", "This agreement is made between Acme and Beta.", "",
                      "2. DELIVERY", "", LONG, "", "9. LAW", "",
                      LONG + "This agreement is governed by the laws of Latvia. " + LONG, "",
                      "10. OTHER", ""]
                     + [f"Line {n}." for n in range(40)])


class Search(_Base):
    def setUp(self):
        super().setUp()
        with open(os.path.join(self.roots["legal"], "acme-supply.md"), "w") as f:
            f.write(CONTRACT)
        self.hits = [{"file": "ki-legal/acme-supply.md", "line": 5, "docid": "#a", "title": "Acme supply", "score": .9,
                      "snippet": "@@ -1,2 @@\nctx"},
                     {"file": "ki-legal/riga.md", "line": 1, "docid": "#b", "title": "Riga office", "score": .5,
                      "snippet": "ctx"}]
        p = mock.patch.object(ki_core, "_docs_hits", lambda args, q: ([dict(h) for h in self.hits], "", ""))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(ki_core, "DOC_PROJECTS", {"legal", "hidden"})
        p.start()
        self.addCleanup(p.stop)

    def search(self, q="Acme and Beta governed by laws", **args):
        return ki_core.call_tool("search", {"q": q, "domain": "docs", "project": "legal", "refuse": False, **args})

    def test_one_line_per_hit_and_the_passage_of_the_first(self):
        out = self.search(detail=False)
        lines = out.split("\n")
        self.assertTrue(lines[2].startswith("acme-supply:"), out)
        self.assertIn("made between Acme and Beta", out)
        self.assertIn("  13: …", out)                       # the line that holds the rest of the question
        self.assertIn("governed by the laws of Latvia", out)
        self.assertEqual(lines[-1], "riga:3 This agreement is governed by the laws of Latvia.")
        for word in ("File:", "Title:", "Score:", "Section:", "qmd://", "ctx"):
            self.assertNotIn(word, out)
        self.assertLess(len(out), 900)

    def test_a_hit_line_can_be_passed_to_docs_get(self):
        self.assertIsNotNone(ki_core._DOC_RANGE.match(self.search(detail=False).split("\n")[-1].split(" ")[0]))

    def test_the_setting_and_the_argument(self):
        full = self.search()
        self.assertIn("Score:", full)
        with BRIEF:
            self.assertEqual(self.search(), self.search(detail=False))
            self.assertEqual(self.search(detail=True), full)
            self.assertIn("Score:", self.search(explain=True))

    def test_without_text_the_snippet_of_the_search_stands_in(self):
        self.hits = [{"file": "ki-legal/gone.md", "line": 7, "docid": "#a", "title": "Gone", "score": .9,
                      "snippet": "nothing\nthe laws of Latvia"}]
        self.assertIn("qmd://ki-legal/gone.md:7 the laws of Latvia", self.search(detail=False))

    def test_a_documents_only_caller_gets_no_empty_code_half(self):
        with mock.patch.object(ki_core, "search_code", lambda *a: "(no symbol matches)"):
            self.assertIn("=== code ===", self.search(domain="both"))
            self.assertNotIn("=== code ===", self.search(domain="both", detail=False))

    def test_the_section_is_the_one_of_the_lines_shown(self):
        # the hit's line lies in one section, the matching lines in another: the Section line named the first
        self.hits = [{**self.hits[0], "line": 9}]
        out = self.search(q="Latvia", detail=True)
        self.assertIn("9. LAW", next(x for x in out.split("\n") if x.startswith("Section:")))


class OtherLetters(unittest.TestCase):
    """The lines shown of a document are chosen by the question's words: also when they hold accents."""

    def test_the_best_line_and_its_window(self):
        rows = ["# Dokuments", "radis un dis", "pirmais " * 40 + "Cenrādis ir spēkā " + "beigas " * 40]
        for q in ("cenrādis", "cenradis"):
            best, weights = ki_core._best_lines(rows, set(ki_core_words(q)))
            self.assertEqual([n for _s, n, _t in best], [3], q)
            self.assertIn("Cenrādis", ki_core._window(rows[2], weights, 160))
        cut = ki_core._window("vārds " * 60 + "cenra\u0304dis " + "vārds " * 60, weights, 160)
        self.assertIn("cenra\u0304dis", cut)


def ki_core_words(q):
    import code_search
    return code_search.query_words(q)


class Instructions(unittest.TestCase):
    """The documents text, with every tool a documents server can list: paid in each session."""

    def text(self, cards=True, exact="grep", **env):
        root = os.path.join(os.path.dirname(BIN), "addons", "docs-cards", "plugin.py")
        spec = importlib.util.spec_from_file_location("ki_plugin_docs_cards_brief", root)
        plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin)
        tools = ["search", "docs_get", exact, "batch"] + (["docs_filter", "docs_scan"] if cards else [])
        with mock.patch.dict(os.environ, {"KI_TOOLS_BY_CONTENT": "", "KI_DOCS_SCAN": "on", **env}), \
                mock.patch.object(ki_core, "PROJECTS", {"contracts": []}), \
                mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: [{"name": "contracts", "docs": "/x"}]), \
                mock.patch.object(ki_core, "PLUGIN_TOOLS", {"docs_filter": plugin, "docs_scan": plugin}), \
                mock.patch.object(ki_core, "tools", lambda projects=None: [{"name": n} for n in tools]), \
                mock.patch.object(surface, "doc_types", lambda projects: {"contracts": {"md": 490, "pdf": 20}}):
            return ki_core.instructions()

    ALL = {"KI_DOCS_INSTRUCTIONS": "cheap", "KI_DOCS_BRIEF": "on", "KI_DOCS_CHECK": "on"}

    def test_the_standard_text_is_still_there(self):
        self.assertIn("Which tool: ", self.text(KI_DOCS_INSTRUCTIONS="standard"))
        self.assertNotIn("Which tool: ", self.text())                  # the default is `cheap` since 0.23.1

    def test_the_cheap_path_comes_first_and_the_text_is_short(self):
        text = self.text(**self.ALL)
        self.assertLess(len(text), 700)       # the limit of the text without cards
        self.assertLess(len(text), len(self.text(KI_DOCS_INSTRUCTIONS="standard")))
        order = [text.index(w) for w in ("docs_filter", "docs_scan", "-> grep", "-> search", "docs_get", "batch")]
        self.assertEqual(order, sorted(order))
        self.assertIn("only for a topic no card names", text)

    def test_the_exact_search_is_the_listed_one(self):
        self.assertNotIn("docs_grep", self.text(**self.ALL))
        self.assertIn("grep with `docs`", self.text(**self.ALL))
        old = self.text(exact="docs_grep", **self.ALL)
        self.assertIn("-> docs_grep", old)
        self.assertNotIn("-> grep", old)

    def test_only_tools_that_are_there_are_named(self):
        text = self.text(cards=False, KI_DOCS_INSTRUCTIONS="cheap", KI_DOCS_CHECK="off")
        for word in ("docs_filter", "docs_scan", "`docs`"):
            self.assertNotIn(word, text)
        self.assertIn("detail: false", text)


_loader = importlib.machinery.SourceFileLoader("ki_mcp_brief_test", os.path.join(BIN, "ki-mcp"))
_spec = importlib.util.spec_from_loader("ki_mcp_brief_test", _loader)
ki_mcp = importlib.util.module_from_spec(_spec)
_loader.exec_module(ki_mcp)


class LongCalls(unittest.TestCase):
    """stdio: a call that takes minutes does not hold up the others, and says that it is at work."""

    def test_other_calls_are_answered_meanwhile_and_progress_is_sent(self):
        gate = threading.Event()

        def tool(name, args, *a, **kw):
            if name == "slow":
                ki_core.tell_progress("half way")
                gate.wait(10)
            else:
                gate.set()
            return name

        class Slow:
            LONG = ("slow",)
        msg = lambda i, name, **p: json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",  # noqa: E731
                                               "params": {"name": name, "arguments": {}, **p}})
        out = io.StringIO()
        with mock.patch.object(ki_core, "call_tool", tool), mock.patch.object(ki_core, "PLUGIN_TOOLS", {"slow": Slow}), \
                mock.patch.object(ki_mcp, "PROGRESS_EVERY", 0.0), mock.patch("sys.stdout", out):
            t0 = time.monotonic()
            ki_mcp.serve([msg(1, "slow", _meta={"progressToken": "t1"}), msg(2, "version")])
            self.assertLess(time.monotonic() - t0, 9)
        got = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual([m["id"] for m in got if "id" in m], [2, 1])
        note = next(m for m in got if m.get("method") == "notifications/progress")
        self.assertEqual((note["params"]["progressToken"], note["params"]["message"]), ("t1", "half way"))

    def test_a_batch_with_a_long_call_is_long(self):
        class Slow:
            LONG = ("slow",)
        with mock.patch.object(ki_core, "PLUGIN_TOOLS", {"slow": Slow}):
            self.assertTrue(ki_core.is_long("batch", {"calls": [{"tool": "version"}, {"tool": "slow"}]}))
            self.assertFalse(ki_core.is_long("batch", {"calls": [{"tool": "version"}]}))
            self.assertFalse(ki_core.is_long("search", {}))


if __name__ == "__main__":
    unittest.main()
