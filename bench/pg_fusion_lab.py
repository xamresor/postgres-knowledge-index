#!/usr/bin/env python3
"""Which way of joining the keyword and the vector results finds the right document first?

Why this script exists
----------------------
The docs search copies qmd: one keyword list per content word of the question, one vector list, joined
by reciprocal rank fusion where the first list weighs double and a first place in any list adds a
bonus. A question of six words gives six one-word lists against one vector list, and a document that
is first for one word alone gets the bonus. This script measures other ways on the same questions,
without changing the search: it reads the lists once and joins them in several ways.

  KI_DATABASE_URL=... KI_EMBED_URL=... python bench/pg_fusion_lab.py <questions dir> [<schema> [<schema of section chunks>]]

Prints recall@5, MRR and how many of the answerable questions have an expected file first.
"""
from __future__ import annotations

import json
import os
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "bin"))

import pg  # noqa: E402
import pg_docs  # noqa: E402
import pg_lex  # noqa: E402
import query_build  # noqa: E402

DEPTH = 20


def rrf(lists: list[list[str]], weights: list[float], k: int = 60, bonus: bool = False) -> list[str]:
    score: dict[str, float] = {}
    top: dict[str, int] = {}
    for w, items in zip(weights, lists):
        for rank, f in enumerate(items):
            score[f] = score.get(f, 0.0) + w / (k + rank + 1)
            top[f] = min(top.get(f, rank), rank)
    if bonus:
        for f in score:
            score[f] += 0.05 if top[f] == 0 else 0.02 if top[f] <= 2 else 0.0
    return sorted(score, key=lambda f: -score[f])


def main() -> int:
    qsdir = sys.argv[1]
    schema = sys.argv[2] if len(sys.argv) > 2 else "ki_bench"
    schema_sec = sys.argv[3] if len(sys.argv) > 3 else ""
    gold = json.load(open(os.path.join(qsdir, "golden-ki.json")))["queries"]
    db = pg.connect(schema=schema)
    db_sec = pg.connect(schema=schema_sec) if schema_sec else None
    emb = pg_docs.embedder()
    colls = [r[0] for r in db.execute("SELECT name FROM doc_collections WHERE include_by_default")]
    files = {r[0]: f"{r[1]}/{r[2]}" for r in db.execute("SELECT id, collection, path FROM doc_documents WHERE active")}
    vectors = emb.embed_queries([x["query"] for x in gold])

    data = []
    for x, v in zip(gold, vectors):
        words = query_build.terms(x["query"])
        per_word, total = [], {}
        for w in words:
            match = pg_lex.fts5_query(w)
            ranked = pg_docs.bm25(db, match, 500) if match else []
            ranked = [(files[i], abs(s)) for i, s in ranked if i in files]
            per_word.append([f for f, _ in ranked[:DEPTH]])
            for f, s in ranked:
                total[f] = total.get(f, 0.0) + s
        per_word = [p for p in per_word if p]
        summed = sorted(total, key=lambda f: -total[f])[:DEPTH]
        vec = [h["displayPath"] for h in pg_docs.vec_search(db, v, emb.model, DEPTH, colls)]
        vec_sec = [h["displayPath"] for h in pg_docs.vec_search(db_sec, v, emb.model, DEPTH, colls)] if db_sec else []
        data.append({"x": x, "words": per_word, "sum": summed, "vec": vec, "sec": vec_sec})
        db.rollback()

    def ways(d: dict) -> dict[str, list[str]]:
        n = len(d["words"])
        out = {
            "qmd way: a list per word, first x2, bonus": rrf(d["words"] + [d["vec"]], [2.0] + [1.0] * n, bonus=True),
            "keywords only, a list per word": rrf(d["words"], [2.0] + [1.0] * max(0, n - 1), bonus=True),
            "keywords only, one summed BM25 list": d["sum"],
            "vectors only": d["vec"],
            "summed BM25 + vectors, equal": rrf([d["sum"], d["vec"]], [1.0, 1.0]),
            "summed BM25 + vectors x2": rrf([d["sum"], d["vec"]], [1.0, 2.0]),
            "summed BM25 x2 + vectors": rrf([d["sum"], d["vec"]], [2.0, 1.0]),
            "a list per word + vectors weighing as much as all words": rrf(d["words"] + [d["vec"]], [1.0] * n + [float(max(1, n))]),
        }
        if d["sec"]:
            out["vectors of section chunks only"] = d["sec"]
            out["summed BM25 + section vectors, equal"] = rrf([d["sum"], d["sec"]], [1.0, 1.0])
            out["summed BM25 + both vector lists"] = rrf([d["sum"], d["vec"], d["sec"]], [1.0, 1.0, 1.0])
            out["both vector lists"] = rrf([d["vec"], d["sec"]], [1.0, 1.0])
        return out

    table: dict[str, list[tuple[float, float, int]]] = {}
    misses: dict[str, list[str]] = {}
    for d in data:
        exp = d["x"]["expected_files"]
        for name, order in ways(d).items():
            ranks = [order.index(e) + 1 for e in exp if e in order[:10]]
            first = min(ranks) if ranks else None
            found5 = sum(1 for e in exp if e in order[:5]) / len(exp)
            table.setdefault(name, []).append((found5, 1 / first if first else 0.0, 1 if first == 1 else 0))
            if first != 1:
                misses.setdefault(name, []).append(f"{d['x']['id']}:{first}")
    print(f"{len(data)} answerable questions, schema {schema}" + (f" + {schema_sec}" if schema_sec else ""))
    print(f"{'recall@5':>9} {'MRR':>6} {'first':>6}  way")
    for name, rows in table.items():
        print(f"{statistics.mean(r[0] for r in rows):9.3f} {statistics.mean(r[1] for r in rows):6.3f} "
              f"{sum(r[2] for r in rows):3d}/{len(rows)}  {name}")
    if "-v" in sys.argv:
        for name, ids in misses.items():
            print(f"\n{name}: not first: {' '.join(ids)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
