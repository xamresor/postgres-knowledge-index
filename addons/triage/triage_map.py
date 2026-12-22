"""Frames and ticket words onto the code graph (triage add-on, BSL 1.1).

Pure functions over one graph in node-link form (the caller's view, already cut to its projects) and the
rows of the contract index. No I/O, no code text: the answer holds names, files and line numbers only.

  View(graph)                   the indexes the two tools need, built once per graph view
  map_frame(view, frame)        a frame -> the graph node of the method or class it ran in
  routes_to(view, routes, ids)  the HTTP routes whose handler reaches these nodes, with the chain
  rank_ticket(view, routes, t)  endpoints, controllers, tables and frontend screens a ticket's words name

A frame is mapped by its file (the longest path suffix the graph knows) and line (the last symbol that
starts at or above it, as review_context does), checked against the function name the frame gives. The
graph keeps the start line of each symbol, not its end: a line below the last method of a file maps to
that method. Without a file (a C# release build, Java `Unknown Source`) the class and method names are
looked up instead.
"""
from __future__ import annotations

import math
import re
from bisect import bisect_right
from collections import defaultdict, deque

import code_search
import contracts
import query_build
import review

SYMBOL_TYPES = review.SYMBOL_TYPES
CONTAINER_TYPES = review.CONTAINER_TYPES
DEPENDS = review.DEPENDS
DEPTH = 4                 # caller steps walked up from a frame to find the route handler
FRONTEND_EXT = (".vue", ".tsx", ".jsx", ".svelte", ".ts", ".js", ".dart", ".swift", ".kt")
SCREEN_HINT = re.compile(r"(^|/)(pages?|views?|screens?|routes|components|features|app)/", re.I)

STOP = set("""a an the and or but if then else when while of to in on at by for with from into onto about over
under after before during is are was were be been being am do does did done have has had having it its this that
these those there here i we you he she they me us him them my our your his her their not no yes can cant cannot
could would should will shall may might must just also only very too so such than as up down out off again more
most some any all each every both few other same own please thanks thank hello hi team issue issues bug bugs error
errors problem problems fix fixed fixes broken break breaks work works working worked doesnt dont didnt isnt wont
see seen saw get gets got getting go goes went make makes made use uses used using try tried trying need needs want
wants like still now new old something anything nothing someone user users customer customers step steps reproduce
expected actual result results behavior behaviour happen happens happened instead page pages screen click clicked
button open opened shows show shown display displayed sometimes always never time times today yesterday via per
http https www com org api""".split())
# `user`/`users` and `page` are in the list: a ticket says "the user clicks" far more often than it means
# the users table. A ticket that names the table in code form (`users`, UserController) still matches it
# through the identifier pass.


def norm(label: str) -> str:
    """'.place()' -> 'place', 'OrderService' -> 'orderservice'."""
    return str(label or "").strip().lstrip(".").split("(", 1)[0].strip().lower()


def _line(n: dict) -> int:
    return review._line(n)


def code_symbol(n: dict) -> bool:
    """A node a stack frame can run in. The graph's type `symbol` also holds docstrings (Python), `use`
    imports (PHP) and constants; a JS/TS function is a `symbol` whose label ends with `()`. A docstring
    starts one line below its method and would take every line of it."""
    t = n.get("type")
    if t == "symbol":
        return str(n.get("label") or "").strip().endswith("()")
    return t in SYMBOL_TYPES


