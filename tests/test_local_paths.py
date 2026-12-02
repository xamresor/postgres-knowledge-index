"""The local stdio server tells the agent where the files of an answer live on this machine.

An answer names files relative to a project's code folders (`renget-api:app/Services/X.php`). In an A/B run
(2026-11-30) an agent with ki guessed `/private/projects/rentget/renget-api/app/...` from that and failed seven
reads in a row: the folder is `apps/api`. The stdio server runs where the code is, so it can say it."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import unittest
from unittest import mock

from _kitest import BIN

import ki_core

_loader = importlib.machinery.SourceFileLoader("ki_mcp_paths_test", os.path.join(BIN, "ki-mcp"))
ki_mcp = importlib.util.module_from_spec(importlib.util.spec_from_loader(_loader.name, _loader))
_loader.exec_module(ki_mcp)

ROOTS = {"shop-api": [("app", "/src/shop/apps/api/app"), ("routes", "/src/shop/apps/api/routes")],
         "shop-web": [("web", "/src/shop/apps/web")]}


def fake_roots(names):
    return {n: ROOTS[n] for n in names if n in ROOTS}


class LocalPaths(unittest.TestCase):
    def setUp(self):
        p1 = mock.patch.object(ki_core, "code_roots", fake_roots)
        p2 = mock.patch.object(ki_core, "PROJECTS", {"shop-api": {}, "shop-web": {}, "blog": {}})
        p1.start(), p2.start()
        self.addCleanup(mock.patch.stopall)

    def test_names_the_folders_of_the_projects_in_the_answer(self):
        note = ki_core.local_paths_note("[projects: shop-api]\n- .issue() [calls] app/Services/A.php:L3")
        self.assertIn("shop-api: app/ = /src/shop/apps/api/app/", note)
        self.assertIn("routes/ = /src/shop/apps/api/routes/", note)
        self.assertNotIn("shop-web", note)

    def test_nothing_when_no_project_is_named(self):
        self.assertEqual(ki_core.local_paths_note("(no results)"), "")

    def test_the_stdio_server_adds_it(self):
        with mock.patch.object(ki_core, "call_tool", lambda name, args: "shop-web:web/lib/api.ts:3: x"):
            reply = ki_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": "code_grep", "arguments": {"pattern": "x"}}})
        text = reply["result"]["content"][0]["text"]
        self.assertIn("shop-web: web/ = /src/shop/apps/web/", text)

    def test_off_switch(self):
        with mock.patch.dict(os.environ, {"KI_LOCAL_PATHS": "off"}), \
                mock.patch.object(ki_core, "call_tool", lambda name, args: "shop-web:web/lib/api.ts:3: x"):
            reply = ki_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": "code_grep", "arguments": {"pattern": "x"}}})
        self.assertNotIn("/src/shop", reply["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
