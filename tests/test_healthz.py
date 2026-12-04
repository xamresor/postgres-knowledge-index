#!/usr/bin/env python3
"""GET /healthz: the probe of a load balancer or of Kubernetes (deploy/helm/knowledge-index).

It answers 200 `{"ok": true}` without a token, asks no webhook, opens no database connection and runs no
tool: a probe every few seconds must cost nothing, and a database outage must not make every replica look
dead at once (the servers start and serve while the database is down; each call meets the outage).
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from _kitest import BIN

import ki_api
import ki_core
import mcp_rpc


def load_script(name: str):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_") + "_healthz", os.path.join(BIN, name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


ki_http = load_script("ki-http")


class Webhook(BaseHTTPRequestHandler):
    calls = 0

    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        Webhook.calls += 1
        data = b'{"message": "Unauthenticated."}'
        self.send_response(401)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def serve(srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def get(url: str, token: str | None = None) -> tuple[int, object]:
    r = urllib.request.Request(url)
    if token:
        r.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except ValueError:
            return e.code, raw


class KiHttpHealthz(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.idp = serve(ThreadingHTTPServer(("127.0.0.1", 0), Webhook))
        auth = ki_http.Authenticator(url=f"http://127.0.0.1:{cls.idp.server_address[1]}/me")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.calls = []
        cls.patches = [mock.patch.object(ki_core, "call_tool", lambda *a, **k: cls.calls.append(a) or "x"),
                       mock.patch.object(ki_core, "warm_qmd", lambda: None)]
        for p in cls.patches:
            p.start()
        # oauth_env={} : no browser sign-in, so every other GET is a 404/405 of the server
        cls.srv = serve(ki_http.make_server("127.0.0.1", 0, auth,
                                            ki_http.Usage(os.path.join(cls.tmp.name, "u.json")),
                                            oauth_env={}, access=False))
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        for p in cls.patches:
            p.stop()
        for srv in (cls.srv, cls.idp):
            srv.shutdown()
            srv.server_close()
        cls.tmp.cleanup()

    def test_healthz_answers_without_a_token(self):
        before = Webhook.calls
        status, body = get(self.base + "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        self.assertEqual(Webhook.calls, before, "a probe never asks the permission webhook")
        self.assertEqual(self.calls, [], "a probe runs no tool")

    def test_healthz_ignores_a_bad_token(self):
        status, body = get(self.base + "/healthz", token="nope")
        self.assertEqual((status, body), (200, {"ok": True}))

    def test_other_paths_stay_closed(self):
        self.assertNotEqual(get(self.base + "/healthzz")[0], 200)
        self.assertNotEqual(get(self.base + "/healthz/x")[0], 200)


class KiApiHealthz(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.calls = []
        cls.patch = mock.patch.object(ki_core, "call_tool", lambda *a, **k: cls.calls.append(a) or "x")
        cls.patch.start()
        cls.srv = serve(mcp_rpc.QuietServer(("127.0.0.1", 0), ki_api.make_handler("127.0.0.1", "secret")))
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.patch.stop()
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_healthz_answers_without_the_token(self):
        self.assertEqual(get(self.base + "/healthz"), (200, {"ok": True}))
        self.assertEqual(self.calls, [])

    def test_health_still_needs_the_token(self):
        self.assertEqual(get(self.base + "/health")[0], 401)
        self.assertEqual(get(self.base + "/health", token="secret"), (200, {"ok": True}))


if __name__ == "__main__":
    unittest.main()
