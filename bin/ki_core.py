#!/usr/bin/env python3
"""The read core: every operation this project offers, once, transport-free.

Why this module exists
----------------------
There are three surfaces, and they exist for three different consumers:

  * **MCP (stdio)** — so *agents* can search inside a session. No port, no auth.
  * **HTTP API**    — so *scripts* (bash, python, CI, cron) can run the same search.
  * **web**         — so *a human* can look at status: the graph, index health. Static files only;
                      it is deliberately **not** a client of this core (it must open from `file://`
                      when nothing is running).

The first two are the same contract for machines. Keeping them identical is not a promise to
remember: both adapters dispatch through `call_tool()` here and publish `TOOLS` from here, so a
drift between MCP and HTTP would require deleting code, not forgetting to copy it.

Everything is a subprocess wrapper around the `graphify` and `qmd` CLIs — no Python packages, so the
tool runs where installing packages is not an option.

A third transport, the shared HTTP MCP server (`bin/ki-http`, off by default), also dispatches here.
It passes `allowed` — the projects the caller may see — and the core applies it to the inputs of
every tool (see bin/access.py). `allowed=None` means everything: the local stdio and loopback API.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import contextlib
import contextvars
import fnmatch
import functools
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
import tomllib
from collections import OrderedDict
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

import access
import addons
import contracts
import docs_grade
import grep_tool
import graph as graph_io
import paths
import pg_backend
import pg_docs
import query_build
import settings
import tuning
import warm
from alias_expand import expand as expand_aliases, load_aliases

# Code and data are different roots once the tool is installed — see bin/paths.py.
KI = str(paths.data_home())
GRAPH = str(paths.graph_path())
COLLECTION = os.environ.get("KI_COLLECTION", "ki")

TIMEOUT_GRAPH = 60      # graph queries are sub-second; this is just a safety net
TIMEOUT_DOCS = 150      # qmd's first call loads the embedding model (cold start)
MAX_OUT = 200_000   # sanity cap on one producer's text; callers get it in pages (PAGE_CHARS)

# How a docs search spends memory and time (KI_DOCS_MODE). The per-call `mode` still applies.
#   light - (default) the query document without reranking: BM25 + vectors, embedding model only
#           (~650 MB; 0.2 s with the warm qmd, bin/warm.py).
#   full  - the same with an LLM reranker: a better order, but the reranker model loads (~1.5 GB) and
#           on a CPU each search takes 1-2 minutes (measured 2026-11-19: 81 s and 97 s).
#   bm25  - keywords only (`qmd search`), no model at all (~70 MB).
DOCS_MODE = tuning.value("docs_mode")

# The surface's own contract number, bumped when a tool's shape changes in a breaking way.
# Deliberately NOT the repo version: the repo can release many times without touching the contract,
# and a caller pinning behaviour cares about this number only.
# AGPL section 13: people who use the KI over a network can find its source. A changed copy points
# KI_SOURCE_URL at its own source.
SOURCE_URL = os.environ.get("KI_SOURCE_URL", "https://github.com/xamresor/postgres-knowledge-index")
API_CONTRACT = 2  # 2: docs_search and graph_query removed (use search)


def _read_version() -> str:
    """Repo version from the VERSION file (single source of truth); see CHANGELOG.md."""
    try:
        return (paths.PACKAGE_ROOT / "VERSION").read_text(encoding="utf-8").strip() or "0+unknown"
    except OSError:
        return "0+unknown"


VERSION = _read_version()

# Alias table is deployment data (gitignored aliases.toml); absent file = feature off.
# Loaded once: the table is small and hand-curated, not hot data.
ALIASES = load_aliases()


# --- projects (one qmd collection per project: <COLLECTION>-<name>) ------------------------------
_BLOCKS_CACHE: dict[str, tuple[tuple, list[dict]]] = {}


def _mtime(path: str) -> int:
    try:
        return os.stat(path).st_mtime_ns
    except OSError:
        return 0


def _projects_stamp(cfg=None) -> tuple:
    """Changes when the config or the synced list changes."""
    synced = os.path.join(KI, "synced-projects.json")
    return (_mtime(str(cfg or paths.config_file("ki.projects.toml"))), synced, _mtime(synced))


def _project_blocks(cfg=None) -> list[dict]:
    """The projects of this server: the `[[project]]` tables of ki.projects.toml, then the projects `ki sync`
    listed from the `[[source]]` blocks (<data>/synced-projects.json), as the build takes them: a
    hand-written block wins on a name. [] when the config is missing or broken; a broken synced list leaves
    the hand-written projects. Parsed once per change of either file, not once per call."""
    cfg = str(cfg or paths.config_file("ki.projects.toml"))
    synced = os.path.join(KI, "synced-projects.json")
    stamp = _projects_stamp(cfg)
    hit = _BLOCKS_CACHE.get(cfg)
    if hit is None or hit[0] != stamp:
        try:
            with open(cfg, "rb") as f:
                data = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            return []
        found = data.get("project")
        blocks = [b for b in found if isinstance(b, dict)] if isinstance(found, list) else []
        if data.get("source") and stamp[2]:
            try:
                import sync_sources  # noqa: PLC0415
                own = os.environ.get("KI_SELF_DOCS_NAME") or "ki"
                blocks += sync_sources.synced_projects(
                    {**data, "project": blocks}, synced, own if os.path.isdir(os.path.join(KI, "docs")) else "")
            except Exception:  # noqa: BLE001 — the hand-written projects stay
                pass
        hit = _BLOCKS_CACHE[cfg] = (stamp, blocks)
    return list(hit[1])


def load_projects(cfg=None) -> dict[str, list[str]]:
    """name -> every path the project lists (code, docs, routes, calls), from ki.projects.toml."""
    out: dict[str, list[str]] = {}
    for block in _project_blocks(cfg):
        name = block.get("name")
        if not isinstance(name, str) or not name:
            continue
        roots = []
        for key in ("code", "docs", "routes", "calls"):
            value = block.get(key)
            for r in ([value] if isinstance(value, str) else value if isinstance(value, list) else []):
                if isinstance(r, str) and r:
                    roots.append(os.path.normpath(r))
        out[name] = roots
    return out


def _has_docs(name: str, cfg=None) -> bool:
    """A docs root, or pages the build wrote for the project: its map (bin/project_map.py) or the documents
    found in its code folders (staged as ki-in-code/ next to the map)."""
    return (any(b.get("name") == name and "docs" in b for b in _project_blocks(cfg))
            or os.path.isdir(os.path.join(KI, "map", name)))


def projects_for_dir(cwd: str, projects: dict[str, list[str]]) -> list[str]:
    """Projects that own `cwd`: one of their roots is inside it, or it is inside one of their roots.

    /srv/shop -> shop-api, shop-web, shop-docs (all live under it);
    /srv/shop/apps/web/src -> shop-web. A dir that owns nothing (or the shared
    parent of every project) -> [], meaning: search everything."""
    cwd = os.path.normpath(cwd)
    def inside(a, b):
        return a == b or a.startswith(b.rstrip(os.sep) + os.sep)
    hit = [n for n, roots in projects.items() if any(inside(r, cwd) or inside(cwd, r) for r in roots)]
    return [] if len(hit) == len(projects) else hit


PROJECTS = load_projects()
# Only projects with a `docs` root get a qmd collection (bin/ki build_docs); code-only ones have none.
DOC_PROJECTS = {n for n in PROJECTS if _has_docs(n)}
# The MCP server is started by the consuming session, in that session's directory.
HOME_PROJECTS = projects_for_dir(os.environ.get("KI_SESSION_DIR") or os.getcwd(), PROJECTS)
_LOADED, _LOADED_STAMP = PROJECTS, _projects_stamp()
_REFRESH_LOCK = threading.Lock()


def _replace_in_place(kept, fresh) -> None:
    """Make the dict or set `kept` equal to `fresh` while other threads read it: the new names come first, then
    the old ones go, so a project that stays is there at every moment."""
    kept.update(fresh)
    for name in set(kept) - set(fresh):
        kept.pop(name) if isinstance(kept, dict) else kept.discard(name)


def _refresh_projects() -> None:
    """A running server follows the config and `ki sync`: when either file changed, the known projects are
    read again, in place (other modules hold the same dict). A list somebody else put there is left alone."""
    global _LOADED_STAMP
    if PROJECTS is not _LOADED:
        return
    if _projects_stamp() == _LOADED_STAMP:
        return
    with _REFRESH_LOCK:
        stamp = _projects_stamp()
        if stamp == _LOADED_STAMP:      # another request read the files while this one waited
            return
        fresh = load_projects()
        if fresh:              # nothing: a config caught half-written or broken: keep what is known
            _replace_in_place(PROJECTS, fresh)
            _replace_in_place(DOC_PROJECTS, {n for n in fresh if _has_docs(n)})
        _LOADED_STAMP = stamp


def resolve_collections(args: dict) -> tuple[list[str], str]:
    """-> (qmd collections, scope label). Empty list = every collection in the index."""
    if "_collections" in args:   # set by the core for a limited caller: never empty
        names = list(args["_collections"])
        if not names:
            raise ToolError("no collections to search")
        return names, ", ".join(names)
    if args.get("scope"):
        return [args["scope"]], args["scope"]
    want = (args.get("project") or "").strip()
    if want.lower() == "all":
        return [], "all"
    if want:
        names = [n.strip() for n in want.split(",") if n.strip()]
        unknown = [n for n in names if n not in PROJECTS]
        if unknown:
            raise ToolError(f"unknown project: {', '.join(unknown)} (known: {', '.join(PROJECTS)})")
        docs = [n for n in names if n in DOC_PROJECTS]
        if not docs:
            raise ToolError(f"no docs indexed for: {', '.join(names)} "
                            f"(projects with docs: {', '.join(sorted(DOC_PROJECTS))})")
        return [f"{COLLECTION}-{n}" for n in docs], ", ".join(docs)
    home = [n for n in HOME_PROJECTS if n in DOC_PROJECTS]
    if home:
        return [f"{COLLECTION}-{n}" for n in home], ", ".join(home) + " (auto)"
    return [], "all"

def scope_projects(args: dict, allowed: set[str] | None) -> tuple[set[str] | None, str, bool]:
    """The projects one call works on -> (set, or None = everything; label; chosen automatically?).

    `project` only ever NARROWS. The security boundary is `allowed` (set by the server from the
    caller's token); a project outside it is refused with the same message as an unknown one, so a
    limited caller cannot probe which other projects exist. Without `project`, the session's own
    projects are used (see HOME_PROJECTS), else everything the caller may see."""
    want = (args.get("project") or "").strip()
    if want and want.lower() != "all":
        names = {n.strip() for n in want.split(",") if n.strip()}
        bad = sorted(n for n in names if n not in PROJECTS or (allowed is not None and n not in allowed))
        if bad:
            raise ToolError(f"unknown or not allowed project: {', '.join(bad)}")
        return names, ", ".join(sorted(names)), False
    if not want:
        home = set(HOME_PROJECTS) if allowed is None else set(HOME_PROJECTS) & allowed
        if home:
            return home, ", ".join(sorted(home)) + " (auto)", True
    if allowed is None:
        return None, "all", False
    return _same_grant(allowed), ", ".join(sorted(allowed)), False


def _no_match(out: str) -> bool:
    """graphify found nothing for the term (it says so in a few wordings)."""
    low = out.lower()
    return "no node matching" in low or "no matching nodes" in low or "no unique node match" in low


# graphify prints an edge's confidence word in brackets; the answers show the short tag instead
# (bin/graph.py `confidence_tag`). Only edge lines are touched, never labels or paths elsewhere:
#   explain  `  --> Label [relation] [EXTRACTED] file:L3`
#   query    `EDGE A --relation [EXTRACTED context=call]--> B at=file:L3`
#   path     `  A --relation [EXTRACTED]--> B <--relation [INFERRED]-- C` (the line after the header)
# graphify knows nothing of SCIP, so an edge from a SCIP index shows as `ext` in these lines.
_CONF = r"[A-Z][A-Z_]*"
_EXPLAIN_EDGE = re.compile(rf"(?m)^(  (?:-->|<--) .*?\[[^\[\]\n]*\]) \[({_CONF}|)\](?= |$)")
_QUERY_EDGE = re.compile(rf"(?m)^(EDGE .*? --[^\s\[\]]*) \[({_CONF}|)((?: context=[^\]\n]*)?)\]-->")
_PATH_LINE = re.compile(r"(?m)^(Shortest path \(\d+ hops\):\n)(.*)$")
_PATH_HOP = re.compile(rf"(--[^\s\[\]]+) \[({_CONF}(?:/{_CONF})*)\](?=--)")


def graphify_tags(text: str) -> str:
    """graphify's answer text with the trust tag in place of each edge's `[CONFIDENCE]`."""
    def tag(word: str) -> str:
        return "/".join(graph_io.confidence_tag(w) for w in word.split("/")) if word else ""

    text = _EXPLAIN_EDGE.sub(lambda m: f"{m[1]} {tag(m[2])}" if m[2] else m[1], text)
    text = _QUERY_EDGE.sub(lambda m: " ".join(p for p in (m[1], (tag(m[2]) + m[3]).strip()) if p) + "-->", text)
    return _PATH_LINE.sub(lambda m: m[1] + _PATH_HOP.sub(lambda h: f"{h[1]} {tag(h[2])}", m[2]), text)


# What `graph_affected` walks backwards. graphify's own default list stops at the repo boundary and
# knows nothing of the relations this project adds, so a controller showed no frontend callers and a
# table no models. Never `in_domain`: sharing a domain is not a dependency.
AFFECTED_RELATIONS = (
    "calls", "indirect_call", "references", "imports", "imports_from", "re_exports", "inherits",
    "extends", "implements", "uses", "mixes_in", "embeds",
    "http_request", "eloquent", "fk", "sql", "defines_table", "documents",
)


def graph_call(cmd: list[str], args: dict, allowed: set[str] | None, *terms: str) -> str:
    """Run a graphify command on the graph of the call's projects. An automatic (session) scope
    that finds nothing widens to everything the caller may see, like the docs search does."""
    def graph_of(projects: set[str] | None) -> str:
        graph = graph_for(projects)
        if cmd[1] not in ("path", "affected", "query"):
            return graph
        # path and impact: the same graph minus the domain anchors (see access.path_graph). Neither
        # walks `in_domain`, and an anchor shares its label with the model it is named after, so
        # with anchors `graph_affected Order` stopped at "ambiguous label".
        try:
            return access.path_graph(graph)
        except access.Denied as e:
            raise ToolError(str(e)) from None

    extra = ["--budget", str(args.get("_wide") or _budget(args))] if cmd[1] == "query" else []
    if cmd[1] == "affected":
        extra = [x for r in AFFECTED_RELATIONS for x in ("--relation", r)]

    if cmd[1] in ("explain", "affected") and terms:
        cmd, args, terms = _pinned(cmd, args, allowed, terms)

    warm_ok = [True]   # the worker failed once in this call: the rest of the call runs processes

    def ask(projects: set[str] | None, c: list[str] | None = None) -> tuple[str, dict]:
        """-> (output, how to suggest labels). The warm worker cuts the caller's view of the main
        graph in memory; without it, a filtered file per project set is written and read. In
        Postgres mode there is no file to filter: one worker process answers for the call instead."""
        c = c or cmd
        worker = warm.graph() if warm_ok[0] else None
        in_pg = pg_backend.on()
        if (worker is not None and _graph_ready()) or in_pg:
            full = _full(projects)
            view = {"allowed": None if full else sorted(projects),
                    "routes": c[1] in ("path", "affected", "query")}
            argv = [*c[1:], "--graph", _graph_arg(), *extra]   # c[0] is "graphify"
            out = worker.run(argv, view) if worker is not None else None
            if out is None and in_pg:
                warm_ok[0] = False
                out = _graph_once(argv, view)
                if out is None:
                    raise ToolError("the graph tools need graphify's Python environment; it was not found")
            if out is not None:
                out = graphify_tags(out.strip())
                return (out[:MAX_OUT] or "(no results)"), {
                    "graph": _graph_arg(), "repos": None if full else set(projects),
                    "no_domain": view["routes"]}
            warm_ok[0] = False
        graph = graph_of(projects)
        return graphify_tags(run([*c, "--graph", graph, *extra], warm_ok=False)), {"graph": graph}

    def answer_picked(projects: set[str] | None, label: str) -> str | None:
        """The answer for a name that the picks below resolve (a member, a class, a name defined
        twice) in this scope; None when they do not apply."""
        if cmd[1] not in ("explain", "affected") or not terms:
            return None
        scope = projects if projects is not None else allowed
        picked = (_pick_member(terms[0], scope) or _pick_classes(terms[0], scope)
                  or _pick_same_name(terms[0], scope))
        if picked:
            classes, others = picked
            kind = "classes" if all(r[1] in CLASS_TYPES for r in classes) else "symbols"
            parts = []
            for lab, typ, repo, file, nid in classes[:AMBIGUOUS_MAX]:
                if cmd[1] == "explain":   # graphify's explain finds nodes by label only, never by ID
                    sub = _explain_node((lab, typ, repo, file, nid), projects)
                else:
                    sub, _ = ask(projects, [cmd[0], cmd[1], nid])
                parts.append(sub if len(classes) == 1 else f"### {lab}  ({typ}, {repo} {file})\n{sub}")
            out = parts[0] if len(classes) == 1 else (
                f"'{terms[0]}' names {len(classes)} {kind}; the answer for each:\n\n" + "\n\n".join(parts))
            if len(classes) > AMBIGUOUS_MAX:
                out += f"\n\n(+{len(classes) - AMBIGUOUS_MAX} more {kind} with this name: pin one as repo:Name)"
            if others:
                shown = "; ".join(f"{r[0]} ({r[1]}, {r[2]} {r[3]})" for r in others[:5])
                more = f" and {len(others) - 5} more" if len(others) > 5 else ""
                out += (f"\n\n(Also named like this, not shown: {shown}{more}. Ask for one by its node ID "
                        "or as Class.method.)")
            return f"[projects: {label}]\n\n{out}"
        return None

    projects, label, auto = scope_projects(args, allowed)
    picked_out = answer_picked(projects, label)
    if picked_out is not None:
        return picked_out
    out, where = ask(projects)
    if auto and _no_match(out):
        # the session's projects had nothing: everything below works on the widened scope
        projects, label = allowed, f"all (nothing in {label[:-7]})"
        picked_out = answer_picked(projects, label)
        if picked_out is not None:
            return picked_out
        out, where = ask(projects)
    if cmd[1] == "explain":
        out = _full_connections(out, projects)
    if terms:
        out = with_suggestions(out, *terms, **where)
    if cmd[1] in ("explain", "affected") and "EXACT labels" in out:
        # A name defined twice (an interface and its implementation, a model method and a helper)
        # used to stop here and cost the agent a second call. Answer for each match instead (up to 3).
        def norm(x: str) -> str:
            return x.strip().strip(".").removesuffix("()").lower()
        want = norm(terms[0]) if terms else ""
        exact = [r for r in labels(GRAPH) if norm(r[0]) == want and r[1] != "domain" and r[4]
                 and (projects is None or r[2] in projects)]
        parts = []
        for lab, typ, repo, file, nid in exact[:AMBIGUOUS_MAX]:
            if cmd[1] == "explain":   # graphify's explain finds nodes by label only, never by ID
                sub = _explain_node((lab, typ, repo, file, nid), projects)
            else:
                sub, _ = ask(projects, [cmd[0], cmd[1], nid])
            parts.append(f"### {lab}  ({typ}, {repo} {file})\n{sub}")
        if parts:
            more = f"\n\n(+{len(exact) - AMBIGUOUS_MAX} more matches: name one exactly)" if len(exact) > AMBIGUOUS_MAX else ""
            out = (f"'{terms[0] if terms else ''}' names {len(exact)} symbols; the answer for each:\n\n"
                   + "\n\n".join(parts) + more)
    if cmd[1] == "query":
        out = _mcp_hint(out)
    return f"[projects: {label}]\n\n{out}"


_PIN = re.compile(r"^([\w-]+):(?!:)(.+)$")


def _pinned(cmd: list[str], args: dict, allowed: set[str] | None, terms: tuple):
    """`api:Customer` in graph_explain / graph_affected: the name `Customer` in the project `api`. The
    prefix pins only when it is a known project (`OrderService::create` stays a name); a project the
    caller may not see is refused like an unknown one, and a pin outside an explicit `project` is
    refused too. -> (cmd, args, terms) with the bare name and the scope narrowed to the project."""
    m = _PIN.match(terms[0].strip())
    if not m or m.group(1) not in PROJECTS:
        return cmd, args, terms
    repo, name = m.group(1), m.group(2).strip()
    if allowed is not None and repo not in allowed:
        raise ToolError(f"unknown or not allowed project: {repo}")
    want = (args.get("project") or "").strip()
    if want and want.lower() != "all" and repo not in {n.strip() for n in want.split(",")}:
        raise ToolError(f"'{terms[0]}' pins the project {repo}, which is not in project: {want}")
    return ([*cmd[:2], name, *cmd[3:]], {**args, "project": repo}, (name, *terms[1:]))


CLASS_TYPES = {"model", "controller", "class", "service", "interface", "trait", "enum"}


def _pick_classes(term: str, projects: set[str] | None):
    """A name typed exactly as a class (`Customer`, `ObjectController`) means the class, not the
    methods and templates that share it in lower case (`.customer()`). -> (classes, others), or None
    when no class has exactly this name (then graphify's own matching answers, as before)."""
    name = term.strip()
    if not name or ":" in name or "(" in name or "." in name:
        return None

    def norm(x: str) -> str:
        return x.strip().strip(".").removesuffix("()").lower()
    rows = [r for r in labels(GRAPH) if r[1] != "domain" and r[4]
            and (projects is None or r[2] in projects) and norm(r[0]) == name.lower()]
    classes = [r for r in rows if r[0].strip() == name and r[1] in CLASS_TYPES]
    if not classes or len(rows) < 2:
        return None
    others = [r for r in rows if r not in classes]
    return classes, others


# `Class::method`, `Class.method` or `Class.method()`; a namespace before the class is allowed.
_MEMBER = re.compile(r"^([A-Za-z_\\][\w\\]*)(?:::|\.)([A-Za-z_$][\w$]*)(?:\(\))?$")
_FILE_EXT = {"php", "vue", "ts", "tsx", "js", "jsx", "mjs", "md", "json", "blade"}


def _pick_member(term: str, projects: set[str] | None):
    """`OrderService::create` / `OrderService.create`: the methods named `create` of the classes named
    `OrderService`, found through the class's `method`/`contains` edges. -> (rows, []) or None (not
    that shape, a node already carries the whole name, or no such member: graphify answers)."""
    m = _MEMBER.match(term.strip())
    if not m or m.group(2).lower() in _FILE_EXT:
        return None
    cls, member = m.group(1).rsplit("\\", 1)[-1], m.group(2)
    index = _graph_index(GRAPH)
    rows = [r for r in index["rows"] if r[1] != "domain" and r[4] and (projects is None or r[2] in projects)]
    whole = term.strip().removesuffix("()")
    if any(r[0].strip().removesuffix("()") == whole for r in rows):
        return None

    def bare(label: str) -> str:
        return label.strip().lstrip(".").removesuffix("()")
    by_id = {r[4]: r for r in rows}
    found = []
    for r in rows:
        if r[1] in CLASS_TYPES and r[0].strip() == cls:
            kids = [by_id[k] for k in index["members"].get(r[4], []) if k in by_id]
            same = [k for k in kids if bare(k[0]) == member] or [k for k in kids if bare(k[0]).lower() == member.lower()]
            found += [k for k in same if k not in found]
    return (found, []) if found else None


def _pick_same_name(term: str, projects: set[str] | None):
    """A name that several nodes carry exactly as typed (two `.create()` methods, a function and a
    template), of any type. -> (rows, []) to answer each by its node ID, or None (one or no match:
    graphify's own matching answers)."""
    name = term.strip().strip(".").removesuffix("()")
    if not name or ":" in name or "(" in name:
        return None
    rows = [r for r in labels(GRAPH) if r[1] != "domain" and r[4]
            and (projects is None or r[2] in projects) and r[0].strip().strip(".").removesuffix("()") == name]
    return (rows, []) if len(rows) >= 2 else None


def _explain_node(row: tuple, projects: set[str] | None) -> str:
    """graph_explain for one node picked by ID: its header and every connection (bin/routes.py)."""
    lab, typ, repo, file, nid = row
    full = _full(projects)
    view = {"allowed": None if full else sorted(projects), "routes": False}
    argv = ["neighbors", nid, "--graph", _graph_arg()]
    worker = warm.graph()
    lst = worker.run(argv, view) if worker is not None else None
    if lst is None:
        lst = _graph_once(argv, view)
    lst = _cap_text((lst or "").strip()) or "All connections (0):"
    return f"Node: {lab}\n  ID:        {nid}\n  Source:    {file}\n  Type:      {typ}\n  Project:   {repo}\n\n{lst}"


def _full_connections(out: str, projects: set[str] | None) -> str:
    """graphify's `explain` lists 20 connections and "... and N more": replace that list with all of
    them (the answer is paged), from the same view of the graph."""
    m = re.search(r"(?m)^  ID:\s+(\S+)", out)
    if not m or not re.search(r"(?m)^\s+\.\.\. and \d+ more$", out):
        return out
    full = _full(projects)
    view = {"allowed": None if full else sorted(projects), "routes": False}
    argv = ["neighbors", m.group(1), "--graph", _graph_arg()]
    worker = warm.graph()
    lst = worker.run(argv, view) if worker is not None else None
    if lst is None:
        lst = _graph_once(argv, view)
    if not lst:
        return out
    head = re.split(r"(?m)^Connections \(\d+\):$", out)[0].rstrip()
    return head + "\n\n" + _cap_text(lst.strip())


def _cap_text(text: str) -> str:
    """At most MAX_OUT characters of a producer's text, cut on a line end, with a note."""
    if len(text) <= MAX_OUT:
        return text
    cut = text.rfind("\n", 0, MAX_OUT)
    return text[:cut if cut > 0 else MAX_OUT] + f"\n… (cut at {MAX_OUT} characters: narrow the call)"


def graph_routes(args: dict, allowed: set[str] | None) -> str:
    """Several weighted paths (bin/routes.py), on the caller's view without domain anchors. A project
    pinned in a name (`api:Customer`) must be one the caller may see."""
    for end in (args["from"], args["to"]):
        m = re.match(r"^([\w-]+):", end)
        if m and m.group(1) in PROJECTS and allowed is not None and m.group(1) not in allowed:
            raise ToolError(f"unknown or not allowed project: {m.group(1)}")
    scoped = {**args, "project": args.get("project") or "all"}
    projects, label, _ = scope_projects(scoped, allowed)
    full = _full(projects)
    view = {"allowed": None if full else sorted(projects), "routes": True}
    payload = json.dumps({"from": args["from"], "to": args["to"], "k": args.get("k") or 3})
    argv = ["routes", payload, "--graph", _graph_arg()]
    worker = warm.graph()
    out = worker.run(argv, view) if worker is not None else None
    if out is None:
        out = _graph_once(argv, view)
    if out is None:
        raise ToolError("graph_routes needs graphify's Python environment (networkx); it was not found")
    return f"[projects: {label}]\n\n{out.strip()}"


GREP_MAX, GREP_TIMEOUT = 500, 20


def code_roots(names) -> dict[str, list[tuple[str | None, str]]]:
    """Where the code of each project lives for code_grep and the unused scan: <data>/cache/sources.json
    (written by each build; a git project only while the add-on code-grep keeps its checkout), else the
    stage folders of an older build (<data>/repos/<project>). -> project -> [(folder name, folder)];
    folder name None = an old stage folder searched as it is."""
    import project_files  # noqa: PLC0415
    src = os.path.join(KI, "cache", "sources.json")
    if os.path.isfile(src):
        try:
            tree = project_files.Tree.open(src)
        except (OSError, ValueError):
            tree = None
        if tree is not None:
            return {n: [(b, f) for b, f in tree.roots(n) if os.path.isdir(f)] for n in names
                    if any(os.path.isdir(f) for _, f in tree.roots(n))}
    return {n: [(None, os.path.join(KI, "repos", n))] for n in names if os.path.isdir(os.path.join(KI, "repos", n))}


def local_paths_note(text: str) -> str:
    """For a server that runs on the machine of the code (ki-mcp): the real folder of each code folder of
    the projects an answer names. An answer says `renget-api:app/X.php` or `[projects: renget-api]` with
    `app/X.php`; an agent that guessed the folder from the project name failed its reads (A/B run
    2026-11-30). Empty when the answer names no project or the folders are unknown."""
    named = [n for n in sorted(PROJECTS) if re.search(r"(?<![\w-])" + re.escape(n) + r"(?![\w-])", text)]
    if not named:
        return ""
    try:
        roots = code_roots(named)
    except Exception:  # noqa: BLE001 — a note, never a reason to fail the answer
        return ""
    parts = [f"{n}: " + ", ".join(f"{b}/ = {f.rstrip('/')}/" for b, f in roots[n] if b)
             for n in named if any(b for b, _ in roots.get(n, []))]
    return ("\n\n[files on this machine: " + "; ".join(parts) + "]") if parts else ""


SOURCE_LINES_MAX = 30       # source lines added to one answer
SOURCE_LINE_CHARS = 160
_SITE = re.compile(r"(?:(?<![\w/.-])([A-Za-z0-9][\w.-]*)[ :])?((?:[\w@.-]+/)*[\w@.-]+\.\w+):L(\d+)\b")

# What a call read, reported by the tools themselves (provenance): one ledger per call, in a context
# variable, so calls side by side do not mix. A tool that is not in LEDGER_TOOLS does not report all it
# reads: its answer is `partial`, and the code sites of its text are added.
_LEDGER: contextvars.ContextVar[dict | None] = contextvars.ContextVar("ki_sources", default=None)
# `search` reports every source on its usual paths and says so itself when one of them cannot (_ledger_gap).
LEDGER_TOOLS = {"grep", "code_grep", "code_read", "file_info", "docs_get", "docs_grep", "version", "search"}
# The tools that answer from the index (the graph, the routes, the build's own lists): names, relations and
# places, no text of a file. Each one reports the places and projects of its own rows (_note_index).
INDEX_TOOLS = {"graph_explain", "graph_affected", "graph_path", "graph_routes", "repo_map", "contracts_search",
               "connections", "problems", "review_context"}


def new_ledger() -> dict:
    return {"rows": [], "tools": set(), "paged": False, "wrapped": False, "gap": False}


def _ledger_gap() -> None:
    """A tool says: this answer holds text of a source it could not report (raw text of another program)."""
    led = _LEDGER.get()
    if led is not None:
        led["gap"] = True


@contextlib.contextmanager
def sources_ledger():
    """Collect what the tools of one call read: `with sources_ledger() as led: text = call_tool(...)`."""
    led = new_ledger()
    token = _LEDGER.set(led)
    try:
        yield led
    finally:
        _LEDGER.reset(token)


def note_source(project: str | None, path: str, line: int | None = None, kind: str = "code",
                coll: str | None = None) -> None:
    """A tool says: this answer holds text from this file. Nothing when no ledger is open."""
    led = _LEDGER.get()
    if led is not None:
        row = {"project": project, "path": path, "line": line, "kind": kind}
        if coll:
            row["_coll"] = coll        # the doc collection: to find the file, never sent
        led["rows"].append(row)


def _note_doc(uri: str, line: int | None = None) -> None:
    """`qmd://<collection>/<path>` of a doc a tool printed."""
    m = re.match(r"^qmd://([^/\s]+)/(\S+)$", uri.strip())
    if m:
        name = m.group(1)[len(COLLECTION) + 1:] if m.group(1).startswith(COLLECTION + "-") else None
        note_source(name if name in PROJECTS else None, m.group(2), line, "doc", m.group(1))


def _note_hits(hits: list[dict]) -> list[dict]:
    for h in hits:
        try:
            line = int(h.get("line") or 0) or None
        except (TypeError, ValueError):
            line = None
        _note_doc(warm.hit_path(h), line)
    return hits


_PATH = r"(?:(?:\([\w@.-]+\)|[\w@.\[\]+~-]+)/)*[\w@.\[\]+~-]+\.\w+"      # also `app/[id]/(shop)/page.tsx`
_ROW_SITE = re.compile(r"(?:(?<![\w/.-])([A-Za-z0-9][\w.-]*)[ :])?(?<![\w/@.\[\]+~-])(" + _PATH + r"):L(\d+)\b")
_ROW_SOURCE = re.compile(r"^\s*Source:\s+(" + _PATH + r")(?: L(\d+))?\s*$")
# `(app/X.php)`, and `(method, shop-api app/X.php)` of the namesakes graph_explain does not show
_ROW_FILE = re.compile(r"(?:\(|(?<![\w/.-])([A-Za-z0-9][\w.-]*) )(" + _PATH + r")\)")
_ROW_TAIL = re.compile(r"\[(\w+)\] (" + _PATH + r")\s*$")          # `- README.md [documents] app/README.md`
_ROW_HEADING = re.compile(r"^## ([A-Za-z0-9][\w.-]*):")     # repo_map: the rows below are of this project
_ROW_OWNER = re.compile(r"^\s*- ([A-Za-z0-9][\w.-]*):")
_ROW_PROJECTS = (re.compile(r"^(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|ANY) \S.*\(([A-Za-z0-9][\w.-]*)\)\s*$"),
                 re.compile(r"^\[([A-Za-z0-9][\w.-]*)\] "),
                 re.compile(r"^([A-Za-z0-9][\w.-]*) -> ([A-Za-z0-9][\w.-]*) \|"))


def _note_index(out: str) -> str:
    """The places and projects in the rows of an index tool's answer. The rows are written by the tool from
    the index, so reading them here is the tool's own report; what a program prints around a call
    (`run_code`) never comes through here. A place without a project of its own gets the project of its
    row (`- web:fetchOrders()  (web/lib/x.ts:L17)`, `[web] unknown-route ...`), else of the heading above it
    (`## web: ...`), else the one project of the `[projects: ...]` line. A place whose file is not in
    a code folder of that project and is in one of exactly one other project is of the other project
    (`graph_affected` with `project` named also prints the callers in the frontend); without the files, the
    name of the first folder decides the same way. A `documents` row outside the code folders is a doc."""
    led = _LEDGER.get()
    if led is None:
        return out
    folders: dict[str, dict] = {}

    def place(project: str | None, path: str, line: int | None, documents: bool = False) -> None:
        if not folders:
            try:
                found = code_roots(sorted(PROJECTS))
            except Exception:  # noqa: BLE001 - unknown folders: the project of the row stays
                found = {}
            folders.update({n: {b: f for b, f in rows if b} for n, rows in found.items()})
            folders.setdefault("", {})                # read once, also when nothing is known
        top, _, rest = path.partition("/")

        def holds(name: str) -> bool:
            folder = folders.get(name, {}).get(top)
            return bool(folder and rest) and os.path.isfile(os.path.join(folder, rest))

        if not (project and holds(project)):
            owners = [n for n in folders if n and n != project and holds(n)]      # by the file itself
            if len(owners) != 1 and (not project or (folders.get(project) and top not in folders[project])):
                owners = [n for n, names in folders.items() if n and top in names]    # by the folder name
            if len(owners) == 1:
                project = owners[0]
                led.setdefault("projects", set()).add(project)
            elif len(owners) > 1 and all(holds(n) for n in owners):
                project = None                        # the file of several projects, not of this one: not known
            elif documents and project and folders.get(project) and top not in folders[project]:
                note_source(project, path, line, "doc", f"{COLLECTION}-{project}")    # a doc of the project
                return
        note_source(project, path, line)

    head = [n for found in _PROJECTS_HEAD.findall(out) for n in (x.strip() for x in found.split(",")) if n in PROJECTS]
    only = head[0] if len(set(head)) == 1 else None
    for row in out.split("\n"):
        ident = re.match(r"^\s*ID:\s+([A-Za-z0-9][\w.-]*)::", row)      # graph_explain: the node's own project
        if ident and ident.group(1) in PROJECTS:
            only = ident.group(1)
            led.setdefault("projects", set()).add(only)
        heading = _ROW_HEADING.match(row)
        if heading and heading.group(1) in PROJECTS:
            only = heading.group(1)
        owner = _ROW_OWNER.match(row) or _ROW_PROJECTS[1].match(row)
        base = owner.group(1) if owner and owner.group(1) in PROJECTS else only
        for rx in _ROW_PROJECTS:
            m = rx.match(row)
            for name in (m.groups() if m else ()):
                if name in PROJECTS:
                    led.setdefault("projects", set()).add(name)
        m = _ROW_SOURCE.match(row)
        if m:
            place(base, m.group(1), int(m.group(2)) if m.group(2) else None)
        lined = set()
        for m in _ROW_SITE.finditer(row):
            lined.add(m.group(2))
            place(m.group(1) if m.group(1) in PROJECTS else base, m.group(2), int(m.group(3)))
        for m in list(_ROW_FILE.finditer(row)) + list(_ROW_TAIL.finditer(row)):
            path = m.group(m.lastindex)
            if path not in lined and "/" in path:
                named = m.group(1) if m.re is _ROW_FILE and m.group(1) in PROJECTS else base
                place(named, path, None, m.re is _ROW_TAIL and m.group(1) == "documents")
    return out


def _note_grep(out: str) -> str:
    """The rows of code_grep, each written by the tool as `project:path:line:` at the start of a line: the
    text of a matched line comes after it and cannot start a row."""
    for row in out.split("\n"):
        m = _GREP_SITE.match(row)
        if m and m.group(1) in PROJECTS:
            note_source(m.group(1), m.group(2), int(m.group(3)))
    return out


PROVENANCE_KEY = "ki/provenance"     # the `_meta` key of a tool result (docs/tools.md, "Provenance")
PROVENANCE_SOURCES_MAX = 200
PROVENANCE_HEADS_TTL = 60.0           # seconds one read of the build's heads serves
PROVENANCE_WANTS = ("git", "blame", "file", "index")   # the argument `provenance`: one, several, or "all"
PROVENANCE_FILES_MAX = 50             # files one answer looks at (git, blame, file)
PROVENANCE_BLAME_LINES_MAX = 30       # lines one answer asks `git blame` about
PROVENANCE_SECONDS = 10.0             # all the lookups of one answer together
PROVENANCE_HASH_MAX = 8 * 1024 * 1024  # bytes: a larger file gets no sha256
PROVENANCE_GIT_TIMEOUT = 5            # seconds one `git log` may take
# `%G?` of git: the state of the signature of a commit
_GIT_SIGNATURE = {"G": "good", "U": "good-untrusted", "B": "bad", "X": "expired", "Y": "expired-key",
                  "R": "revoked-key", "E": "cannot-check", "N": "none"}
_PROVENANCE_CACHE: dict = {}
_DOC_ROW = re.compile(r"^qmd://([^/\s]+)/(\S+?):(\d+)(?:\s|$)")
# at the start of a line only: a `[projects: x]` inside quoted text carries `| ` (ki_core._inert)
_PROJECTS_HEAD = re.compile(r"(?m)^\[projects?: ([^\]\n]*)\]")
_GREP_SITE = re.compile(r"^([A-Za-z0-9][\w.-]*):((?:[\w@.-]+/)*[\w@.-]+\.\w+):(\d+):")
_FILE_SITE = re.compile(r"^([A-Za-z0-9][\w.-]*):((?:[\w@.-]+/)*[\w@.-]+\.\w+)$")   # a line of file_info
_URL_LOGIN = re.compile(r"^(\w[\w+.-]*://)[^/@]*@")


def _shown_remote(url: str) -> str:
    """A git remote as `ki/provenance` shows it: without the login (`https://user:token@`) and without the
    query string and fragment (`?private_token=...`, `#...`), where a token can sit too."""
    return re.split(r"[?#]", _URL_LOGIN.sub(r"\1", url), maxsplit=1)[0]


def _heads_text() -> str:
    """The commits the built index holds, written by the build itself when its graph is done (bin/ki
    keep_graph): `git <remote> <ref> <commit>` for a git project and `<checkout> <commit>` for a local one.
    Postgres: the row `build_heads` of state_kv; else <data>/logs/build-heads.txt. Not the heads of
    bin/ki-refresh: those say what the last tick saw on the remotes, also after a build that failed."""
    import pg_state  # noqa: PLC0415
    if pg_state.enabled():
        return pg_state.kv_get("build_heads") or ""
    with open(os.path.join(KI, "logs", "build-heads.txt"), encoding="utf-8") as f:
        return f.read()


def _heads() -> tuple[dict, dict]:
    """-> ({(remote, ref): commit}, {checkout folder: commit}), read at most once per PROVENANCE_HEADS_TTL.
    Heads that cannot be read are empty: the commit is then left out, the rest of the facts stay."""
    hit = _PROVENANCE_CACHE.get("heads")
    if hit and time.monotonic() - hit[0] < PROVENANCE_HEADS_TTL:
        return hit[1]
    remote, local = {}, {}
    try:
        text = _heads_text()
    except Exception:  # noqa: BLE001 — provenance is an extra, never a reason to fail the answer
        text = ""
    for row in text.splitlines():
        part = row.split(" ")
        if part[0] == "git" and len(part) == 4:
            remote[(part[1], part[2])] = part[3]
        elif len(part) == 2 and part[0].startswith("/"):
            local[part[0].rstrip("/")] = part[1]
    _PROVENANCE_CACHE["heads"] = (time.monotonic(), (remote, local))
    return remote, local


def _is_commit(sha) -> bool:
    return isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40,64}", sha) is not None


def _project_facts(block: dict) -> dict:
    """Channel, remote, branch and commit of one `[[project]]`, as far as the index knows them. A remote
    loses its login (`https://user:token@host/…`), query string and fragment; a local project names no
    folder of the server."""
    name = block["name"]
    remote, local = _heads()
    git = block.get("git")
    if isinstance(git, str) and git:
        branch = block.get("branch") if isinstance(block.get("branch"), str) else ""
        facts = {"project": name, "channel": "git", "remote": _shown_remote(git)}
        if branch:
            facts["branch"] = branch
        sha = remote.get((git, branch or "HEAD"))
    else:
        facts = {"project": name, "channel": "local"}
        found = set()
        for key in ("code", "docs", "routes", "calls"):
            value = block.get(key)
            for root in ([value] if isinstance(value, str) else value if isinstance(value, list) else []):
                if not isinstance(root, str):
                    continue
                tops = [t for t in local if root == t or root.startswith(t + "/")]
                if tops:
                    found.add(local[max(tops, key=len)])
        sha = found.pop() if len(found) == 1 else None
    if _is_commit(sha):
        facts["commit"] = sha
    return facts


# 2026-12-17: every git command the server runs in an indexed folder. The folder holds what people
# committed, and git reads its settings from the repository it finds there:
#   * safe.bareRepository=explicit: a committed folder shaped like a bare repository (HEAD, objects/, refs/,
#     config) is not taken as the repository of the files in it. Without this its `config` was read, and
#     `core.fsmonitor` (git status) or `gpg.program` (`%G?`) of that file named a program git then ran.
#   * core.fsmonitor=false, core.hooksPath=/dev/null: no program named by a repository's own config runs.
# The user's and the system's git config stay in use (no GIT_CONFIG_GLOBAL=/dev/null): `safe.directory`,
# `gpg.ssh.allowedSignersFile` and the GnuPG setup live there, and without them the signature states this
# module reports ("good", "cannot-check") would all read "cannot-check", and a checkout of another user
# would give no facts at all.
GIT_SAFE = ("-c", "safe.bareRepository=explicit", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")


def _git_argv(path: str, *argv: str) -> list[str]:
    """`git` for a read-only command in the folder of an indexed file, with GIT_SAFE."""
    return ["git", *GIT_SAFE, "-C", os.path.dirname(path), *argv]


def _git_last_commit(path: str) -> dict | None:
    """The last commit that changed one file, read from its checkout now: commit, date, the author the
    commit claims (anyone can write any name there) and the state of its signature, with the signer when
    git could check it. None when the file is in no git checkout or git does not answer in time."""
    try:
        p = subprocess.run(
            _git_argv(path, "log", "-1", "--format=%H%x1f%aI%x1f%an%x1f%ae%x1f%G?%x1f%GS%x1f%GF",
                      "--", os.path.basename(path)),
            capture_output=True, text=True, timeout=PROVENANCE_GIT_TIMEOUT, stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    part = p.stdout.rstrip("\n").split("\x1f")
    if p.returncode != 0 or len(part) != 7 or not _is_commit(part[0]):
        return None
    state = "E" if part[4] == "N" and part[0] in _signed_commits(path, [part[0]]) else part[4]
    # git writes a UTC author date as "...Z" in newer versions and "...+00:00" in older ones: one form
    date = part[1][:-1] + "+00:00" if part[1].endswith("Z") else part[1]
    facts = {"commit": part[0], "date": date, "author": part[2], "author_email": part[3],
             "signature": _GIT_SIGNATURE.get(state, "cannot-check")}
    if part[4] in ("G", "U") and part[5]:
        facts["signer"] = part[5]
    if part[4] in ("G", "U") and part[6]:
        facts["signer_fingerprint"] = part[6]      # the key, not its name: two keys may carry one signer string
    return facts


def _git_tree_state(path: str) -> str | None:
    """How the file on disk stands to its last commit: "modified" (differs from it, staged or not),
    "untracked" (git never saw it), "" (as committed). None when it is in no checkout or git does not answer."""
    out = _git_run(path, "status", "--porcelain=v1", "--ignored=no", "--", os.path.basename(path))
    if out is None:
        return None
    row = out.split("\n")[0] if out.strip() else ""
    return "" if not row else "untracked" if row.startswith("??") else "modified"


def _git_facts(path: str) -> dict | None:
    """`git` of a source: its last commit, plus `state` when the file on disk is not that commit's."""
    facts = _git_last_commit(path)
    state = _git_tree_state(path)
    if state:
        facts = {**(facts or {}), "state": state}
    return facts


def _file_facts(path: str) -> dict | None:
    """Size, time of the last change (UTC) and sha256 of one file as the server holds it now. The hash
    ties an approval to the exact content; a file over PROVENANCE_HASH_MAX gets none."""
    import hashlib  # noqa: PLC0415
    try:
        st = os.stat(path)
        facts = {"size": st.st_size, "modified": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime))}
        if st.st_size <= PROVENANCE_HASH_MAX:
            with open(path, "rb") as f:
                facts["sha256"] = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None
    return facts


def _last_build_lines() -> list[str]:
    """The newest lines of the build history: builds.log (every build), else refresh.log (the server's
    ki-refresh); in Postgres the same two kinds of rows of build_log."""
    import pg_state  # noqa: PLC0415
    if pg_state.enabled():
        return pg_state.tail("builds" if pg_state.has_lines("builds") else "refresh", 30)
    logs = os.path.join(KI, "logs")
    source = os.path.join(logs, "builds.log")
    if not os.path.exists(source):
        source = os.path.join(logs, "refresh.log")
    with open(source, encoding="utf-8", errors="replace") as f:
        return f.read().splitlines()[-30:]


def _index_facts() -> dict:
    """The KI version that answers and when the index was last built without a fault (the server's local
    time, as its log writes it). `built` is left out when the history cannot be read or holds no good build."""
    hit = _PROVENANCE_CACHE.get("index")
    if hit and time.monotonic() - hit[0] < PROVENANCE_HEADS_TTL:
        return hit[1]
    facts = {"ki": VERSION}
    try:
        lines = _last_build_lines()
    except Exception:  # noqa: BLE001 — an extra, never a reason to fail the answer
        lines = []
    for line in reversed(lines):
        m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) exit=0 ", line)
        if m:
            facts["built"] = m.group(1)
            break
    _PROVENANCE_CACHE["index"] = (time.monotonic(), facts)
    return facts


