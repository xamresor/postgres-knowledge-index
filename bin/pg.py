#!/usr/bin/env python3
"""The Postgres store: one connection helper and the schema, as numbered migrations.

Why this module exists
----------------------
The file backend keeps the index in `graphify-out/`, `.qmd/` and a handful of JSON files. This backend
keeps it in one database. Every other `pg_*.py` module gets its connection here and
never names a schema: `connect()` puts the schema first on the `search_path`, so the same SQL runs in
the real schema (`ki`) and in the throwaway schema of a test.

`KI_DATABASE_URL` is the connection string; `KI_PG_SCHEMA` the schema (default `ki`). The extensions
`vector` (pgvector) and `pg_trgm` are created in `public`, once per database.

CLI: `pg.py migrate` (create or upgrade the schema), `pg.py status`.
"""
from __future__ import annotations
import ki_env  # the old KB_* names still work: bin/ki_env.py

import os
import re
import select
import sys

try:
    import psycopg
except ImportError:  # the file backend runs without it
    psycopg = None

SCHEMA = os.environ.get("KI_PG_SCHEMA", "ki")
CONNECT_TIMEOUT = 5  # seconds a connect may take, unless PGCONNECT_TIMEOUT or the URL says another number
LIVE_SCHEMA = "ki"   # the default schema of a running server; a test process may not open it (KI_TEST_GUARD)

MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pg_migrations")


def migrations() -> list[tuple[str, str]]:
    """(name, SQL) of every migration file, in name order. One file per step, `NNN_area.sql`, never
    edited after it shipped: a change is a new file. Number ranges by area, so two people adding a
    step do not collide: 010-019 graph, 020-029 docs, 030-039 server state, 040-049 contracts and code."""
    out = []
    for name in sorted(os.listdir(MIGRATIONS_DIR)):
        if name.endswith(".sql"):
            with open(os.path.join(MIGRATIONS_DIR, name), encoding="utf-8") as f:
                out.append((name[:-4], f.read()))
    return out


configured = ki_env.pg_configured   # KI_DATABASE_URL is set


def available() -> bool:
    return psycopg is not None


def driver_problem() -> str | None:
    """Why this interpreter cannot run the Postgres backend that KI_DATABASE_URL asks for, else None.

    Without psycopg, `pg_backend.on()` is False and a server would serve the file backend without a word:
    a unit started with the system python3 looks healthy and answers from stale files. The entry points
    (ki-api, ki-http, ki-mcp, bin/ki, bin/ki-refresh) stop on it instead. A database that does not answer
    is not this case: they start, and each call meets the outage."""
    if not configured() or psycopg is not None:
        return None
    return (f"KI_DATABASE_URL is set, but this Python ({sys.executable}) cannot import psycopg, so the "
            "Postgres backend cannot run and the file backend would answer instead. Start it with the "
            "interpreter that has psycopg (the checkout's .venv/bin/python, or KI_PG_PYTHON for bin/ki), "
            "or unset KI_DATABASE_URL for the file backend.")


def stop_without_driver(program: str) -> None:
    """Exit 2 with a clear message when driver_problem() finds one. Never prints the connection string."""
    problem = driver_problem()
    if problem:
        sys.stderr.write(f"{program}: {problem}\n")
        sys.stderr.flush()
        raise SystemExit(2)


LEGACY_SCHEMAS = {"ki": "kb", "ki_bench": "kb_bench", "ki_bench_sec": "kb_bench_sec"}   # the names before the rename kb -> ki


def rename_legacy_schema(db, schema: str, old: str | None = None) -> bool:
    """The data of an install made before the rename sits in schema `kb`: when `schema` is `ki` and does not
    exist, `kb` is renamed to it (tables, rows and the `migrations` table go along). Done under an advisory
    lock, so two processes that start together do it once. -> True when it renamed. This cannot be a numbered
    migration: a migration runs inside the schema, and the schema has to be there first."""
    old = old or LEGACY_SCHEMAS.get(schema)
    if not old:
        return False
    db.execute("SELECT pg_advisory_xact_lock(hashtext('ki-schema-rename'))")
    have = {r[0] for r in db.execute("SELECT nspname FROM pg_namespace WHERE nspname IN (%s, %s)", (old, schema))}
    if old in have and schema not in have:
        db.execute(f'ALTER SCHEMA "{old}" RENAME TO "{schema}"')
        db.commit()
        return True
    db.commit()
    return False


def _timeout(url: str) -> dict:
    """The connect_timeout to add to this URL: without one, a host that swallows packets holds the caller for
    minutes. PGCONNECT_TIMEOUT and `connect_timeout` in the URL win."""
    if os.environ.get("PGCONNECT_TIMEOUT"):
        return {}
    try:
        given = psycopg.conninfo.conninfo_to_dict(url)
    except psycopg.Error:      # a URL that cannot be read: connect() says so
        return {}
    return {} if "connect_timeout" in given else {"connect_timeout": CONNECT_TIMEOUT}


