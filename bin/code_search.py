"""The code half of `search` in Postgres mode: rank the symbols of the published graph against a question.

graphify's own `query` starts a breadth-first walk from every node whose name shares a word with the
question, so a plain-language question ("vehicle details card address refresh") pulled in thousands of
unrelated nodes (`FuelRefuelDetailsModal`, `.card()`, `.live()`) and the answer was cut at the budget.
This module scores each symbol instead, the way a text search scores documents:

- a symbol's words are its name split at case changes and separators, plus the folders of its file;
- a letter is a letter in every script, and accents are folded, in names and in questions alike, as the
  search over documents folds them (`cenradis` finds `Cenrādis`);
- a word that few symbols have weighs more than a common one (IDF), so `inspection` beats `get`;
- a word in the name counts more than a word in the path; more question words matched counts more;
- classes and the like rank above methods, files rank low (the class in them is the better hit),
  framework symbols without a file never show.

The answer is short: the best symbols with `file:line` and that line of code, then the source of the best
few functions (`functions`, so the agent need not open the files for them), then the direct neighbours
(callers, callees, HTTP calls, models) of the top few, all cut to the size budget. Nothing is stored:
the index is built in memory once per published build (pg_backend._cached) and the code is read from
disk at answer time.
"""
from __future__ import annotations

import collections
import math
import os
import re
import unicodedata
from collections import defaultdict

import code_guard
import docs_grep
import query_build

STOP = set("""a an and are as at be by can do does for from get gets got has have how i if in into is it its
of on or so that the their them then there these this those to up via was what when where which who whom
why will with within without you your we our out all any each every some me my show find tell list walk
through everything happens happen work works flow code system app application user users""".split())

NAME_W, PATH_W, PREFIX_W = 1.0, 0.45, 0.7
TYPE_W = {"class": 1.15, "controller": 1.15, "service": 1.15, "model": 1.15, "request": 1.1, "command": 1.15,
          "job": 1.15, "event": 1.15, "listener": 1.15, "notification": 1.15, "resource": 1.05, "enum": 1.1,
          "interface": 1.05, "repository": 1.1, "policy": 1.1, "method": 1.0, "function": 1.1, "template": 1.0,
          "db_table": 0.9, "file": 0.5}
SKIP_TYPES = {"domain", "doc", "rationale", "symbol"}
NEIGHBOUR_RELS = ("calls", "indirect_call", "http_request", "references", "eloquent", "sql", "fk",
                  "inherits", "implements", "uses", "references_constant")
TOP, PER_FILE, EXPAND, NEIGHBOURS, LINE_MAX = 10, 2, 3, 5, 160
FUNCTIONS, FUNCTIONS_MAX, BODY_LINES, USE_W = 2, 5, 40, 0.4
FUNCTION_TYPES = {"method", "function"}
# where the logic of a feature lives: a controller's or service's method says more than a form request's
LOGIC_W = {"controller": 1.3, "service": 1.3, "job": 1.2, "command": 1.2, "listener": 1.2, "repository": 1.0,
           "class": 1.0, "model": 0.7, "request": 0.6, "resource": 0.6, "enum": 0.5}
TRIVIAL = {"construct", "middleware", "rules", "authorize", "casts", "to_array", "messages", "attributes",
           "boot", "register", "booted", "table", "get_table", "tags", "via", "type"}
POOL, LINK_BONUS, LINK_CAP = 60, 0.25, 4

_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


