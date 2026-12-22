#!/usr/bin/env python3
"""Server state in Postgres: the connection the state modules share, the build history, the import.

Why this module exists
----------------------
The file backend keeps the state of a running server in small files: tool usage in SQLite, settings,
add-ons, OAuth clients and users in JSON, the build history in log lines. With `KI_DATABASE_URL` set,
the same modules (bin/usage.py, bin/settings.py, bin/addons.py, bin/oauth.py, the users plugin) keep it
in the tables of migration 030 instead. Without it nothing here runs and nothing changes.

  * **A small pool.** The HTTP server answers on a new thread per client connection. `session()` lends
    an autocommit connection for one block and takes it back (POOL_IDLE are kept idle; a broken one is
    dropped). Nested sessions of one thread share one connection, so a transaction opened outside (the
    users store's read, change and save) takes in the statements of the blocks inside it.
  * **An outage is an OSError.** Every database error leaves this module as `Unavailable`, a subclass
    of OSError: the callers already treat a failed file write as OSError (a sign-in answers 503, a
    usage row is dropped with a log line). After a failed connect, the next try waits RETRY seconds, so
    a down database costs a tool call nothing.
  * **Local time.** The admin pages count calls per local day and hour. Each connection sets its
    TimeZone to the zone of this process, as SQLite's 'localtime' did.

CLI:
  pg_state.py import [--data DIR] [--config DIR] [--again]
                                                   copy the files of a data folder into the tables, once.
                                                   A run that failed half way may run again: it adds
                                                   nothing twice. After a run that finished, a second run
                                                   is refused (exit 4): it would bring back what the
                                                   database deleted since. --again runs it on purpose.
  pg_state.py log <builds|steps|refresh> <line> [--unless-last]   one line of build history
  pg_state.py heads get | heads set (stdin)        the inputs of the last build (bin/ki-refresh)
Exit codes: 0 done, 1 nothing there (heads get), 2 a bad argument, 3 the database is not available,
4 the import ran before (see --again). A state file that cannot be read is 2: nothing is imported.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import contextlib
import json
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pg  # noqa: E402

try:
    import psycopg
except ImportError:  # the file backend runs without it
    psycopg = None

RETRY = 5.0          # seconds between two connect attempts while the database is down
POOL_IDLE = 8        # idle connections kept for the next request; more are closed
HISTORY_KEEP = 60    # points of the index history, as logs/index-history.json
LOG_KINDS = {"builds": "builds.log", "steps": "build-steps.log", "refresh": "refresh.log"}

# The tables of this module and of the state modules, for the size panel of the admin index page.
STATE_TABLES = ("state_rev", "state_kv", "usage_calls", "usage_events", "usage_legacy",
                "settings", "addons", "oauth_clients", "oauth_tokens", "oauth_logouts", "users", "build_log",
                "index_history")
GRAPH_TABLES = ("builds", "nodes", "edges", "meta")


class Unavailable(OSError):
    """The database cannot be reached or refused a statement. Never holds the connection string."""


class Unreadable(ValueError):
    """A state file of the data folder is there and cannot be read: the import stops."""


class AlreadyImported(Exception):
    """The import of a data folder finished before (table `state_import`, migration 033)."""


def enabled() -> bool:
    """True when the server state lives in Postgres: KI_DATABASE_URL is set."""
    return pg.configured()


_local = threading.local()        # held: {(url, schema): (connection, depth)} of this thread's open sessions
_pool: dict[tuple[str, str], list] = {}   # idle connections per (url, schema)
_pool_lock = threading.Lock()
_down = {"until": 0.0, "why": ""}
_zone: list[str] = []


def _local_zone() -> str:
    """The IANA name of this process's time zone, or a fixed offset when there is none."""
    if _zone:
        return _zone[0]
    name = os.environ.get("TZ", "").lstrip(":")
    if not name or not re.fullmatch(r"[A-Za-z0-9_+/-]+", name):
        try:
            target = os.path.realpath("/etc/localtime")
            name = target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else ""
        except OSError:
            name = ""
    if not name:
        off = time.localtime().tm_gmtoff
        name = f"{'+' if off >= 0 else '-'}{abs(off) // 3600:02d}:{abs(off) % 3600 // 60:02d}"
    _zone.append(name)
    return name


