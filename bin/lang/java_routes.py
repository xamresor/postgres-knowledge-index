"""The route table of a Java (or Kotlin) web app read from its source, without building or running it.

Spring:  @RequestMapping("/api") on the class, @GetMapping("/x") / @PostMapping(value = "/x") /
         @RequestMapping(value = "/x", method = RequestMethod.POST) on a method; a path made of literals
         joined with `+` counts, a constant does not (the route is left out).
JAX-RS:  @Path("/x") on the class, @GET / @POST / ... with an optional @Path("y") on the method.

Rows have the shape of `php artisan route:list --json` plus `"source": "code"`; `action` is
`<file>:<method>`, and bin/link_http.py finds that method in that file.
"""
from __future__ import annotations

import os
import re

from ._source import Source, join

MAPPINGS = {"GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT", "DeleteMapping": "DELETE",
            "PatchMapping": "PATCH", "RequestMapping": ""}
JAXRS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
ANY = "GET|POST|PUT|PATCH|DELETE"
SKIP_DIRS = {"node_modules", ".git", "build", "target", "out", "test", "tests", "generated"}
MAX_BYTES = 2_000_000

ANNOT_RE = re.compile(r"@([A-Za-z_][\w.]*)\s*(\()?")
TYPE_RE = re.compile(r"\b(?:class|interface|enum|record|object)\s+([A-Za-z_]\w*)")
METHOD_RE = re.compile(r"\b(?:fun\s+)?([A-Za-z_]\w*)\s*\(")
NOT_METHODS = {"if", "for", "while", "switch", "catch", "return", "new", "synchronized"}


def _annotations(src: Source, a: int, b: int):
    """(name, start, end, argument spans) of each annotation between a and b, in order."""
    pos = a
    while True:
        mm = ANNOT_RE.search(src.m, pos, b)
        if not mm:
            return
        name = mm.group(1).rsplit(".", 1)[-1]
        if mm.group(2):
            op = mm.end() - 1
            cl = src.close(op)
            yield name, mm.start(), cl, src.args(op + 1, cl)
            pos = cl
        else:
            yield name, mm.start(), mm.end(), []
            pos = mm.end()


def _paths(src: Source, spans) -> list[str] | None:
    """The paths of a mapping annotation: its `value`/`path` (one, or an array), else its first plain
    argument. [""] when it names none; None when the path is not a literal."""
    for span in spans:
        key, val = src.kw(span)
        if key and key not in ("value", "path"):
            continue
        code = src.m[val[0]:val[1]].strip()
        if code.startswith("{") or code.startswith("["):     # an array of paths
            inner = val[0] + src.m[val[0]:val[1]].index(code[0]) + 1
            items = [src.literal(s) for s in src.args(inner, src.close(inner - 1))]
            return [p for p in items if p is not None] or None
        lit = src.literal(val)
        return [lit] if lit is not None else None
    return [""]


def _verbs(src: Source, spans) -> str:
    for span in spans:
        key, val = src.kw(span)
        if key == "method":
            found = re.findall(r"\b(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\b", src.m[val[0]:val[1]])
            return "|".join(found)
    return ""


def _file_routes(rel: str, src: Source, rows: list[dict]) -> None:
    m = src.m
    for tm in TYPE_RE.finditer(m):
        brace = m.find("{", tm.end())
        if brace < 0:
            continue
        # the class annotations: between the previous `;` or `}` (or the file start) and the class keyword
        head = max(m.rfind(";", 0, tm.start()), m.rfind("}", 0, tm.start()), m.rfind("{", 0, tm.start()))
        base, mapped = [""], False
        for name, _, _, spans in _annotations(src, head + 1, tm.start()):
            if name == "RequestMapping":
                base, mapped = (_paths(src, spans) or [""]), True
            elif name == "Path":
                base, mapped = (_paths(src, spans) or [""]), True
            elif name in ("RestController", "Controller"):
                mapped = True
        end = src.close(brace)
        depth_start = brace + 1
        # methods: annotation blocks at the class's own depth, each followed by a method name
        pos = depth_start
        while pos < end:
            am = ANNOT_RE.search(m, pos, end)
            if not am:
                break
            # only annotations directly in this class body (not in a nested class or a method body)
            if _depth(m, depth_start, am.start()) != 0:
                pos = am.end()
                continue
            block_end, verbs, paths, kind = am.start(), "", None, ""
            for name, st, e, spans in _annotations(src, am.start(), end):
                if m[block_end:st].strip():       # code between: the next annotation belongs to something else
                    break
                block_end = e
                if name in MAPPINGS:
                    kind = "spring"
                    verbs = MAPPINGS[name] or _verbs(src, spans) or ANY
                    paths = _paths(src, spans)
                elif name in JAXRS:
                    kind = kind or "jaxrs"
                    verbs = name
                elif name == "Path" and kind != "spring":
                    paths = _paths(src, spans)
            if kind == "jaxrs" and paths is None:
                paths = [""]                       # @GET with no @Path: the class's own path
            if kind and (kind == "spring" or verbs):
                mm = METHOD_RE.search(m, block_end, end)
                while mm and mm.group(1) in NOT_METHODS:
                    mm = METHOD_RE.search(m, mm.end(), end)
                if mm and (mapped or kind == "jaxrs") and paths is not None:
                    for b in base:
                        for p in paths or [""]:
                            rows.append({"method": verbs, "uri": join(b, p), "name": "",
                                         "action": f"{rel}:{mm.group(1)}", "middleware": [],
                                         "path": f"{rel}:{src.line(am.start())}", "source": "code"})
            pos = max(block_end, am.end())


def _depth(m: str, a: int, b: int) -> int:
    d = 0
    for c in m[a:b]:
        if c == "{":
            d += 1
        elif c == "}":
            d -= 1
    return d


def static_routes(root: str) -> list[dict]:
    rows: list[dict] = []
    for dp, dirs, fns in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for fn in sorted(fns):
            if not fn.endswith((".java", ".kt")):
                continue
            path = os.path.join(dp, fn)
            try:
                if os.path.getsize(path) > MAX_BYTES:
                    continue
                with open(path, encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            if not re.search(r"@(?:\w+\.)?(?:RequestMapping|GetMapping|PostMapping|PutMapping|DeleteMapping|"
                             r"PatchMapping|Path|GET|POST|PUT|DELETE)\b", text):
                continue
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            _file_routes(rel, Source(text, "java"), rows)
    seen, out = set(), []
    for r in rows:
        k = (r["method"], r["uri"], r["action"])
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out
