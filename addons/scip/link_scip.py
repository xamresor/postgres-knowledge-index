#!/usr/bin/env python3
"""Add-on `scip` (Knowledge Index, BSL 1.1, addons/LICENSE): precise edges from SCIP indexes of the
projects, in any language.

SCIP (https://github.com/sourcegraph/scip) is a code index that a type-aware indexer writes:
`scip-typescript`, `scip-python`, `scip-go`, `scip-java`, `scip-php` and others. It knows the type of
every receiver, so it sees a call through a typed property or an interface that the AST graph misses.
A spike on one Laravel API (2026-11-20) found 125 cross-file method calls with `scip-php` and 40 in
the AST graph.

What this step does, for each project, when the add-on is on:
  1. Get its indexes. For each language that names an indexer (bin/lang/, `Language.scip`) and that
     the project has: reuse the last run's index when the code did not change
     (`<data>/scip/<project>[.<name>].scip.key`), else run the indexer when it is on the PATH, on a
     filtered copy of the code that is removed after the run. Then every ready index
     (`<data>/scip/<project>.scip`, `<data>/scip/<project>.<name>.scip`); with none of these,
     `index.scip` in the project root. No index at all: one line, the project is skipped.
  2. Decode the protobuf with the standard library (only the fields used here; never the file text).
  3. Map each defined symbol to a graph node in the same file. The symbol grammar of scip.proto gives
     the last descriptor: a method (`name(...).`), a type (`name#`) or a term (`name.`). A method maps
     to a node labelled `name()` or `.name()`, a type to `name`, a term to either; the nearest line wins.
  4. A reference becomes an edge from the innermost mapped definition around it, or from the file node
     when it is at the top of the file: `calls` to a function or method from a function or method,
     `references` otherwise. `SymbolInformation.relationships` with `is_implementation` become
     `implements`. All `EXTRACTED` (the indexer resolved them), `_origin: ki-scip`. Only edges between
     nodes the graph has; a pair that already has an edge gets no second one.
  5. Across projects: a reference to a symbol that another project's index defines (same scheme,
     package manager, package name and descriptors) links to that project's node. The same version
     is `EXTRACTED`; another version is `INFERRED`. A package without a name (`.`) never crosses.

It runs before bin/link_php_calls.py, so the INFERRED typed-call linker does not repeat these edges.

Usage: link_scip.py <graph.json> <sources.json | stage dir> [<project>=<project root> ...]
`ki update` runs it through bin/plugins.py (`link_graph` of plugin.py); the core passes the specs.
"""
from __future__ import annotations
import functools
import glob
import json
import os
import shlex
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass


HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(os.path.dirname(os.path.dirname(HERE)), "bin")   # the core next to addons/
if BIN not in sys.path:
    sys.path.insert(0, BIN)
import ki_env  # noqa: E402,F401  (the old KB_* names still work: bin/ki_env.py)
import graph  # noqa: E402
from scip_index import _varint, fields, doc_paths  # noqa: E402,F401  (the wire format lives in the core)

ADDON = "scip"
DEFINITION = 0x1                 # SymbolRole.Definition
RELATIONS = ("calls", "references", "implements")
#: Descriptor suffixes of the symbol grammar (scip.proto, `Symbol`). `(` opens a method, `[` a type
#: parameter and `(` at the start of a descriptor a parameter; they are parsed apart.
SUFFIX = {"/": "namespace", "#": "type", ".": "term", ":": "meta", "!": "macro"}
#: What a symbol's last descriptor can map to in the graph.
KINDS = {"method": "callable", "type": "type", "term": "term"}
NO_NAME = ("", ".")              # a package manager or name left empty


# --- protobuf (wire format): _varint and fields come from bin/scip_index.py -----------------------
def _ints(wt: int, val) -> list[int]:
    """A repeated int32: packed (one length-delimited field) or one varint per field."""
    if wt == 0:
        return [val]
    out, pos = [], 0
    while pos < len(val):
        v, pos = _varint(val, pos)
        out.append(v)
    return out


def _typed(buf: bytes, multi: bool) -> list[int]:
    """A SingleLineRange (line, start, end) or MultiLineRange (start line, start, end line, end) as the
    deprecated packed form: [line, start, end] or [start line, start, end line, end]. Absent = 0."""
    vals = {num: val for num, wt, val in fields(buf) if wt == 0}
    return [vals.get(i, 0) for i in range(1, 5 if multi else 4)]


