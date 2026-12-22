#!/usr/bin/env python3
"""Optional add-ons, named by what they do. The core works without any of them.

  code-mode       the `run_code` tool: agent programs in a sandbox (QuickJS in WebAssembly under Node)
  tool-multicall  the `batch` tool: several tool calls in one request
  code-grep       the `code_grep` tool: exact text search; Postgres mode keeps a copy of the code text
  docs-text       keeps the document text on the server (Postgres mode), for search snippets, `docs_get`
                  and phrase search; off, the index holds no document text and no word positions

The paid add-ons (BSL 1.1, code in addons/<name>/, free for personal and non-commercial use, a license for
a company's work; bin/plugins.py SHIPPED, bin/license.py):

  fast-routes     `graph_routes` on rustworkx (Rust core) instead of networkx, 2-3x faster
  metrics         `GET /metrics` in the Prometheus format, for Prometheus, Grafana or PMM
  audit           the Audit tab of the admin pages and its sign-in / admin-action log
  scip            `ki update` adds EXTRACTED `calls`, `references` and `implements` edges from SCIP indexes
  datadict        the meaning of each table from a hand-written file per project
  docs-cards      `docs_filter`: an index card per document (fields, a checklist, each with line and quote),
                  filled by the owner's model at build time; keeps quotes of the documents (Postgres)

Which are on: `<data>/addons.json` (written by `ki addon install|remove` and the Settings page of /admin),
or KI_ADDONS (comma-separated, overrides the file; `KI_ADDONS=none` switches all off). An add-on that is
off adds no tool, no page and no route, and `ki addon install` is the only thing that downloads its pieces.

The admin pages are part of the core since 2026-11-23: an old addons.json that still names `admin` works,
the name is ignored (enabled() keeps only known names). set_enabled keeps every name of the file, also the
name of a plugin whose folder is missing for a moment.

With KI_DATABASE_URL set, the list is the table `addons` instead of addons.json (bin/pg_state.py): a switch
is one transaction under a row lock, a reader asks for the save counter at most every PG_TTL seconds.

A list that cannot be read (a damaged addons.json, a database that is down) is not an empty list: the last one
this process read stays. With none read yet, a server with an access plugin installed refuses (enabled() raises):
without the list it does not know that the plugin guards it. Without an access plugin no add-on is on, and the
process says so once on stderr. KI_ADDONS still wins.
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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths  # noqa: E402

ADDONS = {
    "code-mode": "run_code: agent programs that call the tools, in a sandbox (needs Node 22+)",
    "tool-multicall": "batch: several tool calls in one request",
    "code-grep": "code_grep: exact text search over the indexed code (the server keeps a copy of the "
                 "code text in Postgres)",
    "docs-text": "keep the document text on the server, for search snippets and docs_get (off: the index "
                 "holds only paths, titles and term counts; Postgres mode)",
    "fast-routes": "graph_routes on rustworkx, 2-3x faster (needs graphify via uv or pipx)",
    "metrics": "GET /metrics for Prometheus, Grafana or PMM",
    "audit": "/admin/audit: sign-ins, admin actions and every tool call with user and argument",
    "scip": "ki update adds precise calls and references edges from SCIP indexes (needs a SCIP indexer or a ready index.scip)",
    "datadict": "data dictionary: the meaning of each table (term, grain, summable columns) from "
                "datadict/<project>.toml, in search, graph_explain and problems",
    "docs-cards": "docs_filter: an index card per document, filled once by your model from "
                  "cards/<project>.toml, filtered as a table (keeps quotes of the documents; Postgres)",
}
# How far each core add-on is proven, and the fact behind it (the criteria are in bin/tuning.py). A plugin, also a
# shipped one, says it in its own plugin.py (STATUS, WHY).
CORE_STATUS = {name: (level, why) for name, level, why in (
    ("code-mode", "stable", "Since before 0.16.0; the sandbox got a memory limit in 0.21.0. Its effect on an agent is "
                            "not measured."),
    ("tool-multicall", "stable", "Since before 0.16.0; its own effect is not measured."),
    ("code-grep", "stable", "An add-on since 0.16.0; the answers are lines of the code, nothing is ranked."),
    ("docs-text", "stable", "An add-on since 0.16.0; it changes where the text is kept. Not measured."),
)}
TOOLS = {"run_code": "code-mode", "batch": "tool-multicall", "code_grep": "code-grep"}  # tool -> the add-on that brings it
# A switch of these takes effect after a restart of the server: the warm graph worker gets fast-routes in
# its environment when it starts. The access plugin of ki-http is chosen once per process too (needs_restart).
RESTART = {"fast-routes"}
CORE = {"admin"}   # former add-ons that are part of the core now
# Names of add-ons that are gone: an old addons.json or addons table may still hold them. enabled() keeps
# only known names, so they are ignored; `ki addon off <name>` still clears the entry.
REMOVED = {"questions"}

# {"of": file path or TABLE, "names": frozenset, and "mtime" or "pg"}: replaced in one assignment, never changed in
# place. Without "mtime" and "pg" (after a switch) the list is read again, and `names` is only the last one known.
_cache: dict = {}
TABLE = "table addons"
_said: set[str] = set()   # reasons already written to stderr: one line each, not one per call
_cache_lock = threading.Lock()
_write_lock = threading.Lock()   # set_enabled: read, change and write the file as one step
PG_TTL = 2.0   # seconds a reader trusts the list it read from Postgres before it asks again


def _from_table() -> frozenset:
    """Every name in the table `addons`, cached like _from_file (by the save counter, not an mtime)."""
    global _cache
    import pg_state
    cache = _cache
    now = time.monotonic()
    if "pg" in cache and now - cache["pg"][0] < PG_TTL:
        return cache["names"]
    with _cache_lock:
        try:
            with pg_state.session() as db:
                rev = pg_state.rev(db, "addons")
                names = cache["names"] if "pg" in cache and cache["pg"][1] == rev else \
                    frozenset(r[0] for r in db.execute("SELECT name FROM addons"))
        except OSError as e:
            return _without_a_list(TABLE, cache, e)
        _cache = {"of": TABLE, "pg": (now, rev), "names": names}
    return names


def _without_a_list(of: str, cache: dict, why: OSError) -> frozenset:
    """The list of switches cannot be read now (see the head of this file): the last one, a refusal, or none."""
    import plugins
    last = cache["names"] if cache.get("of") == of else None
    if last is None and any(plugins.is_access(n) for n in plugins.installed()):
        raise why
    if str(why) not in _said:
        _said.add(str(why))
        kept = "no add-on is on" if last is None else "the list read before stays in use"
        sys.stderr.write(f"ki: add-ons: {why}; {kept}\n")
    return last or frozenset()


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


def known() -> dict[str, str]:
    """Every add-on name with its description: the core's own and the installed plugins."""
    import plugins
    out = dict(ADDONS)
    for name, path in plugins.installed().items():
        out.setdefault(name, f"plugin in {path}")
    return out


