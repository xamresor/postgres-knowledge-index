#!/usr/bin/env python3
"""How much source code a user of a shared server may take out, and who is told when someone reads a lot.

Why this module exists
----------------------
`code_read`, `code_grep` and the function bodies of `search` answer with the code itself. A user with a
grant on a project could read all of it in a few thousand calls: a script does that in minutes. Project
grants decide WHAT a user may see; this module decides HOW MUCH of the source and keeps it visible:

  * **No source code** (a user's `source: false`, from the users plugin or the permission webhook). The
    tools that print code are refused (`code_read`, `code_grep`), `search` shows no function bodies. The
    graph, the routes, the map, the docs and one line per hit stay: answers about the code without the
    code. Measured on 30 questions: about 0.89 of the answers a full-access agent gets, against 0.95.
  * **A daily quota** of code lines per user (`code_lines_per_day`, off by default). Each line of code an
    answer prints counts once. Over it, the tools that print code are refused until the next day (UTC).
  * **An alert** when a user opens more different files in one hour than `code_files_alert_per_hour`
    (200 by default): one line in the server log and in `<data>/logs/code-alerts.log`, once per user and
    hour. Bulk reading becomes visible, not impossible.

A local server (ki-mcp, no user) is never limited: it reads the developer's own checkout. KI_NO_SOURCE=1
takes the source code away for every caller of a server, local ones included.

The counters live in the process, and with Postgres also in `state_kv`, so several server processes
share them; two processes that write at the same moment may lose a few lines of count, never a refusal.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths  # noqa: E402

#: The caller of the running tool call: {"user": name, "source": bool}. None = a local server.
POLICY: contextvars.ContextVar[dict | None] = contextvars.ContextVar("ki_code_policy", default=None)

_lock = threading.Lock()
_lines: dict[tuple[str, str], int] = {}               # (user, UTC day) -> lines printed
_files: dict[tuple[str, str], set[str]] = {}           # (user, UTC hour) -> files opened
_alerted: set[tuple[str, str]] = set()


class Refused(Exception):
    """The caller may not get this code now; the message says why and what still works."""


@contextlib.contextmanager
def caller(user: str | None, source: bool = True):
    """Run a tool call as this user (ki-http wraps each call). A local call leaves POLICY at None."""
    token = POLICY.set({"user": user, "source": bool(source)} if user else None)
    try:
        yield
    finally:
        POLICY.reset(token)


def _env_no_source() -> bool:
    """KI_NO_SOURCE=1: the whole server answers without the code itself, also for a local caller (a demo,
    a server for support people)."""
    return os.environ.get("KI_NO_SOURCE", "").strip().lower() in ("1", "true", "yes", "on")


def source_allowed() -> bool:
    p = POLICY.get()
    if p is None:
        return not _env_no_source()
    return p.get("source", True) and not _env_no_source()


def _setting(key: str, default: int) -> int:
    """A number from settings (bin/settings.py); `off` and a bad value -> 0 = no limit."""
    try:
        import settings
        raw = settings.get(key)
    except Exception:  # noqa: BLE001 — no settings module or an unreadable store: the default
        return default
    return int(raw) if str(raw).isdigit() else 0


def lines_per_day() -> int:
    return _setting("code_lines_per_day", 0)


def metered() -> bool:
    """This call runs as a user of the shared server whose code lines are counted against a daily limit."""
    return POLICY.get() is not None and bool(lines_per_day())


def files_alert_per_hour() -> int:
    return _setting("code_files_alert_per_hour", 200)


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def _hour(now: float) -> str:
    return time.strftime("%Y-%m-%dT%H", time.gmtime(now))


def _pg() -> bool:
    return bool(os.environ.get("KI_DATABASE_URL", "").strip())


def _shared_lines(user: str, day: str, add: int) -> int:
    """The user's lines of the day across processes (Postgres), with `add` added; else this process."""
    key = (user, day)
    with _lock:
        _lines[key] = _lines.get(key, 0) + add
        local = _lines[key]
    if not _pg():
        return local
    try:
        import pg_state
        total = pg_state.kv_add(f"code_lines:{user}:{day}", add)   # one atomic add over all replicas
        return max(total, local)
    except Exception:  # noqa: BLE001 — the database down: the count of this process
        return local