class View:
    """The lookups over one graph view. Built per call; cached by the plugin per graph view."""

    def __init__(self, graph: dict, repos: set[str] | None = None):
        """`repos`: the projects whose code a frame or a ticket may be mapped to (None = all). The view of a
        limited caller also holds the endpoints of other projects that its own code calls; those stay out of
        the lookups, so a frame never resolves into a project the caller may not see."""
        self.nodes = {n["id"]: n for n in graph.get("nodes", []) if n.get("id") is not None}
        edges = graph.get("links") if "links" in graph else graph.get("edges", [])
        own = [n for n in self.nodes.values() if repos is None or n.get("repo") in repos]
        by_file: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for n in own:
            if n.get("source_file") and code_symbol(n):
                by_file[(n.get("repo", ""), n["source_file"])].append(n)
            elif n.get("source_file") and n.get("type") == "file":
                by_file.setdefault((n.get("repo", ""), n["source_file"]), [])
        self.by_file = {k: sorted(v, key=_line) for k, v in by_file.items()}
        self.file_node: dict[tuple[str, str], str] = {}
        for n in own:
            if n.get("type") == "file" and n.get("source_file"):
                self.file_node[(n.get("repo", ""), n["source_file"])] = n["id"]
        self.keys_of: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for key in self.by_file:
            self.keys_of[key[1]].append(key)
        self.depth = max((k.count("/") + 1 for k in self.keys_of), default=0)
        self.owner: dict[str, str] = {}
        self.members: dict[str, list[str]] = defaultdict(list)
        self.rev: dict[str, list[tuple[str, str]]] = defaultdict(list)    # id -> [(dependent, relation)]
        self.near: dict[str, set[str]] = defaultdict(set)                  # undirected, no domain anchors
        self.http_in: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        self.domains: dict[str, set[str]] = defaultdict(set)
        for e in edges:
            rel, s, t = e.get("relation"), e.get("source"), e.get("target")
            if s not in self.nodes or t not in self.nodes:
                continue
            a, b = self.nodes[s], self.nodes[t]
            if rel == "in_domain":
                d, x = (t, s) if b.get("type") == "domain" or b.get("repo") == "domain" else (s, t)
                self.domains[x].add(str(self.nodes[d].get("label") or d))
                continue
            if rel in ("contains", "method"):
                if b.get("type") in CONTAINER_TYPES and a.get("type") not in CONTAINER_TYPES:
                    s, t = t, s
                if self.nodes[s].get("type") in CONTAINER_TYPES:
                    self.owner[t] = s
                    self.members[s].append(t)
            if rel in DEPENDS:
                dep, on = review._orient(e, a, b)
                self.rev[on].append((dep, rel))
            if rel == "http_request":
                self.http_in[t].append((s, str(e.get("http_method") or ""), str(e.get("http_uri") or "")))
            self.near[s].add(t)
            self.near[t].add(s)
        # a method with no `method`/`contains` edge belongs to the class of its file that starts above it
        for syms in self.by_file.values():
            box = None
            for n in syms:
                if n.get("type") in CONTAINER_TYPES:
                    box = n["id"]
                elif box and n["id"] not in self.owner and str(n.get("label") or "").startswith("."):
                    self.owner[n["id"]] = box
                    self.members[box].append(n["id"])
        self.by_label: dict[str, list[str]] = defaultdict(list)
        for n in own:
            if code_symbol(n) or n.get("type") == "file":
                self.by_label[norm(n.get("label"))].append(n["id"])
        for n in self.nodes.values():           # tables are shared (repo `db`): the view already cut them
            if n.get("type") == "db_table":
                self.by_label[norm(n.get("label"))].append(n["id"])

    # --- names -----------------------------------------------------------------------------------
    def name(self, nid: str) -> str:
        """`repo:Class.method()` for a method, `repo:Class` for a class, the label otherwise."""
        n = self.nodes[nid]
        label = str(n.get("label") or nid).strip()
        own = self.owner.get(nid)
        if own and label.startswith("."):
            label = f"{str(self.nodes[own].get('label') or '').strip()}{label}"
        return f"{n.get('repo')}:{label}" if n.get("repo") else label

    def where(self, nid: str) -> str:
        n = self.nodes[nid]
        loc = n.get("source_location") or ""
        return f"{n.get('source_file', '')}:{loc}" if loc else str(n.get("source_file") or "")

    def domain(self, nid: str) -> list[str]:
        out = set(self.domains.get(nid, ()))
        own = self.owner.get(nid)
        if own:
            out |= self.domains.get(own, set())
        n = self.nodes[nid]
        if n.get("domain"):
            out.add(str(n["domain"]))
        elif own and self.nodes[own].get("domain"):
            out.add(str(self.nodes[own]["domain"]))
        return sorted(out)

    def find(self, path: str) -> list[tuple[str, str]]:
        """Graph files for a frame's path: the longest suffix of the path that the graph knows.
        A bare file name (one segment) counts only when the frame gives no folder at all."""
        parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
        if not parts:
            return []
        for i in range(max(0, len(parts) - self.depth), len(parts)):
            if i == len(parts) - 1 and len(parts) > 1:
                break               # only the file name is left: too weak (index.ts, views.py)
            keys = self.keys_of.get("/".join(parts[i:]))
            if keys:
                return sorted(keys)
        return []


