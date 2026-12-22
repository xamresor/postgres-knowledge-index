#!/usr/bin/env python3
"""How long the server keeps records that name a person, and the GDPR erase and export of one person.

Why this module exists
----------------------
A shared KI server writes down who asked what: one row per tool call with the user and the argument, the
audit events (sign-ins, admin actions), the code reading alerts, the used OAuth refresh tokens. That is
personal data. A company has to say how long it keeps it, delete it after that, and answer two requests of a
person: "what do you hold about me" and "delete it". This module is that one place.

  * **Retention.** One setting, `retention_days` (env KI_RETENTION_DAYS, the Settings page; default 90,
    0 = keep forever, at least 1 otherwise). The usage store (bin/usage.py, bin/pg_usage.py) deletes the
    calls and events older than that at its start and then once an hour, and calls `prune_logs` for the
    files of this module. bin/oauth.py forgets a used refresh token after it (`oauth.spent_days`).
  * **Arguments.** `retention_args_days` (env KI_RETENTION_ARGS_DAYS, default 0 = off): after it, the
    argument of a call is blanked; the row stays, so the counts per tool, user and day stay.
  * **Erase and export.** `ki privacy erase --user <name>` and `ki privacy export --user <name>`: every
    usage store of the data folder (or every store in Postgres), the audit events, the code reading alerts,
    the totals imported from the old JSON usage file, the OAuth tokens and the client sign-in list, and with
    `--account` the account of the users plugin. User names match without regard to case (the users plugin
    keeps them in lower case).

What it does not reach: the server's own output (stderr, journald, the Docker log driver) and whatever a
SIEM received from the audit add-on. Those keep what their own settings say (docs/privacy-retention.md).

File mode: `erase` refuses while a ki-http of this data folder runs (it keeps the OAuth tokens in memory
and would write them back), unless --force; then restart the server at once. Postgres mode revokes live.

CLI: privacy.py retention | prune | export --user <name> | erase --user <name> [--account] [--force]
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import contextlib
import glob
import json
import os
import re
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths  # noqa: E402

DAY = 86400
ALERT_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) user (\S+) ")


def _setting(key: str, default: int) -> int:
    try:
        import settings
        return int(settings.get(key))
    except Exception:  # noqa: BLE001 — a setting that cannot be read keeps the default, never breaks pruning
        return default


def retention_days() -> int:
    """Days the records that name a person are kept; 0 = forever."""
    return _setting("retention_days", 90)


def args_days() -> int:
    """Days after which the argument of a call is blanked; 0 = never (only with the call itself)."""
    return _setting("retention_args_days", 0)


def cutoff(now: float | None = None) -> float | None:
    """The Unix time before which records go, or None (keep forever)."""
    days = retention_days()
    return None if days <= 0 else (time.time() if now is None else now) - days * DAY


def args_cutoff(now: float | None = None) -> float | None:
    """The Unix time before which arguments are blanked, or None."""
    days = args_days()
    return None if days <= 0 else (time.time() if now is None else now) - days * DAY


def summary() -> str:
    """One line for the Settings page: what is kept and for how long."""
    days = retention_days()
    kept = "forever (retention_days = 0)" if days <= 0 else f"{days} days"
    args = args_days()
    arg_text = (f" The argument of a call is blanked after {args} days; the call stays in the counts."
                if args > 0 and (days <= 0 or args < days) else "")
    spent = ""
    try:
        import oauth
        spent = f" Used OAuth refresh tokens: {oauth.spent_days():g} days."
    except Exception:  # noqa: BLE001
        pass
    return ("This server keeps the tool calls with their user and argument, the audit events and the code reading "
            f"alerts for {kept}; older ones are deleted at the start and once an hour.{arg_text}{spent} Live sign-in "
            "tokens are kept while they are valid. The server log (stderr, journald, Docker) and a SIEM keep what "
            "their own settings say.")


# ---------------------------------------------------------------------------------- files: code alerts
def logs_dir() -> str:
    return os.path.join(str(paths.data_home()), "logs")


def alerts_file() -> str:
    return os.path.join(logs_dir(), "code-alerts.log")


def _alert_time(line: str) -> float | None:
    m = ALERT_LINE.match(line)
    if not m:
        return None
    try:
        import calendar
        return calendar.timegm(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


def _alert_user(line: str) -> str:
    m = ALERT_LINE.match(line)
    return m.group(2).lower() if m else ""


def _filter_alerts(lines: list[str], keep) -> tuple[list[str], int]:
    out = [x for x in lines if keep(x)]
    return out, len(lines) - len(out)


def _rewrite_alerts(keep, errors: list | None = None) -> int:
    """Keep only the alert lines `keep` accepts, in the file and (Postgres) in state_kv -> lines removed.
    Under the lock that bin/code_guard.py takes to write an alert, so a new alert is never lost. A file that
    exists but cannot be read or written raises; with `errors` it goes there and the database part still runs."""
    import code_guard
    removed = 0
    path = alerts_file()
    try:
        with code_guard.alerts_locked():
            try:
                with open(path, encoding="utf-8") as f:
                    lines = f.read().splitlines()
            except FileNotFoundError:     # only a missing file is "no alerts"; one that cannot be read raises
                lines = None
            if lines is not None:
                kept, n = _filter_alerts(lines, keep)
                if n:
                    tmp = f"{path}.tmp.{os.getpid()}"
                    try:
                        with open(tmp, "w", encoding="utf-8") as f:
                            f.write("".join(x + "\n" for x in kept))
                        os.replace(tmp, path)
                    except BaseException:
                        with contextlib.suppress(OSError):
                            os.unlink(tmp)
                        raise
                    removed += n
    except (OSError, ValueError) as e:
        if errors is None:
            raise
        errors.append(f"cannot rewrite {path}: {type(e).__name__}: {e}"[:500])
    if ki_env.pg_configured():
        gone = [0]

        def change(lines: list) -> list:
            kept, gone[0] = _filter_alerts(lines, keep)
            return kept
        try:
            code_guard.change_pg_alerts(change)
        except Exception as e:  # noqa: BLE001 — named, like the file
            if errors is None:
                raise
            errors.append(f"cannot rewrite the code alerts in the database: {type(e).__name__}: {e}"[:500])
        else:
            removed += gone[0]
    return removed


def imported_files() -> list[str]:
    """The old JSON usage files after their import (`*.json.imported`): a copy of totals that are in the
    store already, with user names and arguments. Older versions kept them; privacy removes them."""
    found = set(glob.glob(os.path.join(logs_dir(), "*.json.imported")))
    env = os.environ.get("KI_USAGE_FILE", "").strip()
    if env and os.path.isfile(env + ".imported"):
        found.add(env + ".imported")
    return sorted(found)


def drop_imported(errors: list | None = None) -> int:
    """Delete the `*.json.imported` copies -> how many. Never raises; a copy that stays is named on stderr and,
    when given, in `errors`."""
    n = 0
    for path in imported_files():
        try:
            os.remove(path)
            n += 1
        except OSError as e:
            sys.stderr.write(f"privacy: cannot remove {path}: {e}\n")
            if errors is not None:
                errors.append(f"cannot remove {path}: {e}")
    return n


def prune_logs(now: float | None = None) -> int:
    """Drop the code reading alerts older than the retention, and the imported JSON usage copies -> alert
    lines removed. Never raises."""
    drop_imported()
    cut = cutoff(now)
    if cut is None:
        return 0

    def keep(line: str) -> bool:
        t = _alert_time(line)
        return t is None or t >= cut
    try:
        return _rewrite_alerts(keep)
    except Exception as e:  # noqa: BLE001 — housekeeping, never an error of a call
        sys.stderr.write(f"privacy: cannot prune the code alerts: {e}\n")
        return 0


def legacy_strip(snapshot: dict, now: float | None = None) -> dict | None:
    """The totals imported from an old usage.json carry user names and arguments without a time per row:
    once the last day they count is older than the retention, the `users` and `args` parts go (the counts
    per tool and day stay); past the argument retention, `args` goes. -> the new snapshot, or None (no change)."""
    days = sorted((snapshot.get("days") or {}).keys())
    if not days:
        return None
    import calendar
    try:
        last = calendar.timegm(time.strptime(days[-1], "%Y-%m-%d")) + DAY
    except ValueError:
        return None
    drop = set()
    cut, acut = cutoff(now), args_cutoff(now)
    if cut is not None and last < cut:
        drop |= {"users", "args"}
    if acut is not None and last < acut:
        drop.add("args")
    drop &= {k for k, v in snapshot.items() if v}
    if not drop:
        return None
    return {k: ({} if k in drop else v) for k, v in snapshot.items()}


# ---------------------------------------------------------------------------------- the stores
def usage_files() -> list[str]:
    """The SQLite usage stores of the data folder: logs/usage*.sqlite and the one of KI_USAGE_FILE."""
    import usage
    found = set(glob.glob(os.path.join(logs_dir(), "usage*.sqlite")))
    env = os.environ.get("KI_USAGE_FILE", "").strip()
    if env and os.path.isfile(usage.db_path(env)):
        found.add(usage.db_path(env))
    return sorted(found)


def _same(a: str, b: str) -> bool:
    return str(a or "").lower() == str(b or "").lower()


# The admin actions of the users plugin whose `detail` is the name of an account (contrib/users/plugin.py). The event
# belongs to the admin who did it, so an erase takes the name out and keeps the event. The name is cut to 80 there.
NAMED_ACTIONS = ("password set", "password mail", "user add", "user reset", "user key", "user revoke", "user remove",
                 "user save")
ERASED = "[erased]"


def _named(mark: str) -> str:
    """The SQL condition of an event that names an account; its parameters are _named_args. `mark`: ? or %s."""
    return f"action IN ({', '.join([mark] * len(NAMED_ACTIONS))}) AND lower(detail) = lower({mark})"


def _named_args(user: str) -> tuple:
    return (*NAMED_ACTIONS, user.strip()[:80])


def _when(ts) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))


def _oauth_files() -> tuple[str, str]:
    return os.path.join(logs_dir(), "oauth-tokens.json"), os.path.join(logs_dir(), "oauth-clients.json")


class ExportError(Exception):
    """A file or store that exists but cannot be read: the export would be incomplete, so there is none."""


def _tables(db) -> set[str]:
    """The tables of a SQLite usage store: an old store may lack `events` or `legacy` (nothing to read there)."""
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _read_json(path: str):
    """The JSON of a file, or None when there is no file. A file that cannot be read or parsed raises: it may
    hold personal data, so it is never taken for empty."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _write_json(path: str, data) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _account_plugin(strict: bool = False):
    """The users plugin module when it is installed, else None. `strict`: a plugin that is installed but
    cannot be loaded raises (an erase with --account must not skip the account)."""
    try:
        import plugins
        path = plugins.installed().get("users")
        return plugins.load("users", path) if path else None
    except Exception:  # noqa: BLE001
        if strict:
            raise
        return None