def _short(e: BaseException) -> str:
    return (str(e).strip().splitlines() or [type(e).__name__])[0][:200]


def _connect(key: tuple[str, str]):
    if time.monotonic() < _down["until"]:
        raise Unavailable(f"the database is not available: {_down['why']}")
    try:
        db = pg.connect(key[0], key[1])
        db.autocommit = True
        db.execute("SELECT set_config('TimeZone', %s, false)", (_local_zone(),))
    except Exception as e:  # noqa: BLE001 — psycopg errors, a bad URL, a missing driver
        _down.update(until=time.monotonic() + RETRY, why=_short(e))
        raise Unavailable(f"the database is not available: {_short(e)}") from None
    _down.update(until=0.0, why="")
    return db


def _usable(db) -> bool:
    """An idle connection that the server still holds open (pg.quiet)."""
    return pg.quiet(db) and db.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


def conn():
    """A connection for the current schema: the one this thread holds in an open session, else an idle
    one of the pool, else a new one. Raises Unavailable."""
    if psycopg is None:
        raise Unavailable("the Postgres backend needs psycopg: pip install 'psycopg[binary]'")
    key = (os.environ.get("KI_DATABASE_URL", ""), pg.SCHEMA)
    held = getattr(_local, "held", None)
    if held is None:
        held = _local.held = {}
    if key in held:
        return held[key][0]
    while True:
        with _pool_lock:
            idle = _pool.get(key) or []
            db = idle.pop() if idle else None
        if db is None:
            return _connect(key)
        if _usable(db):
            return db
        with contextlib.suppress(Exception):
            db.close()


@contextlib.contextmanager
def session():
    """`with session() as db:` a connection for this block; a database error leaves as Unavailable.
    Nested sessions of one thread share the connection, so a transaction opened in an outer block takes
    in what the inner blocks do. The outer block gives the connection back to the pool."""
    db = conn()
    key = (os.environ.get("KI_DATABASE_URL", ""), pg.SCHEMA)
    held = _local.held
    depth = held[key][1] + 1 if key in held else 1
    held[key] = (db, depth)
    try:
        yield db
    except psycopg.Error as e:
        if db.broken or db.closed or isinstance(e, psycopg.OperationalError):
            with contextlib.suppress(Exception):
                db.close()
        raise Unavailable(f"the database is not available: {_short(e)}") from None
    finally:
        if depth == 1:
            held.pop(key, None)
            if _usable(db):
                with _pool_lock:
                    idle = _pool.setdefault(key, [])
                    if len(idle) < POOL_IDLE:
                        idle.append(db)
                        db = None
            if db is not None:
                with contextlib.suppress(Exception):
                    db.close()
        else:
            held[key] = (db, depth - 1)


def drop_connections() -> None:
    """Close every idle connection and forget the backoff (tests that change the schema or the URL)."""
    with _pool_lock:
        idle = [db for dbs in _pool.values() for db in dbs]
        _pool.clear()
    for db in idle:
        with contextlib.suppress(Exception):
            db.close()
    _down.update(until=0.0, why="")


def bump(db, name: str) -> int:
    """Count one save of the store `name`; -> its new number. Inside the caller's transaction."""
    return db.execute("INSERT INTO state_rev (name, rev) VALUES (%s, 1) ON CONFLICT (name) "
                      "DO UPDATE SET rev = state_rev.rev + 1 RETURNING rev", (name,)).fetchone()[0]


def lock(db, name: str) -> int:
    """Take the lock of the store `name` until the transaction ends; -> its number now."""
    db.execute("INSERT INTO state_rev (name) VALUES (%s) ON CONFLICT DO NOTHING", (name,))
    return db.execute("SELECT rev FROM state_rev WHERE name = %s FOR UPDATE", (name,)).fetchone()[0]


def rev(db, name: str) -> int:
    row = db.execute("SELECT rev FROM state_rev WHERE name = %s", (name,)).fetchone()
    return row[0] if row else 0


