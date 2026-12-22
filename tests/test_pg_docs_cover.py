#!/usr/bin/env python3
"""`docs_scan` answers a topic the index cards already hold from the cards (addons/docs-cards/cards_cover.py):
no pass and no judged document; one small model call at most, kept with the topic; `force`, a schema or a
definition that changed, cards that are missing, and the setting KI_SCAN_CARDS lead to a pass as before.
The models are stand-ins (tests/fake_scan_model.py, tests/fake_cards_model.py). Skipped without a database."""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from _pgtest import PgCase

import ki_core

import test_pg_docs_scan as scans
import test_pg_mcp_tasks as tasks
from test_docs_cards import ALPHA, BETA, FAKE as FAKE_CARDS, SCHEMA

import cards_build  # noqa: E402  (addons/docs-cards, on the path through test_docs_cards)
import cards_cover  # noqa: E402
import cards_scan  # noqa: E402

DEPOSIT = "The program text is left with a neutral keeper who hands it over when the vendor fails."
ASK = "The source code is deposited with a third party and released to the licensee on set events."
SAME = {"FAKE_SCAN_MATCH": "source_code_escrow|same"}
JUDGED = ["EXPAND", "alpha", "beta"]


class Base(PgCase):
    write, sync, calls, server, scan = (scans.Scan.write, scans.Scan.sync, scans.Scan.calls, scans.Scan.server,
                                        scans.Scan.scan)

    def setUp(self):
        with mock.patch.object(scans, "DOCS", {"alpha.md": ALPHA, "beta.md": BETA}):
            scans.Scan.setUp(self)
        self.cards_of(SCHEMA)
        self.build()

    def cards_of(self, text, project="acme"):
        with open(os.path.join(self.cards, f"{project}.toml"), "w") as f:
            f.write(text)

    def build(self, *projects):
        with mock.patch.dict(os.environ, {"KI_CARDS_CMD": FAKE_CARDS}):
            cards_build.build(self.db, log=lambda *_: None, projects=list(projects) or ["acme"])
        self.db.commit()

    def ask(self, env=SAME, **kw):
        args = {"topic": "keeper of the program", "definition": DEPOSIT, "hints": ["agreement"], **kw}
        with mock.patch.dict(os.environ, env):
            return self.scan(**{k: v for k, v in args.items() if v is not None})

    def filter(self, where, **kw):
        return self.scan(call=lambda pl: pl.call("docs_filter", {"where": where, "project": "acme", **kw}, None, ki_core))

    def passes(self) -> int:
        n = self.db.execute("SELECT count(*) FROM doc_scan_jobs").fetchone()[0]
        self.db.rollback()
        return n