def export(user: str) -> dict:
    """Everything this server stores about one person, as JSON-ready data. Secrets (token hashes, sealed
    tokens, password hashes) are left out: they are no information about the person."""
    out: dict = {"user": user, "generated": _when(time.time()), "retention_days": retention_days(),
                 "retention_args_days": args_days(), "tool_calls": [], "audit_events": [],
                 "admin_actions_on_account": [], "code_alerts": [],
                 "usage_totals_before_sqlite": [], "oauth_sign_ins": [], "oauth_tokens": [], "account": None}
    if ki_env.pg_configured():
        import pg_state
        with pg_state.session() as db:
            for store, ts, tool, project, ok, seconds, arg in db.execute(
                    'SELECT store, ts, tool, project, ok, seconds, arg FROM usage_calls '
                    'WHERE lower("user") = lower(%s) ORDER BY ts', (user,)):
                out["tool_calls"].append({"store": store, "time": _when(ts), "tool": tool, "projects": project,
                                          "ok": bool(ok), "seconds": seconds, "argument": arg})
            for store, ts, action, detail in db.execute(
                    'SELECT store, ts, action, detail FROM usage_events WHERE lower("user") = lower(%s) ORDER BY ts',
                    (user,)):
                out["audit_events"].append({"store": store, "time": _when(ts), "action": action, "detail": detail})
            for store, ts, action, detail in db.execute(
                    f"SELECT store, ts, action, detail FROM usage_events WHERE {_named('%s')} ORDER BY ts",
                    _named_args(user)):
                out["admin_actions_on_account"].append({"store": store, "time": _when(ts), "action": action,
                                                        "account": detail})
            for store, snap in db.execute("SELECT store, snapshot FROM usage_legacy"):
                hit = {k: v for k, v in ((snap or {}).get("users") or {}).items() if _same(k, user)}
                if hit:
                    out["usage_totals_before_sqlite"].append({"store": store, "calls_per_tool": hit})
            clients = {cid: rec for cid, rec in db.execute("SELECT client_id, data FROM oauth_clients")}
            tokens = [(kind, data) for kind, _key, data in db.execute("SELECT kind, key, data FROM oauth_tokens")]
    else:
        for path in usage_files():
            try:
                _export_store(path, user, out)
            except (sqlite3.Error, ValueError, AttributeError) as e:
                raise ExportError(f"cannot read {path}: {type(e).__name__}: {e}") from None
        tok_file, cli_file = _oauth_files()
        clients, data = {}, {}
        for path, box in ((cli_file, "clients"), (tok_file, "data")):
            try:
                got = _read_json(path) or {}
            except (OSError, ValueError) as e:
                raise ExportError(f"cannot read {path}: {type(e).__name__}: {e}") from None
            if box == "clients":
                clients = got
            else:
                data = got
        tokens = [(kind, v) for kind in ("refresh", "access", "spent")
                  for v in ((data.get(kind) or {}).values() if isinstance(data, dict) else [])]
    out["code_alerts"] = [x for x in _all_alerts() if _same(_alert_user(x), user)]
    for cid, rec in (clients.items() if isinstance(clients, dict) else []):
        for name, stamp in ((rec or {}).get("users") or {}).items():
            if _same(name, user):
                out["oauth_sign_ins"].append({"client_id": cid, "client_name": rec.get("client_name", ""),
                                              "last_sign_in": _when(stamp) if isinstance(stamp, (int, float)) else stamp})
    for kind, v in tokens:
        if isinstance(v, dict) and _same(v.get("user"), user):
            item = {"kind": kind, "client_id": v.get("client_id", "")}
            for f in ("exp", "when"):
                if isinstance(v.get(f), (int, float)):
                    item["expires" if f == "exp" else "used"] = _when(v[f])
            out["oauth_tokens"].append(item)
    out["account"] = _account(user, strict=True)
    return out


