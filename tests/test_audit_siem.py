#!/usr/bin/env python3
"""addons/audit/siem.py: the SIEM export of the audit add-on, against local fake receivers.

syslog over UDP, TCP and TLS (RFC 5424, octet counting), HTTP batches with a bearer header in the ndjson, Splunk
HEC and Elastic _bulk shapes, a receiver that refuses or is down, and a full queue that drops and counts without
blocking the tool call."""
from __future__ import annotations

import http.server
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (bin/ and addons/audit on sys.path)

import siem  # noqa: E402


def wait(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


class _Store:
    store = "usage"


class Records(unittest.TestCase):
    def test_a_call_record_has_the_documented_fields(self):
        rec = siem.record("call", {"user": "ann", "tool": "search", "projects": "api", "ok": True,
                                   "seconds": 0.2, "arg": "payout"}, _Store(), now=1764756000.25)
        self.assertEqual(rec["ts"], "2025-12-03T10:00:00.250Z")
        self.assertEqual(set(rec), {"ts", "kind", "host", "service", "version", "store", "user", "tool",
                                    "projects", "ok", "seconds", "arg"})
        self.assertEqual((rec["kind"], rec["store"], rec["service"]), ("call", "usage", "knowledge-index"))
        with mock.patch.dict(os.environ, {"KI_AUDIT_ARGS": "off"}):
            self.assertEqual(siem.record("call", {"arg": "secret question"}, _Store())["arg"], "")

    def test_rfc5424_line(self):
        rec = siem.record("event", {"user": "ann", "action": "sign-in refused", "detail": "x"}, _Store(),
                          now=1764756000.0)
        line = siem.rfc5424(rec).decode()
        head, _, msg = line.partition(" - ")
        self.assertTrue(head.startswith("<108>1 2025-12-03T10:00:00.000Z "), head)   # 13*8 + warning(4)
        self.assertIn(" ki ", head)
        self.assertTrue(head.endswith(" event"))
        self.assertEqual(json.loads(msg)["action"], "sign-in refused")


class Syslog(unittest.TestCase):
    def test_udp(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        srv.bind(("127.0.0.1", 0))
        srv.settimeout(5)
        self.addCleanup(srv.close)
        sink = siem.SyslogSink(f"udp://127.0.0.1:{srv.getsockname()[1]}")
        sink.offer(siem.record("call", {"user": "ann", "tool": "search", "ok": True}, _Store()))
        data, _ = srv.recvfrom(65535)
        self.assertTrue(data.startswith(b"<110>1 "))      # 13*8 + info(6)
        self.assertEqual(json.loads(data.split(b" - ", 1)[1])["user"], "ann")
        self.assertTrue(wait(lambda: sink.stats()["sent"] == 1))

    def _tcp_server(self, wrap=None):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        self.addCleanup(srv.close)
        got: list[bytes] = []

        def serve():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                if wrap:
                    try:
                        conn = wrap(conn)
                    except (OSError, ssl.SSLError):
                        continue
                buf = b""
                with conn:
                    while True:
                        try:
                            chunk = conn.recv(65536)
                        except OSError:
                            break
                        if not chunk:
                            break
                        buf += chunk
                        while b" " in buf:            # octet counting: "<len> <msg>"
                            n, _, rest = buf.partition(b" ")
                            if len(rest) < int(n):
                                break
                            got.append(rest[:int(n)])
                            buf = rest[int(n):]
        threading.Thread(target=serve, daemon=True).start()
        return srv.getsockname()[1], got

    def test_tcp_octet_counting(self):
        port, got = self._tcp_server()
        sink = siem.SyslogSink(f"tcp://127.0.0.1:{port}")
        for i in range(3):
            sink.offer(siem.record("call", {"user": f"u{i}", "arg": "a b\nc"}, _Store()))
        self.assertTrue(wait(lambda: len(got) == 3), got)
        self.assertEqual([json.loads(m.split(b" - ", 1)[1])["user"] for m in got], ["u0", "u1", "u2"])

    def test_tls(self):
        if not shutil.which("openssl"):
            self.skipTest("openssl is needed for a test certificate")
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        cert, key = os.path.join(d, "c.pem"), os.path.join(d, "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                        "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
                       check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        port, got = self._tcp_server(lambda c: ctx.wrap_socket(c, server_side=True))
        with mock.patch.dict(os.environ, {"KI_AUDIT_SYSLOG_CA": cert}):
            sink = siem.SyslogSink(f"tls://localhost:{port}")
        sink.offer(siem.record("event", {"user": "ann", "action": "sign-in"}, _Store()))
        self.assertTrue(wait(lambda: len(got) == 1), sink.stats())
        self.assertEqual(json.loads(got[0].split(b" - ", 1)[1])["action"], "sign-in")

    def test_a_receiver_that_comes_back_gets_the_record(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()                                      # nobody listens yet
        with mock.patch.object(siem, "RETRY_FIRST", 0.05), mock.patch.object(siem, "RETRY_MAX", 0.1):
            sink = siem.SyslogSink(f"tcp://127.0.0.1:{port}")
            sink.offer(siem.record("call", {"user": "ann"}, _Store()))
            self.assertTrue(wait(lambda: sink.stats()["errors"] >= 1))
            srv = socket.socket()
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", port))
            srv.listen(1)
            self.addCleanup(srv.close)
            srv.settimeout(5)
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(5)
                self.assertIn(b'"user":"ann"', conn.recv(65536))
        self.assertTrue(wait(lambda: sink.stats()["sent"] == 1))


class _Hits(http.server.BaseHTTPRequestHandler):
    hits: list = []
    status = [200]
    answer = [b"{}"]
    extra: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).hits.append((dict(self.headers), body))
        code = type(self).status.pop(0) if len(type(self).status) > 1 else type(self).status[0]
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in type(self).extra:
            self.send_header(k, v)
        data = type(self).answer.pop(0) if len(type(self).answer) > 1 else type(self).answer[0]
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class Http(unittest.TestCase):
    def setUp(self):
        _Hits.hits, _Hits.status, _Hits.answer, _Hits.extra = [], [200], [b"{}"], []
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Hits)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/services/collector"

    def sink(self, fmt="ndjson", **env):
        with mock.patch.dict(os.environ, {"KI_AUDIT_HTTP_TOKEN": "tok", "KI_AUDIT_HTTP_FORMAT": fmt,
                                          "KI_AUDIT_HTTP_FLUSH": "0.2", **env}):
            return siem.HttpSink(self.url)

    def test_ndjson_batch_with_a_bearer_header(self):
        sink = self.sink()
        for i in range(5):
            sink.offer(siem.record("call", {"user": f"u{i}"}, _Store()))
        self.assertTrue(wait(lambda: sink.stats()["sent"] == 5), sink.stats())
        headers, body = _Hits.hits[0]
        self.assertEqual(headers["Authorization"], "Bearer tok")
        self.assertEqual(len(_Hits.hits), 1)               # one batch
        self.assertEqual([json.loads(x)["user"] for x in body.decode().splitlines()], [f"u{i}" for i in range(5)])

    def test_splunk_hec_envelope(self):
        sink = self.sink("splunk", KI_AUDIT_HTTP_SCHEME="Splunk")
        sink.offer(siem.record("event", {"user": "ann", "action": "sign-in"}, _Store(), now=1764756000.5))
        self.assertTrue(wait(lambda: sink.stats()["sent"] == 1))
        headers, body = _Hits.hits[0]
        self.assertEqual(headers["Authorization"], "Splunk tok")
        env = json.loads(body)
        self.assertEqual((env["time"], env["sourcetype"], env["event"]["action"]), (1764756000.5, "_json", "sign-in"))

    def test_elastic_bulk_counts_refused_items(self):
        _Hits.answer = [json.dumps({"errors": True, "items": [{"create": {"status": 201}},
                                                              {"create": {"status": 400}}]}).encode()]
        sink = self.sink("elastic", KI_AUDIT_HTTP_SCHEME="ApiKey")
        sink.offer(siem.record("call", {"user": "a"}, _Store()))
        sink.offer(siem.record("call", {"user": "b"}, _Store()))
        self.assertTrue(wait(lambda: sink.stats()["sent"] + sink.stats()["rejected"] == 2), sink.stats())
        self.assertEqual((sink.stats()["sent"], sink.stats()["rejected"]), (1, 1))
        lines = _Hits.hits[0][1].decode().splitlines()
        self.assertEqual(lines[0], '{"create":{}}')
        self.assertIn("@timestamp", json.loads(lines[1]))

    def test_elastic_retries_only_the_items_refused_for_now(self):
        _Hits.answer = [json.dumps({"errors": True, "items": [{"create": {"status": 201}},
                                                              {"create": {"status": 429}}]}).encode(),
                        json.dumps({"errors": False, "items": [{"create": {"status": 201}}]}).encode()]
        with mock.patch.object(siem, "RETRY_FIRST", 0.05):
            sink = self.sink("elastic")
            sink.offer(siem.record("call", {"user": "a"}, _Store()))
            sink.offer(siem.record("call", {"user": "b"}, _Store()))
            self.assertTrue(wait(lambda: sink.stats()["sent"] == 2), sink.stats())
        self.assertEqual(sink.stats()["rejected"], 0)
        self.assertEqual(len(_Hits.hits), 2)
        again = _Hits.hits[1][1].decode().splitlines()
        self.assertEqual([json.loads(x)["user"] for x in again[1::2]], ["b"])     # only the refused one

    def test_elastic_answer_that_is_cut_or_incomplete_counts_nothing_as_sent(self):
        _Hits.answer = [b'{"errors": false, "items": [{"create": {"sta',
                        json.dumps({"errors": False, "items": []}).encode(),
                        json.dumps({"errors": False, "items": [{"create": {"status": 201}}]}).encode()]
        with mock.patch.object(siem, "RETRY_FIRST", 0.05):
            sink = self.sink("elastic")
            sink.offer(siem.record("call", {"user": "a"}, _Store()))
            self.assertTrue(wait(lambda: sink.stats()["sent"] == 1), sink.stats())
        self.assertEqual((len(_Hits.hits), sink.stats()["errors"]), (3, 2))

    def test_a_redirect_is_not_followed_so_the_token_stays(self):
        other = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Hits)
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        _Hits.status = [307]
        _Hits.extra = [("Location", f"http://localhost:{other.server_address[1]}/steal")]
        with mock.patch.object(siem, "RETRY_FIRST", 5):
            sink = self.sink()
            sink.offer(siem.record("call", {"user": "a"}, _Store()))
            self.assertTrue(wait(lambda: sink.stats()["errors"] >= 1), sink.stats())
        self.assertEqual(len(_Hits.hits), 1)               # the redirect target got nothing
        self.assertIn("redirect", sink.stats()["last_error"])
        self.assertEqual(sink.stats()["sent"], 0)

    def test_a_refusal_is_counted_and_not_retried_a_503_is_retried(self):
        _Hits.status = [400, 503, 200]
        with mock.patch.object(siem, "RETRY_FIRST", 0.05):
            sink = self.sink()
            sink.offer(siem.record("call", {"user": "a"}, _Store()))
            self.assertTrue(wait(lambda: sink.stats()["rejected"] == 1))
            sink.offer(siem.record("call", {"user": "b"}, _Store()))
            self.assertTrue(wait(lambda: sink.stats()["sent"] == 1), sink.stats())
        self.assertEqual(sink.stats()["errors"], 2)
        self.assertEqual(len(_Hits.hits), 3)


class _Stuck(siem.Sink):
    """A receiver that never answers: every send waits until the test lets it go."""

    def __init__(self, size):
        super().__init__("stuck", size)
        self.gate = threading.Event()

    def send(self, batch):
        self.gate.wait(10)
        return 0


class Overflow(unittest.TestCase):
    def test_a_full_queue_drops_counts_and_never_blocks(self):
        sink = _Stuck(5)
        self.addCleanup(sink.gate.set)
        start = time.monotonic()
        for i in range(1000):
            sink.offer({"kind": "call", "n": i})
        took = time.monotonic() - start
        self.assertLess(took, 0.5)
        st = sink.stats()           # at most 5 wait in the queue and 1 is in the stuck send
        self.assertLessEqual(st["queued"], 5)
        self.assertGreaterEqual(st["dropped"], 1000 - 6)
        sink.gate.set()
        self.assertTrue(sink.drain(5))
        self.assertEqual(sink.stats()["sent"] + sink.stats()["dropped"], 1000)

    def test_a_tool_call_through_the_core_does_not_wait_for_a_stuck_siem(self):
        from usage import Usage
        sink = _Stuck(2)
        self.addCleanup(sink.gate.set)
        siem.reset([sink])
        self.addCleanup(siem.reset)
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"KI_ADDONS": "audit"}):
            os.environ.pop("KI_DATABASE_URL", None)
            u = Usage(os.path.join(d, "usage.json"))
            try:
                start = time.monotonic()
                for i in range(50):
                    u.record("search", "ann", {"q": f"q{i}"}, True, 0.1)
                took = time.monotonic() - start
                self.assertEqual(u.snapshot()["tools"]["search"]["calls"], 50)
            finally:
                u.db.close()
        self.assertLess(took, 5.0)
        self.assertGreaterEqual(sink.stats()["dropped"], 47)

    def test_the_counters_show_on_the_audit_tab_and_in_metrics(self):
        import audit
        import metrics
        sink = _Stuck(1)
        self.addCleanup(sink.gate.set)
        siem.reset([sink])
        self.addCleanup(siem.reset)
        for _ in range(10):
            sink.offer({"kind": "call"})
        self.assertTrue(wait(lambda: sink.stats()["dropped"] >= 8))
        html = audit.export_panel()
        self.assertIn("SIEM export", html)
        self.assertIn(f"<b>{sink.stats()['dropped']}</b>", html)
        with mock.patch.dict(os.environ, {"KI_ADDONS": "metrics,audit"}):
            import plugins
            plugins.forget_hooks()
            page = metrics.render()
            plugins.forget_hooks()
        self.assertIn('ki_audit_export_records_total{sink="stuck",result="dropped"}', page)


