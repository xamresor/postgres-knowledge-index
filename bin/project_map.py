#!/usr/bin/env python3
"""A map of the code written from the published graph: one Markdown page per domain and project, for projects
where nobody wrote docs (and as a second voice where they did).

    project_map.py <map dir> [<docs stage dir>]
        writes <map dir>/<project>/<domain>.md (kept: the server reads it when a doc hit names it) and a
        copy into <stage>/<project>/ki-map/ for the doc index; prints one line per project

A page holds what the graph knows about a domain: its HTTP routes and which frontend files call them, its
classes by kind (controllers, services, models with their tables, jobs, commands...) with file:line and
their methods, the tables it reads and writes, and which other domains it calls and is called by. The
first lines repeat the domain's names as plain words ("inspection certificate expiring"), so a question in
people's words finds the page through the doc search, and the page names the classes to look at.

A page is a document of its project: whoever may read the project reads it. So it holds the symbols, routes
and tables of that project only (a domain that two projects share gives a page in each). Another project
shows only as the far end of an HTTP call, and only under `contracts: all`: the rule of bin/access.py
`filter_graph`. The pages are written at build time, so a change of that setting reaches them with the next build.

No LLM and no code text: only names, paths and links the build already published. The pages are derived
from the code, so they may stay in the data folder like the graph itself. Postgres mode only.
"""
from __future__ import annotations

import collections
import os
import re
import shutil
import sys
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import access  # noqa: E402
import code_search  # noqa: E402
import pg_backend  # noqa: E402

MIN_MEMBERS = 6          # a domain with fewer symbols in a project gets no page there
PAGE_MAX = 7000          # characters per page; the lists are cut to fit
LIST_MAX = 25            # items per list before "... and N more"
KIND_ORDER = [("controller", "Controllers"), ("service", "Services"), ("model", "Models"),
              ("repository", "Repositories"), ("request", "Form requests"), ("resource", "API resources"),
              ("enum", "Enums"), ("interface", "Interfaces"), ("class", "Other classes"),
              ("template", "Frontend components and modules"), ("function", "Functions")]
CLASS_KINDS = {k for k, _ in KIND_ORDER} - {"function"}
LINK_RELS = ("calls", "indirect_call", "http_request", "eloquent", "sql", "references")
NOISE = {"php", "vue", "construct", "handle", "controller", "request", "index", "store", "boot", "register"}
SKIP_LABELS = {"__construct", "handle", "boot", "register", "rules", "authorize", "toArray", "middleware"}


def _slug(text: str) -> str:
    return re.sub(r"[\W_]+", "-", unicodedata.normalize("NFC", text)).strip("-").lower() or "domain"


def _short(action: str) -> tuple[str, str]:
    """'App\\X\\Controllers\\FooController@store' -> ('FooController', 'store');
    a handler read from Go or Python source, 'pkg/path:Func' -> ('', 'Func')."""
    if "@" not in action and ":" in action:
        return "", action.rpartition(":")[2]
    cls, _, method = action.partition("@")
    return cls.rsplit("\\", 1)[-1], method


def _hint(action: str) -> str:
    """The file or package folder a 'pkg/path:Func' handler names ('' for a Laravel action)."""
    return action.rpartition(":")[0] if "@" not in action and ":" in action else ""


def _clip(items: list[str], n: int = LIST_MAX) -> list[str]:
    return items if len(items) <= n else items[:n] + [f"- ... and {len(items) - n} more"]


def load(db, build) -> dict:
    nodes = {}
    for nid, project, label, typ, src, loc in db.execute(
            "SELECT id, project, label, type, attrs->>'source_file', attrs->>'source_location' "
            "FROM nodes WHERE build_id = %s", (build,)):
        nodes[nid] = {"id": nid, "project": project, "label": label, "type": typ, "src": src or "",
                      "line": int(loc[1:]) if loc and loc[1:].isdigit() else None}
    dom: dict[str, str] = {}
    owner: dict[str, str] = {}      # method -> its class
    methods: dict[str, list[str]] = collections.defaultdict(list)
    tables: dict[str, set[str]] = collections.defaultdict(set)   # symbol -> tables
    links: list[tuple[str, str, str]] = []
    for src, dst, rel in db.execute(
            "SELECT source, target, relation FROM edges WHERE build_id = %s AND relation = ANY (%s) ORDER BY seq",
            (build, ["in_domain", "method", "defines_table", "eloquent", "sql", *LINK_RELS])):
        if rel == "in_domain":
            dom[src] = dst
        elif rel == "method":
            owner[dst] = src
            methods[src].append(dst)
        if rel in ("defines_table", "eloquent", "sql") and nodes.get(dst, {}).get("type") == "db_table":
            tables[src].add(dst)
        if rel in LINK_RELS:
            links.append((src, dst, rel))
    contracts = [r for (r,) in db.execute("SELECT row FROM index_rows WHERE kind = 'contracts' ORDER BY seq")]
    return {"nodes": nodes, "dom": dom, "owner": owner, "methods": methods, "tables": tables,
            "links": links, "contracts": contracts}


