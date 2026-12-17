#!/usr/bin/env python3
"""Reading the code where it lives, for an agent that has no checkout: code_read, code_grep without the
add-on on a machine that has the code, docs_get from disk when the index keeps no text."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401

import addons
import ki_core


class CodeRead(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        files = {"api/app/Models/Vehicle.php": "".join(f"line {n}\n" for n in range(1, 201)),
                 "api/app/bootstrap/cache/routes.php": "secret routes\n",
                 "api/.env": "DB_PASSWORD=x\n",
                 "web/src/App.vue": "<template/>\n"}
        for rel, text in files.items():
            os.makedirs(os.path.dirname(os.path.join(self.tmp, rel)), exist_ok=True)
            with open(os.path.join(self.tmp, rel), "w") as f:
                f.write(text)
        roots = {"api": [("app", os.path.join(self.tmp, "api/app"))], "web": [("src", os.path.join(self.tmp, "web/src"))]}
        for p in (mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots}),
                  mock.patch.object(ki_core, "PROJECTS", {"api": [], "web": []})):
            p.start()
            self.addCleanup(p.stop)

    def read(self, args, allowed=None):
        return ki_core.code_read(args, allowed)

    def test_project_path_with_line_as_the_answers_write_it(self):
        out = self.read({"path": "api:app/Models/Vehicle.php:10", "lines": 3})
        # 2026-12-17: `project:path`, not the folder on the server
        self.assertTrue(out.startswith("api:app/Models/Vehicle.php:10-12\n"), out[:80])
        self.assertNotIn(self.tmp, out)
        self.assertIn("10| line 10", out)
        self.assertIn("... (more below: line 13)", out)

    def test_full_path_on_this_machine(self):
        out = self.read({"path": os.path.join(self.tmp, "api/app/Models/Vehicle.php"), "line": 199})
        self.assertIn("200| line 200", out)
        self.assertNotIn("more below", out)

    def test_lines_are_capped(self):
        with mock.patch.object(ki_core, "READ_MAX", 50):
            out = self.read({"path": "api:app/Models/Vehicle.php", "lines": 10_000})
        self.assertIn("50| line 50", out)
        self.assertNotIn("51| line 51", out)
        self.assertIn("... (more below: line 51)", out)

    def test_other_projects_traversal_and_hidden_files_are_refused(self):
        self.assertIn("no such file", self.read({"path": "api:app/Models/Vehicle.php"}, {"web"}))
        self.assertIn("no such file", self.read({"path": "api:app/../.env"}))
        self.assertIn("no such file", self.read({"path": os.path.join(self.tmp, "api/.env")}))
        self.assertIn("no such file", self.read({"path": "api:app/bootstrap/cache/routes.php"}))
        self.assertIn("no such file", self.read({"path": "/etc/passwd"}))

    def test_disk_tools_need_the_code_here_not_the_add_on(self):
        with mock.patch.object(addons, "on", return_value=False):
            self.assertTrue(ki_core.tool_on("code_grep"))
            self.assertTrue(ki_core.tool_on("code_read"))
            with mock.patch.object(ki_core, "code_roots", return_value={}):
                self.assertFalse(ki_core.tool_on("code_read"))
                self.assertFalse(ki_core.tool_on("code_grep"))


class DocsGetFromDisk(unittest.TestCase):
    def test_no_text_in_the_index_reads_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "limits.md")
            with open(path, "w") as f:
                f.write("# Limits\nten megabytes\n")
            stored = ("qmd://ki-api/limits.md  #abc\n---\n\n(the server keeps no document text: the add-on "
                      "`docs-text` is off. Read the file in your own checkout: ki-api/limits.md.)")
            with mock.patch.object(ki_core.pg_docs, "enabled", return_value=True), \
                    mock.patch.object(ki_core.pg_docs, "conn"), \
                    mock.patch.object(ki_core.pg_docs, "get", return_value=stored), \
                    mock.patch.object(ki_core, "_doc_file", return_value=path):
                out = ki_core.docs_get("qmd://ki-api/limits.md", None)
        self.assertIn("File: " + path, out)
        self.assertIn("ten megabytes", out)


if __name__ == "__main__":
    unittest.main()