# ---------------------------------------------------------------------------------- build history
def log_line(kind: str, line: str, unless_last: bool = False) -> bool:
    """Add one line of build history. `unless_last`: not when the newest line of that kind, without its
    date and time, says the same (ki-refresh logs a broken config once, not every minute). -> added"""
    if kind not in LOG_KINDS:
        raise ValueError(f"kind: one of {', '.join(LOG_KINDS)}")
    with session() as db:
        if unless_last:
            last = db.execute("SELECT line FROM build_log WHERE kind = %s ORDER BY id DESC LIMIT 1",
                              (kind,)).fetchone()
            if last and last[0].split(" ", 2)[2:] == line.split(" ", 2)[2:]:
                return False
        db.execute("INSERT INTO build_log (kind, at, line) VALUES (%s, coalesce(%s::timestamp, now()), %s)",
                   (kind, _line_time(line), line))
    return True


def _line_time(line: str) -> str | None:
    m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) ", line)
    return m.group(1) if m else None


def tail(kind: str, n: int) -> list[str]:
    """The last `n` lines of one kind, oldest first: what `_tail` of the log file gave."""
    with session() as db:
        rows = db.execute("SELECT line FROM build_log WHERE kind = %s ORDER BY id DESC LIMIT %s",
                          (kind, n)).fetchall()
    return [r[0] for r in reversed(rows)]


def has_lines(kind: str) -> bool:
    with session() as db:
        return db.execute("SELECT EXISTS (SELECT 1 FROM build_log WHERE kind = %s)", (kind,)).fetchone()[0]


def history(facts: dict) -> list[dict]:
    """bin/admin.py `_history` in the database: add a point when the graph has a new build time, keep
    the last HISTORY_KEEP, -> every point, oldest first."""
    with session() as db:
        if facts.get("built"):
            from psycopg.types.json import Jsonb
            with db.transaction():
                last = db.execute("SELECT built FROM index_history ORDER BY id DESC LIMIT 1").fetchone()
                if not last or last[0] != facts["built"]:
                    db.execute("INSERT INTO index_history (built, facts) VALUES (%s, %s) "
                               "ON CONFLICT (built) DO NOTHING", (str(facts["built"]), Jsonb(facts)))
                    db.execute("DELETE FROM index_history WHERE id NOT IN "
                               "(SELECT id FROM index_history ORDER BY id DESC LIMIT %s)", (HISTORY_KEEP,))
        return [r[0] for r in db.execute("SELECT facts FROM index_history ORDER BY id")]


def kv_get(key: str) -> str | None:
    with session() as db:
        row = db.execute("SELECT value FROM state_kv WHERE key = %s", (key,)).fetchone()
    return row[0] if row else None


def kv_set(key: str, value: str) -> None:
    with session() as db:
        db.execute("INSERT INTO state_kv (key, value) VALUES (%s, %s) ON CONFLICT (key) "
                   "DO UPDATE SET value = EXCLUDED.value, updated_at = now()", (key, value))


def kv_take(key: str) -> str | None:
    """Read and delete a value in one statement -> the value, or None. Of several processes that take the
    same key at the same moment, only one gets it (the SSO sign-ins in progress, contrib/users/sso.py)."""
    with session() as db:
        row = db.execute("DELETE FROM state_kv WHERE key = %s RETURNING value", (key,)).fetchone()
    return row[0] if row else None


def kv_prune(prefix: str, seconds: float) -> int:
    """Delete the values under `prefix` not written for `seconds` -> how many went."""
    like = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    with session() as db:
        return db.execute("DELETE FROM state_kv WHERE key LIKE %s AND updated_at < now() - make_interval(secs => %s)",
                          (like, float(seconds))).rowcount


def kv_add(key: str, n: int) -> int:
    """Add `n` to an integer value (a missing key counts as 0) in one statement -> the new total. Several
    server processes (replicas) may add at the same moment: a read, then a write, would lose an add."""
    with session() as db:
        row = db.execute(
            "INSERT INTO state_kv (key, value) VALUES (%s, %s::bigint::text) ON CONFLICT (key) "
            "DO UPDATE SET value = (state_kv.value::bigint + EXCLUDED.value::bigint)::text, updated_at = now() "
            "RETURNING value", (key, str(int(n)))).fetchone()
    return int(row[0])