def provenance_wants(value) -> set[str]:
    """The argument `provenance` of a call -> the set of its values. One value, several with commas
    ("git,file"), or "all". Another value is a bad request."""
    if value in (None, ""):
        return set()
    if not isinstance(value, str):
        raise ToolError("'provenance' must be string")
    asked = {v.strip() for v in value.split(",") if v.strip()}
    if "all" in asked:
        asked = (asked - {"all"}) | set(PROVENANCE_WANTS)
    bad = sorted(asked - set(PROVENANCE_WANTS))
    if bad:
        raise ToolError(f"'provenance' must be one or more of {', '.join(PROVENANCE_WANTS)} (with commas), "
                        f"or all: not {', '.join(bad)}")
    return asked


def _git_run(path: str, *argv: str) -> str | None:
    """One read-only git command in the folder of a file; None when git fails or takes too long."""
    try:
        p = subprocess.run(_git_argv(path, *argv), capture_output=True, text=True,
                           timeout=PROVENANCE_GIT_TIMEOUT, stdin=subprocess.DEVNULL,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def _signed_commits(path: str, commits: list[str]) -> set[str]:
    """Those of the commits that carry a signature. git answers `N` (no signature) also for a signed commit
    it has no means to check (an SSH signature without a list of allowed signers): "none" would be false
    there, the state is "cannot-check". Read from the commit's own header, one git call."""
    if not commits:
        return set()
    out = _git_run(path, "rev-list", "--no-walk", "--header", *commits) or ""
    found = set()
    for record in out.split("\0"):
        head = record.lstrip("\n").split("\n\n", 1)[0]
        if re.search(r"^gpgsig(-sha256)? ", head, re.M):
            found.add(head.split("\n", 1)[0].strip())
    return found


def _git_blame(path: str, lines: list[int]) -> dict[int, dict]:
    """Who last changed each of these lines of one file: line -> commit, date, the author the commit claims
    and the state of its signature; `{"committed": False}` for a line that is in no commit yet. A line the
    file does not have is left out. One `git blame` and one `git log` for the file, however many lines."""
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415
    try:
        with open(path, "rb") as f:
            total = sum(1 for _ in f)
    except OSError:
        return {}
    lines = [n for n in lines if 0 < n <= total]
    if not lines:
        return {}
    # --no-textconv: `.gitattributes` is committed and may name a filter; its program must not run here
    out = _git_run(path, "blame", "--porcelain", "--no-textconv", *[x for n in lines for x in ("-L", f"{n},{n}")],
                   "--", os.path.basename(path))
    if out is None:
        return {}
    at: dict[int, str] = {}
    info: dict[str, dict] = {}
    cur = ""
    for row in out.split("\n"):
        if row.startswith("\t"):
            continue                                   # the line itself: never read, never kept
        m = re.match(r"^([0-9a-f]{40,64}) \d+ (\d+)", row)
        if m:
            cur = m.group(1)
            at[int(m.group(2))] = cur
            info.setdefault(cur, {})
        elif cur and row.startswith(("author ", "author-mail ", "author-time ", "author-tz ")):
            key, _, value = row.partition(" ")
            info[cur][key] = value
    real = [c for c in info if set(c) != {"0"}]
    signed: dict[str, tuple[str, str, str]] = {}
    if real:
        log = _git_run(path, "log", "--no-walk", "--format=%H%x1f%G?%x1f%GS%x1f%GF", *real) or ""
        for row in log.split("\n"):
            part = row.split("\x1f")
            if len(part) == 4:
                signed[part[0]] = (part[1], part[2], part[3])
        unchecked = _signed_commits(path, [c for c, (state, _, _) in signed.items() if state == "N"])
        signed = {c: ("E" if c in unchecked else state, who, key) for c, (state, who, key) in signed.items()}
    facts: dict[int, dict] = {}
    for n, commit in at.items():
        if set(commit) == {"0"}:
            facts[n] = {"committed": False}
            continue
        c = info[commit]
        one = {"commit": commit, "author": c.get("author", ""), "author_email": c.get("author-mail", "").strip("<>")}
        try:
            tz = c.get("author-tz", "+0000")
            zone = timezone((1 if tz[0] != "-" else -1) * timedelta(hours=int(tz[1:3]), minutes=int(tz[3:5])))
            one["date"] = datetime.fromtimestamp(int(c["author-time"]), zone).isoformat()
        except (KeyError, ValueError, IndexError):
            pass
        state, signer, key = signed.get(commit, ("E", "", ""))
        one["signature"] = _GIT_SIGNATURE.get(state, "cannot-check")
        if state in ("G", "U") and signer:
            one["signer"] = signer
        if state in ("G", "U") and key:
            one["signer_fingerprint"] = key
        facts[n] = one
    return facts


def _add_file_facts(sources: list[dict], wants: set[str]) -> bool:
    """`git`, `blame` and `file` of each source whose file the server holds: one lookup per file, at most
    PROVENANCE_FILES_MAX files, PROVENANCE_BLAME_LINES_MAX blamed lines and PROVENANCE_SECONDS an answer.
    A path is read only inside a code folder of its project, and never a file the tools hide (.env,
    generated caches) or one the build leaves out. -> whether a limit left some source without a lookup."""
    import project_files  # noqa: PLC0415
    try:
        roots = code_roots(sorted({s["project"] for s in sources if s["project"] and s["kind"] == "code"}))
    except Exception:  # noqa: BLE001 — an extra, never a reason to fail the answer
        return False
    deadline = time.monotonic() + PROVENANCE_SECONDS
    known: dict[str, dict] = {}
    blame: dict[str, list[dict]] = {}
    blamed, cut = 0, False
    for src in sources:
        head, _, rest = src["path"].partition("/")
        places = [(base, folder, os.path.join(folder, rest)) for base, folder in roots.get(src["project"] or "", [])
                  if base and base == head and rest]
        if src["kind"] == "doc":       # the file behind a doc hit, inside its docs root (_doc_file)
            try:
                doc = _doc_file(src.get("_coll") or "", src["path"])
            except Exception:  # noqa: BLE001
                doc = None
            places = [(None, os.path.dirname(doc), doc)] if doc else []
        for _base, folder, cand in places:
            path, top = os.path.realpath(cand), os.path.realpath(folder)
            if not path.startswith(top + os.sep) or not os.path.isfile(path):
                continue
            rel = os.path.relpath(path, top)
            # [""] first: excluded() never tests the first part (see _find_code_file, 2026-12-17)
            if _grep_hidden(src["path"]) or _grep_hidden(rel) or project_files.excluded([""] + rel.split("/")):
                break
            if path not in known:
                if len(known) >= PROVENANCE_FILES_MAX or time.monotonic() >= deadline:
                    cut = True
                    break
                known[path] = {"git": _git_facts(path) if "git" in wants else None,
                               "file": _file_facts(path) if "file" in wants else None}
            src.update({k: v for k, v in known[path].items() if v})
            if "blame" in wants and src["line"]:
                if blamed >= PROVENANCE_BLAME_LINES_MAX:
                    cut = True
                else:
                    blamed += 1
                    blame.setdefault(path, []).append(src)
            break
    for path, srcs in blame.items():
        if time.monotonic() >= deadline:
            cut = True
            break
        got = _git_blame(path, sorted({s["line"] for s in srcs}))
        for src in srcs:
            if src["line"] in got:
                src["blame"] = got[src["line"]]
    return cut


def _lean(facts: dict) -> dict:
    """What a user without source access gets of the facts of a file: no hash of the content (it confirms a
    guess of a small file) and no names (personal data). The commit, its date and its signature stay."""
    return {k: v for k, v in facts.items() if k in ("commit", "date", "signature", "committed", "size", "modified", "state")}


def provenance(text: str, allowed: set[str] | None = None, want: str | None = None,
               ledger: dict | None = None) -> dict | None:
    """Where an answer came from, as data for `_meta[PROVENANCE_KEY]` of the tool result: the projects
    (channel, remote, branch, the commit the last build saw) and the sources. Facts only: KI rates no trust.

    The sources are what the tools of the call reported into `ledger` (sources_ledger). `coverage` says how
    far to rely on the list: `complete` = every tool reported, the list is the ledger and nothing else;
    `partial` = some tool does not report, the code sites of the text are added; `code-sites` = no ledger
    (a later page of an answer), the code sites of the text only. A code site of the text can be quoted
    text that only looks like one, and a quoted doc is not among them.

    `allowed`: the caller's projects; the facts and sources of another project are left out. `want`: the
    argument `provenance` of the call (provenance_wants): "git" adds the last commit of each source file,
    "blame" the commit of the source line, "file" the file's size, time and sha256, all where the server
    holds the file; "index" the KI version and the time of the last build. A user without source access
    gets no hash and no names. None when the answer names nothing."""
    import code_guard  # noqa: PLC0415

    def seen_ok(project: str | None) -> bool:
        return _full(allowed) or (project is not None and project in allowed)

    if ledger is not None and ledger["paged"]:
        # 2026-12-17: a later page whose cursor holds no report (made before this version, or by a call
        # without a ledger). Nothing is read from the text: it may quote lines that look like sources.
        head = [n for found in _PROJECTS_HEAD.findall(text) for n in (x.strip() for x in found.split(","))
                if n in PROJECTS and seen_ok(n)]
        blocks = {b.get("name"): b for b in _project_blocks()}
        return {"version": 1, "coverage": "none",
                "projects": [_project_facts(blocks[n]) if n in blocks else {"project": n} for n in sorted(set(head))],
                "sources": [],
                "note": "a later page of an answer: its sources were not kept; ask again without the cursor"}
    reported = ledger is not None and bool(ledger["tools"] or ledger.get("wrapped"))
    complete = reported and ledger["tools"] <= (LEDGER_TOOLS | INDEX_TOOLS) and not ledger.get("gap")
    head = [n for found in _PROJECTS_HEAD.findall(text) for n in (x.strip() for x in found.split(","))
            if n in PROJECTS and seen_ok(n)]
    only = head[0] if len(set(head)) == 1 else None
    sources, seen, cut = [], set(), False

    def add(row: dict) -> None:
        nonlocal cut
        if row["project"] is not None and (row["project"] not in PROJECTS or not seen_ok(row["project"])):
            return                                    # a project the caller may not see
        if row["project"] is None and row["kind"] == "doc" and not _full(allowed):
            return                                    # a doc of no known project: only for a full caller
        key = (row["project"], row["path"], row["line"], row["kind"])
        if key in seen:
            return
        if len(sources) >= PROVENANCE_SOURCES_MAX:
            cut = True
            return
        seen.add(key)
        sources.append(dict(row))

    for row in (ledger["rows"] if reported else []):
        add(row)
    for row in ([] if complete else text.split("\n")):
        m = _GREP_SITE.match(row)
        if m and m.group(1) in PROJECTS:
            add({"project": m.group(1), "path": m.group(2), "line": int(m.group(3)), "kind": "code"})
            continue
        m = _FILE_SITE.match(row)
        if m and m.group(1) in PROJECTS:
            add({"project": m.group(1), "path": m.group(2), "line": None, "kind": "code"})
            continue
        m = _DOC_ROW.match(row)
        if m:                                     # the head line of a doc hit, as the docs search writes it
            name = m.group(1)[len(COLLECTION) + 1:] if m.group(1).startswith(COLLECTION + "-") else None
            add({"project": name if name in PROJECTS else None, "path": m.group(2), "line": int(m.group(3)),
                 "kind": "doc", "_coll": m.group(1)})
            continue
        for m in _SITE.finditer(row):
            add({"project": m.group(1) if m.group(1) in PROJECTS else only, "path": m.group(2),
                 "line": int(m.group(3)), "kind": "code"})
    told = {n for n in (ledger.get("projects", ()) if reported else ()) if n in PROJECTS and seen_ok(n)}
    named = sorted(set(head) | told | {s["project"] for s in sources if s["project"]})
    if not named and not sources:
        return None
    blocks = {b.get("name"): b for b in _project_blocks()}
    out = {"version": 1,
           "coverage": "complete" if complete else "partial" if reported else "code-sites",
           "projects": [_project_facts(blocks[n]) if n in blocks else {"project": n} for n in named],
           "sources": sources}
    if cut:
        out["sources_cut"] = True
    try:
        wants = provenance_wants(want)
    except ToolError:      # the call itself refuses a bad value (_call_tool); here it adds nothing
        wants = set()
    if wants & {"git", "blame", "file"} and sources and _add_file_facts(sources, wants):
        out["files_cut"] = True
    lean = not code_guard.source_allowed()
    for src in sources:
        coll = src.pop("_coll", None)
        if coll and not src["project"]:
            src["collection"] = coll      # a doc of no project: the doc collection says where it is
        if lean:
            for key in ("git", "blame", "file"):
                if key in src:
                    src[key] = _lean(src[key])
    if "index" in wants:
        out["index"] = _index_facts()
    return out


OUTCOME_KEY = "ki/outcome"           # the `_meta` key: how a call ended, when not with a plain answer
RECEIPT_KEY = "ki/receipt"           # the `_meta` key: a keyed receipt of the answer (KI_RECEIPT_KEY)
RECEIPT_KEY_MIN = 32                 # characters: a shorter KI_RECEIPT_KEY gives no receipt
_EMPTY_ANSWER = re.compile(r"^\((?:no |nothing |document not found)[^\n]*\)$")
_ERROR_ANSWER = re.compile(r"^\(error: [^\n]*\)$")


def outcome(text: str, fault: str | None = None) -> str:
    """How a call ended, as one word. `fault`: the server caught an exception ("bad-request" = the call was
    wrong, "error" = a tool failed inside the server). Else by the answer, and only when the whole answer is
    one line in brackets: "empty" = the tool ran and found nothing the caller may see (a thing that is not
    there and a thing the caller may not see end the same way: no existence leak), "timeout", "error".
    Everything else is "ok"."""
    if fault:
        return fault
    body = (text or "").strip()
    if body == "(timed out)":
        return "timeout"
    if _ERROR_ANSWER.match(body):
        return "error"
    if _EMPTY_ANSWER.match(body):
        return "empty"
    return "ok"


def _result_text(result: dict) -> str:
    return "\n".join(c.get("text", "") for c in result.get("content") or []
                     if isinstance(c, dict) and c.get("type") == "text")


def _canon(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _receipt_key(key: str | None = None) -> bytes | None:
    key = os.environ.get("KI_RECEIPT_KEY", "") if key is None else key
    return key.encode("utf-8") if len(key) >= RECEIPT_KEY_MIN else None


def _receipt_body(result: dict, tool: str, status: str, when: str, key: bytes) -> dict:
    body = {"version": 1, "tool": tool, "status": status, "time": when, "ki": VERSION,
            "text_sha256": hashlib.sha256(_result_text(result).encode("utf-8")).hexdigest()}
    facts = (result.get("_meta") or {}).get(PROVENANCE_KEY)
    if facts is not None:
        body["provenance_sha256"] = hashlib.sha256(_canon(facts)).hexdigest()
    body["key"] = hmac.new(key, b"ki-receipt-key-id", hashlib.sha256).hexdigest()[:12]
    return body


def finish_result(result: dict, tool: str, raw: str, fault: str | None = None) -> dict:
    """The last step of every tool result, on both servers. `raw`: the tool's own answer, before a server
    added notes to it. Adds `_meta[OUTCOME_KEY]` when the call did not end with a plain answer, and
    `_meta[RECEIPT_KEY]` when the server has a KI_RECEIPT_KEY: the hash of the text the caller gets, the
    hash of its provenance, the tool, the end, the time, and a MAC over them (receipt_check). A fault here
    never fails the answer."""
    try:
        status = outcome(raw, fault)
        meta = dict(result.get("_meta") or {})
        if status != "ok":
            meta[OUTCOME_KEY] = {"version": 1, "status": status}
        key = _receipt_key()
        if key:
            body = _receipt_body({**result, "_meta": meta}, str(tool), status,
                                 time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), key)
            meta[RECEIPT_KEY] = {**body, "mac": hmac.new(key, _canon(body), hashlib.sha256).hexdigest()}
        return {**result, "_meta": meta} if meta else result
    except Exception:  # noqa: BLE001
        return result


def receipt_check(result: dict, key: str | None = None) -> str:
    """Check a saved tool result against its receipt with the server's key: "ok", or what is wrong
    ("no receipt", "no key", "another key", "bad mac", "text changed", "provenance changed")."""
    rec = (result.get("_meta") or {}).get(RECEIPT_KEY) if isinstance(result, dict) else None
    if not isinstance(rec, dict) or not isinstance(rec.get("mac"), str):
        return "no receipt"
    secret = _receipt_key(key)
    if not secret:
        return "no key"
    if rec.get("key") != hmac.new(secret, b"ki-receipt-key-id", hashlib.sha256).hexdigest()[:12]:
        return "another key"
    body = {k: v for k, v in rec.items() if k != "mac"}
    if not hmac.compare_digest(rec["mac"], hmac.new(secret, _canon(body), hashlib.sha256).hexdigest()):
        return "bad mac"
    if rec.get("text_sha256") != hashlib.sha256(_result_text(result).encode("utf-8")).hexdigest():
        return "text changed"
    facts = (result.get("_meta") or {}).get(PROVENANCE_KEY)
    have = hashlib.sha256(_canon(facts)).hexdigest() if facts is not None else None
    if rec.get("provenance_sha256") != have:
        return "provenance changed"
    return "ok"


def provenance_want(name: str, args) -> str | None:
    """What a call asks to know about its sources: its argument `provenance`; `file_info` is about one file,
    so it always says everything. Read before the call: the call takes the argument out."""
    if name == "file_info":
        return "all"
    return args.get("provenance") if isinstance(args, dict) else None


def with_provenance(result: dict, text: str, allowed: set[str] | None = None, fn=None,
                    want: str | None = None, ledger: dict | None = None) -> dict:
    """A tool result with `_meta[PROVENANCE_KEY]` when the answer names a source. `want`: the argument
    `provenance` of the call; `ledger`: what its tools reported (sources_ledger). `fn(text, want, ledger)`
    replaces the default (a server that knows its caller). A fault here never fails the answer."""
    try:
        facts = fn(text, want, ledger) if fn else provenance(text, allowed, want, ledger)
    except Exception:  # noqa: BLE001
        return result
    if not facts:
        return result
    out = {**result, "_meta": {**(result.get("_meta") or {}), PROVENANCE_KEY: facts}}
    # The call asked: the same facts as text too. No client is documented to show `_meta` to the model, so
    # without this an agent that asks would see nothing. `file_info` says them in its own text.
    if want and not (ledger and ledger["tools"] == {"file_info"}):
        try:
            block = clean_answer(provenance_text(facts))   # commit authors are text of the repository too
            content = [dict(c) for c in result.get("content") or []]
            if block and content and content[-1].get("type") == "text":
                content[-1]["text"] += "\n\n" + block
                out["content"] = content
        except Exception:  # noqa: BLE001
            pass
    return out


PROVENANCE_TEXT_SOURCES = 30      # sources the text block lists; `_meta` holds them all


def provenance_text(facts: dict) -> str:
    """The provenance of an answer as a short text block, for the model that asked with `provenance`."""
    def commit(c: dict) -> str:
        if c.get("committed") is False:
            return "in no commit yet"
        if "commit" not in c:
            return f"working copy {c.get('state', '?')}"
        who = f" · author (claimed) {c['author']} <{c.get('author_email', '')}>" if c.get("author") else ""
        return (f"commit {str(c.get('commit', ''))[:12]} · {c.get('date', '?')}{who}"
                f" · signature {c.get('signature', '?')}" + (f" · signer {c['signer']}" if c.get("signer") else "")
                + (f" · working copy {c['state']}" if c.get("state") else ""))
    index = facts.get("index") or {}
    head = f"[provenance: coverage {facts['coverage']}"
    if index:
        head += f" · index KI {index.get('ki', '?')}" + (f", built {index['built']}" if index.get("built") else "")
    rows = [head + "]"]
    for p in facts.get("projects", []):
        if p.get("channel"):
            rows.append(f"project {p['project']}: {p['channel']}"
                        + (f" {p['remote']}" if p.get("remote") else "") + (f" {p['branch']}" if p.get("branch") else "")
                        + (f" @ {p['commit'][:12]}" if p.get("commit") else ""))
    shown, lines = [], {}
    for s in facts.get("sources", []):
        if not any(k in s for k in ("git", "blame", "file")):
            continue
        key = (s.get("project"), s["path"])
        if "blame" not in s and key in lines:      # the same file again: its lines go on one row
            lines[key].append(s.get("line"))
            continue
        if "blame" not in s:
            lines[key] = [s.get("line")]
        shown.append(s)
    for s in shown[:PROVENANCE_TEXT_SOURCES]:
        at = [str(n) for n in ([s.get("line")] if "blame" in s else lines[(s.get("project"), s["path"])]) if n]
        where = (f"{s['project']}:" if s.get("project") else "") + s["path"] + (":" + ",".join(at) if at else "")
        parts = []
        if "git" in s:
            parts.append(commit(s["git"]))
        if "blame" in s:
            parts.append("line: " + commit(s["blame"]))
        if "file" in s:
            f = s["file"]
            parts.append(f"file {f.get('size', '?')} bytes · modified {f.get('modified', '?')}"
                         + (f" · sha256 {f['sha256']}" if f.get("sha256") else ""))
        rows.append(f"{where} — " + " | ".join(parts))
    more = len(shown) - PROVENANCE_TEXT_SOURCES
    if more > 0:
        rows.append(f"(+{more} more sources: the full list is in `_meta`)")
    if facts.get("files_cut"):
        rows.append("(not every file was looked at: a limit of files, lines or time was reached)")
    return "\n".join(rows)


def with_source_lines(text: str) -> str:
    """For a server that runs on the machine of the code (ki-mcp): under each `path:Lnnn` of a graph answer,
    the source line itself, read from disk now (the index keeps no text). An agent opened the files after
    nearly every answer to see the call (A/B run 2026-11-30). A path that does not resolve stays as it was."""
    named = [n for n in sorted(PROJECTS) if re.search(r"(?<![\w-])" + re.escape(n) + r"(?![\w-])", text)]
    if not named:
        return text
    import project_files  # noqa: PLC0415
    try:
        roots = code_roots(named)
    except Exception:  # noqa: BLE001 — an extra, never a reason to fail the answer
        return text
    cache: dict[str, list[str] | None] = {}

    def source(project_hint: str | None, rel: str, line: int) -> str | None:
        head, _, rest = rel.partition("/")
        for proj in ([project_hint] if project_hint in roots else named):
            for base, folder in roots.get(proj, []):
                if base and base == head and rest:
                    # 2026-12-17: the path comes from the answer's text. It must stay in the code folder
                    # (`app/../../x.conf:L1`, a symlink) and be a file the other tools show.
                    path, top = os.path.realpath(os.path.join(folder, rest)), os.path.realpath(folder)
                    if not path.startswith(top + os.sep) or _grep_hidden(os.path.relpath(path, top)) \
                            or project_files.excluded([base] + os.path.relpath(path, top).split(os.sep)):
                        continue
                    if path not in cache:
                        try:
                            with open(path, encoding="utf-8", errors="replace") as fh:
                                cache[path] = fh.read().splitlines()
                        except OSError:
                            cache[path] = None
                    lines = cache[path]
                    if lines and 0 < line <= len(lines):
                        return lines[line - 1].strip()[:SOURCE_LINE_CHARS]
        return None

    out, added = [], 0
    for row in text.split("\n"):
        out.append(row)
        if added >= SOURCE_LINES_MAX:
            continue
        m = _SITE.search(row)
        if m:
            src = source(m.group(1), m.group(2), int(m.group(3)))
            if src:
                out.append("    | " + clean_answer(src))
                added += 1
    return "\n".join(out)


def _code_lines(project: str, path: str, allowed: set[str] | None) -> list[str] | None:
    """The lines of a file code_grep just matched, for the lines around a match (bin/grep_tool.py)."""
    if pg_backend.on() and addons.on("code-grep"):
        with pg_backend.conn() as db:
            row = db.execute("SELECT content FROM code_files WHERE project = %s AND path = %s", (project, path)).fetchone()
        return row[0].split("\n") if row else None
    found = _find_code_file(f"{project}:{path}", allowed)
    if not found:
        return None
    try:
        with open(found[2], encoding="utf-8", errors="replace", newline="\n") as f:
            return f.read(5_000_000).split("\n")
    except OSError:
        return None


def code_grep(args: dict, allowed: set[str] | None, count: bool = False) -> str:
    """Exact text search over the indexed code, read where it lives (bin/project_files.py keeps the same
    files as the build), for what the graph does not hold: config keys, SQL, error messages, strings,
    comments. ripgrep when installed, else grep -E with the pattern rewritten for it (docs_grep.ere).
    Only the projects the caller may see are searched."""
    pattern = str(args["pattern"])
    if not pattern or len(pattern) > 500:
        raise ToolError("code_grep: 'pattern' must be 1-500 characters")
    projects, label, _ = scope_projects({**args, "project": args.get("project") or "all"}, allowed)
    names = sorted(PROJECTS) if projects is None else sorted(projects)
    if pg_backend.on() and addons.on("code-grep"):
        return _code_grep_pg(args, pattern, names, label, count)
    roots = code_roots(names)   # the code on this machine (a local server, or a shared one that keeps it)
    if not roots:
        return f"[projects: {label}]\n\n(no indexed code for these projects)"
    limit = max(1, min(int(args.get("limit") or 50), GREP_MAX))
    glob = _grep_glob(args)
    rg = shutil.which("rg")
    if rg:
        # --sort path: the same lines in the same order on every call, so `page` is stable
        shape = ["-c"] if count else ["-n", "--max-columns", "300", "--max-count", "20"]
        cmd = [rg, "--no-config", "--sort", "path", "-H", "--no-heading", *shape,
               "-g", "!graphify-out/**", "-g", "!.env*", "-e", pattern]
        if glob:
            cmd += ["-g", glob]
        if args.get("ignore_case"):
            cmd.append("-i")
        cmd += ["-g", "!bootstrap/cache/**"]          # Laravel's generated route/config caches
    else:
        import docs_grep as dg  # noqa: PLC0415
        try:
            pattern, ignore_case = dg.ere(pattern, bool(args.get("ignore_case")))
        except dg.BadPattern as e:
            raise ToolError(f"code_grep: bad pattern: {e}") from None
        # grep reads hidden files (ripgrep does not): keep secrets and VCS data out
        cmd = ["grep", *(["-rEcHa"] if count else ["-rEnHa", "-m", "20"]), "--exclude-dir=graphify-out",
               "--exclude-dir=.git", "-e", pattern]
        if glob and "/" not in glob:  # grep's --include sees the file name only; a path glob is matched below
            cmd.append(f"--include={glob}")
        # after --include: with GNU grep the first of them decides what a file matching neither gets
        cmd.append("--exclude=.env*")
        if ignore_case:
            cmd.append("-i")
    path_glob = glob if glob and "/" in glob and not rg else ""
    import project_files  # noqa: PLC0415
    lines: list[str] = []
    for name, folders in sorted(roots.items()):
        timed_out = False
        # Folders in the order of their names, as one sorted tree would give them (and as the Postgres
        # backend sorts): with a limit, the config's order would cut other lines.
        for base, folder in sorted(folders, key=lambda bf: (bf[0] or "").encode("utf-8", "surrogateescape")):
            if base is None:   # an old stage folder
                timed_out = _grep_root([*cmd, "--", "."], folder, name, path_glob, lines, limit,
                                       plain_grep=not rg) or timed_out
            else:
                # Run in the folder above the code folder with the folder's name as the path: the answer
                # names files `<folder name>/...`, as the graph does. The filter's names are left out by
                # the tool (fast) and every line is checked against the filter (exact).
                if rg:
                    extra = ["--no-ignore-vcs", "--no-ignore-parent"] + [
                        x for n in sorted(project_files.EXCLUDE_NAMES) for x in ("-g", f"!{n}")]
                else:
                    extra = [f"--exclude-dir={n}" for n in sorted(project_files.EXCLUDE_NAMES)]
                timed_out = _grep_root([*cmd, *extra, "--", base], os.path.dirname(folder.rstrip("/")) or "/",
                                       name, path_glob, lines, limit, plain_grep=not rg,
                                       keep=lambda path: not project_files.excluded(path.split("/"))) or timed_out
            if len(lines) >= limit:
                break
        if timed_out:
            lines.append(f"{name}: (search timed out: narrow the pattern or add 'glob')")
        if len(lines) >= limit:
            break
    if not lines:
        return f"[projects: {label}]\n\n(no matches)"
    more = f"\n\n(stopped at {limit} lines: raise 'limit' or narrow the pattern)" if len(lines) >= limit else ""
    return f"[projects: {label}]\n\n" + "\n".join(_GREP_INDENT.sub(r"\1 ", x) for x in lines) + more


#: The indentation after `project:path:line:`. Cut: in C# or Java a matched line often starts with 12-20
#: spaces, which made the answer about twice as long as the code it shows.
_GREP_INDENT = re.compile(r"^([^:\n]+:[^:\n]+:\d+:)\s+")


def _grep_glob(args: dict) -> str:
    """`glob`, or `path` (a folder, as agents pass it to Grep) as the glob `<folder>/**`."""
    glob = str(args.get("glob") or "")
    path = str(args.get("path") or "").strip().strip("/")
    if path and not glob:
        glob = path if any(c in path for c in "*?[") else f"{path}/**"
    return glob


READ_MAX, READ_LINE_MAX = 400, 400


def _find_code_file(want: str, allowed: set[str] | None) -> tuple[str, str, str] | None:
    """A path as the tools print it (`project:path`, a path inside a code folder, or a full path on the
    server) -> (project, the path as answers write it, the file on disk). Only inside the code folders of
    the projects the caller may see; never a file code_grep hides or one the build leaves out."""
    import project_files  # noqa: PLC0415
    names = sorted(PROJECTS) if allowed is None else sorted(set(PROJECTS) & set(allowed))
    proj, rest = (want.split(":", 1) + [""])[:2] if not os.path.isabs(want) and ":" in want else (None, want)
    for name, folders in code_roots(names).items():
        if proj and name != proj:
            continue
        for base, folder in folders:
            real = os.path.realpath(folder)
            if os.path.isabs(rest):
                cands = [rest]
            else:
                cands = [os.path.join(folder, rest)]
                if base and (rest == base or rest.startswith(base + "/")):
                    cands.insert(0, os.path.join(os.path.dirname(folder.rstrip("/")), rest))
            for c in cands:
                path = os.path.realpath(c)
                rel = os.path.relpath(path, real)
                # 2026-12-17: the folder's own name goes first, as project_files.excluded expects (it never
                # tests the first part). Without it the first part of `rel` went untested, and code_read
                # answered `api:storage/logs/laravel.log` and `api:vendor/...`, which the build leaves out.
                if path.startswith(real + os.sep) and os.path.isfile(path) and not _grep_hidden(rel) \
                        and not project_files.excluded([base or ""] + rel.split("/")):
                    return name, (f"{base}/{rel}" if base else rel), path
    return None


FILE_INFO_FILES = 5        # files one route query of file_info describes
FILE_INFO_LIST = 20        # symbols and routes listed for one file


def _route_class(action: str) -> str:
    """`App\\Http\\Controllers\\OrderController@store` -> `OrderController`."""
    return action.split("@", 1)[0].split("::", 1)[0].rsplit("\\", 1)[-1].strip()


def _file_report(project: str, shown: str, path: str, allowed: set[str] | None, line: int | None = None) -> str:
    """Every fact about one file, as text: the same that `_meta` carries, plus what the index says the file
    defines and which routes its classes serve. No line of the file itself."""
    facts = _project_facts(next((b for b in _project_blocks() if b.get("name") == project), {"name": project}))
    out = [f"{project}:{shown}",
           "project: " + " · ".join([project, facts.get("channel", "?"), *(
               [facts["remote"]] if facts.get("remote") else []), *(
               [f"branch {facts['branch']}"] if facts.get("branch") else []), *(
               [f"commit {facts['commit']} (the last build)"] if facts.get("commit") else [])])]
    import code_guard  # noqa: PLC0415
    lean = not code_guard.source_allowed()    # no source access: no names, no hash of the content (_lean)
    note_source(project, shown, line)

    def commit_line(c: dict) -> str:
        who = "" if lean else f" · author (claimed) {c['author']} <{c['author_email']}>"
        signer = f" · signer {c['signer']}" if c.get("signer") and not lean else ""
        return f"{c['commit']} · {c.get('date', '?')}{who} · signature {c['signature']}{signer}"
    git = _git_last_commit(path)
    # A git project keeps a checkout with its history only with `keep_repo`; without one there is no commit,
    # no signature and no blame to report, and the answer says which setting gives them.
    no_git = ("(no git checkout of this file on the server; `keep_repo = true` in the project's block keeps one, "
              "with the commit and the signature of each file)" if facts.get("channel") == "git"
              else "(no git checkout of this file on the server)")
    out.append(f"git: {commit_line(git)}" if git else f"git: {no_git}")
    who = _git_blame(path, [line]).get(line) if line else None
    if who and who.get("commit"):
        out.append(f"line {line}: {commit_line(who)}")
    elif who:
        out.append(f"line {line}: (in no commit yet)")
    meta = _file_facts(path)
    if meta:
        out.append(f"file: {meta['size']} bytes · modified {meta['modified']}"
                   + (f" · sha256 {meta['sha256']}" if meta.get("sha256") and not lean else ""))
    index = _index_facts()
    out.append(f"index: KI {index['ki']}" + (f" · built {index['built']}" if index.get("built") else ""))
    try:
        rows = [r for r in labels(GRAPH) if r[2] == project and r[3] == shown and r[1] != "domain"]
    except Exception:  # noqa: BLE001 — the graph is not built: the facts of the file stay
        rows = []
    if rows:
        out.append("defines: " + ", ".join(f"{r[0].strip()} ({r[1]})" for r in rows[:FILE_INFO_LIST])
                   + (f", … {len(rows) - FILE_INFO_LIST} more" if len(rows) > FILE_INFO_LIST else ""))
    classes = {r[0].strip() for r in rows if r[1] in CLASS_TYPES}
    served = [r for r in _visible_routes(allowed)
              if r.get("project") == project and _route_class(r.get("action") or "") in classes]
    if served:
        out.append(f"routes served ({len(served)}):")
        for r in served[:FILE_INFO_LIST]:
            n = len(r.get("callers") or [])
            out.append(f"  {r['method']} {r['uri']} → {r['action']} · {n} caller{'' if n == 1 else 's'}"
                       + (f" · defined {r['defined']}" if r.get("defined") else ""))
        if len(served) > FILE_INFO_LIST:
            out.append(f"  … {len(served) - FILE_INFO_LIST} more")
    return "\n".join(out)


def file_info(args: dict, allowed: set[str] | None) -> str:
    """Everything the server knows about one file, asked by `path` (as the tools print it) or by `route`
    (words of the method, URI, name or action; the file of each matching route's controller)."""
    path, route = str(args.get("path") or "").strip(), str(args.get("route") or "").strip()
    if bool(path) == bool(route):
        raise ToolError("file_info: give 'path' or 'route', one of them")
    if path:
        m = re.match(r"^(.*\.\w+):(\d+)(?:-\d+)?$", path)
        found = _find_code_file(m.group(1) if m else path, allowed)
        if not found:
            return f"(no such file in the indexed code you may see: {path})"
        return _file_report(*found, allowed, int(m.group(2)) if m else None)
    words = route.lower().split()
    hits = [r for r in _visible_routes(allowed)
            if all(w in " ".join([r["method"], r["uri"], r.get("name") or "", r.get("action") or ""]).lower()
                   for w in words)]
    if not hits:
        return f"(no route you may see matches: {route})"
    try:
        rows = labels(GRAPH)
    except Exception:  # noqa: BLE001
        rows = []
    files, missing = [], []
    for r in hits:
        cls = _route_class(r.get("action") or "")
        cand = [x for x in rows if x[2] == r["project"] and x[1] in CLASS_TYPES and x[0].strip() == cls and x[3]]
        found = next(filter(None, (_find_code_file(f"{r['project']}:{x[3]}", allowed) for x in cand)), None)
        if found and found not in files:
            files.append(found)
        elif not found:
            missing.append(f"{r['method']} {r['uri']} → {r.get('action') or '?'} [{r['project']}]")
    out = [_file_report(*f, allowed) for f in files[:FILE_INFO_FILES]]
    if len(files) > FILE_INFO_FILES:
        out.append(f"({len(files) - FILE_INFO_FILES} more files match: narrow the route)")
    if missing:
        out.append("routes whose controller file the server does not hold:\n  " + "\n  ".join(missing[:FILE_INFO_LIST]))
    return "\n\n".join(out)


def code_read(args: dict, allowed: set[str] | None) -> str:
    """Lines of one file of the indexed code, read where it lives. Only the code folders of the projects
    the caller may see; never a file code_grep hides (.env, Laravel's generated caches) or one the build
    leaves out."""
    want = str(args["path"]).strip()
    m = re.match(r"^(\S+?):(\d+)(?:-\d+)?$", want)
    if m and not os.path.isabs(want):           # a path with its line, as the answers write it
        want, args = m.group(1), {**args, "line": args.get("line") or int(m.group(2))}
    m = re.match(r"^(.*\.\w+):(\d+)(?:-\d+)?$", want)
    if m and os.path.isabs(want):
        want, args = m.group(1), {**args, "line": args.get("line") or int(m.group(2))}
    project, shown, found = _find_code_file(want, allowed) or (None, None, None)
    if not found:
        return f"(no such file in the indexed code you may see: {want})"
    import code_guard  # noqa: PLC0415
    try:
        code_guard.check("code_read")
    except code_guard.Refused as e:
        raise ToolError(str(e)) from None
    start = max(1, int(args.get("line") or 1))
    note_source(project, shown, start)
    count = max(1, min(int(args.get("lines") or 80), READ_MAX))
    out, last = [], start - 1
    with open(found, encoding="utf-8", errors="replace") as f:
        for n, text in enumerate(f, 1):
            if n < start:
                continue
            if n >= start + count:
                out.append(f"... (more below: line {n})")
                break
            text = text.rstrip("\n")
            out.append(f"{n}| {text[:READ_LINE_MAX]}{'…' if len(text) > READ_LINE_MAX else ''}")
            last = n
    code_guard.charge({f"{project}:{shown}": max(0, last - start + 1)})
    # 2026-12-17: `project:path`, as every other tool names a file (and as code_read takes it back), not
    # the folder on the server. A local server adds where the folders are (ki-mcp: local_paths_note).
    return f"{project}:{shown}:{start}-{last}\n" + "\n".join(out)


_GREP_LINE = re.compile(r"^([\w.-]+:[^:\n]+):\d+:", re.M)


def _code_grep_guarded(args: dict, allowed: set[str] | None, count: bool = False) -> str:
    """code_grep under bin/code_guard.py: refused without source access or over the quota, and every
    line it prints counts for the caller. `count`: files with their number of matches; each file counts as
    one line, because a pattern and a yes or no also tell something about the code."""
    import code_guard  # noqa: PLC0415
    try:
        code_guard.check("code_grep")
    except code_guard.Refused as e:
        raise ToolError(str(e)) from None
    out = code_grep(args, allowed, count)
    files: dict[str, int] = {}
    if count:
        files = {ln.rpartition(":")[0]: 1 for ln in out.split("\n") if re.search(r":\d+$", ln)}
    for m in _GREP_LINE.finditer(out):
        files[m.group(1)] = files.get(m.group(1), 0) + 1
    code_guard.charge(files)
    return out


def _code_grep_pg(args: dict, pattern: str, names: list[str], label: str, count: bool = False) -> str:
    """code_grep in Postgres mode: the same answer from the table code_files (bin/pg_code.py)."""
    import pg_code
    with pg_backend.conn() as db:
        published = set(pg_code.projects(db))
    roots = [n for n in names if n in published]
    if not roots:
        return f"[projects: {label}]\n\n(no indexed code for these projects)"
    limit = max(1, min(int(args.get("limit") or 50), GREP_MAX))
    glob = _grep_glob(args)
    lines: list[str] = []
    for name in roots:
        try:
            with _Job(GRAPH_JOBS, "graph"), pg_backend.conn() as db:
                lines += (pg_code.count if count else pg_code.grep)(
                    db, name, pattern, glob, bool(args.get("ignore_case")), limit - len(lines))
        except pg_code.TimedOut:
            lines.append(f"{name}: (search timed out: narrow the pattern or add 'glob')")
        except pg_code.Unsupported as e:
            raise ToolError(f"code_grep: bad pattern: {e}") from None
        except pg_backend.pg.psycopg.errors.InvalidRegularExpression as e:
            raise ToolError(f"code_grep: bad pattern: {str(e).strip()[:200]}") from None
        if len(lines) >= limit:
            break
    if not lines:
        return f"[projects: {label}]\n\n(no matches)"
    more = f"\n\n(stopped at {limit} lines: raise 'limit' or narrow the pattern)" if len(lines) >= limit else ""
    return f"[projects: {label}]\n\n" + "\n".join(_GREP_INDENT.sub(r"\1 ", x) for x in lines) + more


def _grep_hidden(path: str) -> bool:
    """Files code_grep never shows, whichever tool searched: Laravel's generated caches
    (bootstrap/cache, at any depth) and .env files (secrets)."""
    return ("/" + path).find("/bootstrap/cache/") >= 0 or os.path.basename(path).startswith(".env")


def _is_binary(path: str) -> bool:
    """A NUL byte near the start, the sign ripgrep goes by."""
    try:
        with open(path, "rb") as f:
            return b"\0" in f.read(65536)
    except OSError:
        return False


def _grep_root(cmd: list[str], root: str, name: str, path_glob: str, lines: list[str], limit: int,
               keep=None, plain_grep: bool = False) -> bool:
    """Add the matches under `root` to `lines` until `limit`; reading stops there and the process is
    stopped. -> True when the search timed out. A bad pattern is a ToolError. `plain_grep`: `cmd` is grep, which
    reads letters by the locale and is told to read every file as text: by itself it also takes a file that is
    not UTF-8 for a binary one and skips it without a word. Binary files are left out here, as ripgrep does."""
    import docs_grep as dg  # noqa: PLC0415
    stopped = threading.Event()
    binary = functools.lru_cache(maxsize=None)(lambda path: _is_binary(os.path.join(root, path)))
    with _Job(GRAPH_JOBS, "graph"), tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as err:
        proc = subprocess.Popen(cmd, cwd=root, stdout=subprocess.PIPE, stderr=err, text=True,
                                errors="replace", env=dg.grep_env() if plain_grep else None)

        def stop() -> None:
            stopped.set()
            proc.kill()
        timer = threading.Timer(GREP_TIMEOUT, stop)
        timer.start()
        full = ended = False
        try:
            assert proc.stdout
            for ln in proc.stdout:
                path, _, rest = ln.rstrip("\n").partition(":")
                path = path.removeprefix("./")
                if _grep_hidden(path) or (keep is not None and not keep(path)):
                    continue
                if path_glob and not fnmatch.fnmatch(path, path_glob.removeprefix("./")):
                    continue
                if rest == "0":          # `grep -c` also names the files without a match
                    continue
                if plain_grep and binary(path):
                    continue
                lines.append(f"{name}:{path}:{rest[:300]}")
                if len(lines) >= limit:
                    full = True
                    break
            else:
                ended = True
        finally:
            timer.cancel()
            if ended and proc.poll() is None:
                # 2026-12-17: the output ended, the process is on its way out: let it. Killing it here
                # made its exit code -9, which read as "some files could not be read" (seen with grep,
                # on a machine without ripgrep: 2-4 of 13 tests of test_code_grep failed at random).
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                proc.kill()
            if proc.stdout:
                proc.stdout.close()
            code = proc.wait()
        if full:
            return False
        if stopped.is_set():
            return True
        if code not in (0, 1):
            # Exit 2 also means "a file could not be read", even when other files matched: keep
            # those matches. Only an error that is not about a file is a bad pattern.
            err.seek(0)
            text = err.read(20_000)
            other = [e for e in text.splitlines() if e.strip() and not _FILE_ERROR.search(e)]
            if other:
                raise ToolError(f"code_grep: bad pattern: {' '.join(e.strip() for e in other)[:200]}")
            lines.append(f"{name}: (some files could not be read; the other matches are shown)")
    return False


# grep / rg messages about one file, not about the pattern
_FILE_ERROR = re.compile(r"Permission denied|No such file or directory|Input/output error|Is a directory|"
                         r"Too many levels of symbolic links|Operation not permitted|binary file matches",
                         re.IGNORECASE)


def _visible_routes(allowed: set[str] | None) -> list[dict]:
    """Contract index rows of the projects the caller may see, callers from other projects dropped."""
    visible = set(PROJECTS) if allowed is None else set(allowed)
    try:
        rows = contracts.load_index(contracts.CONTRACTS)
    except contracts.NotBuilt:
        return []
    return [{**r, "callers": [c for c in r.get("callers", []) if c.get("repo") in visible]}
            for r in rows if r.get("project") in visible]


def _worker(argv: list[str], view: dict, what: str) -> str:
    worker = warm.graph()
    out = worker.run(argv, view) if worker is not None else None
    if out is None:
        out = _graph_once(argv, view)
    if out is None:
        raise ToolError(f"{what} needs graphify's Python environment; it was not found")
    return out.strip()


def repo_map(args: dict, allowed: set[str] | None) -> str:
    """The most depended-on parts of a project within a token budget (bin/repomap.py).

    `unused`: the candidates come from the mapped projects, but what depends on them is looked up in
    every project the caller may see (a class used only by another project is not unused). The worker
    finds the candidates; the file scan for their names runs here, so it does not hold the worker."""
    import repomap
    projects, label, _ = scope_projects(args, allowed)
    names = sorted(PROJECTS) if projects is None else sorted(projects)
    budget = max(300, min(int(args.get("budget") or 1500), 8000))
    if args.get("unused"):
        visible = sorted(PROJECTS) if allowed is None else sorted(allowed)
        view = {"allowed": None if _full(allowed) else visible, "routes": True}
        payload = json.dumps({"projects": names, "unused": True, "raw": True})
        raw = _worker(["map", payload, "--graph", _graph_arg()], view, "repo_map")
        try:
            found = {str(k): [str(x) for x in v] for k, v in json.loads(raw).items()}
        except (ValueError, AttributeError):
            return f"[projects: {label}]\n\n{raw}"
        roots = code_roots(visible)
        note = ""
        if roots:
            found, complete = _unused_scan(found, roots)
            if not complete:
                note = (f"\n\n(the file scan stopped after {UNUSED_SCAN_SECONDS} s: some of these may be "
                        "named in files it did not read)")
        return f"[projects: {label}]\n\n" + repomap.format_unused(found, scanned=bool(roots)) + note
    full = allowed is None and projects is None
    view = {"allowed": None if full else names, "routes": True}
    payload = json.dumps({"routes": _visible_routes(allowed), "projects": names, "budget": budget})
    return f"[projects: {label}]\n\n" + _worker(["map", payload, "--graph", _graph_arg()], view, "repo_map")


UNUSED_SCAN_SECONDS = int(os.environ.get("KI_UNUSED_SCAN_SECONDS", "20"))
_UNUSED_CACHE: "OrderedDict[str, tuple]" = OrderedDict()
_UNUSED_LOCK = threading.Lock()


def _unused_scan(found: dict[str, list[str]], roots: dict[str, str]) -> tuple[dict[str, list[str]], bool]:
    """repomap.scan_names in a graph job slot, within UNUSED_SCAN_SECONDS. A complete scan is kept
    per graph build (the indexed code changes with it), candidates and roots."""
    import repomap
    if pg_backend.on():
        mtime = f"pg build {pg_backend.graph_build()}"
    else:
        try:
            mtime = os.path.getmtime(GRAPH)
        except OSError:
            mtime = 0.0
    key = json.dumps([mtime, sorted(found.items()), sorted(roots.items())])
    with _UNUSED_LOCK:
        hit = _UNUSED_CACHE.get(key)
        if hit is not None:
            _UNUSED_CACHE.move_to_end(key)
            return hit
    with _Job(GRAPH_JOBS, "graph"):
        out = repomap.scan_names(found, roots, time.monotonic() + UNUSED_SCAN_SECONDS)
    if out[1]:
        with _UNUSED_LOCK:
            _UNUSED_CACHE[key] = out
            while len(_UNUSED_CACHE) > 16:
                _UNUSED_CACHE.popitem(last=False)
    return out


def review_context(args: dict, allowed: set[str] | None) -> str:
    """What a change touches (bin/review.py): changed symbols, what depends on them, the HTTP routes
    and their frontend callers, the docs and notes next to them. On the caller's view."""
    import review
    try:
        if args.get("diff"):
            changes = review.parse_diff(str(args["diff"]))
        elif args.get("files"):
            changes = review.parse_files(list(args["files"]))
        else:
            raise ValueError("pass 'diff' (git diff output) or 'files'")
    except ValueError as e:
        raise ToolError(f"review_context: {e}") from None
    if not changes:
        return "(no changed files in the diff)"
    project = args.get("project") or ""
    if project and (project not in PROJECTS or (allowed is not None and project not in allowed)):
        raise ToolError(f"unknown or not allowed project: {project}")
    visible = set(PROJECTS) if allowed is None else set(allowed)
    view = {"allowed": None if _full(allowed) else sorted(visible), "routes": True}
    payload = json.dumps({"changes": {p: sorted(v) for p, v in changes.items()},
                          "routes": _visible_routes(allowed), "project": project})
    return _worker(["review", payload, "--graph", _graph_arg()], view, "review_context")


AMBIGUOUS_MAX = 3   # a name matching several symbols is answered for this many of them
CODE_BUDGET, CODE_BUDGET_MAX = 1800, 8000
PG_CODE_BUDGET = 1500   # Postgres mode, tokens (~6000 characters): symbols, two function bodies, connections
# graphify's own advice names CLI options and tools this server does not have.
_CLI_HINT = re.compile(r"Narrow with context_filter=\[[^\]]*\] or use get_node for a specific symbol")


def _budget(args: dict) -> int:
    try:
        return max(300, min(int(args.get("budget") or CODE_BUDGET), CODE_BUDGET_MAX))
    except (TypeError, ValueError):
        return CODE_BUDGET


def _mcp_hint(out: str) -> str:
    return _CLI_HINT.sub(f"Raise `budget` (max {CODE_BUDGET_MAX}), narrow `project`, or ask graph_explain "
                         "about one symbol", out)


def _widened(args: dict) -> int:
    """The budget every page of a code search runs with: CURSOR_WIDEN times the caller's budget, so a
    longer answer is kept behind the cursor. It goes to graphify as `_wide`, past _budget()'s cap."""
    return _budget(args) * CURSOR_WIDEN


def _plugin_instructions() -> str:
    """The phrases the active plugins add to the instructions (bin/plugins.py INSTRUCTIONS)."""
    try:
        import plugins
        return _without_off("".join(str(m.INSTRUCTIONS) for m in plugins.hooks("INSTRUCTIONS")))
    except Exception:  # noqa: BLE001 — a broken plugin never takes the core down
        return ""


def _plugin_question(part: str, args: dict, allowed: set[str] | None) -> tuple[dict, str]:
    """The `question` hooks of the active plugins: new args for a core answer, and a note in front of it."""
    import plugins
    note = ""
    for mod in plugins.hooks("question"):
        args, extra = mod.question(part, args, allowed, sys.modules[__name__])
        note += extra or ""
    return args, note


def _plugin_answer(part: str, args: dict, allowed: set[str] | None, out: str) -> str:
    """The `answer` hooks of the active plugins, in turn, on the text of a core answer."""
    import plugins
    core = out
    for mod in plugins.hooks("answer"):
        out = mod.answer(part, args, allowed, out, sys.modules[__name__])
    if out != core:
        _ledger_gap()      # what a plugin added is not reported: the list of sources is not complete
    return out


def _without_off(text: str) -> str:
    """The phrases of an instructions text (`what -> tool (...); `) without those of the tools that are switched off."""
    return "".join(p for p in re.split(r"(?<=; )", text)
                   if not any(switched_off(n) for n in re.findall(r"-> (\w+)", p)))


def _docs_grep_on() -> bool:
    import docs_grep as _dg  # noqa: PLC0415
    return _dg.enabled()


def instructions(projects: list[str] | None = None) -> str:
    """The `instructions` an MCP client shows the model in every session: which tool for which
    question, and how far to trust an answer. Short on purpose — it is paid for on every turn.
    The text follows what the projects hold (bin/surface.py): code, documents or both."""
    import surface  # noqa: PLC0415
    if surface.by_content():
        return surface.instructions(projects, _code_instructions)
    seen = f"Projects you can see: {', '.join(projects)}. " if projects else ""
    return _code_instructions("Code knowledge base over several repos (a Laravel API and its frontends). ", seen)


def _exact_text_hint() -> str:
    """The words for exact text: `grep`, or the older pair of tools when it is off."""
    callers = "" if switched_off("graph_affected") else " (not for callers: graph_affected)"
    if tool_on("grep"):
        what = ("an exact string, field name, config key, SQL or error text, or every file or document that mentions X"
                if tool_on("code_grep") else "every document that mentions X, as a complete list")
        return f"{what} -> grep{callers}; "
    return ((f"an exact string, field name, config key, SQL or error text -> code_grep{callers}; "
             if addons.on("code-grep") else "")
            + ("every document that mentions X, as a complete list -> docs_grep; " if _docs_grep_on() else ""))


def _code_instructions(lead: str, seen: str) -> str:
    """The text for code: `lead` says what the server holds, `seen` which projects the caller sees."""
    ways = [text for name, text in (("graph_routes", "graph_routes (several ways, with the routes they cross)"),
                                    ("graph_path", "graph_path (one shortest)")) if not switched_off(name)]
    hints = _without_off(
        "an endpoint and who calls it -> contracts_search (fast, the best first step); "
        "one symbol and its neighbours -> graph_explain; what breaks if X changes -> graph_affected; "
        + ("several independent lookups -> batch; " if addons.on("tool-multicall") else "")
        + ("a lookup that needs the answer of another, or a filter over a long answer -> run_code "
           "(a small program calling ki(tool, args)); " if addons.on("code-mode") else "")
        + (f"how A reaches B -> {' or '.join(ways)}; " if ways else "")
        + _plugin_instructions() +
        "a diff or a pull request to review -> review_context (pass the git diff); "
        + _exact_text_hint())
    # `search` ends the list; with it off the last phrase ends it
    if not switched_off("search"):
        hints += "a free question -> search (domain docs, code or both). "
    elif hints:
        hints = hints.removesuffix("; ") + ". "
    return (
        lead + seen
        + ("" if switched_off("repo_map") else "First look at an unknown project -> repo_map. ")
        + (f"Which tool: {hints}" if hints else "") +
        "Trust tag after each edge: scip checked by a compiler index, ext from the syntax, inf matched by "
        "name and can be wrong, der derived by KI. in_domain only groups a symbol with its "
        "domain, it is not a dependency. The index is rebuilt after each deploy and can lag the "
        "code: check a claim against the file before you rely on it.")


# --- tool schemas -------------------------------------------------------------------------------
BATCH_MAX = int(os.environ.get("KI_BATCH_MAX", "10"))
RUN_CALLS = int(os.environ.get("KI_RUN_CALLS", "30"))
RUN_SECONDS = int(os.environ.get("KI_RUN_SECONDS", "20"))
RUN_SLACK = 15   # seconds past RUN_SECONDS before a silent sandbox is stopped (see _run_sandbox)
# run_code's sandbox: installed by `ki addon install sandbox` into the data folder (a tool install keeps
# its package read-only); a checkout may also have it in place (`npm ci` in sandbox/).
_SANDBOX_PKG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sandbox")
_SANDBOX_DATA = os.path.join(str(paths.data_home()), "sandbox")
SANDBOX = _SANDBOX_DATA if os.path.isdir(os.path.join(_SANDBOX_DATA, "node_modules")) else _SANDBOX_PKG
# Set: run_code connects to a sandbox service on this Unix socket (sandbox/socket-server.mjs, e.g. a
# second container without network, docs/docker.md) instead of starting Node here. Same protocol.
SANDBOX_SOCKET = os.environ.get("KI_SANDBOX_SOCKET", "")
# What one program may give back: its printed output and its return value each up to this many
# characters (the runner cuts them too), and one protocol line from the sandbox up to RUN_MAX_LINE.
RUN_MAX_VALUE = int(os.environ.get("KI_RUN_MAX_OUTPUT", "60000"))
RUN_MAX_LINE = 4 * RUN_MAX_VALUE + 1_000_000
NOT_IN_BATCH = {"batch", "run_code"}
RUN_JOBS = threading.BoundedSemaphore(int(os.environ.get("KI_MAX_RUN_JOBS", "2")))
# 2026-12-17: megabytes of writable memory of the sandbox's Node process (RLIMIT_DATA); 0 = no limit. QuickJS
# has its own 64 MB limit inside; this one holds if that wall breaks. Not an address-space limit
# (RLIMIT_AS): V8 and WebAssembly reserve many gigabytes of addresses they never use, and Node then fails to
# start at some values and not at others (measured on Node 26: 4 GB works, 16 GB does not).
RUN_DATA_MB = int(os.environ.get("KI_RUN_DATA_MB", "2048"))
_NODE_NET: dict[str, bool] = {}
_WARNED: set[str] = set()


def node_walls_network(node: str = "node") -> bool:
    """Does this Node's permission model (`--permission`) close the network? It does when the flag
    `--allow-net` exists: the network is then denied unless that flag is given, and run_code never gives it.
    An older Node has no such flag and its permission model leaves the network open. Read from
    `node --help`, once per process; a Node that cannot be asked counts as open."""
    if node not in _NODE_NET:
        try:
            text = subprocess.run([node, "--help"], capture_output=True, text=True, timeout=10,
                                  stdin=subprocess.DEVNULL).stdout
        except (OSError, subprocess.SubprocessError):
            text = ""
        _NODE_NET[node] = "--allow-net" in text
    return _NODE_NET[node]


def _warn_once(message: str) -> None:
    if message not in _WARNED:
        _WARNED.add(message)
        sys.stderr.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
        sys.stderr.flush()

# One list, published by both adapters.
TOOLS = [
    {"name": "search",
     "description": "A free question in plain words. Docs: the best documents with their file and "
                    "matching lines (written docs, PDFs, and a code map per domain). Code: the best "
                    "matching classes and functions with file:line, the source of the best functions, "
                    "and their callers and callees. Each docs hit names its path:line and Section: read "
                    "that part with docs_get, not the whole document.",
     "inputSchema": {"type": "object", "properties": {
         "q": {"type": "string", "description": "the question or terms"},
         "domain": {"type": "string", "enum": ["docs", "code", "both"],
                    "description": "what to search (default: both)"},
         "project": {"type": "string",
                     "description": "project name(s), comma-separated, or 'all' (default: the session's, "
                                    "widening to all when nothing is found)"},
         "scope": {"type": "string", "description": "one doc collection instead of project"},
         "mode": {"type": "string", "enum": ["auto", "lex", "vec", "hybrid"], "description": "docs: retrieval mode"},
         "limit": {"type": "integer", "description": "docs: how many (1-50)"},
         "min_score": {"type": "number", "description": "docs: drop hits below this score"},
         "expand_aliases": {"type": "boolean", "description": "expand old names (default true)"},
         "explain": {"type": "boolean", "description": "add score traces"},
         "detail": {"type": "boolean", "description": "docs: true = path, title, score and context of each hit; "
                                                     "false = one line per hit"},
         "refuse": {"type": "boolean",
                    "description": "docs: say 'not found' when the best hit holds too few of the words (default true)"},
         "budget": {"type": "integer", "description": "code: answer size in tokens (default 1500, "
                                                     "max 8000); raise it when the result says it was truncated"},
         "functions": {"type": "integer", "description": "code: show the source of this many best matching "
                                                        "functions/methods (default 2, max 5, 0 = none)"}},
         "required": ["q"]}},
    {"name": "graph_path",
     "description": "The one best path between two symbols/files in the code graph: calls and HTTP "
                    "requests (frontend -> controller) are cheap, busy hub classes dear, so it reads "
                    "like a real chain. For several alternatives use graph_routes.",
     "inputSchema": {"type": "object", "properties": {"from": {"type": "string"}, "project": {"type": "string", "description": "limit to these project(s): a name, several comma-separated, or 'all'. Default: all the caller may see"},
                                                     "to": {"type": "string"}},
                     "required": ["from", "to"]}},
    {"name": "graph_routes",
     "description": "Several ways from one place in the code to another, cheapest first, with the HTTP "
                    "routes each way crosses (frontend -> route -> controller, backend -> another "
                    "service). Calls and requests are cheap, imports dearer, busy hub classes dearest, "
                    "so a path reads like a real chain, not a shortcut through a framework class. Pin a "
                    "project as 'api:Customer', 'billing-api:TicketController'.",
     "inputSchema": {"type": "object", "properties": {
         "from": {"type": "string"}, "to": {"type": "string"},
         "k": {"type": "integer", "description": "how many different ways (default 3, max 6)"},
         "project": {"type": "string", "description": "limit to these project(s): a name, several comma-separated, or 'all'. Default: all the caller may see"}},
                     "required": ["from", "to"]}},
    {"name": "repo_map",
     "description": "A short map of a project for a first look: its domains, then the classes most of the "
                    "code depends on, with their busiest methods and the routes they serve, cut to a token "
                    "budget. Read it before exploring a repository you do not know.",
     "inputSchema": {"type": "object", "properties": {
         "project": {"type": "string", "description": "the project(s) to map: a name, several comma-separated, "
                                                     "or 'all'. Default: the session's project(s)"},
         "budget": {"type": "integer", "description": "answer size in tokens (default 1500, max 8000)"},
         "unused": {"type": "boolean", "description": "instead: classes and frontend modules nothing depends "
                                                     "on (dead code candidates, check before deleting)"}}}},
    grep_tool.TOOL,
    {"name": "code_grep",
     "description": "The code half of `grep`, under its older name. Exact text search over the indexed code with a regular expression: config keys, SQL, "
                    "error messages, string literals, comments, anything the graph does not hold. "
                    "Answers project:path:line: text. Not for who calls a method or what breaks: graph_affected "
                    "answers that with the call sites, also through typed variables and across repos.",
     "inputSchema": {"type": "object", "properties": {
         "pattern": {"type": "string", "description": "regular expression (ripgrep/ERE syntax)"},
         "glob": {"type": "string", "description": "only files matching this, e.g. '*.php' or 'config/**'"},
         "path": {"type": "string", "description": "only this folder, e.g. 'src/Controllers' (same as glob 'src/Controllers/**')"},
         "ignore_case": {"type": "boolean"},
         "limit": {"type": "integer", "description": f"lines to return (default 50, max {GREP_MAX})"},
         "project": {"type": "string", "description": "limit to these project(s): a name, several "
                                                     "comma-separated, or 'all'. Default: all the caller may see"}},
                     "required": ["pattern"]}},
    {"name": "code_read",
     "description": "Read lines of a code file, for when the answer needs the code itself: a path as the "
                    "other tools give it (a full path on this machine, or project:path), from `line`.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string"},
         "line": {"type": "integer", "description": "first line (default 1)"},
         "lines": {"type": "integer", "description": f"how many lines (default 80, max {READ_MAX})"}},
                     "required": ["path"]}},
    {"name": "file_info",
     "description": "Everything known about one file, without its text: project, branch, the last commit "
                    "(date, claimed author, signature), size and sha256 now, when the index was built, what the "
                    "file defines and which HTTP routes it serves. Ask by `path` (as the other tools give it) or "
                    "by `route` (words of the method, URI, name or action: the file of its controller).",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "project:path, a path inside a code folder, or a full path"},
         "route": {"type": "string", "description": "e.g. 'POST v2/users' or a route name"}}}},
    {"name": "review_context",
     "description": "Review a change: pass a unified diff (git diff base...head) or a list of files. "
                    "Answers which classes and methods changed, what depends on them in this and other "
                    "projects, which HTTP routes go through them and which frontend files call those "
                    "routes, which docs describe them and which NOTE/WHY comments sit next to them. "
                    "Use it before reviewing or merging a pull request.",
     "inputSchema": {"type": "object", "properties": {
         "diff": {"type": "string", "description": "unified diff text, up to 1 MB (the shared server "
                                                        "takes request bodies up to 1 MB in all)"},
         "files": {"type": "array", "items": {"type": "string"},
                   "description": "instead of a diff: paths, optionally with lines, e.g. 'app/X.php:10-20,31'; "
                                  "at most 1000 items and 200000 lines in all"},
         "project": {"type": "string", "description": "the project the paths belong to, when a path could "
                                                     "match several"}}}},
    {"name": "batch",
     "description": "Several tool calls in one request, answered together in order: each call is "
                    "{tool, args}, as if called on its own, with the same access. Use it when the next "
                    "calls do not depend on each other's answers (look up three symbols, a route and its "
                    f"docs at once). At most {BATCH_MAX} calls; `batch` cannot hold `batch`.",
     "inputSchema": {"type": "object", "properties": {
         "calls": {"type": "array", "description": f"1-{BATCH_MAX} calls: [{{\"tool\": \"graph_explain\", "
                                                   "\"args\": {\"symbol\": \"Customer\"}}}, …]",
                   "items": {"type": "object", "properties": {
                       "tool": {"type": "string"}, "args": {"type": "object"}},
                       "required": ["tool"]}}},
                     "required": ["calls"]}},
    {"name": "run_code",
     "description": "Run a short TypeScript (or JavaScript) program that calls the other tools and returns "
                    "only what you need, in one request: loops, filters, joins of several answers. The "
                    "program is a function body with these globals: `declare function ki(tool: "
                    "'search'|'graph_routes'|'graph_path'|'graph_explain'|'graph_affected'|'docs_get'|'grep'|"
                    "'contracts_search'|'connections'|'problems'|'review_context'|'repo_map'|'version', args?: Record<string, unknown>): "
                    "string` (the tool's text answer, same arguments as the tool; throws on an error) and "
                    "`declare function print(...values: unknown[]): void`; `return` gives the result. Types "
                    "are stripped (no enums or namespaces). The program runs in a sandbox (QuickJS in "
                    "WebAssembly): no network, no files, "
                    f"no timers; at most {RUN_CALLS} ki() calls and {RUN_SECONDS} s, the time of the ki() calls included "
                    "(a call that runs finishes first). The tools answer with "
                    "your own access. Example: `const r = ki('contracts_search', {query: 'drivers'}); "
                    "return r.split('\\n').filter(l => l.startsWith('GET')).join('\\n')`",
     "inputSchema": {"type": "object", "properties": {
         "code": {"type": "string", "description": "the body of a function: use `return` for the result"}},
                     "required": ["code"]}},
    {"name": "graph_explain",
     "description": "Explain a symbol: its node, neighbours and relation types (calls, eloquent, fk, "
                    "sql, http_request, …).",
     "inputSchema": {"type": "object", "properties": {"symbol": {"type": "string"},
                                                     "project": {"type": "string", "description": "limit to these project(s): a name, several comma-separated, or 'all'. Default: the session's project(s), widening to all when nothing is found"}},
                     "required": ["symbol"]}},
    {"name": "graph_affected",
     "description": "Reverse impact analysis — what depends on / would be affected by a change to "
                    "the given symbol.",
     "inputSchema": {"type": "object", "properties": {"symbol": {"type": "string"},
                                                     "project": {"type": "string", "description": "limit to these project(s): a name, several comma-separated, or 'all'. Default: the session's project(s), widening to all when nothing is found"}},
                     "required": ["symbol"]}},
    {"name": "docs_get",
     "description": "Read a document, or the part of it a search hit points to: pass the hit's path:line "
                    "(or line and lines), or section with a heading from the hit's Section line; that is the "
                    "cheap path, search then read the part. Without them a short document comes whole and a "
                    "long one as its headings with line numbers and its first lines; whole=true gives all of it.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "qmd path, file name or id from a search hit; a hit's path:line "
                                                   "(or path:first-last) reads from that line"},
         "line": {"type": "integer", "description": "first line to read (lines as docs_get numbers them)"},
         "lines": {"type": "integer", "description": f"how many lines (default 40, max {READ_MAX})"},
         "section": {"type": "string", "description": "a heading or a heading path (\"Terms › Payment\"): "
                                                      "read that section"},
         "whole": {"type": "boolean", "description": "the whole document, in pages (default false)"}},
                     "required": ["path"]}},
    {"name": "docs_grep",
     "description": "Exact text search over every document, for 'find every document that mentions X': "
                    "answers how many documents match and lists each one (path, title, matching lines), "
                    "complete and sorted by path, and names the documents it could not search. For 'what "
                    "does the document say about X' use search. Diacritics are folded: 'Riga' finds 'R\u012bga'.",
     "inputSchema": {"type": "object", "properties": {
         "pattern": {"type": "string", "description": "regular expression (ripgrep syntax), e.g. "
                                                     "'escrow agent|source code escrow'"},
         "ignore_case": {"type": "boolean"},
         "fold": {"type": "boolean", "description": "a letter matches its accented forms and back "
                                                   "(default true)"},
         "lines": {"type": "boolean", "description": "show the matching lines with their numbers, per "
                                                    "document (default false: one line per document)"},
         "limit": {"type": "integer", "description": "with lines: matching lines shown per document "
                                                    "(default 5, max 100); the rest is counted"},
         "docs": {"type": "array", "items": {"type": "string"},
                  "description": "check these documents only (names as answers print them, up to 200): one line "
                                 "for each, the matching line with its number or 'no match'. Cheaper than a "
                                 "docs_get per document"},
         "detail": {"type": "boolean", "description": "true = path and title of each document; false = short names"},
         "glob": {"type": "string", "description": "only documents whose indexed path matches, e.g. '*.md' "
                                                  "or 'contracts/**', or one document's name"},
         "path": {"type": "string", "description": "only this folder (same as glob '<folder>/**')"},
         "project": {"type": "string", "description": "limit to these project(s): a name, several "
                                                     "comma-separated, or 'all'. Default: all the caller may see"}},
                     "required": ["pattern"]}},
    {"name": "contracts_search",
     "description": "Search the HTTP contracts between the services: API routes with their "
                    "controller action and middleware, plus the frontend call sites of each route "
                    "and the contract docs that name it. Best with words of the method, URI, route name, action or "
                    "middleware, e.g. 'POST v2/users', 'UserController'; when no route holds every word, the "
                    "routes of the controllers that match the words by name and by the docs are shown. "
                    "Covers every project under the default setting `contracts: all`; with "
                    "`contracts: own` a caller limited to some projects sees only the routes that "
                    "touch them.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}},
                     "required": ["query"]}},
    {"name": "connections",
     "description": "Service map: which services talk to which, over what (HTTP, queue, database, "
                    "external API, ...) and why, from the contract docs (<docs>/contracts/*.md) and "
                    "the HTTP calls found in code. With `service`: only its incoming and outgoing "
                    "connections. Each line names its contract doc; read it with docs_get.",
     "inputSchema": {"type": "object", "properties": {"service": {"type": "string"}}}},
    {"name": "problems",
     "description": "Gaps the build found: missing or incomplete contract docs, connections without "
                    "a contract doc, frontend calls to routes that do not exist. `project` narrows "
                    "to one project or one kind (e.g. 'unknown-route').",
     "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}}}},
    {"name": "version",
     "description": "Repo version and the surface's own contract number — separate axes.",
     "inputSchema": {"type": "object", "properties": {}}},
]

