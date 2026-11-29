#!/usr/bin/env python3
"""Docs search on question sets it was not tuned on, split by corpus part and by question type.

Why this script exists
----------------------
bench/pg_docs_bench.py runs one set of 48 questions, and the search was tuned on that set. This one runs
any number of question files (written by people or agents who did not see the search) through the
`search` tool, one configuration per run, and a second call prints the configurations side by side:
overall, per file (a part of the corpus) and per question type.

  run:     KI_DATABASE_URL=... KI_PG_SCHEMA=... [KI_DOCS_FUSION=...] python bench/pg_docs_eval.py run <out.json> <questions.json>...
  run qmd: python bench/pg_docs_eval.py qmd <qmd index dir> <out.json> <questions.json>...
  report:  python bench/pg_docs_eval.py report <name>=<out.json>...

A question file: {"queries": [{id, type, query, expected_files}], "no_answer": [{id, type, query}]}.
Numbers: recall@5 and MRR over the answerable questions (a refused answer finds nothing), "wrong" = the
share of all questions that got a confident wrong answer (a no-answer question answered, or an answerable
one whose first file is not an expected one), "refused" = answerable questions turned away.
"""
from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import sys
import time
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "bin"))

N = 10


def load(files: list[str]) -> list[dict]:
    out = []
    for f in files:
        part = os.path.basename(f).removesuffix(".json")
        d = json.load(open(f, encoding="utf-8"))
        for x in d.get("queries", []):
            out.append({"part": part, "kind": "gold", "type": x.get("type", "?"), "id": x["id"],
                        "query": x["query"], "expected": x["expected_files"]})
        for x in d.get("no_answer", []):
            out.append({"part": part, "kind": "none", "type": "no-answer " + x.get("type", "?"), "id": x["id"],
                        "query": x["query"], "expected": []})
    return out


def paths(text: str) -> list[str]:
    out = []
    for p in re.findall(r"(?m)^qmd://([^\s:]+)", text):
        if p not in out:
            out.append(p)
    return out


def judge(q: dict, text: str, seconds: float) -> dict:
    import docs_grade
    refused = docs_grade.REFUSED_MARK in text
    ps = [] if refused else paths(text)
    r = {**{k: q[k] for k in ("part", "kind", "type", "id")}, "refused": refused, "top": ps[:N], "ms": round(seconds * 1000)}
    if q["kind"] == "gold":
        ranks = [ps.index(e) + 1 for e in q["expected"] if e in ps]
        r["first"] = min(ranks) if ranks else None
        r["found5"] = sum(1 for e in q["expected"] if e in ps[:5]) / len(q["expected"])
    return r


def run_pg(out_path: str, files: list[str]) -> int:
    import ki_core
    rows = []
    with mock.patch.object(ki_core, "ALIASES", {}), mock.patch.object(ki_core, "HOME_PROJECTS", []):
        for q in load(files):
            t = time.perf_counter()
            text = ki_core.search_docs({"q": q["query"], "project": "all", "limit": N, "refuse": True})
            rows.append(judge(q, text, time.perf_counter() - t))
    json.dump(rows, open(out_path, "w"), indent=1, ensure_ascii=False)
    print(f"{len(rows)} questions -> {out_path}")
    return 0


def run_qmd(qdir: str, out_path: str, files: list[str]) -> int:
    import docs_grade
    import ki_core
    import query_build
    import warm
    env = {**os.environ, "INDEX_PATH": os.path.join(qdir, "index.sqlite"), "QMD_CONFIG_DIR": os.path.join(qdir, "cfg"),
           "NO_COLOR": "1"}
    env.pop("KI_DATABASE_URL", None)
    os.environ.pop("KI_DATABASE_URL", None)
    qindex = os.path.join(qdir, "index.sqlite")

    def text_of(q: str, lex_only: bool = False) -> str:
        doc = query_build.build(q, want_vector=not lex_only)
        p = subprocess.run(["qmd", "query", doc, "--no-rerank", "--format", "json", "-n", str(N)], cwd=qdir, env=env,
                           capture_output=True, text=True, timeout=600)
        m = re.search(r"(?m)^\[", p.stdout)
        hits = json.loads(p.stdout[m.start():]) if m else []
        return warm.format_hits([h for h in hits if "ki_contracts-" not in h["file"]][:N])

    rows = []
    with mock.patch.object(docs_grade, "open_index",
                           lambda ki, collections=None, skip_prefix="": docs_grade.Index(qindex, collections, skip_prefix)):
        for q in load(files):
            t = time.perf_counter()
            raw = text_of(q["query"])
            text = ki_core._judge({"q": q["query"]}, q["query"], raw, lambda extra: text_of(q["query"], True), None)
            rows.append(judge(q, text, time.perf_counter() - t))
    json.dump(rows, open(out_path, "w"), indent=1, ensure_ascii=False)
    print(f"{len(rows)} questions -> {out_path}")
    return 0


def metrics(rows: list[dict]) -> str:
    gold = [r for r in rows if r["kind"] == "gold"]
    none = [r for r in rows if r["kind"] == "none"]
    wrong = sum(1 for r in none if not r["refused"]) + sum(1 for r in gold if not r["refused"] and r["first"] != 1)
    parts = []
    if gold:
        parts.append(f"R@5 {statistics.mean(r['found5'] for r in gold):.2f}  MRR "
                     f"{statistics.mean(1 / r['first'] if r['first'] else 0.0 for r in gold):.2f}  "
                     f"first {sum(1 for r in gold if r['first'] == 1):3d}/{len(gold):<3d} refused {sum(1 for r in gold if r['refused']):2d}")
    else:
        parts.append(" " * 44)
    if none:
        parts.append(f"answered {sum(1 for r in none if not r['refused']):2d}/{len(none):<2d}")
    parts.append(f"wrong {wrong / len(rows):.2f}")
    return "  ".join(parts)


def report(specs: list[str]) -> int:
    runs = {s.split("=", 1)[0]: json.load(open(s.split("=", 1)[1])) for s in specs}
    width = max(map(len, runs))
    first = next(iter(runs.values()))
    groups = [("ALL", lambda r: True)]
    groups += [(f"part {p}", (lambda p: lambda r: r["part"] == p)(p)) for p in dict.fromkeys(r["part"] for r in first)]
    groups += [(f"type {t}", (lambda t: lambda r: r["type"] == t)(t)) for t in dict.fromkeys(r["type"] for r in first)]
    for title, keep in groups:
        print(f"\n== {title} ({sum(1 for r in first if keep(r))} questions)")
        for name, rows in runs.items():
            print(f"  {name:<{width}}  {metrics([r for r in rows if keep(r)])}")
    print("\nmedian ms per search: " + ", ".join(
        f"{n} {statistics.median(r['ms'] for r in rows):.0f}" for n, rows in runs.items()))
    return 0


def main() -> int:
    a = sys.argv[1:]
    if len(a) >= 3 and a[0] == "run":
        return run_pg(a[1], a[2:])
    if len(a) >= 4 and a[0] == "qmd":
        return run_qmd(a[1], a[2], a[3:])
    if len(a) >= 2 and a[0] == "report":
        return report(a[1:])
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
