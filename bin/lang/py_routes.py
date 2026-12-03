"""The route table of a Python web app read from its source with the standard `ast` module, without
importing or running it.

The rows have the shape `php artisan route:list --json` gives, so the HTTP edges, the contracts and the code
map need no second code path: {"method", "uri", "name", "action", "middleware", "path", "source": "code"}.

What it reads:
  Django      urlpatterns = [path("x/<int:id>", view), re_path(r"^x/(?P<id>\\d+)$", view),
              path("api/", include("app.urls")), path("v1/", include(local_list))]
              a route helper with verb keywords: rest_path("users", GET=list_users, POST=create_user)
              Class.as_view() names the class; urlpatterns += [...], .append(...), .extend([...])
  DRF         router = DefaultRouter(); router.register(r"users", UserViewSet); include(router.urls)
  FastAPI     @app.get("/x")  @router.post("/x")  APIRouter(prefix="/x")  app.include_router(r, prefix="/v1")
  Flask       @app.route("/x", methods=["POST"])  Blueprint(..., url_prefix="/x")  register_blueprint(bp, url_prefix=)
  aiohttp     routes = web.RouteTableDef(); @routes.get("/x")

`action` is `<file>:<function>` (`zerver/views/users.py:get_members_backend`); bin/link_http.py finds the
function of that name in that file. What it does not: routes built in loops, from settings, or by a helper
the reader does not know. Those are missing, as they would be from a grep.
"""
from __future__ import annotations

import ast
import os
import re

VERB_KWARGS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
DECORATOR_VERBS = {"get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE",
                   "head": "HEAD", "options": "OPTIONS"}
ROUTE_CALLS = {"path", "re_path", "url"}
ROUTER_MAKERS = {"APIRouter", "FastAPI", "Flask", "Blueprint", "Quart", "Sanic", "RouteTableDef", "Starlette"}
DRF_ROUTERS = {"DefaultRouter", "SimpleRouter", "ExtendedSimpleRouter", "NestedSimpleRouter"}
DRF_ROUTES = (("GET|POST", ""), ("GET|PUT|PATCH|DELETE", "/{pk}"))
SKIP_DIRS = {"node_modules", ".git", "venv", ".venv", "env", "site-packages", "__pycache__", "migrations",
             "static", "dist", "build", ".tox"}
MAX_BYTES = 2_000_000
MAX_DEPTH = 10

DJANGO_PARAM_RE = re.compile(r"<(?:\w+:)?(\w+)>")
REGEX_GROUP_RE = re.compile(r"\(\?P<(\w+)>[^)]*\)")


