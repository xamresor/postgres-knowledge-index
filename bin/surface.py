#!/usr/bin/env python3
"""What the server tells an agent about itself, from what the caller's projects hold.

Why this module exists
----------------------
An agent picks a tool from the server's `instructions` and the tool list, often before it reads a single
description in full. A bench run (2026-12-21) put the KI tools next to grep, SQL and another search tool,
over a folder of contracts: the server said "Code knowledge base over several repos (a Laravel API and its
frontends)", listed graph, route and contract tools that could not answer there, and the agent made no KI
search call in six runs out of six. So the text and the list follow the content:

  * **code**: a project with `code`, `routes`, `calls` or `git` in its block. It keeps today's text and
    every tool (its docs search and docs_get too: a code project has its map pages and docs).
  * **documents**: a project with only `docs`. The text says how many documents of which file types (from
    the paths in the index, never their text), names the document tools first, and says nothing of
    routes or frontends. The code tools are not listed, and a call to one answers with one line.
  * **both** on one server: one short line for each, then the code text.
  * A project the config does not describe (an old config, a test) counts as code: today's surface.

The setting `tools_by_content` (env KI_TOOLS_BY_CONTENT, `on` by default) set to `off` lists every tool
and gives the code text, as before this module.

Declaring a new tool: one entry in CONTENT below, `name: (kinds, hint)`. `kinds` is the content it can
answer for (CODE, DOCS or BOTH); `hint` is the phrase the documents text gives it ("which question ->
this tool"), or "" for none. A plugin declares the same in its plugin.py as `CONTENT = {name: (kinds,
hint)}`; a tool declared nowhere counts as BOTH and is always listed.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import time

CODE, DOCS = frozenset({"code"}), frozenset({"docs"})
BOTH = CODE | DOCS

# The one place: which content each tool answers for, and its phrase in the documents text. The order of
# the DOCS tools here is the order a documents text names them in.
CONTENT: dict[str, tuple[frozenset, str]] = {
    "search": (BOTH, "a question in plain words, or words that must be in the text -> search (it ranks "
                     "documents by meaning and by words; each hit gives the file and the matching lines)"),
    "docs_get": (DOCS, "read a document from a hit -> docs_get (pass the path the hit gives)"),
    "grep": (BOTH, "every document that mentions X, as a complete list -> grep (exact text or a regular "
                   "expression; mode files gives only the list)"),
    "docs_grep": (DOCS, "every document that mentions X, as a complete list -> docs_grep (exact text or a "
                        "regular expression)"),
    "batch": (BOTH, "several independent lookups -> batch"),
    "run_code": (BOTH, "a lookup that needs the answer of another, or a filter over a long answer -> run_code "
                       "(a small program calling ki(tool, args))"),
    "version": (BOTH, ""),
    "graph_path": (CODE, ""),
    "graph_routes": (CODE, ""),
    "graph_explain": (CODE, ""),
    "graph_affected": (CODE, ""),
    "repo_map": (CODE, ""),
    "contracts_search": (CODE, ""),
    "connections": (CODE, ""),
    "problems": (CODE, ""),
    "review_context": (CODE, ""),
    "code_grep": (CODE, ""),
    "code_read": (CODE, ""),
    "file_info": (CODE, ""),
}
# The same phrases for the setting docs_instructions = cheap; a plugin gives its own in `CHEAP`, and those come
# first (the cheapest path of a documents server is what a build already found out).
CHEAP: dict[str, str] = {
    "grep": "every document that mentions X -> grep (mode files)",
    "docs_grep": "every document that mentions X -> docs_grep",
    "search": "any other question -> search",
    "docs_get": "read what is still open -> docs_get with the name:line of an answer, not the whole document",
    "batch": "several lookups -> one batch",
}
CODE_KEYS = ("code", "routes", "calls", "git")
NAMES_SHOWN = 4          # project names a sentence lists before "and N more"
COUNT_TTL = 60.0         # seconds the documents per file type are reused
LABELS = {"md": "Markdown", "pdf": "PDF", "txt": "text", "htm": "HTML"}


def by_content() -> bool:
    """The setting `tools_by_content`: compose the text and the list from the content (on), or list
    everything with today's text (off)."""
    import tuning  # noqa: PLC0415  (its server value is the Settings page's, bin/settings.py)
    try:
        return tuning.value("tools_by_content") != "off"
    except Exception:  # noqa: BLE001 — a settings store that cannot answer: the default, never a failed list
        return True


