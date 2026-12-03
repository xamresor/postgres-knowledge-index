"""The route table of an ASP.NET Core app read from its C# source, without building or running it.

Attribute routing: [Route("api/[controller]")] on the controller (or on a base controller it inherits from),
[HttpGet("{id}")] / [HttpPost] / [Route("x")] + [HttpPut] on an action method. `[controller]` is the class
name without `Controller`, `[action]` the method name; a template that starts with `/` or `~/` ignores the
controller's route. Minimal APIs: app.MapGet("/x", Handler), and MapGroup("/api") held in a variable.

Rows have the shape of `php artisan route:list --json` plus `"source": "code"`; `action` is
`<file>:<method>`, and bin/link_http.py finds that method in that file.
"""
from __future__ import annotations

import os
import re

from ._source import Source, join

VERBS = {"HttpGet": "GET", "HttpPost": "POST", "HttpPut": "PUT", "HttpDelete": "DELETE", "HttpPatch": "PATCH",
         "HttpHead": "HEAD", "HttpOptions": "OPTIONS"}
MAP_VERBS = {"MapGet": "GET", "MapPost": "POST", "MapPut": "PUT", "MapDelete": "DELETE", "MapPatch": "PATCH"}
ANY = "GET|POST|PUT|PATCH|DELETE"
SKIP_DIRS = {"bin", "obj", "node_modules", ".git", "tests", "test", "fuzz"}
MAX_BYTES = 2_000_000

CLASS_RE = re.compile(r"\bclass\s+([A-Za-z_]\w*)(?:\s*<[^>{]*>)?\s*(?::\s*([A-Za-z_][\w.]*))?")
ATTR_RE = re.compile(r"\[\s*")
METHOD_RE = re.compile(r"\b([A-Za-z_]\w*)\s*(?:<[^>()]*>)?\s*\(")
NOT_METHODS = {"if", "for", "foreach", "while", "switch", "catch", "using", "lock", "return", "new", "nameof",
               "typeof", "base", "this"}
