#!/usr/bin/env python3
"""Server settings that an admin may change at run time: the registry, the file, the env override.

Why this module exists
----------------------
Most settings are env variables read once at start. A few are product decisions an admin makes on the
running server (the Settings page of /admin): who sees which contracts. Each of those lives here once,
with its choices, its default, its description and the env variable that overrides it.

  * **The file.** `<config>/settings.json`, a JSON object `{"contracts": "own"}`. Only keys of the
    registry count; anything else in the file is ignored. A write takes a flock on
    `settings.json.lock`, goes to a temp file and then `os.replace`, so a reader sees the old file or the
    new one and two processes never lose each other's change. Reads are cached by mtime: a change
    takes effect on the next call, without a restart (unless the setting says `restart`).
  * **The env variable.** When it is set, it wins, and the Settings page shows the value as locked
    ("set by KI_CONTRACTS").
  * **A bad value** (in the env or in the file) reads as the setting's `invalid` value. For a setting
    that guards access this is the closed choice, so a typo never opens more than intended.

  * **Postgres.** With KI_DATABASE_URL set, the values are rows of the table `settings` instead of the
    file (bin/pg_state.py). A save bumps a counter in the same transaction; a reader asks for that
    counter at most every PG_TTL seconds, so a change made by another process holds within that time.
    While the database is down, the last values read stay; with none read yet, a setting reads as its
    `invalid` value (the closed choice), never as the open default.

CLI: `settings.py list` | `settings.py get <key>` | `settings.py set <key> <value>`.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import contextlib
import fcntl
import json
import os
import sys
import threading
import time
from dataclasses import dataclass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths  # noqa: E402


@dataclass(frozen=True)
class Setting:
    key: str
    choices: tuple[str, ...]
    default: str
    description: str
    env: str
    restart: bool = False       # True: a change takes effect after a restart of the server
    invalid: str | None = None  # the value a bad value reads as (None: the default)
    minimum: int | None = None  # a number setting: any whole number from `minimum` up, or 0; `choices`
                                # are then only the suggestions of the Settings page
    answers: bool = True        # False: the setting never changes what a tool answers (not in generation())


REGISTRY: dict[str, Setting] = {s.key: s for s in (
    # 2026-12-17: the default is `own` (it was `all`). Under `all` a user limited to one project read the
    # routes, controller actions, middleware and file names of every other project through
    # contracts_search: a leak across teams unless the owner chose it.
    Setting("contracts", ("all", "own"), "own",
            "Who sees the contracts between services (contracts_search, connections, contract docs, the "
            "http_request edges to other projects). own (the default): a user sees only the contracts that "
            "touch an allowed project; the other side shows as a bare endpoint (method and URI). all: every "
            "signed-in user sees every contract, also of projects they may not see. The map of the code (KI_MAP) "
            "is written at build time: its pages follow with the next `ki update` or `ki docs`.",
            "KI_CONTRACTS", invalid="own"),
    Setting("code_lines_per_day", ("off", "500", "1000", "2000", "5000", "20000"), "off",
            "How many lines of source code one user may get per day through code_read, code_grep and the function "
            "bodies of search (bin/code_guard.py). Over it those are refused until 00:00 UTC; the graph, the routes "
            "and the docs still answer. off: no limit. A local server (one user, own checkout) is never limited.",
            "KI_CODE_LINES_PER_DAY"),
    Setting("code_files_alert_per_hour", ("off", "50", "100", "200", "500", "1000"), "200",
            "Tell the admins when one user opens more different code files than this in one hour: a line in the "
            "server log and in <data>/logs/code-alerts.log, shown on the Settings page. off: no alert.",
            "KI_CODE_FILES_ALERT"),
    Setting("retention_days", ("0", "7", "30", "90", "180", "365"), "90",
            "How many days the server keeps the records that name a person: the tool calls with their user and "
            "argument, the audit events, the code reading alerts and the used OAuth refresh tokens "
            "(bin/privacy.py). Older ones are deleted at the start and once an hour. 0: keep them forever. "
            "At least 1 otherwise.",
            "KI_RETENTION_DAYS", minimum=1, answers=False),
    Setting("retention_args_days", ("0", "1", "7", "14", "30"), "0",
            "After how many days the argument of a tool call (the question asked) is blanked. The call itself "
            "stays, so the counts per tool, user and day stay. 0: arguments are kept as long as the call.",
            "KI_RETENTION_ARGS_DAYS", minimum=1, answers=False),
    # 2026-12-22: a bench agent made no KI search call next to other tools over a folder of contracts; the
    # server called itself a code base and offered graph tools there (bin/surface.py).
    Setting("tools_by_content", ("on", "off"), "on",
            "What the server tells an agent: on (the default): the instructions and the tool list follow what the "
            "caller's projects hold. A documents-only view is described as a search over its documents and lists "
            "no code tools; a code view keeps the code text. off: every tool and the code text, as before.",
            "KI_TOOLS_BY_CONTENT", answers=False),   # it changes which tools are offered, not an answer's text
    # 2026-12-22: docs_get gave every document whole; on long contracts an agent read them page by page.
    Setting("docs_whole_chars", ("0", "4000", "8000", "16000", "50000"), "8000",
            "docs_get without a range gives a document of up to this many characters whole; a longer one as its "
            "headings (with line numbers) and first lines, and the agent then reads a part by line or section. "
            "0: always the whole document, in pages.",
            "KI_DOCS_WHOLE_CHARS", minimum=1000),
    Setting("docs_read_lines", ("20", "40", "80", "200"), "40",
            "How many lines docs_get reads from `line` when the call does not say `lines`.",
            "KI_DOCS_READ_LINES", minimum=1),
    Setting("docs_part_chars", ("0", "2000", "4000", "8000", "16000"), "4000",
            "A section, or lines read from `line` without `lines`, stop at this many characters (at a line end, one "
            "line at least) and say where the rest goes on. 0: no budget. Lines asked for with `lines` are read as "
            "asked.",
            "KI_DOCS_PART_CHARS", minimum=500),
    Setting("docs_hit_section", ("on", "off"), "on",
            "on: each docs hit of search names the line it matched and the section around it (heading path and "
            "line range), to read with docs_get. off: the hit names its file and lines only.",
            "KI_DOCS_HIT_SECTION"),
)}


class Locked(PermissionError):
    """The env variable of the setting is set: the file value does not count."""


_cache: dict = {}
_lock = threading.Lock()
PG_TTL = 2.0   # seconds a reader trusts the values it read from Postgres before it asks again


def _pg_values() -> dict:
    """The rows of `settings`, cached for PG_TTL and then while the save counter stays the same."""
    import pg_state
    with _lock:
        cache = _cache.get("pg")
        now = time.monotonic()
        if cache and now - cache[0] < PG_TTL:
            return dict(cache[1])
        try:
            with pg_state.session() as db:
                rev = pg_state.rev(db, "settings")
                values = cache[1] if cache and cache[2] == rev else \
                    {k: v for k, v in db.execute("SELECT key, value FROM settings")}
        except OSError:
            if cache:      # the database is down: the last values read stay
                return dict(cache[1])
            # nothing read yet: every setting that has a closed choice takes it
            return {s.key: s.invalid for s in REGISTRY.values() if s.invalid is not None}
        _cache["pg"] = (now, values, rev)
        return dict(values)


@contextlib.contextmanager
def _file_lock(path: str):
    """An exclusive flock on `<path>.lock`: a read, change and write of the file is one step also against
    another process (the command line, a second server), not only against the threads of this one."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(f"{path}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def state_file() -> str:
    return os.path.join(str(paths.config_home()), "settings.json")