def map_frame(view: View, f: dict) -> dict | None:
    """-> {"node": id, "how": why this node, "also": [other candidate ids]} or None (not in the index)."""
    func = None if f.get("callee") else (f.get("func") or None)
    want = norm(func) if func else ""
    line = f.get("line")
    if f.get("file"):
        keys = view.find(f["file"])
        picks = []
        # the same path in two projects (two Laravel apps both have app/Models/User.php): a project whose
        # name is a folder of the frame's path (/var/www/<project>/...) goes first
        folders = set(str(f["file"]).split("/"))
        for key in keys:
            syms = [n for n in view.by_file.get(key, []) if _line(n) > 0]
            hit = _in_file(view, syms, line, want)
            bonus = 10 if key[0] in folders else 0
            if hit:
                picks.append((hit[0], hit[1], hit[2] + bonus))
            elif key in view.file_node:
                picks.append((view.file_node[key], "file only (no symbol at that line in the graph)", bonus))
        if picks:
            picks.sort(key=lambda p: -p[2])
            best = picks[0]
            if len({view.nodes[p[0]].get("repo") for p in picks}) > 1 and best[2] < 10:
                best = (best[0], f"{best[1]}; the same path is in {len(picks)} projects", best[2])
            return {"node": best[0], "how": best[1], "also": [p[0] for p in picks[1:]]}
    cls = (f.get("cls") or "").lower()
    if want or cls:
        found = []
        for nid in view.by_label.get(want, []) if want else []:
            own = view.owner.get(nid)
            if cls and own and norm(view.nodes[own].get("label")) == cls:
                found.append((nid, "class and method name"))
            elif not cls and view.nodes[nid].get("type") in ("method", "function"):
                found.append((nid, "function name only"))
        if not found and cls:
            found = [(nid, "class name") for nid in view.by_label.get(cls, [])
                     if view.nodes[nid].get("type") in CONTAINER_TYPES]
        if found and (len(found) <= 3 or "class" in found[0][1]):
            return {"node": found[0][0], "how": found[0][1] + ("" if len(found) == 1 else f", {len(found)} matches"),
                    "also": [x[0] for x in found[1:]]}
    return None


def _in_file(view: View, syms: list[dict], line: int | None, want: str):
    """(node id, how, score) of the symbol a line of this file is in, or None."""
    if not syms:
        return None
    starts = [_line(n) for n in syms]
    by_line = None
    if line:
        # the innermost symbol that starts at or above the line: a method, not its class
        i = bisect_right(starts, line) - 1
        if i >= 0:
            by_line = syms[i]
    named = [n for n in syms if want and norm(n.get("label")) == want and (not line or _line(n) <= line)]
    if named:
        n = max(named, key=_line)
        if by_line is not None and by_line["id"] == n["id"]:
            return n["id"], "file, line and name agree", 3
        return n["id"], "file and name (the line points elsewhere)" if line else "file and name", 2
    if by_line is not None:
        how = "file and line" + (f" (the frame names '{want}', the graph has no such symbol here)" if want else "")
        return by_line["id"], how, 1
    return None


def walk_up(view: View, seeds: list[str], depth: int = DEPTH) -> dict[str, tuple[int, str | None]]:
    """Every node that depends on a seed, up to `depth` steps: id -> (steps, the node one step closer).
    A method's class counts as a step: a route names the class or the method."""
    seen: dict[str, tuple[int, str | None]] = {s: (0, None) for s in seeds}
    q = deque(seeds)
    while q:
        cur = q.popleft()
        d = seen[cur][0]
        if d >= depth:
            continue
        nxt = [dep for dep, _rel in view.rev.get(cur, [])]
        own = view.owner.get(cur)
        if own:
            nxt.append(own)
        for dep in nxt:
            if dep not in seen:
                seen[dep] = (d + 1, cur)
                q.append(dep)
    return seen