def check(what: str) -> None:
    """Before a tool prints code: refuse when the caller has no source access or its quota is used up."""
    p = POLICY.get()
    if p is None and not _env_no_source():
        return
    if not source_allowed():
        raise Refused(f"{what}: your access to this server has no source code. Ask with search, "
                      "graph_explain, graph_affected or contracts_search: they answer with names, files "
                      "and lines, not the code.")
    limit = lines_per_day()
    if limit and p is not None and _shared_lines(p["user"], _day(time.time()), 0) >= limit:
        raise Refused(f"{what}: your {limit} lines of code for today are used up (they renew at 00:00 UTC). "
                      "search, graph_explain, graph_affected and contracts_search still answer.")


def charge(files: dict[str, int], now: float | None = None) -> None:
    """Count what an answer printed: {file path: lines of code}. Raises nothing: the answer is out."""
    p = POLICY.get()
    if p is None or not files:
        return
    now = time.time() if now is None else now
    user = p["user"]
    _shared_lines(user, _day(now), sum(files.values()))
    hour = _hour(now)
    with _lock:
        seen = _files.setdefault((user, hour), set())
        seen.update(files)
        count = len(seen)
        for k in [k for k in _files if k[1] < hour]:     # older hours are not needed any more
            del _files[k]
        limit = files_alert_per_hour()
        fire = bool(limit) and count > limit and (user, hour) not in _alerted
        if fire:
            _alerted.add((user, hour))
    if fire:
        alert(f"user {user} opened {count} different code files in the hour {hour}:00 UTC "
              f"(alert above {limit}; code_files_alert_per_hour)")


ALERTS_KEY = "code_alerts"


@contextlib.contextmanager
def alerts_locked():
    """Hold the lock of `<data>/logs/code-alerts.log` (a file next to it) for the block: an alert written
    while bin/privacy.py rewrites the file (retention, erase) waits instead of getting lost."""
    import fcntl
    folder = os.path.join(str(paths.data_home()), "logs")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "code-alerts.lock"), "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def change_pg_alerts(change) -> None:
    """Postgres: replace the alert list of state_kv with `change(list)` in one transaction that locks the row,
    so two writers (an alert and a privacy rewrite, or two replicas) never lose each other's lines."""
    import pg_state
    with pg_state.session() as db, db.transaction():
        db.execute("INSERT INTO state_kv (key, value) VALUES (%s, '[]') ON CONFLICT DO NOTHING", (ALERTS_KEY,))
        raw = db.execute("SELECT value FROM state_kv WHERE key = %s FOR UPDATE", (ALERTS_KEY,)).fetchone()[0]
        try:
            old = json.loads(raw or "[]")
        except ValueError:
            old = []
        new = change(old if isinstance(old, list) else [])
        if new != old:
            db.execute("UPDATE state_kv SET value = %s, updated_at = now() WHERE key = %s",
                       (json.dumps(new), ALERTS_KEY))


def alert(message: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S ", time.gmtime()) + message
    sys.stderr.write(f"{line}\n")
    sys.stderr.flush()
    try:
        with alerts_locked():
            folder = os.path.join(str(paths.data_home()), "logs")
            with open(os.path.join(folder, "code-alerts.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError:
        pass
    if _pg():
        with contextlib.suppress(Exception):
            change_pg_alerts(lambda last: last[-49:] + [line])


def recent_alerts() -> list[str]:
    """The last alerts, newest last (for the admin pages)."""
    if _pg():
        with contextlib.suppress(Exception):
            import pg_state
            return json.loads(pg_state.kv_get(ALERTS_KEY) or "[]")
    try:
        with open(os.path.join(str(paths.data_home()), "logs", "code-alerts.log"), encoding="utf-8") as f:
            return [x.rstrip("\n") for x in f.readlines()[-50:]]
    except OSError:
        return []


def reset() -> None:
    """Forget the counters of this process (tests)."""
    with _lock:
        _lines.clear()
        _files.clear()
        _alerted.clear()
