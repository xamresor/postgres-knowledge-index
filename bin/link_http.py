#!/usr/bin/env python3
"""Inject cross-repo / frontend->backend HTTP edges into a merged graphify graph.

Links frontend `api.<verb>('<path>')` call sites to the Laravel controller node
that serves the matching route (from `php artisan route:list --json`), or to the function that an
OpenAPI spec names for it (bin/openapi.py: `x-handler` or `operationId`, found by name).

Usage:
  link_http.py [--from <caller_repo>] <graph.json> <routes.json> <target_repo> <fe_root> [<fe_root> ...]

`target_repo` is the graphify repo tag whose controllers serve these routes
(e.g. "api" for a webclient->api link, or an admin app's tag for its own frontend).
Run once per (route table, frontend) pair; edges accumulate in the graph.

`--from` is the repo tag of the calling project. A call site is resolved to a node of that repo only,
so two frontends with the same relative path (`src/stores/cart.js`) do not swap their calls. Without
`--from`, a root folder named like a repo decides; else a path found in two repos gives no edge.
"""
from __future__ import annotations

import os
import re
import sys

import graph
import lang
from lang import js_ts, mobile, php_laravel

VERBS = js_ts.VERBS
MOBILE = mobile.EXTENSIONS
CALLERS = lang.FRONTEND + MOBILE
iter_retrofit = mobile.iter_calls


def iter_calls(lines: list[str]):
    """Every recognised API call site — the client shapes live in bin/lang/js_ts.py."""
    return js_ts.iter_calls(lines)


def norm_path(p: str) -> str:
    p = p.strip()
    p = re.sub(r"^\$\{[^}]*\}", "", p)    # drop leading base-URL var: `${API_BASE}/x` -> `/x`
    p = re.sub(r"\$\{[^}]*\}", "{}", p)   # remaining `${id}` -> {}
    # collapse path params BEFORE stripping the query, so an optional Laravel
    # param `{id?}` isn't cut in half by the `?` split below.
    p = re.sub(r"\{[^}]*\}", "{}", p)     # `{id}` / `{id?}` -> {}
    p = re.sub(r":\w+", "{}", p)          # `:id` -> {}
    p = p.split("?", 1)[0]                # strip query string
    p = p.strip().strip("/")
    p = re.sub(r"//+", "/", p)
    return p.lower()


def action_parts(action: str) -> tuple[str, str | None] | None:
    """`App\\Http\\Controllers\\V1\\UserController@users`
       -> ("App/Http/Controllers/V1/UserController.php", "users")
    The whole namespace path is kept: `controller_file()` matches it against real files segment by
    segment, so a namespace root that differs from its folder (`Acme\\Sw` in
    `packages/sw/src`) still matches."""
    cls, _, method = action.partition("@")
    if "Controller" not in cls:
        return None
    return "/".join(cls.split("\\")) + ".php", (method or None)


def min_segments(ns_path: str) -> int:
    """How many trailing segments must match: from `Http/` on when the namespace has it, else
    the folder and the file. A bare file-name match is too weak (`app/Legacy/X.php`)."""
    parts = ns_path.split("/")
    if "Http" in parts:
        return len(parts) - parts.index("Http")
    return min(2, len(parts))


def common_tail(a: list[str], b: list[str]) -> int:
    """Number of equal trailing path segments (case-insensitive: `App` is the folder `app`)."""
    n = 0
    while n < len(a) and n < len(b) and a[-1 - n].lower() == b[-1 - n].lower():
        n += 1
    return n


def controller_file(ns_path: str, files: list[str]) -> str | None:
    """The file among `files` (same base name) whose path shares the longest tail with the
    namespace path. Two files with the same best tail are ambiguous: no match."""
    want = ns_path.split("/")
    need = min_segments(ns_path)
    scored = [(common_tail(want, f.split("/")), f) for f in files]
    scored = [(s, f) for s, f in scored if s >= need]
    if not scored:
        return None
    best = max(s for s, _ in scored)
    top = [f for s, f in scored if s == best]
    return top[0] if len(top) == 1 else None


def tail_match(rel: str, sf: str) -> int:
    """Overlap of a call-site path and a node path when one ends with the other at a segment
    boundary (a `calls` root can sit above or below the code root); 0 when they differ."""
    if rel == sf:
        return len(rel)
    if rel.endswith("/" + sf):
        return len(sf)
    if sf.endswith("/" + rel):
        return len(rel)
    return 0


