#!/usr/bin/env python3
"""The settings of the docs-search work read through the one registry (bin/tuning.py).

Three promises, each tested here:
  * an env variable reads as it did before the registry (a bad value as the code read it then);
  * a per-project value reaches the code: two projects with different values behave differently in one
    process; a call over projects that disagree takes the server value;
  * the settings that are also on the Settings page (bin/settings.py) have one server value: the one that
    module reads. A secret is never printed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from _kitest import BIN

import ki_core
import pg_docs
import settings
import tuning
from test_docs_grep import _Base as _GrepBase

sys.path.insert(0, os.path.join(os.path.dirname(BIN), "addons", "docs-cards"))
import cards_build  # noqa: E402
import cards_schema  # noqa: E402

TWO = ('[[project]]\nname = "a"\ndocs = "/x"\n[project.settings]\n{a}\n\n'
       '[[project]]\nname = "b"\ndocs = "/y"\n[project.settings]\n{b}\n\n'
       '[[project]]\nname = "c"\ndocs = "/z"\n')


class Home(unittest.TestCase):
    """A KI home of its own, no tuning env variable set, file backend."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        env = {k: v for k, v in os.environ.items()
               if k not in {t.env for t in tuning.REGISTRY.values()} and k not in ("KI_DATABASE_URL", "KB_DATABASE_URL")}
        env["KI_HOME"] = self.home
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        tuning.reset()
        settings._cache.clear()
        self.addCleanup(tuning.reset)
        self.addCleanup(settings._cache.clear)

    def two(self, a: str, b: str) -> None:
        with open(os.path.join(self.home, "ki.projects.toml"), "w", encoding="utf-8") as f:
            f.write(TWO.format(a=a, b=b))
        tuning.reset()


class EnvReadsAsBefore(Home):
    CASES = [  # env, raw value, key, what the code read before the registry
        ("KI_DOCS_TIMEOUT", "abc", "docs_timeout", "20"), ("KI_DOCS_TIMEOUT", "-1", "docs_timeout", "20"),
        ("KI_DOCS_TIMEOUT", "0", "docs_timeout", "0"), ("KI_DOCS_TIMEOUT", "2.5", "docs_timeout", "2.5"),
        ("KI_DOCS_MAX_WORDS", "0", "docs_max_words", "32"), ("KI_DOCS_MAX_WORDS", "5", "docs_max_words", "5"),
        ("KI_DOCS_MAX_WORDS", "x", "docs_max_words", "32"),
        ("KI_DOCS_EXTRACT_BUDGET", "inf", "docs_extract_budget", "15"),
        ("KI_DOCS_LEX_SPLIT", "false", "docs_lex_split", "off"), ("KI_DOCS_LEX_SPLIT", "maybe", "docs_lex_split", "on"),
        ("KI_DOCS_NUMBER_TERMS", "NO", "docs_number_terms", "off"),
        ("KI_DOCS_GREP", "0", "docs_grep", "off"), ("KI_DOCS_GREP_TIMEOUT", "0", "docs_grep_timeout", "1"),
        ("KI_DOCS_GREP_TIMEOUT", "9999", "docs_grep_timeout", "600"),
        ("KI_DOCS_GREP_LINES", "7.9", "docs_grep_lines", "7.9"), ("KI_DOCS_GREP_CACHE_MB", "-3", "docs_grep_cache_mb", "0"),
        ("KI_CARDS_JOBS", "0", "cards_jobs", "1"), ("KI_CARDS_MAX_CHARS", "10", "cards_max_chars", "2000"),
        ("KI_CARDS_BUDGET", "lots", "cards_budget", "3000000"),
        ("KI_OCR_JOBS", "0", "ocr_jobs", "1"), ("KI_OCR_JOBS", "x", "ocr_jobs", "auto"),
        ("KI_EMBED_RELEASE", " off ", "embed_release", "off"),
        ("KI_EMBED_QUERY_TIMEOUT", "0", "embed_query_timeout", "1"),
        ("KI_EMBED_QUERY_TIMEOUT", "x", "embed_query_timeout", "10"),
    ]

    def test_cases(self):
        for env, raw, key, want in self.CASES:
            with mock.patch.dict(os.environ, {env: raw}):
                self.assertEqual(tuning.value(key), want, (env, raw))

    def test_the_small_functions_read_the_old_values(self):
        with mock.patch.dict(os.environ, {"KI_DOCS_GREP_LINES": "7.9", "KI_DOCS_GREP": "off",
                                          "KI_DOCS_GREP_CACHE_MB": "1", "KI_DOCS_TIMEOUT": "2.5"}):
            import docs_grep
            self.assertEqual(docs_grep.lines_per_doc(), 7)
            self.assertFalse(docs_grep.enabled())
            self.assertEqual(docs_grep.cache_chars(), 2**20)
            self.assertEqual(pg_docs.docs_timeout(), 2.5)
        self.assertEqual(pg_docs.max_words(), 32)
        self.assertEqual(ki_core.docs_extract_budget(), 15.0)
        self.assertTrue(ki_core.lex_split())

    def test_no_env_is_the_default(self):
        for key, t in tuning.REGISTRY.items():
            self.assertEqual(tuning.resolve(key)[1], "default", key)


