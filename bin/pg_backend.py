#!/usr/bin/env python3
"""The switch between the file backend and Postgres, for the read side of the graph and code tools.

Why this module exists
----------------------
ki_core, warm, contracts and datadict read the build from files: graph.json, the contract indexes,
the staged code. With `KI_DATABASE_URL` set they read the published build in Postgres instead, and the
answers must stay the same text. This module is the one place that knows which mode is on, hands out
connections, and caches what the core reads from the graph by the published build number (the file
backend caches by mtime).

`GRAPH` is the name that stands for the graph in Postgres where the code passes a graph path. The graph
worker (bin/graph_worker.py) reads `--graph @pg` as "the published build", so the tools keep sending
one argv for both backends.

The graph worker runs in graphify's own interpreter, which has no psycopg. This module puts the folder
psycopg was loaded from into `KI_PG_SITE`; the worker inherits it and appends it to its `sys.path`.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import contextlib
import os
import threading

import pg

GRAPH = "@pg"

if pg.psycopg is not None:
    os.environ.setdefault("KI_PG_SITE", os.path.dirname(os.path.dirname(os.path.abspath(pg.psycopg.__file__))))


def on() -> bool:
    """Postgres mode: KI_DATABASE_URL is set and psycopg is importable. Read on every call, so a
    test can switch it."""
    return pg.configured() and pg.available()


# --- connections ----------------------------------------------------------------------------------
# A request thread takes a connection for one read and gives it back. The HTTP server starts a thread
# per request, so a connection per thread would leak; a small pool of idle ones is kept instead.
_POOL_MAX = 4
_pool: dict[tuple[str, str], list] = {}
_pool_lock = threading.Lock()


def _key() -> tuple[str, str]:
    return os.environ.get("KI_DATABASE_URL", ""), os.environ.get("KI_PG_SCHEMA") or pg.SCHEMA


def _idle(key: tuple[str, str]):
    """A live connection of the pool, or None. The ones that a restart of Postgres left dead are closed here."""
    while True:
        with _pool_lock:
            idle = _pool.get(key)
            db = idle.pop() if idle else None
        if db is None or pg.quiet(db):
            return db
        with contextlib.suppress(Exception):
            db.close()


@contextlib.contextmanager
def conn():
    """A connection to the current schema, in REPEATABLE READ: the reads of one block see one build,
    even when a publish commits in between. The block ends with a rollback (reads only)."""
    key = _key()
    db = _idle(key)
    if db is None:
        db = pg.connect(key[0], key[1])
        db.isolation_level = pg.psycopg.IsolationLevel.REPEATABLE_READ
    ok = False
    try:
        yield db
        ok = True
    finally:
        try:
            db.rollback()
        except Exception:  # noqa: BLE001 — a broken connection is closed below
            ok = False
        if ok and not db.closed:
            with _pool_lock:
                idle = _pool.setdefault(key, [])
                if len(idle) < _POOL_MAX:
                    idle.append(db)
                    db = None
        if db is not None:
            with contextlib.suppress(Exception):
                db.close()


def reset() -> None:
    """Close every pooled connection and forget the caches (tests, after a schema change)."""
    with _pool_lock:
        conns = [db for idle in _pool.values() for db in idle]
        _pool.clear()
    for db in conns:
        with contextlib.suppress(Exception):
            db.close()
    with _cache_lock:
        _cache.clear()


# --- what the core reads from the graph, cached by build ------------------------------------------
_cache: dict[tuple, tuple[int | None, object]] = {}   # (schema key, what) -> (build, value)
_cache_lock = threading.Lock()
_build_locks: dict[str, threading.Lock] = {}


def graph_build() -> int | None:
    """The published graph build, or None before the first publish."""
    import pg_graph
    with conn() as db:
        return pg_graph.current(db)


def _cached(what: str, compute):
    """`compute(db, build)` once per build and schema; one computation at a time per kind."""
    key = (_key(), what)
    with conn() as db:
        import pg_graph
        build = pg_graph.current(db)
        with _cache_lock:
            hit = _cache.get(key)
            lock = _build_locks.setdefault(what, threading.Lock())
        if hit and hit[0] == build:
            return hit[1]
        with lock:
            with _cache_lock:
                hit = _cache.get(key)
            if hit and hit[0] == build:
                return hit[1]
            value = compute(db, build)
            with _cache_lock:
                _cache[key] = (build, value)
            return value


def graph_nodes_edges(fields: tuple[str, ...], relations: tuple[str, ...] | None):
    """A light read of the build: the nodes with only `fields` of their attributes (in graph.json
    order) and the edges whose relation is in `relations` (all edges when None), as graph.json dicts.
    Used by the indexes below, which read a few keys of every node, not the whole graph."""
    def compute(db, build):
        if build is None:
            return [], []
        nodes = [r[0] or {} for r in db.execute(
            "SELECT (SELECT jsonb_object_agg(key, value) FROM jsonb_each(n.attrs) WHERE key = ANY (%s)) "
            "FROM nodes n WHERE n.build_id = %s ORDER BY n.seq", (list(fields), build))]
        if relations is None:
            edges = [r[0] for r in db.execute(
                "SELECT attrs FROM edges WHERE build_id = %s ORDER BY seq", (build,))]
        else:
            edges = [r[0] for r in db.execute(
                "SELECT attrs FROM edges WHERE build_id = %s AND relation = ANY (%s) ORDER BY seq",
                (build, list(relations)))]
        return nodes, edges
    return compute


def graph_index(build_index) -> dict:
    """ki_core's label index of the published build: `build_index(nodes, edges)` on a light read."""
    read = graph_nodes_edges(("id", "label", "type", "repo", "source_file"), ("method", "contains"))
    return _cached("graph_index", lambda db, build: build_index(*read(db, build)))


def graph_tables(build_tables) -> dict:
    """datadict's table -> projects map of the published build: `build_tables(graph dict)`. Only the
    edges that touch a table can change that map, so only those are read."""
    nodes_of = graph_nodes_edges(("id", "label", "type", "repo"), ())

    def compute(db, build):
        if build is None:
            return {}
        nodes = nodes_of(db, build)[0]
        edges = [r[0] for r in db.execute(
            "SELECT e.attrs FROM edges e WHERE e.build_id = %s AND e.relation <> 'in_domain' AND EXISTS ("
            "SELECT 1 FROM nodes t WHERE t.build_id = e.build_id AND t.type = 'db_table' "
            "AND t.id IN (e.source, e.target)) ORDER BY e.seq", (build,))]
        return build_tables({"nodes": nodes, "links": edges})
    return _cached("graph_tables", compute)