def handler_parts(action: str) -> tuple[str, str, str]:
    """A route's handler -> (qualified class with `\\` separators, method, file hint), case kept.
    `App\\Http\\OrderController@store`, `OrderController#store`, `App\\Http\\OrderController::store`,
    `orders/views.py:create`, `orders.views.OrderView.create`, `Orders.create`, `App\\Livewire\\Page`
    (an invokable class)."""
    a = str(action or "").strip()
    hint = ""
    if ":" in a and ("/" in a.split(":", 1)[0] or a.split(":", 1)[0].endswith((".py", ".go", ".js", ".ts"))):
        hint, a = a.split(":", 1)
    for mark in ("@", "#", "::"):
        if mark in a:
            cls, meth = a.split(mark, 1)
            return cls.replace("/", "\\").strip("\\ "), meth.strip().strip("()"), hint
    if hint:
        return "", a.strip("()"), hint
    a = a.replace("/", "\\").strip("\\ ")
    last = a.rsplit("\\", 1)[-1]
    if "." in last and not last.endswith((".php", ".py")):
        cls, meth = a.rsplit(".", 1)
        return cls.replace(".", "\\"), meth, ""
    return a, "", ""


def action_parts(action: str) -> tuple[str, str, str]:
    """A route's handler -> (class short name, method, file hint), all lower case (see handler_parts)."""
    qual, meth, hint = handler_parts(action)
    return qual.rsplit("\\", 1)[-1].lower(), meth.lower(), hint.lower()


def _qual_parts(qualified: str) -> list[str]:
    return [p.lower() for p in str(qualified or "").replace("/", "\\").split("\\") if p]


def _ns_match(source_file: str, parts: list[str]) -> int:
    """How many trailing namespace segments of `parts` (the class name last) the file path repeats:
    `App\\Http\\Api\\OrderController` in `app/Http/Api/OrderController.php` -> 3. A file named after the
    class is skipped first; a module file (`orders/views.py` for `orders.views.OrderView`) is not."""
    path = [p for p in str(source_file or "").lower().rsplit(".", 1)[0].split("/") if p]
    if path and parts and path[-1] == parts[-1]:
        path = path[:-1]
    ns = parts[:-1]
    k = 0
    while k < min(len(path), len(ns)) and path[-1 - k] == ns[-1 - k]:
        k += 1
    return k


def _route_hits_node(view: View, r: dict, nid: str) -> bool:
    qual, meth, hint = handler_parts(r.get("action") or "")
    parts = _qual_parts(qual)
    cls = parts[-1] if parts else ""
    meth, hint = meth.lower(), hint.lower()
    n = view.nodes[nid]
    if r.get("project") and n.get("repo") != r.get("project"):
        return False
    label = norm(n.get("label"))
    sf = str(n.get("source_file") or "").lower()
    stem = sf.rsplit("/", 1)[-1].split(".", 1)[0]
    own = view.owner.get(nid)
    own_label = norm(view.nodes[own].get("label")) if own else ""
    if len(parts) > 1:
        # a qualified handler: the one class it names, not a namesake in another namespace
        ctl = controller_node(view, r.get("project"), qual)
        if ctl is None:
            return False
        if meth:
            if label != meth:
                return False
            if own:
                return own == ctl
            c = view.nodes[ctl]       # a method with no class edge: the class's own file
            return n.get("repo") == c.get("repo") and n.get("source_file") == c.get("source_file") \
                and stem == cls
        return nid == ctl
    if meth and label == meth:
        if cls and (cls in (stem, own_label)):
            return True
        if not cls and (not hint or sf.endswith(hint) or hint.endswith(sf)):
            return True
    if cls and not meth and label == cls and n.get("type") in CONTAINER_TYPES:
        return True
    return False


def routes_to(view: View, routes: list[dict], seeds: list[str]) -> list[dict]:
    """The routes whose handler is a seed or reaches one: [{route, node, steps, chain}], closest first."""
    up = walk_up(view, seeds)
    out = []
    for r in routes:
        if not r.get("action"):
            continue
        best = None
        for nid, (d, _) in up.items():
            if _route_hits_node(view, r, nid) and (best is None or d < best[1]):
                best = (nid, d)
        if best:
            chain, cur = [], best[0]
            while cur is not None:
                chain.append(cur)
                cur = up[cur][1]
            out.append({"route": r, "node": best[0], "steps": best[1], "chain": chain})
    out.sort(key=lambda x: (x["steps"], str(x["route"].get("uri"))))
    return out


