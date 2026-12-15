#!/usr/bin/env python3
"""Provenance check on a real index: is the list of sources of an answer complete and true?

`_meta["ki/provenance"]` of a tool result says where the answer came from (docs/tools.md, "Provenance"). A
gateway that rates what an agent reads relies on that list, so this script measures it on your own index,
without a model in the loop. It calls the real tools through the server's own message handler and reads
each answer twice: the list the server gave, and the paths the text of the answer shows.

Four numbers per tool:
  complete   share of the answers that name a source or a project and say `coverage: complete`
  true       share of the listed sources that are a real file of the project (a path cut short or a place
             that does not exist fails here)
  found      share of the file paths the answer's text shows that are in the list (a path the text shows
             and the list lacks is a source the gateway would not see)
  project    share of the listed sources that name their project (a doc of no project: its collection)

Criterion, fixed before the first run (2026-12-15): over all the calls complete >= 0.95, true >= 0.98,
found >= 0.95, project >= 0.90. The exit code is 1 when one of them is missed.

The calls are made from the index itself, so no question file is needed: the projects of the config, the
most depended-on symbols of each (`repo_map`), words of their names for the searches. `--questions` adds a
file of docs questions (`{"queries": [{"query": ...}]}`, as bench/search_baseline.py reads it).

  set -a; . ./.env.pg; set +a
  .venv/bin/python bench/provenance_eval.py [--per-project 4] [--questions bench/local/golden-ki.json] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "bin"))

import ki_core  # noqa: E402
import mcp_rpc  # noqa: E402

CRITERION = {"complete": 0.95, "true": 0.98, "found": 0.95, "project": 0.90}
# A file path as an answer shows it: at least one folder, a name, an extension. Wider than the server's own
# patterns on purpose: this is the independent reading of the text.
PATH = re.compile(r"(?<![\w/.@\[\]()+~-])((?:[\w@.\[\]()+~-]+/)+[\w@.\[\]+~-]+\.[A-Za-z][A-Za-z0-9]{0,5})(?![\w/-])")
GREP_ROW = re.compile(r"^[A-Za-z0-9][\w.-]*:((?:[\w@.\[\]()+~-]+/)*[\w@.\[\]+~-]+\.\w+):\d+:")
SYMBOL = re.compile(r"^- ([A-Za-z_]\w+) \(")


def call(name: str, args: dict) -> tuple[str, dict | None]:
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    reply = mcp_rpc.handle_message(
        msg, call=lambda n, a: ki_core.call_tool(n, a), instructions=lambda: "",
        provenance=lambda text, want, led: ki_core.provenance(text, None, want, led))
    result = reply.get("result") or {}
    text = (result.get("content") or [{}])[0].get("text", "")
    if result.get("isError"):
        return text, None
    return text, (result.get("_meta") or {}).get(ki_core.PROVENANCE_KEY) or {}


def is_file(src: dict, roots: dict) -> bool:
    """The source is a real file: a doc the server can open, or a path inside a code folder of its project
    (of any project when it names none)."""
    if src["kind"] == "doc":
        coll = f"{ki_core.COLLECTION}-{src['project']}" if src.get("project") else src.get("collection")
        return bool(coll) and ki_core._doc_file(coll, src["path"]) is not None
    head, _, rest = src["path"].partition("/")
    names = [src["project"]] if src.get("project") else list(roots)
    for name in names:
        for base, folder in roots.get(name, []):
            if base and base == head and rest and os.path.isfile(os.path.join(folder, rest)):
                return True
    return False


def shown_paths(text: str) -> set[str]:
    """The file paths the tool's own rows show. The text of a doc hit (from its `qmd://` head line to the
    next `=== section ===`) is quoted text: the doc is the source, a path it mentions is not."""
    out, quoted = set(), False
    for row in text.split("\n"):
        if row.startswith("qmd://"):
            quoted = True
        elif row.startswith("=== "):
            quoted = False
        if quoted or row.startswith(("[files on this machine", "[provenance")):
            continue
        site = GREP_ROW.match(row)
        if site:                              # a row of code_grep: the matched line after the place is code
            out.add(site.group(1))
            continue
        for m in PATH.finditer(row):
            p = m.group(1)
            if "://" in row[max(0, m.start() - 8):m.start() + 1] and not row.lstrip().startswith("qmd://"):
                continue                      # a web address, not a file of a project
            out.add(p.lstrip("./"))
    return out


def listed(path: str, sources: list[dict]) -> bool:
    return any(path.endswith(s["path"]) or s["path"].endswith(path) for s in sources)


def plan(per_project: int, questions: list[str]) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = [("repo_map", {}), ("connections", {}), ("problems", {})]
    words: list[str] = []
    for project in sorted(ki_core.PROJECTS):
        text, facts = call("repo_map", {"project": project})
        if facts is None:
            continue
        calls.append(("repo_map", {"project": project}))
        symbols = []
        for row in text.split("\n"):
            m = SYMBOL.match(row)
            if m and m.group(1) not in symbols:
                symbols.append(m.group(1))
        for sym in symbols[:per_project]:
            calls += [("graph_explain", {"symbol": sym, "project": project}),
                      ("graph_affected", {"symbol": sym, "project": project}),
                      ("code_grep", {"pattern": sym, "project": project, "limit": 20})]
            word = re.sub(r"(Controller|Service|Resource|Model)$", "", sym)
            if len(word) > 3:
                words.append(word)
                calls += [("contracts_search", {"query": word}),
                          ("search", {"q": word, "project": project}),
                          ("search", {"q": word, "domain": "code"})]
        if len(symbols) >= 2:
            calls += [("graph_routes", {"from": symbols[0], "to": symbols[1], "project": project}),
                      ("graph_path", {"from": symbols[0], "to": symbols[1], "project": project})]
    calls += [("search", {"q": q, "domain": "docs"}) for q in questions]
    if len(calls) >= 6:      # the same calls again inside a batch: the list must hold up there too
        calls.append(("batch", {"calls": [{"tool": n, "args": a} for n, a in calls[3:7]]}))
    return calls


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--per-project", type=int, default=4)
    ap.add_argument("--questions")
    ap.add_argument("--json")
    args = ap.parse_args()
    questions = []
    if args.questions:
        with open(args.questions, encoding="utf-8") as f:
            questions = [q["query"] for q in json.load(f)["queries"]]
    roots = ki_core.code_roots(sorted(ki_core.PROJECTS))
    rows, misses = {}, []
    for name, a in plan(args.per_project, questions):
        text, facts = call(name, a)
        r = rows.setdefault(name, {"calls": 0, "errors": 0, "named": 0, "complete": 0, "sources": 0, "true": 0,
                                   "project": 0, "shown": 0, "found": 0})
        r["calls"] += 1
        if facts is None:
            r["errors"] += 1
            continue
        sources = facts.get("sources") or []
        if sources or facts.get("projects"):
            r["named"] += 1
            r["complete"] += facts.get("coverage") == "complete"
        for s in sources:
            r["sources"] += 1
            r["project"] += bool(s.get("project") or s.get("collection"))
            ok = is_file(s, roots)
            r["true"] += ok
            if not ok and len(misses) < 40:
                misses.append(("not a file", name, json.dumps(a, ensure_ascii=False)[:70], f"{s.get('project')}:{s['path']}"))
        for p in shown_paths(text):
            r["shown"] += 1
            ok = listed(p, sources)
            r["found"] += ok
            if not ok and len(misses) < 40:
                misses.append(("not listed", name, json.dumps(a, ensure_ascii=False)[:70], p))
    total = {k: sum(r[k] for r in rows.values()) for k in next(iter(rows.values()))}

    def share(r: dict, top: str, bottom: str) -> float | None:
        return r[top] / r[bottom] if r[bottom] else None

    def numbers(r: dict) -> dict:
        return {"complete": share(r, "complete", "named"), "true": share(r, "true", "sources"),
                "found": share(r, "found", "shown"), "project": share(r, "project", "sources")}

    def cell(v) -> str:
        return "—" if v is None else f"{v:.3f}"
    print("| Tool | calls | errors | sources | complete | true | found | project |")
    print("|---|---|---|---|---|---|---|---|")
    for name in sorted(rows) + ["ALL"]:
        r = total if name == "ALL" else rows[name]
        n = numbers(r)
        print(f"| `{name}` | {r['calls']} | {r['errors']} | {r['sources']} | {cell(n['complete'])} | {cell(n['true'])} "
              f"| {cell(n['found'])} | {cell(n['project'])} |")
    got = numbers(total)
    failed = [k for k, least in CRITERION.items() if got[k] is None or got[k] < least]
    print("\nCriterion: " + ", ".join(f"{k} >= {v}" for k, v in CRITERION.items()))
    print("VERDICT: " + ("PASS" if not failed else "FAIL (" + ", ".join(failed) + ")"))
    if misses:
        print("\nFirst misses:")
        for m in misses:
            print("  " + " | ".join(m))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"criterion": CRITERION, "total": total, "numbers": got, "tools": rows, "misses": misses}, f, indent=1)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
