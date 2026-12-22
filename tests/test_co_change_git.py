"""The add-on co-change gives git a time limit: a git that hangs must not hold the build."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import types
import unittest
from unittest import mock

from _kitest import ADDONS, load_script


class GitTimeLimit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cc = load_script(os.path.join(ADDONS, "co-change", "plugin.py"), "ki_test_co_change")
        self.core = types.SimpleNamespace(GRAPH=os.path.join(tmp.name, "graph.json"), GIT_SAFE=())

    def build(self, hangs: str) -> tuple[dict, str, list]:
        """A build over the folders /a and /b, where `git <hangs>` in /a never ends."""
        limits = []

        def git(cmd, timeout=None, **kw):
            limits.append(timeout)
            folder, command = cmd[2], cmd[3]
            if (folder, command) == ("/a", hangs):
                raise subprocess.TimeoutExpired(cmd, timeout)
            out = f"{folder}\n" if command == "rev-parse" else "@@\nx.py\ny.py\n" * 3
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        said = io.StringIO()
        with mock.patch.object(self.cc.subprocess, "run", git), contextlib.redirect_stdout(said), \
                mock.patch.object(self.cc, "_code_dirs", lambda core: {"a": ["/a"], "b": ["/b"]}):
            self.cc.build(self.core)
        with open(self.cc._store(self.core)) as f:
            return json.load(f), said.getvalue(), limits

    def test_a_git_that_hangs_leaves_out_its_repository_only(self):
        for command in ("rev-parse", "log"):
            with self.subTest(command):
                stored, said, limits = self.build(command)
                self.assertTrue(all(limits), limits)
                self.assertEqual([p[:2] for p in stored["pairs"]], [["b:b/x.py", "b:b/y.py"]])
                self.assertIn(f"git {command} in /a", said)


if __name__ == "__main__":
    unittest.main()