def _occurrence(buf: bytes) -> dict:
    occ = {"range": [], "symbol": "", "roles": 0, "enclosing": []}
    rng = enc = None
    for num, wt, val in fields(buf):
        if num == 1:
            occ["range"] += _ints(wt, val)
        elif num == 2 and wt == 2:
            occ["symbol"] = val.decode("utf-8", "replace")
        elif num == 3 and wt == 0:
            occ["roles"] = val
        elif num == 7:
            occ["enclosing"] += _ints(wt, val)
        elif num in (8, 9) and wt == 2:          # typed_range: wins over the deprecated `range`
            rng = _typed(val, num == 9)
        elif num in (10, 11) and wt == 2:        # typed_enclosing_range
            enc = _typed(val, num == 11)
    if rng is not None:
        occ["range"] = rng
    if enc is not None:
        occ["enclosing"] = enc
    return occ


def _symbol_information(buf: bytes) -> tuple[str, list[str]]:
    """(symbol, the symbols it implements): fields 1 and 4 (Relationship 1 = symbol, 3 = is_implementation)."""
    symbol, implements = "", []
    for num, wt, val in fields(buf):
        if num == 1 and wt == 2:
            symbol = val.decode("utf-8", "replace")
        elif num == 4 and wt == 2:
            target, is_impl = "", False
            for n2, w2, v2 in fields(val):
                if n2 == 1 and w2 == 2:
                    target = v2.decode("utf-8", "replace")
                elif n2 == 3 and w2 == 0:
                    is_impl = bool(v2)
            if is_impl and target:
                implements.append(target)
    return symbol, implements


def _document(buf: bytes) -> dict:
    """Path, occurrences, the symbols described there and their `is_implementation` relationships.
    Field 5 (the file text, which some indexers embed) is never read."""
    doc = {"path": "", "occurrences": [], "symbols": [], "relations": []}
    for num, wt, val in fields(buf):
        if num == 1 and wt == 2:
            doc["path"] = val.decode("utf-8", "replace")
        elif num == 2 and wt == 2:
            doc["occurrences"].append(_occurrence(val))
        elif num == 3 and wt == 2:
            symbol, implements = _symbol_information(val)
            doc["symbols"].append(symbol)
            doc["relations"] += [(symbol, t) for t in implements]
    return doc


def decode(buf: bytes) -> list[dict]:
    """The documents of a SCIP `Index` (field 2)."""
    return [_document(val) for num, wt, val in fields(buf) if num == 2 and wt == 2]


# --- the symbol grammar (scip.proto, `Symbol`) ------------------------------------------------
@dataclass(frozen=True)
class Symbol:
    scheme: str
    manager: str
    package: str
    version: str
    descriptors: tuple[tuple[str, str, str], ...]     # (name, disambiguator, suffix)


def _space_field(s: str, pos: int) -> tuple[str | None, int]:
    """One of scheme, manager, package name, version: it ends at a single space; two spaces are one."""
    out = []
    while pos < len(s):
        if s[pos] == " ":
            if s.startswith("  ", pos):
                out.append(" ")
                pos += 2
                continue
            return "".join(out), pos + 1
        out.append(s[pos])
        pos += 1
    return None, pos


def _name(s: str, pos: int) -> tuple[str | None, int]:
    """A simple identifier, or an escaped one in backticks (a doubled backtick is a backtick)."""
    if pos < len(s) and s[pos] == "`":
        out, pos = [], pos + 1
        while pos < len(s):
            if s[pos] == "`":
                if s.startswith("``", pos):
                    out.append("`")
                    pos += 2
                    continue
                return "".join(out), pos + 1
            out.append(s[pos])
            pos += 1
        return None, pos
    start = pos
    while pos < len(s) and s[pos] not in "/#.:!()[]` ":
        pos += 1
    return (s[start:pos] or None), pos


def _descriptors(s: str, pos: int) -> tuple[tuple[str, str, str], ...] | None:
    out = []
    while pos < len(s):
        if s[pos] in "[(":                       # <type-parameter> '[' name ']', <parameter> '(' name ')'
            close = "]" if s[pos] == "[" else ")"
            name, pos = _name(s, pos + 1)
            if name is None or s[pos:pos + 1] != close:
                return None
            out.append((name, "", "type-parameter" if close == "]" else "parameter"))
            pos += 1
            continue
        name, pos = _name(s, pos)
        if name is None or pos >= len(s):
            return None
        if s[pos] == "(":                        # <method> name '(' disambiguator? ').'
            end = s.find(")", pos)
            if end < 0 or s[end + 1:end + 2] != ".":
                return None
            out.append((name, s[pos + 1:end], "method"))
            pos = end + 2
            continue
        if s[pos] not in SUFFIX:
            return None
        out.append((name, "", SUFFIX[s[pos]]))
        pos += 1
    return tuple(out) or None


