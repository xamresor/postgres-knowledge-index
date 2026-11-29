#!/usr/bin/env python3
"""The code graph in Postgres: publish a finished graph.json, read a caller's view of it back.

Why this module exists
----------------------
The build still makes `graph.json` in its work folder (bin/ki, the pipeline of small filters). The file
backend publishes it with a rename. This backend publishes it with `load()`: the nodes and edges go in
under a new build number, the pointer in `meta` moves to it and the older build is deleted, all in one
transaction. A reader sees the old graph or the new one, never a half; a failed load changes nothing.

`view()` gives back the node-link dict that the file readers work on (bin/routes.py, bin/review.py,
bin/repomap.py), cut for a caller by the rules of bin/access.py: the SQL function `view_nodes`
(bin/pg.py) is `filter_graph`, and `routes=True` is `strip_domains`.

CLI: `pg_graph.py load <graph.json>`.
"""
from __future__ import annotations

import json
import sys

from psycopg.types.json import Jsonb

import pg

PSEUDO = ("domain", "db")


def current(db) -> int | None:
    """The published build, or None before the first load."""
    row = db.execute("SELECT value FROM meta WHERE key = 'graph_build'").fetchone()
    return int(row[0]) if row else None


def load(db, path: str) -> int:
    """Publish the graph file `path` as a new build, in a transaction of its own. -> its number."""
    with open(path, encoding="utf-8") as f:
        g = json.load(f)
    with db.transaction():
        build = publish(db, g, source=path)
    db.commit()
    return build