def _name(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _dotted(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        head = _dotted(node.value)
        return f"{head}.{node.attr}" if head else ""
    return ""


def _str(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _kw(call: ast.Call, key: str):
    return next((k.value for k in call.keywords if k.arg == key), None)


def django_path(raw: str) -> str:
    """A Django `path()` or `re_path()` pattern as a route uri: `<int:id>` and `(?P<id>…)` -> `{id}`."""
    s = REGEX_GROUP_RE.sub(r"{\1}", raw)     # first: `(?P<id>…)` also holds a `<id>`
    s = DJANGO_PARAM_RE.sub(r"{\1}", s)
    s = s.lstrip("^").rstrip("$")
    s = re.sub(r"\\(.)", r"\1", s)
    return s


def _join(*parts: str) -> str:
    return "/".join(p.strip("/") for p in parts if p and p.strip("/"))


class _Module:
    def __init__(self, rel: str, tree: ast.Module):
        self.rel = rel
        self.tree = tree
        self.imports: dict[str, tuple[str, str]] = {}   # local name -> (module, attribute or "")
        self.lists: dict[str, list[ast.AST]] = {}       # url list name -> its elements
        self.extra: dict[str, list[tuple[str, ast.AST]]] = {}   # name -> ("router", node) for += router.urls
        self.routers: dict[str, str] = {}               # router variable -> its own prefix
        self.drf: dict[str, list[tuple[str, ast.AST, int]]] = {}  # DRF router -> [(prefix, viewset, line)]
        self.mounts: list[tuple[str, ast.AST, str]] = []  # (parent router, child expression, prefix)
        self.decorated: list[tuple[str, str, str, int]] = []   # (router, verbs, uri, function name, line)


def module_name(rel: str) -> str:
    mod = rel[:-3].replace("/", ".")
    return mod[:-9] if mod.endswith(".__init__") else mod


def _read(m: _Module, package: str) -> None:
    for node in ast.walk(m.tree):
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".") if package else []
                parts = parts[:len(parts) - node.level + 1] if node.level > 1 else parts
                base = ".".join(p for p in parts + ([base] if base else []) if p)
            for a in node.names:
                m.imports[a.asname or a.name] = (base, a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                m.imports[a.asname or a.name.split(".")[0]] = (a.name if a.asname else a.name.split(".")[0], "")
    for node in m.tree.body:
        target, value, add = None, None, False
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target, value = node.target.id, node.value
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and isinstance(node.op, ast.Add):
            target, value, add = node.target.id, node.value, True
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) \
                and isinstance(node.value.func, ast.Attribute) and isinstance(node.value.func.value, ast.Name):
            call, var = node.value, node.value.func.value.id
            if call.func.attr == "append" and call.args and var in m.lists:
                m.lists[var].append(call.args[0])
            elif call.func.attr == "extend" and call.args and isinstance(call.args[0], (ast.List, ast.Tuple)) \
                    and var in m.lists:
                m.lists[var].extend(call.args[0].elts)
            elif call.func.attr == "register" and var in m.drf and call.args:
                pre = _str(call.args[0])
                if pre is not None and len(call.args) > 1:
                    m.drf[var].append((pre, call.args[1], node.lineno))
            elif call.func.attr in ("include_router", "register_blueprint", "mount", "add_routes") and call.args:
                pre = _str(_kw(call, "prefix")) or _str(_kw(call, "url_prefix")) or ""
                if call.func.attr == "mount" and call.args and _str(call.args[0]) is not None:
                    pre = _str(call.args[0])
                    child = call.args[1] if len(call.args) > 1 else None
                else:
                    child = call.args[0]
                if child is not None:
                    m.mounts.append((var, child, pre))
            continue
        else:
            continue
        if isinstance(value, ast.Call) and _name(value.func) in ROUTER_MAKERS:
            m.routers[target] = _str(_kw(value, "prefix")) or _str(_kw(value, "url_prefix")) or ""
        elif isinstance(value, ast.Call) and _name(value.func) in DRF_ROUTERS:
            m.drf[target] = []
        elif isinstance(value, (ast.List, ast.Tuple)):
            if add and target in m.lists:
                m.lists[target].extend(value.elts)
            else:
                m.lists[target] = list(value.elts)
        elif add and isinstance(value, ast.Attribute) and value.attr == "urls":
            m.extra.setdefault(target, []).append(("router", value))
    for node in ast.walk(m.tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for d in node.decorator_list:
            if not (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                    and isinstance(d.func.value, ast.Name) and d.args):
                continue
            uri, attr = _str(d.args[0]), d.func.attr
            if uri is None:
                continue
            if attr in DECORATOR_VERBS:
                verbs = DECORATOR_VERBS[attr]
            elif attr in ("route", "api_route"):
                ms = _kw(d, "methods")
                names = [_str(e) for e in ms.elts] if isinstance(ms, (ast.List, ast.Tuple, ast.Set)) else []
                verbs = "|".join(x.upper() for x in names if x) or "GET"
            else:
                continue
            m.decorated.append((d.func.value.id, verbs, uri, node.name, node.lineno))


class _Project:
    def __init__(self, root: str):
        self.modules: dict[str, _Module] = {}
        self.by_rel: dict[str, str] = {}
        for dp, dirs, fns in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
            for fn in sorted(fns):
                if not fn.endswith(".py"):
                    continue
                path = os.path.join(dp, fn)
                rel = os.path.relpath(path, root).replace(os.sep, "/")
                try:
                    if os.path.getsize(path) > MAX_BYTES:
                        continue
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        text = fh.read()
                except OSError:
                    continue
                if not re.search(r"urlpatterns|path\(|\.route\(|\.get\(|\.post\(|Router\(|include_router|"
                                 r"register_blueprint|\.register\(", text):
                    continue
                try:
                    tree = ast.parse(text, filename=rel)
                except (SyntaxError, ValueError):
                    continue
                mod = _Module(rel, tree)
                name = module_name(rel)
                _read(mod, name if fn == "__init__.py" else name.rpartition(".")[0])
                self.modules[name] = mod
        self.rows: list[dict] = []
        self.seen: set[tuple[str, str, str]] = set()

    # -- names ----------------------------------------------------------------------------------
    def module(self, dotted: str) -> _Module | None:
        """A module by its dotted name; a project nested in a folder may import it without that folder."""
        if dotted in self.modules:
            return self.modules[dotted]
        hits = [k for k in self.modules if k.endswith("." + dotted)]
        return self.modules[hits[0]] if len(hits) == 1 else None

    def file_of(self, dotted: str) -> str | None:
        m = self.module(dotted)
        if m:
            return m.rel
        return dotted.replace(".", "/") + ".py" if dotted else None

    def action(self, mod: _Module, node) -> str:
        """`<file>:<function>` of a view expression."""
        if isinstance(node, ast.Call):
            if _name(node.func) == "as_view" and isinstance(node.func, ast.Attribute):
                return self.action(mod, node.func.value)
            if node.args:   # a decorator-style wrapper: csrf_exempt(view), login_required(view)
                return self.action(mod, node.args[0])
            return ""
        if isinstance(node, ast.Name):
            src = mod.imports.get(node.id)
            if src and src[1]:
                return f"{self.file_of(src[0])}:{src[1]}"
            return f"{mod.rel}:{node.id}"
        if isinstance(node, ast.Attribute):
            head = _dotted(node.value)
            src = mod.imports.get(head.split(".")[0]) if head else None
            if src:
                base = src[0] + ("." + src[1] if src[1] else "")
                rest = head.split(".")[1:]
                return f"{self.file_of('.'.join([base] + rest))}:{node.attr}"
            return node.attr
        if isinstance(node, ast.Lambda):
            return "Closure"
        return ""

    def emit(self, verbs: str, uri: str, action: str, rel: str, line: int, name: str = "") -> None:
        key = (verbs, uri, action)
        if key in self.seen:
            return
        self.seen.add(key)
        self.rows.append({"method": verbs, "uri": uri, "name": name, "action": action, "middleware": [],
                          "path": f"{rel}:{line}", "source": "code"})

    # -- Django ---------------------------------------------------------------------------------
    def target(self, mod: _Module, node):
        """What `include(x)` names: (module, list name) or (module, ("router", var))."""
        if isinstance(node, ast.Tuple) and node.elts:
            return self.target(mod, node.elts[0])
        s = _str(node)
        if s is not None:
            m = self.module(s)
            return (m, "urlpatterns") if m else None
        if isinstance(node, ast.Name):
            if node.id in mod.lists:
                return mod, node.id
            src = mod.imports.get(node.id)
            if src:
                m = self.module(src[0])
                if m and src[1]:
                    return m, src[1]
                m = self.module(".".join(p for p in src if p))
                return (m, "urlpatterns") if m else None
            return None
        if isinstance(node, ast.Attribute):
            if node.attr == "urls" and isinstance(node.value, ast.Name):
                var = node.value.id
                if var in mod.drf:
                    return mod, ("router", var)
                src = mod.imports.get(var)
                m = self.module(src[0]) if src else None
                if m and src[1] in m.drf:
                    return m, ("router", src[1])
                return None
            if node.attr == "urlpatterns":
                src = mod.imports.get(_dotted(node.value).split(".")[0])
                m = self.module(".".join(p for p in src if p)) if src else None
                return (m, "urlpatterns") if m else None
        return None

    def walk_list(self, mod: _Module, name, base: str, depth: int, trail: tuple) -> None:
        if depth > MAX_DEPTH or (mod.rel, str(name)) in trail:
            return
        trail = trail + ((mod.rel, str(name)),)
        if isinstance(name, tuple):
            for pre, view, line in mod.drf.get(name[1], []):
                for verbs, tail in DRF_ROUTES:
                    self.emit(verbs, _join(base, pre, tail), self.action(mod, view), mod.rel, line)
            return
        for kind, node in mod.extra.get(name, []):
            t = self.target(mod, node)
            if t:
                self.walk_list(t[0], t[1], base, depth + 1, trail)
        for el in mod.lists.get(name, []):
            if isinstance(el, ast.Starred):
                t = self.target(mod, el.value)
                if t:
                    self.walk_list(t[0], t[1], base, depth + 1, trail)
                continue
            if not (isinstance(el, ast.Call) and el.args):
                continue
            raw = _str(el.args[0])
            verbs = [k for k in el.keywords if k.arg in VERB_KWARGS]
            if raw is None or not (_name(el.func) in ROUTE_CALLS or verbs):
                continue
            uri = _join(base, django_path(raw))
            view = el.args[1] if len(el.args) > 1 else None
            if isinstance(view, ast.Call) and _name(view.func) == "include" and view.args:
                t = self.target(mod, view.args[0])
                if t:
                    self.walk_list(t[0], t[1], uri, depth + 1, trail)
                continue
            if isinstance(view, (ast.List, ast.Tuple)):
                continue
            label = _str(_kw(el, "name")) or ""
            for k in verbs:
                handler = k.value.elts[0] if isinstance(k.value, ast.Tuple) and k.value.elts else k.value
                self.emit(k.arg, uri, self.action(mod, handler), mod.rel, el.lineno, label)
            if view is not None and not verbs:
                self.emit("GET|POST|PUT|PATCH|DELETE", uri, self.action(mod, view), mod.rel, el.lineno, label)

    # -- decorator routers ----------------------------------------------------------------------
    def prefixes(self, mod: _Module, var: str, depth: int = 0) -> list[str]:
        """The full prefixes of a router variable: its own prefix under each place that mounts it."""
        own = mod.routers.get(var, "")
        if depth > MAX_DEPTH:
            return [own]
        out = []
        for parent in self.modules.values():
            for pvar, child, pre in parent.mounts:
                if self.router_of(parent, child) == (mod.rel, var):
                    pm = self.modules.get(module_name(parent.rel))
                    for p in self.prefixes(pm, pvar, depth + 1):
                        out.append(_join(p, pre, own))
        return out or [own]

    def router_of(self, mod: _Module, node):
        if isinstance(node, ast.Name):
            if node.id in mod.routers:
                return mod.rel, node.id
            src = mod.imports.get(node.id)
            m = self.module(src[0]) if src else None
            if m and src[1] in m.routers:
                return m.rel, src[1]
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            src = mod.imports.get(node.value.id)
            m = self.module(".".join(p for p in src if p)) if src else None
            if m and node.attr in m.routers:
                return m.rel, node.attr
        return None

    def run(self) -> list[dict]:
        included: set[tuple[str, str]] = set()
        for mod in self.modules.values():
            for name, els in mod.lists.items():
                for el in els:
                    nodes = [el.value] if isinstance(el, ast.Starred) else (
                        [el.args[1].args[0]] if isinstance(el, ast.Call) and len(el.args) > 1
                        and isinstance(el.args[1], ast.Call) and _name(el.args[1].func) == "include"
                        and el.args[1].args else [])
                    for n in nodes:
                        t = self.target(mod, n)
                        if t:
                            included.add((t[0].rel, str(t[1])))
        for key in sorted(self.modules):
            mod = self.modules[key]
            for name in mod.lists:
                if (mod.rel, name) not in included:
                    self.walk_list(mod, name, "", 0, ())
            for var in mod.drf:
                if (mod.rel, str(("router", var))) not in included:
                    self.walk_list(mod, ("router", var), "", 0, ())
            for var, verbs, uri, func, line in mod.decorated:
                if var not in mod.routers:
                    continue
                for pre in self.prefixes(mod, var):
                    self.emit(verbs, _join(pre, uri), f"{mod.rel}:{func}", mod.rel, line)
        return self.rows


def static_routes(root: str) -> list[dict]:
    """The route rows of the Python code under `root`."""
    return _Project(root).run()