def quiet(db) -> bool:
    """May this idle connection be used again? Nobody asked it anything, so its socket is silent; bytes or an
    end of file there mean that the server closed it (a restart, an ended session). Costs no round trip."""
    if db.closed or db.broken:
        return False
    try:
        poll = select.poll()
        poll.register(db.fileno(), select.POLLIN)
        return not poll.poll(0)
    except (OSError, ValueError, psycopg.Error):
        return False


def connect(url: str | None = None, schema: str | None = None):
    """A connection whose `search_path` starts with the schema (created when missing)."""
    schema = schema or SCHEMA
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", schema):
        raise ValueError(f"bad schema name: {schema!r}")
    # The guard comes first: it needs neither the driver nor a URL, and a test process must hear "not the
    # live schema" also on an interpreter without psycopg (`make test` on the system python).
    if schema == LIVE_SCHEMA and os.environ.get("KI_TEST_GUARD") == "1":
        raise RuntimeError(f"a test process may not open the live schema {LIVE_SCHEMA!r}: a Postgres test "
                           "works in a schema of its own (tests/_kitest.py, KI_TEST_GUARD)")
    if psycopg is None:
        raise RuntimeError("the Postgres backend needs psycopg: pip install 'psycopg[binary]'")
    url = (url or os.environ.get("KI_DATABASE_URL") or "").strip()
    if not url:
        raise RuntimeError("KI_DATABASE_URL is not set")
    db = psycopg.connect(url, **_timeout(url))
    rename_legacy_schema(db, schema)
    if db.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,)).fetchone() is None:
        # Several processes may start on an empty database at once (replicas): two CREATE SCHEMA IF NOT
        # EXISTS can still collide in the catalogue. The lock lets one create it; it ends with the commit.
        db.execute("SELECT pg_advisory_xact_lock(hashtext('ki-schema-create'))")
    db.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    db.execute(f'SET search_path TO "{schema}", public')
    db.commit()
    return db


def applied(db) -> set[str]:
    """Names of the migrations this schema already has."""
    if db.execute("SELECT to_regclass('migrations')").fetchone()[0] is None:
        db.rollback()
        return set()
    names = {r[0] for r in db.execute("SELECT name FROM migrations")}
    db.rollback()
    return names


MIGRATE_LOCK = "ki-migrate"   # the advisory lock of migrate(): one process migrates, the others wait


def migrate(db) -> list[str]:
    """Apply every migration the schema lacks, one transaction per file. -> the names applied now.

    Several processes may run it at the same moment (Kubernetes replicas, each migrates before it
    serves). A session advisory lock lets one of them work; the others wait, then find nothing to do."""
    db.execute("SELECT pg_advisory_lock(hashtext(%s))", (MIGRATE_LOCK,))
    db.commit()
    try:
        db.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        db.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public")
        db.execute("CREATE TABLE IF NOT EXISTS migrations (name text PRIMARY KEY, at timestamptz NOT NULL DEFAULT now())")
        db.commit()
        have, done = applied(db), []
        for name, sql in migrations():
            if name in have:
                continue
            with db.transaction():
                db.execute(sql)
                db.execute("INSERT INTO migrations (name) VALUES (%s)", (name,))
            done.append(name)
        db.commit()
        return done
    finally:
        db.rollback()          # a failed statement leaves the transaction aborted: the unlock needs a fresh one
        db.execute("SELECT pg_advisory_unlock(hashtext(%s))", (MIGRATE_LOCK,))
        db.commit()


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "driver":           # bin/ki and bin/ki-refresh: may this interpreter run the Postgres backend?
        program = sys.argv[2] if len(sys.argv) > 2 else "ki"
        stop_without_driver(program)
        return 0
    if cmd not in ("migrate", "status"):
        print("usage: pg.py migrate | status | driver [program]", file=sys.stderr)
        return 2
    db = connect()
    if cmd == "migrate":
        done = migrate(db)
        print(f"schema {SCHEMA}: " + (", ".join(done) + " applied" if done else "up to date"))
    else:
        server = db.execute("SHOW server_version").fetchone()[0]
        ext = dict(db.execute("SELECT extname, extversion FROM pg_extension "
                              "WHERE extname IN ('vector', 'pg_trgm')").fetchall())
        db.rollback()
        print(f"postgres {server} · vector {ext.get('vector', 'missing')} · pg_trgm {ext.get('pg_trgm', 'missing')} "
              f"· schema {SCHEMA}: {len(applied(db))} of {len(migrations())} migrations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