def sizes() -> list[tuple[str, int]]:
    """Bytes on disk per table group of the schema (pg_total_relation_size: data, indexes, TOAST):
    the graph, the server state, and every other table by its own name."""
    with session() as db:
        rows = db.execute(
            "SELECT c.relname, pg_total_relation_size(c.oid) FROM pg_class c "
            "JOIN pg_namespace s ON s.oid = c.relnamespace "
            "WHERE s.nspname = current_schema() AND c.relkind IN ('r', 'p', 'm')").fetchall()
    groups: dict[str, int] = {}
    for name, size in rows:
        label = "graph (tables)" if name in GRAPH_TABLES else \
            "server state" if name in STATE_TABLES or name in ("migrations", "state_import") else name
        groups[label] = groups.get(label, 0) + int(size or 0)
    return sorted(groups.items(), key=lambda kv: -kv[1])


# ---------------------------------------------------------------------------------- import
def _token_row_ok(entry) -> bool:
    """A token row that the server can read: a dict whose `exp`, `created` and `when`, where present, are
    finite numbers. json reads 1e400 as inf, which Postgres refuses as JSON and which never ends."""
    import math
    if not isinstance(entry, dict):
        return False
    for field in ("exp", "created", "when"):
        if field in entry:
            v = entry[field]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                return False
    return True


def _imported(db) -> tuple | None:
    """(time, source, runs) of the import that finished, or None."""
    return db.execute("SELECT at, source, runs FROM state_import").fetchone()


def _mark_imported(db, source: str) -> None:
    db.execute("INSERT INTO state_import (source) VALUES (%s) ON CONFLICT (id) DO UPDATE "
               "SET at = now(), source = EXCLUDED.source, runs = state_import.runs + 1", (source,))


