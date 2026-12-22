"""KI_READ_TOKEN: the key of ki-api that only reads. Real requests over a socket, a made-up plugin tool that writes."""
from __future__ import annotations

import http.client
import json
import threading
import types
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import ki_api
import ki_core

SCHEMA = {"type": "object", "properties": {}}
PUT = {"name": "t_put", "description": "", "inputSchema": SCHEMA, "annotations": {"readOnlyHint": False}}
MUTE = {"name": "t_mute", "description": "", "inputSchema": SCHEMA}      # says nothing: counts as one that writes
LIST = {"name": "t_list", "description": "", "inputSchema": SCHEMA, "annotations": {"readOnlyHint": True}}


class ReadKey(unittest.TestCase):
    def setUp(self):
        self.ran = ran = []
        mod = types.SimpleNamespace(call=lambda name, *a: ran.append(name) or f"{name} ran")
        extra = [PUT, MUTE, LIST]
        real = ki_core.tool_on
        for p in (mock.patch.object(ki_core, "TOOLS", ki_core.TOOLS + extra),
                  mock.patch.dict(ki_core.TOOLS_BY_NAME, {t["name"]: t for t in extra}),
                  mock.patch.dict(ki_core.PLUGIN_TOOLS, {t["name"]: mod for t in extra}),
                  mock.patch.object(ki_core, "tool_on", lambda n: n.startswith("t_") or n in ("batch", "run_code") or real(n))):
            p.start()
            self.addCleanup(p.stop)
        handler = ki_api.make_handler("0.0.0.0", "full", "read")
        handler.log_message = lambda *a: None
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=30)
        self.addCleanup(self.conn.close)

    def ask(self, key, path, body=None):
        """One connection for every request, as a client with keep-alive does."""
        self.conn.request("POST" if body is not None else "GET", path, json.dumps(body) if body is not None else None,
                          {"Authorization": f"Bearer {key}"})
        r = self.conn.getresponse()
        return r.status, json.loads(r.read())

    def rpc(self, key, method, params=None):
        return self.ask(key, "/mcp", {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})[1]["result"]

    def test_a_tool_that_writes_is_neither_listed_nor_run(self):
        names = {t["name"] for t in self.rpc("read", "tools/list")["tools"]}
        self.assertIn("t_list", names)
        self.assertIn("search", names)
        self.assertFalse(names & {"t_put", "t_mute"})
        self.assertFalse({t["name"] for t in self.ask("read", "/tools")[1]["tools"]} & {"t_put", "t_mute"})
        for name in ("t_put", "t_mute"):
            r = self.rpc("read", "tools/call", {"name": name, "arguments": {}})
            self.assertTrue(r["isError"])
            self.assertIn("only reads", r["content"][0]["text"])
            self.assertEqual(self.ask("read", "/call", {"name": name, "arguments": {}})[0], 400)
        self.assertEqual(self.ran, [])
        self.assertIn("t_list ran", self.rpc("read", "tools/call", {"name": "t_list", "arguments": {}})["content"][0]["text"])

    def test_not_from_inside_another_tool(self):
        r = self.rpc("read", "tools/call", {"name": "batch", "arguments": {"calls": [{"tool": "t_put"}, {"tool": "t_list"}]}})
        self.assertIn("only reads", r["content"][0]["text"])
        # run_code calls the tools from the thread of the request: a stand-in for the sandbox does the same
        with mock.patch.object(ki_core, "_run_sandbox", lambda code, allowed, caller:
                               ki_core.call_tool("t_put", {}, allowed, caller, nested=True)):
            r = self.rpc("read", "tools/call", {"name": "run_code", "arguments": {"code": "return 1"}})
        self.assertTrue(r["isError"])
        self.assertEqual(self.ran, ["t_list"])

    def test_the_full_key_still_writes_also_after_the_read_key_on_one_connection(self):
        self.rpc("read", "tools/call", {"name": "t_put", "arguments": {}})
        self.assertIn("t_put ran", self.rpc("full", "tools/call", {"name": "t_put", "arguments": {}})["content"][0]["text"])
        self.assertIn("t_put", {t["name"] for t in self.rpc("full", "tools/list")["tools"]})
        self.assertEqual(self.ask("other", "/tools")[0], 401)

    def test_it_needs_a_full_key_that_differs(self):
        ki_api.check_bind("0.0.0.0", "full", "read")
        for full in (None, "read"):
            with self.assertRaises(SystemExit):
                ki_api.check_bind("127.0.0.1", full, "read")


if __name__ == "__main__":
    unittest.main()