# Every tool that can answer at length takes `page`. Answers are cut into pages of PAGE_CHARS at blank
# lines or line ends; `search` cuts one text too (its docs hits and its widened code answer), so a page
# is the same with or without the cursor. Each page says how to get the next one. Nothing is dropped.
PAGE_CHARS = int(tuning.value("page_chars"))
PAGE_MIN, PAGE_MAX = 1000, 50_000
UNPAGED = {"version"}
SELF_PAGED = {"search"}
# Tools of add-ons outside the core (bin/plugins.py): name -> the plugin's module. A tool joins when its add-on
# is first seen on, at the start or later (_sync_plugin_tools), and stays known; `tool_on` decides at each call
# whether it is offered, so a switch takes effect at once both ways.
PLUGIN_TOOLS: dict[str, object] = {}

# The values a missing optional argument takes, written into the schemas so a client shows and
# pre-fills them. `project` has none to write: without it the session's projects are used.
DEFAULTS = {
    "search": {"domain": "both", "mode": "auto", "limit": 5, "expand_aliases": True, "explain": False,
               "refuse": True, "budget": PG_CODE_BUDGET if pg_backend.on() else CODE_BUDGET, "functions": 2},
    "graph_routes": {"k": 3, "project": "all"},
    "graph_path": {"project": "all"},
}


