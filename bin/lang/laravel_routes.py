"""The route table of a Laravel app read from its route files, without running PHP.

`php artisan route:list --json` needs the app's dependencies installed and runs the app's code. A KI that
indexes code it must not run (a public project, a server without PHP, the Docker image) reads the route
files instead and writes the same rows: {"method", "uri", "name", "action", "middleware", "path"}.

What it reads:
  Route::get|post|put|patch|delete|options|any('uri', action)   Route::match(['get','post'], 'uri', action)
  action: [XController::class, 'm'] | 'XController@m' | XController::class (invokable) | a closure
  Route::resource('photos', XController::class) and apiResource, with ->only([...]) / ->except([...])
  Route::group(['prefix' => 'x', 'middleware' => [...], 'as' => 'x.', 'namespace' => 'X'], function () {...})
  Route::prefix('x')->middleware(...)->name('x.')->controller(X::class)->group(function () {...})
  the prefix a provider or bootstrap/app.php gives a whole file: Route::prefix('api')->group(base_path('routes/api.php')),
  ->withRouting(api: __DIR__.'/../routes/api.php', apiPrefix: 'v1') (default prefix `api`).

What it does not: routes built in loops or from config, Route::macro, domain routes. Those are missing from the
table, as they would be from a grep; artisan stays the better source where it can run.
"""
from __future__ import annotations

import os
import re

VERBS = {"get": "GET|HEAD", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE",
         "options": "OPTIONS", "any": "GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS"}
RESOURCE = [("index", "GET|HEAD", ""), ("create", "GET|HEAD", "/create"), ("store", "POST", ""),
            ("show", "GET|HEAD", "/{%s}"), ("edit", "GET|HEAD", "/{%s}/edit"), ("update", "PUT|PATCH", "/{%s}"),
            ("destroy", "DELETE", "/{%s}")]
API_ONLY = {"index", "store", "show", "update", "destroy"}
SKIP_FILES = {"console.php", "channels.php"}
DEFAULT_NAMESPACE = "App\\Http\\Controllers"

USE_RE = re.compile(r"^\s*use\s+([\w\\]+)(?:\s+as\s+(\w+))?\s*;", re.M)
FILE_PREFIX_RE = re.compile(r"prefix\(\s*['\"]([^'\"]*)['\"]\s*\)[^;]*?routes/([\w.-]+\.php)", re.S)
WITH_ROUTING_RE = re.compile(r"withRouting\((.*?)\)\s*->", re.S)
NAME_RE = re.compile(r"[A-Za-z_]\w*")


# --------------------------------------------------------------------------- a small PHP reader

def strip_comments(text: str) -> str:
    """The text without comments; strings stay (a `//` inside a URL string is no comment)."""
    out, i, n = [], 0, len(text)
    while i < n:
        c, two = text[i], text[i:i + 2]
        if c in "'\"":
            j = i + 1
            while j < n and text[j] != c:
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif two == "//" or c == "#" and text[i:i + 2] != "#[":
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif two == "/*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append("\n" * text.count("\n", i, j))   # keep the line numbers
            i = j
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _skip_string(text: str, i: int) -> int:
    q, j = text[i], i + 1
    while j < len(text) and text[j] != q:
        j += 2 if text[j] == "\\" else 1
    return j + 1


def _close(text: str, i: int) -> int:
    """Index after the bracket that closes the one at `i` ((, [ or {)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack = [pairs[text[i]]]
    j = i + 1
    while j < len(text) and stack:
        c = text[j]
        if c in "'\"":
            j = _skip_string(text, j)
            continue
        if c in pairs:
            stack.append(pairs[c])
        elif c == stack[-1]:
            stack.pop()
        j += 1
    return j


def _args(inner: str) -> list[str]:
    """Top-level comma-separated arguments of a call's inside."""
    out, depth, start, j = [], 0, 0, 0
    while j < len(inner):
        c = inner[j]
        if c in "'\"":
            j = _skip_string(inner, j)
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            out.append(inner[start:j].strip())
            start = j + 1
        j += 1
    if inner[start:].strip():
        out.append(inner[start:].strip())
    return out


def _string(arg: str) -> str | None:
    m = re.fullmatch(r"\s*(['\"])(.*)\1\s*", arg, re.S)
    return m.group(2) if m else None


def _strings(arg: str) -> list[str]:
    s = _string(arg)
    if s is not None:
        return [s]
    return [m.group(2) for m in re.finditer(r"(['\"])(.*?)\1", arg)]


def _array(arg: str) -> dict[str, str]:
    """`['prefix' => 'x', 'middleware' => [...]]` -> {key: raw value}."""
    arg = arg.strip()
    if not arg.startswith("["):
        return {}
    out = {}
    for part in _args(arg[1:-1]):
        m = re.match(r"\s*(['\"])(\w+)\1\s*=>\s*(.*)$", part, re.S)
        if m:
            out[m.group(2)] = m.group(3).strip()
    return out