def _file_values() -> dict:
    if ki_env.pg_configured():
        return _pg_values()
    path = state_file()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    with _lock:
        if _cache.get("path") != path or _cache.get("mtime") != mtime:
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = {}
            _cache.update(path=path, mtime=mtime, values=data if isinstance(data, dict) else {})
        return dict(_cache["values"])


def _number(s: Setting, value: str) -> str | None:
    """A number setting: the value as a plain whole number when it is 0 or at least `minimum`, else None."""
    try:
        n = int(value)
    except ValueError:
        return None
    return str(n) if n == 0 or n >= (s.minimum or 0) else None


def _checked(s: Setting, raw) -> str:
    value = str(raw).strip().lower()
    if s.minimum is not None:
        n = _number(s, value)
        if n is not None:
            return n
    elif value in s.choices:
        return value
    return s.invalid if s.invalid is not None else s.default


def source(key: str) -> tuple[str, str | None]:
    """Where the value comes from: ("env", "KI_…"), ("file", None) or ("default", None)."""
    s = REGISTRY[key]
    if os.environ.get(s.env, "").strip():
        return "env", s.env
    if key in _file_values():
        return "file", None
    return "default", None


def get(key: str) -> str:
    s = REGISTRY[key]
    env = os.environ.get(s.env, "").strip()
    if env:
        return _checked(s, env)
    values = _file_values()
    if key in values:
        return _checked(s, values[key])
    return s.default