def publish(db, g: dict, source: str = "graph") -> int:
    """Write the graph dict `g` as a new build and point `meta` at it; the older build is deleted.
    Runs inside the caller's transaction (bin/pg_publish.py publishes the whole build in one).
    -> the build number."""
    if not isinstance(g, dict) or "nodes" not in g:
        raise ValueError(f"{source}: not a graph (no 'nodes')")
    links_key = "links" if "links" in g else "edges"
    head = {k: v for k, v in g.items() if k not in ("nodes", links_key)}
    cur = db.cursor()
    build = cur.execute("INSERT INTO builds (head, links_key) VALUES (%s, %s) RETURNING id",
                        (Jsonb(head), links_key)).fetchone()[0]
    with cur.copy("COPY nodes (build_id, seq, id, project, label, type, attrs) FROM STDIN") as copy:
        for seq, n in enumerate(g["nodes"]):
            copy.write_row((build, seq, n["id"], str(n.get("repo") or ""), str(n.get("label") or ""),
                            str(n.get("type") or ""), Jsonb(n)))
    with cur.copy("COPY edges (build_id, seq, source, target, relation, attrs) FROM STDIN") as copy:
        for seq, e in enumerate(g.get(links_key) or []):
            copy.write_row((build, seq, str(e.get("source")), str(e.get("target")),
                            str(e.get("relation") or ""), Jsonb(e)))
    cur.execute("INSERT INTO meta VALUES ('graph_build', %s) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (str(build),))
    cur.execute("UPDATE builds SET finished_at = now() WHERE id = %s", (build,))
    cur.execute("DELETE FROM builds WHERE id <> %s AND kind = 'graph'", (build,))
    return build


def view(db, allowed: set[str] | None = None, keep_contracts: bool = True, routes: bool = False) -> dict:
    """The graph a caller may see, in the shape of graph.json. `allowed` None = every project;
    `routes` = without the domain anchors and their `in_domain` edges (path search and impact)."""
    build = current(db)
    if build is None:
        raise LookupError("no graph is published yet: run the build")
    head, links_key = db.execute("SELECT head, links_key FROM builds WHERE id = %s", (build,)).fetchone()
    no_anchor = "AND n.type <> 'domain' AND n.project <> 'domain'" if routes else ""
    if allowed is None:
        nodes = [r[0] for r in db.execute(
            f"SELECT n.attrs FROM nodes n WHERE n.build_id = %s {no_anchor} ORDER BY n.seq", (build,))]
        kinds = None
    else:
        rows = db.execute(
            f"SELECT n.id, v.kind, n.attrs FROM view_nodes(%s, %s, %s) v "
            f"JOIN nodes n ON n.build_id = %s AND n.id = v.id WHERE true {no_anchor} ORDER BY n.seq",
            (build, sorted(allowed), keep_contracts, build)).fetchall()
        kinds = {r[0]: r[1] for r in rows}
        hidden = [r[0] for r in db.execute(
            "SELECT DISTINCT project FROM nodes WHERE build_id = %s AND project <> '' "
            "AND project <> ALL (%s) AND project <> ALL (%s)", (build, sorted(allowed), list(PSEUDO)))]
        nodes = []
        for nid, kind, n in rows:
            # a community named after a hidden project would tell its layout
            cname = str(n.get("community_name", ""))
            if kind == "real" and any(cname.startswith(f"{h} · ") for h in hidden):
                n = {**n, "community_name": f"community {n.get('community')}"}
            nodes.append(n)
    keep = {n["id"] for n in nodes}
    links = []
    for source, target, relation, e in db.execute(
            "SELECT source, target, relation, attrs FROM edges WHERE build_id = %s ORDER BY seq", (build,)):
        if source not in keep or target not in keep or (routes and relation == "in_domain"):
            continue
        if kinds is not None and "contract" in (kinds[source], kinds[target]):
            # the endpoint of another project, not its internals
            if relation != "http_request" or "real" not in (kinds[source], kinds[target]):
                continue
        links.append(e)
    db.rollback()   # read only: do not hold a snapshot open
    out = dict(head)
    if allowed is not None:
        out["hyperedges"] = []
    out["nodes"] = nodes
    out[links_key] = links
    return out



def neighbors(db, node_id: str, allowed: set[str] | None = None, keep_contracts: bool = True) -> str:
    """Every connection of one node in a caller's view: the text of bin/routes.py `neighbors`."""
    build = current(db)
    if build is None:
        return ""
    if allowed is None:
        scope, params = "", ()
        visible = db.execute("SELECT 1 FROM nodes WHERE build_id = %s AND id = %s", (build, node_id)).fetchone()
    else:
        params = (build, sorted(allowed), keep_contracts)
        kind = db.execute("SELECT kind FROM view_nodes(%s, %s, %s) WHERE id = %s", (*params, node_id)).fetchone()
        visible = kind
    if not visible:
        db.rollback()
        return ""
    sql = ("SELECT e.source, e.attrs, o.attrs, o.id FROM edges e "
           "JOIN nodes o ON o.build_id = e.build_id AND o.id = CASE WHEN e.source = %s THEN e.target ELSE e.source END "
           "WHERE e.build_id = %s AND (e.source = %s OR e.target = %s) AND e.source <> e.target ORDER BY e.seq")
    rows = db.execute(sql, (node_id, build, node_id, node_id)).fetchall()
    if allowed is not None:
        kinds = dict(db.execute("SELECT id, kind FROM view_nodes(%s, %s, %s)", params).fetchall())
        mine = kinds[node_id]

        def ok(e: dict, other: str) -> bool:
            if other not in kinds:
                return False
            if "contract" in (mine, kinds[other]):
                return e.get("relation") == "http_request" and "real" in (mine, kinds[other])
            return True
        rows = [r for r in rows if ok(r[1], r[3])]
    db.rollback()
    out = []
    for source, e, other, other_id in rows:
        arrow = "-->" if source == node_id else "<--"
        where = e.get("source_file") or ""
        if where and e.get("source_location"):
            where += f":{e['source_location']}"
        out.append(f"  {arrow} {other.get('label', other_id)} [{e.get('relation', '?')}] "
                   f"[{e.get('confidence', '')}] {where}".rstrip())
    return f"All connections ({len(out)}):\n" + "\n".join(out)


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] != "load":
        print("usage: pg_graph.py load <graph.json>", file=sys.stderr)
        return 2
    db = pg.connect()
    pg.migrate(db)
    build = load(db, sys.argv[2])
    n, e = db.execute("SELECT (SELECT count(*) FROM nodes WHERE build_id = %s), "
                      "(SELECT count(*) FROM edges WHERE build_id = %s)", (build, build)).fetchone()
    print(f"published build {build}: {n} nodes, {e} edges")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
