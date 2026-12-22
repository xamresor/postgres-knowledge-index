#!/usr/bin/env python3
"""The tool `docs_scan` of the add-on `docs-cards` in Postgres: a topic no card schema names, checked
document by document by a stand-in model (tests/fake_scan_model.py, no paid call). Candidates come from
each search (vectors, the caller's hints, the model's patterns); verified and unverified quotes; a limit
stops a pass and `continue` goes on; a pass of a restarted server reads as lost; a changed document is
judged again; a caller sees only its projects; a dry run judges nothing; the answer reports its documents
into the provenance; docs_filter combines a topic with card fields. Skipped without a database."""
from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from _pgtest import PgCase

import ki_core
import mcp_rpc
import pg_docs

from test_docs_cards import ALPHA, BETA, SCHEMA, FAKE as FAKE_CARDS
from test_pg_docs_cards import load_plugin

import cards_scan  # noqa: E402  (addons/docs-cards, on the path through test_docs_cards)

ADDONS_ON = "code-mode,tool-multicall,docs-cards"
FAKE = f"{os.sys.executable} {os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fake_scan_model.py')}"
HINT = r"most\s+favou?red"
DEFINITION = "A party gets terms at least as good as those given to any third party."

DOCS = {
    "hint-yes.md": "# Hint\nThe parties agree.\n\nThe Supplier grants most favored customer pricing. MARK-YES\n",
    "pattern-yes.md": "# Pattern\nIntro.\n\nThe Buyer always gets the best price offered to anyone. MARK-YES\nEnd.\n",
    "vector-yes.md": "# Vector\nNo other sponsor shall receive any benefit of greater value. MARK-YES\n",
    "madeup.md": "# Made up\nThe Licensee is most favored here. MARK-MADEUP\n",
    "unsure.md": "# Unsure\nThe most favored terms of Exhibit [***] MARK-UNSURE\n",
    "failing.md": "# Failing\nThe most favored rule. MARK-FAIL\n",
    "negative.md": "# Negative\nNothing here is most favored in any sense.\n",
    "plain.md": "# Plain\nNothing about it at all.\n",
}


class FakeEmbedder:
    model = "fake-embed"

    def embed_queries(self, queries):
        return [[1.0] + [0.0] * 767 for _ in queries]


