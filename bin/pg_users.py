#!/usr/bin/env python3
"""The users of the users plugin in Postgres: the table `users`, one row per user.

Why this module exists
----------------------
contrib/users/plugin.py keeps every user in `users.json` and changes it as one step under a flock: read
the file, change the record, write a new file. With KI_DATABASE_URL set, its `Store` calls this module
instead, and the same three steps are one transaction:

  * `transaction()` takes the row lock of `state_rev` ('users'), the flock of the file. A second server
    or the command line waits for it. Leaving the block with an error rolls everything back, so a failed
    save never leaves half a change, and the Store drops its copy in memory as it does after a failed file
    write.
  * `load()` reads the save counter, then the rows. The Store keeps its copy while the counter stays the
    same, as it keeps the file's copy while the file's inode and mtime stay the same.
  * `save()` writes the users whose record changed since the last load or save, deletes the users that
    went, and bumps the counter.

A record is stored as users.json has it: the password as scrypt with its salt, every token and reset
link as its SHA-256 only. Errors leave as pg_state.Unavailable (an OSError), like a failed file write.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import contextlib
import json

import pg_state

NAME = "users"


def upgrade(users: dict) -> dict:
    """Records of the first version of users.json (one key per user) get a `tokens` map, as the plugin
    does when it reads such a file."""
    for rec in users.values():
        if "tokens" not in rec:
            rec["tokens"] = {}
            if rec.get("key_hash"):
                rec["tokens"]["t1"] = {"hash": rec["key_hash"], "start": rec.get("key_start", ""),
                                       "label": "first key", "created": rec.get("key_issued"),
                                       "last_used": rec.get("last_used")}
            for field in ("key_hash", "key_start", "key_issued"):
                rec.pop(field, None)
    return users


def text(rec: dict) -> str:
    return json.dumps(rec, sort_keys=True)


def rev() -> int:
    with pg_state.session() as db:
        return pg_state.rev(db, NAME)


def load() -> tuple[int, dict]:
    """(save counter, {name: record}). The counter is read first: a save that lands between the two
    reads makes the counter look old, so the next check reads again; never the other way round."""
    with pg_state.session() as db:
        n = pg_state.rev(db, NAME)
        users = {name: rec for name, rec in db.execute("SELECT name, rec FROM users")}
    return n, upgrade(users)


@contextlib.contextmanager
def transaction():
    """One read, change and save, locked against every other process."""
    with pg_state.session() as db, db.transaction():
        pg_state.lock(db, NAME)
        yield db


GROUPS_KEY = "users.groups"   # state_kv: the SCIM groups of the plugin (contrib/users/scim.py), one JSON value


def load_groups() -> dict:
    """The SCIM groups ({id: record}); {} when there are none."""
    with pg_state.session() as db:
        row = db.execute("SELECT value FROM state_kv WHERE key = %s", (GROUPS_KEY,)).fetchone()
    try:
        data = json.loads(row[0]) if row else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def save(before: dict[str, str], users: dict, groups: dict | None = None) -> tuple[int, dict[str, str]]:
    """Write what changed against `before` ({name: text of the record as last read or written}), and the
    SCIM groups when given. -> (new save counter, the texts as now stored)."""
    from psycopg.types.json import Jsonb
    now = {name: text(rec) for name, rec in users.items()}
    with pg_state.session() as db, db.transaction():
        if groups is not None:
            db.execute("INSERT INTO state_kv (key, value) VALUES (%s, %s) ON CONFLICT (key) "
                       "DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                       (GROUPS_KEY, json.dumps(groups, sort_keys=True)))
        for name in [n for n in before if n not in now]:
            db.execute("DELETE FROM users WHERE name = %s", (name,))
        for name, t in now.items():
            if before.get(name) != t:
                db.execute("INSERT INTO users (name, rec) VALUES (%s, %s) ON CONFLICT (name) "
                           "DO UPDATE SET rec = EXCLUDED.rec", (name, Jsonb(users[name])))
        n = pg_state.bump(db, NAME)
    return n, now