def _name(g: dict, nid: str) -> str:
    n = g["nodes"].get(nid)
    if not n:
        return nid
    label = n["label"].strip()
    if n["type"] == "method" and nid in g["owner"]:
        cls = g["nodes"].get(g["owner"][nid])
        if cls:
            return f"{cls['label'].strip()}{label if label.startswith('.') else '.' + label}"
    return label


def _where(n: dict) -> str:
    return f"{n['src']}:{n['line']}" if n.get("line") else n["src"]


def _dom_label(g: dict, d: str) -> str:
    n = g["nodes"].get(d)
    return n["label"] if n else d.removeprefix("domain::")


def _dom_title(g: dict, d: str) -> str:
    return _dom_label(g, d).split(":", 1)[-1]


def pages(g: dict, contracts: bool = False) -> dict[str, list[tuple[str, str]]]:
    """-> {project: [(file name, page text)]}. `contracts`: name the far end of an HTTP call in another project."""
    nodes, dom = g["nodes"], g["dom"]
    members: dict[tuple[str, str], list[dict]] = collections.defaultdict(list)      # (domain, project) -> symbols
    for nid, d in dom.items():
        n = nodes.get(nid)
        if n and n["type"] not in ("file", "symbol", "domain", "rationale") and n["src"]:
            members[d, n["project"]].append(n)
    # a method sits in its class's domain when it has none of its own
    for m, c in g["owner"].items():
        if m not in dom and c in dom:
            dom[m] = dom[c]

    by_class: dict[tuple[str, str], list[str]] = collections.defaultdict(list)   # (project, class label) -> ids
    for n in nodes.values():
        if n["type"] in CLASS_KINDS:
            by_class[(n["project"], n["label"].strip().removesuffix(".php"))].append(n["id"])
    by_func: dict[tuple[str, str], list[dict]] = collections.defaultdict(list)   # (project, function) -> nodes
    for n in nodes.values():
        if n["type"] == "function":
            by_func[(n["project"], n["label"].strip().removesuffix("()"))].append(n)
    routes: dict[tuple[str, str], list[dict]] = collections.defaultdict(list)     # (domain, project) -> routes
    for r in g["contracts"]:
        action = r.get("action") or ""
        cls, fn = _short(action)
        if not cls:      # a function handler: the one of that name in the file or package it names
            hint = _hint(action)
            cands = [n for n in by_func.get((r.get("project"), fn), [])
                     if not hint or hint.endswith(n["src"]) or (os.path.dirname(n["src"]) and hint.endswith(os.path.dirname(n["src"])))]
            if len(cands) == 1 and cands[0]["id"] in dom:
                routes[dom[cands[0]["id"]], r["project"]].append(r)
            continue
        for cid in by_class.get((r.get("project"), cls), []):
            if cid in dom:
                routes[dom[cid], r["project"]].append(r)
                break

    # (domain, project) -> {(where the other end is, its name): links}
    calls_out: dict[tuple[str, str], collections.Counter] = collections.defaultdict(collections.Counter)
    calls_in: dict[tuple[str, str], collections.Counter] = collections.defaultdict(collections.Counter)
    own_domains = {(d, nodes[nid]["project"]) for nid, d in dom.items() if nid in nodes}
    for src, dst, rel in g["links"]:
        a, b = dom.get(src), dom.get(dst)
        if not a or not b or rel == "references" or src not in nodes or dst not in nodes:
            continue
        pa, pb = nodes[src]["project"], nodes[dst]["project"]
        if pa == pb:
            if a != b:
                calls_out[a, pa][(_dom_title(g, b), _name(g, dst))] += 1
                calls_in[b, pb][(_dom_title(g, a), _name(g, src))] += 1
        elif pb in access.PSEUDO_REPOS:      # a table: its domain may be known from another project only
            if a != b and (b, pa) in own_domains:
                calls_out[a, pa][(_dom_title(g, b), _name(g, dst))] += 1
        elif contracts and rel == "http_request":      # the endpoint; its domain is the other project's inside
            calls_out[a, pa][(f"project {pb}, over HTTP", _name(g, dst))] += 1
            calls_in[b, pb][(f"project {pa}, over HTTP", _name(g, src))] += 1

    out: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    for (d, project), ms in members.items():
        named = [n for n in ms if n["type"] != "method"]
        if len(ms) < MIN_MEMBERS or not named:
            continue
        words = collections.Counter(w.lower() for n in ms for w in code_search.pieces(n["label"])
                                    if len(w) >= 3 and w.lower() not in code_search.STOP | NOISE)
        folders = collections.Counter(os.path.dirname(n["src"]) for n in ms)
        lines = [f"# {_dom_title(g, d)}: map of the code ({project})", "",
                 "Written by KI from the code graph, not by people: names, files and links only. "
                 "Read the code at the file:line given before relying on it.", "",
                 "Words: " + " ".join(w for w, _ in words.most_common(30)), "",
                 "Folders: " + ", ".join(f"{p}" for p, _ in folders.most_common(6)), ""]
        rs = routes.get((d, project), [])
        if rs:
            lines.append("## HTTP routes")
            items = []
            for r in rs:
                cls, m = _short(r.get("action") or "")
                seen = [c for c in r.get("callers") or [] if contracts or c.get("repo") == project]
                callers = ", ".join(f"{c.get('repo')} {c.get('at')}" for c in seen[:3])
                target = f"{cls}@{m}" if cls else f"{m}()"
                items.append(f"- {r.get('method')} {r.get('uri')} -> {target}" + (f"; called from {callers}" if callers else ""))
            lines += _clip(items) + [""]
        for kind, head in KIND_ORDER:
            ks = sorted((n for n in named if n["type"] == kind), key=lambda n: n["label"])
            if not ks:
                continue
            lines.append(f"## {head}")
            items = []
            for n in ks:
                meth = [nodes[m]["label"].strip(".").removesuffix("()") for m in g["methods"].get(n["id"], []) if m in nodes]
                meth = [m for m in meth if m not in SKIP_LABELS][:10]
                tab = sorted(nodes[t]["label"] for t in g["tables"].get(n["id"], set()) if t in nodes)
                extra = (f"; table {', '.join(tab)}" if tab else "") + (f"; methods {', '.join(meth)}" if meth else "")
                items.append(f"- {n['label'].strip()} ({n['project']}) {_where(n)}{extra}")
            lines += _clip(items) + [""]
        tabs = sorted({nodes[t]["label"] for n in ms for t in g["tables"].get(n["id"], set()) if t in nodes})
        if tabs:
            lines += ["## Tables", ", ".join(tabs), ""]
        for head, counter in (("Calls into other domains", calls_out.get((d, project))),
                              ("Called from other domains", calls_in.get((d, project)))):
            if not counter:
                continue
            per: dict[str, list[str]] = collections.defaultdict(list)
            for (other, name), _ in counter.most_common():
                if len(per[other]) < 4:
                    per[other].append(name)
            lines.append(f"## {head}")
            lines += _clip([f"- {other}: {', '.join(ns)}" for other, ns in per.items()], 12)
            lines.append("")
        text = "\n".join(lines)
        if len(text) > PAGE_MAX:
            text = text[:PAGE_MAX].rsplit("\n", 1)[0] + "\n- ... (cut)"
        out[project].append((_slug(_dom_label(g, d)) + ".md", text + "\n"))
    return out


def write(out_dir: str, by_project: dict[str, list[tuple[str, str]]], stage: str | None = None) -> list[str]:
    """The pages of this build replace those of the last one, in every project: one that gets no page now must
    not keep an old one in the doc index."""
    report = []
    shutil.rmtree(out_dir, ignore_errors=True)
    for project in os.listdir(stage) if stage and os.path.isdir(stage) else []:
        shutil.rmtree(os.path.join(stage, project, "ki-map"), ignore_errors=True)
    for project, ps in sorted(by_project.items()):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", project):
            continue
        folders = [os.path.join(out_dir, project)] + ([os.path.join(stage, project, "ki-map")] if stage else [])
        for folder in folders:
            os.makedirs(folder)
            for name, text in ps:
                with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                    f.write(text)
        report.append(f"[{project}] map: {len(ps)} domain pages")
    return report


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    if not pg_backend.on():
        return 0
    with pg_backend.conn() as db:
        build = pg_backend.graph_build()
        if build is None:
            return 0
        g = load(db, build)
    for line in write(argv[1], pages(g, access.KEEP_CONTRACTS and access.contracts_open()), argv[2] if len(argv) == 3 else None):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