class Scan(PgCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stage = os.path.join(self.tmp, "stage")
        self.cards = os.path.join(self.tmp, "cards")
        for p in ("acme", "other"):
            os.makedirs(os.path.join(self.stage, p))
        os.makedirs(self.cards)
        for name, text in DOCS.items():
            self.write("acme", name, text)
        self.write("other", "secret.md", "# Secret\nThe Licensor is most favored. MARK-YES\n")
        self.log = os.path.join(self.tmp, "calls.log")
        env = {"KI_CARDS_DIR": self.cards, "KI_CARDS_CMD": FAKE, "FAKE_SCAN_LOG": self.log,
               "KI_ADDONS": ADDONS_ON, "KI_COLLECTION": "ki", "KI_SCAN_JOBS": "2", "KI_SCAN_VEC_K": "1",
               "KI_SCAN_WAIT": "30", "KI_EMBED_URL": "", "KI_DOCS_SCAN": "on"}
        p = mock.patch.dict(os.environ, env)
        p.start()
        self.addCleanup(p.stop)
        e = mock.patch.object(pg_docs, "embedder", lambda: FakeEmbedder())
        e.start()
        self.addCleanup(e.stop)
        self.db.rollback()
        self.db.execute("DELETE FROM doc_scan_jobs")
        self.db.execute("DELETE FROM doc_topics")
        self.db.execute("DELETE FROM doc_collections")
        self.db.commit()
        self.sync()

    def write(self, project, name, text):
        with open(os.path.join(self.stage, project, name), "w") as f:
            f.write(text)

    def sync(self):
        pg_docs.sync_stage(self.db, self.stage, log=lambda *_: None)
        # one chunk vector per document: the vector query hits only vector-yes.md (KI_SCAN_VEC_K=1)
        self.db.execute("DELETE FROM doc_chunks")
        for h, path in self.db.execute("SELECT hash, path FROM doc_documents WHERE active").fetchall():
            v = [1.0 if path == "vector-yes.md" else 0.0] + [0.0] * 766 + [0.0 if path == "vector-yes.md" else 1.0]
            self.db.execute("INSERT INTO doc_chunks (hash, seq, pos, model, embedding) VALUES (%s, 0, 0, %s, %s) "
                            "ON CONFLICT DO NOTHING", (h, FakeEmbedder.model, "[" + ",".join(map(str, v)) + "]"))
        self.db.commit()

    def calls(self) -> list[str]:
        try:
            with open(self.log) as f:
                out = f.read().split()
        except FileNotFoundError:
            out = []
        open(self.log, "w").close()
        return sorted(out)

    @contextlib.contextmanager
    def server(self):
        """The core as a server with the projects acme and other holds it (a pass runs in its thread)."""
        blocks = [{"name": p, "docs": os.path.join(self.stage, p)} for p in ("acme", "other")]
        with mock.patch.object(ki_core, "PROJECTS", {"acme": [], "other": []}), \
                mock.patch.object(ki_core, "DOC_PROJECTS", {"acme", "other"}), \
                mock.patch.object(ki_core, "HOME_PROJECTS", []), \
                mock.patch.object(ki_core, "COLLECTION", "ki"), \
                mock.patch.object(ki_core, "_project_blocks", lambda cfg=None: blocks):
            yield

    def scan(self, allowed=None, call=None, **args):
        args = {"topic": "most favored nation", "project": "acme", **args}
        plugin = load_plugin()
        with self.server():
            if call:
                return call(plugin)
            return plugin.call("docs_scan", args, allowed, ki_core)

    def first(self, **kw):
        return self.scan(definition=DEFINITION, hints=[HINT], **kw)

    def verdicts(self) -> dict:
        return {path: (v, legs, ver) for path, v, legs, ver in self.db.execute(
            "SELECT d.path, t.verdict, t.legs, t.verified FROM doc_topic_docs t JOIN doc_documents d ON d.id = t.doc_id "
            "JOIN doc_topics p ON p.id = t.topic_id WHERE p.project = 'acme'").fetchall()}

    # ------------------------------------------------------------------ a whole pass
    def test_each_search_finds_its_candidates_and_the_model_judges_them(self):
        out = self.first()
        self.db.rollback()
        head = out.split("\n")[0]
        self.assertIn("[docs_scan: 4 documents say yes to 'most_favored_nation' (3 with a quote found in the text, "
                      "1 unverified); 1 no, 1 unsure, 1 not judged; 8 documents in scope", head)
        v = self.verdicts()
        self.assertEqual(v["hint-yes.md"][0], "yes")
        self.assertIn("hint0", v["hint-yes.md"][1])                 # the caller's hint
        self.assertEqual(v["pattern-yes.md"][:2], ("yes", ["pat0"]))  # the model's pattern only
        self.assertEqual(v["vector-yes.md"][:2], ("yes", ["vec0", "vec1", "vec2"]))  # the vectors only
        self.assertEqual(v["madeup.md"], ("yes", ["hint0"], False))
        self.assertEqual(v["unsure.md"][0], "unsure")
        self.assertEqual(v["failing.md"][0], "failed")
        self.assertEqual(v["negative.md"][0], "no")
        self.assertNotIn("plain.md", v)                              # no search found it
        self.assertIn('qmd://ki-acme/pattern-yes.md  Pattern\n   line 4: "The Buyer always gets the best price', out)
        self.assertIn("madeup.md  Made up\n   line 2: \"terms no worse than any licensee gets\"  "
                      "[unverified: the quote was not found in the text]", out)
        self.assertIn("paraphrase: No other sponsor shall receive any benefit of greater value.", out)
        self.assertIn("pattern not used: ((unclosed", out)
        self.assertIn("the model call failed (1):\n  qmd://ki-acme/failing.md", out)
        self.assertIn("`continue: true`", out)
        self.assertNotIn("secret.md", out)
        self.assertEqual(self.calls(), ["EXPAND", "failing", "hint-yes", "madeup", "negative", "pattern-yes",
                                        "unsure", "vector-yes"])

    def test_the_same_topic_asked_again_costs_no_call(self):
        self.first()
        self.calls()
        out = self.scan()
        self.assertEqual(self.calls(), [])
        self.assertIn("4 documents say yes", out)
        out = self.scan(show_no=True)
        self.assertIn("No: 1 candidates judged no (listed below)\n  qmd://ki-acme/negative.md", out)
        self.assertEqual(self.calls(), [])

    def test_a_changed_or_new_document_is_judged_again_alone(self):
        self.first()
        self.calls()
        self.write("acme", "negative.md", "# Negative\nNow the Buyer is most favored. MARK-YES\n")
        self.write("acme", "new.md", "# New\nThe most favored clause. MARK-YES\n")
        self.sync()
        out = self.scan()
        self.assertEqual(self.calls(), ["failing", "negative", "new"])   # no new expansion; the failure is tried again
        self.assertIn("6 documents say yes", out)
        self.db.rollback()

    def test_a_new_definition_judges_everything_again(self):
        self.first()
        self.calls()
        out = self.scan(definition="A party gets the lowest price it gives to anyone.", dry_run=True)
        self.assertIn("a new definition", out)
        self.assertEqual(self.calls(), ["EXPAND"])
        out = self.scan()                     # the plain call after the dry run judges, though a pass is done
        self.assertEqual(len(self.calls()), 7)
        self.assertIn("4 documents say yes", out)

    def test_a_limit_stops_the_pass_and_continue_goes_on(self):
        with mock.patch.dict(os.environ, {"KI_SCAN_MAX_CALLS": "3", "KI_SCAN_JOBS": "1"}):
            out = self.first()
        self.assertIn("stopped: KI_SCAN_MAX_CALLS=3 model calls reached", out)
        self.assertIn("not reached (a limit stopped the pass) (5):", out)
        self.assertIn("To go on: the same call with `continue: true`", out)
        self.assertEqual(len(self.calls()), 3)
        self.scan()                                                   # asking again does not spend
        self.assertEqual(self.calls(), [])
        left = self.db.execute("SELECT count(*) FROM doc_topic_docs WHERE verdict IN ('pending', 'failed')").fetchone()[0]
        self.db.rollback()
        out = self.scan(**{"continue": True})
        calls = self.calls()
        self.assertEqual((len(calls), "EXPAND" in calls), (left, False))
        self.assertIn("4 documents say yes", out)
        with mock.patch.dict(os.environ, {"KI_SCAN_BUDGET": "1"}):
            self.scan(definition="Another definition, every document again.")
        self.assertEqual(len(self.calls()), 1)                       # the expansion spent the budget

    def test_a_dry_run_counts_and_judges_nothing(self):
        out = self.first(dry_run=True)
        self.assertIn("[docs_scan dry run: 7 candidates of 8 documents for 'most_favored_nation'; 7 need a verdict: "
                      "about 7 model calls and", out)
        self.assertIn("Candidates by search: hint0 5, pat0 1, vec0 1, vec1 1, vec2 1", out)
        self.assertEqual(self.calls(), ["EXPAND"])
        self.db.rollback()
        self.assertEqual({v for v, _l, _ver in self.verdicts().values()}, {"pending"})
        self.db.rollback()
        with mock.patch.dict(os.environ, {"KI_CARDS_CMD": "", "KI_CARDS_URL": ""}):
            out = self.scan(topic="other topic", definition=DEFINITION, hints=[HINT], dry_run=True)
        self.assertIn("no model: the definition and the hints are searched", out)
        out = self.scan()                                            # after a dry run the plain call judges
        self.assertIn("4 documents say yes", out)
        self.assertNotIn("EXPAND", self.calls())
        with mock.patch.dict(os.environ, {"KI_CARDS_CMD": "", "KI_CARDS_URL": ""}):
            with self.assertRaises(ki_core.ToolError) as e:
                self.scan(topic="other topic")
        self.assertIn("no model", str(e.exception))

    def test_a_long_pass_answers_its_progress_then_the_result(self):
        with self.server(), mock.patch.dict(os.environ, {"FAKE_SCAN_SLEEP": "0.6", "KI_SCAN_JOBS": "1",
                                                          "KI_SCAN_WAIT": "0"}):
            out = self.first()
            self.assertIn("is running", out)
            self.assertRegex(out, r"Do not poll: call docs_scan again with the same topic ONCE, in about \d+ seconds")
            out = self.scan()
            self.assertIn("is running", out)
            for t in list(cards_scan._THREADS.values()):
                t.join(60)
        out = self.scan()
        self.assertIn("4 documents say yes", out)

    def test_a_second_call_waits_for_the_running_pass(self):
        told = []
        token = ki_core.PROGRESS.set(told.append)
        self.addCleanup(ki_core.PROGRESS.reset, token)
        with self.server(), mock.patch.dict(os.environ, {"FAKE_SCAN_SLEEP": "0.4", "KI_SCAN_JOBS": "1"}):
            with mock.patch.dict(os.environ, {"KI_SCAN_WAIT": "0"}):
                self.assertIn("is running", self.first())
            out = self.scan()                                        # KI_SCAN_WAIT is 30 here
        self.assertIn("4 documents say yes", out)
        self.assertEqual(self.db.execute("SELECT count(*) FROM doc_scan_jobs").fetchone()[0], 1)
        self.assertTrue(any("documents judged" in x for x in told), told)

    def test_when_to_call_again_follows_the_pace(self):
        job = {"phase": "judge", "took": 60, "counts": {"judged": 20, "failed": 0, "judge": 100}}
        self.assertEqual(cards_scan.again_in(job), 245)
        self.assertEqual(cards_scan.again_in({**job, "phase": "candidates"}), 120)
        self.assertEqual(cards_scan.again_in({**job, "counts": {"judged": 99, "judge": 100}}), 15)

    def test_the_wait_may_be_longer_than_a_pass(self):
        with mock.patch.dict(os.environ, {"KI_SCAN_WAIT": "600"}):
            self.assertEqual(cards_scan.wait_seconds(), 600)

    def test_the_brief_result(self):
        full = self.first()
        out = self.scan(detail=False)
        self.assertEqual(out.split("\n")[0], full.split("\n")[0])      # the same counts
        self.assertRegex(out, r"\n1\. hint-yes: verified at line 4: \"")
        self.assertRegex(out, r"madeup: unverified")
        self.assertRegex(out, r"Unsure \(1\)[^\n]*\n- unsure: ")
        self.assertIn("  failing", out)                               # what was not judged stays named
        for word in ("qmd://", "paraphrase:", "Judged by:", "Definition:"):
            self.assertNotIn(word, out)
        self.assertLess(len(out), len(full) * 0.7)

    def test_brief_answers_leave_the_candidates_of_a_pass_alone(self):
        # the pass reads the rows of docs_grep: with short names it found no document by text at all
        with mock.patch.dict(os.environ, {"KI_DOCS_BRIEF": "on"}):
            self.first()
        self.db.rollback()
        self.assertIn("hint", str(self.verdicts()["hint-yes.md"][1]))
        self.assertIn("pat0", self.verdicts()["pattern-yes.md"][1])

    def test_path_takes_a_document_name(self):
        out = self.first(path="hint-yes")
        self.assertIn("1 documents in scope", out)

    def test_a_pass_of_a_restarted_server_reads_as_lost(self):
        with mock.patch.dict(os.environ, {"KI_SCAN_MAX_CALLS": "2", "KI_SCAN_JOBS": "1"}):
            self.first()
        self.calls()
        job = self.db.execute("SELECT max(id) FROM doc_scan_jobs").fetchone()[0]
        self.db.execute("UPDATE doc_scan_jobs SET status = 'running', owner = 'elsewhere:1' WHERE id = %s", (job,))
        self.db.commit()
        out = self.scan()                                            # alive elsewhere: its progress
        self.assertIn(f"pass {job} of 'most_favored_nation' is running", out)
        self.db.execute("UPDATE doc_scan_jobs SET beat_at = now() - interval '10 minutes' WHERE id = %s", (job,))
        self.db.commit()
        out = self.scan()
        self.assertIn(f"Last pass {job}: lost: no sign of life", out)
        self.assertIn("`continue: true`", out)
        self.assertEqual(self.calls(), [])
        self.db.execute("UPDATE doc_scan_jobs SET status = 'running', owner = %s WHERE id = %s",
                        (cards_scan.OWNER, job))
        self.db.commit()
        out = self.scan()                                            # this server, no thread: lost at once
        self.assertIn("lost", out)
        out = self.scan(**{"continue": True})
        self.assertIn("4 documents say yes", out)

    # ------------------------------------------------------------------ access, provenance, docs_filter
    def test_a_caller_sees_only_its_projects(self):
        self.scan(project="acme,other", definition=DEFINITION, hints=[HINT])
        out = self.scan(project="acme,other")
        self.assertIn("ki-other/secret.md", out)
        out = self.scan(allowed={"acme"}, project="")
        self.assertNotIn("secret", out)
        with self.assertRaises(ki_core.ToolError):
            self.scan(allowed={"acme"}, project="other")

    def test_the_answer_reports_its_documents_into_the_provenance(self):
        self.first()

        def call(plugin):
            tools = list(ki_core.TOOLS)
            with mock.patch.object(ki_core, "TOOLS", tools), \
                    mock.patch.object(ki_core, "PLUGIN_TOOLS", dict(ki_core.PLUGIN_TOOLS)), \
                    mock.patch.object(ki_core, "LEDGER_TOOLS", set(ki_core.LEDGER_TOOLS)), \
                    mock.patch.object(ki_core, "_refresh_projects", lambda: None):
                for t in plugin.TOOLS:
                    ki_core.register_plugin_tool(plugin, t)
                self.assertIn("docs_scan", ki_core.LEDGER_TOOLS)
                with mock.patch.object(ki_core, "TOOLS_BY_NAME", {t["name"]: t for t in tools}):
                    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "docs_scan", "arguments": {"topic": "most favored nation",
                                                                         "project": "acme"}}}
                    reply = mcp_rpc.handle_message(
                        msg, call=lambda n, a: ki_core.call_tool(n, a, None), instructions=lambda: "",
                        provenance=lambda text, want, ledger=None: ki_core.provenance(text, None, want, ledger))
            return reply["result"]

        res = self.scan(call=call)
        facts = res["_meta"]["ki/provenance"]
        self.assertEqual(facts["coverage"], "complete")
        paths = {s["path"] for s in facts["sources"]}
        self.assertTrue({"hint-yes.md", "pattern-yes.md", "vector-yes.md", "madeup.md", "unsure.md",
                         "failing.md"} <= paths)
        self.assertIn({"project": "acme", "path": "hint-yes.md", "line": 4, "kind": "doc"}, facts["sources"])

    def test_docs_filter_combines_a_topic_with_card_fields(self):
        self.write("acme", "alpha.md", ALPHA + "\nThe Licensor gives the most favored rate. MARK-YES\n")
        self.write("acme", "beta.md", BETA + "\nThe most favored nation rule does not apply.\n")
        with open(os.path.join(self.cards, "acme.toml"), "w") as f:
            f.write(SCHEMA)
        self.sync()
        import cards_build
        with mock.patch.dict(os.environ, {"KI_CARDS_CMD": FAKE_CARDS}):
            cards_build.build(self.db, log=lambda *_: None, projects=["acme"])
        self.first()

        def flt(plugin, where):
            return plugin.call("docs_filter", {"where": where, "project": "acme"}, None, ki_core)

        out = self.scan(call=lambda pl: flt(pl, {"all": [{"topic": "most_favored_nation"},
                                                         {"field": "governing_law", "op": "contains",
                                                          "value": "england"}]}))
        self.assertIn("1 documents match (topic most_favored_nation AND governing_law contains 'england')", out)
        self.assertIn("alpha.md", out)
        self.assertIn("most_favored_nation: yes  (line ", out)
        out = self.scan(call=lambda pl: flt(pl, {"topic": "most_favored_nation", "present": False}))
        self.assertIn("beta.md", out)
        with self.assertRaises(ki_core.ToolError):
            self.scan(call=lambda pl: flt(pl, {"topic": "nothing_like_it"}))
        out = self.scan(call=lambda pl: pl.call("docs_filter", {"project": "acme"}, None, ki_core))
        self.assertIn("Topics of docs_scan", out)
        with mock.patch.dict(os.environ, {"KI_DOCS_SCAN": "off"}):      # the filter goes on; no text names the tool
            out = self.scan(call=lambda pl: pl.call("docs_filter", {"project": "acme"}, None, ki_core))
            self.assertIn("Topics judged before (filter: ", out)
            out += self.scan(call=lambda pl: flt(pl, {"topic": "most_favored_nation"}))
            self.assertIn("alpha.md", out)
            with self.assertRaises(ki_core.ToolError) as e:
                self.scan(call=lambda pl: flt(pl, {"topic": "nothing_like_it"}))
            self.assertNotIn("docs_scan", out + str(e.exception))

    def test_the_setting_off_starts_nothing_and_keeps_what_was_judged(self):
        self.assertIn("4 documents say yes", self.first())
        kept = "SELECT count(*) FROM doc_topic_docs WHERE verdict = 'yes'"
        before = self.db.execute(kept).fetchone()[0]
        self.db.rollback()
        self.calls()
        with mock.patch.dict(os.environ, {"KI_DOCS_SCAN": "off"}):
            for args in ({}, {"topic": "another topic", "definition": DEFINITION}, {"dry_run": True}, {"cancel": True}):
                with self.assertRaisesRegex(ki_core.ToolError, "KI_DOCS_SCAN=on"):
                    self.scan(**args)
            self.assertEqual(self.calls(), [])                    # no model call, also not for the comparison
            self.assertEqual(self.db.execute("SELECT count(*) FROM doc_scan_jobs").fetchone()[0], 1)
            self.db.rollback()
            pg_docs.sync_stage(self.db, self.stage, log=lambda *_: None)       # the next build keeps them too
        self.assertEqual(self.db.execute(kept).fetchone()[0], before)
        self.db.rollback()
        self.assertIn("4 documents say yes", self.scan())
        self.assertEqual(self.calls(), [])                        # on again: answered from what was kept

    def test_the_setting_off_ends_a_running_pass(self):
        with self.server(), mock.patch.dict(os.environ, {"FAKE_SCAN_SLEEP": "0.6", "KI_SCAN_JOBS": "1",
                                                          "KI_SCAN_WAIT": "0"}):
            self.assertIn("is running", self.first())
            with mock.patch.dict(os.environ, {"KI_DOCS_SCAN": "off"}):
                for t in list(cards_scan._THREADS.values()):
                    t.join(60)
        status, reason, counts = self.db.execute("SELECT status, stop_reason, counts FROM doc_scan_jobs").fetchone()
        self.db.rollback()
        self.assertEqual(status, "stopped")
        self.assertIn("KI_DOCS_SCAN", reason)
        self.assertLess(counts["judged"], counts["judge"])

    def test_switched_off_the_next_docs_sync_empties_the_topics(self):
        self.first()
        with mock.patch.dict(os.environ, {"KI_ADDONS": "code-mode"}):
            pg_docs.sync_stage(self.db, self.stage, log=lambda *_: None)
        self.assertEqual(self.db.execute("SELECT count(*) FROM doc_topics").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM doc_topic_docs").fetchone()[0], 0)
        self.db.rollback()


class Passages(unittest.TestCase):
    """The prompt side without a database."""

    def test_passages_keep_the_best_spans_in_line_order(self):
        text = "\n".join(f"line {i} " + "x" * 50 for i in range(1, 101))
        shown, whole = cards_scan.passages(text, [50, 52, 10, 11, 90, 99], 250, False)
        self.assertFalse(whole)
        self.assertEqual([r.split(":")[0] for r in shown.split("\n")], ["[...]", "50", "51", "52", "[...]"])
        shown, _ = cards_scan.passages(text, [50, 52, 10, 11], 10_000, False)
        self.assertTrue(shown.startswith("[...]\n10: line 10"))
        shown, whole = cards_scan.passages("a\nb", [], 10_000, True)
        self.assertEqual((shown, whole), ("1: a\n2: b", True))

    def test_names_and_answers(self):
        self.assertEqual(cards_scan.slug("Most Favored-Nation!"), "most_favored_nation")
        with self.assertRaises(cards_scan.ScanError):
            cards_scan.slug("  ")
        self.assertEqual(cards_scan.parse_json('Sure: ```json\n{"verdict": "no"}\n```')["verdict"], "no")
        with self.assertRaises(ValueError):
            cards_scan.parse_json("no")

    def test_the_tool_is_declared_for_documents(self):
        plugin = load_plugin()
        self.assertIn("docs_scan", plugin.CONTENT)
        self.assertEqual(plugin.CONTENT["docs_scan"][0], frozenset({"docs"}))
        self.assertTrue(plugin.LEDGER)
        self.assertIn("docs_scan", [t["name"] for t in plugin.TOOLS])


if __name__ == "__main__":
    unittest.main()
