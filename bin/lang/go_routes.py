"""The route table of a Go web app read from its source, without building or running it.

Go has no route file: the routes are calls in the code. This reader finds those calls and writes the rows
`php artisan route:list --json` gives, so the HTTP edges, the contracts and the code map need no second code
path: {"method", "uri", "name", "action", "middleware", "path", "source": "code"}.

What it reads (the common routers and the ones built the same way):
  r.Get("/x", h)  r.Post(...)  r.GET(...)  r.Any(...)               chi, gin, echo, Gitea's web.Router
  r.Group("/x", func() {...})  r.Route("/x", func(r chi.Router) {...})   a prefix for the routes inside
  v1 := r.Group("/v1"); v1.GET("/x", h)                           gin and echo groups held in a variable
  r.Combo("/x").Get(h).Post(h2)   r.Methods("GET, POST", "/x", h)   Gitea
  mux.HandleFunc("GET /x/{id}", h)  r.HandleFunc("/x", h).Methods("GET")   net/http (Go 1.22), gorilla/mux
  r.Mount("/api/v1", apiv1.Routes())   registerRoutes(r)            a route function under a prefix

`action` names the handler as `<package import path>:<function>` (`code.gitea.io/gitea/routers/api/v1/repo:Get`);
bin/link_http.py finds the function of that name in that package. A handler that is a method value of a
variable (`h.List`) keeps only its name; an inline `func(...)` is a `Closure`.

What it does not: routes built in loops or from tables, a router the code wraps in its own helpers with
other names. Those are missing, as they would be from a grep.
"""
from __future__ import annotations

import os
import re

VERBS = {"get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE", "head": "HEAD",
         "options": "OPTIONS", "any": "GET|POST|PUT|PATCH|DELETE", "handle": "", "handlefunc": ""}
GROUPS = {"group", "route"}
SKIP_DIRS = {"vendor", "testdata", "node_modules", ".git", "third_party"}
MAX_DEPTH = 8
MAX_BYTES = 2_000_000