MAP_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\.\s*(MapGet|MapPost|MapPut|MapDelete|MapPatch|MapGroup)\s*\(")
GROUP_VAR_RE = re.compile(r"\b(?:var\s+)?([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*\.\s*MapGroup\s*\($")


def _attributes(src: Source, a: int, b: int):
    """(name, args, start, end) of each attribute in the `[...]` blocks that follow one another from a."""
    m, pos = src.m, a
    while True:
        while pos < b and m[pos].isspace():
            pos += 1
        if pos >= b or m[pos] != "[":
            return
        cl = src.close(pos)
        for span in src.args(pos + 1, cl):
            body = m[span[0]:span[1]]
            mm = re.match(r"\s*(?:[A-Za-z_]\w*\s*:\s*)?([A-Za-z_][\w.]*)\s*(\()?", body)
            if not mm:
                continue
            name = mm.group(1).rsplit(".", 1)[-1].removesuffix("Attribute")
            args = []
            if mm.group(2):
                op = span[0] + mm.end() - 1
                args = src.args(op + 1, src.close(op))
            yield name, args, pos, cl
        pos = cl


def _template(src: Source, args) -> str | None:
    for span in args:
        key, val = src.kw(span)
        if key and key != "template":
            continue
        return src.literal(val)
    return None


def _class_attrs(src: Source, start: int) -> list[str]:
    """The [Route] templates on a class: the attribute blocks right before its `class` keyword."""
    m = src.m
    head = max(m.rfind(";", 0, start), m.rfind("}", 0, start), m.rfind("{", 0, start))
    routes = []
    pos = head + 1
    while True:
        at = m.find("[", pos, start)
        if at < 0:
            break
        for name, args, _, cl in _attributes(src, at, start):
            if name == "Route":
                t = _template(src, args)
                if t is not None:
                    routes.append(t)
            pos = cl
        pos = max(pos, at + 1)
    return routes


def _tokens(template: str, controller: str, action: str) -> str:
    return template.replace("[controller]", controller).replace("[action]", action).replace("~/", "/")


def _parse(rel: str, src: Source, classes: dict, methods: list) -> None:
    m = src.m
    for cm in CLASS_RE.finditer(m):
        brace = m.find("{", cm.end())
        if brace < 0 or ";" in m[cm.end():brace]:
            continue
        end = src.close(brace)
        name = cm.group(1)
        classes.setdefault(name, (_class_attrs(src, cm.start()), (cm.group(2) or "").rsplit(".", 1)[-1]))
        pos = brace + 1
        while True:
            at = m.find("[", pos, end)
            if at < 0:
                break
            if _depth(m, brace + 1, at) != 0 or m[at - 1:at] not in ("", "\n", " ", "\t", "]", "\r"):
                pos = at + 1
                continue
            verbs, templates, last = [], [], at
            for aname, args, _, cl in _attributes(src, at, end):
                last = cl
                if aname in VERBS:
                    verbs.append(VERBS[aname])
                    t = _template(src, args)
                    if t is not None:
                        templates.append(t)
                elif aname == "Route":
                    t = _template(src, args)
                    if t is not None:
                        templates.append(t)
                elif aname == "AcceptVerbs":
                    verbs += [s.upper() for s in src.strings(args[0][0], args[-1][1])] if args else []
            if verbs or templates:
                mm = METHOD_RE.search(m, last, end)
                while mm and mm.group(1) in NOT_METHODS:
                    mm = METHOD_RE.search(m, mm.end(), end)
                if mm and m[last:mm.start()].count(";") == 0:
                    methods.append((name, rel, src.line(at), mm.group(1), "|".join(dict.fromkeys(verbs)) or ANY,
                                    templates or [""]))
            pos = last if last > at else at + 1


def _minimal(rel: str, src: Source, rows: list[dict]) -> None:
    """Minimal APIs: app.MapGet("/x", handler); var g = app.MapGroup("/api"); g.MapPost(...)."""
    m, groups = src.m, {}
    for mm in MAP_RE.finditer(m):
        recv, call = mm.group(1), mm.group(2)
        op = mm.end() - 1
        cl = src.close(op)
        spans = src.args(op + 1, cl)
        path = src.literal(spans[0]) if spans else None
        if path is None:
            continue
        base = groups.get(recv, "")
        if call == "MapGroup":
            gv = GROUP_VAR_RE.search(m[max(0, mm.start() - 80):op + 1])
            if gv:
                groups[gv.group(1)] = join(base, path)
            continue
        handler = m[spans[1][0]:spans[1][1]].strip() if len(spans) > 1 else ""
        name = handler.rsplit(".", 1)[-1] if re.fullmatch(r"[\w.]+", handler) else "Closure"
        rows.append({"method": MAP_VERBS[call], "uri": join(base, path), "name": "",
                     "action": f"{rel}:{name}" if name != "Closure" else "Closure", "middleware": [],
                     "path": f"{rel}:{src.line(mm.start())}", "source": "code"})


def _depth(m: str, a: int, b: int) -> int:
    return m.count("{", a, b) - m.count("}", a, b)


def static_routes(root: str) -> list[dict]:
    classes: dict[str, tuple[list[str], str]] = {}
    methods: list[tuple] = []
    rows: list[dict] = []
    for dp, dirs, fns in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for fn in sorted(fns):
            if not fn.endswith(".cs"):
                continue
            path = os.path.join(dp, fn)
            try:
                if os.path.getsize(path) > MAX_BYTES:
                    continue
                with open(path, encoding="utf-8-sig", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            if not re.search(r"\[(?:Http\w+|Route|ApiController)\b|\.Map(?:Get|Post|Put|Delete|Patch|Group)\(", text):
                continue
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            src = Source(text, "csharp")
            _parse(rel, src, classes, methods)
            _minimal(rel, src, rows)

    def prefixes(cls: str, depth: int = 0) -> list[str]:
        own, base = classes.get(cls, ([], ""))
        if own or depth > 6 or not base or base not in classes:
            return own or [""]
        return prefixes(base, depth + 1)

    for cls, rel, line, meth, verbs, templates in methods:
        controller = cls.removesuffix("Controller")
        for t in templates:
            t = _tokens(t, controller, meth)
            bases = [""] if t.startswith("/") else [_tokens(p, controller, meth) for p in prefixes(cls)]
            for b in bases:
                rows.append({"method": verbs, "uri": join(b, t), "name": "", "action": f"{rel}:{meth}",
                             "middleware": [], "path": f"{rel}:{line}", "source": "code"})
    seen, out = set(), []
    for r in rows:
        k = (r["method"], r["uri"], r["action"])
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out