@functools.lru_cache(maxsize=65536)
def parse_symbol(s: str) -> Symbol | None:
    """A global symbol by the grammar; None for a local symbol (`local <id>`) or one that does not parse."""
    if not s or s.startswith("local "):
        return None
    parts, pos = [], 0
    for _ in range(4):
        part, pos = _space_field(s, pos)
        if not part:
            return None
        parts.append(part)
    descriptors = _descriptors(s, pos)
    return Symbol(*parts, descriptors) if descriptors else None


def target(symbol: str) -> tuple[str, str] | None:
    """(name, kind) of what a symbol can map to: kind `callable` (method or function), `type` or
    `term`. None for a namespace, parameter, type parameter, meta, macro or local symbol."""
    s = parse_symbol(symbol)
    if s is None:
        return None
    name, _, suffix = s.descriptors[-1]
    return (name, KINDS[suffix]) if suffix in KINDS else None


def method_name(symbol: str) -> str | None:
    """`… App/Escrow#charge().` -> `charge`; None for anything that is not a method or function."""
    t = target(symbol)
    return t[0] if t and t[1] == "callable" else None


def _loose(s: Symbol) -> tuple:
    """A symbol without its version: what two projects that depend on different versions share."""
    return s.scheme, s.manager, s.package, s.descriptors


def _line(rng: list[int]) -> int:
    return rng[0] if rng else -1


def _end_line(rng: list[int]) -> int | None:
    if len(rng) == 4:
        return rng[2]
    if len(rng) == 3:
        return rng[0]
    return None


# --- mapping ----------------------------------------------------------------------------------
class _Files:
    """The graph nodes of one project, by file: what a SCIP document can map to."""

    def __init__(self, g: dict, repo: str, callable_ids: set):
        self.nodes: dict[str, list[tuple[str, int, str, bool]]] = {}   # file -> [(name, line, id, callable)]
        self.file_node: dict[str, str] = {}
        for n in graph.nodes(g):
            if (n.get("repo") or graph.repo_of(n["id"])) != repo:
                continue
            label, f = str(n.get("label") or "").strip(), n.get("source_file") or ""
            if not f or not label or any(c.isspace() for c in label):
                continue                                   # rationale nodes carry text, not a name
            if n.get("type") == "file" or ("." in label and (f == label or f.endswith("/" + label))):
                self.file_node.setdefault(f, n["id"])
                continue
            is_callable = label.endswith("()")
            name = label.removesuffix("()").rsplit(".", 1)[-1]
            if not name:
                continue
            loc = str(n.get("source_location") or "")
            line = int(loc[1:]) if loc[1:].isdigit() else -1
            self.nodes.setdefault(f, []).append((name, line, n["id"], is_callable))
            if is_callable:
                callable_ids.add(n["id"])
        self.paths = set(self.nodes) | set(self.file_node)

    def graph_file(self, path: str) -> str | None:
        """The graph's file for a SCIP path. The index may be rooted above or below the project's code folder."""
        if path in self.paths:
            return path
        parts = path.split("/")
        for i in range(1, len(parts)):          # the index is rooted higher: drop leading folders
            if "/".join(parts[i:]) in self.paths:
                return "/".join(parts[i:])
        hits = [f for f in self.paths if f.endswith("/" + path)]     # rooted lower: a unique suffix
        return hits[0] if len(hits) == 1 else None

    def match(self, f: str, name: str, kind: str, line: int) -> str | None:
        """The node a definition maps to: same file, same name, a fitting kind, the nearest line. The
        name and the label come from one declaration, so the case must agree; only a method may differ
        in case (PHP method names are case-insensitive)."""
        want = {"callable": (True,), "type": (False,), "term": (False, True)}[kind]
        nodes = [(nm, ln, nid) for nm, ln, nid, c in self.nodes.get(f, []) if c in want]
        cands = [(abs(ln - (line + 1)), nid) for nm, ln, nid in nodes if nm == name]
        if not cands and kind == "callable":
            cands = [(abs(ln - (line + 1)), nid) for nm, ln, nid in nodes if nm.lower() == name.lower()]
        return min(cands)[1] if cands else None