def _chain(text: str, i: int) -> tuple[list[tuple[str, str]], int]:
    """From `Route::` at `i`: [(method name, inside of its parentheses)] and the index after the chain."""
    calls, j = [], i + len("Route::")
    while True:
        m = NAME_RE.match(text, j)
        if not m:
            break
        k = m.end()
        while k < len(text) and text[k].isspace():
            k += 1
        if k >= len(text) or text[k] != "(":
            break
        end = _close(text, k)
        calls.append((m.group(0), text[k + 1:end - 1]))
        j = end
        while j < len(text) and text[j].isspace():
            j += 1
        if text.startswith("->", j):
            j += 2
            continue
        break
    return calls, j


# --------------------------------------------------------------------------- routes

class _Ctx:
    def __init__(self, prefix="", middleware=(), name="", namespace="", controller=None, uses=None):
        self.prefix, self.middleware, self.name = prefix, list(middleware), name
        self.namespace, self.controller, self.uses = namespace, controller, uses or {}

    def child(self, attrs: dict) -> "_Ctx":
        prefix = self.prefix
        if attrs.get("prefix") is not None:
            prefix = "/".join(p for p in (self.prefix.strip("/"), attrs["prefix"].strip("/")) if p)
        ns = self.namespace
        if attrs.get("namespace"):
            n = attrs["namespace"].strip("\\")
            ns = n if attrs["namespace"].startswith("\\") or not ns else f"{ns}\\{n}"
        return _Ctx(prefix, self.middleware + attrs.get("middleware", []), self.name + (attrs.get("as") or ""),
                    ns, attrs.get("controller") or self.controller, self.uses)


def _class(raw: str, ctx: _Ctx) -> str | None:
    m = re.match(r"\s*\\?([\w\\]+)::class\s*$", raw)
    if not m:
        return None
    name = m.group(1)
    if "\\" in name:
        return name.lstrip("\\")
    return ctx.uses.get(name) or (f"{ctx.namespace or DEFAULT_NAMESPACE}\\{name}")


def _action(raw: str | None, ctx: _Ctx) -> str:
    if raw is None:
        return ctx.controller if ctx.controller else "Closure"
    raw = raw.strip()
    if raw.startswith("["):
        parts = _args(raw[1:-1])
        cls = _class(parts[0], ctx) if parts else None
        method = _string(parts[1]) if len(parts) > 1 else None
        if cls and method:
            return f"{cls}@{method}"
        return "Closure"
    cls = _class(raw, ctx)
    if cls:
        return cls                              # an invokable controller, written as artisan writes it
    s = _string(raw)
    if s is not None:
        if "@" in s:
            c, _, m = s.partition("@")
            if "\\" not in c:
                c = ctx.uses.get(c) or f"{ctx.namespace or DEFAULT_NAMESPACE}\\{c}"
            return f"{c.lstrip(chr(92))}@{m}"
        if ctx.controller:                      # Route::controller(X::class)->group(...): the method name
            return f"{ctx.controller}@{s}"
    return "Closure"


def _join(prefix: str, uri: str) -> str:
    return "/".join(p for p in (prefix.strip("/"), uri.strip("/")) if p) or "/"


def _singular(word: str) -> str:
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("ses", "xes", "zes", "ches", "shes")):
        return word[:-2]
    return word[:-1] if word.endswith("s") and not word.endswith("ss") else word


def _modifiers(calls) -> dict:
    out: dict = {"middleware": [], "name": "", "only": None, "except": None, "prefix": None, "controller": None,
                 "as": ""}
    for name, inner in calls:
        if name == "middleware":
            out["middleware"] += [s for a in _args(inner) for s in _strings(a)]
        elif name in ("name", "as"):
            out["as"] += _string(_args(inner)[0]) or "" if inner.strip() else ""
        elif name == "prefix":
            out["prefix"] = _string(inner) or ""
        elif name == "only":
            out["only"] = set(_strings(inner))
        elif name == "except":
            out["except"] = set(_strings(inner))
        elif name == "controller":
            out["controller"] = inner
        elif name == "namespace":
            out["namespace"] = _string(inner) or ""
    return out