def set_value(key: str, value: str) -> None:
    """Write one setting to the file. Raises KeyError (unknown key), ValueError (not a choice) or
    Locked (the env variable is set)."""
    s = REGISTRY[key]
    if os.environ.get(s.env, "").strip():
        raise Locked(f"{key} is set by {s.env}")
    value = str(value).strip().lower()
    if s.minimum is not None:
        if _number(s, value) is None:
            raise ValueError(f"{key}: a whole number, 0 or at least {s.minimum}")
        value = _number(s, value)
    elif value not in s.choices:
        raise ValueError(f"{key}: one of {', '.join(s.choices)}")
    if ki_env.pg_configured():
        import pg_state
        with _lock, pg_state.session() as db, db.transaction():
            pg_state.lock(db, "settings")
            db.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) "
                       "DO UPDATE SET value = EXCLUDED.value", (key, value))
            pg_state.bump(db, "settings")
            _cache.clear()
        return
    path = state_file()
    with _lock, _file_lock(path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data[key] = value
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
        _cache.clear()


def generation() -> str:
    """A value that changes on every settings save and with the effective value of every setting (an env
    variable too). A cursor of ki_core keys its owner on it: a cursor made under one policy (contracts
    all) must not be read on under another (own)."""
    if ki_env.pg_configured():
        values = ",".join(f"{k}={get(k)}" for k in sorted(REGISTRY) if REGISTRY[k].answers)
        cache = _cache.get("pg")
        return values + (f"@pg{cache[2]}" if cache else "@pg-down")
    try:
        mtime = os.stat(state_file()).st_mtime_ns
    except OSError:
        mtime = 0
    return ",".join(f"{k}={get(k)}" for k in sorted(REGISTRY) if REGISTRY[k].answers) + f"@{mtime}"


def rows() -> list[dict]:
    """Every setting with its value and where the value comes from (for the Settings page)."""
    out = []
    for key, s in REGISTRY.items():
        where, env = source(key)
        out.append({"key": key, "value": get(key), "default": s.default, "choices": list(s.choices),
                    "description": s.description, "env": s.env, "locked": where == "env",
                    "source": where, "restart": s.restart, "minimum": s.minimum})
    return out


if __name__ == "__main__":
    cmd = sys.argv[1:] or ["list"]
    if cmd == ["list"]:
        for r in rows():
            lock = f"  (set by {r['env']})" if r["locked"] else ""
            print(f"{r['key']:<12} {r['value']:<6} default {r['default']}{lock}")
    elif len(cmd) == 2 and cmd[0] == "get":
        print(get(cmd[1]))
    elif len(cmd) == 3 and cmd[0] == "set":
        try:
            set_value(cmd[1], cmd[2])
        except (KeyError, ValueError, Locked) as e:
            raise SystemExit(str(e)) from None
    else:
        raise SystemExit("usage: settings.py list | get <key> | set <key> <value>")
