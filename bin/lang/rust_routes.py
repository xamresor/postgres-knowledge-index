"""The route table of a Rust web app read from its source, without building or running it.

actix-web:  scope("/api").route("/x", web::get().to(handler))   resource("/x").route(web::post().to(h))
            #[get("/x")] async fn handler(...)   #[route("/x", method = "GET", method = "POST")]
axum:       Router::new().route("/x", get(list).post(create)).nest("/api", api_routes())

A scope, resource or nest prefixes what is chained after it inside the same call (or statement). Rows have
the shape of `php artisan route:list --json` plus `"source": "code"`; `action` is the handler's function
name, and bin/link_http.py finds the one function of that name.
"""
from __future__ import annotations

import os
import re

from ._source import Source, join

VERBS = ("get", "post", "put", "delete", "patch", "head", "options")
SKIP_DIRS = {"target", "node_modules", ".git", "tests", "benches", "examples"}
MAX_BYTES = 2_000_000

PREFIX_RE = re.compile(r"\b(scope|resource|nest)\s*\(")
ROUTE_RE = re.compile(r"\.\s*route\s*\(")
ACTIX_RE = re.compile(r"\b(" + "|".join(VERBS) + r")\s*\(\s*\)\s*\.\s*to\s*\(\s*([A-Za-z_][\w:]*)")
AXUM_RE = re.compile(r"\b(" + "|".join(VERBS) + r")\s*\(\s*([A-Za-z_][\w:]*)\s*\)")
ATTR_RE = re.compile(r"#\[\s*(?:actix_web::)?(" + "|".join(VERBS) + r"|route)\s*\(")
FN_RE = re.compile(r"\bfn\s+([A-Za-z_]\w*)")


def _enclosing_close(src: Source, pos: int) -> int:
    """The end of the innermost bracket group around `pos`, else the end of its statement."""
    m, depth = src.m, 0
    for j in range(pos - 1, -1, -1):
        c = m[j]
        if c in ")]}":
            depth += 1
        elif c in "([{":
            if depth == 0:
                return src.close(j) if c != "{" else src.close(j)
            depth -= 1
    semi = m.find(";", pos)
    return len(m) if semi < 0 else semi


def _file_routes(rel: str, src: Source, rows: list[dict]) -> None:
    m = src.m
    scopes = []          # (start, end, path)
    for pm in PREFIX_RE.finditer(m):
        op = pm.end() - 1
        cl = src.close(op)
        spans = src.args(op + 1, cl)
        path = src.literal(spans[0]) if spans else None
        if path is None:
            continue
        end = cl if pm.group(1) == "nest" else _enclosing_close(src, pm.start())
        scopes.append((pm.start(), end, path, pm.group(1)))

    def prefix(pos: int) -> str:
        return join(*(p for s, e, p, _ in sorted(scopes) if s < pos < e))

    def emit(verb: str, path: str, handler: str, pos: int) -> None:
        rows.append({"method": verb.upper(), "uri": join(prefix(pos), path), "name": "",
                     "action": handler.rsplit("::", 1)[-1], "middleware": [],
                     "path": f"{rel}:{src.line(pos)}", "source": "code"})

    for rm in ROUTE_RE.finditer(m):
        op = rm.end() - 1
        cl = src.close(op)
        spans = src.args(op + 1, cl)
        if not spans:
            continue
        path = src.literal(spans[0])
        rest = m[spans[1][0]:cl] if path is not None and len(spans) > 1 else m[op + 1:cl]
        if path is None:
            path = ""
        found = ACTIX_RE.findall(rest) or AXUM_RE.findall(rest)
        for verb, handler in found:
            emit(verb, path, handler, rm.start())
    for am in ATTR_RE.finditer(m):
        op = am.end() - 1
        cl = src.close(op)
        spans = src.args(op + 1, cl)
        path = src.literal(spans[0]) if spans else None
        fn = FN_RE.search(m, cl)
        if path is None or not fn:
            continue
        if am.group(1) == "route":
            verbs = [v.upper() for v in src.strings(spans[1][0], cl)] if len(spans) > 1 else []
            verb = "|".join(verbs) or "GET|POST|PUT|PATCH|DELETE"
        else:
            verb = am.group(1)
        emit(verb, path, fn.group(1), am.start())


def static_routes(root: str) -> list[dict]:
    rows: list[dict] = []
    for dp, dirs, fns in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for fn in sorted(fns):
            if not fn.endswith(".rs"):
                continue
            path = os.path.join(dp, fn)
            try:
                if os.path.getsize(path) > MAX_BYTES:
                    continue
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            if not re.search(r"\.route\(|#\[\s*(?:actix_web::)?(?:get|post|put|delete|patch|route)\s*\(", text):
                continue
            _file_routes(os.path.relpath(path, root).replace(os.sep, "/"), Source(text, "rust"), rows)
    seen, out = set(), []
    for r in rows:
        k = (r["method"], r["uri"], r["action"])
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out