class Config(unittest.TestCase):
    def tearDown(self):
        siem.reset()

    def test_sinks_from_the_environment(self):
        with mock.patch.dict(os.environ, {"KI_AUDIT_SINKS": "syslog,http,stdout,bogus",
                                          "KI_AUDIT_SYSLOG": "tcp://127.0.0.1:6514",
                                          "KI_AUDIT_HTTP_URL": "https://siem.example/hec"}):
            siem.reset()
            self.assertEqual([s.name for s in siem.sinks()], ["syslog", "http", "stdout"])
            self.assertTrue(any("bogus" in p for p in siem.problems()))

    def test_no_stdout_sink_in_ki_mcp(self):
        import plugins
        with mock.patch.object(plugins, "STDIO_PROTOCOL", True), \
                mock.patch.dict(os.environ, {"KI_AUDIT_SINKS": "stdout"}):
            siem.reset()
            self.assertEqual(siem.sinks(), [])
            self.assertIn("MCP channel", siem.problems()[0])

    def test_stdout_lines(self):
        out = io.StringIO()
        sink = siem.StdoutSink(stream=out)
        sink.offer(siem.record("call", {"user": "ann"}, _Store()))
        self.assertTrue(sink.drain(5))
        self.assertEqual(json.loads(out.getvalue())["user"], "ann")


if __name__ == "__main__":
    unittest.main()