class Linker:
    """Edges from the SCIP documents of several projects. `add` every project first, then `link`: a
    reference in one project can then reach a symbol that another project defines."""

    def __init__(self, g: dict):
        self.g = g
        self.callable: set[str] = set()
        self.projects: list[tuple[str, _Files, list]] = []
        self.mapped: dict[str, dict[str, str]] = {}          # project -> symbol -> node
        self.defined: dict[str, set[str]] = {}               # project -> every symbol it defines
        self.owners: dict[str, dict[str, str]] = {}          # symbol -> project -> node
        self.loose: dict[tuple, dict[str, str]] = {}         # symbol without version -> project -> node
        self._files: dict[str, _Files] = {}

    def add(self, repo: str, docs: list[dict]) -> None:
        files = self._files.get(repo) or self._files.setdefault(repo, _Files(self.g, repo, self.callable))
        mapped = self.mapped.setdefault(repo, {})
        defined = self.defined.setdefault(repo, set())
        prepared = []
        for doc in docs:
            f = files.graph_file(doc["path"])
            spans = []                                         # (start, end or None, node or None)
            for occ in doc["occurrences"]:
                if not occ["roles"] & DEFINITION:
                    continue
                sym = occ["symbol"]
                t = target(sym)
                if t is None:
                    continue
                defined.add(sym)
                line = _line(occ["range"])
                nid = mapped.get(sym)
                if nid is None and f is not None:
                    nid = files.match(f, t[0], t[1], line)
                    if nid:
                        mapped[sym] = nid
                        self.owners.setdefault(sym, {})[repo] = nid
                        self.loose.setdefault(_loose(parse_symbol(sym)), {})[repo] = nid
                enc = occ["enclosing"]
                spans.append((_line(enc) if enc else line, _end_line(enc) if enc else None, nid))
            spans.sort(key=lambda s: s[0])
            prepared.append((doc, f, spans))
        self.projects.append((repo, files, prepared))

    def _resolve(self, repo: str, sym: str) -> tuple[str, bool, bool] | None:
        """(node, exact, other project) for a referenced symbol, or None."""
        nid = self.mapped[repo].get(sym)
        if nid:
            return nid, True, False
        if sym in self.defined[repo]:
            return None                       # defined here, in a file the graph does not have
        s = parse_symbol(sym)
        if s is None or s.manager in NO_NAME or s.package in NO_NAME:
            return None
        others = {p: n for p, n in (self.owners.get(sym) or {}).items() if p != repo}
        if len(others) == 1:
            return next(iter(others.values())), True, True
        others = {p: n for p, n in (self.loose.get(_loose(s)) or {}).items() if p != repo}
        if len(others) == 1:
            return next(iter(others.values())), False, True
        return None

    def _caller(self, spans: list, line: int, f: str, files: _Files) -> tuple[str | None, bool]:
        """(node, is a definition) the reference on `line` comes from: the innermost definition whose
        enclosing range holds the line; for an indexer that writes no enclosing range, the last
        function or method defined at or before the line. Outside every definition: the file node."""
        inside = [s for s in spans if s[1] is not None and s[0] <= line <= s[1]]
        floor = max((s[0] for s in inside), default=-1)
        before = [s for s in spans if s[1] is None and s[0] <= line and s[2] in self.callable]
        pool = inside + ([before[-1]] if before and before[-1][0] >= floor else [])
        if not pool:
            return files.file_node.get(f), False
        for s in sorted(pool, key=lambda s: s[0], reverse=True):
            if s[2]:
                return s[2], True
        return None, False

    def _edge(self, relation, src, tgt, exact, f, line, existing) -> bool:
        if not src or not tgt or src == tgt:
            return False
        if frozenset((src, tgt)) in existing:
            # No second edge. An edge of the same relation that was only guessed (INFERRED) is now
            # confirmed by the index: it becomes EXTRACTED and says who confirmed it.
            guessed = self.guessed.get((frozenset((src, tgt)), relation)) if exact else None
            if guessed is not None and (not self.g.get("directed") or guessed.get("source") == src):
                guessed.update({"confidence": graph.Confidence.EXTRACTED, "confidence_score": 1.0,
                                "_confirmed_by": "ki-scip", "source_file": f, "source_location": f"L{line + 1}"})
                del self.guessed[(frozenset((src, tgt)), relation)]
            return False
        existing.add(frozenset((src, tgt)))
        graph.links(self.g).append({
            "relation": relation, "weight": 1.0, "_origin": "ki-scip", "source": src, "target": tgt,
            "confidence": graph.Confidence.EXTRACTED if exact else graph.Confidence.INFERRED,
            "confidence_score": 1.0 if exact else 0.9, "source_file": f, "source_location": f"L{line + 1}"})
        return True

    def link(self) -> dict[str, Counter]:
        """Add the edges of every added project. -> project -> counts by relation, plus `cross`."""
        existing = {frozenset((e.get("source"), e.get("target"))) for e in graph.links(self.g)}
        self.guessed = {(frozenset((e.get("source"), e.get("target"))), e.get("relation")): e
                        for e in graph.links(self.g) if e.get("confidence") == graph.Confidence.INFERRED}
        counts: dict[str, Counter] = {}
        for repo, files, prepared in self.projects:
            c = counts.setdefault(repo, Counter())
            for doc, f, spans in prepared:
                if f is None:
                    continue
                for occ in doc["occurrences"]:
                    if occ["roles"] & DEFINITION or target(occ["symbol"]) is None:
                        continue
                    hit = self._resolve(repo, occ["symbol"])
                    if hit is None:
                        continue
                    tgt, exact, cross = hit
                    line = _line(occ["range"])
                    src, from_def = self._caller(spans, line, f, files)
                    relation = "calls" if from_def and src in self.callable and tgt in self.callable else "references"
                    if self._edge(relation, src, tgt, exact, f, line, existing):
                        c[relation] += 1
                        c["cross"] += cross
                for sym, parent in doc["relations"]:
                    a, b = self._resolve(repo, sym), self._resolve(repo, parent)
                    if a and b and self._edge("implements", a[0], b[0], a[1] and b[1], f, -1, existing):
                        c["implements"] += 1
                        c["cross"] += a[2] or b[2]
        return counts


