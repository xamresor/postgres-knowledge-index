#!/usr/bin/env python3
"""Measure settings on your own documents: is the expected document in the top 5, and how big is the answer?

Retrieval only: the questions go to the real `search` tool (bin/ki_core.search, domain docs), as an agent's
call would. No model is asked anything, so a run costs nothing but time.

  ki settings measure <questions.json> [--variant "<name>: key=value, key=value"]... [--project <p>]
  python3 bin/tune_eval.py ...       the same without the ki command

It grew out of bench/search_baseline.py (recall@5 of the docs search on a fixed question set).

A variant is a set of values tried together. Keys:
  a setting of the registry (`ki settings show`)   e.g. docs_fusion=qmd. It wins over the project, its profile
                                                   and the server for this run. A setting that needs a
                                                   rebuild (chunking, ocr_langs, ...) cannot be tried this
                                                   way: build a second KI home with it and name it with home=
  mode=auto|lex|vec                                the kind of search of the call (keywords, vectors, both)
  limit=<n>                                        hits per call (default 5)
  refuse=0                                         plain nearest hits, no "no document answers" refusal
  home=<folder>                                    another KI home (KI_HOME), e.g. built with other settings
  schema=<name>                                    another Postgres schema (KI_PG_SCHEMA)
Without --variant one variant runs: "now", the settings as they are.

The question file (JSON):
  {"questions": [{"id": "q1", "q": "Which variable sets the OCR languages?",
                  "doc": "configuration.md", "text": "KI_OCR_LANGS"}]}
`doc` is the end of the expected file's path (or a list of them: any one counts); `text` (optional) must
appear in the answer, case and diacritics ignored. `project` (optional) scopes the question.
bench/tune-questions.example.json asks about this repository's own docs.

Printed per variant: expected document in the top 5 (and first), expected text in the answer, the answer
size in characters (mean and largest) and about how many tokens that is (characters / 4).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import subprocess
import sys
import unicodedata

BIN = os.path.dirname(os.path.abspath(__file__))

CALL_KEYS = {"mode", "limit", "refuse"}
ENV_KEYS = {"home": "KI_HOME", "schema": "KI_PG_SCHEMA"}


def parse_variant(text: str) -> dict:
    """'name: a=b, c=d' -> {"name", "settings", "call", "env"}; ValueError names a bad key."""
    sys.path.insert(0, BIN)
    import tuning
    name, sep, rest = text.partition(":")
    if not sep:
        name, rest = text, text
    out = {"name": name.strip() or "variant", "settings": {}, "call": {}, "env": {}}
    for part in filter(None, (p.strip() for p in rest.split(","))):
        key, eq, val = part.partition("=")
        key, val = key.strip(), val.strip()
        if not eq:
            raise ValueError(f"{part!r}: use key=value")
        if key in CALL_KEYS:
            out["call"][key] = val
        elif key in ENV_KEYS:
            out["env"][ENV_KEYS[key]] = os.path.abspath(os.path.expanduser(val)) if key == "home" else val
        elif key in tuning.REGISTRY:
            t = tuning.REGISTRY[key]
            out["settings"][key] = tuning.check_value(t, val)
            if t.applies == "rebuild":
                raise ValueError(f"{key} needs a rebuild: build a KI home with it and pass home=<folder>")
        else:
            raise ValueError(f"unknown key {key!r} (settings: {', '.join(tuning.REGISTRY)}; "
                             f"also {', '.join(sorted(CALL_KEYS | set(ENV_KEYS)))})")
    return out


def fold(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().casefold()


def docs_of(answer: str) -> list[str]:
    """The files of a docs answer, in order, once each (`qmd://<collection>/<path>:<line>` lines)."""
    seen = []
    for m in re.finditer(r"(?m)^qmd://(\S+?)(?::\d+)?(?:\s|$)", answer):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def matches(path: str, want: str) -> bool:
    path, want = path.lower(), want.lower().lstrip("/")
    return path.endswith(want) or path.endswith(want + ".md")


def child(variant: dict, questions: list[dict], project: str | None) -> list[dict]:
    """Runs in its own process (the env of the variant is set before ki_core is imported)."""
    sys.path.insert(0, BIN)
    import tuning
    tuning.OVERRIDE.update(variant["settings"])
    import ki_core
    rows = []
    for q in questions:
        args = {"q": q["q"], "domain": "docs", "limit": int(variant["call"].get("limit", 5))}
        if variant["call"].get("mode"):
            args["mode"] = variant["call"]["mode"]
        if variant["call"].get("refuse") == "0":
            args["refuse"] = False
        if q.get("project") or project:
            args["project"] = q.get("project") or project
        try:
            answer = ki_core.search(args)
        except Exception as e:  # noqa: BLE001 — one failed question is a row, not the end of the run
            answer = f"(failed: {e})"
        files = docs_of(answer)[:5]
        want = q["doc"] if isinstance(q.get("doc"), list) else [q.get("doc")] if q.get("doc") else []
        rank = next((i + 1 for i, f in enumerate(files) if any(matches(f, w) for w in want)), None)
        rows.append({"id": q.get("id"), "rank": rank, "chars": len(answer),
                     "text": (fold(q["text"]) in fold(answer)) if q.get("text") else None})
    return rows


def summary(name: str, rows: list[dict]) -> str:
    n = len(rows)
    top5 = sum(1 for r in rows if r["rank"])
    first = sum(1 for r in rows if r["rank"] == 1)
    texts = [r for r in rows if r["text"] is not None]
    chars = [r["chars"] for r in rows] or [0]
    text_cell = f"{sum(1 for r in texts if r['text'])}/{len(texts)}" if texts else "-"
    return (f"| {name} | {top5}/{n} | {first}/{n} | {text_cell} | {statistics.mean(chars):,.0f} | {max(chars):,} "
            f"| {statistics.mean(chars) / 4:,.0f} |")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("questions")
    ap.add_argument("--variant", action="append", default=[])
    ap.add_argument("--project")
    ap.add_argument("--json", help="also write the rows of every question here")
    ap.add_argument("--child", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    with open(a.questions, encoding="utf-8") as f:
        questions = json.load(f)["questions"]
    if a.child:
        print(json.dumps(child(json.loads(a.child), questions, a.project)))
        return 0
    try:
        variants = [parse_variant(v) for v in a.variant] or [parse_variant("now:")]
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    lines = ["| Variant | expected doc in top 5 | first | expected text in answer | answer chars, mean "
             "| largest | ≈ tokens, mean |", "|---|---|---|---|---|---|---|"]
    out = {}
    for v in variants:
        cmd = [sys.executable, os.path.abspath(__file__), a.questions, "--child", json.dumps(v)]
        if a.project:
            cmd += ["--project", a.project]
        p = subprocess.run(cmd, env={**os.environ, **v["env"]}, capture_output=True, text=True, timeout=3600)
        if p.returncode != 0:
            print(f"error: variant {v['name']}: {p.stderr.strip()[-500:]}", file=sys.stderr)
            return 1
        rows = json.loads(p.stdout.strip().splitlines()[-1])
        out[v["name"]] = rows
        lines.append(summary(v["name"], rows))
    print(f"{len(questions)} questions\n")
    print("\n".join(lines))
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