def _export_store(path: str, user: str, out: dict) -> None:
    """The rows of one SQLite usage store about `user`, into `out`. Raises when the store cannot be read."""
    store = os.path.basename(path)[:-len(".sqlite")]
    with contextlib.closing(sqlite3.connect(path, timeout=10)) as db:
        tables = _tables(db)
        for ts, tool, project, ok, seconds, arg in db.execute(
                "SELECT ts, tool, project, ok, seconds, arg FROM calls WHERE user = ? COLLATE NOCASE "
                "ORDER BY ts", (user,)):
            out["tool_calls"].append({"store": store, "time": _when(ts), "tool": tool, "projects": project,
                                      "ok": bool(ok), "seconds": seconds, "argument": arg})
        if "events" in tables:
            for ts, action, detail in db.execute(
                    "SELECT ts, action, detail FROM events WHERE user = ? COLLATE NOCASE ORDER BY ts", (user,)):
                out["audit_events"].append({"store": store, "time": _when(ts), "action": action, "detail": detail})
            for ts, action, detail in db.execute(
                    f"SELECT ts, action, detail FROM events WHERE {_named('?')} ORDER BY ts", _named_args(user)):
                out["admin_actions_on_account"].append({"store": store, "time": _when(ts), "action": action,
                                                        "account": detail})
        if "legacy" in tables:
            for (raw,) in db.execute("SELECT snapshot FROM legacy"):
                snap = json.loads(raw)
                hit = {k: v for k, v in (snap.get("users") or {}).items() if _same(k, user)}
                if hit:
                    out["usage_totals_before_sqlite"].append({"store": store, "calls_per_tool": hit})