def status(name: str) -> tuple[str, str]:
    """(`stable` | `experimental`, why) of an add-on; ("", "") for a plugin that does not say it."""
    import plugins
    return CORE_STATUS.get(name) or plugins.status(plugins.source_folder(name))


def statuses() -> dict[str, tuple[str, str]]:
    """The status of every add-on of this repository, also of those that are not installed (docs/tuning.md)."""
    import plugins
    return {n: status(n) for n in dict.fromkeys([*ADDONS, *plugins.in_repository()])}


def state_file() -> str:
    return os.path.join(str(paths.data_home()), "addons.json")


class Unreadable(OSError):
    """addons.json exists and cannot be read: a change would replace it by a list without its names, and a server
    that took it for an empty list would run without its access plugin."""


def _read_file(path: str) -> set[str]:
    """The names in the file. Only a missing file means "no add-on is on"."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("it is no JSON list")
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as e:
        raise Unreadable(f"{path} cannot be read ({e}); it was left as it is. Repair it, or move it away to start "
                         "with every add-on off") from None
    return {str(n) for n in data}


def _from_file() -> frozenset:
    """Every name in addons.json, known or not. A plugin whose folder is missing for a moment (a deploy
    by copy) stays in the file: only `enabled()` drops the names that are not installed."""
    global _cache
    if ki_env.pg_configured():
        return _from_table()
    path = state_file()
    cache = _cache   # one read of the reference: another thread may replace it
    try:
        mtime = os.path.getmtime(path)
    except FileNotFoundError:
        return frozenset()
    except OSError:
        mtime = None     # _read_file says why
    if mtime is not None and cache.get("of") == path and cache.get("mtime") == mtime:
        return cache["names"]
    with _cache_lock:
        try:
            names = frozenset(_read_file(path))
        except Unreadable as e:
            return _without_a_list(path, cache, e)
        _cache = {"of": path, "mtime": mtime, "names": names}
    return names


def enabled() -> set[str]:
    """The add-ons that are switched on. OSError when the list cannot be read, none was read before and an access
    plugin is installed: the caller must not go on as if the plugin were off."""
    env = os.environ.get("KI_ADDONS")
    if env is not None:
        names = {n.strip() for n in env.split(",") if n.strip()}
        out = set() if names == {"none"} else names & set(known())
    else:
        out = set(_from_file()) & set(known())
    # The old switch of the metrics page, from before it was an add-on: it still means "metrics is on".
    if os.environ.get("KI_METRICS", "off").lower() == "on" and "metrics" in known():
        out.add("metrics")
    return out


def on(name: str) -> bool:
    """Switched on, and for a paid add-on (BSL = True) also licensed or declared personal use: a paid
    add-on without either is off for the core, and the process says why once (bin/plugins.py)."""
    if name not in enabled():
        return False
    import plugins
    if name in ADDONS and name not in plugins.SHIPPED:
        return True                 # an AGPL add-on of the core: never gated
    return plugins.licensed(name)


def tool_on(tool: str) -> bool:
    need = TOOLS.get(tool)
    return need is None or on(need)


def gate(name: str, switching_on: bool = True) -> str | None:
    """Why this add-on may not be switched on (or may not load), or None. Only the paid add-ons (BSL = True
    in plugin.py) are gated: they need a license that covers them, or a personal-use declaration
    (bin/license.py). The core add-ons are never gated."""
    import plugins
    if not plugins.is_bsl(name):
        return None
    import license
    return license.refusal(name, switching_on)


def needs_restart(name: str) -> bool:
    """True when a switch of this add-on takes effect only after a restart of the server: the ones in RESTART
    and an access plugin. Every other add-on follows at once: its tools (ki_core.tool_on), its pages, its
    routes and its hooks are asked for at each use (plugins.hooks)."""
    import plugins
    return name in RESTART or plugins.is_access(name)


def _sandbox_dirs() -> list[str]:
    """Where run_code's sandbox may be installed (ki_core.SANDBOX picks one of these)."""
    return [os.path.join(str(paths.data_home()), "sandbox"),
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sandbox")]


def missing(name: str) -> str | None:
    """What a switched-on add-on still lacks, when a cheap check can tell; None = nothing known.
    fast-routes is not checked: rustworkx lives in graphify's interpreter, and asking it costs a process.
    A plugin answers with its own `missing()`, when it may load (bin/plugins.py)."""
    import shutil
    if name == "code-mode":
        if os.environ.get("KI_SANDBOX_SOCKET"):
            return None
        if not shutil.which("node"):
            return "no Node on the PATH"
        if not any(os.path.isdir(os.path.join(d, "node_modules", "quickjs-emscripten")) for d in _sandbox_dirs()):
            return "the sandbox packages are not installed (ki addon install code-mode)"
        return None
    import plugins
    path = plugins.installed().get(name)
    if path and gate(name, switching_on=False) is None:
        try:
            fn = getattr(plugins.load(name, path), "missing", None)
            return fn() if fn else None
        except Exception:  # noqa: BLE001 — a check never breaks the page
            return None
    return None


def set_enabled(name: str, value: bool) -> set[str]:
    if name not in known() and value:
        raise SystemExit(f"unknown add-on: {name} (one of: {', '.join(known())})")
    global _cache
    if ki_env.pg_configured():
        import pg_state
        with _write_lock, pg_state.session() as db, db.transaction():
            pg_state.lock(db, "addons")
            if value:
                db.execute("INSERT INTO addons (name) VALUES (%s) ON CONFLICT DO NOTHING", (name,))
            else:
                db.execute("DELETE FROM addons WHERE name = %s", (name,))
            pg_state.bump(db, "addons")
            names = {r[0] for r in db.execute("SELECT name FROM addons")}
        with _cache_lock:
            _cache = {"of": TABLE, "names": frozenset(names)}
        return names
    with _write_lock, _file_lock(state_file()):
        path = state_file()
        names = _read_file(path)   # the file as it is: names of plugins missing right now stay
        names = (names | {name}) if value else (names - {name})
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(sorted(names), f)
        os.replace(tmp, path)   # a reader (another server process) sees the old list or the new one
        with _cache_lock:
            _cache = {"of": path, "names": frozenset(names)}
    return names


def main(argv: list[str]) -> None:
    cmd = argv or ["list"]
    if cmd[0] == "list":
        names = enabled()
        import license
        import plugins
        st = license.status()
        for n, what in known().items():
            tag = "  [experimental]" if status(n)[0] == "experimental" else ""
            if plugins.is_bsl(n):
                why = license.refusal(n, switching_on=False)
                if why:
                    tag += "  [needs a license]"
                elif st["state"] == "expired" and not st["personal"]:
                    tag += "  [license expired]"
            print(f"{n:<15} {'on ' if n in names else 'off'}  {what}{tag}")
        print(license.describe(st))
    elif cmd[0] in ("on", "off") and len(cmd) == 2 and cmd[1] in CORE:
        print(f"{cmd[1]}: part of the core now, always available; nothing to switch")
    elif cmd[0] in ("on", "off") and len(cmd) == 2:
        import plugins
        if cmd[0] == "on" and (why := gate(cmd[1])):
            raise SystemExit(f"refused: {why}")
        if cmd[0] == "on" and plugins.is_access(cmd[1]):
            others = sorted(n for n in enabled() if n != cmd[1] and plugins.is_access(n))
            if others:
                print(f"note: {', '.join(others)} answers the sign-in already. One server has one access plugin: "
                      f"the first by name. Switch the other one off (ki addon off {others[0]}), then restart.")
        set_enabled(cmd[1], cmd[0] == "on")
        lack = missing(cmd[1]) if cmd[0] == "on" else None
        if lack:   # `on` downloads nothing: say what `ki addon install` would fetch
            print(f"note: {cmd[1]}: {lack}")
        if plugins.is_access(cmd[1]):
            print(f"{cmd[1]} is an access plugin: restart ki-http for the change to take effect.")
    else:
        raise SystemExit("usage: addons.py list | on <name> | off <name>")


if __name__ == "__main__":  # bin/ki calls this: addons.py list | on <name> | off <name>
    try:
        main(sys.argv[1:])
    except Unreadable as e:
        raise SystemExit(f"error: {e}") from None
