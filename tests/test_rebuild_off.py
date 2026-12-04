#!/usr/bin/env python3
"""KI_REBUILD=off: the server does not build. In Kubernetes (deploy/helm/knowledge-index) the builds run in
a CronJob that owns the build cache; a replica that started `ki-refresh --force` itself would build without
that cache and without the build lock of the job."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import admin
import ki_core


class RebuildOff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.makedirs(os.path.join(self.tmp.name, "logs"))
        for p in (mock.patch.object(ki_core, "KI", self.tmp.name),
                  mock.patch.dict(os.environ, {"KI_REBUILD": "off"})):
            p.start()
            self.addCleanup(p.stop)
        admin._rebuild_proc = None
        self.marker = os.path.join(self.tmp.name, "ran")
        self.script = os.path.join(self.tmp.name, "fake-refresh")
        with open(self.script, "w", encoding="utf-8") as f:
            f.write(f'#!/usr/bin/env bash\ntouch "{self.marker}"; echo $$ >"$KI_REFRESH_ACK"\n')
        os.chmod(self.script, 0o755)

    def test_the_button_starts_nothing(self):
        msg = admin.rebuild(self.script)
        self.assertIn("does not build", msg)
        self.assertIsNone(admin._rebuild_proc)
        self.assertFalse(os.path.exists(self.marker))

    def test_the_status_page_shows_no_button(self):
        self.assertFalse(admin.rebuild_allowed())
        with mock.patch.dict(os.environ, {"KI_REBUILD": "on"}):
            self.assertTrue(admin.rebuild_allowed())
        with mock.patch.dict(os.environ):
            os.environ.pop("KI_REBUILD", None)
            self.assertTrue(admin.rebuild_allowed())


if __name__ == "__main__":
    unittest.main()
