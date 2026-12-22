"""bin/ki-refresh notices a change in a code or docs folder that no git repository tracks."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from _kitest import BIN


class PlainFolders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        pkg = self.d / "pkg" / "bin"
        pkg.mkdir(parents=True)
        for f in ("ki-refresh", "paths.py", "ki_env.py"):
            shutil.copy2(os.path.join(BIN, f), pkg)
        (self.d / "pkg" / "VERSION").write_text("1.0.0\n")
        self.log = self.d / "ki.log"
        (pkg / "ki").write_text(f'#!/bin/sh\necho "$*" >> "{self.log}"\n')
        (pkg / "ki").chmod(0o755)
        self.script = pkg / "ki-refresh"
        self.docs = self.d / "my docs"
        (self.docs / "sub").mkdir(parents=True)
        (self.docs / "a.md").write_text("one\n")
        home = self.d / "ki"
        home.mkdir()
        (home / "ki.projects.toml").write_text(f'[[project]]\nname = "one"\ndocs = "{self.docs}"\n')
        self.env = {**os.environ, "KI_HOME": str(home), "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_CEILING_DIRECTORIES": str(self.d)}
        for key in ("KI_ROUTES_DIR", "KI_REFRESH_FOLDERS", "KI_DATABASE_URL"):
            self.env.pop(key, None)

    def tick(self, **env) -> int:
        """One tick of cron -> the number of builds so far."""
        p = subprocess.run(["bash", str(self.script)], env={**self.env, **env}, capture_output=True, text=True, timeout=60)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.docs), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       check=True, capture_output=True, env=self.env)

    def test_new_changed_and_removed_files(self):
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.tick(), 1)               # nothing changed
        (self.docs / "sub" / "b.md").write_text("two\n")
        self.assertEqual(self.tick(), 2)
        (self.docs / "a.md").write_text("one more\n")
        self.assertEqual(self.tick(), 3)
        (self.docs / "sub" / "b.md").unlink()
        self.assertEqual(self.tick(), 4)
        self.assertEqual(self.tick(), 4)

    def test_dependencies_do_not_count(self):
        self.assertEqual(self.tick(), 1)
        (self.docs / "node_modules").mkdir()
        (self.docs / "node_modules" / "x.js").write_text("x")
        self.assertEqual(self.tick(), 1)

    def test_the_kis_own_data_and_logs_do_not_start_the_next_build(self):
        (Path(self.env["KI_HOME"]) / "ki.projects.toml").write_text(f'[[project]]\nname = "one"\ncode = ["{self.d}"]\n')
        self.assertEqual(self.tick(), 1)               # the build writes ki/logs/ and ki.log below the folder
        self.assertEqual(self.tick(), 1)

    def test_a_checkout_counts_by_its_commit(self):
        self.git("init", "-q")
        self.git("add", "a.md")
        self.git("commit", "-qm", "one")
        self.assertEqual(self.tick(), 1)
        (self.docs / "a.md").write_text("not committed\n")
        self.assertEqual(self.tick(), 1)
        self.git("commit", "-qam", "two")
        self.assertEqual(self.tick(), 2)

    def test_a_folder_the_repository_ignores(self):
        self.git("init", "-q", str(self.d))
        self.assertEqual(self.tick(), 1)
        (self.docs / "a.md").write_text("changed\n")
        self.assertEqual(self.tick(), 2)

    def test_off(self):
        self.assertEqual(self.tick(KI_REFRESH_FOLDERS="off"), 1)
        (self.docs / "a.md").write_text("changed\n")
        self.assertEqual(self.tick(KI_REFRESH_FOLDERS="off"), 1)


if __name__ == "__main__":
    unittest.main()
