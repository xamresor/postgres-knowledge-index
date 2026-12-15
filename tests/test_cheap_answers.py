"""Fewer agent turns per question: the costs that an A/B run (2026-11-30) found besides the answer itself.

* The main tools carry `_meta["anthropic/alwaysLoad"]`: Claude Code then shows them from the start instead of
  hiding them behind its tool search, which cost a turn in 0.8 of the runs.
* The local stdio server puts the source line next to each `file:Lnnn` of a graph answer, read from disk at
  answer time (the index stores no text). An agent read the files after nearly every answer to see the call.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import tempfile
import unittest
from unittest import mock

from _kitest import BIN

import ki_core

_loader = importlib.machinery.SourceFileLoader("ki_mcp_cheap_test", os.path.join(BIN, "ki-mcp"))
ki_mcp = importlib.util.module_from_spec(importlib.util.spec_from_loader(_loader.name, _loader))
_loader.exec_module(ki_mcp)

ALWAYS = {"graph_affected", "contracts_search", "graph_explain", "search"}


class AlwaysLoad(unittest.TestCase):
    @staticmethod
    def marked() -> set:
        return {t["name"] for t in ki_core.tools() if (t.get("_meta") or {}).get("anthropic/alwaysLoad")}

    def test_the_main_tools_are_loaded_up_front(self):
        # the tools that read code are offered only where the code is: both cases, whatever this machine holds
        with mock.patch.object(ki_core, "_local_code", lambda: False), \
                mock.patch.dict(os.environ, {"KI_ADDONS": "none"}):
            self.assertEqual(self.marked(), ALWAYS)
        with mock.patch.object(ki_core, "_local_code", lambda: True):
            self.assertEqual(self.marked(), ALWAYS | {"code_grep", "code_read"})

    def test_the_stdio_list_carries_the_mark(self):
        reply = ki_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: t for t in reply["result"]["tools"]}
        self.assertTrue(tools["graph_affected"]["_meta"]["anthropic/alwaysLoad"])


class SourceLines(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        app = os.path.join(self.tmp.name, "api", "app", "Services")
        os.makedirs(app)
        with open(os.path.join(app, "Flow.php"), "w") as f:
            f.write("<?php\nclass Flow {\n    function a() {\n        $this->release($rental);\n    }\n}\n")
        roots = {"shop-api": [("app", os.path.join(self.tmp.name, "api", "app"))]}
        p1 = mock.patch.object(ki_core, "code_roots", lambda names: {n: roots[n] for n in names if n in roots})
        p2 = mock.patch.object(ki_core, "PROJECTS", {"shop-api": {}})
        p1.start(), p2.start()
        self.addCleanup(mock.patch.stopall)

    def test_a_graph_answer_shows_the_line(self):
        answer = "[projects: shop-api]\n\n- .a() [calls] app/Services/Flow.php:L4\n- .b() [calls] app/Gone.php:L9"
        out = ki_core.with_source_lines(answer)
        self.assertIn("- .a() [calls] app/Services/Flow.php:L4\n    | $this->release($rental);", out)
        self.assertIn("app/Gone.php:L9", out)                 # a file that is not there: the line stays as it was

    def test_a_project_prefixed_path(self):
        out = ki_core.with_source_lines("callers: shop-api app/Services/Flow.php:L4")
        self.assertIn("| $this->release($rental);", out)

    def test_cap_on_lines(self):
        answer = "[projects: shop-api]\n" + "\n".join(f"- x{i} app/Services/Flow.php:L4" for i in range(100))
        out = ki_core.with_source_lines(answer)
        self.assertEqual(out.count("| $this->release"), ki_core.SOURCE_LINES_MAX)

    def test_the_stdio_server_adds_lines_to_graph_tools_only(self):
        answer = "[projects: shop-api]\n- .a() [calls] app/Services/Flow.php:L4"
        with mock.patch.object(ki_core, "call_tool", lambda name, args: answer):
            for tool, want in (("graph_affected", True), ("docs_get", False)):
                reply = ki_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                       "params": {"name": tool, "arguments": {"symbol": "a", "path": "x"}}})
                self.assertEqual("| $this->release" in reply["result"]["content"][0]["text"], want, tool)


if __name__ == "__main__":
    unittest.main()