def declared(name: str) -> tuple[frozenset, str]:
    """(kinds, hint) of a tool: the core's table, then a plugin's CONTENT, else BOTH with no hint."""
    if name in CONTENT:
        return CONTENT[name]
    import ki_core  # noqa: PLC0415
    mod = ki_core.PLUGIN_TOOLS.get(name)
    entry = (getattr(mod, "CONTENT", None) or {}).get(name) if mod is not None else None
    if isinstance(entry, (tuple, list)) and entry:
        kinds = frozenset(entry[0]) & BOTH or BOTH
        return kinds, str(entry[1]) if len(entry) > 1 else ""
    return BOTH, ""


# --- what the projects hold ------------------------------------------------------------------------
def split(projects) -> tuple[list[str], list[str]]:
    """(code projects, documents-only projects) among `projects` (None: every project of the server).
    A project without a block in the config counts as code."""
    import ki_core  # noqa: PLC0415
    names = sorted(ki_core.PROJECTS) if projects is None else sorted(set(projects))
    blocks = {b.get("name"): b for b in ki_core._project_blocks()}
    code, docs = [], []
    for n in names:
        b = blocks.get(n)
        if b is None or any(b.get(k) for k in CODE_KEYS) or not b.get("docs"):
            code.append(n)
        else:
            docs.append(n)
    return code, docs


def served(projects) -> frozenset:
    """The kinds of content the projects hold, for the tool list: a code project serves both."""
    code, docs = split(projects)
    if code or not docs:
        return BOTH
    return DOCS


def refusal(name: str, allowed) -> str | None:
    """The one line a call to a tool gets when it cannot answer for the caller's projects, else None."""
    if not by_content():
        return None
    kinds, _ = declared(name)
    if kinds & served(allowed):
        return None
    _, docs = split(allowed)
    return (f"{name}: the projects you can see ({_names(docs)}) hold documents only, no code; ask with "
            "search, and read a document with docs_get.")


# --- documents per file type, from the paths in the index ----------------------------------------
_counts: dict = {}
_counts_lock = threading.Lock()
_exts: set[str] | None = None


def forget() -> None:
    with _counts_lock:
        _counts.clear()


def _parsed_extensions() -> set[str]:
    """The file types the build extracts into `<name>.<ext>.md` (bin/parsers), without the dot."""
    global _exts
    if _exts is None:
        try:
            import parsers  # noqa: PLC0415
            _exts = {e.lstrip(".").lower() for e in parsers.registry()}
        except Exception:  # noqa: BLE001 — no parsers: every staged file counts as Markdown
            _exts = set()
    return _exts


def file_type(path: str) -> str:
    """The type of the source file of an indexed path: `report-pdf.md` (the extract of report.pdf, after
    the index turned its dots into dashes) is pdf, `notes.md` is md, `t.txt` is txt."""
    low = path.lower()
    if not low.endswith(".md"):
        return low.rsplit(".", 1)[-1] if "." in low.rsplit("/", 1)[-1] else "other"
    m = re.search(r"[-.]([a-z0-9]+)\.md$", low)
    return m.group(1) if m and m.group(1) in _parsed_extensions() else "md"


def _qmd_index() -> str | None:
    import ki_core  # noqa: PLC0415
    for p in (os.environ.get("INDEX_PATH", ""), os.path.join(ki_core.KI, ".qmd", "index.sqlite"),
              os.path.expanduser("~/.cache/qmd/index.sqlite")):
        if p and os.path.isfile(p):
            return p
    return None


def _tail_type(tail: str) -> str:
    """The type from the tail the database gives: 'pdf.md' (of report-pdf.md), '.md', 'txt', ''."""
    if tail.endswith(".md"):
        return file_type("x-" + tail) if tail != ".md" else "md"
    return file_type("x." + tail) if tail else "other"