#: Types that make a parameter a router (`func register(m *web.Router)`).
ROUTER_TYPE_RE = re.compile(r"\b(\w+)\s+\*?(?:\w+\.)?(?:Router|RouterGroup|Engine|Echo|Group|ServeMux|Mux|IRoutes|IRouter)\b")
#: Locals made by a router constructor (`r := chi.NewRouter()`, `e := echo.New()`).
NEW_ROUTER_RE = re.compile(r"\b(\w+)\s*:?=\s*(?:\w+\.)?(?:NewRouter|NewServeMux|NewMux|New|Default)\s*\(")
GROUP_VAR_RE = re.compile(r"\b(\w+)\s*:?=\s*(\w+)\s*\.\s*Group\s*\(")
CALL_RE = re.compile(r"\b([A-Za-z_]\w*)\s*\.\s*([A-Za-z]\w*)\s*\(")
HELPER_RE = re.compile(r"(?<![.\w])(?:([A-Za-z_]\w*)\s*\.\s*)?([A-Za-z_]\w*)\s*\(\s*([A-Za-z_]\w*)\s*[,)]")
FUNC_RE = re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\(", re.M)
IMPORT_RE = re.compile(r'^\s*(?:import\s+)?(?:([A-Za-z_]\w*|\.)\s+)?"([^"]+)"\s*$', re.M)
IDENT_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
METHOD_PATTERN_RE = re.compile(r"^([A-Z]+)\s+(/.*)$")


# --------------------------------------------------------------------------- a small Go reader

def mask(text: str) -> tuple[str, dict[int, str]]:
    """The text with comments blanked and string contents replaced by spaces (newlines kept, so offsets
    and line numbers stay), and the string literals by the offset of their opening quote."""
    out, lits, i, n = list(text), {}, 0, len(text)
    while i < n:
        c, two = text[i], text[i:i + 2]
        if two == "//":
            j = text.find("\n", i)
            j = n if j < 0 else j
            out[i:j] = " " * (j - i)
            i = j
        elif two == "/*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out[i:j] = [ch if ch == "\n" else " " for ch in text[i:j]]
            i = j
        elif c in "\"'`":
            j = i + 1
            while j < n and text[j] != c:
                if c != "`" and text[j] == "\\":
                    j += 1
                elif c != "`" and text[j] == "\n":
                    break
                j += 1
            raw = text[i + 1:j]
            if c == '"':
                raw = raw.encode("utf-8", "replace").decode("unicode_escape", "replace") if "\\" in raw else raw
            lits[i] = raw
            out[i + 1:j] = [ch if ch == "\n" else " " for ch in text[i + 1:j]]
            i = j + 1
        else:
            i += 1
    return "".join(out), lits


def close(m: str, i: int) -> int:
    """Index after the bracket that closes the one at `i` in masked text."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack, j = [pairs[m[i]]], i + 1
    while j < len(m) and stack:
        c = m[j]
        if c in pairs:
            stack.append(pairs[c])
        elif stack and c == stack[-1]:
            stack.pop()
        j += 1
    return j


def args(m: str, start: int, end: int) -> list[tuple[int, int]]:
    """The (start, end) of each top-level argument between the parens at start-1 and end-1."""
    out, depth, a = [], 0, start
    for j in range(start, end - 1):
        c = m[j]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            out.append((a, j))
            a = j + 1
    if m[a:end - 1].strip():
        out.append((a, end - 1))
    return out


def literal(m: str, lits: dict[int, str], span: tuple[int, int]) -> str | None:
    """The value of an argument that is one string literal, else None."""
    a, b = span
    while a < b and m[a].isspace():
        a += 1
    while b > a and m[b - 1].isspace():
        b -= 1
    if a in lits and m[a] in "\"`" and b == a + len(m[a:b]) and m[b - 1] == m[a] and m[a + 1:b - 1].strip() == "":
        return lits[a]
    return None


class _File:
    def __init__(self, rel: str, text: str):
        self.rel = rel
        self.dir = os.path.dirname(rel)
        self.text = text
        self.m, self.lits = mask(text)
        self.imports: dict[str, str] = {}
        for alias, path in IMPORT_RE.findall(_import_block(self.m, text)):
            self.imports[alias or path.rstrip("/").rsplit("/", 1)[-1]] = path
        self._nl = [i for i, c in enumerate(text) if c == "\n"]

    def line(self, pos: int) -> int:
        lo, hi = 0, len(self._nl)
        while lo < hi:
            mid = (lo + hi) // 2
            if self._nl[mid] < pos:
                lo = mid + 1
            else:
                hi = mid
        return lo + 1


def _import_block(m: str, text: str) -> str:
    """The import lines of a file, with their quotes (the masked text has blanked the paths)."""
    out = []
    for mm in re.finditer(r"\bimport\s*(\(|\")", m):
        if mm.group(1) == "(":
            end = close(m, mm.end() - 1)
            out.append(text[mm.end():end - 1])
        else:
            out.append(text[mm.start():text.find("\n", mm.start())])
    return "\n".join(out)


class _Func:
    def __init__(self, f: _File, name: str, sig: tuple[int, int], body: tuple[int, int]):
        self.file, self.name, self.sig, self.body = f, name, sig, body
        self.routes: list[tuple[str, str, str, int]] = []     # (verb, local uri, action, line)
        self.calls: list[tuple[str, str, str]] = []           # (package path or "", function, local prefix)


def _functions(f: _File) -> list[_Func]:
    out = []
    for mm in FUNC_RE.finditer(f.m):
        p = mm.end() - 1
        sig_end = close(f.m, p)
        j = sig_end
        while j < len(f.m):
            c = f.m[j]
            if c == "(":
                j = close(f.m, j)
                continue
            if c == "{":
                word = re.search(r"(\w+)\s*$", f.m[sig_end:j])
                if word and word.group(1) in ("interface", "struct"):
                    j = close(f.m, j)
                    continue
                break
            if c == "\n" and not f.m[sig_end:j].strip():
                pass
            j += 1
        if j >= len(f.m):
            continue
        out.append(_Func(f, mm.group(1), (mm.start(), j), (j, close(f.m, j))))
    return out


def _join(*parts: str) -> str:
    return "/".join(p.strip("/") for p in parts if p and p.strip("/"))


def _handler(f: _File, m: str, spans: list[tuple[int, int]]) -> str:
    """The action of a route from its handler arguments: the last one that is a plain (qualified) name;
    an inline function literal when there is none."""
    for a, b in reversed(spans):
        s = m[a:b].strip()
        if IDENT_RE.fullmatch(s):
            head, _, name = s.rpartition(".")
            if not head:
                return f"{f.dir}:{name}"
            if head in f.imports:
                return f"{f.imports[head]}:{name}"
            return name
    for a, b in spans:
        if m[a:b].strip().startswith("func"):
            return "Closure"
    return ""


def _scan(fn: _Func) -> None:
    f, m = fn.file, fn.file.m
    a, b = fn.body
    routers = {mm.group(1) for mm in ROUTER_TYPE_RE.finditer(m, fn.sig[0], fn.sig[1])}
    routers |= {mm.group(1) for mm in NEW_ROUTER_RE.finditer(m, a, b)}
    for mm in CALL_RE.finditer(m, a, b):
        if mm.group(2).lower() in GROUPS | {"combo", "methods", "mount", "handlefunc", "handle"}:
            routers.add(mm.group(1))
    held: dict[str, str] = {}             # gin/echo group variables -> their prefix
    stack: list[tuple[int, str]] = []     # (end of a group closure, its prefix)
    done_until = a

    def prefix(pos: int, recv: str) -> str:
        while stack and stack[-1][0] <= pos:
            stack.pop()
        if recv in held:
            return held[recv]
        return _join(*(p for _, p in stack))

    events = sorted([(mm.start(), "call", mm) for mm in CALL_RE.finditer(m, a, b)]
                    + [(mm.start(), "helper", mm) for mm in HELPER_RE.finditer(m, a, b)], key=lambda e: e[0])
    for pos, kind, mm in events:
        if pos < done_until:
            continue
        if kind == "helper":
            pkg, name, first = mm.group(1), mm.group(2), mm.group(3)
            if first not in routers or name.lower() in VERBS or name.lower() in GROUPS | {"combo", "methods", "mount"}:
                continue
            if pkg and pkg not in f.imports:
                continue
            fn.calls.append((f.imports[pkg] if pkg else "", name, prefix(pos, first)))
            continue
        recv, meth = mm.group(1), mm.group(2).lower()
        if recv not in routers and recv not in held:
            continue
        op = mm.end() - 1
        cl = close(m, op)
        spans = args(m, op + 1, cl)
        lit0 = literal(m, f.lits, spans[0]) if spans else None
        here = prefix(pos, recv)
        line = f.line(pos)
        if meth in GROUPS:
            inner = lit0 if lit0 is not None else ""
            assign = GROUP_VAR_RE.search(m, max(a, pos - 80), cl)
            if assign and assign.group(2) == recv and assign.end() - 1 == op:
                held[assign.group(1)] = _join(here, inner)
                routers.add(assign.group(1))
                continue
            closure = next((s for s in spans if m[s[0]:s[1]].strip().startswith("func")), None)
            if closure:
                brace = m.find("{", closure[0])
                if 0 <= brace < closure[1]:
                    stack.append((close(m, brace), inner))
            continue
        if meth == "mount" and len(spans) >= 2:
            target = m[spans[1][0]:spans[1][1]].strip()
            call = re.fullmatch(r"(?:([A-Za-z_]\w*)\s*\.\s*)?([A-Za-z_]\w*)\s*\(.*\)", target, re.S)
            if call and (not call.group(1) or call.group(1) in f.imports):
                fn.calls.append((f.imports[call.group(1)] if call.group(1) else "", call.group(2),
                                 _join(here, lit0 or "")))
            done_until = cl
            continue
        if meth == "combo":
            path = _join(here, lit0 or "")
            j = cl
            while True:
                chain = re.match(r"\s*\.\s*([A-Za-z]\w*)\s*\(", m[j:])
                if not chain or chain.group(1).lower() not in VERBS:
                    break
                o = j + chain.end() - 1
                c2 = close(m, o)
                verb = VERBS[chain.group(1).lower()]
                if verb:
                    fn.routes.append((verb, path, _handler(f, m, args(m, o + 1, c2)), f.line(o)))
                j = c2
            done_until = j
            continue
        if meth == "methods" and len(spans) >= 3 and lit0 is not None:
            path = literal(m, f.lits, spans[1])
            if path is not None:
                verbs = "|".join(v.strip().upper() for v in lit0.split(",") if v.strip())
                fn.routes.append((verbs, _join(here, path), _handler(f, m, spans[2:]), line))
            done_until = cl
            continue
        if meth not in VERBS or len(spans) < 2 or lit0 is None:
            continue
        if not (lit0.startswith("/") or lit0 == "" and (stack or recv in held) or METHOD_PATTERN_RE.match(lit0)):
            continue
        verb, path = VERBS[meth], lit0
        mp = METHOD_PATTERN_RE.match(lit0)
        if mp:
            verb, path = mp.group(1), mp.group(2)
        j = cl
        if not verb:
            chain = re.match(r"\s*\.\s*Methods\s*\(", m[j:])
            if chain:
                o = j + chain.end() - 1
                c2 = close(m, o)
                vs = [literal(m, f.lits, s) for s in args(m, o + 1, c2)]
                verb = "|".join(v.upper() for v in vs if v)
                j = c2
        fn.routes.append((verb or "GET|POST|PUT|PATCH|DELETE", _join(here, path), _handler(f, m, spans[1:]), line))
        done_until = j


# --------------------------------------------------------------------------- the whole project

def _go_files(root: str):
    for dp, dirs, fns in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
        for fn in sorted(fns):
            if fn.endswith(".go") and not fn.endswith("_test.go"):
                yield os.path.join(dp, fn)


def static_routes(root: str) -> list[dict]:
    """The route rows of the Go code under `root` (a module root, or a folder of it)."""
    funcs: dict[tuple[str, str], list[_Func]] = {}
    dirs: set[str] = set()
    for path in _go_files(root):
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        dirs.add(os.path.dirname(rel))
        try:
            if os.path.getsize(path) > MAX_BYTES:
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        if not re.search(r"\.\s*(?:Group|Route|Mount|Combo|Methods|Handle|HandleFunc|Get|GET|Post|POST)\s*\(", text):
            continue
        f = _File(rel, text)
        for fn in _functions(f):
            _scan(fn)
            if fn.routes or fn.calls:
                funcs.setdefault((f.dir, fn.name), []).append(fn)

    def package_dir(pkg: str, caller_dir: str) -> str | None:
        if not pkg:
            return caller_dir
        best = [d for d in dirs if d and (pkg == d or pkg.endswith("/" + d))]
        return max(best, key=len) if best else None

    called: set[tuple[str, str]] = set()
    for fns in funcs.values():
        for fn in fns:
            for pkg, name, _ in fn.calls:
                d = package_dir(pkg, fn.file.dir)
                if d is not None:
                    called.add((d, name))

    rows: list[dict] = []
    seen: set[tuple[str, str, str]] = set()

    def emit(fn: _Func, base: str, depth: int, trail: tuple) -> None:
        for verb, uri, action, line in fn.routes:
            full = _join(base, uri)
            key = (verb, full, action)
            if key in seen:
                continue
            seen.add(key)
            rows.append({"method": verb, "uri": full, "name": "", "action": action, "middleware": [],
                         "path": f"{fn.file.rel}:{line}", "source": "code"})
        if depth >= MAX_DEPTH:
            return
        for pkg, name, pre in fn.calls:
            d = package_dir(pkg, fn.file.dir)
            key = (d, name)
            if d is None or key in trail:
                continue
            for callee in funcs.get(key, []):
                emit(callee, _join(base, pre), depth + 1, trail + (key,))

    for key in sorted(funcs):
        if key not in called:
            for fn in funcs[key]:
                emit(fn, "", 0, (key,))
    return rows