class OneServerValue(Home):
    """The Settings page's settings: bin/settings.py reads the server value, bin/tuning.py adds projects."""

    ADMIN = ("docs_whole_chars", "docs_read_lines", "docs_part_chars", "docs_hit_section", "tools_by_content")

    def test_env_default_and_lower_limit_come_from_settings(self):
        for key in self.ADMIN:
            t, s = tuning.REGISTRY[key], settings.REGISTRY[key]
            self.assertTrue(t.admin, key)
            self.assertEqual((t.env, t.default), (s.env, s.default), key)
            if s.minimum is not None:
                self.assertEqual(t.minimum, s.minimum, key)

    def test_same_value_under_env_file_and_bad_value(self):
        with open(os.path.join(self.home, "settings.json"), "w") as f:
            json.dump({"docs_whole_chars": "16000", "docs_hit_section": "off"}, f)
        settings._cache.clear()
        for env in ({}, {"KI_DOCS_WHOLE_CHARS": "500"}, {"KI_DOCS_WHOLE_CHARS": "0"},
                    {"KI_DOCS_READ_LINES": "x"}, {"KI_TOOLS_BY_CONTENT": "OFF"}):
            with mock.patch.dict(os.environ, env):
                for key in self.ADMIN:
                    self.assertEqual(tuning.value(key), settings.get(key), (env, key))
        self.assertEqual(tuning.resolve("docs_hit_section"), ("off", "settings.json"))
        with mock.patch.dict(os.environ, {"KI_DOCS_HIT_SECTION": "on"}):
            self.assertEqual(tuning.resolve("docs_hit_section"), ("on", "env KI_DOCS_HIT_SECTION"))

    def test_a_project_value_wins_over_the_page(self):
        self.two('docs_whole_chars = 0', 'docs_whole_chars = 2000')
        with mock.patch.dict(os.environ, {"KI_DOCS_WHOLE_CHARS": "16000"}):
            self.assertEqual(tuning.resolve("docs_whole_chars", "a"), ("0", "project"))
            self.assertEqual(tuning.resolve("docs_whole_chars", "b"), ("2000", "project"))
            self.assertEqual(tuning.resolve("docs_whole_chars", "c"), ("16000", "env KI_DOCS_WHOLE_CHARS"))

    def test_a_project_value_out_of_range_is_an_error(self):
        self.two('docs_whole_chars = 10', 'docs_part_chars = 0')
        errors = tuning.problems()
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("docs_whole_chars", errors[0])


class Secret(Home):
    def test_the_key_is_never_printed(self):
        with mock.patch.dict(os.environ, {"KI_CARDS_KEY": "sk-very-secret-value"}):
            out = tuning.show()
            self.assertNotIn("sk-very-secret-value", out)
            self.assertRegex(out, r"(?m)^cards_key\s+\(set\)")
            p = subprocess.run([sys.executable, os.path.join(BIN, "tuning.py"), "get", "cards_key"],
                               env=dict(os.environ), capture_output=True, text=True, timeout=60)
            self.assertEqual(p.stdout.strip(), "(set)")
            self.assertEqual(cards_build.model_from_env(), None)   # a key alone is no model
        self.assertRegex(tuning.show(), r"(?m)^cards_key\s+\(not set\)")

    def test_a_secret_cannot_be_set_per_project(self):
        self.two('cards_key = "x"', '')
        self.assertTrue(any("server setting" in e for e in tuning.problems()))


