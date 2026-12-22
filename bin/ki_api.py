#!/usr/bin/env python3
"""HTTP adapter — so **scripts** (bash, python, CI, cron) can run the same search as agents do.

Same core as the MCP adapter (`ki_core.call_tool`), same schemas (`ki_core.TOOLS`), so the two
surfaces are identical by construction rather than by discipline.

    bin/ki-api                      # 127.0.0.1:8899, no token needed (loopback only)
    bin/ki-api --port 9000
    bin/ki-api --bind 0.0.0.0 --token secret   # a token is MANDATORY off loopback

Endpoints — the MCP shape plus ergonomic aliases:

    GET  /health                     -> {"ok": true}
    GET  /healthz                    -> {"ok": true}, without the token: the probe of Kubernetes
    GET  /version                    -> {"repo", "api_contract", "collection", "aliases"}
    GET  /tools                      -> the same schema list MCP publishes
    POST /call        {name, arguments}          -> {"text": …}   (the generic MCP-shaped call)
    POST /search      {q, domain, scope, …}     -> {"text": …}
    POST /graph/path  {from, to}                -> {"text": …}
    POST /graph/explain   {symbol}              -> {"text": …}
    POST /graph/affected  {symbol}              -> {"text": …}
    GET  /doc?path=…                            -> {"text": …}
    GET  /  and  /web/…, /graphify-out/…        -> the dashboard, so its docs search can call /search;
                                                   with --token these files need the token too
    POST /mcp         MCP JSON-RPC (initialize, tools/list, tools/call): an MCP client over HTTP; the
                                                   message rules and batch limits of bin/mcp_rpc.py
    GET  /admin, /admin/index, /admin/usage, /admin/tools -> the admin pages, local mode only (no token, loopback):
                                                   no sign-in, this machine is the trust boundary

Serving the dashboard from here is what lets the page search docs: the page and the API share one
origin, so no CORS header is ever sent. A CORS header would let any website open in the same browser
read the index from 127.0.0.1 — the opposite of the point.

Why the security defaults are strict: this project's whole value is that the corpus never leaves the
machine. A knowledge index bound to the world without a token would be exactly the leak it exists to
prevent — so binding off loopback without a token is refused at startup, not warned about in a log.
For the same reason a tokenless server answers only requests addressed to a loopback name (the `Host`
header): otherwise a website could point its own domain at 127.0.0.1 (DNS rebinding) and read it.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import argparse
import hmac
import json
import os
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler

import admin
import ki_core
import mcp_rpc
import paths
import pg
import tuning
import warm

LOOPBACK = ("127.0.0.1", "::1", "localhost")
MAX_BODY = 1024 * 1024   # bytes of one request body, the same as bin/ki-http

# path -> tool name, for the ergonomic aliases. `/call` covers everything else.
ROUTES = {
    "/search": "search",
    "/graph/path": "graph_path",
    "/graph/explain": "graph_explain",
    "/graph/affected": "graph_affected",
}


# What the dashboard needs, and nothing more: the shell and the split viz data. Not graph.json.
STATIC_TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}
DATA_FILES = ("ki-manifest.js", "ki-status.js")


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def check_bind(host: str, token: str | None, read_token: str | None = None) -> None:
    """Refuse an unauthenticated non-loopback bind. Called before the socket is opened."""
    if read_token and (not token or hmac.compare_digest(read_token.encode(), token.encode())):
        raise SystemExit("KI_READ_TOKEN needs KI_API_TOKEN, and the two must differ: "
                         "otherwise the key that should only read would do everything.")
    if host not in LOOPBACK and not token:
        raise SystemExit(
            f"refusing to bind {host} without a token: this exposes the whole index.\n"
            f"Pass --token (or set KI_API_TOKEN), or bind 127.0.0.1 and tunnel over SSH."
        )


def authorized(host: str, token: str | None, header: str | None) -> bool:
    """Loopback needs no token (the process boundary is the trust boundary); anything else does."""
    if not token:
        return host in LOOPBACK
    if not header:
        return False
    supplied = header[7:] if header.lower().startswith("bearer ") else header
    return hmac.compare_digest(supplied.encode(), token.encode())   # the time tells nothing about the token


def host_allowed(token: str | None, host_header: str | None) -> bool:
    """Without a token the trust boundary is "a request to this machine by a loopback name". A request
    whose Host is some other domain reached us through DNS rebinding, so it is refused."""
    if token:
        return True
    name = urllib.parse.urlsplit("//" + (host_header or "")).hostname or ""
    return name in LOOPBACK


def static_file(path: str):
    """URL path -> a file of the dashboard, or None. Only the shell and the split viz data are served;
    the resolved file must stay inside its root, so `..` cannot walk out of it."""
    roots = {"/web/": paths.web_staged(), "/graphify-out/": paths.out_dir()}
    for prefix, root in roots.items():
        if not path.startswith(prefix):
            continue
        rel = urllib.parse.unquote(path[len(prefix):])
        if prefix == "/graphify-out/" and not (rel in DATA_FILES or rel.startswith("ki-graph-data/")):
            return None
        target = (root / rel).resolve()
        if root.resolve() not in target.parents or target.suffix not in STATIC_TYPES:
            return None
        return target if target.is_file() else None
    return None


CSRF = __import__("secrets").token_urlsafe(24)  # this process's form token for the local admin pages


def mcp(message) -> dict | None:
    """One MCP JSON-RPC message, local mode: every project (the same as the stdio ki-mcp). The rules of a
    message (notifications, the jsonrpc field, faults) are those of the team server: bin/mcp_rpc.py."""
    return mcp_rpc.handle_message(message, call=lambda name, args: ki_core.call_tool(name, args),
                                  instructions=ki_core.instructions,
                                  provenance=lambda text, want, led: ki_core.provenance(text, None, want, led),
                                  caller=(None, None))


def dispatch(method: str, path: str, query: dict, body: dict) -> dict:
    """Pure routing: (request) -> payload. No sockets, so this is what the tests exercise."""
    if method == "GET" and path == "/health":
        return {"ok": True}
    if method == "GET" and path == "/version":
        return ki_core.version_info()
    if method == "GET" and path == "/tools":
        return {"tools": ki_core.tools()}
    if method == "GET" and path == "/doc":
        # the whole document: a program asks for the text, not for an outline (docs_get with whole=true)
        return {"text": ki_core.call_tool("docs_get", {"path": query.get("path", ""), "whole": True})}
    if method == "POST" and path == "/call":
        name = body.get("name", "")
        return {"text": ki_core.call_tool(name, body.get("arguments", {}) or {})}
    if method == "POST" and path in ROUTES:
        return {"text": ki_core.call_tool(ROUTES[path], body)}
    raise ApiError(404, f"no route for {method} {path}")


def _json_body(raw: bytes) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ApiError(400, f"invalid JSON body: {e}") from e
    if not isinstance(parsed, dict):
        raise ApiError(400, "body must be a JSON object")
    return parsed


def make_handler(host: str, token: str | None, read_token: str | None = None):
    # With a token the server is open to other machines: one address that floods it waits. Without one it
    # answers only this machine, and the person at it is not limited.
    limit = admin.call_throttle() if token else None

    class Handler(BaseHTTPRequestHandler):
        call_limit = limit

        server_version = f"ki-api/{ki_core.VERSION}"
        timeout = 60   # a silent connection closes: it does not hold a thread for ever

        def _reply(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _static(self, path: str) -> bool:
            """Serve a dashboard file if `path` names one. Without a token loopback is the trust
            boundary; with a token every file needs it, as the graph data is the index itself."""
            target = static_file(path)
            if target is None:
                return False
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", STATIC_TYPES[target.suffix] + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return True

        def _page(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                                                        "form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _admin(self, method: str, path: str, query: dict | None = None) -> None:
            """Local admin pages (part of the core): only without a token on loopback (the dashboard's own
            trust)."""
            if token or host not in LOOPBACK:
                raise ApiError(404, f"no route for {method} {path}")
            base = ""
            if method == "POST":
                origin = self.headers.get("Origin")
                if origin and urllib.parse.urlsplit(origin).hostname not in LOOPBACK:
                    raise ApiError(403, "cross-site form")
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_BODY:
                    self.close_connection = True
                    raise ApiError(413, f"body too large: {MAX_BODY} bytes at most")
                form = {k: v[0] for k, v in urllib.parse.parse_qs(
                    self.rfile.read(length).decode("utf-8", "replace") if length else "").items()}
                if form.get("csrf") != CSRF:
                    raise ApiError(403, "form expired: reload the page")
                if path == "/admin/rebuild":
                    if ki_core.LOCAL_USAGE is not None:
                        ki_core.LOCAL_USAGE.event("local", "rebuild")
                    self._page(200, admin.status_page(base, CSRF, admin.status(None), {"name": "local"},
                                                      admin.rebuild()))
                    return
                if path in ("/admin/settings/addon", "/admin/settings/set"):
                    status, note, done = admin.change_setting(form)
                    if done:
                        action = "setting" if path.endswith("/set") else \
                            f"add-on {'on' if form.get('on') == '1' else 'off'}"
                        sys.stderr.write(f"ki-api: admin: {action} {done} by local\n")
                        if ki_core.LOCAL_USAGE is not None:
                            ki_core.LOCAL_USAGE.event("local", action, done)
                    self._page(status, admin.settings_page(base, CSRF, note, bad=status != 200))
                    return
                if path == "/admin/tools/run":       # one call as the local caller: every project
                    status, ran, note = admin.run_tool(form, ki_core.tools(), mcp)
                    if status == 200 and ki_core.LOCAL_USAGE is not None:
                        ki_core.LOCAL_USAGE.event("local", "run tool", ran["tool"])
                    self._page(status, admin.tools_page(base, CSRF, ki_core.tools(), ran, note))
                    return
                self.send_response(302)
                self.send_header("Location", "/admin")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path == "/admin":
                self._page(200, admin.status_page(base, CSRF, admin.status(None), {"name": "local"}))
            elif path == "/admin/index":
                self._page(200, admin.index_page(base, CSRF, ki_core.LOCAL_USAGE))
            elif path == "/admin/usage":
                self._page(200, admin.usage_page(base, CSRF, ki_core.LOCAL_USAGE, query))
            elif path == "/admin/clients":
                self._page(200, admin.clients_page(base, CSRF, {}, "Local mode: no browser sign-in."))
            elif path == "/admin/settings":
                self._page(200, admin.settings_page(base, CSRF))
            elif path == "/admin/tools":
                self._page(200, admin.tools_page(base, CSRF, ki_core.tools()))
            elif (tab := next((t for t in admin.plugin_tabs() if path == f"/admin{t[1]}"
                               or path.startswith(f"/admin{t[1]}/")), None)) is not None:
                # a page of a plugin (bin/plugins.py; the paid add-on audit): read-only here, GET only
                req = {"method": "GET", "path": path[len("/admin"):], "form": {}, "base": base, "csrf": CSRF,
                       "user": "local", "admin": True, "now": time.time(), "query": query or {},
                       "usage": ki_core.LOCAL_USAGE, "forget": lambda: None, "drop_sessions": lambda name: None,
                       "audit": lambda action, detail="": None}
                status, title, body = tab[4].page(req, ki_core)
                self._page(int(status), admin.page(title, body, base, tab[0], CSRF))
            else:
                raise ApiError(404, f"no route for {method} {path}")

        def _plugin_http(self, method: str, path: str) -> bool:
            """A path that an active plugin answers (bin/plugins.py ROUTES). -> True when it answered."""
            import plugins
            mod = plugins.http_route(path)
            if mod is None:
                return False
            req = {"method": method, "path": path, "ip": self.client_address[0], "headers": self.headers,
                   "usage": ki_core.LOCAL_USAGE, "oauth": None}
            out = mod.http(req, ki_core)
            if out is None:
                return False
            status, headers, body = out
            if isinstance(body, dict):
                raise ApiError(int(status), str(body.get("error", "error")))
            self.send_response(int(status))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return True

        def _may(self) -> bool:
            """The full key, or the key that only reads: then ki_core refuses every tool that writes, for the
            rest of this request."""
            given = self.headers.get("Authorization")
            if authorized(host, token, given):
                return True
            if token and read_token and authorized(host, read_token, given):
                ki_core.READ_ONLY.set(True)
                return True
            return False

        def _handle(self, method: str) -> None:
            ki_core.READ_ONLY.set(False)
            parsed = urllib.parse.urlparse(self.path)
            query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            try:
                if not host_allowed(token, self.headers.get("Host")):
                    raise ApiError(403, "not addressed to a loopback name; pass --token to serve others")
                if method == "GET" and parsed.path == "/healthz":
                    # The probe of a load balancer or of Kubernetes: no token, no tool. /health keeps its token.
                    self._reply(200, {"ok": True})
                    return
                if method == "GET" and parsed.path in ("", "/"):
                    # a redirect, not the page itself: the shell's relative paths assume /web/
                    self.send_response(302)
                    self.send_header("Location", "/web/index.html")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "GET" and static_file(parsed.path) is not None:
                    # The graph data files are the index itself: with a token they need it like /search.
                    if token and not self._may():
                        raise ApiError(401, "missing or invalid token")
                    if self._static(parsed.path):
                        return
                clean = parsed.path.rstrip("/") or "/"
                if self._plugin_http(method, clean):   # a route of a plugin (the paid add-on metrics)
                    return
                if clean == "/admin" or clean.startswith("/admin/"):
                    self._admin(method, clean, query)
                    return
                if not self._may():
                    raise ApiError(401, "missing or invalid token")
                wait = limit.hit(self.client_address[0]) if limit else None
                if wait is not None:
                    self.close_connection = True
                    self.send_response(429)
                    body = json.dumps({"error": f"too many requests: try again in {wait} s"}).encode()
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Retry-After", str(wait))
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                # 2026-12-17: a body limit, as ki-http has. Before, a request could send any amount and the
                # server read all of it into memory.
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = -1
                if length < 0 or length > MAX_BODY:
                    self.close_connection = True      # the unread body must not be read as a next request
                    raise ApiError(413, f"body too large: {MAX_BODY} bytes at most")
                raw = self.rfile.read(length) if length else b""
                if method == "POST" and clean == "/mcp":
                    try:
                        msg = json.loads(raw or b"null")
                    except ValueError:
                        raise ApiError(400, "parse error") from None
                    status, answer = mcp_rpc.handle_payload(msg, mcp)
                    if answer is None:
                        self.send_response(status)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._reply(status, answer)
                    return
                body = _json_body(raw)
                self._reply(200, dispatch(method, clean, query, body))
            except ki_core.ToolError as e:
                self._reply(400, {"error": str(e)})
            except ApiError as e:
                self._reply(e.status, {"error": e.message})
            except Exception as e:  # noqa: BLE001
                self._reply(500, {"error": f"{type(e).__name__}: {e}"})

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def log_message(self, fmt: str, *args) -> None:
            # One line per request on stderr; quiet enough for a foreground `make serve`.
            print(f"[ki-api] {self.address_string()} {fmt % args}", flush=True)

    return Handler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Knowledge-index HTTP API (same core as the MCP server)")
    ap.add_argument("--bind", default="127.0.0.1", help="interface to bind (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--token", default=os.environ.get("KI_API_TOKEN"),
                    help="bearer token; REQUIRED for any non-loopback bind (env: KI_API_TOKEN)")
    args = ap.parse_args(argv)
    read_token = os.environ.get("KI_READ_TOKEN") or None   # a second key that only reads; no flag: `ps` shows flags

    pg.stop_without_driver("ki-api")   # KI_DATABASE_URL without psycopg: stop, never serve the files
    check_bind(args.bind, args.token, read_token)
    warm.enable()  # long-lived graphify and qmd, as in the MCP servers
    from usage import Usage
    ki_core.LOCAL_USAGE = Usage(os.path.join(ki_core.KI, "logs", "usage-local.json"))
    ki_core.warm_qmd()
    warm.start_keepalive(ki_core.KI)  # a long-lived server: keep the qmd model loaded
    httpd = mcp_rpc.QuietServer((args.bind, args.port), make_handler(args.bind, args.token, read_token))
    auth = "token required" if args.token else "loopback only, no token"
    paths.stage_web()   # installed mode: put the shell next to the data, as `ki open` does
    print(f"ki-api {ki_core.VERSION} (contract {ki_core.API_CONTRACT}) on "
          f"http://{args.bind}:{args.port} — {auth} · dashboard: http://{args.bind}:{args.port}/ · "
          f"MCP: http://{args.bind}:{args.port}/mcp"
          + (f" · admin: http://{args.bind}:{args.port}/admin" if not args.token else ""),
          flush=True)
    tuning.warn_server(lambda line: print(f"[ki-api] {line}", file=sys.stderr, flush=True))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nki-api stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