def _with_common_args(tool: dict) -> dict:
    """Write into the schema of `tool` what every tool takes: the page arguments, `provenance`, the defaults."""
    props = tool["inputSchema"].setdefault("properties", {})
    if tool["name"] not in UNPAGED:
        props["page"] = {"type": "integer", "description": "page of a long answer (default 1)"}
        props["cursor"] = {"type": "string", "description": "the cursor a long answer ends with: alone, the next page"}
        props["page_length"] = {
            "type": "integer", "description": f"characters per page ({PAGE_MIN}-{PAGE_MAX}, default {PAGE_CHARS})"}
    props["provenance"] = {     # what else to say about the sources of the answer, in `_meta`
        "type": "string",
        "description": "more about the answer's sources in the result's _meta, one or several with commas, or "
                       "'all': 'git' = the last commit of each file (date, claimed author, signature), 'blame' = "
                       "the commit of each line, 'file' = size, time and sha256, all where the server holds the "
                       "file; 'index' = the KI version and the time of the last build"}
    for key, value in DEFAULTS.get(tool["name"], {}).items():
        props[key]["default"] = value
    if "page" in props:
        props["page"]["default"] = 1
        props["page_length"]["default"] = PAGE_CHARS
    return tool


for _t in TOOLS:
    _with_common_args(_t)
TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}


def register_plugin_tool(mod, tool: dict, tools: list | None = None) -> bool:
    """One tool of a plugin joins the list (`tools`, default TOOLS). A plugin that says `LEDGER = True`
    reports every source its tools name (note_source), so its tools count as reporting tools: an answer
    of them alone is `complete` in the provenance."""
    tools = TOOLS if tools is None else tools
    if not tool.get("name") or any(x["name"] == tool["name"] for x in tools):
        return False
    entry = _with_common_args({**tool, "inputSchema": json.loads(json.dumps(tool.get("inputSchema") or
                                                                           {"type": "object"}))})
    PLUGIN_TOOLS[tool["name"]] = mod
    if getattr(mod, "LEDGER", False) is True:
        LEDGER_TOOLS.add(tool["name"])
    tools.append(entry)
    return True


_PLUGIN_LOCK = threading.Lock()
_REFUSED: set[tuple[object, int]] = set()     # (plugin module, place in its TOOLS; -1 = the list): said once


def _refuse_tool(mod, place: int, why: object) -> None:
    if (mod, place) not in _REFUSED:
        _REFUSED.add((mod, place))
        what = "tools" if place < 0 else f"tool {place + 1}"
        sys.stderr.write(f"ki: plugin {getattr(mod, 'NAME', None) or mod.__name__}: {what} not loaded: {why}\n")


def _new_plugin_tools(mods: list) -> list[tuple]:
    """(module, place, tool) of every tool that is not in the list yet and was not refused before. A tool with the
    name of a tool of the core or of another plugin is refused here."""
    out = []
    for mod in mods:
        try:
            for i, t in enumerate(mod.TOOLS):
                if (mod, i) in _REFUSED:
                    continue
                name = t.get("name") if isinstance(t, dict) else None
                if name not in TOOLS_BY_NAME:
                    out.append((mod, i, t))
                elif PLUGIN_TOOLS.get(name) is not mod:
                    _refuse_tool(mod, i, f"{name} is the name of another tool")
        except Exception as e:  # noqa: BLE001 — a broken plugin takes neither the core nor another plugin down
            _refuse_tool(mod, -1, e)
    return out


def _sync_plugin_tools() -> None:
    """The tools of the add-ons that are on now join the list. Cheap when nothing is new: the active plugins
    are cached (plugins.hooks)."""
    try:
        import plugins  # noqa: PLC0415
        mods = plugins.hooks("TOOLS")
    except Exception as e:  # noqa: BLE001 — as above
        sys.stderr.write(f"ki: plugins not loaded: {e}\n")
        return
    if not _new_plugin_tools(mods):
        return
    with _PLUGIN_LOCK:
        fresh: list[dict] = []
        for mod, i, tool in _new_plugin_tools(mods):      # again: another thread may have added them meanwhile
            try:
                if not register_plugin_tool(mod, tool, fresh):
                    _refuse_tool(mod, i, "it has no name, or the name of another tool")
            except Exception as e:  # noqa: BLE001 — as above
                _refuse_tool(mod, i, f"{type(e).__name__}: {e}")
        TOOLS_BY_NAME.update({t["name"]: t for t in fresh})
        TOOLS.extend(fresh)      # last: whoever reads the list finds the rest in place


_sync_plugin_tools()


def known_tool(name: str) -> bool:
    """Is there a tool of this name, on or off? An add-on that was switched on a moment ago counts."""
    if name not in TOOLS_BY_NAME:
        _sync_plugin_tools()
    return name in TOOLS_BY_NAME