def link(g: dict, repo: str, docs: list[dict]) -> int:
    """Add the edges of one project's SCIP documents to the graph. Returns the count added."""
    linker = Linker(g)
    linker.add(repo, docs)
    c = linker.link().get(repo, Counter())
    return sum(c[r] for r in RELATIONS)


# --- getting the indexes ----------------------------------------------------------------------
def _command(ix) -> list[str] | None:
    """The indexer command: the variable when it is set, else the tool when it is on the PATH."""
    cmd = os.environ.get(ix.env, "").strip() if ix.env else ""
    if cmd:
        return shlex.split(cmd)
    found = shutil.which(ix.command[0])
    return [found, *ix.command[1:]] if found else None


def store_path(data_dir: str, name: str, ix) -> str:
    return os.path.join(data_dir, "scip", f"{name}.{ix.store}.scip" if ix.store else f"{name}.scip")


def autoload_paths(composer_json: str) -> tuple[list[str], list[str]]:
    """The folders and the files that the `autoload` and `autoload-dev` sections of composer.json name."""
    try:
        with open(composer_json, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return [], []
    dirs, files = [], []
    for section in ("autoload", "autoload-dev"):
        a = data.get(section) or {}
        for kind in ("psr-4", "psr-0"):
            for v in (a.get(kind) or {}).values():
                dirs += [v] if isinstance(v, str) else [p for p in v if isinstance(p, str)]
        dirs += [p for p in a.get("classmap") or [] if isinstance(p, str)]
        files += [p for p in a.get("files") or [] if isinstance(p, str)]
    return [d for d in dirs if d], [f for f in files if f]


def _placeholders(staged: str, composer_json: str) -> list[str]:
    """scip-php stops when an autoload path of composer.json is missing, and the code-only staging
    leaves out database/, tests/ and the like. Create each missing path empty: a folder, or a file
    with `<?php`. Returns what was created (deepest first), for removal after the run."""
    created: list[str] = []
    dirs, files = autoload_paths(composer_json)
    base = os.path.realpath(staged)
    for rel in dirs + files:
        path = os.path.realpath(os.path.join(staged, rel))
        if not path.startswith(base + os.sep) or os.path.lexists(path):
            continue
        parent = os.path.dirname(path) if rel in files else path
        todo = []
        while not os.path.exists(parent):
            todo.append(parent)
            parent = os.path.dirname(parent)
        for d in reversed(todo):
            os.mkdir(d)
            created.append(d)
        if rel in files:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("<?php\n")
            created.append(path)
    return created[::-1]


def _composer_autoload(staged: str, root: str) -> tuple[list[str], list[str]]:
    return (_placeholders(staged, os.path.join(root, "composer.json")) if root else []), []


def _python_project(staged: str, root: str) -> tuple[str, str]:
    """(name, version) for scip-python: from `[project]` of pyproject.toml in the project root, else the
    KI project's name (the copy is `.scip-<project>`) and a fixed version."""
    name, version = os.path.basename(staged.rstrip(os.sep)).removeprefix(".scip-") or "project", "0.0.0"
    try:
        import tomllib  # noqa: PLC0415
        with open(os.path.join(root, "pyproject.toml"), "rb") as fh:
            project = tomllib.load(fh).get("project")
    except (OSError, ValueError):
        project = None
    if isinstance(project, dict):
        if isinstance(project.get("name"), str) and project["name"].strip():
            name = project["name"].strip()
        if isinstance(project.get("version"), str) and project["version"].strip():
            version = project["version"].strip()
    return name, version


def _python_env(staged: str, root: str) -> tuple[list[str], list[str]]:
    """scip-python stops when it has no project name and version (the copy has no git, and it does not
    read pyproject.toml): the step names both. It also asks pip3 or pip for the installed packages and
    stops when neither is on the PATH; without them it gets an empty package list, and the project's own
    code still resolves."""
    name, version = _python_project(staged, root or "")
    args = ["--project-name", name, "--project-version", version]
    if shutil.which("pip3") or shutil.which("pip"):
        return [], args
    path = os.path.join(staged, ".ki-scip-env.json")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("[]\n")
    return [path], args + ["--environment", path]


#: The named steps a ScipIndexer may ask for before its run (`prepare`): -> (paths to remove, arguments).
PREPARE = {"composer-autoload": _composer_autoload, "python-env": _python_env}


#: A config file up to this size is copied into the copy; a folder or a bigger file is linked.
COPY_MAX = 1 << 20


def _link_in(patterns: tuple[str, ...], pairs: list[tuple[str, str]]) -> list[str]:
    """Bring the files the code filter leaves out (config, dependencies) into the copy, from the project
    root and from each code folder to its place in the copy. A small regular file (package.json,
    tsconfig.json, go.mod) is copied: scip-typescript does not read a symlinked package.json and then names
    no package, so no other project could reach its symbols. A folder (node_modules, vendor) is linked.
    Returns what was made."""
    made = []
    for src_dir, dst_dir in pairs:
        if not src_dir or not os.path.isdir(src_dir) or not os.path.isdir(dst_dir):
            continue
        for pattern in patterns:
            for src in sorted(glob.glob(os.path.join(glob.escape(src_dir), pattern))):
                dst = os.path.join(dst_dir, os.path.basename(src))
                if os.path.lexists(dst):
                    continue
                if os.path.isfile(src) and os.path.getsize(src) <= COPY_MAX:
                    shutil.copyfile(src, dst)
                else:
                    os.symlink(src, dst)
                made.append(dst)
    return made


def _indexer_env() -> dict[str, str]:
    """The environment of an indexer: this one without the tokens of the code hosts. The default token
    variables, and the ones the config's `token_env` names (bin/ki passes them in KI_TOKEN_VARS)."""
    import sync_sources  # noqa: PLC0415
    secret = {h["token_env"] for h in sync_sources.HOSTS.values()}
    secret |= set(os.environ.get("KI_TOKEN_VARS", "").split())
    # 2026-12-17: also no variable of the KI itself (KI_DATABASE_URL, KI_HOOK_HEADERS, KI_RECEIPT_KEY, ...)
    # and no database variable: an indexer runs package scripts and plugins of the indexed project.
    return {k: v for k, v in os.environ.items()
            if k not in secret and not k.startswith(("KI_", "KB_", "PG")) and k != "DATABASE_URL"}


def _project_args(ix, staged: str, code_dirs: list[str]) -> list[str]:
    """The folders that hold the tool's project file, as arguments; none when the copy's root has it."""
    if not ix.projects or os.path.exists(os.path.join(staged, ix.projects)):
        return []
    dirs = [d for d in code_dirs if os.path.exists(os.path.join(staged, d, ix.projects))]
    return dirs or list(ix.fallback)


def run_indexer(ix, cmd: list[str], staged: str, root: str, pairs: list[tuple[str, str]],
                code_dirs: list[str], out: str) -> bool:
    """Run one indexer in the copy `staged` and move the index it writes to `out`. What it needs from
    the project root (config, dependencies) is linked in for the run and removed after."""
    if ix.requires and not (root and any(os.path.exists(os.path.join(root, r)) for r in ix.requires)):
        return False
    made = _link_in(ix.link, pairs)
    produced = os.path.join(staged, "index.scip")
    try:
        extra: list[str] = []
        if ix.prepare:
            created, extra = PREPARE[ix.prepare](staged, root)
            made += created
        timeout = int(os.environ.get("KI_SCIP_TIMEOUT", "600"))
        p = subprocess.run(cmd + _project_args(ix, staged, code_dirs) + extra, cwd=staged, env=_indexer_env(),
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout, check=False)
        if p.returncode != 0 or not os.path.isfile(produced):
            tail = p.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no index.scip"]
            print(f"  scip: {os.path.basename(cmd[0])}: indexer failed in {staged}: {tail[0]}", file=sys.stderr)
            return False
        os.makedirs(os.path.dirname(out), exist_ok=True)
        os.replace(produced, out)
        return True
    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
        print(f"  scip: {os.path.basename(cmd[0])}: indexer failed in {staged}: {type(e).__name__}: {e}",
              file=sys.stderr)
        return False
    finally:
        for dst in made:
            try:
                if os.path.isdir(dst) and not os.path.islink(dst):
                    os.rmdir(dst)
                else:
                    os.unlink(dst)
            except OSError:
                pass
        if os.path.isfile(produced):
            os.unlink(produced)


def _stat_line(path: str) -> str:
    st = os.stat(path)
    return f"{st.st_size} {int(st.st_mtime)}"


def _index_key(manifest_file: str, cmd: list[str] | None) -> str | None:
    """What a fresh index depends on: the project's code manifest (bin/ki writes it after a good
    graphify run) and the indexer command. None when there is no manifest or no indexer."""
    try:
        with open(manifest_file, encoding="utf-8") as fh:
            manifest = fh.read().strip()
    except OSError:
        return None
    return f"{manifest} {' '.join(cmd)}" if manifest and cmd else None


def store_is_derived(store: str) -> bool:
    """True when the store file is the one this step wrote for the key in `<store>.key`.

    The key file has two lines: the index key and `<size> <mtime seconds>` of the store. bin/ki
    leaves a derived store out of its build signature: the code manifest already covers it, and the
    file is rewritten in the same build. A store the user put there has no matching key file."""
    try:
        with open(store + ".key", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        return len(lines) == 2 and lines[1] == _stat_line(store)
    except OSError:
        return False


def _indexed(name: str, root: str, tree, todo: list) -> set[str]:
    """Run the indexers on the project's code. An indexer writes into the folder it reads, so they get
    one filtered copy (bin/project_files.py) under <data>/.build-src/, removed when they end. A legacy
    stage folder is indexed in place. -> the stores written."""
    folders = tree.roots(name)
    if not folders:
        return set()
    if folders[0][0] is None:   # an old stage folder <dir>/<project>
        staged = folders[0][1]
        return {store for ix, cmd, store in todo
                if run_indexer(ix, cmd, staged, root, [(root, staged)], [], store)}
    import project_files  # noqa: PLC0415
    tmp = os.path.join(tree.data_dir, ".build-src", f".scip-{name}")
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        files, errors = project_files.stage(tmp, [f for _, f in folders])
        if not files or errors:
            return set()
        pairs = [(root, tmp)] + [(f, os.path.join(tmp, base)) for base, f in folders]
        code_dirs = [base for base, _ in folders]
        return {store for ix, cmd, store in todo if run_indexer(ix, cmd, tmp, root, pairs, code_dirs, store)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _extensions(tree, name: str) -> set[str]:
    return {os.path.splitext(rel)[1].lower() for _, rel, _, _ in tree.files(names=[name])}


def find_indexes(name: str, root: str, repos_dir) -> list[tuple[str, str]]:
    """The index files of a project and where each came from: `cached` (the code did not change since
    the last run), `indexed` (a fresh run) or `ready` (a store file, or `index.scip` in the root).
    The index an earlier run wrote is not `ready` when the run for the changed code fails.
    `repos_dir`: sources.json or a stage folder (bin/project_files.py), or a Tree."""
    import lang  # noqa: PLC0415
    import project_files  # noqa: PLC0415
    tree = repos_dir if isinstance(repos_dir, project_files.Tree) else project_files.Tree.open(repos_dir)
    folders = tree.roots(name)
    if folders and folders[0][0] is None:
        manifest = os.path.join(folders[0][1], "graphify-out", ".ki-manifest")
    else:
        manifest = os.path.join(tree.data_dir, "cache", "graphs", name, "graphify-out", ".ki-manifest")
    found: list[tuple[str, str]] = []
    todo, keys = [], {}
    exts: set[str] | None = None
    for language, ix in lang.scip_indexers():
        cmd = _command(ix)
        if cmd is None or not folders:
            continue
        if ix.requires:
            if not (root and any(os.path.exists(os.path.join(root, r)) for r in ix.requires)):
                continue
        else:
            exts = _extensions(tree, name) if exts is None else exts
            if not exts & set(language.extensions):
                continue
        store = store_path(tree.data_dir, name, ix)
        key = _index_key(manifest, cmd) if root or not ix.requires else None
        if key and store_is_derived(store):
            with open(store + ".key", encoding="utf-8") as fh:
                if fh.read().splitlines()[0] == key:
                    found.append((store, "cached"))
                    continue
        todo.append((ix, cmd, store))
        keys[store] = key
    for store in sorted(_indexed(name, root, tree, todo)) if todo else ():
        if keys[store]:
            with open(store + ".key", "w", encoding="utf-8") as fh:
                fh.write(f"{keys[store]}\n{_stat_line(store)}\n")
        elif os.path.exists(store + ".key"):
            os.unlink(store + ".key")
        found.append((store, "indexed"))
    base = os.path.join(tree.data_dir, "scip")
    for path in [os.path.join(base, f"{name}.scip")] + sorted(glob.glob(os.path.join(glob.escape(base), f"{glob.escape(name)}.*.scip"))):
        if path in keys and store_is_derived(path):
            continue        # its indexer ran just now and failed: this is the index of an older state of the code
        if os.path.isfile(path) and all(path != p for p, _ in found):
            found.append((path, "ready"))
    if not found and root and os.path.isfile(os.path.join(root, "index.scip")):
        found.append((os.path.join(root, "index.scip"), "ready"))
    return found


def build_inputs(specs: list[str]) -> list[str]:
    """What `ki update` adds to its signature for this step: the ready index files. A store file that this
    step wrote comes from the code (already in the signature), and the build writes it again: it is left
    out, or no build is ever "unchanged" (store_is_derived). A store file without a matching key is a
    ready index from the user, and it counts; so does `index.scip` in a project root."""
    import paths  # noqa: PLC0415
    out = []
    base = os.path.join(str(paths.data_home()), "scip")
    for m in sorted(glob.glob(os.path.join(glob.escape(base), "*.scip"))):
        if os.path.isfile(m) and not store_is_derived(m):
            out += [m, _stat_line(m)]
    for spec in specs:
        root = spec.partition("=")[2]
        idx = os.path.join(root, "index.scip")
        if root and os.path.isfile(idx):
            out += [spec, _stat_line(idx)]
    return out


def main(argv: list[str]) -> int:
    import addons
    if not addons.on(ADDON):
        return 0
    import project_files  # noqa: PLC0415
    graph_path, repos_dir, specs = argv[0], argv[1], argv[2:]
    g = graph.load(graph_path)
    tree = project_files.Tree.open(repos_dir)
    linker = Linker(g)
    skipped, hows = [], {}
    for spec in specs:
        name, _, root = spec.partition("=")
        found = find_indexes(name, root, tree)
        for path, how in found:
            try:
                with open(path, "rb") as fh:
                    docs = decode(fh.read())
            except (OSError, ValueError) as e:
                print(f"  scip: {name}: cannot read {path}: {e}", file=sys.stderr)
                continue
            linker.add(name, docs)
            hows.setdefault(name, [])
            if how not in hows[name]:
                hows[name].append(how)
        if name not in hows:
            skipped.append(name)
    counts = linker.link()
    if hows:
        graph.save(g, graph_path)
        total = Counter()
        for c in counts.values():
            total.update(c)
        report = [f"{name} {sum(counts.get(name, Counter())[r] for r in RELATIONS)} ({'+'.join(how)})"
                  for name, how in hows.items()]
        print(f"  SCIP edges: {sum(total[r] for r in RELATIONS)} (calls {total['calls']}, references "
              f"{total['references']}, implements {total['implements']}, across projects {total['cross']})"
              f" — {', '.join(report)}")
    if skipped:
        print(f"  scip: no indexer and no index.scip for {', '.join(skipped)} — skipped (docs/tools.md, SCIP)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