class PerProject(Home):
    """Two projects with different values, one process: each gets its own behaviour."""

    def test_docs_timeout_is_the_budget_of_the_search(self):
        self.two("docs_timeout = 5", "docs_timeout = 0")
        conn = mock.Mock()
        with mock.patch.object(pg_docs, "_search", lambda *a: [pg_docs._LAST.budget, pg_docs._LAST.deadline]):
            a = pg_docs.search(conn, [{"type": "lex", "query": "x"}], ["ki-a"])
            b = pg_docs.search(conn, [{"type": "lex", "query": "x"}], ["ki-b"])
            both = pg_docs.search(conn, [{"type": "lex", "query": "x"}], ["ki-a", "ki-b"])
        self.assertEqual(a[0], 5.0)
        self.assertIsNotNone(a[1])
        self.assertEqual(b, [0.0, None])        # no limit
        self.assertEqual(both[0], 20.0)        # they disagree: the server value

    def test_docs_max_words_cuts_the_keyword_query(self):
        self.two("docs_max_words = 2", "docs_max_words = 10")
        q = "alpha bravo charlie delta echo"
        with mock.patch.object(pg_docs, "_search", lambda *a: [pg_docs._capped(q)]):
            pg_docs.search(mock.Mock(), [{"type": "lex", "query": q}], ["ki-a"])
            self.assertEqual(len(pg_docs.last_dropped_words()), 3)
            pg_docs.search(mock.Mock(), [{"type": "lex", "query": q}], ["ki-b"])
            self.assertEqual(pg_docs.last_dropped_words(), [])

    def test_docs_lex_split(self):
        self.two('docs_lex_split = "off"', 'docs_lex_split = "on"')
        a, _ = ki_core._searches({"mode": "lex", "_collections": ["ki-a"]}, "governing law clause")
        b, _ = ki_core._searches({"mode": "lex", "_collections": ["ki-b"]}, "governing law clause")
        self.assertEqual(len(a), 1)
        self.assertGreater(len(b), 1)

    def test_a_call_over_all_projects_takes_what_they_agree_on(self):
        """2026-12-22: the profile of the only project was ignored by a search that named no project."""
        every = mock.patch.multiple(ki_core, DOC_PROJECTS={"a", "b"}, PROJECTS={"a": [], "b": [], "code": []})
        self.two('docs_brief = "on"', 'docs_brief = "on"')
        with every:
            self.assertEqual(ki_core._projects({"project": "all"}), ["a", "b"])       # `code` has no documents
            self.assertTrue(ki_core.docs_brief({}, ki_core._projects({"project": "all"})))
            self.assertTrue(ki_core.docs_brief_listed())
            self.assertEqual(ki_core._projects({"scope": "other"}), [])              # not a project: server value
        self.two('docs_brief = "on"', 'docs_brief = "off"')
        with every:
            self.assertFalse(ki_core.docs_brief({}, ki_core._projects({"project": "all"})))
            self.assertFalse(ki_core.docs_brief_listed())

    def test_docs_number_terms_at_build_and_at_query(self):
        self.two('docs_number_terms = "on"', 'docs_number_terms = "off"')
        terms = {c: {r[0] for r in self._terms(c)} for c in ("ki-a", "ki-b")}
        self.assertIn("20214301", terms["ki-a"])
        self.assertNotIn("20214301", terms["ki-b"])
        self.assertIn("2021", terms["ki-b"])
        self.assertEqual(pg_docs.term_rule("a"), "porter+numbers")
        self.assertEqual(pg_docs.term_rule("b"), "porter")
        with mock.patch.object(pg_docs, "enabled", lambda: True):
            self.assertTrue(ki_core._number_terms(["a"]))
            self.assertFalse(ki_core._number_terms(["b"]))

    @staticmethod
    def _terms(collection: str):
        rows, _n = pg_docs._postings(collection, "case.md", "Case", "Case 2021-43-01 decided.")
        return rows

    def test_docs_extract_budget(self):
        self.two("docs_extract_budget = 3", "docs_extract_budget = 0")
        self.assertEqual(ki_core._ExtractBudget(projects=["a"]).seconds, 3.0)
        self.assertEqual(ki_core._ExtractBudget(projects=["b"]).seconds, 0.0)
        self.assertEqual(ki_core._ExtractBudget(projects=["a", "b"]).seconds, 15.0)

    def test_docs_get_reads_by_the_project_of_the_document(self):
        self.two("docs_whole_chars = 1000\ndocs_read_lines = 2\ndocs_part_chars = 0",
                 "docs_whole_chars = 0\ndocs_read_lines = 5")
        body = "\n".join(f"{n}: line number {n} " + "x" * 40 for n in range(1, 61))

        def fake_run(cmd, **_kw):
            return f"qmd://{cmd[2].split('/')[2]}/doc.md\nTitle: Doc\n---\n\n{body}\n"

        with mock.patch.object(pg_docs, "enabled", lambda: False), mock.patch.object(ki_core, "run", fake_run), \
                mock.patch.object(ki_core, "_note_doc", lambda *_a: None):
            a = ki_core.docs_get("qmd://ki-a/doc.md")
            b = ki_core.docs_get("qmd://ki-b/doc.md")
            a_lines = ki_core.docs_get("qmd://ki-a/doc.md", args={"line": 10})
            b_lines = ki_core.docs_get("qmd://ki-b/doc.md", args={"line": 10})
        self.assertIn("[a long document", a)           # over 1000 characters: an outline
        self.assertNotIn("[a long document", b)        # 0: always whole
        self.assertIn("lines 10-11 of 60", a_lines)
        self.assertIn("lines 10-14 of 60", b_lines)

    def test_docs_hit_section(self):
        self.two('docs_hit_section = "off"', 'docs_hit_section = "on"')
        self.assertFalse(ki_core._docs_hit_section("a"))
        self.assertTrue(ki_core._docs_hit_section("b"))

    def test_cards_limits(self):
        self.two("cards_max_chars = 5000\ncards_attempts = 1\ncards_quote_window = 0",
                 "cards_max_chars = 9000\ncards_attempts = 5\ncards_quote_window = 9")
        self.assertEqual((cards_build.max_chars("a"), cards_build.attempts("a"), cards_build.quote_window("a")),
                         (5000, 1, 0))
        self.assertEqual((cards_build.max_chars("b"), cards_build.attempts("b"), cards_build.quote_window("b")),
                         (9000, 5, 9))
        text = "\n".join("word " * 20 for _ in range(200))
        cut_a = cards_build.number_lines(text, cards_build.max_chars("a"))[1]
        cut_b = cards_build.number_lines(text, cards_build.max_chars("b"))[1]
        self.assertNotEqual(cut_a, cut_b)

    def test_ocr_jobs_reaches_the_build_tool_of_each_project(self):
        self.two("ocr_jobs = 1", "ocr_jobs = 3")
        self.assertEqual(tuning.build_env("a")["KI_OCR_JOBS"], "1")
        self.assertEqual(tuning.build_env("b")["KI_OCR_JOBS"], "3")
        self.assertEqual(tuning.build_env("c")["KI_OCR_JOBS"], "auto")
        self.assertNotIn("ocr_jobs", tuning.build_keys())     # a change needs no rebuild
        from parsers import pdf_ocr
        for project, want in (("a", 1), ("b", 3)):
            with mock.patch.dict(os.environ, tuning.build_env(project)):
                self.assertEqual(pdf_ocr.ocr_jobs(), want)

    def test_server_settings_ignore_the_project(self):
        for key in ("docs_grep", "docs_grep_cache_mb", "cards_cmd", "cards_url", "cards_key", "cards_model",
                    "cards_dir", "cards_max_calls", "cards_jobs", "cards_budget", "cards_timeout", "embed_release",
                    "tools_by_content"):
            self.assertEqual(tuning.REGISTRY[key].scope, "server", key)
        self.assertEqual(cards_schema.folder(), os.path.join(self.home, "cards"))