def plugin_off(name: str) -> str | None:
    """The add-on of this plugin tool when it is off now, else None."""
    import plugins  # noqa: PLC0415
    mod = PLUGIN_TOOLS.get(name)
    owner = plugins.name_of(mod) if mod is not None else None
    return owner if owner and mod not in plugins.hooks("TOOLS") else None


# Arguments a setting offers: (tool, argument) -> the setting (bin/tuning.py, on/off). While it is off the
# argument is not in the published schema, and a call with it is refused as an unknown argument.
SWITCHED_ARGS = {("grep", "docs"): "docs_check", ("docs_grep", "docs"): "docs_check",
                 ("docs_filter", "docs"): "docs_check"}


def _arg_on(tool: str, arg: str) -> bool:
    key = SWITCHED_ARGS.get((tool, arg))
    return key is None or tuning.value(key) == "on"


def _published(tool: dict) -> dict:
    """The tool as this server offers it now: without the arguments a setting keeps back, and with the
    description its plugin gives it for brief answers when they are the default (BRIEF_DESCRIPTIONS)."""
    name = tool["name"]
    off = [a for t, a in SWITCHED_ARGS if t == name and not _arg_on(t, a)]
    props = tool["inputSchema"].get("properties", {})
    if any(a in props for a in off):
        tool = {**tool, "inputSchema": {**tool["inputSchema"],
                                        "properties": {k: v for k, v in props.items() if k not in off}}}
    text = (getattr(PLUGIN_TOOLS.get(name), "BRIEF_DESCRIPTIONS", None) or {}).get(name)
    if text and docs_brief_listed():
        tool = {**tool, "description": text}
    return tool


# Claude Code shows a tool with this mark from the start instead of behind its tool search, which cost a
# turn in most runs of an A/B test (2026-11-30). Only the tools that answer most questions: each one marked
# is in the context of every turn.
ALWAYS_LOAD = ("graph_affected", "contracts_search", "graph_explain", "search", "grep", "code_read")
# Tools that read the code where it lives. On a machine that has the code (a local server, a shared one
# that keeps its checkouts) they work without an add-on; the add-on `code-grep` instead keeps a copy of
# the code text in Postgres for a server without the checkouts.
DISK_TOOLS = {"code_grep", "code_read"}


def _local_code() -> bool:
    return bool(code_roots(sorted(PROJECTS)))


def setting_off(tool: str, key: str) -> str | None:
    """The answer to a call of `tool` while its own setting `key` (bin/tuning.py, onoff) is off, else None."""
    if tuning.value(key) == "on":
        return None
    return (f"{tool}: switched off on this server. The owner switches it on with {tuning.REGISTRY[key].env}=on "
            f"(setting `{key}`).")


def switched_off(name: str) -> str | None:
    """Why the owner of the server does not offer this tool (the answer to a call of it), else None: the setting
    `tools_off`, or the setting that the tool's plugin names for it (SWITCH)."""
    if name in tuning.tools_off():
        return f"{name}: switched off on this server (KI_TOOLS_OFF, setting `tools_off`)."
    key = (getattr(PLUGIN_TOOLS.get(name), "SWITCH", None) or {}).get(name)
    return setting_off(name, key) if key in tuning.REGISTRY else None


def tool_on(name: str) -> bool:
    import code_guard  # noqa: PLC0415
    if switched_off(name) or plugin_off(name):
        return False
    if name in DISK_TOOLS and not code_guard.source_allowed():
        return False    # a user with no source code: the tools that print it are not offered
    if name in DISK_TOOLS:
        return (name == "code_grep" and addons.on("code-grep")) or _local_code()
    if name == "grep":
        return grep_tool.enabled() and (tool_on("code_grep") or tool_on("docs_grep"))
    if name == "docs_grep":
        return _docs_grep_on()
    if name == "file_info":   # facts about a file, no line of it: also for a user without source access
        return _local_code()
    return addons.tool_on(name)


# True while a call with the read-only key runs (bin/ki_api.py KI_READ_TOKEN). A context variable, so the calls
# inside batch and run_code carry it too.
READ_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar("ki_read_only", default=False)


def writes(name: str) -> bool:
    """A tool that may change something. The core's own tools only read; a tool of a plugin counts as one that
    writes unless it says `readOnlyHint: true`."""
    if name not in PLUGIN_TOOLS:
        return False
    return (TOOLS_BY_NAME[name].get("annotations") or {}).get("readOnlyHint") is not True


def tools(projects: list[str] | None = None) -> list[dict]:
    """The tools this server publishes to a caller who sees `projects` (None: every project): the core
    ones and those of the add-ons that are on, without the ones that cannot answer for what the projects
    hold (bin/surface.py; the setting tools_by_content=off lists them all)."""
    import surface  # noqa: PLC0415
    _sync_plugin_tools()
    out = [({**t, "_meta": {**(t.get("_meta") or {}), "anthropic/alwaysLoad": True}}
            if t["name"] in ALWAYS_LOAD else t) for t in map(_published, TOOLS)
           if tool_on(t["name"]) and not (t["name"] == "docs_grep" and tool_on("grep"))
           and not (READ_ONLY.get() and writes(t["name"]))]
    return surface.compose(out, projects) if surface.by_content() else out

_JSON_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
               "object": dict, "array": list}


class ToolError(ValueError):
    """Bad request: unknown tool, missing argument, wrong type, value outside an enum."""


def validate(name: str, args: dict, require: bool = True) -> None:
    """Validate arguments against the tool's own schema — no `jsonschema` dependency.

    Deliberately shallow: required keys, primitive types, enum membership. That is what the surface
    actually promises; anything deeper would be a second, unversioned contract living in the checker.
    """
    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise ToolError(f"unknown tool: {name}")
    schema = tool.get("inputSchema", {})
    props = schema.get("properties", {})
    for key in schema.get("required", []) if require else ():
        if args.get(key) in (None, ""):
            raise ToolError(f"{name}: '{key}' is required")
    for key, value in args.items():
        spec = props.get(key) if _arg_on(name, key) else None
        if spec is None:
            raise ToolError(f"{name}: unknown argument '{key}'")
        expected = _JSON_TYPES.get(spec.get("type", ""))
        if expected and not isinstance(value, expected):
            raise ToolError(f"{name}: '{key}' must be {spec['type']}")
        if isinstance(value, bool) and spec.get("type") in ("integer", "number"):
            raise ToolError(f"{name}: '{key}' must be {spec['type']}")
        if spec.get("enum") and value not in spec["enum"]:
            raise ToolError(f"{name}: '{key}' must be one of {', '.join(spec['enum'])}")


# --- process plumbing ---------------------------------------------------------------------------
GRAPH_VERBS = {"query", "path", "explain", "affected"}

# Job slots: how many graphify and qmd processes may run at once (qmd loads a model each time). They
# are taken where a process starts, not around a tool call, so a nested call (batch, run_code, the
# two halves of `search`) cannot start more. A call that waits longer than JOB_WAIT seconds for a
# slot is refused as busy. The warm workers (bin/warm.py) start no process per call and take none.
GRAPH_JOBS = threading.BoundedSemaphore(int(os.environ.get("KI_MAX_GRAPH_JOBS", "3")))
DOCS_JOBS = threading.BoundedSemaphore(int(os.environ.get("KI_MAX_DOCS_JOBS", "1")))
JOB_WAIT = float(os.environ.get("KI_JOB_WAIT", "120"))
# A run_code program sets this to the end of its own time: its nested calls wait for a slot only
# until then, not JOB_WAIT. A context variable, so each program (thread) has its own.
_WAIT_UNTIL: contextvars.ContextVar[float | None] = contextvars.ContextVar("ki_wait_until", default=None)


def _wait_left() -> float:
    """Seconds a call may wait for a job slot or a lock: JOB_WAIT, or less inside a run_code program."""
    until = _WAIT_UNTIL.get()
    return JOB_WAIT if until is None else max(0.0, min(JOB_WAIT, until - time.monotonic()))


class _Job:
    """`with _Job(DOCS_JOBS, "docs"):` one process in a slot, or ToolError "busy"."""

    def __init__(self, slots: threading.BoundedSemaphore, kind: str):
        self.slots, self.kind = slots, kind

    def __enter__(self):
        if not self.slots.acquire(timeout=_wait_left()):
            raise ToolError(f"busy: every {self.kind} job slot is taken; try again in a minute")
        return self

    def __exit__(self, *exc) -> None:
        self.slots.release()


# The filtered-copy cut of bin/access.py loads the whole graph in a Python process: it takes a
# graph slot like graphify does, and waits for its lock no longer than a slot.
access.job_slot = lambda: _Job(GRAPH_JOBS, "graph")
access.wait_seconds = _wait_left


def _slots(cmd: list[str]) -> _Job | None:
    if cmd[:1] == ["qmd"]:
        return _Job(DOCS_JOBS, "docs")
    if cmd[:1] == ["graphify"]:
        return _Job(GRAPH_JOBS, "graph")
    return None


PROC_MAX_BYTES = 16_000_000   # a process whose whole output is parsed (qmd --format json)


def run(cmd: list[str], cwd: str | None = None, timeout: int = TIMEOUT_GRAPH,
        limit: int | None = MAX_OUT, warm_ok: bool = True) -> str:
    """Run a qmd or graphify command. A graph lookup goes to the warm worker first, unless the caller
    already saw the worker fail (`warm_ok=False`)."""
    if warm_ok and cmd[:1] == ["graphify"] and cmd[1:2] and cmd[1] in GRAPH_VERBS:
        worker = warm.graph()
        out = worker.run(cmd[1:]) if worker else None
        if out is not None:  # None: no worker or it failed — fall through to a plain process
            out = out.strip()
            return (out[:limit] if limit else out) or "(no results)"
    try:
        # stdout is read as it comes and the process is stopped past the byte limit (4 bytes per
        # character at most in UTF-8), so a huge answer never sits whole in memory
        with _slots(cmd) or contextlib.nullcontext():
            code, stdout, stderr, cut = warm.run_capped(cmd, (limit or 0) * 4 or PROC_MAX_BYTES,
                                                        timeout, cwd=cwd)
        if cut:
            code = 0   # stopped by us at the limit, not a failure of the tool
        out = (stdout or "") + (("\n[stderr] " + stderr) if code and stderr else "")
        out = out.strip()
        return (out[:limit] if limit else out) or "(no results)"
    except subprocess.TimeoutExpired:
        return "(timed out)"
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        return f"(error: {e})"


def _graph_once(argv: list[str], view: dict | None) -> str | None:
    """warm.graph_once (one graph worker process for one request) inside a graph job slot."""
    with _Job(GRAPH_JOBS, "graph"):
        return warm.graph_once(argv, view)


def warm_qmd() -> None:
    """Fire a throwaway qmd query in the background so the embedding model is loaded before the
    first real doc search — turns a >60s cold start into a ~2s warm call. qmd unloads an idle model
    after 5 minutes: the shared servers keep it loaded with warm.start_keepalive().

    Postgres mode: no qmd. One tiny embedding asks the endpoint to load its model, and a pooled
    connection is opened."""
    in_pg = pg_docs.enabled()
    if in_pg:
        def _prime_pg():
            try:
                with pg_docs.conn() as db:
                    db.execute("SELECT 1")
                emb = pg_docs.embedder() if DOCS_MODE != "bm25" else None
                if emb is not None:
                    emb.embed_docs([("warmup", None)])      # the long timeout: a cold model may load for a while
            except Exception:  # noqa: BLE001 — best effort, as below
                pass
        threading.Thread(target=_prime_pg, daemon=True).start()
    if DOCS_MODE == "bm25":
        return  # no model to load
    if warm.ENABLED:  # load the model inside the long-lived qmd, and parse the graph once
        def _prime():
            worker = None if in_pg else warm.qmd(KI)
            if worker:
                worker.query([{"type": "vec", "query": "warmup"}], [], 1, None, rerank=False)
            graph = warm.graph()
            if graph and _graph_ready():
                graph.run(["explain", "warmup", "--graph", _graph_arg()])
                # path search and impact use the view without domain anchors
                graph.run(["explain", "warmup", "--graph", _graph_arg()], {"allowed": None, "routes": True})
                # graph_routes builds its weighted graph once per view (~5 s on 23k nodes): now
                graph.run(["routes", json.dumps({"from": "", "to": ""}), "--graph", _graph_arg()],
                          {"allowed": None, "routes": True})
        threading.Thread(target=_prime, daemon=True).start()
        return
    if in_pg:
        return
    cmd = ["qmd", "query", "lex: warmup\nvec: warmup"] + (["--no-rerank"] if DOCS_MODE == "light" else [])
    try:
        subprocess.Popen(
            cmd,
            cwd=KI, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except Exception:  # noqa: BLE001
        pass  # best-effort; a cold first query still works, just slower


_LABELS: dict[str, tuple[float, dict]] = {}
_LABELS_LOCK = threading.Lock()   # one parse per graph file and mtime, whatever the threads


def _graph_index(graph: str | None = None) -> dict:
    """What the core reads from one graph file without graphify, cached by mtime: `rows` (label,
    type, repo, source_file, id) of the labelled nodes, `repos` (every project that has a node) and
    `members` (class node id -> the ids of its methods, from `method`/`contains` edges).

    In Postgres mode the main graph (GRAPH or pg_backend.GRAPH) is the published build, cached by its
    build number (bin/pg_backend.py)."""
    graph = graph or GRAPH
    if graph == pg_backend.GRAPH or (graph == GRAPH and pg_backend.on()):
        if not pg_backend.on():
            return {"rows": [], "repos": set(), "members": {}}
        return pg_backend.graph_index(_index_of)
    try:
        mtime = os.path.getmtime(graph)
    except OSError:
        return {"rows": [], "repos": set(), "members": {}}
    hit = _LABELS.get(graph)
    if hit and hit[0] == mtime:
        return hit[1]
    with _LABELS_LOCK:
        hit = _LABELS.get(graph)          # another thread may have parsed it while this one waited
        if hit and hit[0] == mtime:
            return hit[1]
        try:
            with open(graph, encoding="utf-8") as f:
                data = json.load(f)
            index = _index_of(data.get("nodes", []), data.get("links", data.get("edges", [])))
        except Exception:  # noqa: BLE001
            index = {"rows": [], "repos": set(), "members": {}}
        _LABELS[graph] = (mtime, index)
        return index


def _index_of(nodes: list[dict], links: list[dict]) -> dict:
    """The label index (see _graph_index) of a graph's nodes and edges."""
    rows = [(n.get("label", ""), n.get("type", ""), n.get("repo", ""),
             n.get("source_file", ""), n.get("id", "")) for n in nodes if n.get("label")]
    repos = {n.get("repo") for n in nodes if n.get("repo")} - access.PSEUDO_REPOS
    kind = {n.get("id"): n.get("type", "") for n in nodes}
    members: dict[str, list[str]] = {}
    for e in links:
        if e.get("relation") not in ("method", "contains"):
            continue
        a, b = e.get("source"), e.get("target")
        if kind.get(b) in CLASS_TYPES and kind.get(a) not in CLASS_TYPES:
            a, b = b, a        # the class is the container, whatever the edge's direction
        if kind.get(a) in CLASS_TYPES and kind.get(b) not in CLASS_TYPES and b in kind:
            members.setdefault(a, []).append(b)
    return {"rows": rows, "repos": repos, "members": members}


def labels(graph: str | None = None) -> list[tuple[str, str, str, str, str]]:
    """Node labels (label, type, repo, source_file, id) of one graph file, cached by mtime, so an
    ambiguous graphify match can suggest exact labels. A filtered graph has its own cache entry."""
    return _graph_index(graph)["rows"]


class AllProjects(set):
    """A grant of every project ("*" from the permission webhook), not a list of names. Only this grant
    and a local caller (None) may use the unfiltered main graph: a list of names, even one that holds
    every project now, gets that list as its view, since the worker can load a newer graph.json with a
    new project between the check and the answer."""


def _same_grant(allowed: set[str]) -> set[str]:
    """A copy of a caller's project set that keeps an all-projects grant one."""
    return AllProjects(allowed) if isinstance(allowed, AllProjects) else set(allowed)


def _full(projects) -> bool:
    """May this project set use the unfiltered main graph? Only a local caller (None) and a grant of
    every project (AllProjects). A limited caller always sends its explicit list: checking that the
    list holds every repo of graph.json and then sending "no filter" raced with a rebuild that adds a
    project."""
    return projects is None or isinstance(projects, AllProjects)


def suggest(term: str, limit: int = 20, graph: str | None = None, repos: set[str] | None = None,
            no_domain: bool = False) -> str:
    """List exact node labels matching `term` (graphify matches by substring, so an ambiguous term
    hits many). Exact and word-boundary matches rank first.

    `repos` limits the labels to those projects (a caller's view of the main graph): pseudo nodes
    (domains, tables) are left out then, since a hidden project's tables must not show.
    `no_domain` leaves out domain anchors (path and impact run without them)."""
    t = term.strip().lower()
    if not t:
        return ""
    rows = labels(graph)
    if repos is not None:
        rows = [r for r in rows if r[2] in repos]
    if no_domain:
        rows = [r for r in rows if r[1] != "domain" and r[2] != "domain"]
    hits = [row for row in rows if t in row[0].lower()]
    if not hits:
        return ""

    def rank(row: tuple) -> tuple[int, int]:
        label = row[0].lower()
        if label == t:
            return (0, len(label))
        if re.search(rf"\b{re.escape(t)}\b", label):
            return (1, len(label))
        return (2, len(label))

    hits.sort(key=rank)
    seen, uniq = set(), []
    for row in hits:
        if row[0] not in seen:
            seen.add(row[0])
            uniq.append(row)
    lines = []
    for label, typ, repo, src, _id in uniq[:limit]:
        meta = " ".join(p for p in (typ, repo, src) if p)
        lines.append(f"  {label}" + (f"  [{meta}]" if meta else ""))
    more = f"\n(+{len(uniq) - limit} more — refine the term)" if len(uniq) > limit else ""
    return (f'\n\nAmbiguous: "{term}" matches {len(uniq)} node label(s). '
            f"Re-run with one of these EXACT labels:\n" + "\n".join(lines) + more)


def with_suggestions(out: str, *terms: str, graph: str | None = None, repos: set[str] | None = None,
                     no_domain: bool = False) -> str:
    """If graphify couldn't pin a unique node, append the candidate exact labels."""
    if "node match" not in out.lower():
        return out
    extra = "".join(suggest(t, graph=graph, repos=repos, no_domain=no_domain) for t in terms if t)
    return out + extra if extra else out


# --- operations ---------------------------------------------------------------------------------
def _qmd_cmd(args: dict, query: str) -> list[str]:
    """Build the qmd invocation for a docs search.

    `mode` maps to qmd's entry points — with one deliberate twist: for `auto`/`hybrid` we hand qmd a
    **query document** (one `lex:` line per content word + a `vec:` line) instead of a raw phrase,
    because its lexical layer joins a phrase's terms with AND and so excludes the very page that holds
    the answer. See bin/query_build.py for the measurement behind this.
    """
    mode = args.get("mode", "auto")
    if DOCS_MODE == "bm25":
        mode = "lex"  # the server has no model to spare
    verb = "search" if mode == "lex" and not _lex_words(query, _projects(args)) else "query"
    if mode == "lex" and verb == "query":
        # a plain question: one `lex:` line per word, no `vec:` line, no reranker (lex loads no model)
        query = query_build.build(query, want_vector=False, keep_phrases=True)
    elif mode == "vec":
        # Not `qmd vsearch`: it always expands the query with the 1.7B generation model (a 1.3 GB
        # download and minutes on a CPU). A `vec:` query document embeds the text as it is, as the
        # warm worker does (_searches).
        query = "vec: " + " ".join(query.split())   # one line: a newline would start a bad one
    elif verb == "query":
        query = query_build.build(query, want_vector=not args.get("_lex_only"))
    cmd = [verb, query]
    if verb == "query" and (DOCS_MODE == "light" or mode == "lex"):
        cmd.append("--no-rerank")
    for c in resolve_collections(args)[0]:
        cmd += ["-c", c]
    if args.get("limit"):
        cmd += ["-n", str(args["limit"])]
    if args.get("min_score") is not None:
        cmd += ["--min-score", str(args["min_score"])]
    if args.get("explain"):
        cmd += ["--explain"]
    return ["qmd", *cmd]


def search_docs(args: dict, allowed: set[str] | None = None, paths: bool = True) -> str:
    """Docs half of `search`. Alias expansion happens on the raw query, before qmd stems it.

    With `allowed`, the caller's own collections are searched by name (`-c`), and (with the setting
    `contracts: all`) the collections of the other projects for their contract docs. Every hit is
    checked by the path qmd itself reports, before any text is made of it (see _docs_allowed)."""
    q = args["q"]
    args = {**args, "_vectors": {}}      # the searches of this call share the vectors of the question
    note = ""
    if args.get("expand_aliases", True):
        expanded = expand_aliases(q, ALIASES)
        if expanded != q:
            note = f"[alias expansion: {q!r} -> {expanded!r}]\n\n"
            q = expanded
    head, out = _docs_scoped(args, q, allowed)
    if args.get("refuse", tuning.value("docs_refuse") == "on"):
        # words_only: the answer comes from the vectors alone (a question in another language, or with
        # other words than its answer): a grade by shared words would turn every such answer away
        out = _judge(args, q, out, lambda extra: _docs_scoped({**args, **extra}, q, allowed)[1], allowed,
                     words_only=pg_backend.on() and not _pg_keywords_counted())
    if paths:
        out = _doc_brief(out, q, allowed) if _search_brief(args) else _doc_paths(out, q)
    return note + head + out


def docs_brief(args: dict, projects=()) -> bool:
    """Setting `docs_brief` (KI_DOCS_BRIEF, per project): the short form of an answer over documents. The
    call's `detail` wins: true = the full form, false = the short one. Plugins ask here too."""
    if args.get("detail") is not None:
        return not args["detail"]
    return tuning.value_for("docs_brief", projects) == "on"


def docs_brief_listed() -> bool:
    """Are short answers the default of this server's documents? What the tool list and the instructions
    say: true when every project with documents has them on (its own setting, its profile or the server's)."""
    return tuning.value_for("docs_brief", sorted(DOC_PROJECTS)) == "on"


def _search_brief(args: dict) -> bool:
    return not args.get("explain") and docs_brief(args, _projects(args))      # score traces are detail


def _pg_keywords_counted() -> bool:
    import pg_docs
    return pg_docs.last_keywords_counted()


def _doc_collections(names) -> list[str]:
    """The qmd collections of these projects (code-only projects have none)."""
    return [f"{COLLECTION}-{n}" for n in sorted(names) if n in DOC_PROJECTS]


def _contract_collections(allowed: set[str]) -> list[str]:
    """The contract collections (bin/contracts.py `contract_collection`) a limited caller reads beside
    its own doc collections: those of the other docs projects under `contracts: all`, none under
    `own`. Not those of its own projects: their contract docs are in its doc collections already."""
    if not access.contracts_open():
        return []
    return [contracts.contract_collection(n) for n in sorted(set(DOC_PROJECTS) - allowed)]


def _docs_scoped(args: dict, q: str, allowed: set[str] | None) -> tuple[str, str]:
    """(the `[projects: ...]` header, the hits) of one docs search inside the caller's projects."""
    if allowed is not None:
        want = int(args.get("limit") or 5)
        projects, label, auto = scope_projects(args, allowed)
        scoped = {k: v for k, v in args.items() if k not in ("project", "scope")}
        narrow = _doc_collections(projects or ())
        if projects is not None and projects != allowed:      # narrowed: only those collections
            if narrow:
                return f"[projects: {label}]\n\n", _docs_allowed(scoped, q, allowed, [(narrow, want)], want)
            if not auto:
                raise ToolError(f"no docs indexed for: {label} "
                                f"(projects with docs: {', '.join(sorted(DOC_PROJECTS & allowed))})")
        groups = []
        own = _doc_collections(allowed)
        if own:
            groups.append((own, want))
        shared = access.contracts_open()
        others = _contract_collections(allowed)   # nothing but contract docs is in them
        if others:
            groups.append((others, want))
        return (f"[projects: {', '.join(sorted(allowed))}{' + contract docs' if shared else ''}]\n\n",
                _docs_allowed(scoped, q, allowed, groups, want))
    out = _docs_once(args, q)
    label = resolve_collections(args)[1]
    if _empty(out) and label.endswith("(auto)"):
        # the session's own project had nothing — widen instead of returning empty
        out = _docs_once({**args, "project": "all"}, q)
        label = f"all (nothing in {label[:-7]})"
    return f"[projects: {label}]\n\n", out


WEAK_SHOWN = 3   # hits kept under a refusal, marked weak (see _judge)


def _judge(args: dict, q: str, out: str, rerun, allowed: set[str] | None = None, words_only: bool = False) -> str:
    """The "is this enough?" check (bin/docs_grade.py) on a docs answer.

    A good first hit: the answer is returned unchanged. A weak one: in auto/hybrid mode, one
    keyword-only search (the same query document without its `vec:` line, no model, cheap) and its
    first hit is graded again; if that one is good, it is returned under a note. Otherwise the
    answer is "not found". The nearest hits stay below the refusal, at most WEAK_SHOWN, marked as
    weak: the grade is a heuristic and turns away some answerable questions (docs/design.md, "Docs search: an honest not found"),
    so the caller can still open them, but it cannot mistake them for a confident answer.

    For a limited caller the word counts come from the collections it searches: its own and (under
    `contracts: all`) the contract collections of the others, so the grade (and its "in no document"
    list) says nothing about the docs of hidden projects. A local caller: every collection but the
    contract collections, which a local search does not read either."""
    if docs_grade.first_hit(out) is None:
        return out
    index = (docs_grade.open_index(KI, skip_prefix=contracts.CONTRACT_COLLECTION) if allowed is None
             else docs_grade.open_index(KI, _doc_collections(allowed) + _contract_collections(allowed)))
    try:
        # the argument is passed only when set: the file backend never sets it
        grade = docs_grade.grade(q, out, index, **({"words_only": True} if words_only else {}))
        if not grade.weak:
            return f"[grade: {grade.label()}]\n\n{out}" if args.get("explain") else out
        if args.get("mode", "auto") in ("auto", "hybrid") and DOCS_MODE != "bm25" and not words_only:
            lex = rerun({"_lex_only": True})
            lex_grade = docs_grade.grade(q, lex, index)
            if docs_grade.first_hit(lex) and not lex_grade.weak:
                return (f"[the first result was weak ({grade.label()}); keyword-only results below, "
                        f"grade: {lex_grade.label()}]\n\n{lex}")
    finally:
        if index is not None:
            index.close()
    blocks = re.split(r"(?m)^(?=qmd://)", out)
    head = blocks[0] if blocks[0].startswith("[") else ""
    weak = "".join(blocks[1:1 + WEAK_SHOWN]).rstrip()
    return (f"{docs_grade.REFUSED_MARK} no document answers this well enough. Grade: {grade.label()}]\n"
            f"The nearest hits below are weak: probably not the answer. Search with other words, or "
            f"pass refuse: false for the plain nearest hits.\n\n{head}{weak}")


def _docs_allowed(args: dict, q: str, allowed: set[str], groups: list[tuple[list[str], int]],
                  keep: int) -> str:
    """The hits of one docs search per group of collections that the caller may see, best first.

    Each hit is checked by the path in qmd's own result (JSON or the worker's structured hits),
    before it is formatted. Never by splitting text: a snippet can hold a line that looks like the
    start of another hit."""
    found: list[dict] = []
    notes: list[str] = []
    failed = ""
    for collections, limit in groups:
        hits, note, raw = _docs_hits({**args, "_collections": collections, "limit": limit}, q)
        note = tuning.stale_note(collections) + note
        if hits is None:
            failed = failed or raw
            continue
        notes.append(note)
        found += [h for h in hits if access.doc_allowed(warm.hit_path(h), allowed)]
    if not _full(allowed):
        found = [_without_keyword_scores(h) for h in found]
    if not found:
        if failed and not notes:
            return failed if failed.startswith("(") else "(docs search failed: qmd gave no readable answer)"
        return "(no results in your projects)"
    found.sort(key=lambda h: -warm._num(h.get("score")))   # stable: the own collections first on a tie
    note = next((n for n in notes if n), "")
    return (note + warm.format_hits(_note_hits(_locate_hits(found[:keep]))))[:MAX_OUT]


def _without_keyword_scores(hit: dict) -> dict:
    """A hit whose score trace (`explain`) leaves out the raw keyword scores: they count how many documents of
    the whole index hold a word, so they move with documents a limited caller may not see."""
    if not isinstance(hit.get("explain"), dict):
        return hit
    return {**hit, "explain": {k: v for k, v in hit["explain"].items() if k != "ftsScores"}}


def _empty(out: str) -> bool:
    return out in ("(no results)", "") or out.startswith("No results found")


def _projects(args: dict) -> list[str]:
    """The projects a docs search covers, for the per-project settings (bin/tuning.py). A search over every
    collection covers the projects that have documents: a profile they share holds for it too."""
    try:
        collections = resolve_collections(args)[0]
    except ToolError:
        return []
    return tuning.projects_of(collections) if collections else sorted(DOC_PROJECTS)


def lex_split(projects=()) -> bool:
    """Setting `docs_lex_split` (KI_DOCS_LEX_SPLIT, per project): `on` (the default) = a plain question in `lex` mode (and every question under
    KI_DOCS_MODE=bm25) is searched word by word, as `auto` mode searches its keyword half; `off` = the
    question goes to the keyword search as one query, which wants every word in the document (qmd `search`).
    Measured 2026-12-22 on 22 Latvian legal questions: the right document in the top 5 for 7 (off) and 17
    (on) of them; a missing question word or another word form dropped the document."""
    return tuning.value_for("docs_lex_split", projects) == "on"


def _lex_words(q: str, projects=()) -> bool:
    """A `lex` query that is split into its words: a plain question of two words or more."""
    return lex_split(projects) and not query_build.has_syntax(q) and len(query_build.terms(q)) > 1


def _number_terms(projects=()) -> bool:
    """The keyword index holds joined number terms (Postgres, `docs_number_terms` of the searched projects)."""
    if not pg_docs.enabled():
        return False
    return tuning.value_for("docs_number_terms", projects) == "on"


_SPLIT = threading.local()      # .dropped: the keyword lines the word cap left out of this thread's last search


def _cap_lex_lines(searches: list[dict], projects=()) -> list[dict]:
    """A question searched word by word keeps at most KI_DOCS_MAX_WORDS keyword lines (Postgres): the
    longest stay, in their order, and the answer names the ones left out, as it does for one keyword query."""
    _SPLIT.dropped = []
    if not pg_docs.enabled():
        return searches
    lex = [i for i, s in enumerate(searches) if s["type"] == "lex"]
    most = pg_docs.max_words(projects)
    if len(lex) <= most:
        return searches
    keep = set(sorted(lex, key=lambda i: (-len(searches[i]["query"]), i))[:most])
    _SPLIT.dropped = [searches[i]["query"] for i in lex if i not in keep]
    return [s for i, s in enumerate(searches) if s["type"] != "lex" or i in keep]


def _searches(args: dict, q: str) -> tuple[list[dict], str | None]:
    """The typed sub-queries (and intent) `qmd query` would run for this mode — for the qmd worker."""
    _SPLIT.dropped = []
    projects = _projects(args)
    mode = "lex" if DOCS_MODE == "bm25" else args.get("mode", "auto")
    lex_only = bool(args.get("_lex_only"))
    if mode == "lex":
        if not _lex_words(q, projects):
            return [{"type": "lex", "query": q}], None
        lex_only = True
    if mode == "vec":
        return [{"type": "vec", "query": q}], None
    searches, intent = [], None
    for line in query_build.build(q, want_vector=not lex_only, number_terms=_number_terms(projects),
                                  keep_phrases=mode == "lex").split("\n"):
        kind, sep, text = line.partition(":")
        kind, text = kind.strip(), text.strip()
        if not sep or not text:
            continue
        if kind == "intent":
            intent = text
        elif kind in ("lex", "vec", "hyde"):
            searches.append({"type": kind, "query": text})
    return (_cap_lex_lines(_cap_searches(searches), projects)
            or [{"type": "lex", "query": q}, {"type": "vec", "query": q}]), intent


QMD_MAX_SEARCHES = 10   # qmd's MCP `query` refuses a call with more sub-queries than this


def _cap_searches(searches: list[dict]) -> list[dict]:
    """At most QMD_MAX_SEARCHES sub-queries. The vec/hyde lines stay; the lex lines that go are the
    least specific ones (the shortest words), and the kept ones keep their order."""
    if len(searches) <= QMD_MAX_SEARCHES:
        return searches
    other = [i for i, s in enumerate(searches) if s["type"] != "lex"][:QMD_MAX_SEARCHES]
    lex = [i for i, s in enumerate(searches) if s["type"] == "lex"]
    room = QMD_MAX_SEARCHES - len(other)
    keep = set(other) | set(sorted(lex, key=lambda i: (-len(searches[i]["query"]), i))[:room])
    return [s for i, s in enumerate(searches) if i in keep]


def _docs_warm(args: dict, q: str) -> list[dict] | None:
    """qmd's hits through the long-lived qmd (model already loaded); None = use the CLI."""
    if args.get("explain"):
        return None  # score traces exist only in the CLI
    worker = warm.qmd(KI)
    if worker is None:
        return None
    searches, _intent = _searches(args, q)
    return worker.query(searches, resolve_collections(args)[0], args.get("limit") or 5,  # CLI default
                        args.get("min_score"), rerank=DOCS_MODE == "full")


def _json_hits(raw: str) -> list[dict] | None:
    """The hits of `qmd ... --format json`; None when the text is not that (an error, a timeout)."""
    for m in re.finditer(r"(?m)^\[", raw):
        try:
            data, _ = json.JSONDecoder().raw_decode(raw[m.start():])
        except ValueError:
            continue
        if isinstance(data, list):
            return [h for h in data if isinstance(h, dict)]
    return None


def _docs_cli(args: dict, q: str, timeout: int) -> str:
    cmd = _qmd_cmd(args, q)
    if "-n" not in cmd[3:]:
        cmd += ["-n", "5"]   # the CLI's own default; --format json would give 20
    return run([*cmd, "--format", "json"], cwd=KI, timeout=timeout, limit=None)


def _log_error(what: str, e: Exception) -> None:
    text = " ".join(str(e).split())[:500]
    sys.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} ki: {what}: {type(e).__name__}: {text}\n")
    sys.stderr.flush()