class Cover(Base):
    def test_a_paraphrase_costs_one_small_call_and_no_pass(self):
        out = self.ask()
        self.assertEqual(self.calls(), ["MATCH"])
        self.assertEqual(self.passes(), 0)
        lines = out.split("\n")
        self.assertEqual(lines[0], "[docs_scan: 1 documents say yes to 'keeper_of_the_program' (1 with a quote found in the "
                                   "text, 0 unverified); 1 no, 0 unsure, 0 not judged; 2 documents in scope; projects: acme]")
        self.assertIn("No pass was run: the index cards hold this topic as check `source_code_escrow`", lines[1])
        self.assertIn('docs_filter {"check": "source_code_escrow"}', lines[1])
        self.assertIn("`force: true`", lines[1])
        self.assertIn('1. qmd://ki-acme/alpha.md  Alpha License Agreement\n   line 9: "deposit the source code with an '
                      'escrow agent"', out)
        self.assertRegex(out, r"Compared with the cards by: .*; tokens of this topic so far [1-9]\d* in, 40 out")     # the call is counted
        self.assertIn("No: 1 documents whose card names no such provision", out)
        self.assertIn("qmd://ki-acme/beta.md", self.ask(show_no=True))

    def test_the_decision_is_kept(self):
        first = self.ask()
        self.calls()
        self.assertEqual(self.ask(), first)
        self.assertEqual(self.ask(definition=None, hints=None, env={}), first)
        self.assertEqual(self.calls(), [])
        out = self.filter({"topic": "keeper_of_the_program"})
        self.assertIn("1 documents match (topic keeper_of_the_program)".replace("(", "").replace(")", ""), out)
        self.assertIn('keeper_of_the_program: yes  (section 9, line 9: "deposit the source code', out)
        out = self.filter({"topic": "keeper_of_the_program", "present": False})
        self.assertIn("beta.md", out)
        self.assertNotIn("alpha.md", out)
        out = self.scan(call=lambda pl: pl.call("docs_filter", {"project": "acme"}, None, ki_core))
        self.assertIn("the cards hold it as `source_code_escrow`", out)

    def test_the_same_definition_or_name_is_free(self):
        self.assertIn("No pass was run", self.ask(env={}, definition=ASK.upper()))
        self.assertIn("No pass was run", self.ask(env={}, topic="Source Code Escrow", definition=None))
        self.assertEqual((self.calls(), self.passes()), ([], 0))
        # the name of an item with a definition of its own may be a narrower topic: the model is asked
        self.ask(env={"FAKE_SCAN_MATCH": "source_code_escrow|narrower"}, topic="source-code escrow")
        self.assertEqual(self.calls(), sorted(["MATCH", *JUDGED]))

    def test_a_topic_the_cards_do_not_hold_runs_as_before(self):
        for k, answer in enumerate(("none|none", "source_code_escrow|narrower", "source_code_escrow|wider",
                                    "made_up_item|same", "garbage")):
            with self.subTest(answer):
                out = self.ask(env={"FAKE_SCAN_MATCH": answer}, topic=f"topic {'abcde'[k]}")
                self.assertEqual(self.calls(), sorted(["MATCH", *JUDGED]))
                self.assertNotIn("No pass was run", out)
                self.assertIn("4 model calls", out)                    # expansion, two documents, the comparison
                self.assertEqual("comparison with the index cards failed" in out, answer == "garbage")
                self.ask(topic=f"topic {'abcde'[k]}")                 # its verdicts are kept, nothing is asked again
                self.assertEqual(self.calls(), [])

    def test_force_runs_a_pass_and_its_verdicts_stay(self):
        self.ask()
        self.calls()
        out = self.ask(force=True)
        self.assertEqual(self.calls(), JUDGED)
        self.assertNotIn("No pass was run", out)
        self.assertEqual(self.ask().split("\n")[0], out.split("\n")[0])       # the next call shows the pass
        self.assertEqual((self.calls(), self.passes()), ([], 1))
        self.assertIn("0 documents match", self.filter({"topic": "keeper_of_the_program"}))    # ... and so the filter
        out = self.ask(force=True, topic="new one", dry_run=True)
        self.assertIn("dry run", out)
        self.ask(topic="new one")
        self.assertEqual(self.calls(), JUDGED)

    def test_a_new_definition_or_schema_is_compared_again(self):
        self.ask()
        self.calls()
        self.assertIn("No pass was run", self.ask(definition="Another way to say so."))
        self.assertEqual(self.calls(), ["MATCH"])
        self.cards_of(SCHEMA.replace("audit_rights", "book_checks"))
        self.build()
        self.assertIn("No pass was run", self.ask(definition=None))
        self.assertEqual(self.calls(), ["MATCH"])

    def test_cards_that_are_not_there_answer_nothing(self):
        self.cards_of(SCHEMA + '\n[[check]]\nname = "insurance"\nask = "A party must hold insurance."\n')
        self.assertNotIn("No pass was run", self.ask())                # the cards are of the schema before
        self.assertEqual(self.calls(), JUDGED)

    def test_a_document_without_a_usable_card_is_named(self):
        self.write("acme", "new.md", "# New\nThe agreement.\n")
        self.write("acme", "beta.md", BETA + "\nMore.\n")
        self.sync()
        self.db.execute("UPDATE doc_cards SET cut = 'lines 5-9 were not read'")
        self.db.commit()
        with mock.patch.object(cards_cover, "MIN_CARDS", 0.3):
            out = self.ask()
        self.assertIn("2 not judged; 3 documents in scope", out.split("\n")[0])
        self.assertIn("changed since it was judged (1):\n  qmd://ki-acme/beta.md", out)
        self.assertIn("no index card of the present schema (1):\n  qmd://ki-acme/new.md", out)
        self.assertNotIn("continue: true", out)

    def test_a_card_read_in_part_is_no_no(self):
        self.db.execute("UPDATE doc_cards SET cut = 'lines 5-9 were not read'")
        self.db.commit()
        out = self.ask()
        self.assertIn("0 no, 0 unsure, 1 not judged", out)
        self.assertIn("beta.md  (lines 5-9 were not read)", out)

    def test_every_project_of_the_call_needs_the_item(self):
        self.write("other", "alpha-two.md", ALPHA)
        self.sync()
        self.assertNotIn("No pass was run", self.ask(project="acme,other"))
        self.assertNotIn("MATCH", self.calls())
        self.cards_of(SCHEMA, "other")
        os.remove(os.path.join(self.stage, "other", "secret.md"))
        self.sync()
        self.build("acme", "other")
        out = self.ask(project="acme,other", topic="second")
        self.assertIn("2 documents say yes", out)
        self.assertIn("ki-other/alpha-two.md", out)
        out = self.scan(allowed={"acme"}, topic="second", project="")
        self.assertNotIn("alpha-two", out)

    def test_the_value_of_an_enum_field(self):
        self.cards_of(SCHEMA.replace('"license", "services"', '"spaceship lease", "services"'))
        self.build()
        env = {"FAKE_SCAN_MATCH": "contract_type = spaceship lease|same"}
        out = self.ask(env=env, topic="rockets", definition="The contract lets a rocket.")
        self.assertIn("as the value `contract_type = spaceship lease`", out)
        self.assertIn('docs_filter {"field": "contract_type", "value": "spaceship lease"}', out)
        self.assertIn("qmd://ki-acme/beta.md", out.split("Yes (1):")[1].split("No:")[0])
        self.assertIn("beta.md", self.filter({"topic": "rockets"}))

    def test_the_setting_off_is_as_before(self):
        self.ask()
        self.calls()
        with mock.patch.dict(os.environ, {"KI_SCAN_CARDS": "off"}):
            self.assertNotIn("No pass was run", self.ask())
            self.assertEqual(self.calls(), JUDGED)
            with self.assertRaises(ki_core.ToolError):
                self.ask(topic="source code escrow", definition=None)

    def test_without_a_model_only_the_free_match_answers(self):
        off = {"KI_CARDS_CMD": "", "KI_CARDS_URL": ""}
        self.assertIn("No pass was run", self.ask(env=off, definition=ASK))
        with self.assertRaises(ki_core.ToolError) as e:
            self.ask(env=off, topic="another")
        self.assertIn("no model", str(e.exception))

    def test_the_brief_form(self):
        out = self.ask(detail=False)
        self.assertIn("\n1. alpha: verified at line 9: \"deposit the source code", out)
        self.assertIn("No pass was run", out)
        for word in ("qmd://", "Judged by:", "Definition:"):
            self.assertNotIn(word, out)