def _all_alerts() -> list[str]:
    """The code reading alerts of the file and (Postgres) of state_kv. Raises ExportError when one exists but
    cannot be read: an export without them would look complete."""
    lines: list[str] = []
    try:
        with open(alerts_file(), encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        raise ExportError(f"cannot read {alerts_file()}: {type(e).__name__}: {e}") from None
    if ki_env.pg_configured():
        try:
            import pg_state
            stored = json.loads(pg_state.kv_get("code_alerts") or "[]")
        except Exception as e:  # noqa: BLE001 — named in the error, never a silent gap
            raise ExportError(f"cannot read the code alerts in the database: {type(e).__name__}: {e}") from None
        for x in stored if isinstance(stored, list) else []:
            if x not in lines:
                lines.append(x)
    return lines


def _account(user: str, strict: bool = False) -> dict | None:
    """The account of the users plugin, without secrets; None when there is none. `strict` (the export): a
    plugin that is installed but cannot be loaded or read raises ExportError, so an export never leaves the
    account out in silence."""
    try:
        mod = _account_plugin(strict=strict)
    except Exception as e:  # noqa: BLE001
        raise ExportError(f"cannot load the users plugin: {type(e).__name__}: {e}") from None
    if mod is None:
        return None
    try:
        rec = mod.store().all().get(user.strip().lower())
    except Exception as e:  # noqa: BLE001
        if strict:
            raise ExportError(f"cannot read the users plugin's accounts: {type(e).__name__}: {e}") from None
        return None
    if not rec:
        return None
    keep = {k: rec.get(k) for k in ("projects", "admin", "disabled", "created", "last_used", "source", "email",
                                     "host_logins") if k in rec}
    keep["tokens"] = [{k: t.get(k) for k in ("label", "kind", "created", "last_used")}
                      for t in (rec.get("tokens") or {}).values()]
    keep["has_password"] = bool(rec.get("pw"))
    return keep


def erase(user: str, account: bool = False) -> dict:
    """Delete every record of one person -> {what: how many}. `account` also removes the account of the users
    plugin (the person cannot sign in any more); when that fails (or the plugin cannot be loaded),
    `account_error` says why and the counts show what was deleted before it. A store or file that exists but
    cannot be read, written or removed, and a database error, go into `errors` (a list); the rest of the erase
    still runs, and the counts say only what was deleted."""
    if not str(user or "").strip():
        raise ValueError("a user name is needed")
    n = {"tool_calls": 0, "audit_events": 0, "names_in_admin_actions": 0, "code_alerts": 0,
         "usage_totals_before_sqlite": 0, "oauth_sign_ins": 0, "oauth_tokens": 0, "imported_usage_files": 0, "account": 0}
    errors: list[str] = []
    if ki_env.pg_configured():
        try:
            _erase_pg(user, n)
        except Exception as e:  # noqa: BLE001 — one transaction: nothing of it was deleted; named, exit 1
            errors.append(f"the database (nothing deleted there): {type(e).__name__}: {e}"[:500])
    else:
        _erase_files(user, n, errors)
    n["code_alerts"] = _rewrite_alerts(lambda line: not _same(_alert_user(line), user), errors)
    n["imported_usage_files"] = drop_imported(errors)
    if account:
        try:
            mod = _account_plugin(strict=True)
            if mod is not None:
                store = mod.store()
                if store.all().get(user.strip().lower()) is not None:
                    store.remove(user)
                    n["account"] = 1
        except Exception as e:  # noqa: BLE001 — named in the answer; main() exits with 1
            n["account_error"] = f"{type(e).__name__}: {e}"[:300]
    if errors:
        n["errors"] = errors
    return n


def _erase_pg(user: str, n: dict) -> None:
    """Postgres: one transaction over every table; the counts go into `n` only after the commit."""
    import pg_state
    got = {"tool_calls": 0, "audit_events": 0, "names_in_admin_actions": 0, "usage_totals_before_sqlite": 0,
           "oauth_tokens": 0, "oauth_sign_ins": 0}
    with pg_state.session() as db, db.transaction():
        got["tool_calls"] = db.execute('DELETE FROM usage_calls WHERE lower("user") = lower(%s)', (user,)).rowcount
        got["audit_events"] = db.execute('DELETE FROM usage_events WHERE lower("user") = lower(%s)',
                                         (user,)).rowcount
        got["names_in_admin_actions"] = db.execute(
            f"UPDATE usage_events SET detail = %s WHERE {_named('%s')}", (ERASED, *_named_args(user))).rowcount
        # FOR UPDATE: the retention of a server (bin/pg_usage.py) changes these rows too; it waits now
        for store, snap in db.execute("SELECT store, snapshot FROM usage_legacy FOR UPDATE").fetchall():
            users = (snap or {}).get("users") or {}
            hit = [k for k in users if _same(k, user)]
            if hit:
                from psycopg.types.json import Jsonb
                new = {**snap, "users": {k: v for k, v in users.items() if k not in hit}}
                done = db.execute("UPDATE usage_legacy SET snapshot = %s WHERE store = %s AND snapshot = %s",
                                  (Jsonb(new), store, Jsonb(snap))).rowcount
                if not done:
                    raise RuntimeError(f"the imported totals of {store!r} changed during the erase; "
                                       "nothing was deleted, run it again")
                got["usage_totals_before_sqlite"] += len(hit)
        got["oauth_tokens"] = db.execute(
            "DELETE FROM oauth_tokens WHERE lower(data->>'user') = lower(%s)", (user,)).rowcount
        changed = False
        # FOR UPDATE: a sign-in (bin/oauth.py _touch_client_pg, one UPDATE of the row) waits for this
        # transaction, or this read waits for it: the rewrite below never drops a newer sign-in
        for cid, rec in db.execute("SELECT client_id, data FROM oauth_clients FOR UPDATE").fetchall():
            users = (rec or {}).get("users") or {}
            hit = [k for k in users if _same(k, user)]
            if hit:
                from psycopg.types.json import Jsonb
                db.execute("UPDATE oauth_clients SET data = %s WHERE client_id = %s",
                           (Jsonb({**rec, "users": {k: v for k, v in users.items() if k not in hit}}), cid))
                got["oauth_sign_ins"] += len(hit)
                changed = True
        if changed:
            pg_state.bump(db, "oauth_clients")
    for k, v in got.items():
        n[k] += v


def _erase_store(path: str, user: str) -> dict:
    """One SQLite usage store, in one write transaction: the retention of a server (usage.Usage._prune) waits,
    and cannot write back a snapshot it read before this change. -> the counts. A database error rolls the
    store back and raises; a table an old store does not have is nothing to delete."""
    got = {"tool_calls": 0, "audit_events": 0, "names_in_admin_actions": 0, "usage_totals_before_sqlite": 0}
    with contextlib.closing(sqlite3.connect(path, timeout=10, isolation_level=None)) as db:
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("BEGIN IMMEDIATE")
        try:
            tables = _tables(db)
            got["tool_calls"] = db.execute("DELETE FROM calls WHERE user = ? COLLATE NOCASE", (user,)).rowcount
            if "events" in tables:
                got["audit_events"] = db.execute("DELETE FROM events WHERE user = ? COLLATE NOCASE",
                                                 (user,)).rowcount
                got["names_in_admin_actions"] = db.execute(
                    f"UPDATE events SET detail = ? WHERE {_named('?')}", (ERASED, *_named_args(user))).rowcount
            if "legacy" in tables:
                for rowid, raw in db.execute("SELECT rowid, snapshot FROM legacy").fetchall():
                    snap = json.loads(raw)
                    users = snap.get("users") or {}
                    hit = [k for k in users if _same(k, user)]
                    if hit:
                        snap["users"] = {k: v for k, v in users.items() if k not in hit}
                        db.execute("UPDATE legacy SET snapshot = ? WHERE rowid = ?", (json.dumps(snap), rowid))
                        got["usage_totals_before_sqlite"] += len(hit)
            db.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                db.execute("ROLLBACK")
            raise
    return got


def _erase_files(user: str, n: dict, errors: list) -> None:
    """File mode: every SQLite usage store, then the OAuth token and client files. A stage that fails goes
    into `errors` and the next one still runs; a count says only what was really deleted."""
    for path in usage_files():
        try:
            got = _erase_store(path, user)
        except Exception as e:  # noqa: BLE001 — named in the answer; main() exits with 1
            errors.append(f"cannot erase in {path} (nothing deleted there): {type(e).__name__}: {e}"[:500])
            continue
        for k, v in got.items():
            n[k] += v
    tok_file, cli_file = _oauth_files()
    try:
        data = _read_json(tok_file)
    except (OSError, ValueError) as e:
        errors.append(f"cannot read {tok_file}: {e}")
        data = None
    if isinstance(data, dict):
        gone = 0
        for kind in ("refresh", "access", "spent"):
            rows = data.get(kind) or {}
            hit = [k for k, v in rows.items() if isinstance(v, dict) and _same(v.get("user"), user)]
            for k in hit:
                del rows[k]
            gone += len(hit)
        try:
            if gone:
                _write_json(tok_file, data)
            n["oauth_tokens"] += gone
        except OSError as e:
            errors.append(f"cannot write {tok_file}: {e}")
    try:
        clients = _read_json(cli_file)
    except (OSError, ValueError) as e:
        errors.append(f"cannot read {cli_file}: {e}")
        clients = None
    if isinstance(clients, dict):
        gone = 0
        for rec in clients.values():
            users = (rec or {}).get("users") or {}
            hit = [k for k in users if _same(k, user)]
            for k in hit:
                del users[k]
            gone += len(hit)
        try:
            if gone:
                _write_json(cli_file, clients)
            n["oauth_sign_ins"] += gone
        except OSError as e:
            errors.append(f"cannot write {cli_file}: {e}")


def _server_store() -> str:
    """The usage store a ki-http of this data folder keeps open (KI_USAGE_FILE, else logs/usage.json)."""
    import usage
    return os.path.realpath(usage.db_path(os.environ.get("KI_USAGE_FILE", "").strip()
                                          or os.path.join(logs_dir(), "usage.json")))


def running_server() -> int | None:
    """The pid of a ki-http that serves this data folder, or None. File mode only matters: that server holds
    the OAuth tokens in memory and writes them back. A process counts when its command line runs `ki-http`
    and it holds this folder's usage store open (or its open files cannot be read: then it may be ours).
    Reads /proc; where there is none (macOS), nothing is found."""
    store = _server_store()
    me = os.getpid()
    for pid in (int(x) for x in os.listdir("/proc") if x.isdigit()) if os.path.isdir("/proc") else ():
        if pid == me:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        if not any(os.path.basename(a.decode("utf-8", "replace")) == "ki-http" for a in args[:4]):
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            return pid
        for fd in fds:
            with contextlib.suppress(OSError):
                if os.readlink(f"/proc/{pid}/fd/{fd}") == store:
                    return pid
    return None


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="ki privacy", description="Retention, and the GDPR export and erase of one person.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("retention", help="what is kept and for how long")
    sub.add_parser("prune", help="delete what is past the retention now (the servers do it once an hour)")
    for name, text in (("export", "print, as JSON, what this server stores about one person"),
                       ("erase", "delete what this server stores about one person")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--user", required=True)
        if name == "erase":
            p.add_argument("--account", action="store_true",
                           help="also remove the account of the users plugin (the person cannot sign in again)")
            p.add_argument("--force", action="store_true",
                           help="file mode: erase although a ki-http of this data folder runs (restart it at once)")
    a = ap.parse_args(argv)
    if a.cmd == "retention":
        print(summary())
    elif a.cmd == "prune":
        import usage
        if ki_env.pg_configured():   # every store of the database (a store is the name of its old file)
            import pg_state
            with pg_state.session() as db:
                names = [r[0] for r in db.execute("SELECT store FROM usage_calls UNION SELECT store FROM "
                                                  "usage_events UNION SELECT store FROM usage_legacy")]
            paths_ = [os.path.join(logs_dir(), name + ".sqlite") for name in names]
        else:
            paths_ = usage_files()
        for path in paths_:
            usage.Usage(path[:-len(".sqlite")])   # opening a store applies the retention (Usage._prune)
        prune_logs()
        print(f"pruned: {summary()}")
    elif a.cmd == "export":
        try:
            data = export(a.user)
        except (ExportError, OSError, ValueError, sqlite3.Error) as e:
            sys.stderr.write(f"error: {e}\nNo export was written: it would miss what that file holds. Fix the "
                             "cause and run the export again.\n")
            return 1
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        pid = None if ki_env.pg_configured() else running_server()
        if pid is not None and not a.force:
            sys.stderr.write(f"error: ki-http runs on this data folder (pid {pid}). It keeps the OAuth tokens in "
                             "memory: the person could go on signing in, and its next save would write the tokens "
                             "back. Stop it, run the erase, start it again; or add --force and restart it at once. "
                             "Nothing was deleted.\n")
            return 1
        n = erase(a.user, account=a.account)
        failed = n.pop("account_error", None)
        errors = n.pop("errors", [])
        print(json.dumps({"user": a.user, "deleted": n}, indent=2))
        for e in errors:
            sys.stderr.write(f"error: {e}\n")
        if errors:
            sys.stderr.write("error: the erase is NOT complete: data of this person may remain in the places above. "
                             "Fix the cause and run the erase again.\n")
        if pid is not None and (n["oauth_tokens"] or n["oauth_sign_ins"]):
            sys.stderr.write(f"ki-http (pid {pid}) keeps the OAuth tokens in memory and writes them back with its "
                             "next change: restart it now.\n")
        if failed:
            sys.stderr.write(f"error: the account was NOT removed ({failed}). The records above are deleted; the "
                             "person can still sign in. Fix the cause and run the erase with --account again.\n")
            return 1
        if errors:
            return 1
        if not a.account and _account(a.user) is not None:
            sys.stderr.write("The account of the users plugin stays: add --account to remove it too.\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