def _short_reason(what: str, e: Exception) -> str:
    """Why a docs read failed, for the caller. The error of the embedding client or of the database driver names
    internal hosts, so it goes to the log only; our own refusals (a query that cannot be searched, another
    vector key) are said as they are."""
    if isinstance(e, (ValueError, pg_docs.vector_key.VectorKeyError)):
        return str(e)
    if not isinstance(e, pg_docs.embed_client.NotAsked):      # the failure itself is in the log already
        _log_error(what, e)
    if isinstance(e, pg_docs.embed_client.EmbedError):
        return e.reason
    return "a database or server error, see the log of the server"


def _question_vectors(args: dict, searches: list[dict], emb) -> dict:
    """pg_docs.question_vectors once per call: a limited caller's search runs once per group of collections, and
    a server that failed for the first group is not asked again for the second."""
    done = args.get("_vectors", {})
    key = tuple(s["query"] for s in searches if s["type"] != "lex")
    if key not in done:
        try:
            done[key] = pg_docs.question_vectors(searches, emb)
        except pg_docs.embed_client.EmbedError as e:
            done[key] = e
    if isinstance(done[key], Exception):
        raise done[key]
    return done[key]


def _docs_hits(args: dict, q: str) -> tuple[list[dict] | None, str, str]:
    """One docs search -> (qmd's hits or None, a note for the answer, qmd's raw text when no hits).

    Postgres mode (KI_DATABASE_URL): the same typed sub-queries go to bin/pg_docs.py, which answers in
    the shape of qmd's hits. When the embedding endpoint fails in `auto` mode, the keyword lines alone
    are searched and a note says so (the qmd path does the same on a cold-start timeout)."""
    if pg_docs.enabled():
        searches, _intent = _searches(args, q)
        note = ("[KI_DOCS_MODE=full: the reranker is not supported by the Postgres backend yet; "
                "the results below are not reranked]\n\n") if DOCS_MODE == "full" else ""
        collections = resolve_collections(args)[0]
        emb, vectors, weak = None, {}, ""

        def dropped() -> str:
            words = list(dict.fromkeys(pg_docs.last_dropped_words() + getattr(_SPLIT, "dropped", [])))
            return (f"[the keyword query keeps {pg_docs.max_words(_projects(args))} words (KI_DOCS_MAX_WORDS); left out: "
                    f"{', '.join(words)}]\n\n") if words else ""
        try:
            if any(s["type"] != "lex" for s in searches):
                emb = pg_docs.embedder()
                try:      # before the job slot, the connection and the time budget: it can take seconds
                    vectors = _question_vectors(args, searches, emb)
                except pg_docs.embed_client.EmbedError as e:
                    why = _short_reason("docs search, embedding", e)
                    searches = [s for s in searches if s["type"] == "lex"]
                    if args.get("mode", "auto") != "auto" or not searches:
                        return None, "", f"(docs search failed: {why})"
                    weak = (f"[semantic search {'timed out' if e.timeout else f'unavailable ({why})'} — keyword (BM25) "
                            "results below]\n\n")
            with _Job(DOCS_JOBS, "docs"), pg_docs.conn() as db:
                hits = pg_docs.search(db, searches, collections, args.get("limit") or 5,
                                      args.get("min_score") or 0.0, bool(args.get("explain")), None, emb, vectors)
            return hits, note + dropped() + weak, ""
        except pg_docs.TimedOut as e:
            return None, "", f"({e})"
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001 — a database or query error is the answer, not a crash
            return None, "", f"(docs search failed: {_short_reason('docs search', e)})"
    hits = _docs_warm(args, q)
    if hits is not None:
        return hits, "", ""
    raw = _docs_cli(args, q, TIMEOUT_DOCS)
    hits = _json_hits(raw)
    if hits is None and raw == "(timed out)" and args.get("mode", "auto") == "auto":
        # cold start exceeded the budget — fall back to instant BM25 rather than returning nothing
        raw = _docs_cli({**args, "mode": "lex"}, q, TIMEOUT_GRAPH)
        hits = _json_hits(raw)
        if raw != "(timed out)" and not _empty(raw) and hits != []:
            return hits, "[semantic search timed out — keyword (BM25) results below]\n\n", raw
    return hits, "", raw


def _docs_once(args: dict, q: str) -> str:
    """The text of one docs search for a caller who may see everything. The contract collections hold
    copies of docs that are in the doc collections too: their hits are dropped (bin/ki also excludes
    them from qmd's default search)."""
    hits, note, raw = _docs_hits(args, q)
    note = tuning.stale_note(resolve_collections(args)[0]) + note
    if hits is None:
        if raw and not raw.startswith("(") and not _empty(raw):
            _ledger_gap()      # qmd's own text, not its hits: the docs in it are not reported
        return note + raw
    hits = [h for h in hits if access.contract_project(warm.hit_path(h)) is None]
    return (note + warm.format_hits(_note_hits(_locate_hits(hits))))[:MAX_OUT]


def search_code(args: dict, allowed: set[str] | None = None) -> str:
    """Code half of `search`: a scoped subgraph for the question. A plugin may add to it (the paid
    add-on `datadict`: the tables whose meaning matches the question come first)."""
    out = _search_code_pg(args, allowed) if pg_backend.on() else None
    if out is None:
        _ledger_gap()          # the graph walk answers in text: its code sites are read from the text
        out = graph_call(["graphify", "query", args["q"]], args, allowed)
    return _plugin_answer("search_code", args, allowed, out)


DOC_BRIDGE = int(os.environ.get("KI_DOC_BRIDGE", "5"))   # docs read per code search; 0 = off
_DOC_HIT = re.compile(r"^qmd://([^/\s]+)/(\S+?):\d+")


DOC_FORMATS = (".md", ".pdf", ".docx", ".odt", ".rtf", ".rst", ".adoc", ".doc", ".pptx", ".edoc", ".asice")
_HANDLES: dict[str, dict[str, str]] = {}


def _handles(root: str, docs_only: bool) -> dict[str, str]:
    """Indexed path -> file under `root`. The doc index names a file by its handelized path (qmd's rule:
    `releases/7.26.10.3/x.md` -> `releases/7-26-10-3/x.md`, `a b.pdf` staged as `a b.pdf.md` -> `a-b-pdf.md`)."""
    import pg_docs  # noqa: PLC0415
    out: dict[str, str] = {}
    for d, subs, files in os.walk(root):
        subs[:] = [x for x in subs if x not in ("node_modules", "vendor", ".git", "dist", "build")]
        for f in files:
            if docs_only and not f.lower().endswith(DOC_FORMATS):
                continue
            rel = os.path.relpath(os.path.join(d, f), root)
            for key in ((rel,) if rel.lower().endswith(".md") else (rel + ".md", rel)):
                try:
                    out.setdefault(pg_docs.handelize(key), os.path.join(d, f))
                except ValueError:
                    pass
    return out


def _doc_file(coll: str, rel: str) -> str | None:
    """The file on disk behind a doc hit `qmd://<coll>/<rel>`, or None. The index keeps no doc text, so
    the server reads the file: from the docs root; `ki-map/...` from the project map the build wrote;
    `ki-in-code/<n>-<folder>/...` from the n-th code folder. An extracted document is named by its
    source (`x.pdf`). Never a path outside its root."""
    if not coll.startswith(COLLECTION + "-"):
        return None
    name = coll[len(COLLECTION) + 1:]
    block = next((b for b in _project_blocks() if b.get("name") == name), None)
    docs_only = False
    if rel.startswith("ki-map/"):
        root, rest = os.path.join(KI, "map", name), rel[len("ki-map/"):]
    elif rel.startswith("ki-in-code/"):
        head, _, rest = rel[len("ki-in-code/"):].partition("/")
        num = head.split("-", 1)[0]
        code = (block or {}).get("code")
        code = [code] if isinstance(code, str) else (code or [])
        if not num.isdigit() or not 1 <= int(num) <= len(code):
            return None
        root, docs_only = code[int(num) - 1], True
    else:
        root, rest = (block or {}).get("docs"), rel
        if block is None and name == (os.environ.get("KI_SELF_DOCS_NAME") or "ki"):
            root = os.path.join(KI, "docs")      # the server's own docs/, which the build indexes under that name
    if not isinstance(root, str) or not os.path.isdir(root):
        return None
    base = os.path.realpath(root)
    path = os.path.realpath(os.path.join(base, rest))
    if not os.path.isfile(path):
        key = f"{base}|{docs_only}"
        if rest not in _HANDLES.get(key, {}):
            _HANDLES[key] = _handles(base, docs_only)   # built once, again when a file is new
        found = _HANDLES[key].get(rest)
        path = os.path.realpath(found) if found else ""
    if not path.startswith(base + os.sep) or not os.path.isfile(path):
        return None
    import project_files  # noqa: PLC0415
    if project_files.secret(os.path.relpath(path, base).split(os.sep)):
        return None   # 2026-12-17: a key file or a dump under a docs root is no document (`secrets.md`, `x.sql.md`)
    if docs_only and not path.lower().endswith(DOC_FORMATS):
        return None   # a code folder: only its documents, never a source file (bin/code_guard.py)
    return path


def _doc_shown(coll: str, rel: str, path: str) -> str:
    """How an answer names the file behind a doc hit. A local server (ki-mcp, ki-api: the reader works on
    this machine) gets the path on disk, to open it. A user of the shared server gets `project:folder/path`
    (2026-12-17: before, every docs answer told the layout of the server's disk)."""
    import code_guard  # noqa: PLC0415
    if code_guard.POLICY.get() is None:
        return path
    name = coll[len(COLLECTION) + 1:] if coll.startswith(COLLECTION + "-") else coll
    block = next((b for b in _project_blocks() if b.get("name") == name), None) or {}
    code = block.get("code")
    roots = [("ki-map", os.path.join(KI, "map", name))]
    roots += [(os.path.basename(r.rstrip("/")), r) for r in ([block.get("docs")] + (
        [code] if isinstance(code, str) else list(code or []))) if isinstance(r, str) and r]
    for label, root in roots:
        real = os.path.realpath(root)
        if path.startswith(real + os.sep):
            return f"{name}:{label}/{os.path.relpath(path, real)}"
    return f"{name}:{rel}"


# What a document read at answer time can be. The build extracts each PDF and office file once (OCR for a
# scan); the index keeps that text only with the add-on `docs-text` (Postgres) or in qmd's own index (file
# backend). Without it the server reads the file again at answer time, and that must stay cheap: a scan is
# never OCR-ed here (2026-12-21: one search over scans ran 15+ minutes, OCR of each hit one after another),
# and the other extractions share a time budget per call.
EXTRACTED_FORMATS = (".pdf", ".docx", ".odt", ".rtf", ".epub", ".xlsx", ".xlsm", ".xls", ".pptx", ".doc",
                     ".eml", ".msg", ".edoc", ".asice", ".sce", ".bdoc", ".srt", ".vtt")
SCAN_FORMATS = (".png", ".jpg", ".jpeg", ".tif", ".tiff")      # pictures: OCR is the only way to read them
EXTRACT_FILE_TIMEOUT = 60          # seconds, one file at most
SCAN_NOTE = ("(a scanned document: the server shows its text only with the add-on `docs-text`, which keeps "
             "the text the build read; open the file itself)")


def docs_extract_budget(projects=()) -> float:
    """Setting `docs_extract_budget` (KI_DOCS_EXTRACT_BUDGET, per project): seconds one answer may spend
    extracting PDF and office files without the add-on `docs-text` (default 15). 0 = extract nothing at
    answer time. A bad server value reads as the default. Over several projects: their value when they
    agree, else the server value."""
    return float(tuning.value_for("docs_extract_budget", projects))


def _index_keeps_text() -> bool:
    """Does the doc index keep the documents' text? The file backend (qmd's index) does; Postgres only
    with the add-on `docs-text`. Then nothing is extracted at answer time."""
    return not pg_docs.enabled() or pg_docs.keep_text()


class _ExtractBudget:
    """The time one call may spend in bin/extract, across all its files."""

    def __init__(self, seconds: float | None = None, projects=()):
        self.seconds = docs_extract_budget(projects) if seconds is None else seconds
        self.deadline = time.monotonic() + self.seconds

    def left(self) -> float:
        return self.deadline - time.monotonic()


# path -> (mtime, state, text). state: "text" | "scan" | "timeout" | "failed". A timeout is remembered
# when the file had at least half the budget, so a file that never fits is not tried on every answer.
_EXTRACT_CACHE: dict[str, tuple[float, str, str | None]] = {}


def _read_doc_state(path: str, limit: int = 200_000,
                    budget: _ExtractBudget | None = None) -> tuple[str | None, str]:
    """(the text of a doc file at answer time or None, why): "text", "scan" (only OCR could read it:
    never done here), "timeout" (over the budget now or before), "failed". A Markdown or text file is
    read from disk. A PDF or office file: bin/extract without OCR, within `budget`, kept in memory per file
    and mtime."""
    low = path.lower()
    if low.endswith(SCAN_FORMATS):
        return None, "scan"
    if not low.endswith(EXTRACTED_FORMATS):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                return f.read(limit), "text"
        except OSError:
            return None, "failed"
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None, "failed"
    hit = _EXTRACT_CACHE.get(path)
    if hit and hit[0] == mtime:
        return (hit[2] or "")[:limit] or None, hit[1]
    budget = budget or _ExtractBudget()
    timeout = min(EXTRACT_FILE_TIMEOUT, budget.left())
    if timeout <= 0:
        return None, "timeout"
    try:
        p = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "extract"),
                            "--no-ocr", path], capture_output=True, text=True, timeout=timeout)
        state, text = ("scan", None) if p.returncode == 3 else ("text", p.stdout) if p.stdout else ("failed", None)
    except subprocess.TimeoutExpired:
        if timeout < budget.seconds / 2:
            return None, "timeout"           # cut short by the files before it: try again next time
        state, text = "timeout", None
    except (OSError, subprocess.SubprocessError):
        return None, "failed"
    if len(_EXTRACT_CACHE) > 256:
        _EXTRACT_CACHE.clear()
    _EXTRACT_CACHE[path] = (mtime, state, text)
    return (text or "")[:limit] or None, state


def _read_doc(path: str, limit: int = 200_000) -> str | None:
    """The text of a doc file at answer time (see _read_doc_state), None when it is not read."""
    return _read_doc_state(path, limit)[0]


def _over_budget_note(seconds: float) -> str:
    return (f"(text not read: extraction is over the time budget of this answer, KI_DOCS_EXTRACT_BUDGET="
            f"{seconds:g} s; docs_get reads one document with the whole budget)")


DOC_SNIPPET_LINES, DOC_LINE_MAX = 2, 200
DOC_SECTION_ANY = 20   # a document of up to twice this many lines: its hits name any section


def _doc_paths(out: str, q: str) -> str:
    """Under each doc hit: the file to open, the section the hit is in and the lines that hold most of the
    question's words. The index holds no text, so without this a hit was a title the agent had to find on
    disk itself. A hit at line 1 (the index keeps no text, so the search could not say where) gets the line
    that holds most of the words; the hit's `path:line` and its `Section:` are what docs_get reads."""
    import code_search  # noqa: PLC0415
    import doc_parts  # noqa: PLC0415
    qw = set(code_search.query_words(q))
    lines = []
    hit_projects = sorted({p for p in (tuning.project_of_collection(h.group(1)) for h in
                                       (_DOC_HIT.match(x.strip()) for x in out.splitlines()) if h) if p})
    kept = _index_keeps_text()
    budget = None
    for line in out.splitlines():
        lines.append(line)
        m = _DOC_HIT.match(line.strip())
        if not m:
            continue
        path = _doc_file(m.group(1), m.group(2))
        if not path:
            continue
        lines.append(f"File: {_doc_shown(m.group(1), m.group(2), path)}")
        if path.lower().endswith(EXTRACTED_FORMATS + SCAN_FORMATS):
            if kept:
                continue      # the index keeps the text: the hit's snippet came from it, nothing to extract
            if path.lower().endswith(SCAN_FORMATS):
                lines.append(f"  {SCAN_NOTE}")
                continue
            if sum(len(x) + 1 for x in lines) > PAGE_CHARS:
                continue      # past the first page of the answer (KI_PAGE_CHARS): its text would not be shown
            budget = budget or _ExtractBudget(projects=hit_projects)
            text, why = _read_doc_state(path, DOC_READ_MAX, budget=budget)
            if why == "scan":
                lines.append(f"  {SCAN_NOTE}")
            elif why == "timeout":
                lines.append(f"  {_over_budget_note(budget.seconds)}")
        else:
            text = _read_doc(path, DOC_READ_MAX)
        if not text:
            continue
        rows = text.split("\n")       # numbered as docs_get numbers them
        extracted = not path.lower().endswith(".md")
        best, _weights = _best_lines(rows, qw)
        top = best[:DOC_SNIPPET_LINES]
        hit = line.strip()
        at = int(hit[m.end(2) + 1:m.end()])
        if at <= 1 and top:
            at = top[0][1]
            lines[-2] = f"qmd://{m.group(1)}/{m.group(2)}:{at}{hit[m.end():]}"
        if _docs_hit_section(tuning.project_of_collection(m.group(1))):
            found = _telling_section(rows, at)
            if top and found and not any(found[1] <= n <= found[2] for _s, n, _t in top):
                found = _telling_section(rows, top[0][1])    # the section of the lines shown, not of another chunk
            if found:
                lines.append(f"Section: {doc_parts.shown_path(found[0])} (lines {found[1]}-{found[2]})")
        for _, n, t in sorted(top, key=lambda x: x[1]):
            mark = "~" if extracted else f"{n}:"     # an extracted text has no line numbers of the file
            lines.append(f"  {mark} {t[:DOC_LINE_MAX]}{'…' if len(t) > DOC_LINE_MAX else ''}")
    return "\n".join(lines)


def _best_lines(rows: list[str], qw: set[str]) -> tuple[list[tuple[float, int, str]], dict[str, float]]:
    """The lines of a document that hold words of the question, best first: [(-score, line number, text)], and
    the weight of each word. A line scores by the words it holds, each weighted by how rare it is in this
    document: in a contract "agreement" is on every line, "california" on the one that answers."""
    import code_search  # noqa: PLC0415
    skip = 0
    if rows and rows[0].strip() == "---":     # the provenance header of an extracted file
        skip = next((i + 1 for i in range(1, len(rows)) if rows[i].strip() == "---"), 0)
    found = []
    for n, t in enumerate(rows[skip:], skip + 1) if qw else ():
        have = qw & set(code_search.words(t))
        if have:
            found.append((n, t.strip(), have))
    df: dict[str, int] = {}
    for _n, _t, have in found:
        for w in have:
            df[w] = df.get(w, 0) + 1
    weights = {w: math.log((1 + len(rows) - skip) / n) for w, n in df.items()}
    return sorted((-sum(weights[w] for w in have), n, t) for n, t, have in found), weights


def _telling_section(rows: list[str], line: int):
    """doc_parts.section_at, without a section that is most of a long document (a contract's title line in
    capitals): it says nothing."""
    import doc_parts  # noqa: PLC0415
    found = doc_parts.section_at(rows, line)
    if found and ((found[2] - found[1] + 1) * 2 <= len(rows) or len(rows) <= 2 * DOC_SECTION_ANY):
        return found
    return None


BRIEF_LINE, BRIEF_PASSAGE, BRIEF_SECTION = 160, 400, 60    # characters of a brief hit
BRIEF_REST = 0.25      # the share of the question (by weight) a first line may leave out before a second is shown