def _types(collections: list[str]) -> list[tuple[str, str, int]]:
    """(collection, file type, documents) of the active documents. Paths only, never text."""
    import pg_backend  # noqa: PLC0415
    if pg_backend.on():
        with pg_backend.conn() as db:
            try:
                rows = db.execute(
                    "SELECT collection, CASE WHEN path ~* '\\.md$' "
                    "THEN coalesce(lower(substring(path from '[-.]([A-Za-z0-9]+)\\.[mM][dD]$')), '') || '.md' "
                    "ELSE coalesce(lower(substring(path from '\\.([A-Za-z0-9]+)$')), '') END, count(*) "
                    "FROM doc_documents WHERE active AND collection = ANY(%s) GROUP BY 1, 2",
                    (collections,)).fetchall()
            finally:
                db.rollback()
        return [(c, _tail_type(t), int(n)) for c, t, n in rows]
    path = _qmd_index()
    if not path:
        return []
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    try:
        marks = ",".join("?" * len(collections))
        return [(c, file_type(p), 1) for c, p in con.execute(
            f"SELECT collection, path FROM documents WHERE active = 1 AND collection IN ({marks})", collections)]
    finally:
        con.close()


def doc_types(projects) -> dict[str, dict[str, int]]:
    """project -> {file type: documents}, read from the index (paths only), reused for COUNT_TTL seconds.
    A project whose index cannot be read is missing from the answer."""
    import ki_core  # noqa: PLC0415
    projects = sorted(set(projects))
    key = (ki_core.COLLECTION, tuple(projects))
    with _counts_lock:
        hit = _counts.get(key)
        if hit and time.monotonic() - hit[0] < COUNT_TTL:
            return {p: dict(t) for p, t in hit[1].items()}
    prefix = f"{ki_core.COLLECTION}-"
    out: dict[str, dict[str, int]] = {}
    try:
        for coll, kind, n in _types([prefix + p for p in projects]):
            if str(coll).startswith(prefix):
                types = out.setdefault(str(coll)[len(prefix):], {})
                types[kind] = types.get(kind, 0) + n
    except Exception:  # noqa: BLE001 — the text then names no numbers; never a reason to fail initialize
        out = {}
    with _counts_lock:
        _counts[key] = (time.monotonic(), out)
    return {p: dict(t) for p, t in out.items()}


# --- the words ---------------------------------------------------------------------------------------
def _names(names: list[str]) -> str:
    if len(names) <= NAMES_SHOWN:
        return ", ".join(names)
    return ", ".join(names[:NAMES_SHOWN]) + f" and {len(names) - NAMES_SHOWN} more"


def _label(kind: str) -> str:
    return LABELS.get(kind, kind.upper())


def _types_text(types: dict[str, int]) -> str:
    return ", ".join(f"{n} {_label(k)}" for k, n in sorted(types.items(), key=lambda kv: (-kv[1], kv[0])))


def documents_phrase(docs: list[str]) -> str:
    """'the 510 documents of project contracts (490 Markdown, 20 PDF)'; without numbers when the index
    cannot be read."""
    counts = doc_types(docs)
    total: dict[str, int] = {}
    for p in docs:
        for k, n in counts.get(p, {}).items():
            total[k] = total.get(k, 0) + n
    whose = f"project{'s' if len(docs) > 1 else ''} {_names(docs)}"
    if not total:
        return f"the documents of {whose}"
    return f"the {sum(total.values())} documents of {whose} ({_types_text(total)})"


def _how() -> str:
    import ki_core  # noqa: PLC0415
    return "by words" if ki_core.DOCS_MODE == "bm25" else "by meaning and by words"


def _reads() -> bool:
    """Does the server offer docs_get, so that a text may send the agent there? (setting `tools_off`)"""
    import ki_core  # noqa: PLC0415
    return ki_core.switched_off("docs_get") is None


def search_description(original: str, projects) -> str:
    """The description of `search` for these projects: what it searches here, in its first words."""
    code, docs = split(projects)
    if not code and not docs:
        return original        # a server with no projects listed: nothing to name
    if docs and not code:
        return (f"Search {documents_phrase(docs)} {_how()}: the best documents with their file and the "
                "matching lines." + (" Read one with docs_get." if _reads() else ""))
    # code is found by names and words, not by meaning: no claim about how for the code
    if docs:
        what = f"the code of project{'s' if len(code) > 1 else ''} {_names(code)} and {documents_phrase(docs)}"
    else:
        what = f"the code and docs of project{'s' if len(code) > 1 else ''} {_names(code)}"
    return f"Search {what}. {original}"


