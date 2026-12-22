#!/usr/bin/env python3
"""Tunable settings per project (bin/tuning.py): the registry, the profiles, the order in which a value is
found (project -> profile -> server -> default), the generated table of docs/tuning.md, and the check that
tells a build and an answer when a build-time setting changed since the last build."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from _kitest import BIN

import tuning

ROOT = os.path.dirname(BIN)
TUNING_DOC = os.path.join(ROOT, "docs", "tuning.md")

# What every moved knob gives today without any setting (the defaults of docs/configuration.md).
TODAY = {"chunking": "sections", "docs_fusion": "sum", "docs_mode": "light", "ocr_langs": "eng",
         "ocr_max_pages": "200", "page_chars": "6000", "extract": "1", "in_code_docs": "1"}


class Home(unittest.TestCase):
    """A KI home of its own (config and data), no tuning env variable set."""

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
        self.addCleanup(tuning.reset)

    def config(self, text: str) -> None:
        with open(os.path.join(self.home, "ki.projects.toml"), "w", encoding="utf-8") as f:
            f.write(text)
        tuning.reset()

    def own_profiles(self, text: str) -> None:
        with open(os.path.join(self.home, "profiles.toml"), "w", encoding="utf-8") as f:
            f.write(text)
        tuning.reset()


class NoProfileIsToday(Home):
    def test_defaults_are_todays_values(self):
        self.config('[[project]]\nname = "a"\ndocs = "/x"\n')
        for key, want in TODAY.items():
            self.assertEqual(tuning.resolve(key, "a"), (want, "default"), key)
            self.assertEqual(tuning.value(key), want, key)

    def test_every_env_variable_still_works(self):
        values = {"chunking": "qmd", "docs_fusion": "qmd", "docs_mode": "bm25", "ocr_langs": "lav+eng",
                  "ocr_max_pages": "7", "page_chars": "3000", "extract": "0", "in_code_docs": "0"}
        self.config('[[project]]\nname = "a"\ndocs = "/x"\n')
        for key, val in values.items():
            env = tuning.REGISTRY[key].env
            with mock.patch.dict(os.environ, {env: val}):
                self.assertEqual(tuning.resolve(key, "a"), (val, f"env {env}"), key)

    def test_env_values_read_as_before(self):
        # a bad or empty value reads as the code read it before the registry
        cases = [("KI_CHUNKING", "QMD ", "chunking", "qmd"), ("KI_CHUNKING", "nonsense", "chunking", "sections"),
                 ("KI_DOCS_FUSION", "", "docs_fusion", "sum"), ("KI_OCR_MAX_PAGES", "0", "ocr_max_pages", "1"),
                 ("KI_OCR_MAX_PAGES", "lots", "ocr_max_pages", "200"), ("KI_EXTRACT", "no", "extract", "1"),
                 ("KI_EXTRACT", "0", "extract", "0"), ("KI_IN_CODE_DOCS", "false", "in_code_docs", "1")]
        for env, raw, key, want in cases:
            with mock.patch.dict(os.environ, {env: raw}):
                self.assertEqual(tuning.value(key), want, (env, raw))

    def test_no_config_at_all(self):
        self.assertEqual(tuning.value("chunking", "missing"), "sections")
        self.assertEqual(tuning.problems(), [])


class Order(Home):
    CFG = ('[[project]]\nname = "own"\ndocs = "/x"\nprofile = "scans"\n'
           '[project.settings]\nocr_langs = "lav"\n\n'
           '[[project]]\nname = "prof"\ndocs = "/y"\nprofile = "scans"\n\n'
           '[[project]]\nname = "plain"\ndocs = "/z"\n')

    def test_project_then_profile_then_server_then_default(self):
        self.config(self.CFG)
        self.own_profiles('[profile.scans]\nocr_langs = "lav+eng"\nocr_max_pages = "900"\n')
        with mock.patch.dict(os.environ, {"KI_OCR_LANGS": "eng+rus"}):
            self.assertEqual(tuning.resolve("ocr_langs", "own"), ("lav", "project"))
            self.assertEqual(tuning.resolve("ocr_langs", "prof"), ("lav+eng", "profile scans"))
            self.assertEqual(tuning.resolve("ocr_langs", "plain"), ("eng+rus", "env KI_OCR_LANGS"))
            self.assertEqual(tuning.resolve("ocr_langs"), ("eng+rus", "env KI_OCR_LANGS"))
        self.assertEqual(tuning.resolve("ocr_langs", "plain"), ("eng", "default"))
        self.assertEqual(tuning.resolve("ocr_max_pages", "own"), ("900", "profile scans"))

    def test_settings_json_is_the_server_layer_under_the_env(self):
        self.config(self.CFG)
        with open(os.path.join(self.home, "settings.json"), "w") as f:
            json.dump({"chunking": "qmd"}, f)
        import settings
        settings._cache.clear()
        self.assertEqual(tuning.resolve("chunking", "plain"), ("qmd", "settings.json"))
        with mock.patch.dict(os.environ, {"KI_CHUNKING": "sections"}):
            self.assertEqual(tuning.resolve("chunking", "plain"), ("sections", "env KI_CHUNKING"))

    def test_a_server_setting_ignores_the_project(self):
        self.config('[[project]]\nname = "a"\nprofile = "notes"\n')
        self.assertEqual(tuning.resolve("page_chars", "a"), ("6000", "default"))

    def test_value_for_several_projects(self):
        self.config('[[project]]\nname = "a"\n[project.settings]\ndocs_fusion = "qmd"\n'
                    '[[project]]\nname = "b"\n[project.settings]\ndocs_fusion = "qmd"\n'
                    '[[project]]\nname = "c"\n')
        self.assertEqual(tuning.value_for("docs_fusion", ["a", "b"]), "qmd")
        # the projects disagree: the server value
        self.assertEqual(tuning.value_for("docs_fusion", ["a", "c"]), "sum")
        self.assertEqual(tuning.value_for("docs_fusion", []), "sum")

    def test_project_of_a_collection(self):
        self.assertEqual(tuning.project_of_collection("ki-shop"), "shop")
        self.assertEqual(tuning.project_of_collection("ki_contracts-shop"), "shop")
        self.assertIsNone(tuning.project_of_collection("other"))

    def test_show_lists_every_setting_with_its_source(self):
        self.config(self.CFG)
        out = tuning.show("own")
        for key in tuning.REGISTRY:
            self.assertIn(key, out)
        self.assertRegex(out, r"(?m)^ocr_langs\s+lav\s+project\b")


class Profiles(Home):
    def test_shipped_profiles_load_and_hold_only_registered_project_settings(self):
        names = set(tuning.profiles())
        self.assertTrue({"default", "code", "contracts", "legal", "scans", "notes"} <= names, names)
        for name, prof in tuning.profiles().items():
            for key in prof["values"]:
                self.assertEqual(tuning.REGISTRY[key].scope, "project", (name, key))
            self.assertTrue(prof["description"], name)

    def test_unknown_key_is_named(self):
        self.own_profiles('[profile.mine]\nocr_langs = "lav"\nchunk_size = "5"\n')
        with self.assertRaisesRegex(tuning.TuningError, r"profile 'mine'.*chunk_size"):
            tuning.profiles(strict=True)

    def test_server_setting_in_a_profile_is_refused(self):
        self.own_profiles('[profile.mine]\npage_chars = "3000"\n')
        with self.assertRaisesRegex(tuning.TuningError, r"page_chars.*server"):
            tuning.profiles(strict=True)

    def test_bad_value_is_refused(self):
        self.own_profiles('[profile.mine]\nchunking = "words"\n')
        with self.assertRaisesRegex(tuning.TuningError, r"chunking.*sections"):
            tuning.profiles(strict=True)

    def test_own_profile_replaces_a_shipped_one_of_that_name(self):
        self.own_profiles('[profile.scans]\ndescription = "mine"\nocr_langs = "lav"\n')
        self.assertEqual(tuning.profiles()["scans"]["values"], {"ocr_langs": "lav"})
        self.assertEqual(tuning.profiles()["scans"]["source"], "own")

    def test_project_naming_an_unknown_profile(self):
        self.config('[[project]]\nname = "a"\nprofile = "nope"\n')
        errors = tuning.problems()
        self.assertTrue(any("'a'" in e and "nope" in e for e in errors), errors)
        # answering never fails on it: the next layer answers
        self.assertEqual(tuning.value("chunking", "a"), "sections")

    def test_project_settings_are_checked(self):
        self.config('[[project]]\nname = "a"\n[project.settings]\nocr_langs = "lav; rm -rf"\nwho = "x"\n')
        errors = "\n".join(tuning.problems())
        self.assertIn("ocr_langs", errors)
        self.assertIn("who", errors)
        self.assertEqual(tuning.value("ocr_langs", "a"), "eng")

    def test_a_broken_own_profile_file(self):
        self.own_profiles("[profile.x\n")
        self.assertTrue(any("profiles.toml" in e for e in tuning.problems()))


class GeneratedDoc(unittest.TestCase):
    def test_the_table_in_tuning_md_is_the_registry(self):
        with open(TUNING_DOC, encoding="utf-8") as f:
            text = f.read()
        for name, block in (("settings", tuning.doc_table()), ("profiles", tuning.profile_table())):
            got = re.search(rf"<!-- {name}-table:start[^>]*-->\n(.*?)<!-- {name}-table:end -->", text, re.S)
            self.assertIsNotNone(got, f"the {name} markers are missing in docs/tuning.md")
            self.assertEqual(got.group(1), block,
                             f"docs/tuning.md is out of date: run `ki settings doc --write docs/tuning.md`")

    def test_every_setting_has_its_row(self):
        table = tuning.doc_table()
        for key, t in tuning.REGISTRY.items():
            self.assertIn(f"`{key}`", table)
            self.assertIn(f"`{t.env}`", table)

    def test_registry_entries_are_complete(self):
        for key, t in tuning.REGISTRY.items():
            self.assertTrue(t.env.startswith("KI_"), key)
            self.assertIn(t.scope, ("project", "server"), key)
            self.assertIn(t.applies, ("rebuild", "at once", "restart"), key)
            self.assertTrue(t.what and t.cost, key)
            self.assertEqual(tuning.check_value(t, t.default), t.default, key)

    def test_write_replaces_only_the_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.md")
            with open(path, "w") as f:
                f.write("head\n<!-- settings-table:start -->\nold\n<!-- settings-table:end -->\nmid\n"
                        "<!-- profiles-table:start -->\nold\n<!-- profiles-table:end -->\ntail\n")
            self.assertTrue(tuning.write_doc(path))
            with open(path) as f:
                text = f.read()
            self.assertTrue(text.startswith("head\n") and text.endswith("tail\n"))
            self.assertIn(tuning.doc_table(), text)
            self.assertFalse(tuning.write_doc(path))   # nothing changed the second time


class RebuildNeeded(Home):
    def setUp(self):
        super().setUp()
        self.config('[[project]]\nname = "a"\ndocs = "/x"\n\n[[project]]\nname = "b"\ndocs = "/y"\n')

    def test_nothing_stored_says_nothing(self):
        self.assertEqual(tuning.changed("a"), [])
        self.assertEqual(tuning.stale_note(["ki-a"]), "")

    def test_a_changed_project_setting_is_reported_by_build_and_answer(self):
        tuning.mark_built(["a", "b"])
        self.assertEqual(tuning.changed("a"), [])
        self.config('[[project]]\nname = "a"\ndocs = "/x"\n[project.settings]\nchunking = "qmd"\n\n'
                    '[[project]]\nname = "b"\ndocs = "/y"\n')
        self.assertEqual(tuning.changed("a"), [("chunking", "sections", "qmd")])
        self.assertEqual(tuning.changed("b"), [])
        note = tuning.stale_note(["ki-a", "ki-b"])
        self.assertIn("rebuild needed", note)
        self.assertIn("a", note)
        self.assertIn("chunking", note)
        self.assertEqual(tuning.stale_note(["ki-b"]), "")
        self.assertIn("a", tuning.stale_note([]))   # every collection
        tuning.mark_built(["a"])
        self.assertEqual(tuning.stale_note(["ki-a"]), "")

    def test_a_query_time_setting_needs_no_rebuild(self):
        tuning.mark_built(["a"])
        self.config('[[project]]\nname = "a"\ndocs = "/x"\n[project.settings]\ndocs_fusion = "qmd"\n')
        self.assertEqual(tuning.changed("a"), [])

    def test_a_server_env_change_is_told_by_the_build_not_by_the_answer(self):
        # The servers and the build may run with different env files: only a change of the project file
        # is sure to be seen the same way by both, so only that one makes an answer say "rebuild needed".
        tuning.mark_built(["a"])
        with mock.patch.dict(os.environ, {"KI_OCR_LANGS": "lav"}):
            self.assertEqual(tuning.changed("a"), [("ocr_langs", "eng", "lav")])
            self.assertEqual(tuning.stale_note(["ki-a"]), "")

    def test_env_for_the_build_of_a_project(self):
        self.config('[[project]]\nname = "a"\nprofile = "scans"\n[project.settings]\nocr_langs = "lav"\n')
        env = tuning.build_env("a")
        self.assertEqual(env["KI_OCR_LANGS"], "lav")
        self.assertEqual(env["KI_CHUNKING"], "sections")
        self.assertNotIn("KI_PAGE_CHARS", env)   # a server setting


class Cli(Home):
    def run_cli(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, os.path.join(BIN, "tuning.py"), *args], env=dict(os.environ),
                              capture_output=True, text=True, timeout=60)

    def test_show_get_check(self):
        self.config('[[project]]\nname = "a"\nprofile = "scans"\n')
        p = self.run_cli("show", "a")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("ocr_langs", p.stdout)
        self.assertEqual(self.run_cli("get", "chunking", "a").stdout.strip(), "sections")
        self.assertEqual(self.run_cli("check").returncode, 0)
        self.config('[[project]]\nname = "a"\nprofile = "nope"\n')
        p = self.run_cli("check")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("nope", p.stderr)

    def test_env_lines_for_bash(self):
        self.config('[[project]]\nname = "a"\n[project.settings]\nextract = "0"\n')
        lines = self.run_cli("env", "a").stdout.split()
        self.assertIn("KI_EXTRACT=0", lines)


class Measure(unittest.TestCase):
    """bin/tune_eval.py: the parts that need no index (the run itself needs a built index)."""

    def test_variant(self):
        import tune_eval
        v = tune_eval.parse_variant("words: docs_fusion=QMD, mode=lex, limit=8, home=/tmp/x")
        self.assertEqual(v["name"], "words")
        self.assertEqual(v["settings"], {"docs_fusion": "qmd"})
        self.assertEqual(v["call"], {"mode": "lex", "limit": "8"})
        self.assertEqual(v["env"], {"KI_HOME": "/tmp/x"})
        with self.assertRaisesRegex(ValueError, "rebuild"):
            tune_eval.parse_variant("c: chunking=qmd")
        with self.assertRaisesRegex(ValueError, "unknown key"):
            tune_eval.parse_variant("c: speed=fast")
        with self.assertRaises(tuning.TuningError):
            tune_eval.parse_variant("c: docs_fusion=max")

    def test_answer_files_and_match(self):
        import tune_eval
        answer = ("[grade: ok]\n\nqmd://ki-ki/configuration.md:12 #abc\nTitle: x\n\n"
                  "qmd://ki-ki/scans/old.pdf.md:3 #def\n\nqmd://ki-ki/configuration.md:90 #abd\n")
        files = tune_eval.docs_of(answer)
        self.assertEqual(files, ["ki-ki/configuration.md", "ki-ki/scans/old.pdf.md"])
        self.assertTrue(tune_eval.matches(files[1], "scans/old.pdf"))
        self.assertFalse(tune_eval.matches(files[0], "tuning.md"))
        self.assertEqual(tune_eval.fold("Iestatījumi"), "iestatijumi")

    def test_example_questions_are_well_formed(self):
        with open(os.path.join(ROOT, "bench", "tune-questions.example.json"), encoding="utf-8") as f:
            qs = json.load(f)["questions"]
        self.assertGreaterEqual(len(qs), 5)
        for q in qs:
            self.assertTrue(q["q"] and q["doc"], q)
            self.assertTrue(os.path.exists(os.path.join(ROOT, "docs", q["doc"])), q["doc"])


def _exe(path: str, text: str) -> None:
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)


class Build(Home):
    """bin/ki takes a project's own values: a project's `in_code_docs = "0"` leaves its in-code docs out,
    and a project that names an unknown profile stops the build with the name."""

    def setUp(self):
        super().setUp()
        d = self.home
        self.fake = os.path.join(d, "fakebin")
        self.code = os.path.join(d, "src", "app")
        self.docs = os.path.join(d, "src", "docs")
        for p in (self.fake, self.code, self.docs):
            os.makedirs(p)
        with open(os.path.join(self.code, "README.md"), "w") as f:
            f.write("# In the code\n")
        with open(os.path.join(self.docs, "guide.md"), "w") as f:
            f.write("# Guide\n")
        self.seen = os.path.join(d, "seen.txt")
        _exe(os.path.join(self.fake, "graphify"), "#!/bin/sh\n[ \"$1\" = --version ] && echo graphify 0\nexit 0\n")
        _exe(os.path.join(self.fake, "qmd"), "#!/bin/sh\n[ \"$1\" = update ] && "
             "(cd \"$KI_HOME/.build-docs/docs\" && find . -type f -name '*.md' | sort) > \"$FAKE_DOCS_SEEN\"\nexit 0\n")

    def ki(self, cmd: str) -> subprocess.CompletedProcess:
        env = {**os.environ, "KI_ADDONS": "none", "FAKE_DOCS_SEEN": self.seen, "KI_QMD_BACKEND": "none",
               "PATH": self.fake + os.pathsep + os.environ["PATH"]}
        env.pop("KI_ROUTES_DIR", None)
        return subprocess.run(["bash", os.path.join(BIN, "ki"), cmd], env=env, capture_output=True, text=True,
                              timeout=120)

    def staged(self) -> list[str]:
        with open(self.seen) as f:
            return f.read().split()

    def test_project_switches_in_code_docs_off(self):
        block = f'[[project]]\nname = "one"\ncode = ["{self.code}"]\ndocs = "{self.docs}"\n'
        self.config(block)
        p = self.ki("docs")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("./one/ki-in-code/1-app/README.md", self.staged())
        self.config(block + '[project.settings]\nin_code_docs = "0"\n')
        p = self.ki("docs")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.staged(), ["./one/guide.md"])
        self.assertIn("in_code_docs", p.stdout + p.stderr)   # the build says the setting changed

    def test_unknown_profile_stops_the_build(self):
        self.config(f'[[project]]\nname = "one"\ndocs = "{self.docs}"\nprofile = "nope"\n')
        p = self.ki("docs")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("nope", p.stderr)

    def test_profile_and_settings_are_known_keys(self):
        self.config(f'[[project]]\nname = "one"\ndocs = "{self.docs}"\nprofile = "notes"\n'
                    '[project.settings]\nextract = "1"\n')
        p = self.ki("docs")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("unknown key", p.stderr)


if __name__ == "__main__":
    unittest.main()