def stem(w: str) -> str:
    """A light English stem, the same for question and code words: plurals and -ing/-ed."""
    if len(w) > 5 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
        w = w[:-1]
    for suf in ("ing", "ed"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


class _Shape(dict):
    """str.translate table: a character outside ASCII -> `A` (capital letter), `a` (other letter), `0` (other
    number) or a space, so that a pattern written for ASCII names finds the places in any script."""

    def __missing__(self, o: int) -> str:
        c = chr(o)
        self[o] = out = c if o < 128 else "A" if c.isupper() else "a" if c.isalpha() else "0" if c.isalnum() else " "
        return out


_SHAPE = _Shape()
_MARKS = re.compile("[\u0300-\u036f]")          # combining accents: what is left of them after NFC is dropped
#: letter -> the letter without its accent, the same letters `docs_grep` folds.
_BASE = {ord(c): family[0] for c, family in docs_grep.FAMILY.items() if c != family[0]}


def _composed(text: str) -> str:
    return text if text.isascii() else _MARKS.sub("", unicodedata.normalize("NFC", text))


def fold(text: str) -> str:
    """`text` without accents (`Ā` -> `A`), other scripts as they are."""
    return text if text.isascii() else _composed(text).translate(_BASE)


def shaped(text: str) -> tuple[str, str]:
    """-> (`text` with each accent inside its letter, its shape: as long, ASCII only, see _Shape). A pattern for
    ASCII names runs over the shape; its places hold for the text."""
    if text.isascii():
        return text, text
    text = _composed(text)
    return text, text.translate(_SHAPE)


def pieces(text: str) -> list[str]:
    """The parts of a name or path as written: split at separators and case changes, in any script."""
    text, shape = shaped(text)
    return [text[m.start():m.end()] for m in _CAMEL.finditer(shape)]


def words(text: str) -> list[str]:
    """Words of a name or path: split at separators and case changes, without accents, lower case, stemmed."""
    out = []
    for w in pieces(fold(text)):
        w = w.lower()
        if len(w) >= 2 and not w.isdigit():
            out.append(stem(w))
    return out


def _norm(label: str) -> str:
    """A label as the docs would write it: no leading dot, no (), no file extension, no accents, lower case."""
    x = fold(label).strip().strip(".").removesuffix("()")
    return re.sub(r"\.(php|vue|ts|tsx|js|jsx|kt|java|py)$", "", x).lower()


# Names a doc writes for code: CamelCase with two humps or more, snake_case, file names, Class::method.
_DOC_NAME = re.compile(r"\b(?:[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*|[a-z][a-z0-9]*(?:_[a-z0-9]+)+|[A-Za-z][\w-]*\.(?:php|vue|ts|js|kt))\b"
                       r"(?:::(\w+))?")
DOC_W, DOC_CAP = 0.6, 3


def doc_seeds(idx, docs: list[str], projects: set[str] | None) -> dict[int, float]:
    """Symbols the best docs for the question name: the bridge from people's words to code names.
    `docs` is the text of the docs in rank order; an earlier doc and a name written more often weigh more."""
    seeds: dict[int, float] = defaultdict(float)
    for rank_, text in enumerate(docs):
        counts: dict[str, int] = defaultdict(int)
        text, shape = shaped(text)
        for m in _DOC_NAME.finditer(shape):
            counts[_norm(text[m.start():m.end()].split("::")[0])] += 1
            if m.group(1):
                counts[_norm(text[m.start(1):m.end(1)])] += 1
        for name, c in counts.items():
            for i in idx["bylabel"].get(name, []):
                r = idx["rows"][i]
                if projects is None or r["project"] in projects:
                    seeds[i] += min(c, DOC_CAP) / (1 + rank_)
    return seeds


def query_words(q: str) -> list[str]:
    seen, out = set(), []
    for w in words(q):
        if len(w) >= 3 and w not in STOP and w not in query_build.RU_STOP and w not in seen:
            seen.add(w)
            out.append(w)
    return out


def build_index(db, build):
    """-> dict: per node its fields and word sets, the inverted index word -> node rows, and the IDF."""
    if build is None:
        return {"rows": [], "inv": {}, "idf": {}, "vocab": [], "bylabel": {}}
    rows = []
    for nid, project, label, typ, src, loc in db.execute(
            "SELECT id, project, label, type, attrs->>'source_file', attrs->>'source_location' "
            "FROM nodes WHERE build_id = %s", (build,)):
        if typ in SKIP_TYPES or not src:
            continue
        name = re.sub(r"\.(php|vue|ts|tsx|js|jsx|kt|java|py)$", "", label.strip().strip(".").removesuffix("()"))
        nw = set(words(name))
        folders = os.path.dirname(src)
        pw = set(words(folders)) - nw
        rows.append({"id": nid, "project": project, "label": label, "type": typ, "src": src,
                     "line": int(loc[1:]) if loc and loc[1:].isdigit() else None, "nw": nw, "pw": pw})
    inv: dict[str, list[int]] = defaultdict(list)
    bylabel: dict[str, list[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        bylabel[_norm(r["label"])].append(i)
        for w in r["nw"] | r["pw"]:
            inv[w].append(i)
    n = max(1, len(rows))
    idf = {w: math.log(1 + n / len(ix)) for w, ix in inv.items()}
    return {"rows": rows, "inv": dict(inv), "idf": idf, "vocab": sorted(inv), "bylabel": dict(bylabel)}


def _matches(idx, w: str) -> list[tuple[str, float]]:
    """Index words that match question word `w`: itself, and longer/shorter forms sharing 5+ letters."""
    out = [(w, 1.0)] if w in idx["inv"] else []
    if len(w) >= 5:
        for v in idx["vocab"]:
            if v != w and len(v) >= 5 and (v.startswith(w) or w.startswith(v)):
                out.append((v, PREFIX_W))
    return out


def rank(idx, q: str, projects: set[str] | None, seeds: dict[int, float] | None = None) -> list[tuple[float, dict]]:
    qw = query_words(q)
    if not qw and not seeds:
        return []
    got: dict[int, dict[str, float]] = defaultdict(dict)   # row -> question word -> best score
    for w in qw:
        for v, mw in _matches(idx, w):
            idf = idx["idf"][v]
            for i in idx["inv"][v]:
                r = idx["rows"][i]
                if projects is not None and r["project"] not in projects:
                    continue
                s = idf * mw * (NAME_W if v in r["nw"] else PATH_W)
                if s > got[i].get(w, 0):
                    got[i][w] = s
    base: dict[int, float] = {}
    for i, per in got.items():
        r = idx["rows"][i]
        k = len(per)
        s = sum(per.values()) * (1 + 0.5 * (k - 1)) * TYPE_W.get(r["type"], 1.0)
        s /= 1 + 0.08 * max(0, len(r["nw"]) - k)      # a long name that matches one word is a weaker hit
        base[i] = s
    if seeds:   # docs' names add a share of the best name score, so a doc-named symbol can lead
        top_s = max(base.values(), default=1.0)
        top_d = max(seeds.values())
        for i, d in seeds.items():
            base[i] = base.get(i, 0.0) + DOC_W * top_s * d / top_d * TYPE_W.get(idx["rows"][i]["type"], 1.0)
    scored = [(s, idx["rows"][i]) for i, s in base.items()]
    scored.sort(key=lambda x: -x[0])
    return scored


def _pick(scored, top: int) -> list[tuple[float, dict]]:
    """The best hits, at most PER_FILE per file, and a file node only when nothing from that file is in."""
    per_file: dict[str, int] = defaultdict(int)
    out = []
    for s, r in scored:
        key = (r["project"], r["src"])
        if r["type"] == "file" and per_file[key]:
            continue
        if per_file[key] >= PER_FILE:
            continue
        per_file[key] += 1
        out.append((s, r))
        if len(out) >= top:
            break
    return out


def _abs(roots: dict, r: dict) -> str | None:
    for base, folder in roots.get(r["project"], []):
        if base and (r["src"] == base or r["src"].startswith(base + "/")):
            return os.path.join(folder, r["src"][len(base) + 1:])
    return None


def _code_line(path: str | None, line: int | None) -> str:
    if not path or not line:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for n, text in enumerate(f, 1):
                if n == line:
                    text = text.strip()
                    return text[:LINE_MAX] + ("…" if len(text) > LINE_MAX else "")
    except OSError:
        pass
    return ""


def body(path: str | None, line: int | None, max_lines: int = BODY_LINES) -> tuple[list[str], int] | None:
    """The source of the function that starts at `line`: from there to the brace that closes its body
    (strings and comments skipped), at most `max_lines` lines. -> (lines, last line number of the
    function) or None. A declaration without a body (interface, abstract) is its signature alone."""
    if not path or not line:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read(2_000_000).splitlines()
    except OSError:
        return None
    if line > len(text):
        return None
    depth, opened, end, paren = 0, False, None, 0
    quote, block = None, False
    for n in range(line - 1, min(len(text), line - 1 + 2000)):
        t, i = text[n], 0
        while i < len(t):
            c, nxt = t[i], t[i + 1:i + 2]
            if block:
                if c == "*" and nxt == "/":
                    block, i = False, i + 1
            elif quote:
                if c == "\\":
                    i += 1
                elif c == quote:
                    quote = None
            elif c == "/" and nxt == "*":
                block, i = True, i + 1
            elif (c == "/" and nxt == "/") or (c == "#" and not t[i:i + 2] == "#["):
                break
            elif c in "'\"`":
                quote = c
            elif c in "()" and not opened:
                paren += 1 if c == "(" else -1
            elif c in "{}" and not opened and paren > 0:
                pass                       # a default value `opts = {}` in the parameter list
            elif c == "{":
                depth, opened = depth + 1, True
            elif c == "}":
                depth -= 1
                if opened and depth == 0:
                    end = n
                    break
            elif c == ";" and not opened and depth == 0:
                end = n
                break
            i += 1
        if end is not None:
            break
        quote = quote if quote == "`" else None    # a ' or " string does not run over a line end
    if end is None:
        return None
    last = end + 1
    return text[line - 1:min(end + 1, line - 1 + max_lines)], last


PSEUDO_PROJECTS = frozenset({"domain", "db"})   # rows that belong to no project: domain anchors, db tables


def _where(roots: dict, r: dict) -> str:
    """The place of a symbol: the path on disk for a reader on this machine (a local server), `project:folder/path`
    for a user of the shared server (as ki_core._doc_shown)."""
    path = f"{r['project']}:{r['src']}"
    if code_guard.POLICY.get() is None:
        path = _abs(roots, r) or path
    return f"{path}:{r['line']}" if r["line"] else path


def _neighbours(db, build, ids: list[str], by_id: dict, contracts: dict | None = None,
                ) -> dict[str, list[tuple[str, str, dict]]]:
    """What the best matches are connected to. `by_id`: the symbols the caller may see. `contracts`: symbols
    of other projects, shown only as the far end of an http_request edge (the endpoint, never its inside)."""
    out: dict[str, list[tuple[str, str, dict]]] = defaultdict(list)
    if not ids:
        return out
    contracts = contracts or {}
    for src, dst, rel in db.execute(
            "SELECT source, target, relation FROM edges WHERE build_id = %s AND relation = ANY (%s) "
            "AND (source = ANY (%s) OR target = ANY (%s)) ORDER BY seq", (build, list(NEIGHBOUR_RELS), ids, ids)):
        for me, other, arrow in ((src, dst, "->"), (dst, src, "<-")):
            row = by_id.get(other) or (contracts.get(other) if rel == "http_request" else None)
            if me in ids and row is not None and len(out[me]) < NEIGHBOURS and other != me:
                out[me].append((arrow, rel, row))
    return out


def _rerank(db, build, scored):
    """Symbols that are linked to other strong hits are more likely the answer than a lone name match:
    the top POOL get a bonus per link to another symbol in the pool (calls, HTTP, model use...)."""
    pool = scored[:POOL]
    ids = [r["id"] for _, r in pool]
    if not ids:
        return scored
    links: dict[str, set[str]] = defaultdict(set)
    for src, dst in db.execute(
            "SELECT source, target FROM edges WHERE build_id = %s AND relation = ANY (%s) "
            "AND source = ANY (%s) AND target = ANY (%s)", (build, list(NEIGHBOUR_RELS) + ["contains", "method"], ids, ids)):
        if src != dst:
            links[src].add(dst)
            links[dst].add(src)
    pool = [(s * (1 + LINK_BONUS * min(LINK_CAP, len(links[r["id"]]))), r) for s, r in pool]
    pool.sort(key=lambda x: -x[0])
    return pool + scored[POOL:]


def _functions(db, build, by_id: dict, ranked, hits, want: int) -> list[dict]:
    """The functions most worth reading for the question: a function whose own name matches, and the
    methods of the best matching classes (a controller's `store` for "how is X uploaded"). Trivial ones
    (constructor, rules, middleware...) are left out; at most one per class unless its name matches."""
    score = {r["id"]: s for s, r in ranked[:POOL * 3]}
    classes = [(s, r) for s, r in hits if r["type"] not in FUNCTION_TYPES | {"file", "template", "db_table"}][:5]
    cand: dict[str, float] = {}
    owner: dict[str, str] = {}
    if classes:
        for src, dst in db.execute(
                "SELECT source, target FROM edges WHERE build_id = %s AND relation = 'method' AND source = ANY (%s)",
                (build, [r["id"] for _, r in classes])):
            if dst in by_id:
                owner[dst] = src
    cls_score = {r["id"]: s for s, r in classes}
    for mid, cid in owner.items():
        cand[mid] = cls_score[cid] * 0.6 * LOGIC_W.get(by_id[cid]["type"], 1.0) + score.get(mid, 0.0)
    for mid, s in score.items():
        if by_id.get(mid, {}).get("type") in FUNCTION_TYPES and s > 0:
            cand[mid] = max(cand.get(mid, 0.0), s)
    # a function that uses several of the best hits ties them together: the controller action that takes
    # the form request and calls the service is the place to read
    top = {r["id"]: s for s, r in hits}
    uses: dict[str, set[str]] = collections.defaultdict(set)
    if top:
        for src, dst in db.execute(
                "SELECT source, target FROM edges WHERE build_id = %s AND relation = ANY (%s) AND target = ANY (%s)",
                (build, ["calls", "references", "indirect_call", "uses", "references_constant"], list(top))):
            if by_id.get(src, {}).get("type") in FUNCTION_TYPES and src not in top:
                uses[src].add(dst)
    for mid, ds in uses.items():
        cand[mid] = cand.get(mid, 0.0) + USE_W * sum(top[d] for d in ds) * (1 + 0.5 * (len(ds) - 1))
    out, per_class = [], collections.Counter()
    for mid, _ in sorted(cand.items(), key=lambda x: -x[1]):
        r = by_id[mid]
        name = "_".join(words(r["label"]))
        if name in TRIVIAL or name.startswith("get_") and mid not in score:
            continue
        c = owner.get(mid)
        if c and per_class[c] >= 1 and mid not in score:
            continue
        per_class[c] += 1
        out.append(r)
        if len(out) >= want:
            break
    return out


def _owners(db, build, ids: list[str], by_id: dict) -> dict[str, str]:
    """method id -> the label of its class, for `Class.method` in the function bodies."""
    if not ids:
        return {}
    return {dst: by_id[src]["label"].strip() for src, dst in db.execute(
        "SELECT source, target FROM edges WHERE build_id = %s AND relation = 'method' AND target = ANY (%s)",
        (build, ids)) if src in by_id}


def search(db, build, idx, q: str, projects: set[str] | None, roots: dict, top: int = TOP,
           docs: list[str] | None = None, functions: int = FUNCTIONS, budget: int | None = None,
           seen=None, visible: set[str] | None = None, contract_edges: bool = True) -> str | None:
    """The answer text, or None when no symbol matches a question word (the caller says so).
    `docs`: the text of the best docs for the question, in rank order (see doc_seeds). `functions`: how
    many of the best matching functions are shown with their source. `budget`: answer size in characters;
    the connections go first, then the function bodies are cut. `seen(row)` is called once for each symbol
    the answer prints (a match, a function shown with its source, a connection): the caller's list of what
    the answer was read from. `visible`: the projects the caller may read, None = all. `projects` only says
    where the matches are looked for; a connection or a function shown with its source may come from any
    visible project, and from no other. `contract_edges`: with a limited caller, show the endpoint of another
    project that a match calls over HTTP (its name and place, as the graph tools do under `contracts: all`)."""
    seeds = doc_seeds(idx, docs, projects) if docs else None
    ranked = _rerank(db, build, rank(idx, q, projects, seeds))
    hits = _pick(ranked, top)
    if not hits:
        return None
    by_id = {r["id"]: r for r in idx["rows"] if visible is None or r["project"] in visible | PSEUDO_PROJECTS}
    far = {r["id"]: r for r in idx["rows"] if r["id"] not in by_id} if visible is not None and contract_edges else {}
    head = [f"Best matches for: {' '.join(query_words(q))}"]
    for s, r in hits:
        code = _code_line(_abs(roots, r), r["line"])
        head.append(f"- {r['label']} ({r['type']}, {r['project']}) {_where(roots, r)}" + (f"\n    | {code}" if code else ""))
    funcs, func_rows, conn_rows = [], [], []
    want = max(0, min(int(functions), FUNCTIONS_MAX))
    if want:
        cands = _functions(db, build, by_id, ranked, hits, want * 2)
        owner = _owners(db, build, [r["id"] for r in cands], by_id)
        for r in cands:
            got = body(_abs(roots, r), r["line"])
            if not got or len(got[0]) < 3 or len(funcs) >= want:
                continue
            code, last = got
            name = r["label"].strip()
            if r["id"] in owner:
                name = owner[r["id"]] + (name if name.startswith(".") else "." + name)
            more = last - r["line"] + 1 - len(code)
            funcs.append([f"\n{name}  {_where(roots, r)}-{last}", "```", *code,
                          *([f"... ({more} more lines)"] if more > 0 else []), "```"])
            func_rows.append(r)
    near = _neighbours(db, build, [r["id"] for _, r in hits[:EXPAND]], by_id, far)
    conn = []
    for _, r in hits[:EXPAND]:
        if near.get(r["id"]):
            conn.append(f"\nConnections of {r['label']}:")
            conn_rows.append(None)
            for arrow, rel, o in near[r["id"]]:
                conn.append(f"  {arrow} {rel} {o['label']} ({o['type']}) {_where(roots, o)}")
                conn_rows.append(o)
    tail = ["\n(ranked by the question's words in symbol names and paths, and by the names the best docs use; for callers of one symbol "
            "use graph_affected, for an endpoint contracts_search; `functions` sets how many function bodies are shown)"]
    size = lambda parts: sum(len(x) + 1 for x in parts)  # noqa: E731
    if budget:
        while conn and size(head + [x for f in funcs for x in f] + conn + tail) > budget:
            conn.pop()
            conn_rows.pop()
        while len(funcs) > 1 and size(head + [x for f in funcs for x in f] + conn + tail) > budget:
            funcs.pop()
            func_rows.pop()
    if seen:
        done = set()
        for r in [r for _, r in hits] + func_rows + [o for o in conn_rows if o]:
            if r.get("src") and (r["project"], r["src"], r["line"]) not in done:
                done.add((r["project"], r["src"], r["line"]))
                seen(r)
    if funcs:
        head.append("\nSource of the best matching functions:")
    return "\n".join(head + [x for f in funcs for x in f] + conn + tail)
