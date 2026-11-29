#!/usr/bin/env python3
"""Tool usage counters in Postgres: bin/usage.py `Usage` with the rows in the tables of migration 030.

Why this module exists
----------------------
With KI_DATABASE_URL set, `usage.Usage(path)` gives a `PgUsage`: the same methods, the same answers,
the rows in `usage_calls`, `usage_events` and `usage_legacy` instead of a SQLite file.
The name of the old database file (`usage-local`, `usage`) is the `store` column, so ki-mcp and ki-http
keep their counters apart as their two files did.

Recording never fails a tool call: a row that cannot be written is dropped with one log line a minute.
A reading (the admin pages, /metrics, the `usage` tool) raises pg_state.Unavailable, an OSError with
a plain message, when the database is down.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import json
import os
import threading
import time

import pg_state
import usage
from usage import RECENT, USAGE_DAYS, USAGE_HOURS, USAGE_TOP_ARGS, _add

WARN_EVERY = 60.0   # seconds between two log lines about rows that could not be written


class PgUsage(usage.Usage):
    def __init__(self, path: str, flush_every: float = 30.0):  # noqa: D107 — flush_every: kept for callers
        self.path = path
        self.store = os.path.basename(usage.db_path(path))[:-len(".sqlite")]
        self._lock = threading.Lock()
        self._snap: tuple[float, dict] | None = None
        self._pruned = 0.0
        self._warned = 0.0
        self._import_json(path)
        self._prune()

    def _warn(self, what: str, e: Exception) -> None:
        """One log line a minute while the database is down, not one per tool call."""
        if time.monotonic() - self._warned > WARN_EVERY:
            self._warned = time.monotonic()
            usage._log(f"usage: cannot {what}: {e}")

    def _write(self, sql: str, params: tuple = ()) -> None:
        with pg_state.session() as db:
            db.execute(sql, params)

    def _prune(self) -> None:
        cut = time.time() - USAGE_DAYS * 86400
        try:
            with pg_state.session() as db, db.transaction():
                db.execute("DELETE FROM usage_calls WHERE store = %s AND ts < %s", (self.store, cut))
                db.execute("DELETE FROM usage_events WHERE store = %s AND ts < %s", (self.store, cut))
        except Exception as e:  # noqa: BLE001 — pruning is housekeeping, never an error of a call
            self._warn("drop old rows", e)
        self._pruned = time.monotonic()

    def _import_json(self, path: str) -> None:
        if not path.endswith(".json") or not os.path.isfile(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict) and old.get("tools"):
                self._write("INSERT INTO usage_legacy (store, snapshot) VALUES (%s, %s::jsonb)",
                            (self.store, json.dumps(old)))
            os.replace(path, path + ".imported")   # only after the row is in: a failed import tries again
        except (OSError, ValueError) as e:
            usage._log(f"usage: cannot import {path}: {e}")

    def record(self, tool: str, user: str, args: dict, ok: bool, seconds: float) -> None:
        project = ",".join(p.strip() for p in str(args.get("project") or "all").split(",") if p.strip()) or "all"
        try:
            self._write('INSERT INTO usage_calls (store, ts, tool, "user", project, ok, seconds, arg) '
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (self.store, time.time(), tool, user, project, bool(ok), round(seconds, 3),
                         self.arg_key(args, tool)))
            with self._lock:
                self._snap = None
        except Exception as e:  # noqa: BLE001 — counting never fails the call it counts
            self._warn("record a call", e)
        if time.monotonic() - self._pruned > usage.PRUNE_EVERY:
            self._prune()

    def event(self, user: str, action: str, detail: str = "") -> None:
        try:
            import addons
            if not addons.on("audit"):
                return
        except Exception:  # noqa: BLE001
            return
        try:
            self._write('INSERT INTO usage_events (store, ts, "user", action, detail) VALUES (%s, %s, %s, %s, %s)',
                        (self.store, time.time(), str(user or "?")[:120], str(action)[:60], str(detail)[:300]))
        except Exception as e:  # noqa: BLE001
            self._warn("record an event", e)

    def events(self, limit: int = 100, user: str = "") -> list[tuple]:
        sql, params = 'SELECT ts, "user", action, detail FROM usage_events WHERE store = %s', [self.store]
        if user:
            sql += ' AND "user" = %s'
            params.append(user)
        sql += " ORDER BY ts DESC LIMIT %s"
        params.append(limit)
        return [(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), u, a, d)
                for ts, u, a, d in self._rows(sql, tuple(params))]

    def calls(self, limit: int = 200, user: str = "", tool: str = "", errors: bool = False) -> list[tuple]:
        sql, params = 'SELECT ts, "user", tool, project, ok, seconds, arg FROM usage_calls WHERE store = %s', \
            [self.store]
        for col, val in (('"user"', user), ("tool", tool)):
            if val:
                sql += f" AND {col} = %s"
                params.append(val)
        if errors:
            sql += " AND NOT ok"
        sql += " ORDER BY ts DESC LIMIT %s"
        params.append(limit)
        return [(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), u, t, p, bool(ok), s, a)
                for ts, u, t, p, ok, s, a in self._rows(sql, tuple(params))]

    # ------------------------------------------------------------------ reading
    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with pg_state.session() as db:
            return db.execute(sql, params).fetchall()

    def p95(self, tool: str) -> float | None:
        r = sorted(s for (s,) in self._rows(
            "SELECT seconds FROM usage_calls WHERE store = %s AND tool = %s ORDER BY ts DESC LIMIT %s",
            (self.store, tool, RECENT)))
        if not r:
            r = sorted(self._legacy().get("recent", {}).get(tool) or [])
        return r[min(len(r) - 1, int(len(r) * 0.95))] if r else None

    def _legacy(self) -> dict:
        out: dict = {}
        for (snap,) in self._rows("SELECT snapshot FROM usage_legacy WHERE store = %s", (self.store,)):
            if isinstance(snap, dict):
                out = _add(out, snap)
        return out

    def _snapshot(self) -> dict:
        d: dict = {"since": time.strftime("%Y-%m-%d"), "tools": {}, "days": {}, "users": {}, "args": {},
                   "hours": {}, "projects": {}, "recent": {}}
        s = (self.store,)
        first = self._rows("SELECT MIN(ts) FROM usage_calls WHERE store = %s", s)[0][0]
        if first is not None:
            d["since"] = time.strftime("%Y-%m-%d", time.localtime(first))
        for tool, calls, errors, seconds in self._rows(
                "SELECT tool, COUNT(*), COUNT(*) FILTER (WHERE NOT ok), SUM(seconds) FROM usage_calls "
                "WHERE store = %s GROUP BY tool", s):
            d["tools"][tool] = {"calls": calls, "errors": errors, "seconds": round(seconds or 0.0, 1)}
        for day, tool, n in self._rows(
                "SELECT to_char(to_timestamp(ts), 'YYYY-MM-DD') AS day, tool, COUNT(*) FROM usage_calls "
                "WHERE store = %s GROUP BY day, tool", s):
            d["days"].setdefault(day, {})[tool] = n
        for hour, tool, n in self._rows(
                "SELECT to_char(to_timestamp(ts), 'YYYY-MM-DD HH24') AS hour, tool, COUNT(*) FROM usage_calls "
                "WHERE store = %s AND ts >= %s GROUP BY hour, tool", (self.store, time.time() - USAGE_HOURS * 3600)):
            d["hours"].setdefault(hour, {})[tool] = n
        for user, tool, n in self._rows(
                'SELECT "user", tool, COUNT(*) FROM usage_calls WHERE store = %s GROUP BY "user", tool', s):
            d["users"].setdefault(user, {})[tool] = n
        for project, tool, n in self._rows(
                "SELECT project, tool, COUNT(*) FROM usage_calls WHERE store = %s GROUP BY project, tool", s):
            for p in project.split(","):
                pr = d["projects"].setdefault(p, {})
                pr[tool] = pr.get(tool, 0) + n
        for tool, arg, n in self._rows(
                "SELECT tool, arg, n FROM (SELECT tool, arg, COUNT(*) AS n, ROW_NUMBER() OVER "
                "(PARTITION BY tool ORDER BY COUNT(*) DESC, arg) AS r FROM usage_calls "
                "WHERE store = %s AND arg <> '' GROUP BY tool, arg) t WHERE r <= %s ORDER BY tool, n DESC, arg",
                (self.store, USAGE_TOP_ARGS)):
            d["args"].setdefault(tool, {})[arg] = n
        for tool, seconds in self._rows(
                "SELECT tool, seconds FROM (SELECT tool, seconds, ts, ROW_NUMBER() OVER "
                "(PARTITION BY tool ORDER BY ts DESC) AS r FROM usage_calls WHERE store = %s) t "
                "WHERE r <= %s ORDER BY tool, ts", (self.store, RECENT)):
            d["recent"].setdefault(tool, []).append(seconds)
        legacy = self._legacy()
        if legacy:
            since = min(d["since"], str(legacy.get("since") or d["since"]))
            d = _add(d, {k: v for k, v in legacy.items() if k not in ("hours", "recent", "since")})
            d["since"] = since
        return d

    def own_args(self, user: str) -> dict:
        out: dict = {}
        for tool, arg in self._rows(
                "SELECT tool, arg FROM usage_calls WHERE store = %s AND \"user\" = %s AND arg <> ''",
                (self.store, user)):
            a = out.setdefault(tool, {})
            a[arg] = a.get(arg, 0) + 1
        return out

    def slow(self, limit: int = 20, since_hours: float = 48) -> list[tuple]:
        return [(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)), tool, user, project, seconds, arg)
                for ts, tool, user, project, seconds, arg in self._rows(
                    'SELECT ts, tool, "user", project, seconds, arg FROM usage_calls WHERE store = %s '
                    "AND ts >= %s ORDER BY seconds DESC, ts LIMIT %s",
                    (self.store, time.time() - since_hours * 3600, limit))]
