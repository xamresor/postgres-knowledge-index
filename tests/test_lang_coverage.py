#!/usr/bin/env python3
"""One descriptor shape per language (bin/lang/) and the coverage report built on it (bin/lang_coverage.py).

What is pinned:
  * every language the KI knows is a `lang.Language` record: name, extensions, comment openers, role,
    and the levels the KI gives it (ast, routes, calls, data for code; text, links for documents);
  * a new language is one new file in bin/lang/: the registry and the report pick it up, nothing else
    changes;
  * the report counts every file of a project once, gives each extension its level, and names the
    files no parser takes, with the reason.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from _kitest import BIN

import lang_coverage as coverage
import lang

#: One small file per language: ten languages, a document, and files nothing reads.
FIXTURE = {
    "api/app/User.php": "<?php class User {}\n",
    "api/app/main.py": "x = 1\n",
    "api/app/main.go": "package main\n",
    "api/app/lib.rs": "fn main() {}\n",
    "api/app/App.java": "class App {}\n",
    "api/app/App.kt": "class App\n",
    "api/app/App.cs": "class App {}\n",
    "api/app/app.rb": "puts 1\n",
    "api/app/app.ex": "defmodule A do end\n",
    "web/src/a.ts": "export const a = 1\n",
    "web/src/B.vue": "<template></template>\n",
    "web/src/c.jsx": "export default 1\n",
    "api/app/notes.xyz": "?\n",
    "api/app/Makefile": "all:\n",
    "api/docs/guide.md": "# Guide\n",
}


def write_fixture(root: str) -> None:
    for rel, text in FIXTURE.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)


class DescriptorTest(unittest.TestCase):
    def test_every_language_is_one_record_shape(self):
        langs = lang.languages()
        self.assertTrue(langs)
        for ext, d in langs.items():
            with self.subTest(ext=ext):
                self.assertIsInstance(d, lang.Language)
                self.assertTrue(ext.startswith("."))
                self.assertIn(ext, d.extensions)
                self.assertTrue(d.levels)
                self.assertTrue(set(d.levels) <= set(lang.LEVELS), d.levels)

    def test_the_levels_say_what_each_language_gets(self):
        langs = lang.languages()
        self.assertEqual(langs[".php"].levels, ("ast", "routes", "calls", "data"))
        for ext in (".js", ".ts", ".tsx", ".vue"):
            self.assertEqual(langs[ext].levels, ("ast", "calls"), ext)
        for ext in (".py", ".go", ".rs", ".java", ".kt", ".cs", ".rb", ".swift", ".ex", ".jsx"):
            self.assertEqual(langs[ext].levels, ("ast",), ext)
        self.assertEqual(langs[".md"].levels, ("text", "links"))

    def test_comment_openers_come_from_the_descriptors(self):
        self.assertEqual(lang.comment_prefixes_for("a.php"), ("//", "#", "/*", "*"))
        self.assertEqual(lang.comment_prefixes_for("a.vue"), ("//", "/*", "*", "<!--"))
        self.assertEqual(lang.comment_prefixes_for("a.ts"), ("//", "/*", "*"))
        self.assertEqual(lang.comment_prefixes_for("a.go"), ("//", "/*", "*"))
        self.assertEqual(lang.comment_prefixes_for("a.rb"), ("#",))

    def test_the_role_sets_did_not_move(self):
        """The graph reads these sets; the descriptors must not change what the enrichers scan."""
        self.assertEqual(lang.ALL_CODE, (".php", ".js", ".ts", ".tsx", ".vue", ".py"))
        self.assertEqual(lang.FRONTEND, (".js", ".ts", ".tsx", ".vue"))

    def test_a_new_language_is_one_new_file(self):
        """A module with LANGUAGES is all it takes: the registry and the report see it."""
        foo = types.ModuleType("lang.foo")
        foo.LANGUAGES = (lang.Language("Foo", (".foo",), ("--",), "backend", ("ast", "routes")),)
        real = list(lang._modules())
        with mock.patch.object(lang, "_modules", return_value=real + [foo]):
            self.assertEqual(lang.languages()[".foo"].name, "Foo")
            self.assertEqual(lang.comment_prefixes_for("x.foo"), ("--",))
            with tempfile.TemporaryDirectory() as d:
                os.makedirs(os.path.join(d, "app"))
                with open(os.path.join(d, "app", "a.foo"), "w") as f:
                    f.write("x\n")
                rep = coverage.report({"p": {"code": [os.path.join(d, "app")], "docs": []}})
        row = next(r for r in rep["p"]["rows"] if r["ext"] == ".foo")
        self.assertEqual((row["language"], row["levels"]), ("Foo", ["ast", "routes"]))

    def test_the_richer_descriptor_wins_an_extension(self):
        thin = types.ModuleType("lang.thin")
        thin.LANGUAGES = (lang.Language("PHP (syntax)", (".php",), levels=("ast",)),)
        with mock.patch.object(lang, "_modules", return_value=[thin] + list(lang._modules())):
            self.assertEqual(lang.languages()[".php"].levels, ("ast", "routes", "calls", "data"))


class CoverageReportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.d = self._tmp.name
        write_fixture(self.d)
        self.projects = {
            "api": {"code": [os.path.join(self.d, "api", "app")], "docs": [os.path.join(self.d, "api", "docs")]},
            "web": {"code": [os.path.join(self.d, "web", "src")], "docs": []},
        }

    def rows(self, rep, project):
        return {r["ext"]: r for r in rep[project]["rows"]}

    def test_every_file_is_counted_once(self):
        rep = coverage.report(self.projects)
        self.assertEqual(rep["api"]["files"] + rep["web"]["files"], len(FIXTURE))
        for name in rep:
            self.assertEqual(sum(r["files"] for r in rep[name]["rows"]), rep[name]["files"])

    def test_each_extension_gets_its_level(self):
        rep = coverage.report(self.projects)
        api, web = self.rows(rep, "api"), self.rows(rep, "web")
        self.assertEqual(api[".php"]["levels"], ["ast", "routes", "calls", "data"])
        self.assertEqual(api[".go"]["levels"], ["ast"])
        self.assertEqual(api[".md"]["levels"], ["text", "links"])
        self.assertEqual(web[".vue"]["levels"], ["ast", "calls"])
        self.assertEqual(web[".jsx"]["levels"], ["ast"])

    def test_files_no_parser_takes_are_named_with_the_reason(self):
        rep = coverage.report(self.projects)
        api = self.rows(rep, "api")
        self.assertEqual(api[".xyz"]["levels"], [])
        self.assertEqual(api[".xyz"]["why"], "no parser")
        self.assertEqual(api[""]["files"], 1)            # Makefile: no extension
        self.assertEqual(rep["api"]["unparsed"], 2)
        self.assertEqual(rep["web"]["unparsed"], 0)

    def test_a_missing_tool_is_the_reason(self):
        with open(os.path.join(self.d, "api", "docs", "deck.pdf"), "wb") as f:
            f.write(b"%PDF-1.4\n")
        with mock.patch.object(shutil, "which", return_value=None):
            rep = coverage.report(self.projects)
        row = self.rows(rep, "api")[".pdf"]
        self.assertEqual(row["levels"], [])
        self.assertIn("pdftotext", row["why"])

    def test_a_document_in_a_code_folder_says_where_it_should_be(self):
        with open(os.path.join(self.d, "api", "app", "README.md"), "w") as f:
            f.write("# x\n")
        rep = coverage.report({"api": {"code": [os.path.join(self.d, "api", "app")], "docs": []}})
        row = self.rows(rep, "api")[".md"]
        self.assertEqual(row["levels"], [])
        self.assertIn("docs", row["why"])

    def test_code_in_a_docs_folder_only_says_so(self):
        with open(os.path.join(self.d, "api", "docs", "example.php"), "w") as f:
            f.write("<?php\n")
        php = [r for r in coverage.report(self.projects)["api"]["rows"] if r["ext"] == ".php"]
        self.assertEqual(len(php), 2)
        self.assertIn("code outside the `code` folders", [r["why"] for r in php])

    def test_the_code_filter_applies(self):
        """What the build leaves out (vendor, *.json, secrets) is not a project file here either."""
        for rel in ("vendor/x.php", "package.json", ".env"):
            path = os.path.join(self.d, "api", "app", rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write("x\n")
        rep = coverage.report(self.projects)
        self.assertEqual(rep["api"]["files"] + rep["web"]["files"], len(FIXTURE))

    def test_a_folder_not_on_disk_is_reported(self):
        rep = coverage.report({"gone": {"code": [os.path.join(self.d, "nope")], "docs": []}})
        self.assertEqual(rep["gone"]["files"], 0)
        self.assertEqual(rep["gone"]["missing"], [os.path.join(self.d, "nope")])

    def test_a_project_with_a_scip_index_gets_the_scip_level(self):
        from test_scip import document, index, occurrence
        path = os.path.join(self.d, "web.scip")
        with open(path, "wb") as f:     # the index covers the .ts file, not the .vue one
            f.write(index([document("src/a.ts", [occurrence("s . . . a/f().", [0, 0, 1], 1)], [])]))
        rep = coverage.report(self.projects, scip={"web": [path]})
        web = self.rows(rep, "web")
        self.assertEqual(web[".ts"]["levels"], ["ast", "calls", "scip"])
        self.assertEqual(web[".vue"]["levels"], ["ast", "calls"])
        self.assertEqual(self.rows(rep, "api")[".php"]["levels"], ["ast", "routes", "calls", "data"])
        self.assertRegex(coverage.render(rep), r"\.ts\s+JavaScript/TypeScript\s+1\s+ast, calls, scip")
        self.assertEqual(coverage.parse_specs([f"scip:web={path}"])["web"]["scip"], [path])

    def test_render_is_a_small_table(self):
        out = coverage.render(coverage.report(self.projects))
        self.assertIn("api: 12 files, 2 not parsed", out)
        self.assertRegex(out, r"\.php\s+PHP\s+1\s+ast, routes, calls, data")
        self.assertRegex(out, r"\.xyz\s+-\s+1\s+not parsed: no parser")
        self.assertIn("web: 3 files", out)


class KiCoverageCommand(unittest.TestCase):
    def test_ki_coverage_prints_the_table_for_the_config(self):
        with tempfile.TemporaryDirectory() as d:
            write_fixture(d)
            home = os.path.join(d, "ki")
            os.makedirs(home)
            with open(os.path.join(home, "ki.projects.toml"), "w") as f:
                f.write(f'[[project]]\nname = "api"\ncode = ["{d}/api/app"]\ndocs = "{d}/api/docs"\n\n'
                        f'[[project]]\nname = "web"\ncode = ["{d}/web/src"]\n')
            p = subprocess.run(["bash", os.path.join(BIN, "ki"), "coverage"],
                               env={**os.environ, "KI_HOME": home}, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-800:])
        self.assertIn("api: 12 files, 2 not parsed", p.stdout)
        self.assertIn("web: 3 files", p.stdout)

    def test_ki_coverage_finds_the_scip_index_of_a_project(self):
        from test_scip import document, index, occurrence
        with tempfile.TemporaryDirectory() as d:
            write_fixture(d)
            home = os.path.join(d, "ki")
            os.makedirs(os.path.join(home, "scip"))
            with open(os.path.join(home, "scip", "web.typescript.scip"), "wb") as f:
                f.write(index([document("src/a.ts", [occurrence("s . . . a/f().", [0, 0, 1], 1)], [])]))
            with open(os.path.join(home, "ki.projects.toml"), "w") as f:
                f.write(f'[[project]]\nname = "web"\ncode = ["{d}/web/src"]\n')
            p = subprocess.run(["bash", os.path.join(BIN, "ki"), "coverage"],
                               env={**os.environ, "KI_HOME": home}, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr[-800:])
        self.assertRegex(p.stdout, r"\.ts\s+JavaScript/TypeScript\s+1\s+ast, calls, scip")


if __name__ == "__main__":
    unittest.main()