def handler_parts(action: str) -> tuple[str, str, str] | None:
    """The handler an OpenAPI row names -> ("", function name, file hint). `app/items.py:create`
    names the file too; `Items.create`, `Items@create` and `Items::create` keep only the name."""
    head, sep, name = action.rpartition(":")
    hint = head.rstrip(":") if sep and ("/" in head or "." in head) else ""
    for mark in ("@", "#", "."):
        name = name.rpartition(mark)[2]
    name = name.strip().strip("()")
    return ("", name, hint) if name else None


def load_routes(path: str) -> dict[tuple[str, str], tuple]:
    """(verb, path) -> handler; also ("op", handler name lower case) -> [handlers] for a client generated from
    the spec (js_ts.SDK_RE), which names the operation, not the URL."""
    routes: dict[tuple[str, str], tuple] = {}
    for r in graph.read_json(path):  # a route table is a list, not a graph
        action = r.get("action") or ""
        # OpenAPI rows and rows read from Go or Python source name a function, not a Laravel controller
        ap = handler_parts(action) if r.get("source") in ("openapi", "code") else action_parts(action)
        if not ap:
            continue
        for verb in (r.get("method") or "").split("|"):
            verb = verb.strip().lower()
            if verb in VERBS:
                routes[(verb, norm_path(r["uri"]))] = ap
        if ap[0] == "" and ap[1]:
            ops = routes.setdefault(("op", ap[1].lower()), [])
            if ap not in ops:
                ops.append(ap)
    return routes


def match_operation(routes, raw: str) -> list:
    """The handler of `op:<operation>@<tag>`: the one handler of that name; of several, the ones whose
    file or package names the tag (`getItemsApi` -> ItemsController)."""
    op, _, tag = raw[len(js_ts.OP_PREFIX):].partition("@")
    cands = routes.get(("op", op.lower()), [])
    if len(cands) > 1 and tag:
        cands = [c for c in cands if tag.lower() in c[2].lower()]
    return cands[:1] if len(cands) == 1 else []


def match_route(routes, verb: str, path: str):
    """Exact (verb, path); else a route whose uri is `<base prefix>/<path>` for the same verb —
    the frontend omits the base prefix its base URL supplies (Laravel `api/`, an API version).

    A prefix of base segments only (`api`, `v1`, …) is that case: the shortest one wins. Any other
    prefix means the call site lost part of its own path (`${baseUrl.value}/send` -> `send`): then
    only a single candidate counts. Two (`…/invoices/{}/send` and `…/receipts/{}/send`) is no match —
    picking the shortest once linked a receipt editor to the invoice controller."""
    hit = routes.get((verb, path))
    if hit:
        return hit
    if not path:
        return None
    cands = sorted((u for (v, u) in routes if v == verb and u.endswith("/" + path)), key=len)
    based = [u for u in cands
             if all(php_laravel.BASE_SEGMENT.match(seg) for seg in u[:-len(path) - 1].split("/"))]
    if based:
        return routes[(verb, based[0])]
    targets = {routes[(verb, u)] for u in cands}
    return targets.pop() if len(targets) == 1 else None


WILD_MAX = 4   # a call with a variable segment links to at most this many routes, else to none


def _segments_match(call: list[str], uri: list[str]) -> bool:
    """A `{}` of the call (a variable in its URL) stands for any one segment of the route, a `{}` of
    the route (a parameter) for any one segment of the call."""
    return len(call) == len(uri) and all(c == u or c == "{}" or u == "{}" for c, u in zip(call, uri))


def match_routes(routes, verb: str, path: str) -> list:
    """match_route, and for a call whose URL has a variable segment in the middle
    (`v2/customers/${id}/${kind}/deleted`) every route it can reach: `customers/{}/users/deleted` and
    `customers/{}/drivers/deleted`. The base prefix the frontend leaves out may be in front, as in
    match_route. More than WILD_MAX targets is no match: the call is too vague to say."""
    hit = match_route(routes, verb, path)
    if hit:
        return [hit]
    if "{}" not in path.split("/"):
        return []
    call = path.split("/")
    found = []
    for (v, u), ap in routes.items():
        if v != verb:
            continue
        segs = u.split("/")
        extra = len(segs) - len(call)
        if extra < 0 or not all(php_laravel.BASE_SEGMENT.match(x) for x in segs[:extra]):
            continue
        if _segments_match(call, segs[extra:]) and ap not in found:
            found.append(ap)
    return found if len(found) <= WILD_MAX else []


