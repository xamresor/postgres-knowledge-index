"""Tests for bin/ki_api.py — the HTTP adapter.

Two things are worth locking. First, **routing is a pure function** (`dispatch`), so the surface can
be tested without opening a socket — that is why the logic lives outside the request handler.

Second, and more important, the **security policy**: this project's value is that the corpus never
leaves the machine, so binding off loopback without a token must be refused at startup rather than
warned about in a log. A future "just let me demo it quickly" change would have to delete a test.
"""
from __future__ import annotations

import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

import ki_api
import ki_core


class BindPolicyTest(unittest.TestCase):
    def test_loopback_without_a_token_is_allowed(self):
        ki_api.check_bind("127.0.0.1", None)   # must not raise
        ki_api.check_bind("::1", None)
        ki_api.check_bind("localhost", None)

    def test_public_bind_without_a_token_is_refused(self):
        for host in ("0.0.0.0", "192.168.1.10", "::"):
            with self.subTest(host=host), self.assertRaises(SystemExit) as ctx:
                ki_api.check_bind(host, None)
            self.assertIn("token", str(ctx.exception).lower())

    def test_public_bind_with_a_token_is_allowed(self):
        ki_api.check_bind("0.0.0.0", "secret")  # must not raise


class HostPolicyTest(unittest.TestCase):
    """A tokenless server answers only loopback names: a website that rebinds its own domain to
    127.0.0.1 must not be able to read the index (or the dashboard, which carries its data)."""

    def test_loopback_names_pass(self):
        for host in ("127.0.0.1:8899", "localhost:8899", "[::1]:8899", "localhost"):
            with self.subTest(host=host):
                self.assertTrue(ki_api.host_allowed(None, host))

    def test_other_names_are_refused_without_a_token(self):
        for host in ("evil.example:8899", "127.0.0.1.evil.example", "", None):
            with self.subTest(host=host):
                self.assertFalse(ki_api.host_allowed(None, host))

    def test_a_token_takes_over_from_the_host_check(self):
        self.assertTrue(ki_api.host_allowed("secret", "ki.internal:8899"))


class StaticFileTest(unittest.TestCase):
    """The dashboard is served so its search can share an origin with /search — but only the dashboard."""

    def test_the_shell_is_served(self):
        self.assertEqual(ki_api.static_file("/web/app.js").name, "app.js")

    def test_paths_cannot_walk_out_of_their_root(self):
        for path in ("/web/../bin/ki_api.py", "/web/%2e%2e/ki.projects.toml",
                     "/graphify-out/ki-graph-data/../graph.json"):
            with self.subTest(path=path):
                self.assertIsNone(ki_api.static_file(path))

    def test_only_the_split_viz_data_is_served_from_the_output_dir(self):
        self.assertIsNone(ki_api.static_file("/graphify-out/graph.json"))
        self.assertIsNone(ki_api.static_file("/graphify-out/GRAPH_REPORT.md"))

    def test_unknown_paths_are_not_files(self):
        self.assertIsNone(ki_api.static_file("/etc/passwd"))


class AuthTest(unittest.TestCase):
    def test_loopback_needs_no_header_when_no_token_is_configured(self):
        self.assertTrue(ki_api.authorized("127.0.0.1", None, None))

    def test_non_loopback_without_a_token_configured_is_never_authorized(self):
        """Defence in depth: even if check_bind were bypassed, requests still do not pass."""
        self.assertFalse(ki_api.authorized("0.0.0.0", None, None))

    def test_token_is_required_once_configured_even_on_loopback(self):
        self.assertFalse(ki_api.authorized("127.0.0.1", "secret", None))
        self.assertTrue(ki_api.authorized("127.0.0.1", "secret", "Bearer secret"))

    def test_bearer_prefix_is_optional_and_case_insensitive(self):
        self.assertTrue(ki_api.authorized("127.0.0.1", "secret", "secret"))
        self.assertTrue(ki_api.authorized("127.0.0.1", "secret", "bearer secret"))

    def test_wrong_token_fails(self):
        self.assertFalse(ki_api.authorized("127.0.0.1", "secret", "Bearer nope"))


