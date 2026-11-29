#!/usr/bin/env python3
"""Coverage report: for each project, which languages its files are in and what the KI makes of them.

    lang_coverage.py [--json] code:<project>=<folder>[,<folder>...] docs:<project>=<folder> \
                     scip:<project>=<index file>[,<index file>...] ...

`ki coverage` and `ki status` call it with the folders of ki.projects.toml. One row per extension:
how many files, and the levels the KI gives them (bin/lang/: ast, routes, calls, data for code; text,
links for documents). A file no parser takes is a row with no level and the reason: no parser for the
extension, an external tool that is not installed, a document in a code folder (only `docs` folders
go into the docs search), or code in a docs folder that no `code` folder holds.

The levels are what the KI can give the language. `routes` still needs a `routes` setting in the
project, `calls` a `calls` setting. Code folders are walked through the build's own filter
(bin/project_files.py), so `vendor/`, `*.json` and secrets are not counted; docs folders skip
`node_modules/`, `.git/` and `vendor/`, as the docs build does. Paths only: no project file is read.

A `scip` spec names the SCIP indexes of a project (add-on `scip`, addons/scip/link_scip.py). A code extension
that the documents of an index cover gets the level `scip`. Only the document paths are decoded.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import lang  # noqa: E402
import scip_index  # noqa: E402
import parsers  # noqa: E402
import project_files  # noqa: E402

DOCS_SKIP = frozenset({"node_modules", ".git", "vendor"})


def _ext(name: str) -> str:
    return Path(name).suffix.lower()


def _code_files(folder: str):
    for _rel, path, kind in project_files.walk(folder):
        if kind == "file":
            yield path


def _docs_files(folder: str):
    for dirpath, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in DOCS_SKIP)
        for fn in sorted(files):
            path = os.path.join(dirpath, fn)
            if not os.path.islink(path) and os.path.isfile(path):
                yield path


def _doc_format(ext: str, langs: dict) -> tuple[str, list[str], str] | None:
    """(name, levels, why) of a document format, or None when no document parser knows `ext`."""
    known = langs.get(ext)
    if known is not None and known.role == "docs":
        return known.name, list(known.levels), ""
    mods = parsers.registry().get(ext)
    if not mods:
        return None
    name = mods[0].__name__.rsplit(".", 1)[-1]
    if parsers.runnable(Path("x" + ext)):
        return name, ["text"], ""
    tools = parsers.MISSING_TOOLS.get(ext) or ()
    return name, [], "install " + ", ".join(tools) if tools else "no tool"


def _rate(ext: str, in_code: bool, in_docs: bool, langs: dict) -> tuple[str, list[str], str]:
    levels: list[str] = []
    name, why = "-", "no parser"
    code = langs.get(ext)
    if in_code and code is not None and code.role != "docs":
        name, levels, why = code.name, list(code.levels), ""
    doc = _doc_format(ext, langs)
    if in_docs and doc is not None:
        dname, dlevels, dwhy = doc
        if levels:
            levels += [lv for lv in dlevels if lv not in levels]
        else:
            name, levels, why = dname, dlevels, dwhy
    elif in_code and not levels and doc is not None:
        name, why = doc[0], "a document in a code folder: list the folder in `docs`"
    elif in_docs and not levels and code is not None and code.role != "docs":
        name, why = code.name, "code outside the `code` folders"
    return name, levels, ("" if levels else why)


def _scip_extensions(paths: list[str]) -> set[str]:
    """The extensions of the files the documents of these SCIP indexes cover. An unreadable index adds none."""
    exts: set[str] = set()
    for path in paths:
        try:
            with open(path, "rb") as fh:
                exts |= {_ext(p) for p in scip_index.doc_paths(fh.read())}
        except (OSError, ValueError):
            continue
    return exts


def report(projects: dict[str, dict[str, list[str]]], scip: dict[str, list[str]] | None = None) -> dict:
    """projects: name -> {"code": [folder, ...], "docs": [folder, ...], "scip": [index, ...]};
    scip: more index files per project. -> name -> summary."""
    langs = lang.languages()
    out: dict[str, dict] = {}
    for name, spec in projects.items():
        indexed = _scip_extensions(list(spec.get("scip") or []) + list((scip or {}).get(name) or []))
        seen: dict[str, list] = {}          # real path -> [extension, in code, in docs]
        missing: list[str] = []
        for kind, walker in (("code", _code_files), ("docs", _docs_files)):
            for folder in spec.get(kind) or []:
                if not os.path.isdir(folder):
                    missing.append(folder)
                    continue
                for path in walker(folder):
                    entry = seen.setdefault(os.path.realpath(path), [_ext(path), False, False])
                    entry[1 if kind == "code" else 2] = True
        rows: dict[tuple, dict] = {}
        for ext, in_code, in_docs in seen.values():
            lname, levels, why = _rate(ext, in_code, in_docs, langs)
            if in_code and levels and ext in indexed and "scip" not in levels:
                levels = levels + ["scip"]
            row = rows.setdefault((ext, lname, tuple(levels), why),
                                  {"ext": ext, "language": lname, "files": 0, "levels": levels, "why": why})
            row["files"] += 1
        ordered = sorted(rows.values(), key=lambda r: (not r["levels"], -r["files"], r["ext"]))
        out[name] = {"files": len(seen), "unparsed": sum(r["files"] for r in ordered if not r["levels"]),
                     "rows": ordered, "missing": missing}
    return out


def render(rep: dict) -> str:
    lines = []
    for name, p in rep.items():
        lines.append(f"{name}: {p['files']} files, {p['unparsed']} not parsed")
        if p["rows"]:
            lines.append(f"  {'ext':12} {'language':22} {'files':>6}  levels")
        for r in p["rows"]:
            what = ", ".join(r["levels"]) if r["levels"] else f"not parsed: {r['why']}"
            lines.append(f"  {r['ext'] or '(none)':12} {r['language']:22} {r['files']:>6}  {what}")
        for folder in p["missing"]:
            lines.append(f"  not on disk: {folder}")
    return "\n".join(lines)


def parse_specs(specs: list[str]) -> dict[str, dict[str, list[str]]]:
    projects: dict[str, dict[str, list[str]]] = {}
    for spec in specs:
        kind, _, rest = spec.partition(":")
        name, _, folders = rest.partition("=")
        if kind not in ("code", "docs", "scip") or not name:
            raise SystemExit(f"bad spec {spec!r}: want code:<project>=<folder>[,...], docs:<project>=<folder>"
                             " or scip:<project>=<index file>[,...]")
        p = projects.setdefault(name, {"code": [], "docs": [], "scip": []})
        p[kind] += [f for f in folders.split(",") if f]
    return projects


def main(argv: list[str]) -> int:
    as_json = "--json" in argv
    rep = report(parse_specs([a for a in argv if a != "--json"]))
    print(json.dumps(rep, indent=1) if as_json else render(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
