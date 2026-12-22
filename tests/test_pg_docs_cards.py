#!/usr/bin/env python3
"""The add-on `docs-cards` in Postgres: the build fills a card per new or changed document with a stand-in
model (tests/fake_cards_model.py, no paid call), records failures and tries them again, keeps to its limits;
`docs_filter` lists the matching documents with line and quote, inside the caller's projects, and reports
them into the provenance ledger; with the add-on off the next docs sync empties the cards.
Skipped without a database (see _pgtest.py)."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest import mock

from _pgtest import PgCase

import ki_core
import mcp_rpc
import pg_docs

import importlib.util

from test_docs_cards import ADDON, ALPHA, BETA, FAKE, SCHEMA

import cards_build  # noqa: E402  (addons/docs-cards, on the path through test_docs_cards)

ADDONS_ON = "code-mode,tool-multicall,docs-cards"


def load_plugin():
    spec = importlib.util.spec_from_file_location("ki_plugin_docs_cards_test", os.path.join(ADDON, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Cards(PgCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stage = os.path.join(self.tmp, "stage")
        self.cards = os.path.join(self.tmp, "cards")
        os.makedirs(os.path.join(self.stage, "acme"))
        os.makedirs(os.path.join(self.stage, "other"))
        os.makedirs(self.cards)
        self.write("acme", "alpha.md", ALPHA)
        self.write("acme", "beta.md", BETA)
        self.write("acme", "broken.md", "# Broken\nSome text.\n")
        self.write("other", "alpha-secret.md", ALPHA)
        for project in ("acme", "other"):
            with open(os.path.join(self.cards, f"{project}.toml"), "w") as f:
                f.write(SCHEMA)
        self.log = os.path.join(self.tmp, "calls.log")
        env = {"KI_CARDS_DIR": self.cards, "KI_CARDS_CMD": FAKE, "FAKE_CARDS_LOG": self.log,
               "KI_ADDONS": ADDONS_ON, "KI_COLLECTION": "ki", "KI_CARDS_JOBS": "2"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        self.db.rollback()
        self.db.execute("DELETE FROM doc_collections")
        self.db.commit()
        self.sync()

    def write(self, project, name, text):
        with open(os.path.join(self.stage, project, name), "w") as f:
            f.write(text)

    def sync(self):
        pg_docs.sync_stage(self.db, self.stage, log=lambda *_: None)

    def build(self, **kw) -> dict:
        return cards_build.build(self.db, log=lambda *_: None, **kw)

    def calls(self) -> list[str]:
        try:
            with open(self.log) as f:
                out = f.read().split()
        except FileNotFoundError:
            out = []
        open(self.log, "w").close()
        return sorted(out)

    def card(self, path):
        return self.db.execute("SELECT c.status, c.attempts, c.error FROM doc_cards c JOIN doc_documents d "
                               "ON d.id = c.doc_id WHERE d.collection = 'ki-acme' AND d.path = %s", (path,)).fetchone()

    # ------------------------------------------------------------------ build
    def test_the_build_fills_checks_and_records_failures(self):
        st = self.build(projects=["acme"])
        self.assertEqual(self.calls(), ["alpha", "beta", "broken"])
        self.assertEqual((st["filled"], st["failed"]), (2, 1))
        self.assertEqual(self.card("alpha.md")[0], "ok")
        status, attempts, error = self.card("broken.md")
        self.assertEqual((status, attempts), ("failed", 1))
        self.assertIn("no JSON object", error)
        rows = {(n, s): (v, line, ver) for n, s, v, line, ver in self.db.execute(
            "SELECT v.name, v.seq, v.value, v.line, v.verified FROM doc_card_values v JOIN doc_documents d "
            "ON d.id = v.doc_id WHERE d.path = 'alpha.md' AND d.collection = 'ki-acme'")}
        self.assertEqual(rows[("governing_law", 0)], ("England and Wales", 7, True))
        self.assertEqual(rows[("parties", 1)], ("Contoso Inc", 20, True))        # line 40 corrected to 20
        self.assertEqual(rows[("audit_rights", 0)], ("yes", 11, False))           # made-up quote: unverified
        self.assertEqual(st["tokens_in"] >= 1200, True)
        self.db.rollback()

    def test_only_new_or_changed_documents_are_read_again(self):
        self.build(projects=["acme"])
        self.calls()
        self.build(projects=["acme"])
        self.assertEqual(self.calls(), ["broken"])                 # the failure is tried again, nothing else
        self.assertEqual(self.card("broken.md")[1], 2)
        self.build(projects=["acme"])
        self.assertEqual(self.calls(), ["broken"])
        self.build(projects=["acme"])
        self.assertEqual(self.calls(), [])                         # KI_CARDS_ATTEMPTS = 3: left alone
        self.write("acme", "beta.md", BETA + "\nA new line.\n")
        self.sync()
        self.build(projects=["acme"])
        self.assertEqual(self.calls(), ["beta"])
        with open(os.path.join(self.cards, "acme.toml"), "a") as f:   # a changed schema: every card again
            f.write('\n[[check]]\nname = "insurance"\nask = "A party must hold insurance."\n')
        self.build(projects=["acme"])
        self.assertEqual(self.calls(), ["alpha", "beta", "broken"])
        self.db.rollback()

    def test_a_document_that_is_gone_loses_its_card(self):
        self.build(projects=["acme"])
        os.remove(os.path.join(self.stage, "acme", "beta.md"))
        self.sync()
        self.build(projects=["acme"])
        n = self.db.execute("SELECT count(*) FROM doc_cards c JOIN doc_documents d ON d.id = c.doc_id "
                            "WHERE d.path = 'beta.md'").fetchone()[0]
        self.assertEqual(n, 0)
        self.db.rollback()

    def test_the_limits(self):
        with mock.patch.dict(os.environ, {"KI_CARDS_MAX_CALLS": "1", "KI_CARDS_JOBS": "1"}):
            st = self.build(projects=["acme"])
        self.assertEqual((st["filled"] + st["failed"], st["waiting"]), (1, 2))
        with mock.patch.dict(os.environ, {"KI_CARDS_BUDGET": "1", "KI_CARDS_JOBS": "1"}):
            st = self.build(projects=["acme"])
        self.assertEqual(st["filled"] + st["failed"], 1)            # one call, then the budget is spent
        st = self.build(projects=["acme"], dry=True)
        self.assertEqual(st["todo"], 1)
        with mock.patch.dict(os.environ, {"KI_CARDS_CMD": "", "KI_CARDS_URL": ""}):
            st = self.build(projects=["acme"])                      # no model: nothing breaks
        self.assertEqual(st["waiting"], 1)
        self.db.rollback()

    def test_a_schema_with_mistakes_builds_no_card(self):
        with open(os.path.join(self.cards, "acme.toml"), "w") as f:
            f.write('[[field]]\nname = "x"\ntype = "colour"\nask = "y"\n')
        st = self.build(projects=["acme"])
        self.assertEqual((st["schema_errors"], st["todo"]), (1, 0))
        self.assertEqual(self.calls(), [])
        self.db.rollback()

    def test_switched_off_the_next_docs_sync_empties_the_cards(self):
        self.build()
        self.assertGreater(self.db.execute("SELECT count(*) FROM doc_card_values").fetchone()[0], 0)
        self.db.rollback()
        self.sync()                                                # still on: they stay
        self.assertGreater(self.db.execute("SELECT count(*) FROM doc_cards").fetchone()[0], 0)
        self.db.rollback()
        with mock.patch.dict(os.environ, {"KI_ADDONS": "code-mode"}):
            self.sync()
        self.assertEqual(self.db.execute("SELECT count(*) FROM doc_cards").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM doc_card_values").fetchone()[0], 0)
        self.db.rollback()

    # ------------------------------------------------------------------ the tool
    def tool(self, args, allowed=None, call=None):
        plugin = load_plugin()
        patches = [mock.patch.object(ki_core, "PROJECTS", {"acme": [], "other": []}),
                   mock.patch.object(ki_core, "DOC_PROJECTS", {"acme", "other"}),
                   mock.patch.object(ki_core, "HOME_PROJECTS", []),
                   mock.patch.object(ki_core, "COLLECTION", "ki")]
        for p in patches:
            p.start()
        try:
            if call:
                return call(plugin)
            return plugin.call("docs_filter", args, allowed, ki_core)
        finally:
            for p in patches:
                p.stop()

    def test_filter_lists_every_match_with_line_and_quote(self):
        self.build()
        out = self.tool({"where": {"all": [{"field": "governing_law", "op": "contains", "value": "england"},
                                           {"check": "source_code_escrow"}]}, "project": "acme"})
        head = out.split("\n")[0]
        self.assertIn("[docs_filter: 1 documents match (governing_law contains 'england' AND has source_code_escrow)", head)
        self.assertIn("1 documents whose card failed", head)
        self.assertIn("confirm it in the document (docs_get)", out)
        self.assertIn("1. qmd://ki-acme/alpha.md  Alpha License Agreement", out)
        self.assertIn('governing_law: England and Wales  (line 7: "governed by the laws of England and Wales")', out)
        self.assertIn('source_code_escrow: yes  (section 9, line 9: "deposit the source code', out)
        self.assertNotIn("beta.md", out)

    def test_or_not_dates_numbers_and_unverified(self):
        self.build()
        q = lambda where, **kw: self.tool({"where": where, "project": "acme", **kw})  # noqa: E731
        out = q({"any": [{"field": "governing_law", "op": "eq", "value": "delaware"},
                         {"field": "fee", "op": "gte", "value": "10000"}]})
        self.assertIn("2 documents match", out)
        self.assertIn("2 documents match", q({"field": "agreement_date", "op": "gt", "value": "2001-01-01"}))
        out = q({"field": "agreement_date", "op": "lt", "value": "2015-01-01"})
        self.assertIn("alpha.md", out)
        self.assertNotIn("beta.md", out)
        out = q({"check": "source_code_escrow", "present": False})
        self.assertIn("beta.md", out)
        self.assertNotIn("alpha.md", out)
        self.assertNotIn("broken.md", out)                          # no card: not "has none"
        out = q({"not": {"field": "governing_law", "op": "in", "value": ["Delaware"]}})
        self.assertIn("alpha.md", out)
        out = q({"check": "audit_rights"}, show=["parties"])
        self.assertIn("[unverified: the quote was not found in the text]", out)
        self.assertIn("parties: Northwind Ltd", out)
        self.assertIn("0 documents match", q({"check": "audit_rights"}, verified_only=True))

    def test_a_bad_filter_is_refused_with_what_is_known(self):
        self.build()
        for where, word in (({"field": "colour", "op": "eq", "value": "x"}, "no field named 'colour'"),
                            ({"field": "governing_law", "op": "gt", "value": "x"}, "works on date and number"),
                            ({"field": "fee", "op": "like", "value": "x"}, "op 'like'"),
                            ({"all": []}, "non-empty list"),
                            ({"field": "agreement_date", "op": "gt", "value": "soon"}, "not a date"),
                            ("drop table", "a filter is an object")):
            with self.subTest(where=where):
                with self.assertRaises(ki_core.ToolError) as e:
                    self.tool({"where": where, "project": "acme"})
                self.assertIn(word, str(e.exception))

    def test_the_schema_view(self):
        self.build()
        out = self.tool({"project": "acme"})
        self.assertIn("## acme: 2 documents with a card; 1 failed, 0 not filled yet", out)
        self.assertIn("governing_law (text): The country or state", out)
        self.assertIn("most common: Delaware (1), England and Wales (1)", out)
        self.assertIn("agreement_date (date): The date the agreement was signed. -- 2 documents (2 verified); "
                      "from 2010-06-08 to 2019-03-01", out)
        self.assertIn("audit_rights: One party may inspect the other's books or records. -- 1 documents (0 verified)", out)

    def test_a_limited_caller_sees_only_its_projects(self):
        self.build()
        out = self.tool({"where": {"check": "source_code_escrow"}}, allowed={"acme"})
        self.assertIn("ki-acme/alpha.md", out)
        self.assertNotIn("other", out.split("\n", 1)[1])
        with self.assertRaises(ki_core.ToolError):
            self.tool({"where": {"check": "source_code_escrow"}, "project": "other"}, allowed={"acme"})
        out = self.tool({"where": {"check": "source_code_escrow"}})
        self.assertIn("ki-other/alpha-secret.md", out)               # a full caller sees both

    def test_the_brief_form_is_one_line_a_document(self):
        self.build()
        where = {"all": [{"field": "governing_law", "op": "contains", "value": "england"}, {"check": "source_code_escrow"}]}
        out = self.tool({"where": where, "project": "acme", "detail": False})
        self.assertIn("no second read is needed", out)
        self.assertIn('\n1. alpha: governing_law = England and Wales (verified at line 7: "governed by the laws of England '
                      'and Wales"); source_code_escrow (verified at line 9: "', out)
        self.assertNotIn("qmd://", out)
        self.assertNotIn("Alpha License Agreement", out)
        with mock.patch.dict(os.environ, {"KI_DOCS_BRIEF": "on"}):
            self.assertEqual(self.tool({"where": where, "project": "acme"}), out)
            self.assertIn("1. qmd://ki-acme/alpha.md", self.tool({"where": where, "project": "acme", "detail": True}))
        out = self.tool({"where": {"check": "audit_rights"}, "project": "acme", "detail": False})
        self.assertRegex(out, r"1\. \w+: audit_rights \(unverified")

    def test_a_card_of_an_older_text_is_never_verified(self):
        self.build()
        self.write("acme", "alpha.md", ALPHA + "\nA new last line.\n")
        self.sync()
        out = self.tool({"where": {"check": "source_code_escrow"}, "project": "acme", "detail": False})
        self.assertIn("source_code_escrow (unverified: the document changed since", out)

    def test_listed_documents_get_their_values(self):
        self.build()
        out = self.tool({"docs": ["alpha", "beta.md", "broken", "nowhere"], "show": ["governing_law"], "detail": False})
        self.assertIn("1. alpha: governing_law = England and Wales (verified at line 7", out)
        self.assertIn("2. beta: governing_law = Delaware (verified", out)
        self.assertIn("without a card in these projects (1): broken", out)
        self.assertIn("'nowhere': no document of this name", out)
        out = self.tool({"docs": ["alpha", "beta"], "where": {"field": "governing_law", "value": "Delaware"}})
        self.assertIn("1 documents match", out)
        self.assertIn("Asked and not matching (1): alpha", out)
        out = self.tool({"docs": ["alpha-secret"]}, allowed={"acme"})
        self.assertIn("'alpha-secret': no document of this name", out)

    def test_a_long_quote_keeps_its_value(self):
        import cards_query
        text = "words " * 40 + "the laws of England and Wales apply " + "more " * 40
        self.assertIn("England and Wales", cards_query.cut(text, keep="england and wales"))
        self.assertLess(len(cards_query.cut(text, keep="england and wales")), 105)
        self.assertEqual(cards_query.cut("short", keep="x"), "short")

    def test_the_answer_reports_its_documents_into_the_provenance(self):
        self.build()

        def call(plugin):
            tools = list(ki_core.TOOLS)
            with mock.patch.object(ki_core, "TOOLS", tools), \
                    mock.patch.object(ki_core, "PLUGIN_TOOLS", dict(ki_core.PLUGIN_TOOLS)), \
                    mock.patch.object(ki_core, "LEDGER_TOOLS", set(ki_core.LEDGER_TOOLS)), \
                    mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: []), \
                    mock.patch.object(ki_core, "_refresh_projects", lambda: None):
                self.assertTrue(ki_core.register_plugin_tool(plugin, plugin.TOOLS[0]))
                self.assertIn("docs_filter", ki_core.LEDGER_TOOLS)
                with mock.patch.object(ki_core, "TOOLS_BY_NAME", {t["name"]: t for t in tools}):
                    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "docs_filter", "arguments": {
                               "where": {"check": "source_code_escrow"}, "project": "acme"}}}
                    reply = mcp_rpc.handle_message(
                        msg, call=lambda n, a: ki_core.call_tool(n, a, None), instructions=lambda: "",
                        provenance=lambda text, want, ledger=None: ki_core.provenance(text, None, want, ledger))
            return reply["result"]

        res = self.tool(None, call=call)
        facts = res["_meta"]["ki/provenance"]
        self.assertEqual(facts["coverage"], "complete")
        self.assertEqual(facts["sources"], [{"project": "acme", "path": "alpha.md", "line": 9, "kind": "doc"}])

    def test_a_plugin_without_the_flag_stays_partial(self):
        class Quiet:
            TOOLS = [{"name": "quiet_tool", "inputSchema": {"type": "object"}}]
        with mock.patch.object(ki_core, "PLUGIN_TOOLS", {}), mock.patch.object(ki_core, "LEDGER_TOOLS", set()):
            self.assertTrue(ki_core.register_plugin_tool(Quiet, Quiet.TOOLS[0], tools=[]))
            self.assertNotIn("quiet_tool", ki_core.LEDGER_TOOLS)


if __name__ == "__main__":
    unittest.main()
