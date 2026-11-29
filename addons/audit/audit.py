#!/usr/bin/env python3
"""The audit add-on (`audit`, Knowledge Index, BSL 1.1, addons/LICENSE): who did what on the KI server.

Two lists, on the Audit tab of the admin pages:
  * sign-ins and admin actions: the server sends every such event to the plugins that listen
    (bin/plugins.py on_event); this add-on writes it into the table `events` of the usage store
    (`usage_events` with Postgres, one `store` per server). Nothing is written while it is off.
  * every tool call with its user, projects, argument, time and outcome: the rows the core counts
    anyway (bin/usage.py), read here.
The core drops rows older than USAGE_DAYS from both tables.
"""
from __future__ import annotations

import os
import sys
import time
import urllib.parse

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "bin")
if BIN not in sys.path:   # the core next to addons/
    sys.path.insert(0, BIN)


def _when(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def record(store, user: str, action: str, detail: str = "") -> None:
    """Write one event. Never fails the caller: a row that cannot be written is one log line."""
    row = (time.time(), str(user or "?")[:120], str(action)[:60], str(detail)[:300])
    try:
        if store.kind == "postgres":
            store.write('INSERT INTO usage_events (store, ts, "user", action, detail) VALUES (%s, %s, %s, %s, %s)',
                        (store.store, *row))
        else:
            store.write("INSERT INTO events (ts, user, action, detail) VALUES (?,?,?,?)", row)
    except Exception as e:  # noqa: BLE001
        store.warn("record an event", e)


def events(store, limit: int = 100, user: str = "") -> list[tuple]:
    """(when, user, action, detail), newest first."""
    if store.kind == "postgres":
        sql, params = 'SELECT ts, "user", action, detail FROM usage_events WHERE store = %s', [store.store]
        if user:
            sql += ' AND "user" = %s'
            params.append(user)
        sql += " ORDER BY ts DESC LIMIT %s"
    else:
        sql, params = "SELECT ts, user, action, detail FROM events", []
        if user:
            sql += " WHERE user = ?"
            params.append(user)
        sql += " ORDER BY ts DESC LIMIT ?"
    params.append(limit)
    return [(_when(ts), u, a, d) for ts, u, a, d in store.rows(sql, tuple(params))]


def calls(store, limit: int = 200, user: str = "", tool: str = "", errors: bool = False) -> list[tuple]:
    """(when, user, tool, projects, ok, seconds, argument) of single calls, newest first."""
    pg = store.kind == "postgres"
    mark = "%s" if pg else "?"
    where, params = ([("store = %s")], [store.store]) if pg else ([], [])
    for col, val in (('"user"' if pg else "user", user), ("tool", tool)):
        if val:
            where.append(f"{col} = {mark}")
            params.append(val)
    if errors:
        where.append("NOT ok" if pg else "ok = 0")
    sql = (f'SELECT ts, "user", tool, project, ok, seconds, arg FROM usage_calls' if pg
           else "SELECT ts, user, tool, project, ok, seconds, arg FROM calls")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY ts DESC LIMIT {mark}"
    params.append(limit)
    return [(_when(ts), u, t, p, bool(ok), s, a) for ts, u, t, p, ok, s, a in store.rows(sql, tuple(params))]


def body(base: str, usage, query: dict | None = None) -> str:
    """The Audit page: filters by user, tool and errors are links (no scripts)."""
    import admin
    esc, panel = admin.esc, admin.panel
    query = query or {}
    if usage is None or not hasattr(usage, "rows"):
        return '<main>' + panel("Audit", '<p class="muted">usage counting is off</p>') + '</main>'
    user, tool = str(query.get("user", "")), str(query.get("tool", ""))
    errors = query.get("errors") in ("1", "true", "on")

    def link(**kw) -> str:
        q = {"user": user, "tool": tool, "errors": "1" if errors else "", **kw}
        q = {k: v for k, v in q.items() if v}
        return f"{base}/admin/audit" + ("?" + urllib.parse.urlencode(q) if q else "")

    ev = events(usage, 100, user)
    ev_rows = "".join(f'<tr><td>{esc(w)}</td><td><a href="{esc(link(user=u))}">{esc(u)}</a></td>'
                      f'<td>{esc(a)}</td><td class="mono">{esc(d)}</td></tr>' for w, u, a, d in ev)
    rows = calls(usage, 200, user, tool, errors)
    call_rows = "".join(
        f'<tr><td>{esc(w)}</td><td><a href="{esc(link(user=u))}">{esc(u)}</a></td>'
        f'<td><a href="{esc(link(tool=t))}">{esc(t)}</a></td><td>{esc(p)}</td>'
        f'<td class="mono">{esc(a[:80])}</td><td class="n">{s:.2f} s</td>'
        f'<td>{"ok" if ok else "<b>error</b>"}</td></tr>' for w, u, t, p, ok, s, a in rows)
    shown = " · ".join(x for x in (f"user {user}" if user else "", f"tool {tool}" if tool else "",
                                    "errors only" if errors else "") if x) or "everything"
    filters = (f'<p class="muted">Showing {esc(shown)}. <a href="{esc(link(errors="" if errors else "1"))}">'
               f'{"all calls" if errors else "errors only"}</a> · <a href="{base}/admin/audit">reset</a></p>')
    return ('<main><div class="stack">' + filters
            + panel("Sign-ins and admin actions",
                    '<table><tr><th>When</th><th>User</th><th>Action</th><th>Detail</th></tr>'
                    + (ev_rows or '<tr><td colspan="4" class="muted">none yet</td></tr>') + '</table>',
                    "the last 100")
            + panel("Tool calls",
                    '<table><tr><th>When</th><th>User</th><th>Tool</th><th>Projects</th><th>Argument</th>'
                    '<th class="n">Time</th><th>Result</th></tr>'
                    + (call_rows or '<tr><td colspan="7" class="muted">none</td></tr>') + '</table>',
                    "the last 200, kept 90 days")
            + '</div></main>')


def page(base: str, usage, query: dict | None = None) -> tuple[int, str, str]:
    """(status, title, body). The database down: a page with the reason, not a broken connection."""
    import admin
    try:
        return 200, "KI admin · audit", body(base, usage, query)
    except OSError as e:
        if not admin._outage(e):
            raise
        return 200, "KI admin · audit", f"<main>{admin._outage_note(str(e))}</main>"