def callers_in_graph(view: View, seeds: list[str]) -> list[tuple[str, str, str]]:
    """Frontend nodes with an http_request edge to a seed or to what reaches it: (node, verb, uri)."""
    up = walk_up(view, seeds)
    out, seen = [], set()
    for nid in up:
        for src, verb, uri in view.http_in.get(nid, []):
            if src not in seen:
                seen.add(src)
                out.append((src, verb, uri))
    return out


# --- tickets ---------------------------------------------------------------------------------------
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:[.:\\][A-Za-z_][A-Za-z0-9_]*)*")
_PATH = re.compile(r"(?:(?P<verb>GET|POST|PUT|PATCH|DELETE)\s+)?(?:https?://[^/\s]+)?(?P<path>/[\w{}:.\-/]*[\w}])", re.I)


def stem(w: str) -> str:
    w = w.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("xes", "ches", "shes", "sses")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def words_of(text: str) -> list[str]:
    """CamelCase, snake_case, kebab-case and plain words -> lower-case stems, no stop words. Accents are folded
    and other scripts split alike, by the split of the code search (bin/code_search.py)."""
    out = []
    for part in code_search.pieces(code_search.fold(str(text or ""))):
        p = part.lower()
        if len(p) >= 3 and p not in STOP and p not in query_build.RU_STOP and not p.isdigit():
            out.append(stem(p))
    return out


def _uri_words(uri: str) -> list[str]:
    return words_of(" ".join(seg for seg in str(uri).split("/") if seg and "{" not in seg and ":" not in seg))


def ticket_terms(text: str) -> tuple[dict[str, int], set[str], list[tuple[str, str]]]:
    """-> ({stem: count}, identifiers written as code, [(verb, normalised path)])."""
    text = str(text or "")
    paths = []
    for m in _PATH.finditer(text):
        p = m["path"]
        if p.count("/") < 1 or re.fullmatch(r"/\d+", p) or "." in p.rsplit("/", 1)[-1]:
            continue
        segs = ["{}" if re.fullmatch(r"\d+|[0-9a-f-]{16,}|[0-9A-Z]{20,}", s, re.I) else s for s in p.split("/")]
        paths.append(((m["verb"] or "").upper(), contracts.norm_uri("/".join(segs))))
    idents = set()
    whole, shape = code_search.shaped(text)       # an identifier in any script, kept as it is spelled
    for m in _IDENT.finditer(shape):
        tok = m.group()
        last = re.split(r"[.:\\]", tok)[-1]
        # code-looking: CamelCase with two humps, snake_case, or a dotted/namespaced name
        if (re.search(r"[a-z][A-Z]", last) and last[:1].isupper()) or "_" in last.strip("_") or tok != last:
            if len(last) >= 4:
                idents.add(whole[m.end() - len(last):m.end()].lower())
    counts: dict[str, int] = defaultdict(int)
    # the words of a URL (host, `api`, `auth`) are matched as a path above, not again as words
    prose = re.sub(r"(?:\b(?:GET|POST|PUT|PATCH|DELETE)\s+)?(?:https?://\S+|(?<![\w/])/[\w{}:.\-/]+)", " ", text)
    for w in words_of(prose):
        counts[w] += 1
    return dict(counts), idents, paths


def _idf(docs: list[set[str]]) -> dict[str, float]:
    df: dict[str, int] = defaultdict(int)
    for d in docs:
        for w in d:
            df[w] += 1
    n = max(1, len(docs))
    return {w: math.log(1 + n / c) for w, c in df.items()}


