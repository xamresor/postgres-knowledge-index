#!/usr/bin/env python3
"""Docs search, Postgres against qmd, on the same corpus and the same questions.

Why this script exists
----------------------
bench/search_baseline.py measures one backend through the qmd CLI. The Postgres backend must answer like
qmd, so this runs both side by side: qmd over a copy of a built qmd index, and the Postgres docs tables
filled from the same staged folders (`bin/pg_docs.py sync`). Both go through the same refusal check
(bin/ki_core.py `_judge`), so the numbers are those of the `search` tool.

Per backend: recall@5, MRR, confident wrong (as bench/search_baseline.py counts them), with the check
(`tool`) and without it (`raw`). Between the backends: in how many questions the first file is the same.
Timings: one docs search per mode (lex, vec, hybrid) through qmd's long-lived MCP worker and through
Postgres, both warm, median of 5.

  KI_DATABASE_URL=... KI_PG_SCHEMA=ki_bench KI_EMBED_URL=... \\
  python bench/pg_docs_bench.py <qmd index dir: index.sqlite + cfg/index.yml> <questions dir> <out.json>

The qmd index is opened through INDEX_PATH and QMD_CONFIG_DIR: use a copy, qmd may write to it.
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

import docs_grade  # noqa: E402
import ki_core  # noqa: E402
import pg_docs  # noqa: E402
import query_build  # noqa: E402
import warm  # noqa: E402

N = 10


def qmd_hits(doc: str, env: dict, cwd: str) -> list[dict]:
    p = subprocess.run(["qmd", "query", doc, "--no-rerank", "--format", "json", "-n", str(N)], cwd=cwd, env=env,
                       capture_output=True, text=True, timeout=600)
    m = re.search(r"(?m)^\[", p.stdout)
    return json.loads(p.stdout[m.start():]) if m else []


def paths(text: str) -> list[str]:
    out = []
    for p in re.findall(r"(?m)^qmd://([^\s:]+)", text):
        if p not in out:
            out.append(p)
    return out


def metrics(rows: list[dict]) -> dict:
    """bench/search_baseline.py `metrics`, the same counts."""
    gold = [r for r in rows if r["kind"] == "gold"]
    none = [r for r in rows if r["kind"] == "none"]
    confident = lambda r: bool(r["top"]) and not r.get("refused")  # noqa: E731
    wrong_none = sum(1 for r in none if confident(r))
    wrong_gold = sum(1 for r in gold if confident(r) and r.get("first") != 1)
    return {"recall5": statistics.mean(r["found5"] for r in gold), "mrr": statistics.mean(
        1 / r["first"] if r["first"] else 0.0 for r in gold), "wrong": (wrong_none + wrong_gold) / len(rows),
        "wrong_none": wrong_none, "n_none": len(none), "wrong_gold": wrong_gold, "n_gold": len(gold),
        "refused_gold": sum(1 for r in gold if r.get("refused"))}


def row(x: dict, kind: str, text: str) -> dict:
    refused = docs_grade.REFUSED_MARK in text
    ps = [] if refused else paths(text)
    r = {"id": x["id"], "kind": kind, "top": ps[:N], "refused": refused, "first_file": (paths(text) or [None])[0]}
    if kind == "gold":
        exp = x["expected_files"]
        ranks = [ps.index(e) + 1 for e in exp if e in ps]
        r["first"] = min(ranks) if ranks else None
        r["found5"] = sum(1 for e in exp if e in ps[:5]) / len(exp)
    return r


def main() -> int:
    qdir, qsdir, out_path = sys.argv[1:4]
    env = {**os.environ, "INDEX_PATH": os.path.join(qdir, "index.sqlite"), "QMD_CONFIG_DIR": os.path.join(qdir, "cfg"),
           "NO_COLOR": "1"}
    env.pop("KI_DATABASE_URL", None)
    gold = json.load(open(os.path.join(qsdir, "golden-ki.json")))["queries"]
    noans = json.load(open(os.path.join(qsdir, "no-answer-ki.json")))["queries"]
    questions = [("gold", x) for x in gold] + [("none", x) for x in noans]
    qindex = os.path.join(qdir, "index.sqlite")

    patches = [mock.patch.object(ki_core, "ALIASES", {}), mock.patch.object(ki_core, "HOME_PROJECTS", [])]
    for p in patches:
        p.start()

    def qmd_text(q: str, lex_only: bool = False) -> str:
        doc = query_build.build(q, want_vector=not lex_only)
        hits = qmd_hits(doc, env, qdir)
        hits = [h for h in hits if "ki_contracts-" not in h["file"]]
        return warm.format_hits(hits[:N])

    def qmd_tool(q: str) -> tuple[str, str]:
        raw = qmd_text(q)
        with mock.patch.object(docs_grade, "open_index",
                               lambda ki, collections=None, skip_prefix="": docs_grade.Index(qindex, collections, skip_prefix)), \
                mock.patch.dict(os.environ, {"KI_DATABASE_URL": ""}):
            judged = ki_core._judge({"q": q}, q, raw, lambda extra: qmd_text(q, lex_only=True), None)
        return raw, judged

    def pg_tool(q: str) -> tuple[str, str]:
        raw = ki_core.search_docs({"q": q, "project": "all", "limit": N, "refuse": False})
        judged = ki_core.search_docs({"q": q, "project": "all", "limit": N, "refuse": True})
        return raw, judged

    res = {"qmd-raw": [], "qmd-tool": [], "pg-raw": [], "pg-tool": []}
    for kind, x in questions:
        for name, fn in (("qmd", qmd_tool), ("pg", pg_tool)):
            raw, judged = fn(x["query"])
            res[f"{name}-raw"].append(row(x, kind, raw))
            res[f"{name}-tool"].append(row(x, kind, judged))
        print(x["id"], res["qmd-raw"][-1]["first_file"], res["pg-raw"][-1]["first_file"], flush=True)
    same = sum(1 for a, b in zip(res["qmd-raw"], res["pg-raw"]) if a["first_file"] == b["first_file"])
    summary = {k: metrics(v) for k, v in res.items()}
    summary["same_first_file"] = f"{same} of {len(questions)}"
    summary["differing_first_file"] = [(a["id"], a["first_file"], b["first_file"])
                                       for a, b in zip(res["qmd-raw"], res["pg-raw"]) if a["first_file"] != b["first_file"]]
    summary["timings_ms"] = timings(env, qdir)
    json.dump({"summary": summary, "rows": res}, open(out_path, "w"), indent=1, ensure_ascii=False)
    print(json.dumps(summary, indent=1, ensure_ascii=False))
    return 0


def timings(env: dict, qdir: str) -> dict:
    """Median ms of one docs search per mode, warm, through qmd's MCP worker and through Postgres."""
    q = "which setting says how many seconds an answer of the permission webhook is kept"
    out = {}
    saved = {k: os.environ.get(k) for k in ("INDEX_PATH", "QMD_CONFIG_DIR")}
    os.environ.update(INDEX_PATH=env["INDEX_PATH"], QMD_CONFIG_DIR=env["QMD_CONFIG_DIR"])
    worker = warm.QmdWorker(qdir)
    try:
        for mode in ("lex", "vec", "hybrid"):
            searches, _ = ki_core._searches({"mode": mode}, q)
            worker.query(searches, [], 5, None, rerank=False)   # warm
            ts = []
            for _ in range(5):
                t = time.perf_counter()
                worker.query(searches, [], 5, None, rerank=False)
                ts.append((time.perf_counter() - t) * 1000)
            out[f"qmd-worker {mode}"] = round(statistics.median(ts), 1)
    finally:
        worker.kill()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    for mode in ("lex", "vec", "hybrid"):
        ki_core._docs_hits({"mode": mode, "limit": 5}, q)   # warm
        ts = []
        for _ in range(5):
            t = time.perf_counter()
            ki_core._docs_hits({"mode": mode, "limit": 5}, q)
            ts.append((time.perf_counter() - t) * 1000)
        out[f"postgres {mode}"] = round(statistics.median(ts), 1)
    return out


if __name__ == "__main__":
    raise SystemExit(main())