def _window(text: str, weights: dict[str, float], width: int) -> str:
    """At most `width` characters of a line: the stretch with the most of the question's words."""
    import code_search  # noqa: PLC0415
    text = " ".join(text.split())
    if len(text) <= width:
        return text
    at = [(m.start(), m.end(), w) for m in re.finditer(r"(?:[^\W_]|[\u0300-\u036f])+", text)
          for w in set(code_search.words(m.group(0))) if w in weights]
    start, best = 0, 0.0
    for i, (a, _e, _w) in enumerate(at):
        inside = [x for x in at[i:] if x[1] <= a + width]
        score = sum(weights[w] for w in {x[2] for x in inside})
        if inside and score > best + 1e-9:
            room = width - (inside[-1][1] - a)
            start, best = max(0, a - room // 2), score
    start = min(start, len(text) - width)
    if start:
        start = text.find(" ", start, start + 20) + 1 or start      # begin at a word
    cut = text[start:start + width].strip()
    return ("…" if start else "") + cut + ("…" if start + width < len(text) else "")


def _passage(rows: list[str], best: list[tuple[float, int, str]], line: int, qw: set[str],
             weights: dict[str, float]) -> list[str]:
    """About BRIEF_PASSAGE characters of the document, numbered: the lines around `line`. When what fits of that
    line leaves out a good part of the question (it names the parties, the question also asks for the governing
    law), the room is shared with the place that holds most of the rest, in this line or another."""
    import code_search  # noqa: PLC0415
    lead = _window(rows[line - 1], weights, BRIEF_PASSAGE // 2 - 40)
    have = set(code_search.words(lead))
    rest = {w: x for w, x in weights.items() if w not in have}
    if best and sum(rest.values()) >= BRIEF_REST * sum(weights.values()):
        score, other = max((sum(rest.get(w, 0.0) for w in qw & set(code_search.words(t))), -n) for _s, n, t in best)
        if score > 0:
            more = _window(rows[-other - 1], rest, BRIEF_PASSAGE // 2 + 40)
            if -other == line:
                return [f"  {line}: {lead}", f"  {line}: {more}"]
            shown = {line: lead, -other: more}
            return [f"  {n}: {shown[n]}" for n in sorted(shown)]
    first = last = line
    size = len(rows[line - 1].strip())
    while size < BRIEF_PASSAGE:
        below = last < len(rows) and size + len(rows[last].strip()) <= BRIEF_PASSAGE
        above = first > 1 and size + len(rows[first - 2].strip()) <= BRIEF_PASSAGE
        if below and (not above or last - line <= line - first):
            last += 1
            size += len(rows[last - 1].strip())
        elif above:
            first -= 1
            size += len(rows[first - 1].strip())
        else:
            break
        if last - first >= 12:
            break
    return [f"  {n}: {_window(rows[n - 1], weights, BRIEF_PASSAGE)}" for n in range(first, last + 1)
            if rows[n - 1].strip()]


def _hit_rows(coll: str, rel: str, budget: _ExtractBudget) -> list[str]:
    """The lines of the document behind a hit, numbered as docs_get numbers them: the text the index keeps
    (add-on `docs-text`), else the file on this server. [] when neither can be read."""
    path = _doc_file(coll, rel)
    text = None
    if path is None or path.lower().endswith(EXTRACTED_FORMATS + SCAN_FORMATS):
        if pg_docs.enabled() and pg_docs.keep_text():
            try:
                with pg_docs.conn() as db:
                    text = pg_docs.stored_text(db, coll, rel)
            except Exception:  # noqa: BLE001 — the hit's own snippet stands in
                text = None
        elif path and not _index_keeps_text() and not path.lower().endswith(SCAN_FORMATS):
            text = _read_doc_state(path, DOC_READ_MAX, budget=budget)[0]
    else:
        text = _read_doc(path, DOC_READ_MAX)
    return text.split("\n") if text else []


def _doc_brief(out: str, q: str, allowed: set[str] | None) -> str:
    """The brief form of a docs answer (setting `docs_brief`): what stands above the hits as it is, then one
    line per hit, `name:line [section] the best line`. The first hit of a plain question also shows the
    passage around that line, so that a point question can be answered from this one call."""
    import code_search  # noqa: PLC0415
    import doc_names  # noqa: PLC0415
    import doc_parts  # noqa: PLC0415
    head: list[str] = []
    hits: list[tuple[re.Match, list[str]]] = []
    for line in out.splitlines():
        m = _DOC_HIT.match(line)
        if m:
            hits.append((m, []))
        elif hits:
            hits[-1][1].append(line)
        else:
            head.append(line)
    if not hits:
        return out
    table = doc_names.names(allowed)
    qw = set(code_search.query_words(q))
    plain = len(query_build.terms(q)) > 1 and not query_build.has_syntax(q) \
        and not any(x.startswith(docs_grade.REFUSED_MARK) for x in head)
    budget = _ExtractBudget(projects=sorted({p for p in (tuning.project_of_collection(m.group(1)) for m, _b in hits)
                                             if p}))
    rows_out = []
    for k, (m, body) in enumerate(hits):
        coll, rel = m.group(1), m.group(2)
        name, at = table.short(coll, rel), int(m.group(0).rsplit(":", 1)[1])
        rows = _hit_rows(coll, rel, budget)
        if not rows:       # no text to read here: the snippet the search itself gave
            shown = [x.strip() for x in body if x.strip() and not re.match(r"(?:Title|Score|Context): |@@ ", x.strip())]
            best, weights = _best_lines(shown, qw)
            text = best[0][2] if best else (shown[0] if shown else "")
            rows_out.append(f"{name}:{at} {_window(text, weights, BRIEF_LINE)}".rstrip())
            continue
        best, weights = _best_lines(rows, qw)
        at = best[0][1] if best else min(max(1, at), len(rows))
        found = _telling_section(rows, at) if _docs_hit_section(tuning.project_of_collection(coll)) else None
        where = f"{name}:{at}"
        if found:
            title = doc_parts.shown_path(found[0])
            where += f" [{title if len(title) <= BRIEF_SECTION else title[:BRIEF_SECTION].rstrip() + '…'}]"
        if k == 0 and plain:
            rows_out += [where, *_passage(rows, best, at, qw, weights)]
        else:
            rows_out.append(f"{where} {_window(rows[at - 1], weights, BRIEF_LINE)}".rstrip())
    return "\n".join([*head, *rows_out])


def _locate_hits(hits: list[dict]) -> list[dict]:
    """A docs hit without a line (the index keeps no text: line 1) that a vector chunk found gets the line
    of that chunk, from the chunk's stored position and the file the server reads anyway. The position
    counts characters of the default chunking, UTF-16 units of qmd's (KI_CHUNKING=qmd)."""
    for h in hits:
        pos = h.pop("chunkPos", None)
        if not isinstance(pos, int) or pos <= 0 or int(h.get("line") or 1) > 1:
            continue
        m = _DOC_HIT.match(warm.hit_path(h) + ":1")
        path = _doc_file(m.group(1), m.group(2)) if m else None
        text = _read_doc(path, DOC_READ_MAX) if path else None
        if not text:
            continue
        if os.environ.get("KI_CHUNKING", "").strip().lower() == "qmd":
            text = pg_docs.from_units(pg_docs.to_units(text)[:pos])
        h["line"] = text[:pos].count("\n") + 1
    return hits


def _doc_texts(q: str, allowed: set[str] | None) -> list[str]:
    """The text of the best docs for `q`, in rank order, read from disk (the server keeps no doc text):
    docs folder, project map, documents in the code folders. The docs search already checked the
    caller may see each hit."""
    if DOC_BRIDGE <= 0:
        return []
    token = _LEDGER.set(None)   # these docs only rank the code: none of their text is in the answer
    try:
        found = search_docs({"q": q, "limit": DOC_BRIDGE}, allowed, paths=False)
    except ToolError:
        return []
    finally:
        _LEDGER.reset(token)
    texts = []
    budget = _ExtractBudget()
    for line in found.splitlines():
        m = _DOC_HIT.match(line.strip())
        path = _doc_file(m.group(1), m.group(2)) if m else None
        if not path:
            continue
        if path.lower().endswith(EXTRACTED_FORMATS + SCAN_FORMATS) and pg_docs.enabled() and pg_docs.keep_text():
            try:      # the text the build read, kept by the add-on `docs-text`: nothing to extract
                with pg_docs.conn() as db:
                    text = pg_docs.stored_text(db, m.group(1), m.group(2))
            except Exception:  # noqa: BLE001 — a doc that cannot be read only ranks nothing
                text = None
        else:
            text = _read_doc_state(path, budget=budget)[0]
        if text:
            texts.append(text)
    return texts


CONTRACT_CONTROLLERS, CONTRACT_PER_CONTROLLER = 3, 8


def _contracts_by_meaning(q: str, allowed: set[str] | None, view) -> str | None:
    """contracts_search when no route holds every word: agents ask in people's words ("roadworthy
    certificate") and routes use code names (`inspection-certificates`). The controllers that best match
    the words, by name and by the names the best docs use (bin/code_search.py), stand in for the words;
    their routes are shown with a note. None when no controller matches."""
    import code_search  # noqa: PLC0415
    idx = pg_backend._cached("code_search", code_search.build_index)
    scope = None if _full(allowed) else set(allowed)
    seeds = code_search.doc_seeds(idx, _doc_texts(q, allowed), scope)
    names: list[str] = []
    for _, r in code_search.rank(idx, q, scope, seeds):
        label = r["label"].strip().removesuffix(".php")
        if r["type"] in ("controller", "class", "file") and label.endswith("Controller") and label not in names:
            names.append(label)
            if len(names) >= CONTRACT_CONTROLLERS:
                break
    parts = []
    for n in names:
        out = _index(contracts.contracts_search, n, None, CONTRACT_PER_CONTROLLER, None, view)
        if out != contracts.NO_MATCH:
            parts.append(f"### {n}\n{out}")
    if not parts:
        return None
    return (f"(no route holds every word of '{q}'; the routes of the controllers that best match these "
            "words by name and by the project docs:)\n\n" + "\n\n".join(parts))


def _int_arg(args: dict, key: str, default: int) -> int:
    try:
        return int(args.get(key, default))
    except (TypeError, ValueError):
        raise ToolError(f"'{key}' must be a number") from None


def _search_code_pg(args: dict, allowed: set[str] | None) -> str:
    """search_code in Postgres mode: symbols ranked by the question's words (bin/code_search.py), not
    graphify's walk from every word. A session scope that finds nothing widens to everything allowed."""
    import code_search  # noqa: PLC0415
    projects, label, auto = scope_projects(args, allowed)
    idx = pg_backend._cached("code_search", code_search.build_index)
    names = sorted({r["project"] for r in idx["rows"]})
    roots = code_roots(names)
    docs = _doc_texts(args["q"], allowed)
    with _Job(GRAPH_JOBS, "graph"), pg_backend.conn() as db:
        build = pg_backend.graph_build()
        import code_guard  # noqa: PLC0415
        functions = _int_arg(args, "functions", code_search.FUNCTIONS)
        try:
            code_guard.check("search: function bodies")
        except code_guard.Refused:
            functions = 0      # no source access, or the quota used up: the symbols and the graph stay
        more = {"docs": docs, "functions": functions, "seen": lambda r: note_source(r["project"], r["src"], r["line"]),
                "visible": None if _full(allowed) else set(allowed),
                "contract_edges": access.KEEP_CONTRACTS and access.contracts_open(),
                "budget": 4 * max(300, min(int(args.get("budget") or PG_CODE_BUDGET), CODE_BUDGET_MAX))}
        out = code_search.search(db, build, idx, args["q"], projects, roots, **more)
        if out is None and auto:
            wide = None if _full(allowed) else set(allowed)
            out = code_search.search(db, build, idx, args["q"], wide, roots, **more)
            label = "all" if wide is None else ", ".join(sorted(wide))
    if out:
        code_guard.charge(_bodies(out))
    return f"[projects: {label}]\n\n" + (out or "(no symbol matches these words: try other words, "
                                          "or code_grep for exact text)")


_BODY_HEAD = re.compile(r"^\S.*  (\S+):(\d+)-(\d+)$")


def _bodies(out: str) -> dict[str, int]:
    """The function bodies a code search answer printed: {file: lines}."""
    files: dict[str, int] = {}
    lines = out.splitlines()
    for i, line in enumerate(lines[:-1]):
        m = _BODY_HEAD.match(line)
        if m and lines[i + 1] == "```":
            n = next((j for j in range(i + 2, len(lines)) if lines[j] == "```"), len(lines)) - (i + 2)
            files[m.group(1)] = files.get(m.group(1), 0) + n
    return files


def _explain(args: dict, allowed: set[str] | None) -> str:
    """graph_explain. A plugin may read the symbol as another one and add to the answer (the paid add-on
    `datadict`: a table node shows its meaning, a business term is read as the table it stands for)."""
    asked, note = _plugin_question("graph_explain", args, allowed)
    symbol = asked["symbol"]
    out = graph_call(["graphify", "explain", symbol], args, allowed, symbol)
    return note + _plugin_answer("graph_explain", args, allowed, out)


def _plugin_problems(allowed: set[str] | None) -> list[dict] | None:
    """More `problems` entries from the active plugins (the paid add-on `datadict`), or None."""
    import plugins
    rows = None
    for mod in plugins.hooks("problems"):
        rows = (rows or []) + list(mod.problems(allowed, sys.modules[__name__]))
    return rows


def _docs_skipped(args: dict, allowed: set[str] | None) -> str | None:
    """A note when every project named in `project` is code-only: `both` then searches the code only.
    None when there are docs to search, or when the name is unknown (the code half refuses it)."""
    want = (args.get("project") or "").strip()
    if args.get("scope") or not want or want.lower() == "all":
        return None
    names = [n.strip() for n in want.split(",") if n.strip()]
    if any(n not in PROJECTS or (allowed is not None and n not in allowed) for n in names):
        return None
    if any(n in DOC_PROJECTS for n in names):
        return None
    return f"(no docs indexed for: {', '.join(names)}; only the code was searched)"


SEARCH_LIMIT_MAX = 50
SEARCH_PAGE_MAX = 500   # the longest search answer (two halves of MAX_OUT) in pages of PAGE_MIN


def search(args: dict, allowed: set[str] | None = None) -> str:
    """The one search entry point. `domain` decides which halves run; `both` labels each section.
    `limit` (docs hits) is held to 1..SEARCH_LIMIT_MAX: it sizes the qmd query."""
    if args.get("limit") is not None:
        args = {**args, "limit": max(1, min(int(args["limit"]), SEARCH_LIMIT_MAX))}
    domain = args.get("domain", "both")
    skipped = _docs_skipped(args, allowed) if domain == "both" else None
    if domain == "both" and _search_brief(args):
        import surface  # noqa: PLC0415
        if surface.by_content() and surface.served(allowed) == surface.DOCS:
            domain = "docs"       # no code to search: no empty code half in a brief answer
    if domain == "docs":
        return _inert(search_docs(args, allowed))
    if domain == "code":
        return _inert(search_code(args, allowed))
    if skipped:
        return f"=== docs ===\n{skipped}\n\n=== code ===\n{_inert(search_code(args, allowed))}"
    # The halves are independent subprocesses (qmd, graphify): run them side by side, not in turn.
    with ThreadPoolExecutor(max_workers=2) as pool:
        # each half runs in a copy of this context: a run_code program's slot deadline goes along
        docs = pool.submit(contextvars.copy_context().run, search_docs, args, allowed)
        code = pool.submit(contextvars.copy_context().run, search_code, args, allowed)
        d, c = _inert(docs.result()), _inert(code.result())   # a quoted `=== code ===` is not a section
        if any(line.startswith(docs_grade.REFUSED_MARK) for line in d.splitlines()[:4]):
            # no document answers it: the code half comes first, so a weak docs half is not read as
            # "nothing found" (an A/B run with Haiku went to Grep after such answers, 2026-12-02)
            return f"=== code ===\n{c}\n\n=== docs (no document answers this well; nearest hits) ===\n{d}"
        return f"=== docs ===\n{d}\n\n=== code ===\n{c}"


def graph_for(allowed: set[str] | None) -> str:
    """The graph file this caller may query (bin/access.py builds and caches filtered copies)."""
    if _full(allowed):
        return GRAPH
    try:
        # No `known` projects: a limited caller gets a filtered copy even when it lists every project.
        return access.graph_for(set(allowed), ())
    except access.Denied as e:
        raise ToolError(str(e)) from None


def _graph_arg() -> str:
    """What the graph worker gets as `--graph`: the published build in Postgres mode
    (bin/pg_backend.py), else the main graph.json."""
    return pg_backend.GRAPH if pg_backend.on() else GRAPH


def _graph_ready() -> bool:
    """Is there a graph to ask? In Postgres mode the worker itself says when no build is published."""
    return pg_backend.on() or os.path.exists(GRAPH)


DOC_READ_MAX = 20_000_000   # characters of one document docs_get reads before it cuts a part (the answer is still MAX_OUT)


# The four docs_get settings are per project (bin/tuning.py); their server value is the Settings page's
# (bin/settings.py). `project` None: the server value.
def _docs_whole_chars(project: str | None = None) -> int:
    """KI_DOCS_WHOLE_CHARS (setting `docs_whole_chars`): docs_get gives a document of up to this many
    characters whole; a longer one as an outline and its first lines. 0: always whole (before 2026-12-22)."""
    return int(tuning.value("docs_whole_chars", project))


def _docs_read_lines(project: str | None = None) -> int:
    """KI_DOCS_READ_LINES (setting `docs_read_lines`): the lines a docs_get with `line` and no `lines` reads."""
    return max(1, int(tuning.value("docs_read_lines", project)))


def _docs_hit_section(project: str | None = None) -> bool:
    """KI_DOCS_HIT_SECTION (setting `docs_hit_section`): a docs search hit names its section and line."""
    return tuning.value("docs_hit_section", project) == "on"


def _docs_part_chars(project: str | None = None) -> int:
    """KI_DOCS_PART_CHARS (setting `docs_part_chars`): a section, or lines read without `lines`, stop at
    this many characters (at a line end, one line at least). 0: no budget."""
    return int(tuning.value("docs_part_chars", project))


def _budget_end(lines: list[str], start: int, end: int, budget: int) -> int:
    """The last line from `start` up to `end` that keeps lines start.. within `budget` characters."""
    if budget <= 0:
        return end
    size = 0
    for n in range(start, end + 1):
        size += len(lines[n - 1]) + len(str(n)) + 3
        if size > budget and n > start:
            return n - 1
    return end


_DOC_RANGE = re.compile(r"^(.+?):(\d+)(?:[-:](\d+))?$")      # a short name has no extension
_NUMBERED_LINE = re.compile(r"^(\d+): ?(.*)$", re.S)


def _doc_range(path: str, args: dict) -> tuple[str, dict]:
    """A path with its line as the hits write it (`x.md:120`, `x.md:120-160`, qmd's `x.md:120:40`): the
    plain path, and `line` / `lines` from it unless the call gave them."""
    m = _DOC_RANGE.match(path.strip())
    if not m:
        return path, args
    start = int(m.group(2))
    extra = {"line": args.get("line") or start}
    if m.group(3) and not args.get("lines"):
        end = int(m.group(3))
        extra["lines"] = end - start + 1 if path.strip()[m.end(2)] == "-" else end
    return m.group(1), {**args, **extra}


def _doc_body(out: str) -> tuple[str, list[str]] | None:
    """(header, lines) of a docs answer `header\\n---\\n\\n1: text...` (qmd get, the add-on docs-text)."""
    head, sep, body = out.partition("\n---\n\n")
    if not sep:
        return None
    rows = body.split("\n")
    lines = []
    for row in rows:
        m = _NUMBERED_LINE.match(row)
        if m is None:      # not numbered: keep the text as it is (a wrapped line of qmd's answer)
            if not lines:
                return None
            lines[-1] += "\n" + row
            continue
        lines.append(m.group(2))
    return head, lines


def _doc_part(head: str, lines: list[str], path: str, args: dict, project: str | None = None) -> str:
    """The part of a document a docs_get asks for (see the tool's description): a line range, a section,
    the whole text, or by default the whole text when it is short and an outline when it is long."""
    import doc_parts  # noqa: PLC0415
    total = len(lines)
    head = head.rstrip()
    if args.get("whole"):
        return f"{head}\n---\n\n{doc_parts.numbered(lines, 1, total)}"
    if args.get("section"):
        heads = doc_parts.headings(lines)
        found = doc_parts.find_section(lines, str(args["section"]), heads)
        if found is None:
            return (f"{head}\n---\n\n(no section {str(args['section'])!r} in this document; its headings, "
                    f"line: heading:)\n{doc_parts.outline(lines, heads)}")
        names, first, last = found
        end = _budget_end(lines, first, min(last, first + READ_MAX - 1), _docs_part_chars(project))
        more = f"\n... (more below: line {end + 1}; the section ends at line {last})" if end < last else ""
        return (f"{head}\nsection: {doc_parts.shown_path(names)}, lines {first}-{end} of {total}\n---\n\n"
                f"{doc_parts.numbered(lines, first, end)}{more}")
    if args.get("line") or args.get("lines"):
        start = min(max(1, int(args.get("line") or 1)), max(1, total))
        count = max(1, min(int(args.get("lines") or _docs_read_lines(project)), READ_MAX))
        end = min(total, start + count - 1)
        if not args.get("lines"):     # lines asked for are read as asked; a default read keeps the budget
            end = _budget_end(lines, start, end, _docs_part_chars(project))
        more = f"\n... (more below: line {end + 1})" if end < total else ""
        return (f"{head}\nlines {start}-{end} of {total}\n---\n\n{doc_parts.numbered(lines, start, end)}{more}")
    limit = _docs_whole_chars(project)
    size = sum(len(x) + 1 for x in lines)
    if limit <= 0 or size <= limit:
        return f"{head}\n---\n\n{doc_parts.numbered(lines, 1, total)}"
    heads = doc_parts.headings(lines)
    return (f"{head}\n---\n\n[a long document: {total} lines, {size:,} characters. Below: its headings and "
            f"first lines. Read a part: docs_get with line=N lines=M, or section=\"<a heading>\"; the "
            f"whole text: whole=true]\n\nheadings (line: heading):\n{doc_parts.outline(lines, heads)}\n\n"
            f"first lines:\n{doc_parts.head_lines(lines)}")


def docs_get(path: str, allowed: set[str] | None = None, args: dict | None = None) -> str:
    """One document by its path or id, or a part of it (`args`: line, lines, section, whole; see the tool's
    description). The answer is read up to MAX_OUT characters (the process is stopped there). A limited
    caller: a `qmd://` path of a project it may not see is refused before qmd runs; a fuzzy id or partial
    path is checked on the path qmd resolved."""
    path, args = _doc_range(path, dict(args or {}))
    if not path.strip().startswith(("qmd:", "/", "~", "#", ".")):     # a name, as a brief answer prints it
        import doc_names  # noqa: PLC0415
        try:
            path = doc_names.names(allowed).resolve(path) or path
        except doc_names.Ambiguous as e:
            return f"({e})"
    if allowed is not None and path.strip().startswith("qmd://") and not access.doc_allowed(path, allowed):
        return "(document not found in your projects)"
    if pg_docs.enabled():   # the same text as `qmd get`, from the docs tables
        try:
            with pg_docs.conn() as db:
                out = pg_docs.get(db, path, KI, None if allowed is None else
                                  lambda p: access.doc_allowed(p, allowed))[:DOC_READ_MAX] or "(no results)"
        except Exception as e:  # noqa: BLE001
            out = f"(error: {_short_reason('docs_get', e)})"
    else:
        out = run(["qmd", "get", path], cwd=KI, timeout=TIMEOUT_DOCS, limit=DOC_READ_MAX)
    # qmd resolves ids and partial paths fuzzily, so check the resolved path in the answer's first
    # line, not the argument. Same answer for "missing" and "not allowed": no existence leak.
    if allowed is not None and not access.doc_allowed(out.lstrip().split("\n", 1)[0], allowed):
        return "(document not found in your projects)"
    if out.lstrip().startswith("qmd://"):
        _note_doc(out.lstrip().split()[0])
    hit = _DOC_HIT.match(out.lstrip().split("\n", 1)[0].split()[0] + ":1") if out.strip() else None
    project = tuning.project_of_collection(hit.group(1)) if hit else None
    if "the server keeps no document text" in out:
        # no text in the index: read the file where it lives (docs folder, project map, code folder)
        m = _DOC_HIT.match(out.lstrip().split()[0] + ":1")
        path = _doc_file(m.group(1), m.group(2)) if m else None
        if not path:
            return out[:MAX_OUT]
        budget = _ExtractBudget(projects=[project] if project else ())
        text, why = _read_doc_state(path, DOC_READ_MAX, budget=budget)
        title = re.search(r"(?m)^Title: .*$", out)
        head = (f"{out.lstrip().split()[0]}\n{title.group(0) + chr(10) if title else ''}"
                f"File: {_doc_shown(m.group(1), m.group(2), path)}")
        if text:
            rows = text.split("\n")
            if len(rows) > 1 and rows[-1] == "":
                rows.pop()
            return _doc_part(head, rows, path, args, project)[:MAX_OUT]
        if why == "scan":
            return f"{head}\n---\n\n{SCAN_NOTE}"
        if why == "timeout":
            return (f"{head}\n---\n\n(the text could not be extracted within {budget.seconds:g} s "
                    f"(KI_DOCS_EXTRACT_BUDGET); open the file itself)")
        return out[:MAX_OUT]
    parsed = _doc_body(out.strip()) if out.lstrip().startswith("qmd://") else None
    if parsed is None:
        return out[:MAX_OUT]
    return _doc_part(parsed[0], parsed[1], path, args, project)[:MAX_OUT]


# --- docs_grep: every document whose text matches a pattern (bin/docs_grep.py has the why) ----------------
# Files whose text docs_get extracts (bin/extract); any other document file is read as it is.
_DOCS_EXTRACTED = EXTRACTED_FORMATS + SCAN_FORMATS


def _docs_walk(name: str) -> list[dict]:
    """File mode: the documents of a project as the build stages them, with the qmd path the doc index
    gives each one: the docs folder (Markdown and every format a parser claims), the project map, the
    documents of the code folders. The secrets and the folders the build skips are left out."""
    import parsers  # noqa: PLC0415
    import project_files  # noqa: PLC0415
    block = next((b for b in _project_blocks() if b.get("name") == name), None) or {}
    claimed = set(parsers.registry()) | {".md"}
    roots: list[tuple[str, str, tuple]] = []
    if isinstance(block.get("docs"), str) and block["docs"]:
        roots.append(("", block["docs"], tuple(claimed)))
    roots.append(("ki-map/", os.path.join(KI, "map", name), (".md",)))
    code = block.get("code")
    for i, c in enumerate([code] if isinstance(code, str) else list(code or []), 1):
        docs = block.get("docs")
        if isinstance(c, str) and c and not (isinstance(docs, str) and docs and
                                             (docs == c or docs.startswith(c.rstrip("/") + "/"))):
            roots.append((f"ki-in-code/{i}-{os.path.basename(c.rstrip('/'))}/", c, DOC_FORMATS))
    skip = {"node_modules", "vendor", ".git", "dist", "build"}
    out = []
    for prefix, root, exts in roots:
        if not os.path.isdir(root):
            continue
        base = os.path.realpath(root)
        for d, subs, files in os.walk(base):
            subs[:] = sorted(x for x in subs if x not in skip and not (prefix and x in project_files.EXCLUDE_NAMES))
            for f in files:
                full = os.path.join(d, f)
                rel = os.path.relpath(full, base)
                if not f.lower().endswith(exts) or os.path.islink(full) or project_files.secret(rel.split(os.sep)):
                    continue
                staged = prefix + (rel if f.lower().endswith(".md") else rel + ".md")
                try:
                    path = pg_docs.handelize(staged)
                except ValueError:
                    continue
                out.append({"coll": f"{COLLECTION}-{name}", "path": path, "file": full, "title": None,
                            "id": None, "stored": False})
    return out


def _docs_listed(names: list[str]) -> list[dict]:
    """The indexed documents of these projects: the docs tables in Postgres mode, else the files."""
    if not pg_docs.enabled():
        return [d for n in names for d in _docs_walk(n)]
    colls = [f"{COLLECTION}-{n}" for n in names]
    with pg_docs.conn() as db:
        rows = db.execute("SELECT d.id, d.collection, d.path, d.title, c.doc <> '' FROM doc_documents d "
                          "JOIN doc_content c ON c.hash = d.hash WHERE d.active AND d.collection = ANY(%s)",
                          (colls,)).fetchall()
    keep = pg_docs.keep_text()
    return [{"coll": c, "path": p, "file": None, "title": t, "id": i, "stored": bool(s) and keep}
            for i, c, p, t, s in rows]


def _docs_grep_lines(d: dict) -> list[str] | None:
    """The lines of a document docs_grep just searched, numbered as its answer numbers them."""
    if d["stored"]:
        with pg_docs.conn() as db:
            row = db.execute("SELECT c.doc FROM doc_documents d JOIN doc_content c ON c.hash = d.hash WHERE d.id = %s",
                             (d["id"],)).fetchone()
        return row[0].split("\n") if row else None
    if d.get("text") is not None:
        return d["text"].split("\n")
    try:
        with open(d["file"], encoding="utf-8", errors="replace", newline="\n") as f:
            return f.read(20_000_000).split("\n")
    except (OSError, TypeError):
        return None


def docs_grep(args: dict, allowed: set[str] | None) -> str:
    """Every document of the caller's projects whose text matches `pattern`: the count, then one line per
    document (or its matching lines), complete and sorted by path. The text is the stored text of the
    add-on `docs-text`, else the file on this server as docs_get reads it; a document with neither is
    counted apart and named at the end."""
    import doc_names  # noqa: PLC0415
    import docs_grep as dg  # noqa: PLC0415
    import pg_code  # noqa: PLC0415
    pattern = str(args.get("pattern") or "")
    if not pattern or len(pattern) > 500:
        raise ToolError("docs_grep: 'pattern' must be 1-500 characters")
    projects, label, _ = scope_projects({**args, "project": args.get("project") or "all"}, allowed)
    names = sorted(PROJECTS) if projects is None else sorted(projects)
    ignore_case = bool(args.get("ignore_case"))
    fold = dg.fold_default(names) if args.get("fold") is None else bool(args.get("fold"))
    lines_mode = bool(args.get("lines"))
    around = int(args.get("context") or 0) if lines_mode else 0     # only from bin/grep_tool.py
    per_doc = max(1, min(int(args.get("limit") or dg.lines_per_doc(names)), dg.LINES_MAX))
    brief = docs_brief(args, names)
    asked = _asked_docs("docs_grep", args["docs"], allowed) if args.get("docs") is not None else None
    if asked is not None:      # the listed documents, wherever they are among the caller's projects
        names = sorted(PROJECTS) if allowed is None else sorted(set(PROJECTS) & set(allowed))
    chars = dg.line_chars(names) if asked is None else dg.CHECK_CHARS
    rx = dg.fold_diacritics(pattern) if fold else pattern
    try:
        dg.check_pattern(rx, ignore_case)
    except dg.BadPattern as e:
        raise ToolError(f"docs_grep: bad pattern: {e}") from None
    glob = _grep_glob(args)
    deadline = time.monotonic() + dg.timeout_seconds(names)
    with _Job(DOCS_JOBS, "docs"):
        docs = _docs_listed(names)
        docs = [d for d in docs if allowed is None or access.doc_allowed(f"qmd://{d['coll']}/{d['path']}", allowed)]
        if asked is not None:
            uris = {uri for _name, uri, _why in asked}
            docs = [d for d in docs if f"qmd://{d['coll']}/{d['path']}" in uris]
        elif glob:
            docs = doc_names.narrow(docs, glob, str(args.get("glob") or args.get("path")))
        docs.sort(key=lambda d: (d["coll"], pg_code.sort_key(d["path"])))
        found: dict[int, list] = {}            # index in docs -> [(line, text)]
        holes: dict[str, list[str]] = {}
        stored = [k for k, d in enumerate(docs) if d["stored"]]
        if stored:
            try:
                with pg_docs.conn() as db:
                    got = dg.grep_stored(db, [docs[k]["id"] for k in stored], rx, ignore_case, deadline, chars)
            except dg.BadPattern as e:
                raise ToolError(f"docs_grep: bad pattern: {e}") from None
            if got is None:
                holes.setdefault(dg.LATE, []).extend(stored)
            else:
                by_id = {docs[k]["id"]: k for k in stored}
                found.update({by_id[i]: v for i, v in got.items()})
        on_disk: dict[str, int] = {}
        for k, d in enumerate(docs):
            if d["stored"]:
                continue
            path = d["file"] or _doc_file(d["coll"], d["path"])
            if not path:
                holes.setdefault(dg.MISSING, []).append(k)
            elif path.lower().endswith(_DOCS_EXTRACTED):
                text, why = dg.text_layer(path, deadline)
                rows = dg.grep_text(text, rx, ignore_case, deadline, chars) if text is not None else None
                if text is not None and rows is None:
                    why = dg.LATE
                if why:
                    holes.setdefault(why, []).append(k)
                elif rows:
                    found[k] = rows
                d["text"] = text
            else:
                on_disk[path] = k
                d["file"] = path
        if on_disk:
            got, late = dg.grep_files(list(on_disk), rx, ignore_case, deadline, chars)
            found.update({on_disk[f]: v for f, v in got.items() if f in on_disk})
            if late:
                holes.setdefault(dg.LATE, []).extend(on_disk[f] for f in late)
    if docs and len(holes.get(dg.MISSING, [])) == len(docs):
        return (f"[projects: {label}]\n\n(no document text on this server: the document files are not here and the "
                "add-on `docs-text` is off, so nothing can be searched. To keep the text in the index: "
                "ki addon install docs-text, then ki build)")
    if asked is not None:
        return f"[projects: {label}]\n\n" + _checked_docs(
            asked, docs, found, holes, max(1, min(int(args.get("limit") or 1), dg.LINES_MAX)))
    short = doc_names.names(allowed).short if brief else None
    for k in found if short is None else ():   # titles of the matches (file mode reads them from the text)
        d = docs[k]
        if d["title"] is None:
            text = d.get("text")
            if text is None:
                text = _read_doc(d["file"], 20_000) or ""
            d["title"] = pg_docs.extract_title(text, d["path"])
    missing = sum(len(v) for v in holes.values())
    total_lines = sum(len(v) for v in found.values())
    rows = [dg.summary(len(found), len(docs) - missing, {r: v for r, v in holes.items()}, lines_mode,
                       total_lines, per_doc, brief)]
    for k in sorted(found):
        d, hits = docs[k], found[k]
        uri = f"qmd://{d['coll']}/{d['path']}"
        n = len(hits)
        shown = short(d["coll"], d["path"]) if short else uri
        if not lines_mode:
            _note_doc(uri)
            rows.append(f"{shown} ({n})" if short else f"{uri}  {n} line{'s' if n != 1 else ''}  \"{d['title']}\"")
            continue
        more = f", {n - per_doc} more not shown (raise 'limit', up to {dg.LINES_MAX})" if n > per_doc else ""
        rows.append(f"{shown}: {n} line{'s' if n != 1 else ''}{more}")
        if around and (full := _docs_grep_lines(d)) is not None:
            import grep_tool as gt  # noqa: PLC0415
            at, last = dict(hits[:per_doc]), None
            for line, hit, text in gt.windows(full, list(at), around):
                if last is not None and line > last + 1:
                    rows.append("  --")
                last = line
                _note_doc(uri, line)
                rows.append(f"  L{line}: {at[line]}" if hit else f"  L{line}- {text.strip()[:chars]}")
            continue
        for line, text in hits[:per_doc]:
            _note_doc(uri, line)
            rows.append(f"  L{line}: {text}")
    if holes:
        rows.append("")
        rows.append(f"Not searchable ({missing}):")
        for why in sorted(holes):
            rows += [f"{why}: " + (short(docs[k]["coll"], docs[k]["path"]) if short else
                                   f"qmd://{docs[k]['coll']}/{docs[k]['path']}") for k in sorted(holes[why])]
    return f"[projects: {label}]\n\n" + "\n".join(rows)


def _asked_docs(tool: str, wanted, allowed: set[str] | None) -> list[tuple[str, str | None, str]]:
    """The document names a call lists in `docs` -> [(the name as written, its qmd path or None, why not)],
    each document once."""
    import doc_names  # noqa: PLC0415
    import docs_grep as dg  # noqa: PLC0415
    if not isinstance(wanted, list) or not 1 <= len(wanted) <= dg.CHECK_MAX \
            or not all(isinstance(x, str) and 0 < len(x) <= 500 for x in wanted):
        raise ToolError(f"{tool}: 'docs' is a list of 1-{dg.CHECK_MAX} document names")
    table = doc_names.names(allowed)
    out: list[tuple[str, str | None, str]] = []
    seen: set[str] = set()
    for name in wanted:
        name = " ".join(name.split())
        why = ""
        try:
            uri = table.resolve(name)
            why = "" if uri else "no document of this name"
        except doc_names.Ambiguous as e:
            uri, why = None, str(e)
        key = uri or name
        if key not in seen:
            seen.add(key)
            out.append((name, uri, why))
    return out


def _checked_docs(asked: list, docs: list[dict], found: dict[int, list], holes: dict[str, list], per_doc: int) -> str:
    """The answer of docs_grep with `docs`: one line per listed document, in the order asked."""
    import doc_names  # noqa: PLC0415
    import docs_grep as dg  # noqa: PLC0415
    at = {f"qmd://{d['coll']}/{d['path']}": k for k, d in enumerate(docs)}
    not_read = {k: why for why, ks in holes.items() for k in ks}
    rows, matched, unread, unknown = [], 0, 0, 0
    for name, uri, why in asked:
        k = at.get(uri) if uri else None
        if k is None:
            unknown += 1
            rows.append(f"- {json.dumps(name, ensure_ascii=False)}: {why or 'no document of this name'}")
            continue
        shown = doc_names.bare(docs[k]["path"]).rsplit("/", 1)[-1] if uri == name else name
        if k in not_read:
            unread += 1
            rows.append(f"- {shown}: not searched ({not_read[k]})")
            continue
        hits = found.get(k)
        if not hits:
            _note_doc(uri)
            rows.append(f"- {shown}: no match")
            continue
        matched += 1
        for line, _text in hits[:per_doc]:
            _note_doc(uri, line)
        rest = [str(line) for line, _t in hits[per_doc:]]
        more = f"  (also L{', L'.join(rest[:5])}{f' and {len(rest) - 5} more' if len(rest) > 5 else ''})" if rest else ""
        rows.append(f"- {shown}: " + " | ".join(f"L{line}: {text}" for line, text in hits[:per_doc]) + more)
    return "\n".join([dg.check_summary(len(asked), matched, unread, unknown), *rows])


# --- what leaves the server: one pass over every tool answer (2026-12-17) -------------------------------
# The answers carry text of the indexed projects as it was written: code, comments, documents, commit
# authors. Three things are done to it in one place (_dispatch for a tool, _call_tool for a batch or a
# program), before the answer is cut into pages or kept behind a cursor:
#   1. strip_invisible: characters a person does not see and a model reads (zero-width, bidi controls, tag
#      characters). They are how a hidden instruction rides in a comment or a pasted support mail.
#   2. redact_secrets: what has the form of a private key or of a well-known token. By form only, no guess
#      from randomness: a password typed as plain text stays. The file names of secrets are left out
#      earlier (bin/project_files.py); this catches the key pasted into an ordinary file.
#   3. _inert (in _dispatch and search): a line of indexed text that looks like a line the server writes
#      (`[projects: ...]`, `[page 2 of 5 ...]`, `=== [1] tool ... ===`, `[run_code: ...]`) gets `| ` in
#      front, so an agent can tell the server's own lines from quoted text.
_INVISIBLE = re.compile(
    "[\u00ad\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164"
    "\ufeff\uffa0\ufff9-\ufffb\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e007f]")
REDACTED = "[redacted: looks like a secret]"
_PEM_KIND = r"(?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
_SECRETS = (
    # a private key: BEGIN to END; when the END is outside what was read, the BEGIN line and the base64
    # lines under it (a `code_read` answer writes `12| ` before each line)
    re.compile(r"-----BEGIN " + _PEM_KIND + r"(?:[\s\S]{0,20000}?-----END " + _PEM_KIND
               + r"|[^\n]*(?:\n[ \t]*(?:\d+\| ?)?[A-Za-z0-9+/=]{16,}[ \t]*(?=\n|\Z))*)"),
    re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"),                 # AWS access key id
    re.compile(r"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{36,}(?![A-Za-z0-9_])"),              # GitHub tokens
    re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{22,}"),
    re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}"),                             # Slack
    # `sk-…` of 20 characters or more with a digit and a capital in it: an API key, not a CSS class
    re.compile(r"(?<![A-Za-z0-9_-])sk-(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Z])[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_])[sr]k_live_[A-Za-z0-9]{16,}"),                             # Stripe live keys
    re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])"),                 # Google API key
)
# three base64url parts that start like a JSON header, only right after a name that says "credential"
_JWT = re.compile(r"(?i)((?:token|secret|key|jwt|bearer|auth\w*|passw\w*|pwd|cookie|session)\w*[\"']?\s*"
                  r"(?:=>|[:=])?\s*[\"']?)(eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})")
