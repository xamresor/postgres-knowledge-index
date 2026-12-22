#!/usr/bin/env python3
"""Publish a finished build into Postgres: the graph, the contract indexes, the route tables and (with
the add-on code-grep) the code text, in one transaction.

Why this module exists
----------------------
bin/ki builds in files (graph.json and the JSON indexes in graphify-out/, routes.<project>.json in the
data folder); the code is read where it lives (`--sources`, bin/project_files.py). The file backend serves those files. With KI_DATABASE_URL the
last step of the build copies them into the database here. Everything goes in one transaction: a
reader sees the previous build or the new one, and a failed publish (a broken file, a lost
connection) leaves the previous build in place.

A publish whose input signature (`--sig`, bin/ki's post-manifest) equals the last published one is
skipped, so a build that found nothing changed costs one query. The switch of the add-on code-grep is an
input too: it decides whether the code text is in the database.

CLI: pg_publish.py [--graph G] [--out DIR] [--routes P=FILE ...] [--repos P=DIR ...] [--sources FILE] [--sig S]
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import argparse
import json
import os
import sys
import time

import pg

INDEX_FILES = {"contracts": "contracts.json", "connections": "connections.json", "problems": "problems.json"}


def _read_json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def publish(db, graph: str | None = None, out: str | None = None, routes: dict[str, str] | None = None,
            repos: dict[str, str] | None = None, sig: str | None = None) -> dict:
    """Publish what is given; what is not given (None) keeps its published state. `routes`: project
    -> routes.<project>.json (every table; a project left out loses its table). `repos`: project ->
    code folders (every code project; one left out loses its files). -> what was done."""
    import addons
    import pg_code
    import pg_graph
    import pg_index
    done: dict = {}
    keep_code = addons.on("code-grep")
    if sig is not None:
        sig = f"{sig} code-grep={'on' if keep_code else 'off'}"
        row = db.execute("SELECT value FROM meta WHERE key = 'publish_sig'").fetchone()
        db.rollback()
        if row and row[0] == sig:
            return {"skipped": "inputs unchanged"}
    # read every file before the transaction: a broken file fails here and changes nothing
    g = _read_json(graph) if graph else None
    indexes = {}
    if out:
        for kind, name in INDEX_FILES.items():
            path = os.path.join(out, name)
            if os.path.exists(path):
                indexes[kind] = _read_json(path)
    tables = {p: _read_json(f) for p, f in (routes or {}).items()} if routes is not None else None
    t0 = time.monotonic()
    with db.transaction():
        if g is not None:
            done["graph_build"] = pg_graph.publish(db, g, source=graph)
        for kind, rows in indexes.items():
            pg_index.publish(db, kind, rows)
        done["indexes"] = sorted(indexes)
        if tables is not None:
            pg_index.publish_routes(db, tables)
            done["routes"] = sorted(tables)
        if keep_code:
            if repos is not None:
                done["code"] = pg_code.publish(db, repos)
        else:   # add-on off: the server keeps no copy of the code text
            done["code"] = {"cleared": pg_code.clear(db)}
        if sig is not None:
            db.execute("INSERT INTO meta VALUES ('publish_sig', %s) ON CONFLICT (key) DO UPDATE "
                       "SET value = EXCLUDED.value", (sig,))
    done["seconds"] = round(time.monotonic() - t0, 2)
    return done


def _pairs(items: list[str], what: str) -> dict[str, str]:
    out = {}
    for item in items:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise SystemExit(f"pg_publish: bad {what} spec: {item!r} (want <project>=<path>)")
        out[name] = value
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="pg_publish.py", description="publish a finished build into Postgres")
    ap.add_argument("--graph")
    ap.add_argument("--out", help="the folder with contracts.json, connections.json, problems.json")
    ap.add_argument("--routes", nargs="*", default=None, metavar="P=FILE")
    ap.add_argument("--repos", nargs="*", default=None, metavar="P=DIR")
    ap.add_argument("--sources", help="bin/project_files.py sources.json: the code read where it lives")
    ap.add_argument("--sig", help="the build's input signature; an equal one is not published again")
    a = ap.parse_args(argv)
    repos = _pairs(a.repos, "repos") if a.repos is not None else None
    if a.sources:
        import project_files  # noqa: PLC0415
        tree = project_files.Tree.open(a.sources)
        repos = {**(repos or {}), **{n: list(tree.roots(n)) for n in tree.projects}}
    db = pg.connect()
    pg.migrate(db)
    done = publish(db, graph=a.graph, out=a.out,
                   routes=_pairs(a.routes, "routes") if a.routes is not None else None,
                   repos=repos, sig=a.sig)
    print("    postgres: " + json.dumps(done, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
