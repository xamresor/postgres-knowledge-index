#!/usr/bin/env python3
"""The contract indexes and the route tables in Postgres.

Why this module exists
----------------------
The build writes graphify-out/contracts.json, connections.json and problems.json (bin/contracts.py)
and <data>/routes.<project>.json (bin/ki). The file backend reads the three indexes at query time
through `contracts.load_index`; the route tables are only build input there. This backend keeps all of
them in tables (bin/pg_migrations/040_contracts.sql), written by bin/pg_publish.py in the publish
transaction, and `load()` gives back the same list the file holds.

A kind that was never published is "not built", as a missing file is. An empty list is built. The meta
key `index:<kind>` marks a published kind; its value changes with every publish (the cache key).
"""
from __future__ import annotations

import json
import threading

from psycopg.types.json import Jsonb

KINDS = ("contracts", "connections", "problems")


def publish(db, kind: str, rows: list) -> None:
    """Replace the rows of one index. Runs inside the caller's transaction."""
    if kind not in KINDS:
        raise ValueError(f"unknown index: {kind}")
    if not isinstance(rows, list):
        raise ValueError(f"{kind}: not a list")
    db.execute("DELETE FROM index_rows WHERE kind = %s", (kind,))
    with db.cursor().copy("COPY index_rows (kind, seq, project, row) FROM STDIN") as copy:
        for seq, r in enumerate(rows):
            project = r.get("project") if isinstance(r, dict) else None
            copy.write_row((kind, seq, str(project or ""), Jsonb(r)))
    _bump(db, f"index:{kind}")


def publish_routes(db, tables: dict[str, list]) -> None:
    """Replace every route table: `tables` is project -> the rows of routes.<project>.json. A project
    that is not in `tables` loses its table."""
    db.execute("DELETE FROM route_rows")
    with db.cursor().copy("COPY route_rows (project, seq, row) FROM STDIN") as copy:
        for project, rows in sorted(tables.items()):
            if not isinstance(rows, list):
                raise ValueError(f"routes.{project}.json: not a list")
            for seq, r in enumerate(rows):
                copy.write_row((project, seq, Jsonb(r)))
    # which projects have a table: an empty table ("[]") is a table, a missing one is not
    db.execute("INSERT INTO meta VALUES ('route_projects', %s) ON CONFLICT (key) DO UPDATE "
               "SET value = EXCLUDED.value", (json.dumps(sorted(tables)),))


def _bump(db, key: str) -> None:
    """Mark a publish: the transaction id never repeats, so a cache keyed by it cannot serve old rows."""
    db.execute("INSERT INTO meta VALUES (%s, txid_current()::text) ON CONFLICT (key) DO UPDATE "
               "SET value = EXCLUDED.value", (key,))


_cache: dict[tuple, tuple[str, list]] = {}
_lock = threading.Lock()


def load(kind: str) -> list | None:
    """The rows of one index as the JSON file holds them, or None when it was never published. Cached
    by the publish number; the same list object while it holds."""
    import pg_backend
    with pg_backend.conn() as db:
        row = db.execute("SELECT value FROM meta WHERE key = %s", (f"index:{kind}",)).fetchone()
        if row is None:
            return None
        key = (pg_backend._key(), kind)
        with _lock:
            hit = _cache.get(key)
        if hit and hit[0] == row[0]:
            return hit[1]
        rows = [r[0] for r in db.execute("SELECT row FROM index_rows WHERE kind = %s ORDER BY seq", (kind,))]
        with _lock:
            _cache[key] = (row[0], rows)
        return rows


def routes(db, project: str) -> list | None:
    """The route table of one project, or None when it has none."""
    known = db.execute("SELECT value FROM meta WHERE key = 'route_projects'").fetchone()
    rows = None
    if known is not None and project in json.loads(known[0]):
        rows = [r[0] for r in db.execute("SELECT row FROM route_rows WHERE project = %s ORDER BY seq",
                                         (project,))]
    db.rollback()
    return rows