def parse_args(argv: list[str]) -> tuple[str | None, list[str]]:
    """Split off `--from <repo>`; the rest are the positional arguments."""
    args = list(argv)
    caller = None
    if "--from" in args:
        i = args.index("--from")
        caller = args[i + 1] if i + 1 < len(args) else None
        del args[i:i + 2]
    return caller, args


def main() -> int:
    caller_repo, args = parse_args(sys.argv[1:])
    graph_path, routes_path, target_repo = args[0], args[1], args[2]
    fe_roots = args[3:]
    if not os.path.isfile(routes_path):
        # bin/ki refuses a `serves` project without routes; a hand run with a wrong name gets a line.
        print(f"warning: no route table {routes_path} — no HTTP edges to {target_repo}", file=sys.stderr)
        return 0
    g = graph.load(graph_path)
    routes = load_routes(routes_path)

    # Target side: controller class nodes by file (and file base name), method nodes by (file, name).
    api_class: dict[str, str] = {}
    api_by_base: dict[str, list[str]] = {}
    api_method: dict[tuple[str, str], str] = {}
    api_funcs: dict[str, list[tuple[str, str]]] = {}   # function name -> [(file, node id)]
    api_types: dict[str, list[tuple[str, str]]] = {}   # class name -> [(file, node id)]: a class-based view
    # Caller side, keyed by (repo, source_file): a call site is looked up in its own repo only.
    fe_funcs: dict[tuple[str, str], list[tuple[int, str]]] = {}
    fe_files: dict[tuple[str, str], str] = {}
    php_methods: dict[tuple[str, str], list[tuple[int, str]]] = {}
    php_files: dict[tuple[str, str], str] = {}
    by_base: dict[str, set[tuple[str, str]]] = {}
    for n in graph.nodes(g):
        sf = (n.get("source_file") or "").lstrip("/")
        if not sf:
            continue
        repo, label = n.get("repo"), str(n.get("label", ""))
        loc = str(n.get("source_location") or "")
        line = int(loc[1:]) if loc.startswith("L") and loc[1:].isdigit() else None
        is_method = label.startswith(".") and label.endswith("()")
        if repo == target_repo:
            if label.endswith("()"):
                api_funcs.setdefault(label.lstrip(".")[:-2], []).append((sf, n["id"]))
            if is_method:
                api_method.setdefault((sf, label.strip(".()").lower()), n["id"])
            elif "." not in label and sf not in api_class:
                api_class[sf] = n["id"]
                api_by_base.setdefault(os.path.basename(sf), []).append(sf)
            if label and not label.endswith("()") and "." not in label and "/" not in label:
                api_types.setdefault(label, []).append((sf, n["id"]))
            # A project whose own frontend calls its own routes (serves = itself): its nodes are
            # call sites too, so they also go into the caller maps below.
            if repo != caller_repo:
                continue
        key = (repo, sf)
        if sf.endswith(CALLERS):
            if label.endswith(CALLERS):
                fe_files.setdefault(key, n["id"])
            if line is not None and label.endswith("()"):
                fe_funcs.setdefault(key, []).append((line, n["id"]))
        elif sf.endswith(".php"):
            if is_method and line is not None:
                php_methods.setdefault(key, []).append((line, n["id"]))
            elif label == os.path.basename(sf):
                php_files.setdefault(key, n["id"])
        else:
            continue
        by_base.setdefault(os.path.basename(sf), set()).add(key)

    def api_node_for(ns_path: str, method: str | None, hint: str = ""):
        if not ns_path:  # a handler named by name (OpenAPI, Go, Python): one function of that name, else none
            def in_hint(cands):
                # the hint is the handler's file, or its package folder (a Go import path)
                h = hint.lstrip("./")
                return [c for c in cands if tail_match(h, c[0]) or tail_match(h, os.path.dirname(c[0]))]
            for table in (api_funcs, api_types):    # a function first, else a class-based view
                cands = table.get(method or "", [])
                if hint:
                    cands = in_hint(cands)
                if cands:
                    return cands[0][1] if len(cands) == 1 else None
            return None
        cls_file = controller_file(ns_path, api_by_base.get(os.path.basename(ns_path), []))
        if not cls_file:
            return None
        if method:  # prefer the controller METHOD node so usage chain continues
            mid = api_method.get((cls_file, method.lower()))
            if mid:
                return mid
        return api_class[cls_file]  # fallback: the controller class node

    def caller_key(rel: str, hints: set[str]) -> tuple[str, str] | None:
        """The (repo, source_file) of a call site. `--from` names the repo; without it, a root
        folder named like a repo decides, else the path must be unique across the repos."""
        cands = [(tail_match(rel, sf), (repo, sf))
                 for repo, sf in by_base.get(os.path.basename(rel), ())]
        cands = [c for c in cands if c[0]]
        if caller_repo:
            cands = [c for c in cands if c[1][0] == caller_repo]
        else:
            repos = {k[0] for _, k in cands}
            if len(repos) > 1:
                cands = [c for c in cands if c[1][0] in hints]
        if not cands:
            return None
        best = max(score for score, _ in cands)
        top = {k for score, k in cands if score == best}
        return top.pop() if len(top) == 1 else None

    def enclosing(funcs: list[tuple[int, str]], line: int) -> str | None:
        before = [f for f in funcs if f[0] <= line]
        return max(before)[1] if before else None

    # PHP backends calling another service: the call's source is its enclosing method (the method
    # node with the latest start line not after the call), else the file node of that file.
    def php_node_for(key: tuple[str, str] | None, line: int):
        if not key:
            return None
        return enclosing(php_methods.get(key, []), line) or php_files.get(key)

    # A frontend call's source is its enclosing function (the function node with the latest start line
    # not after the call), else the file. Linking the file made every function of an API module share
    # all of its routes, so a path from one function could leave through another function's route.
    def fe_node_for(key: tuple[str, str] | None, line: int = 0):
        if not key:
            return None
        return (enclosing(fe_funcs.get(key, []), line) if line else None) or fe_files.get(key)

    edges, matched, unmatched, seen = [], 0, 0, set()
    for root in fe_roots:
        repo_root = os.path.dirname(root.rstrip("/"))
        hints = {os.path.basename(repo_root), os.path.basename(root.rstrip("/"))}
        for dp, dirs, files in os.walk(root):
            # don't scan dependency / build output — not our source, and slow
            dirs[:] = js_ts.prune(dirs)
            for fn in files:
                backend = fn.endswith(".php")
                if not (backend or fn.endswith(CALLERS)):
                    continue
                if backend and re.search(r"(^|/)tests?(/|$)", os.path.relpath(dp, root)):
                    continue  # a test calls its own API through the test client, not another service
                fp = os.path.join(dp, fn)
                rel = os.path.relpath(fp, repo_root)
                # Not a device or a pipe, not a link out of the calls folder; at most
                # graph.MAX_SOURCE_BYTES.
                text = graph.read_source(fp, root)
                if text is None:
                    continue
                if backend:
                    calls = list(php_laravel.iter_backend_calls(text))
                elif fn.endswith(MOBILE):
                    calls = list(iter_retrofit(text.splitlines()))
                else:
                    calls = list(iter_calls(text.splitlines()))
                key = caller_key(rel, hints) if calls else None
                for i, verb, raw in calls:
                    src_node = php_node_for(key, i) if backend else fe_node_for(key, i)
                    if raw.startswith(js_ts.OP_PREFIX):
                        aps = match_operation(routes, raw)
                        # the edge carries the route's verb and uri, as a call by URL would
                        hit = next(((v, u) for (v, u), ap in routes.items() if aps and ap == aps[0] and v != "op"), None)
                        if hit:
                            verb, raw = hit
                    else:
                        aps = match_routes(routes, verb, norm_path(raw))
                    tgts = [t for t in (api_node_for(*ap) for ap in aps) if t]
                    if not (src_node and tgts):
                        unmatched += 1
                        continue
                    for tgt in tgts:
                        sig = (src_node, tgt, verb, norm_path(raw))
                        if sig in seen:
                            continue
                        seen.add(sig)
                        matched += 1
                        # INFERRED, not EXTRACTED: the route match is exact (or a variable segment, see
                        # match_routes), and both endpoints are resolved by file-suffix heuristics.
                        edges.append({
                            "relation": "http_request",
                            "confidence": "INFERRED",
                            "confidence_score": 0.9 if len(tgts) == 1 else 0.7,
                            "weight": 1.0,
                            "http_method": verb.upper(),
                            "http_uri": norm_path(raw),
                            "source_file": rel,
                            "source_location": f"L{i}",
                            "source": src_node,
                            "target": tgt,
                        })

    graph.links(g).extend(edges)
    graph.save(g, graph_path)
    pairs = {(graph.repo_of(e["source"]), graph.repo_of(e["target"])) for e in edges}
    print(f"[{target_repo}] http edges: {len(edges)} matched, {unmatched} unmatched; pairs={pairs}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