def _walk(text: str, ctx: _Ctx, path: str, rows: list[dict], line_of) -> None:
    i = 0
    while True:
        i = text.find("Route::", i)
        if i < 0:
            return
        if i and (text[i - 1].isalnum() or text[i - 1] in "_\\$>"):
            i += 7
            continue
        calls, end = _chain(text, i)
        if not calls:
            i += 7
            continue
        head, inner = calls[0]
        mods = _modifiers(calls[1:])
        group = next((c for c in calls if c[0] == "group"), None)
        if group:
            gargs = _args(group[1])
            body_arg = next((a for a in gargs if re.match(r"\s*(?:static\s+)?function\b|\s*fn\b", a)), None)
            attrs: dict = {}
            if head == "group" and gargs and gargs[0].lstrip().startswith("["):
                arr = _array(gargs[0])
                attrs = {"prefix": _string(arr["prefix"]) if "prefix" in arr else None,
                         "middleware": [s for s in _strings(arr.get("middleware", ""))],
                         "as": _string(arr.get("as", "")) or "", "namespace": _string(arr.get("namespace", "")) or ""}
            first = _modifiers(calls[:1]) if head != "group" else {}
            for src in (first, mods):
                if src.get("prefix") is not None:
                    attrs["prefix"] = "/".join(p for p in ((attrs.get("prefix") or "").strip("/"), src["prefix"].strip("/")) if p)
                attrs["middleware"] = attrs.get("middleware", []) + src.get("middleware", [])
                attrs["as"] = (attrs.get("as") or "") + (src.get("as") or "")
                if src.get("controller"):
                    attrs["controller"] = (_class(src["controller"], ctx) or None)
                if src.get("namespace"):
                    attrs["namespace"] = src["namespace"]
            if body_arg:
                b = body_arg.find("{")
                if b >= 0:
                    body = body_arg[b + 1:_close(body_arg, b) - 1]
                    offset = text.find(body, i) if body else i
                    _walk(body, ctx.child(attrs), path, rows,
                          (lambda k, o=offset: line_of(o + k)) if offset >= 0 else line_of)
            i = end
            continue
        args = _args(inner)
        line = line_of(i)
        name = (ctx.name + mods["as"]) if mods["as"] else None
        mw = ctx.middleware + mods["middleware"]
        if head in VERBS or head == "match":
            if head == "match":
                verbs = "|".join(v.upper() for v in _strings(args[0])) if args else ""
                args = args[1:]
                verbs = verbs.replace("GET", "GET|HEAD") if "HEAD" not in verbs else verbs
            else:
                verbs = VERBS[head]
            uri = _string(args[0]) if args else None
            if uri is not None:
                rows.append({"domain": None, "method": verbs, "uri": _join(ctx.prefix, uri), "name": name,
                             "action": _action(args[1] if len(args) > 1 else None, ctx), "middleware": mw,
                             "path": f"{path}:{line}"})
        elif head in ("resource", "apiResource"):
            base = _string(args[0]) if args else None
            cls = _class(args[1], ctx) if len(args) > 1 else None
            if base and cls:
                param = _singular(base.strip("/").split("/")[-1].split(".")[-1]).replace("-", "_")
                for method, verbs, tail in RESOURCE:
                    if head == "apiResource" and method not in API_ONLY:
                        continue
                    if mods["only"] is not None and method not in mods["only"]:
                        continue
                    if mods["except"] is not None and method in mods["except"]:
                        continue
                    rows.append({"domain": None, "method": verbs,
                                 "uri": _join(ctx.prefix, base.replace(".", "/") + (tail % param if "%s" in tail else tail)),
                                 "name": f"{ctx.name}{base}.{method}", "action": f"{cls}@{method}",
                                 "middleware": mw, "path": f"{path}:{line}"})
        i = end


def _file_prefixes(app: str) -> dict[str, str]:
    """route file name -> the prefix its provider or bootstrap/app.php gives it."""
    out: dict[str, str] = {}
    for rel in ("app/Providers/RouteServiceProvider.php", "bootstrap/app.php"):
        try:
            with open(os.path.join(app, rel), encoding="utf-8", errors="replace") as f:
                text = strip_comments(f.read())
        except OSError:
            continue
        for m in FILE_PREFIX_RE.finditer(text):
            out.setdefault(m.group(2), m.group(1))
        w = WITH_ROUTING_RE.search(text)
        if w and re.search(r"\bapi\s*:", w.group(1)):
            p = re.search(r"apiPrefix\s*:\s*['\"]([^'\"]*)['\"]", w.group(1))
            out.setdefault("api.php", p.group(1) if p else "api")
    return out


def static_routes(app: str) -> list[dict]:
    """The route table of the Laravel app in `app` (the folder with routes/), read from the files."""
    folder = os.path.join(app, "routes")
    if not os.path.isdir(folder):
        return []
    prefixes = _file_prefixes(app)
    rows: list[dict] = []
    for fn in sorted(os.listdir(folder)):
        if not fn.endswith(".php") or fn in SKIP_FILES:
            continue
        try:
            with open(os.path.join(folder, fn), encoding="utf-8", errors="replace") as f:
                raw = f.read()
        except OSError:
            continue
        text = strip_comments(raw)
        uses = {(m.group(2) or m.group(1).rsplit("\\", 1)[-1]): m.group(1) for m in USE_RE.finditer(text)}
        starts = [0] + [k + 1 for k, c in enumerate(text) if c == "\n"]

        def line_of(k: int, starts=starts) -> int:
            lo, hi = 0, len(starts) - 1
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if starts[mid] <= k:
                    lo = mid
                else:
                    hi = mid - 1
            return lo + 1
        _walk(text, _Ctx(prefix=prefixes.get(fn, ""), uses=uses), f"routes/{fn}", rows, line_of)
    return rows
