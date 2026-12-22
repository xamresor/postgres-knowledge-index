"""Tests for bin/ki_api.py — the HTTP adapter.

Two things are worth locking. First, **routing is a pure function** (`dispatch`), so the surface can
be tested without opening a socket — that is why the logic lives outside the request handler.

Second, and more important, the **security policy**: this project's value is that the corpus never
leaves the machine, so binding off loopback without a token must be refused at startup rather than
warned about in a log. A future "just let me demo it quickly" change would have to delete a test.
"""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import socket
import threading
import unittest
from http.server import ThreadingHTTPServer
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
        ki_api.paths.stage_web()                  # what `ki open` does: the shell goes next to the data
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


class CrossSitePosts(unittest.TestCase):
    """A page of another site may send a POST to 127.0.0.1 from the browser of this machine. Without a token the
    tool ran; the page cannot read the answer, but a tool that writes has written."""
    INIT = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    def setUp(self):
        self.call = mock.patch.object(ki_core, "call_tool", return_value="OUT").start()
        self.addCleanup(mock.patch.stopall)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), ki_api.make_handler("127.0.0.1", None))
        mock.patch.object(srv.RequestHandlerClass, "log_message", lambda *a: None).start()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]

    def post(self, path: str, body: dict, **headers) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("POST", path, json.dumps(body), {k.replace("_", "-"): v for k, v in headers.items()})
        return conn.getresponse().status

    BODIES = {"/call": {"name": "search", "arguments": {"q": "x"}}, "/search": {"q": "x"},
              "/graph/explain": {"symbol": "x"}, "/mcp": INIT}

    def test_another_site_is_refused_on_every_route(self):
        for path, body in self.BODIES.items():
            for origin in ("https://evil.example", "http://127.0.0.1.evil.example", "null", "http://[", ""):
                for kind in ("text/plain", "application/json"):
                    with self.subTest(path=path, origin=origin, kind=kind):
                        self.assertEqual(self.post(path, body, Origin=origin, Content_Type=kind), 403)
        for path in ("/admin/rebuild", "/nope"):
            self.assertEqual(self.post(path, {}, Origin="https://evil.example"), 403)
        self.call.assert_not_called()

    def test_a_page_of_this_machine_sends_json(self):
        for path, body in self.BODIES.items():
            for origin in (f"http://127.0.0.1:{self.port}", "http://localhost:3000", "http://[::1]:8899"):
                with self.subTest(path=path, origin=origin):
                    self.assertEqual(self.post(path, body, Origin=origin, Content_Type="application/json"), 200)
                    self.assertEqual(self.post(path, body, Origin=origin,
                                               Content_Type="application/json; charset=utf-8"), 200)
                    self.assertEqual(self.post(path, body, Origin=origin, Content_Type="text/plain"), 415)

    def test_a_body_is_never_the_next_request(self):
        hidden = b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n"
        bad = b"POST /mcp HTTP/1.1\r\n%s\r\nContent-Length: %d"
        for head, status, why in (
                (b"GET /healthz HTTP/1.1\r\nConnection: keep-alive\r\nContent-Length: %d" % len(hidden), b"200", b"ok"),
                (b"POST /mcp HTTP/1.1\r\nTransfer-Encoding: chunked", b"400", b"not with Transfer-Encoding"),
                (bad % (b"no colon here", len(hidden)), b"400", b"malformed header"),
                (bad % (b"Transfer-Encoding : chunked", len(hidden)), b"400", b"malformed header"),
                (bad % (b"X: a\r\r", len(hidden)), b"400", b"malformed header")):
            with self.subTest(head), socket.create_connection(("127.0.0.1", self.port), 10) as s:
                s.sendall(head + b"\r\nHost: localhost\r\n\r\n" + hidden)
                out = b""
                with contextlib.suppress(ConnectionResetError):
                    while chunk := s.recv(65536):       # until the server closes
                        out += chunk
                self.assertEqual(out.count(b"HTTP/1."), 1, out)
                self.assertEqual(out.split()[1], status)
                self.assertIn(why, out)

    def test_a_client_without_an_origin_works_as_before(self):
        for path, body in self.BODIES.items():       # `curl -d` says application/x-www-form-urlencoded
            for headers in ({}, {"Content_Type": "application/x-www-form-urlencoded"}):
                with self.subTest(path=path, headers=headers):
                    self.assertEqual(self.post(path, body, **headers), 200)


class OwnPageOnAPublicName(unittest.TestCase):
    """Behind a proxy the server's own page has the public name as its Origin, and the request names the same
    host. That is the same site, not another one: its POSTs go on to the token check."""

    def test_the_same_host_is_the_same_site(self):
        ok = ki_api.origin_allowed
        self.assertTrue(ok("https://ki.example.org", "ki.example.org"))
        self.assertTrue(ok("https://ki.example.org:8443", "ki.example.org:8443"))
        self.assertTrue(ok("https://KI.example.org", "ki.example.org"))
        self.assertTrue(ok(None, "ki.example.org"))
        self.assertTrue(ok("http://localhost:3000", "127.0.0.1:8899"))

    def test_another_host_is_another_site(self):
        ok = ki_api.origin_allowed
        for origin in ("https://evil.example", "https://ki.example.org.evil.example", "null", "http://[", ""):
            with self.subTest(origin=origin):
                self.assertFalse(ok(origin, "ki.example.org"))
        self.assertFalse(ok("https://evil.example", None))
        self.assertFalse(ok("https://evil.example", ""))


class CallLimit(unittest.TestCase):
    def test_mcp_and_the_tool_routes_share_the_limit_of_a_caller(self):
        with mock.patch.dict(os.environ, {"KI_CALL_LIMIT": "2"}):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), ki_api.make_handler("127.0.0.1", "secret"))
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        got = []
        for path in ("/mcp", "/mcp/", "/mcp"):
            c = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=20)
            self.addCleanup(c.close)
            c.request("POST", path, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
                      {"Authorization": "Bearer secret", "Content-Type": "application/json"})
            r = c.getresponse()
            got.append((r.status, r.getheader("Retry-After") is not None))
        self.assertEqual(got, [(200, False), (200, False), (429, True)])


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


if __name__ == "__main__":
    unittest.main()