class DispatchTest(unittest.TestCase):
    def setUp(self):
        self.call = mock.patch.object(ki_core, "call_tool", return_value="OUT").start()
        self.addCleanup(mock.patch.stopall)

    def test_health_and_version_need_no_core(self):
        self.assertEqual(ki_api.dispatch("GET", "/health", {}, {}), {"ok": True})
        info = ki_api.dispatch("GET", "/version", {}, {})
        self.assertIn("repo", info)
        self.assertIn("api_contract", info)

    def test_tools_publishes_the_same_list_mcp_does(self):
        payload = ki_api.dispatch("GET", "/tools", {}, {})
        self.assertEqual(payload["tools"], ki_core.tools(),
                         "the same list the MCP servers publish (the core plus the add-ons that are on)")

    def test_generic_call_is_the_mcp_shape(self):
        out = ki_api.dispatch("POST", "/call", {}, {"name": "search", "arguments": {"q": "x"}})
        self.assertEqual(out, {"text": "OUT"})
        self.call.assert_called_once_with("search", {"q": "x"})

    def test_ergonomic_aliases_map_to_tools(self):
        for path, tool in ki_api.ROUTES.items():
            with self.subTest(path=path):
                self.call.reset_mock()
                ki_api.dispatch("POST", path, {}, {"q": "x"})
                self.assertEqual(self.call.call_args[0][0], tool)

    def test_doc_takes_its_path_from_the_query_string(self):
        ki_api.dispatch("GET", "/doc", {"path": "a/b.md"}, {})
        self.call.assert_called_once_with("docs_get", {"path": "a/b.md", "whole": True})

    def test_unknown_route_is_404(self):
        with self.assertRaises(ki_api.ApiError) as ctx:
            ki_api.dispatch("GET", "/nope", {}, {})
        self.assertEqual(ctx.exception.status, 404)

    def test_method_matters(self):
        with self.assertRaises(ki_api.ApiError):
            ki_api.dispatch("GET", "/search", {}, {})

    def test_tool_errors_propagate_for_the_handler_to_turn_into_400(self):
        self.call.side_effect = ki_core.ToolError("search: 'q' is required")
        with self.assertRaises(ki_core.ToolError):
            ki_api.dispatch("POST", "/search", {}, {})


class BodyParsingTest(unittest.TestCase):
    def test_empty_body_is_an_empty_dict(self):
        self.assertEqual(ki_api._json_body(b""), {})

    def test_invalid_json_is_a_400_not_a_500(self):
        with self.assertRaises(ki_api.ApiError) as ctx:
            ki_api._json_body(b"{nope")
        self.assertEqual(ctx.exception.status, 400)

    def test_a_json_array_is_rejected(self):
        with self.assertRaises(ki_api.ApiError):
            ki_api._json_body(b"[1,2]")


if __name__ == "__main__":
    unittest.main()


class LocalMcpAndAdmin(unittest.TestCase):
    """POST /mcp and the local admin pages of bin/ki_api.py."""

    def test_mcp_messages(self):
        from unittest import mock
        init = ki_api.mcp({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "ki")
        tools = ki_api.mcp({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        self.assertIn("run_code", [t["name"] for t in tools])
        with mock.patch.object(ki_api.ki_core, "call_tool", lambda n, a: f"{n} ok"):
            call = ki_api.mcp({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                               "params": {"name": "version", "arguments": {}}})
        self.assertEqual(call["result"]["content"][0]["text"], "version ok")
        self.assertIsNone(ki_api.mcp({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(ki_api.mcp({"jsonrpc": "2.0", "id": 4, "method": "nope"})["error"]["code"], -32601)

    def test_the_tools_page_runs_a_tool_as_the_local_caller(self):
        from unittest import mock
        import admin
        tools = ki_api.ki_core.tools()
        with mock.patch.object(ki_api.ki_core, "call_tool", lambda n, a: f"{n} ok"):
            status, ran, note = admin.run_tool({"tool": "version", "args": ""}, tools, ki_api.mcp)
        self.assertEqual((status, note), (200, ""))
        self.assertEqual(ran["result"]["content"][0]["text"], "version ok")
        page = admin.tools_page("", ki_api.CSRF, tools, ran).decode()
        self.assertIn("version ok", page)
        self.assertIn("ended: ok", page)
        sent = []
        self.assertEqual(admin.run_tool({"tool": "nope", "args": "{}"}, tools, sent.append)[0], 400)
        self.assertEqual(admin.run_tool({"tool": "version", "args": "[1]"}, tools, sent.append)[0], 400)
        self.assertEqual(sent, [])                               # nothing was called

    def test_admin_form_token_is_per_process_and_long(self):
        self.assertGreaterEqual(len(ki_api.CSRF), 24)