class AsTask(Base):
    start_server, join, jobs = tasks.Base.start_server, staticmethod(tasks.Base.join), tasks.Base.jobs

    def test_what_the_cards_answer_is_no_task(self):
        self.start_server()
        call = tasks.scan_call(topic="keeper", definition=DEPOSIT)
        with mock.patch.dict(os.environ, SAME):
            got = tasks.ki_mcp.handle(call)["result"]
        self.assertIn("No pass was run", got["content"][0]["text"])
        self.assertNotEqual(got.get("resultType"), "task")
        self.assertEqual(self.jobs(), 0)
        with mock.patch.dict(os.environ, {**SAME, **tasks.SLOW}):
            call["params"]["arguments"]["force"] = True
            self.assertEqual(tasks.ki_mcp.handle(call)["result"]["resultType"], "task")
        self.join()


class Items(unittest.TestCase):
    def test_the_answer_is_taken_only_when_it_names_an_item_as_the_same(self):
        have = {("a_b", ""): "One.", ("kind", "x"): "Two."}

        class Model:
            name = "m"

            def __init__(self, item, relation):
                self.said = json.dumps({"item": item, "relation": relation})

            def ask(self, text, system):
                assert "- a_b: One.\n- kind = x: Two." in text, text
                return self.said, {"in": 5, "out": 1}

        for item, relation, want in (("a_b", "same", ("a_b", "")), ("kind = x", "same", ("kind", "x")),
                                     ("a_b", "wider", None), ("kind", "same", None), ("none", "none", None)):
            self.assertEqual(cards_cover.ask_model(Model(item, relation), "t", "d", have), (want, {"in": 5, "out": 1}))

    def test_one_word_makes_another_definition(self):
        have = {("no_transfer", ""): "A party may not transfer it."}
        self.assertEqual(cards_cover.same_text("a party may NOT transfer it", have), ("no_transfer", ""))
        self.assertIsNone(cards_cover.same_text("A party may transfer it.", have))


if __name__ == "__main__":
    unittest.main()