def instructions(projects, code_text) -> str:
    """The `instructions` for these projects. `code_text(lead, seen)` gives today's code text with its
    first sentence replaced by `lead`."""
    import ki_core  # noqa: PLC0415
    code, docs = split(projects)
    seen = f"Projects you can see: {', '.join(projects)}. " if projects else ""
    if not docs:
        return code_text("Code knowledge base over several repos (a Laravel API and its frontends). ", seen)
    listed = {t["name"] for t in ki_core.tools(projects)}
    if code:
        lead = (f"Code and documents: the code of project{'s' if len(code) > 1 else ''} {_names(code)}; "
                f"{documents_phrase(docs)}. ")
        read = _cheap_mixed(listed) if _cheap() else \
            " Read a document from a search hit with docs_get." if _reads() else ""
        return code_text(lead, "") + read
    doc = documents_phrase(docs)
    if _cheap():
        return _cheap_text(doc[4:] if doc.startswith("the ") else doc, listed)
    hints = [declared(n)[1].replace("by meaning and by words", _how()) for n in ordered(listed) if declared(n)[1]]
    return (f"Search over {doc[4:] if doc.startswith('the ') else doc}. "
            + ("Which tool: " + "; ".join(hints) + ". " if hints else "")
            + ("A hit is a lead: read its lines with docs_get before you rely on them." if _reads() else ""))


def _cheap() -> bool:
    """The setting `docs_instructions`."""
    import tuning  # noqa: PLC0415
    try:
        return tuning.value("docs_instructions") == "cheap"
    except Exception:  # noqa: BLE001 — as in by_content: never a failed initialize
        return False


def _cheap_mixed(listed: set[str]) -> str:
    """The cheap path over documents for a server that also holds code: one sentence after the code text, which
    names search and the exact search already."""
    import ki_core  # noqa: PLC0415
    first = [n for n in ordered(listed) if (getattr(ki_core.PLUGIN_TOOLS.get(n), "CHEAP", None) or {}).get(n)][:1]
    path = first + [n for n in ("grep", "docs_grep") if n in listed][:1] + [n for n in ("search",) if n in listed]
    if not path:
        return ""
    short = "" if ki_core.docs_brief_listed() else " (`detail: false`)"
    return f" Documents, cheapest first: {', '.join(path)}{short}" + (
        ", then docs_get only at a hit's name:line." if _reads() else ".")


def _cheap_text(doc: str, listed: set[str]) -> str:
    """The documents text that puts the cheapest path first. Paid in every session: each word counts."""
    import ki_core  # noqa: PLC0415
    import tuning  # noqa: PLC0415
    phrases = []
    for name in ordered(listed):
        mod = ki_core.PLUGIN_TOOLS.get(name)
        text = (getattr(mod, "CHEAP", None) or {}).get(name)
        if text:
            phrases.append(text)
    for name, text in CHEAP.items():
        if name not in listed:
            continue
        phrases.append(text)
        if name in ("grep", "docs_grep") and tuning.value("docs_check") == "on":
            phrases.append(f"does each of these documents say X -> {name} with `docs`")
    ask = "" if ki_core.docs_brief_listed() else "Ask for the short form (`detail: false`). "
    path = "Cheapest path first: " + "; ".join(phrases) + ". " if phrases else ""
    return (f"Search over {doc}. {path}{ask}A line quoted with its "
            "number, or a value marked `verified`, was read in the document text: do not read it again.")


def ordered(names) -> list[str]:
    """Tool names in the order a documents text gives them: search, the document tools, the rest."""
    def rank(n: str) -> tuple[int, int, str]:
        kinds, _ = declared(n)
        order = list(CONTENT).index(n) if n in CONTENT else len(CONTENT)
        return (0 if n == "search" else 1 if kinds == DOCS else 2, order, n)      # by name last: the same text each time
    return sorted(names, key=rank)


def compose(tools: list[dict], projects) -> list[dict]:
    """The tool list for these projects: without the tools that cannot answer, `search` saying what it
    searches, and on a documents-only view the document tools first and loaded up front."""
    kinds = served(projects)
    out = [t for t in tools if declared(t["name"])[0] & kinds]
    out = [{**t, "description": search_description(t["description"], projects)} if t["name"] == "search" else t
           for t in out]
    if kinds == DOCS:
        rank = {n: i for i, n in enumerate(ordered([t["name"] for t in out]))}
        out.sort(key=lambda t: rank[t["name"]])
        out = [{**t, "_meta": {**(t.get("_meta") or {}), "anthropic/alwaysLoad": True}}
               if t["name"] == "docs_get" else t for t in out]
    return out