class GrepPerProject(_GrepBase):
    """docs_grep over the files: the project's `docs_grep_fold` and `docs_grep_lines`."""

    def setUp(self):
        super().setUp()
        env = {k: v for k, v in os.environ.items() if k not in {t.env for t in tuning.REGISTRY.values()}}
        env["KI_HOME"] = self.tmp
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(tuning.reset)

    def config(self, legal: str) -> None:
        with open(os.path.join(self.tmp, "ki.projects.toml"), "w", encoding="utf-8") as f:
            f.write(f'[[project]]\nname = "legal"\ndocs = "{self.roots["legal"]}"\n[project.settings]\n{legal}\n\n'
                    f'[[project]]\nname = "hidden"\ndocs = "{self.roots["hidden"]}"\n')
        tuning.reset()

    def test_fold_follows_the_project(self):
        self.config('docs_grep_fold = "off"')
        self.assertIn("0 documents match", self.grep(pattern="Signed in Riga", project="legal"))
        self.config('docs_grep_fold = "on"')
        self.assertIn("qmd://ki-legal/riga.md", self.grep(pattern="Signed in Riga", project="legal"))

    def test_lines_follow_the_project(self):
        self.config("docs_grep_lines = 1")
        out = self.grep(pattern="escrow", ignore_case=True, project="legal", lines=True)
        self.assertIn("qmd://ki-legal/escrow.md: 3 lines, 2 more not shown", out)
        self.config("docs_grep_lines = 5")
        out = self.grep(pattern="escrow", ignore_case=True, project="legal", lines=True)
        self.assertIn("qmd://ki-legal/escrow.md: 3 lines\n", out)


if __name__ == "__main__":
    unittest.main()