def rank_ticket(view: View, routes: list[dict], text: str, limit: int = 8) -> dict:
    """Candidates a ticket touches, each with its score and why: {"endpoints", "controllers", "tables",
    "screens", "named", "terms"}. Only the indexes the core already has: the contract rows and the graph."""
    counts, idents, paths = ticket_terms(text)
    terms = set(counts)
    # routes ------------------------------------------------------------------------------------
    rwords = []
    for r in routes:
        cls, meth, _ = action_parts(r.get("action") or "")
        rwords.append(set(_uri_words(r.get("uri", ""))) | set(words_of(r.get("name", ""))) |
                      set(words_of(cls)) | set(words_of(meth)))
    idf = _idf(rwords)
    endpoints = []
    for r, ws in zip(routes, rwords):
        score, why = 0.0, []
        uri = contracts.norm_uri(r.get("uri", ""))
        for verb, p in paths:
            if contracts.uri_matches(p, uri, prefix=True) or contracts.uri_matches(uri, p, prefix=True):
                same_verb = not verb or verb in str(r.get("method", "")).upper().split("|")
                score += 10 if same_verb else 6
                why.append(f"path {verb + ' ' if verb else ''}/{p}")
                break
        hit = sorted(terms & ws)
        if hit:
            score += sum(idf.get(w, 1.0) * min(counts.get(w, 1), 3) ** 0.5 for w in hit)
            why.append("words " + ", ".join(hit))
        cls, meth, _ = action_parts(r.get("action") or "")
        named = [x for x in (cls, f"{meth}") if x and x in idents]
        if named:
            score += 5
            why.append("names " + ", ".join(named))
        if score > 0 and (len(hit) >= 2 or named or any(w.startswith("path") for w in why) or
                          (hit and idf.get(hit[0], 0) >= 1.5)):
            endpoints.append({"route": r, "score": round(score, 2), "why": why})
    endpoints.sort(key=lambda x: (-x["score"], str(x["route"].get("uri"))))
    # controllers: the handlers of the endpoints, then controller classes the words name ----------
    # keyed by (project, controller node), else (project, qualified class): two projects, or two namespaces
    # of one project, may each have an OrderController
    ctl: dict[tuple, dict] = {}
    for ep in endpoints[: limit * 2]:
        qual = handler_parts(ep["route"].get("action") or "")[0]
        cls = qual.rsplit("\\", 1)[-1]
        if not cls or cls == "Closure":
            continue
        project = ep["route"].get("project")
        nid = controller_node(view, project, qual)
        c = ctl.setdefault((project, nid or qual.lower()),
                           {"name": cls, "qualified": qual, "project": project, "score": 0.0, "why": []})
        if nid:
            c["node"] = nid
        c["score"] += ep["score"]
        c["why"].append(f"{ep['route'].get('method')} /{ep['route'].get('uri')}")
    for nid, n in view.nodes.items():
        if n.get("type") != "controller" and not str(n.get("label") or "").endswith("Controller"):
            continue
        if n.get("type") not in CONTAINER_TYPES:
            continue
        ws = set(words_of(n.get("label"))) - {"controller"}
        hit = sorted(terms & ws)
        named = norm(n.get("label")) in idents
        if not hit and not named:
            continue
        label = str(n.get("label"))
        c = ctl.setdefault((n.get("repo"), nid), {"name": label, "qualified": "", "project": n.get("repo"),
                                                 "score": 0.0, "why": []})
        c["score"] += 2.0 * len(hit) + (5 if named else 0)
        c["why"].append(("named " if named else "words ") + ", ".join(hit or [label]))
        c["node"] = nid
    same = defaultdict(int)
    for c in ctl.values():
        same[(c["project"], c["name"])] += 1
    for c in ctl.values():           # two of one name in a project: say which
        if same[(c["project"], c["name"])] > 1:
            c["name"] = c.pop("qualified") or (view.nodes[c["node"]].get("source_file") if c.get("node") else "") \
                or c["name"]
        c.pop("qualified", None)
    controllers = sorted(ctl.values(), key=lambda c: (-c["score"], c["name"], str(c["project"] or "")))
    for c in controllers:
        c["score"] = round(c["score"], 2)
    # tables -------------------------------------------------------------------------------------
    near_ctl = set()
    for c in controllers[:3]:
        if c.get("node"):            # a controller not resolved to one node seeds nothing
            near_ctl |= _within(view, [c["node"]], 3)
    tables = []
    tdocs = {nid: set(words_of(n.get("label"))) for nid, n in view.nodes.items() if n.get("type") == "db_table"}
    tidf = _idf(list(tdocs.values()))
    for nid, ws in tdocs.items():
        label = str(view.nodes[nid].get("label") or "")
        hit = sorted(terms & ws)
        named = label.lower() in idents or label.lower() in text.lower().split()
        score = sum(tidf.get(w, 1.0) for w in hit) + (4 if named else 0)
        why = (["named"] if named else []) + ([f"words {', '.join(hit)}"] if hit else [])
        if nid in near_ctl and (hit or named):
            score += 1.5
            why.append("used near " + ", ".join(c["name"] for c in controllers[:3]))
        if score > 0:
            tables.append({"node": nid, "name": label, "score": round(score, 2), "why": why})
    tables.sort(key=lambda t: (-t["score"], t["name"]))
    # frontend screens ---------------------------------------------------------------------------
    screens: dict[str, dict] = {}
    for ep in endpoints[:limit]:
        for c in ep["route"].get("callers") or []:
            key = f"{c.get('repo')}:{str(c.get('at', '')).split(':L', 1)[0]}"
            s = screens.setdefault(key, {"name": key, "score": 0.0, "why": []})
            s["score"] += ep["score"]
            s["why"].append(f"calls {ep['route'].get('method')} /{ep['route'].get('uri')}")
    front_repos = {c.get("repo") for r in routes for c in r.get("callers") or []}
    for nid, n in view.nodes.items():
        sf = str(n.get("source_file") or "")
        if n.get("type") != "file" or not sf.endswith(FRONTEND_EXT):
            continue
        if n.get("repo") not in front_repos and not SCREEN_HINT.search(sf):
            continue
        ws = set(words_of(sf.rsplit("/", 1)[-1].rsplit(".", 1)[0])) | set(words_of(sf.rsplit("/", 2)[-2] if "/" in sf else ""))
        hit = sorted(terms & ws)
        if not hit:
            continue
        key = f"{n.get('repo')}:{sf}"
        s = screens.setdefault(key, {"name": key, "score": 0.0, "why": []})
        s["score"] += 1.5 * len(hit) + (1 if SCREEN_HINT.search(sf) else 0)
        s["why"].append("words " + ", ".join(hit))
    screen_list = sorted(screens.values(), key=lambda s: (-s["score"], s["name"]))
    for s in screen_list:
        s["score"] = round(s["score"], 2)
    # code the ticket names as code ---------------------------------------------------------------
    named_nodes = []
    for ident in sorted(idents):
        ids = [i for i in view.by_label.get(ident, []) if view.nodes[i].get("type") in SYMBOL_TYPES]
        named_nodes += ids[:3]
    return {"endpoints": endpoints[:limit], "controllers": controllers[:limit], "tables": tables[:limit],
            "screens": screen_list[:limit], "named": named_nodes[:limit],
            "terms": sorted(terms, key=lambda w: -counts[w])[:20], "paths": paths, "idents": sorted(idents)}