def import_files(data: str, config: str, out=sys.stdout, again: bool = False) -> dict:
    """Copy the state files of a data folder into the tables, once. A row that is there already is not
    added again, and a value the database has already (a setting, a user, a client) is kept: the database
    wins over the file once it holds the state. So a run that broke half way can run again.

    After a run that finished, a second run raises AlreadyImported unless `again` is set: the files still
    hold what was deleted in the database since the switch (a user with the old password and admin rights,
    a revoked client, a used refresh token), and an import would bring it back.

    The whole import is one transaction under a database lock of its own: the check of the mark, every
    write and the mark itself. Two imports at once run one after the other, and the second one finds the
    mark. A failure anywhere leaves nothing behind, so a run that broke may simply run again. A token row
    whose `exp`, `created` or `when` is not a finite number is left out."""
    from psycopg.types.json import Jsonb
    logs = os.path.join(data, "logs")
    done: dict[str, str] = {}
    with session() as db, db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtext('ki-state-import:' || current_schema()))")
        before = _imported(db)
        if before is not None and not again:
            at, source, _ = before
            raise AlreadyImported(
                f"the state was imported already ({at:%Y-%m-%d %H:%M} from {source or 'an unknown folder'}). "
                "A second import brings back what was deleted in the database since then: a user with the "
                "old password and admin rights, a revoked client, a used refresh token. Pass --again only "
                "to restore those files on purpose.")
        # tool usage: every usage*.sqlite of logs/, rows that are not there yet
        import sqlite3
        for name in sorted(os.listdir(logs)) if os.path.isdir(logs) else []:
            if not (name.startswith("usage") and name.endswith(".sqlite")):
                continue
            store = name[:-len(".sqlite")]
            src = sqlite3.connect(f"file:{os.path.join(logs, name)}?mode=ro", uri=True)
            added = []
            with db.transaction():
                for table, cols in (("calls", ("ts", "tool", "user", "project", "ok", "seconds", "arg")),
                                    ("events", ("ts", "user", "action", "detail"))):
                    try:
                        rows = src.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()
                    except sqlite3.Error:
                        rows = []
                    qcols = ", ".join(f'"{c}"' for c in cols)
                    db.execute(f"CREATE TEMP TABLE imp (LIKE usage_{table}) ON COMMIT DROP")
                    with db.cursor().copy(f"COPY imp (store, {qcols}) FROM STDIN") as cp:
                        for r in rows:
                            r = list(r)
                            if table == "calls":
                                r[4] = bool(r[4])
                            cp.write_row([store] + r)
                    same = " AND ".join(f'i."{c}" IS NOT DISTINCT FROM u."{c}"' for c in ("store",) + cols)
                    n = db.execute(f"INSERT INTO usage_{table} SELECT * FROM imp i WHERE NOT EXISTS "
                                   f"(SELECT 1 FROM usage_{table} u WHERE {same})").rowcount
                    db.execute("DROP TABLE imp")
                    added.append(f"{n} {table}")
                try:
                    legacy = [r[0] for r in src.execute("SELECT snapshot FROM legacy")]
                except sqlite3.Error:
                    legacy = []
                n = 0
                for snap in legacy:
                    if not db.execute("SELECT 1 FROM usage_legacy WHERE store = %s AND snapshot = %s::jsonb",
                                      (store, snap)).fetchone():
                        db.execute("INSERT INTO usage_legacy VALUES (%s, %s::jsonb)", (store, snap))
                        n += 1
                added.append(f"{n} legacy")
            src.close()
            done[f"logs/{name}"] = ", ".join(added)

        def read_json(path):
            """The file, or None when there is none. One that cannot be read ends the import: skipped, its
            users or tokens would be lost without a word, with the import marked as done."""
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except FileNotFoundError:
                return None
            except (OSError, ValueError) as e:
                raise Unreadable(f"{path} cannot be read ({_short(e)}); nothing was imported. Repair the file or "
                                 "move it away, then run the import again") from None

        s = read_json(os.path.join(config, "settings.json"))
        if isinstance(s, dict):
            import settings as settings_mod
            n = 0
            with db.transaction():
                for k, v in s.items():
                    if k in settings_mod.REGISTRY:
                        n += db.execute("INSERT INTO settings VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                        (k, str(v))).rowcount
                if n:
                    bump(db, "settings")
            done["settings.json"] = f"{n} settings"

        a = read_json(os.path.join(data, "addons.json"))
        if isinstance(a, list):
            with db.transaction():
                lock(db, "addons")
                # Once only: after that the database holds the list, also a list switched all off.
                fresh = db.execute("INSERT INTO state_kv (key, value) VALUES ('imported:addons.json', '') "
                                   "ON CONFLICT DO NOTHING").rowcount == 1
                if fresh:
                    for name in a:
                        db.execute("INSERT INTO addons VALUES (%s) ON CONFLICT DO NOTHING", (str(name),))
                    bump(db, "addons")
            done["addons.json"] = f"{len(a)} add-ons" if fresh else "kept the database's add-ons"

        c = read_json(os.path.join(logs, "oauth-clients.json"))
        if isinstance(c, dict):
            n = 0
            with db.transaction():
                for cid, rec in c.items():
                    n += db.execute("INSERT INTO oauth_clients VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                    (cid, Jsonb(rec))).rowcount
                if n:
                    bump(db, "oauth_clients")      # a running server reads the clients again
            done["logs/oauth-clients.json"] = f"{n} clients"

        t = read_json(os.path.join(logs, "oauth-tokens.json"))
        if isinstance(t, dict):
            n = skipped = 0
            with db.transaction():
                for kind in ("refresh", "access", "spent"):
                    rows = t.get(kind)
                    for key, entry in (rows.items() if isinstance(rows, dict) else []):
                        if not _token_row_ok(entry):
                            skipped += 1
                            continue
                        n += db.execute("INSERT INTO oauth_tokens VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                                        (kind, str(key), Jsonb(entry))).rowcount
            done["logs/oauth-tokens.json"] = f"{n} tokens" + (f", {skipped} broken rows left out" if skipped else "")

        u = read_json(os.path.join(data, "users.json"))
        if isinstance(u, dict) and isinstance(u.get("users"), dict):
            import pg_users
            n = 0
            with db.transaction():
                for name, rec in pg_users.upgrade(u["users"]).items():
                    n += db.execute("INSERT INTO users VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                    (name, Jsonb(rec))).rowcount
                if isinstance(u.get("groups"), dict) and u["groups"]:   # SCIM groups (contrib/users/scim.py)
                    n += db.execute("INSERT INTO state_kv (key, value) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                    (pg_users.GROUPS_KEY, json.dumps(u["groups"], sort_keys=True))).rowcount
                if n:
                    bump(db, "users")
            done["users.json"] = f"{n} users"

        for kind, fname in LOG_KINDS.items():
            path = os.path.join(logs, fname)
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    lines = [ln.rstrip("\n") for ln in f if ln.strip()]
            except OSError:
                continue
            n = 0
            with db.transaction():
                have = {r[0] for r in db.execute("SELECT line FROM build_log WHERE kind = %s", (kind,))}
                for ln in lines:
                    if ln not in have:
                        db.execute("INSERT INTO build_log (kind, at, line) VALUES "
                                   "(%s, coalesce(%s::timestamp, now()), %s)", (kind, _line_time(ln), ln))
                        have.add(ln)
                        n += 1
            done[f"logs/{fname}"] = f"{n} lines"

        h = read_json(os.path.join(logs, "index-history.json"))
        if isinstance(h, list):
            n = 0
            with db.transaction():
                for point in h:
                    if isinstance(point, dict) and point.get("built"):
                        n += db.execute("INSERT INTO index_history (built, facts) VALUES (%s, %s) "
                                        "ON CONFLICT (built) DO NOTHING", (str(point["built"]), Jsonb(point))).rowcount
            done["logs/index-history.json"] = f"{n} points"

        try:
            with open(os.path.join(logs, "heads.txt"), encoding="utf-8") as f:
                heads = f.read().rstrip("\n")
            n = db.execute("INSERT INTO state_kv (key, value) VALUES ('heads', %s) ON CONFLICT DO NOTHING",
                           (heads,)).rowcount
            done["logs/heads.txt"] = "imported" if n else "kept the database's heads"
        except OSError:
            pass
        _mark_imported(db, os.path.abspath(data))
    for k, v in done.items():
        print(f"{k}: {v}", file=out)
    if not done:
        print("nothing to import", file=out)
    return done


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else ""
    try:
        if cmd == "import":
            import paths
            data, config = str(paths.data_home()), str(paths.config_home())
            for flag in ("--data", "--config"):
                if flag in args:
                    i = args.index(flag)
                    if flag == "--data":
                        data = args[i + 1]
                    else:
                        config = args[i + 1]
            with session() as db:
                pg.migrate(db)
            try:
                import_files(data, config, again="--again" in args)
            except AlreadyImported as e:
                print(f"pg_state: {e}", file=sys.stderr)
                return 4
            return 0
        if cmd == "log" and len(args) >= 3:
            log_line(args[1], args[2], unless_last="--unless-last" in args[3:])
            return 0
        if cmd == "build-heads" and args[1:] == ["set"]:    # the commits the last built graph holds (bin/ki)
            kv_set("build_heads", sys.stdin.read().rstrip("\n"))
            return 0
        if cmd == "heads" and args[1:] == ["get"]:
            value = kv_get("heads")
            if value is None:
                return 1          # no build yet: ki-refresh builds
            print(value)
            return 0
        if cmd == "heads" and args[1:] == ["set"]:
            kv_set("heads", sys.stdin.read().rstrip("\n"))
            return 0
    except Unavailable as e:
        print(f"pg_state: {e}", file=sys.stderr)
        return 3          # the database is down: not the same as "nothing there" (1)
    except ValueError as e:
        print(f"pg_state: {e}", file=sys.stderr)
        return 2
    print("usage: pg_state.py import [--data DIR] [--config DIR] [--again] | log <builds|steps|refresh> <line> "
          "[--unless-last] | heads get | heads set", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