_STRUCT = re.compile(r"\[projects?: |\[(?:docs_)?grep: |\[page \d+ of \d+|\(no page \d+: the answer has|=== .* ===\s*$|"
                     r"\[run_code: \d+ ki\(\) call")
_HEAD_NOTE = "[alias expansion: "


def strip_invisible(text: str) -> str:
    """`text` without the characters nobody sees: zero-width and joiner characters, bidi controls, the
    tag block U+E0000-E007F, invisible fillers. A zero-width joiner inside an emoji goes too: the emoji
    then shows as its parts, which is the lesser harm."""
    return _INVISIBLE.sub("", text) if _INVISIBLE.search(text) else text


def redact_secrets(text: str) -> str:
    """`text` with private-key blocks and well-known token formats replaced by REDACTED."""
    if "-----BEGIN " in text:
        text = _SECRETS[0].sub(REDACTED, text)
    for rx in _SECRETS[1:]:
        text = rx.sub(REDACTED, text)
    if "eyJ" in text:
        text = _JWT.sub(lambda m: m.group(1) + REDACTED, text)
    return text


def clean_answer(text: str) -> str:
    """The pass every answer goes through before it leaves the server (see the note above)."""
    return redact_secrets(strip_invisible(text))


def _inert(text: str) -> str:
    """`text` of one tool with `| ` before every line that reads like a line of the server. The tool's own
    `[projects: ...]` line stays: the first one, when nothing but an alias note stands above it."""
    if "[" not in text and "===" not in text:
        return text
    lines = text.split("\n")
    head_free = True
    for i, ln in enumerate(lines):
        if not ln.strip() or (head_free and ln.startswith(_HEAD_NOTE)):
            continue
        if _STRUCT.match(ln):
            if head_free and ln.startswith("[project"):
                head_free = False
                continue
            lines[i] = "| " + ln
        head_free = False
    return "\n".join(lines)


# Arguments that end up in a subprocess argv: a leading dash would read as a CLI option.
_ARGV_ARGS = {"q", "query", "question", "symbol", "from", "to", "path", "service", "project"}


def _no_options(name: str, args: dict) -> None:
    for key in _ARGV_ARGS & args.keys():
        v = args[key]
        if isinstance(v, str) and v.lstrip().startswith("-"):
            raise ToolError(f"{name}: '{key}' must not start with '-'")


def _contract_view(allowed: set[str] | None) -> set[str] | None:
    """The projects whose contracts this caller sees: None = every contract (a local session, or the
    setting `contracts: all`), else the caller's own projects (`contracts: own`, bin/settings.py)."""
    if allowed is None or access.contracts_open():
        return None
    return set(allowed)


def _index(fn, *a):
    """Run a contracts.py query; a missing index is the caller-visible 'not built yet'."""
    try:
        return fn(*a)
    except contracts.NotBuilt as e:
        raise ToolError(str(e)) from None
    except ValueError as e:
        raise ToolError(str(e)) from None


# A local server (ki-mcp, ki-api) sets this to count its calls; ki-http counts its own (with the user).
LOCAL_USAGE = None


def call_tool(name: str, args: dict, allowed: set[str] | None = None, caller: str | None = None,
              nested: bool = False) -> str:
    """Count the call when this process is a local server, then run it (see _call_tool).
    `nested`: a call from inside run_code or batch."""
    if LOCAL_USAGE is None or caller is not None:
        return _call_tool(name, args, allowed, caller, nested)
    start, ok = time.monotonic(), False
    try:
        out = _call_tool(name, args, allowed, caller, nested)
        ok = True
        return out
    finally:
        LOCAL_USAGE.record(name, "local", dict(args or {}), ok, time.monotonic() - start)


def _call_tool(name: str, args: dict, allowed: set[str] | None = None, caller: str | None = None,
               nested: bool = False) -> str:
    """Dispatch a validated tool call. Every adapter goes through here — that is the whole point.

    `allowed` = the projects the caller may see; None = everything (local use). `caller` names who
    asks (the shared server's user): a cursor is only valid for the caller and the projects that made it."""
    args = dict(args or {})
    try:
        addons.enabled()
    except OSError:      # the add-on that guards or logs this call may be one of them (bin/addons.py)
        raise ToolError("this server cannot read which add-ons are on, so it answers nothing until its owner repairs "
                        "that: `ki addon list` on the server says what is wrong") from None
    known = known_tool(name)
    if READ_ONLY.get() and writes(name):
        raise ToolError(f"{name}: this key only reads")
    _refresh_projects()
    if (off := switched_off(name)):
        raise ToolError(off)
    if known and not tool_on(name):
        import code_guard  # noqa: PLC0415
        if (owner := plugin_off(name)):
            if owner in addons.enabled() and (why := addons.gate(owner, switching_on=False)):
                raise ToolError(f"unknown tool: {name} ({why})")      # switched on, and the license is missing
            raise ToolError(f"unknown tool: {name} (the '{owner}' add-on is off: ki addon on {owner})")
        if name in DISK_TOOLS and not code_guard.source_allowed():
            raise ToolError(f"{name}: your access to this server has no source code. Ask with search, "
                            "graph_explain, graph_affected or contracts_search instead.")
        if name not in addons.TOOLS:
            raise ToolError(f"unknown tool: {name} (the code is not on this server)")
        raise ToolError(f"unknown tool: {name} (the '{addons.TOOLS[name]}' add-on is off: ki addon install "
                        f"{addons.TOOLS[name]})")
    if known:
        import surface  # noqa: PLC0415
        refused = surface.refusal(name, allowed)
        if refused:       # a tool the caller's projects cannot answer (a code tool over documents only)
            raise ToolError(refused)
    if name == "grep":
        args = grep_tool.normal(args)
    validate(name, args, require=not args.get("cursor"))  # a cursor stands for the original arguments
    led = _LEDGER.get()
    if led is not None:
        if args.get("cursor"):
            led["paged"] = True     # a page of an answer made earlier: no tool runs, nothing is reported
        elif name in ("batch", "run_code"):
            led["wrapped"] = True   # reads only through the tools it calls
        else:
            led["tools"].add(name)
    _no_options(name, args)
    if allowed is not None:
        allowed = _same_grant(allowed)
    try:   # for the server that sends the answer (with_provenance), not for the tool
        provenance_wants(args.pop("provenance", None))
    except ToolError as e:
        raise ToolError(f"{name}: {e}") from None
    page = args.pop("page", None)
    page_given = page is not None
    page = 1 if page is None else page
    if page < 1:
        raise ToolError(f"{name}: 'page' must be 1 or more")
    length = args.pop("page_length", None)
    if length is not None and not PAGE_MIN <= length <= PAGE_MAX:
        raise ToolError(f"{name}: 'page_length' must be {PAGE_MIN}-{PAGE_MAX}")
    cursor = args.pop("cursor", None)
    if name in ("batch", "run_code") and not cursor:
        # each inner call was cleaned in _dispatch; what a program built from the answers is cleaned again
        text = clean_answer(batch(args["calls"], allowed, caller) if name == "batch"
                            else run_code(args["code"], allowed, caller))
        first = paginate(text, page, length)
        if "[page " not in first:
            return first
        return paginate(text, page, length, CURSORS.put(text, name, _cursor_owner(caller, allowed),
                                                        length, page, _ledger_copy(led)))
    if name in UNPAGED:
        return _dispatch(name, args, allowed)
    owner = _cursor_owner(caller, allowed)
    if cursor:   # a cursor alone: the page after the last one served; the size it was cut with
        text, state = CURSORS.get(cursor, name, owner)
        # 2026-12-17: the sources of a later page are the ones the tools reported when the answer was
        # made, kept with the cursor. Before, they were read from the page's text, where a line of a
        # document that looks like `api:app/X.php:10:` became a source with that file's git facts.
        if led is not None and state.get("ledger") is not None:
            led.update(_ledger_copy(state["ledger"]))
        if nested:   # read a page, never move the caller's own cursor
            return paginate(text, page if page_given else state["page"] + 1, state["size"])
        text, size, page = CURSORS.advance(cursor, name, owner, page if page_given else None)
        return paginate(text, page, size, cursor)
    if name in SELF_PAGED:
        if page > SEARCH_PAGE_MAX:
            raise ToolError(f"{name}: 'page' must be 1-{SEARCH_PAGE_MAX}")
        if length and "budget" not in args:  # ~4 characters per token
            args["budget"] = max(300, min(length // 4, CODE_BUDGET_MAX))
        # Every page, with or without a cursor, is cut from the same text: the code half runs with
        # 4x the budget, the docs half with `limit` hits (a caller who asks for 2 documents gets 2).
        # So `page: 2` without the cursor is the cursor's page 2, as page 1's footer promises.
        args = {**args, "_wide": _widened(args)}
    text = _dispatch(name, args, allowed)
    if nested:   # a call from run_code or batch: the whole answer, no cursor of its own
        return _whole(text, page if page_given else None, length)
    first = paginate(text, page, length)
    if "[page " not in first:
        return first
    token = CURSORS.put(text, name, owner, length, page, _ledger_copy(led))
    return paginate(text, page, length, token)


def _ledger_copy(led: dict | None) -> dict | None:
    """What the tools of a call reported, as a copy to keep with a cursor (and to give back from it):
    the rows, the tools and the projects. `paged` is False in it: these are reported sources."""
    if led is None:
        return None
    return {"rows": [dict(r) for r in led["rows"]], "tools": set(led["tools"]), "paged": False,
            "wrapped": bool(led.get("wrapped")), "gap": bool(led.get("gap")),
            "projects": set(led.get("projects", ()))}


def _cursor_owner(caller, allowed: set[str] | None) -> tuple:
    """Who may read a cursor: the caller, its projects, the kind of grant (a list of names or every
    project), the contracts mode, the access to source code and the settings generation. A change of any of
    them (a new grant, source access taken away, a switch of `contracts`, any settings save) makes the old
    cursors "expired" instead of serving text cut under the old policy."""
    import code_guard  # noqa: PLC0415
    gen = getattr(settings, "generation", None)   # missing in a copy without it
    return (caller, frozenset(allowed) if allowed is not None else None,
            isinstance(allowed, AllProjects), access.contract_mode(), code_guard.source_allowed(),
            gen() if callable(gen) else None)


def _whole(text: str, page: int | None, length: int | None) -> str:
    """The answer of a nested call: all of it up to MAX_OUT, or the page asked for without a cursor
    (a program's calls must not push its caller's own cursors out)."""
    if page is not None:
        return paginate(text, page, length)
    if len(text) <= MAX_OUT:
        return text
    return text[:MAX_OUT] + f"\n… (cut at {MAX_OUT} characters: narrow the call)"


class Cursors:
    """Answers kept for their next pages: a random token -> (text, tool, owner, expiry, state, bytes).
    In memory, per process, bounded four ways: at most `cap` answers, `max_bytes` of text in all,
    `per_owner` answers and `owner_bytes` bytes per caller (one caller cannot push the others' answers
    out; under pressure a caller's own oldest answers go first); each lives `ttl`
    seconds. A token works only for the tool, the caller and the projects that made it: another
    caller gets "expired", not someone's answer."""

    def __init__(self, ttl: float, cap: int, max_bytes: int = 64_000_000, per_owner: int = 50,
                 owner_bytes: int | None = None):
        self.ttl, self.cap, self.max_bytes, self.per_owner = ttl, cap, max_bytes, per_owner
        # one caller may hold at most this many bytes, so it cannot use up the budget of the others
        self.owner_bytes = owner_bytes if owner_bytes is not None else max(1, max_bytes // 8)
        self.items: "OrderedDict[str, tuple]" = OrderedDict()
        self.bytes = 0
        self.lock = threading.Lock()

    def put(self, text: str, tool: str, owner: tuple, size: int | None = None, page: int = 1,
            ledger: dict | None = None) -> str | None:
        """-> the token; None when the answer alone is larger than the whole budget (not kept).
        `ledger`: the sources the tools reported for this answer (_ledger_copy), for its later pages."""
        nbytes = len(text.encode("utf-8", "replace"))
        if nbytes > min(self.max_bytes, self.owner_bytes):
            return None
        token = "c_" + secrets.token_urlsafe(12)
        with self.lock:
            self._expire()
            mine = [k for k, v in self.items.items() if v[2] == owner]
            held = sum(self.items[k][5] for k in mine)
            while mine and (len(mine) >= self.per_owner or held + nbytes > self.owner_bytes):
                held -= self.items[mine[0]][5]
                self._drop(mine.pop(0))

            def full() -> bool:
                return bool(self.items) and (len(self.items) >= self.cap
                                             or self.bytes + nbytes > self.max_bytes)
            while mine and full():      # under pressure the caller's own oldest answers go first
                self._drop(mine.pop(0))
            while full():
                self._drop(next(iter(self.items)))
            self.items[token] = (text, tool, owner, time.monotonic() + self.ttl,
                                 {"size": size, "page": page, "ledger": ledger}, nbytes)
            self.bytes += nbytes
        return token

    def get(self, token: str, tool: str, owner: tuple) -> tuple[str, dict]:
        """-> (text, a copy of the state: the page size the answer was cut with, the last page served)."""
        with self.lock:
            hit = self._hit(token, tool, owner)
            return hit[0], dict(hit[4])

    def advance(self, token: str, tool: str, owner: tuple, page: int | None) -> tuple[str, int | None, int]:
        """-> (text, page size, the page to serve). `page` None = the page after the last one served.
        The page moves under the lock, so two calls with one cursor never serve the same page twice."""
        with self.lock:
            hit = self._hit(token, tool, owner)
            state = hit[4]
            state["page"] = state["page"] + 1 if page is None else page
            return hit[0], state["size"], state["page"]

    def _hit(self, token: str, tool: str, owner: tuple) -> tuple:
        self._expire()
        hit = self.items.get(token)
        if not hit or hit[1] != tool or hit[2] != owner:
            raise ToolError("cursor expired or unknown: run the query again (cursors live "
                            f"{int(self.ttl // 60)} minutes)")
        return hit

    def _drop(self, token: str) -> None:
        hit = self.items.pop(token, None)
        if hit:
            self.bytes -= hit[5]

    def _expire(self) -> None:
        now = time.monotonic()
        for k in [k for k, v in self.items.items() if v[3] < now]:
            self._drop(k)


CURSOR_TTL = float(os.environ.get("KI_CURSOR_TTL", "600"))
CURSOR_MAX = int(os.environ.get("KI_CURSOR_MAX", "500"))
CURSOR_BYTES = int(os.environ.get("KI_CURSOR_BYTES", str(64_000_000)))
CURSOR_PER_OWNER = int(os.environ.get("KI_CURSOR_PER_OWNER", "50"))
CURSOR_WIDEN = 4
CURSORS = Cursors(CURSOR_TTL, CURSOR_MAX, CURSOR_BYTES, CURSOR_PER_OWNER)


def paginate(text: str, page: int, size: int | None = None, cursor: str | None = None) -> str:
    """Page `page` of `text`. A leading `[projects: …]` line is repeated on every page; the cut falls on
    a blank line when it can, else on a line end."""
    size = size or PAGE_CHARS
    head = ""
    if text.startswith("[projects:"):
        first, _, rest = text.partition("\n")
        head, text = first + "\n\n", rest.lstrip("\n")
    # docs_grep's count line stands on every page too, with the page it is on: an agent on any page knows
    # the total and whether more follows.
    total = ""
    if text.startswith(("[docs_grep: ", "[grep: ")):
        total, _, text = text.partition("\n")
        total = total[:-1] if total.endswith("]") else total
    pages, rest = [], text
    while rest:
        if total and pages:
            rest = grep_tool.header_above(pages[-1], rest, size // 4) + rest
        if len(rest) <= size:
            pages.append(rest)
            break
        cut = rest.rfind("\n\n", 0, size)
        if cut < size // 3:
            cut = rest.rfind("\n", 0, size)
        if cut < size // 3:
            cut = size
        pages.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n")
    pages = pages or [""]
    if page > len(pages):
        return head + f"(no page {page}: the answer has {len(pages)} page(s))"
    if total:
        where = ("; all on this page" if len(pages) == 1 else
                 f"; page {page} of {len(pages)}, " + ("this page is the end" if page == len(pages)
                                                         else f"more on page {page + 1}"))
        head += total + where + "]\n"
    if len(pages) == 1:
        return head + pages[0]
    nav = f"\n\n[page {page} of {len(pages)}"
    if page < len(pages):
        nav += f" — next: page: {page + 1}"
        nav += f', cursor: "{cursor}" (kept {int(CURSOR_TTL // 60)} min; the cursor alone gives the next page)]' \
            if cursor else " for the rest]"
    else:
        nav += "]"
    return head + pages[page - 1] + nav


def run_code(code: str, allowed: set[str] | None, caller: str | None) -> str:
    """An agent's program in the sandbox (sandbox/runner.mjs): QuickJS in WebAssembly, inside a Node
    process with the permission model on (read access to the sandbox folder only: no child processes,
    no workers, no writes; no network when this Node's permission model covers it, node_walls_network).
    Each ki() call comes back here and runs through
    call_tool with the caller's own rights; run_code and batch cannot be called from inside.
    At most RUN_JOBS programs run at once; each one's output and value are cut at RUN_MAX_VALUE."""
    if len(code) > 20_000:
        raise ToolError("run_code: the program is longer than 20000 characters")
    with _Job(RUN_JOBS, "run_code"):
        msg = _run_sandbox(code, allowed, caller)
    parts = []
    if msg.get("output"):
        parts.append(_cut(str(msg["output"]).rstrip(), "output"))
    if msg.get("error"):
        parts.append(f"(error: {str(msg['error'])[:2000]})")
    value = msg.get("value")
    if value is not None:
        parts.append(_cut(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2),
                          "returned value"))
    parts.append(f"[run_code: {msg.get('calls', 0)} ki() call(s)]")
    return "\n\n".join(parts)


def _cut(text: str, what: str) -> str:
    if len(text) <= RUN_MAX_VALUE:
        return text
    return text[:RUN_MAX_VALUE] + f"\n… (the {what} is cut at {RUN_MAX_VALUE} characters: return less)"


def _run_sandbox(code: str, allowed: set[str] | None, caller: str | None) -> dict:
    """Run the program; -> the runner's last message ({done, output, value, error, calls})."""
    import resource
    import select

    proc = sock = None
    if SANDBOX_SOCKET:  # the sandbox service (sandbox/socket-server.mjs) starts the runner and limits it
        import socket
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(SANDBOX_SOCKET)
        except OSError as e:
            sock.close()
            raise ToolError(f"run_code: the sandbox service at {SANDBOX_SOCKET} does not answer "
                            f"({e.strerror or e})") from None
        rd, wr = sock.makefile("r", encoding="utf-8"), sock.makefile("w", encoding="utf-8")
    else:
        if not os.path.isdir(os.path.join(SANDBOX, "node_modules", "quickjs-emscripten")):
            raise ToolError("run_code: the sandbox is not installed (ki addon install code-mode)")

        if not node_walls_network():
            if os.environ.get("KI_SANDBOX_STRICT", "").strip().lower() in ("1", "true", "yes", "on"):
                raise ToolError("run_code: this server's Node cannot close the network for the sandbox "
                                "(no --allow-net in its permission model) and KI_SANDBOX_STRICT is set: "
                                "use a newer Node, or the sandbox service in a container without network "
                                "(KI_SANDBOX_SOCKET)")
            _warn_once("run_code: this Node's permission model does not cover the network: the sandbox "
                       "process has no files and no child processes, but it is not cut off from the "
                       "network. Use a Node that knows --allow-net, or KI_SANDBOX_SOCKET in a container "
                       "without network (docs/security.md).")

        def limits():  # the Node process itself: CPU seconds, open files, writable memory
            resource.setrlimit(resource.RLIMIT_CPU, (RUN_SECONDS + 10, RUN_SECONDS + 10))
            resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
            if RUN_DATA_MB > 0:
                resource.setrlimit(resource.RLIMIT_DATA, (RUN_DATA_MB << 20, RUN_DATA_MB << 20))

        try:
            proc = subprocess.Popen(
                ["node", "--permission", f"--allow-fs-read={SANDBOX}", os.path.join(SANDBOX, "runner.mjs")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=SANDBOX,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "NODE_OPTIONS": ""}, preexec_fn=limits)
        except OSError as e:  # no `node` on the server's PATH (nvm sets it only in interactive shells)
            raise ToolError(f"run_code: cannot start node ({e.strerror or e})") from None
        rd, wr = proc.stdout, proc.stdin
    # A safety net for a runner that stops answering: the script's own deadline + RUN_SLACK. The
    # time the nested ki() calls take is added to it, because the runner counts that time against
    # the script itself and stops it ("time is up") with its output kept.
    deadline = time.monotonic() + RUN_SECONDS + RUN_SLACK
    token = _WAIT_UNTIL.set(time.monotonic() + RUN_SECONDS)
    try:
        assert rd and wr
        wr.write(json.dumps({"code": code, "deadline_ms": RUN_SECONDS * 1000, "max_output": RUN_MAX_VALUE,
                             "max_calls": RUN_CALLS, "memory_mb": 64}) + "\n")
        wr.flush()
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([rd], [], [], left)[0]:
                raise ToolError(f"run_code: the sandbox did not answer for {RUN_SECONDS + RUN_SLACK:g} s")
            line = rd.readline(RUN_MAX_LINE)
            if line and not line.endswith("\n"):
                raise ToolError("run_code: the sandbox sent a message longer than "
                                f"{RUN_MAX_LINE} characters")
            if not line:
                err = ((proc.stderr.read() if proc and proc.stderr else "") or "")[-400:]
                raise ToolError(f"run_code: the sandbox stopped ({err.strip() or 'no message'})")
            try:
                msg = json.loads(line)
            except ValueError:
                raise ToolError("run_code: the sandbox sent a message that is not JSON") from None
            if not isinstance(msg, dict):
                raise ToolError("run_code: the sandbox sent a message that is not an object")
            if msg.get("done"):
                break
            tool, args = str(msg.get("call", "")), msg.get("args") or {}
            started = time.monotonic()
            if tool in NOT_IN_BATCH:
                reply = {"error": f"'{tool}' cannot be called from run_code"}
            elif not isinstance(args, dict):
                reply = {"error": f"{tool}: the arguments must be an object"}
            else:
                try:
                    reply = {"result": call_tool(tool, dict(args), allowed, caller, nested=True)}
                except ToolError as e:
                    reply = {"error": str(e)}
                except Exception as e:  # noqa: BLE001 — a fault in one tool: the program gets an error
                    reply = {"error": f"{tool} failed inside the server: {type(e).__name__}"}
            deadline += time.monotonic() - started
            wr.write(json.dumps(reply) + "\n")
            wr.flush()
    finally:
        _WAIT_UNTIL.reset(token)
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        for pipe in (wr, rd, proc.stderr if proc else None):
            if pipe:
                try:
                    pipe.close()
                except OSError:  # the other end is gone: nothing left to flush
                    pass
        if sock is not None:
            sock.close()
    return msg


def batch(calls: list, allowed: set[str] | None, caller: str | None) -> str:
    """Each call through call_tool with the caller's own rights, side by side; one failing call is
    reported in its place and does not stop the others."""
    if not 1 <= len(calls) <= BATCH_MAX:
        raise ToolError(f"batch: 1-{BATCH_MAX} calls")
    for c in calls:
        if not isinstance(c, dict) or not isinstance(c.get("tool"), str):
            raise ToolError("batch: every call is {tool, args}")
        if c["tool"] in NOT_IN_BATCH:
            raise ToolError(f"batch: '{c['tool']}' cannot be inside a batch")
        if not isinstance(c.get("args", {}), dict):
            raise ToolError("batch: args must be an object")

    def one(c: dict) -> str:
        try:
            return call_tool(c["tool"], dict(c.get("args") or {}), allowed, caller, nested=True)
        except ToolError as e:
            return f"(error: {e})"
        except Exception as e:  # noqa: BLE001 — one failing call does not drop the whole batch
            return f"(error: the tool failed inside the server: {type(e).__name__})"
    # Each call runs in a copy of this context, taken here: a pool thread starts with an empty one, and
    # the call would run as a local caller (source access, no quota) and report into no ledger.
    jobs = [(contextvars.copy_context(), c) for c in calls]
    import code_guard  # noqa: PLC0415
    # A caller with a daily quota of code lines: one call at a time, so each is checked against what the
    # one before it read. Side by side, every call of a batch that started under the limit was served.
    workers = 1 if code_guard.metered() else min(4, len(calls))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        answers = list(pool.map(lambda job: job[0].run(one, job[1]), jobs))
    return "\n\n".join(f"=== [{i}] {c['tool']} {json.dumps(c.get('args') or {}, ensure_ascii=False)} ===\n{a}"
                         for i, (c, a) in enumerate(zip(calls, answers), 1))


# A call that takes minutes says how far it is: the transport sets a function that takes one line of text
# (bin/ki-mcp sends it as an MCP progress notification), a tool calls tell_progress.
PROGRESS: contextvars.ContextVar = contextvars.ContextVar("ki_progress", default=None)


# A long tool that a plugin names in TASKS may answer with an MCP task: bin/mcp_tasks.py sets this to the call's
# mcp_tasks.Task when the client takes one, the tool reads it with task_call().
TASK: contextvars.ContextVar = contextvars.ContextVar("ki_task", default=None)


def task_call():
    """The mcp_tasks.Task of the running call, or None: its client wants the answer in this call."""
    return TASK.get()


def tell_progress(message: str) -> bool:
    """One line on how far a long call is. Nothing when the transport takes none; never a reason to fail.
    False: the client is gone, nobody waits for the answer."""
    tell = PROGRESS.get()
    if tell is not None:
        try:
            tell(message)
        except Exception:  # noqa: BLE001 — the client is gone: the call ends by itself
            PROGRESS.set(None)
            return False
    return True


def is_long(name: str, args) -> bool:
    """Can this call take minutes? A plugin names such tools (`LONG`); a batch that holds one is long too."""
    if name == "batch" and isinstance(args, dict) and isinstance(args.get("calls"), list):
        return any(isinstance(c, dict) and is_long(str(c.get("tool")), None) for c in args["calls"])
    return name in (getattr(PLUGIN_TOOLS.get(name), "LONG", None) or ())


def _dispatch(name: str, args: dict, allowed: set[str] | None) -> str:
    # 2026-12-17: every tool's answer is cleaned here, once (clean_answer, _inert). `search` marks the
    # forged lines of each half itself: its `=== docs ===` and second `[projects: ...]` are its own lines.
    out = clean_answer(_dispatch_tool(name, args, allowed))
    # docs_grep writes every line of a document after a `qmd://` or `  L<n>: ` of its own: no quoted line
    # starts a line there, and its `[docs_grep: …]` count line is its own
    # (`grep` puts its rows after `project:path` or in docs_grep's form, for the same reason)
    if name not in ("search", "version", "docs_grep", "grep"):
        out = _inert(out)
    if name not in INDEX_TOOLS:
        return out
    led = _LEDGER.get()
    if led is not None and isinstance(args.get("project"), str):     # the projects the call itself names
        led.setdefault("projects", set()).update(
            n for n in (x.strip() for x in args["project"].split(",")) if n in PROJECTS)
    return _note_index(out)


def _dispatch_tool(name: str, args: dict, allowed: set[str] | None) -> str:
    if name == "search":
        return search(args, allowed)
    if name == "graph_path":
        # The cheapest weighted path (bin/routes.py), not graphify's fewest hops: hop counting went
        # through hub classes, framework interfaces and `.index()` (5 of 10 paths were nonsense in the
        # 2026-11-20 run). Without graphify's Python (networkx) the old unweighted path answers.
        try:
            return graph_routes({**args, "k": 1}, allowed)
        except ToolError as e:
            if "networkx" not in str(e):
                raise
        return graph_call(["graphify", "path", args["from"], args["to"]],
                          {**args, "project": args.get("project") or "all"}, allowed, args["from"], args["to"])
    if name == "graph_routes":
        return graph_routes(args, allowed)
    if name == "review_context":
        return review_context(args, allowed)
    if name == "grep":
        return _note_grep(grep_tool.run(sys.modules[__name__], args, allowed))
    if name == "code_grep":
        return _note_grep(_code_grep_guarded(args, allowed))
    if name == "repo_map":
        return repo_map(args, allowed)
    if name == "graph_explain":
        return _explain(args, allowed)
    if name == "graph_affected":
        return graph_call(["graphify", "affected", args["symbol"]], args, allowed, args["symbol"])
    if name == "docs_get":
        return docs_get(args["path"], allowed, args)
    if name == "docs_grep":
        return docs_grep(args, allowed)
    if name == "code_read":
        return code_read(args, allowed)
    if name == "file_info":
        return file_info(args, allowed)
    if name == "contracts_search":
        view = _contract_view(allowed)
        out = _index(contracts.contracts_search, args["query"], None, 100_000, None, view)
        if out == contracts.NO_MATCH and pg_backend.on():
            return _contracts_by_meaning(args["query"], allowed, view) or out
        return out
    if name == "connections":
        return _index(contracts.connections, args.get("service", ""), None, _contract_view(allowed))
    if name == "problems":
        extra = _plugin_problems(allowed)
        return _index(contracts.problems, args.get("project", ""), allowed, None, extra,
                      _contract_view(allowed))
    if name in PLUGIN_TOOLS:
        return str(PLUGIN_TOOLS[name].call(name, args, allowed, sys.modules[__name__]))
    if name == "version":
        info = version_info()
        if allowed is not None:  # a limited caller learns only its own project names
            info["projects"] = sorted(set(info["projects"]) & allowed)
            info["session_projects"] = []
        return json.dumps(info, indent=2)
    raise ToolError(f"unknown tool: {name}")  # unreachable: validate() already checked


def version_info() -> dict:
    """Two axes, never merged: the repo release and the surface's contract."""
    info = {"repo": VERSION, "api_contract": API_CONTRACT, "collection": COLLECTION,
            "projects": list(PROJECTS), "session_projects": HOME_PROJECTS,
            "aliases": len(ALIASES), "license": "AGPL-3.0-or-later", "source": SOURCE_URL}
    # An open agent session keeps the server process it started with: after an update the files on disk
    # are newer than the code that answers. Say so, with what to do.
    installed = _read_version()
    if installed != VERSION and installed != "0+unknown":
        info["restart"] = (f"this server process runs {VERSION}, the installed version is {installed}: "
                           "restart the agent session (stdio) or the server to load it")
    return info
