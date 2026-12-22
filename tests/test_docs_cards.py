#!/usr/bin/env python3
"""The add-on `docs-cards` without a database: the schema file, the prompt, the cut of a long document,
the model's answer (a command that stands in for the model: tests/fake_cards_model.py) and the check of
every quote against the text. The build and the tool against Postgres: tests/test_pg_docs_cards.py."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

import _kitest  # noqa: F401  (bin/ on the path)

ADDON = os.path.join(os.path.dirname(_kitest.BIN), "addons", "docs-cards")
if ADDON not in sys.path:
    sys.path.insert(0, ADDON)
import cards_build  # noqa: E402
import cards_schema  # noqa: E402

FAKE = f"{sys.executable} {os.path.join(_kitest.HERE, 'fake_cards_model.py')}"

SCHEMA = """
about = "Test contracts."
[[field]]
name = "parties"
type = "list"
ask = "Every party, with its short name."
[[field]]
name = "agreement_date"
type = "date"
ask = "The date the agreement was signed."
[[field]]
name = "governing_law"
type = "text"
ask = "The country or state whose law governs the agreement."
[[field]]
name = "contract_type"
type = "enum"
ask = "The kind of agreement."
values = ["license", "services"]
[[field]]
name = "fee"
type = "number"
ask = "The yearly fee."
[[check]]
name = "source_code_escrow"
ask = "The source code is deposited with a third party and released to the licensee on set events."
[[check]]
name = "audit_rights"
ask = "One party may inspect the other's books or records."
"""

ALPHA = "\n".join([
    "# Alpha License Agreement",
    "This agreement is between Northwind Ltd (the Licensor) and",
    "the licensee named below, dated as of June 8, 2010.",
    "",
    "The Licensee pays a fee of EUR 12,500 per year.",
    "",
    "This agreement is governed by the laws of England and",
    "Wales, without regard to conflict rules.",
    "9. The Licensor shall deposit the source code with an escrow agent.",
    "",
    "11. Audit. The Licensee keeps records.",
] + [f"Filler line {i}." for i in range(12, 20)] + ["Contoso Inc (the Licensee) signs below.", ""])

BETA = "# Beta Services Agreement\nThis agreement is made on 1 March 2019.\n\nIt is governed by the laws of the State of Delaware.\n"


def schema() -> cards_schema.Schema:
    s = cards_schema.parse(SCHEMA, "acme")
    assert not s.errors, s.errors
    return s


class SchemaFile(unittest.TestCase):
    def test_a_good_file(self):
        s = schema()
        self.assertEqual([f.name for f in s.fields], ["parties", "agreement_date", "governing_law", "contract_type", "fee"])
        self.assertEqual([c.name for c in s.checks], ["source_code_escrow", "audit_rights"])
        self.assertEqual(s.field("contract_type").values, ["license", "services"])
        self.assertTrue(s.includes("any/path.md"))

    def test_mistakes_are_named(self):
        s = cards_schema.parse("""