def controller_node(view: View, project, qualified: str) -> str | None:
    """The graph node of a route's handler class `App\\Http\\Api\\OrderController` in `project`. A class
    with a namespace needs a file path that repeats at least its last namespace folder
    (`.../Api/OrderController.php`), even when it is the only class of that name: a namesake in another
    namespace is not it. Among several, the one whose path repeats the most of the namespace. A bare class
    name takes the one class of that name. None when no node or no single best one."""
    parts = _qual_parts(qualified)
    if not parts:
        return None
    cache = view.__dict__.setdefault("_ctl_cache", {})
    key = (project, tuple(parts))
    if key in cache:
        return cache[key]
    cands = [i for i in view.by_label.get(parts[-1], [])
             if view.nodes[i].get("type") in CONTAINER_TYPES
             and (not project or view.nodes[i].get("repo") == project)]
    got = None
    if len(parts) == 1:
        got = cands[0] if len(cands) == 1 else None
    elif cands:
        scored = sorted(((_ns_match(view.nodes[i].get("source_file"), parts), i) for i in cands), reverse=True)
        if scored[0][0] >= 1 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            got = scored[0][1]
    cache[key] = got
    return got


def _within(view: View, start: list[str], hops: int) -> set[str]:
    seen = set(start)
    frontier = list(start)
    for _ in range(hops):
        nxt = []
        for cur in frontier:
            for x in view.near.get(cur, ()):
                n = view.nodes.get(x, {})
                if x in seen or n.get("type") == "domain" or n.get("repo") == "domain":
                    continue
                seen.add(x)
                nxt.append(x)
        frontier = nxt
    return seen
