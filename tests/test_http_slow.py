#!/usr/bin/env python3
"""Item 11 of the security audit 2026-11-26: a slow sender does not hold a thread for long.

The idle timeout (KI_HTTP_IDLE_TIMEOUT) resets with every byte, so one byte a few seconds apart held a
thread for ever. KI_HTTP_REQUEST_TIMEOUT is the total time to read one request (line, headers, body)."""
from __future__ import annotations

import socket
import threading
import time
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401
from test_oauth import ki_http


class SlowSender(unittest.TestCase):
    def test_a_request_that_trickles_in_is_cut_after_the_total_limit(self):
        with mock.patch.object(ki_http, "REQUEST_TIMEOUT", 0.8), \
                mock.patch.object(ki_http.Handler, "timeout", 5.0):
            srv = ki_http.make_server("127.0.0.1", 0, ki_http.Authenticator(url="http://127.0.0.1:1/x"),
                                      None, oauth_env={}, admins=set(), access=False)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                s = socket.create_connection(srv.server_address, timeout=5)
                s.sendall(b"GET /health HTTP/1.1\r\nX-Slow: ")
                start, closed = time.monotonic(), False
                while time.monotonic() - start < 4:
                    try:
                        s.sendall(b"a")                  # a byte every 0.2 s: the idle timeout never fires
                        time.sleep(0.2)
                    except OSError:
                        closed = True
                        break
                    s.settimeout(0.01)
                    try:
                        s.recv(1)                        # any answer or an end: the server is done with us
                        closed = True
                        break
                    except (socket.timeout, TimeoutError):
                        pass
                self.assertTrue(closed, "the server still waits after 4 s")
                self.assertLess(time.monotonic() - start, 3)
                s.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_a_normal_request_is_not_cut(self):
        with mock.patch.object(ki_http, "REQUEST_TIMEOUT", 0.8):
            srv = ki_http.make_server("127.0.0.1", 0, ki_http.Authenticator(url="http://127.0.0.1:1/x"),
                                      None, oauth_env={}, admins=set(), access=False)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                s = socket.create_connection(srv.server_address, timeout=5)
                s.sendall(b"GET /nowhere HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                self.assertTrue(s.recv(100).startswith(b"HTTP/1.1 "))
                s.close()
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