[[field]]
name = "Bad Name"
ask = "x"
[[field]]
name = "kind"
type = "colour"
ask = "x"
[[field]]
name = "level"
type = "enum"
ask = "x"
[[field]]
name = "law"
ask = "x"
[[check]]
name = "law"
ask = "y"
[[check]]
name = "empty"
""", "p")
        text = "\n".join(s.errors)
        for word in ("'Bad Name'", "'colour'", "an enum needs", "used twice", "check empty: no `ask`"):
            self.assertIn(word, text)
        self.assertIn("not valid TOML", "\n".join(cards_schema.parse("[[field]\n", "p").errors))
        self.assertIn("nothing to fill", "\n".join(cards_schema.parse("about = 'x'", "p").errors))

    def test_a_changed_schema_has_another_fingerprint(self):
        self.assertEqual(schema().fp, cards_schema.parse(SCHEMA, "other").fp)
        self.assertNotEqual(schema().fp, cards_schema.parse(SCHEMA.replace("yearly fee", "monthly fee"), "acme").fp)

    def test_include_globs(self):
        s = cards_schema.parse('include = ["contracts/**"]\n[[check]]\nname = "a"\nask = "b"\n', "p")
        self.assertTrue(s.includes("contracts/2020/x.md"))
        self.assertFalse(s.includes("notes/x.md"))

    def test_the_folder_is_read(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"KI_CARDS_DIR": d}):
            with open(os.path.join(d, "acme.toml"), "w") as f:
                f.write(SCHEMA)
            with open(os.path.join(d, "notes.txt"), "w") as f:
                f.write("not a schema")
            self.assertEqual(sorted(cards_schema.all_schemas()), ["acme"])
            self.assertEqual(cards_schema.all_schemas({"other"}), {})

    def test_the_examples_are_good_schemas(self):
        for name, fields, low in (("contracts", {"parties", "agreement_date", "effective_date", "governing_law",
                                                 "contract_type"}, 25),
                                  ("laws-rulings", {"kind", "issuer", "adopted", "in_force", "case_number",
                                                    "subject", "cited_acts"}, 8)):
            with self.subTest(name=name):
                with open(os.path.join(ADDON, "examples", f"{name}.toml"), encoding="utf-8") as f:
                    s = cards_schema.parse(f.read(), name)
                self.assertEqual(s.errors, [])
                self.assertLessEqual(fields, {x.name for x in s.fields})
                self.assertGreaterEqual(len(s.checks), low)


class Prompt(unittest.TestCase):
    def test_the_prompt_has_the_schema_and_the_numbered_text_only(self):
        numbered, cut = cards_build.number_lines(ALPHA, 100_000)
        p = cards_build.prompt(schema(), "ki-acme/alpha.md", numbered)
        self.assertEqual(cut, "")
        self.assertIn("7: This agreement is governed by the laws of England and", p)
        self.assertIn("- contract_type (enum: one of license, services): The kind of agreement.", p)
        self.assertIn("- source_code_escrow: The source code is deposited", p)
        self.assertIn("DOCUMENT ki-acme/alpha.md ", p)
        self.assertIn("The documents: Test contracts.", p)

    def test_a_long_document_keeps_its_head_and_tail_and_says_what_was_cut(self):
        text = "\n".join(f"line {i} " + "x" * 50 for i in range(1, 2001))
        numbered, cut = cards_build.number_lines(text, 20_000)
        self.assertLessEqual(len(numbered), 20_200)
        self.assertTrue(numbered.startswith("1: line 1 "))
        self.assertTrue(numbered.rstrip().endswith("2000: line 2000 " + "x" * 50))
        self.assertRegex(cut, r"^lines \d+-\d+ of 2000 not read \(document longer than 20000 characters\)$")
        self.assertIn(f"[... {cut} ...]", numbered)
        first = int(cut.split()[1].split("-")[0])
        self.assertIn(f"\n{first - 1}: line {first - 1} ", numbered)       # the numbers stay the document's
        self.assertNotIn(f"\n{first}: ", numbered)


class Evidence(unittest.TestCase):
    """The anti-hallucination rule: a value counts as verified only when its quote is in the text."""

    def setUp(self):
        self.text = cards_build.Text(ALPHA)

    def test_a_quote_at_its_line(self):
        self.assertEqual(self.text.find("a fee of EUR 12,500", 5, 3), (True, 5))

    def test_a_quote_over_a_line_end(self):
        self.assertEqual(self.text.find("governed by the laws of England and Wales", 7, 3), (True, 7))

    def test_a_wrong_line_is_corrected(self):
        self.assertEqual(self.text.find("Contoso Inc (the Licensee)", 40, 3), (True, 20))

    def test_quotes_dashes_case_and_ellipsis(self):
        self.assertEqual(self.text.find("\u201cDEPOSIT the source code \u2026 escrow agent\u201d", 9, 3), (True, 9))
        self.assertEqual(self.text.find("9: The Licensor shall deposit", 9, 3), (True, 9))

    def test_a_made_up_quote_is_not_verified(self):
        self.assertEqual(self.text.find("the Licensor may audit the books at any time", 11, 3), (False, 11))
        self.assertEqual(self.text.find("", 3, 3), (False, 3))
        self.assertEqual(self.text.find("ab", None, 3), (False, None))
        self.assertEqual(self.text.find("escrow agent", "x", 3), (True, 9))

    def test_values_of_an_answer(self):
        card = {"fields": {
            "governing_law": {"value": "England and Wales", "line": 7, "quote": "governed by the laws of England and Wales"},
            "contract_type": {"value": "spaceship lease", "line": 1, "quote": "Alpha"},
            "made_up": {"value": "x", "line": 1, "quote": "x"},
            "agreement_date": {"value": "June 8, 2010", "line": 3, "quote": "dated as of June 8, 2010"},
            "fee": {"value": "EUR 12,500", "line": 5, "quote": "a fee of EUR 12,500"},
            "parties": [{"value": "Northwind Ltd", "line": 2, "quote": "Northwind Ltd (the Licensor)"},
                        {"value": {"bad": 1}}, "Contoso Inc"]},
            "checks": {"source_code_escrow": {"section": "9", "line": 9, "quote": "deposit the source code"},
                       "audit_rights": {"present": False}}}
        rows = {(r["name"], r["seq"]): r for r in cards_build.values(card, schema(), self.text, 3)}
        self.assertNotIn(("contract_type", 0), rows)        # not one of the allowed values
        self.assertNotIn(("made_up", 0), rows)              # not in the schema
        self.assertNotIn(("audit_rights", 0), rows)         # present: false
        self.assertTrue(rows[("governing_law", 0)]["verified"])
        self.assertEqual(str(rows[("agreement_date", 0)]["day"]), "2010-06-08")
        self.assertEqual(rows[("fee", 0)]["num"], 12500.0)
        self.assertEqual(rows[("parties", 1)]["value"], "Contoso Inc")
        self.assertFalse(rows[("parties", 1)]["verified"])  # no quote, no proof
        self.assertEqual(rows[("source_code_escrow", 0)]["section"], "9")

    def test_dates_and_numbers(self):
        for s, want in (("2019-03-01", "2019-03-01"), ("1 March 2019", "2019-03-01"), ("as of June 8, 2010", "2010-06-08"),
                        ("the 3rd day of May, 2001", "2001-05-03"), ("01.06.2010", "2010-06-01"), ("soon", "None")):
            self.assertEqual(str(cards_build.to_day(s)), want, s)
        self.assertEqual(cards_build.to_num("USD 1,250,000.50"), 1250000.5)
        self.assertIsNone(cards_build.to_num("none"))


class Answer(unittest.TestCase):
    def test_a_fenced_answer_and_a_malformed_one(self):
        self.assertEqual(cards_build.parse_answer('ok:\n```json\n{"fields": {}, "checks": {}}\n```')["fields"], {})
        # seen in a real run: the object, then more text with braces after it ("Extra data")
        two = '{"fields": {"a": {"value": "x"}}, "checks": {}}\nNote: {the card} is done.'
        self.assertEqual(cards_build.parse_answer(two)["fields"], {"a": {"value": "x"}})
        for bad in ("Sorry.", "{not json}", '{"fields": []}'):
            with self.assertRaises(ValueError):
                cards_build.parse_answer(bad)

    def test_the_command_model(self):
        model = cards_build.Model(cmd=FAKE)
        out, usage = model.ask("DOCUMENT ki-acme/alpha.md (each line ...)\n1: x")
        self.assertEqual(usage, {"in": 1200, "out": 300})               # from the claude -p JSON wrapper
        self.assertIn("source_code_escrow", cards_build.parse_answer(out)["checks"])
        out, usage = model.ask("DOCUMENT ki-acme/beta.md (each line ...)\n1: x")
        self.assertTrue(usage["estimated"])
        with self.assertRaises(cards_build.ModelError):
            model.ask("DOCUMENT ki-acme/fail.md (x)\n")
        with self.assertRaises(cards_build.ModelError):
            cards_build.Model(cmd="/nonexistent/model-command").ask("x")

    def test_a_malformed_answer_is_a_failed_result_not_an_exception(self):
        job = {"content": "# Broken\ntext\n", "schema": schema(), "project": "acme", "path": "broken.md"}
        res = cards_build.fill(job, cards_build.Model(cmd=FAKE))
        self.assertFalse(res["ok"])
        self.assertIn("no JSON object", res["error"])

    def test_the_model_from_the_environment(self):
        with mock.patch.dict(os.environ, {"KI_CARDS_CMD": "", "KI_CARDS_URL": ""}):
            self.assertIsNone(cards_build.model_from_env())
        with mock.patch.dict(os.environ, {"KI_CARDS_CMD": "", "KI_CARDS_URL": "http://127.0.0.1:9/v1",
                                          "KI_CARDS_MODEL": "small"}):
            m = cards_build.model_from_env()
            self.assertEqual((m.url, m.model, m.name), ("http://127.0.0.1:9/v1", "small", "small"))
            with mock.patch.dict(os.environ, {"KI_CARDS_TIMEOUT": "5"}), self.assertRaises(cards_build.ModelError):
                m.ask("x")                                            # nothing listens there

    def test_settings_have_defaults_and_bounds(self):
        with mock.patch.dict(os.environ, {"KI_CARDS_MAX_CHARS": "", "KI_CARDS_JOBS": "0", "KI_CARDS_BUDGET": "abc"}):
            self.assertEqual(cards_build.max_chars(), 200_000)
            self.assertEqual(cards_build.jobs(), 1)
            self.assertEqual(cards_build.budget(), 3_000_000)
            self.assertEqual(cards_build.max_calls(), 200)
            self.assertEqual(cards_build.attempts(), 3)


if __name__ == "__main__":
    unittest.main()
