#!/usr/bin/env python3
"""Run every test in both modes and fail when a test ran in no mode.

One mode cannot run everything: the tests of the file backend need KI_DATABASE_URL unset, the tests of
the Postgres backend need it set. `python3 -m unittest discover` in one mode therefore reports many
skipped tests, and a test that is skipped in both modes hides in that number. This runner makes the two
runs and joins them by test id:

  file      every tests/test_*.py without KI_DATABASE_URL
  postgres  tests/test_pg*.py and tests/test_core_is_index.py with the variables of .env.pg

On a machine whose time zone is not UTC, the test modules that work with git, dates or time zones run once
more with TZ=UTC (`zone_modules`; about a minute): CI and most servers run in UTC, and git and
Python write a UTC time in another form (`Z`, `+00:00`).

A test counts as run when one mode ran it. The exit code is 1 when a test failed or when a test was
skipped in every mode it appeared in; the skipped ones are listed with their reason.

What the runner prepares, so that nothing skips for a missing tool:
  * `qmd`: when it is not on PATH, the newest ~/.nvm/versions/node/*/bin/qmd (by file time) is put there.
  * ripgrep: when `rg` is not on PATH and KI_TEST_RG is not set, the copy that Codex brings is used.
  * the sandbox: `npm ci` in sandbox/ when sandbox/node_modules is missing.
  * the embedding endpoint: when KI_EMBED_URL is not set, bin/embed_server.mjs is started for the run
    and stopped after it (--no-embed leaves it out; the tests that need it then count as skipped).
  * the database: the schemas `ki_test_*_<pid>` of test processes that have ended are dropped.

  .venv/bin/python tests/run_all.py            # both modes
  .venv/bin/python tests/run_all.py --no-embed
  .venv/bin/python tests/run_all.py --fresh-checkout   # CI: the tests that need a built KI or tests/real may
                                                       # run in no mode; they are listed, the run passes
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
EMBED_PORT = int(os.environ.get("KI_EMBED_PORT") or 11435)


class _Statuses(unittest.TextTestResult):
    """Notes one status per test id."""

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.seen: dict[str, list[str]] = {}

    def addSuccess(self, test):
        super().addSuccess(test)
        self.seen.setdefault(test.id(), ["ok", ""])

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.seen[test.id()] = ["skipped", reason]

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.seen[test.id()] = ["failed", ""]

    def addError(self, test, err):
        super().addError(test, err)
        self.seen[test.id()] = ["failed", ""]

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self.seen[test.id()] = ["ok", ""]

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self.seen[test.id()] = ["failed", ""]

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self.seen[test.id()] = ["failed", ""]


def _one(pattern: str, out: str) -> int:
    """The child: one discover run in the environment it was given; the statuses go to the file `out`."""
    suite = unittest.TestSuite(unittest.defaultTestLoader.discover(HERE, pattern=p) for p in pattern.split(","))
    result = unittest.TextTestRunner(resultclass=_Statuses, verbosity=1).run(suite)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result.seen, f)
    return 0 if result.wasSuccessful() else 1


def _env_file(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:]
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key.startswith("KB_"):                # a .env.pg of an install made before the rename
                    key = "KI_" + key[3:]
                values[key] = value.strip().strip("'\"")
    except OSError:
        pass
    return values


def _with_qmd(env: dict[str, str]) -> None:
    if shutil.which("qmd", path=env.get("PATH")):
        return
    found = sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/qmd")), key=os.path.getmtime)
    if found:
        env["PATH"] = os.path.dirname(found[-1]) + os.pathsep + env.get("PATH", "")
        print(f"run_all: qmd from {found[-1]}", flush=True)
    else:
        print("run_all: no qmd found; the tests that need it count as skipped", flush=True)


def _with_rg(env: dict[str, str]) -> None:
    """ripgrep for the code_grep parity tests: on PATH, in KI_TEST_RG, or the copy that Codex brings."""
    if shutil.which("rg", path=env.get("PATH")) or env.get("KI_TEST_RG"):
        return
    found = sorted(glob.glob(os.path.expanduser("~/.codex/packages/*/releases/*/codex-path/rg")), key=os.path.getmtime)
    if found:
        env["KI_TEST_RG"] = found[-1]
        print(f"run_all: ripgrep from {found[-1]}", flush=True)
    else:
        print("run_all: no ripgrep found; the tests that need it count as skipped", flush=True)


def _with_sandbox(env: dict[str, str]) -> None:
    folder = os.path.join(ROOT, "sandbox")
    if os.path.isdir(os.path.join(folder, "node_modules", "quickjs-emscripten")):
        return
    print("run_all: npm ci in sandbox/", flush=True)
    subprocess.run(["npm", "ci", "--no-audit", "--no-fund"], cwd=folder, env=env, check=False)


def _health(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _with_embed(env: dict[str, str]) -> subprocess.Popen | None:
    """Start the embedding endpoint when none is configured. -> the process to stop, or None."""
    if env.get("KI_EMBED_URL"):
        return None
    base = f"http://127.0.0.1:{EMBED_PORT}"
    if not _health(base + "/health"):
        log = open(os.path.join(tempfile.gettempdir(), "ki-run-all-embed.log"), "w", encoding="utf-8")
        proc = subprocess.Popen(["node", os.path.join(ROOT, "bin", "embed_server.mjs")], env=env,
                                stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and proc.poll() is None and not _health(base + "/health"):
            time.sleep(1)
        if proc.poll() is not None or not _health(base + "/health"):
            proc.kill()
            print(f"run_all: the embedding endpoint did not start (see {log.name})", flush=True)
            return None
        print(f"run_all: embedding endpoint started on {base}", flush=True)
    else:
        proc = None
    env["KI_EMBED_URL"] = base + "/v1"
    return proc


#: The schema of a test class: `ki_test_<class>_<pid>` (tests/_pgtest.py). Without a pid at the end it is left alone.
_TEST_SCHEMA = re.compile(r"ki_test_(?:[a-z0-9_]+_)?(\d+)")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True           # another user's process, or no answer: not known to be dead
    return True


def dead_schemas(names: list[str]) -> list[str]:
    """The test schemas whose process has ended: no process of this machine has the pid in the name. A pid that
    was given to a new process keeps its schema until a later run."""
    return [n for n in names if (m := _TEST_SCHEMA.fullmatch(n)) and not _alive(int(m.group(1)))]


def drop_dead_schemas(url: str) -> list[str]:
    """Drop what killed test runs left in the database. Only for a database of this machine: the pids of another
    one say nothing here."""
    try:
        import psycopg
        from psycopg import sql
        host = psycopg.conninfo.conninfo_to_dict(url).get("host") or ""
        if host not in ("", "localhost", "127.0.0.1", "::1") and not host.startswith("/"):
            return []
        dropped = []
        with psycopg.connect(url, connect_timeout=5, autocommit=True) as db:
            db.execute("SET lock_timeout = '5s'")
            for name in dead_schemas([r[0] for r in db.execute("SELECT nspname FROM pg_namespace ORDER BY 1")]):
                try:
                    db.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))
                    dropped.append(name)
                except psycopg.errors.LockNotAvailable:
                    pass                                  # somebody reads it after all
        return dropped
    except Exception as e:  # noqa: BLE001 - a clean-up never stops the tests; the Postgres mode reports its own
        print(f"run_all: dead test schemas not dropped ({type(e).__name__})", flush=True)
        return []


#: What a test module that can depend on the time zone has in its text: a git command (a commit has a date), a
#: time function, a moment with its hour.
_ZONE = re.compile(r"""\[["']git["'],|\bTZ\b|tzset|timezone|localtime|gmtime|mktime|str[fp]time|isoformat"""
                   r"""|\bdatetime\b|20\d\d-\d\d-\d\d[T ]\d\d:""")
#: Left out of the second run: a minute or more each, and no answer of theirs shows a local time.
ZONE_SLOW = ("test_no_source_copy.py", "test_pg_state.py", "test_sync_sources.py")


def zone_modules() -> dict[str, list[str]]:
    """mode -> the test modules to run again with TZ=UTC. Found by their text, so a new module is not missed."""
    found: dict[str, list[str]] = {"file": [], "postgres": []}
    for path in sorted(glob.glob(os.path.join(HERE, "test_*.py"))):
        name = os.path.basename(path)
        with open(path, encoding="utf-8") as f:
            if name not in ZONE_SLOW and _ZONE.search(f.read()):
                found["postgres" if name.startswith("test_pg") else "file"].append(name)
    return found


def _zone_is_utc() -> bool:
    return not time.daylight and time.timezone == 0


def _run(name: str, pattern: str, env: dict[str, str]) -> dict[str, list[str]]:
    fd, out = tempfile.mkstemp(prefix=f"ki-run-all-{name}-", suffix=".json")
    os.close(fd)
    print(f"\n== {name}: {pattern}", flush=True)
    try:
        subprocess.run([sys.executable, os.path.abspath(__file__), "--one", pattern, out], env=env, cwd=ROOT,
                       check=False)
        with open(out, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        print(f"run_all: the {name} run gave no result", flush=True)
        return {"<run>": ["failed", ""]}
    finally:
        os.unlink(out)


#: The skip reasons of tests that need what only a working checkout has: its own built KI, or the reference
#: files of tests/real (not in git). A fresh checkout (CI) cannot run them.
NEEDS_A_BUILT_CHECKOUT = ("in this checkout", "tests/real", "no real index")


def fatal_never(never: list[tuple[str, str]], fresh: bool) -> list[tuple[str, str]]:
    """The tests that ran in no mode and fail the run. With `fresh`, the ones that need a built checkout pass."""
    if not fresh:
        return never
    return [(i, r) for i, r in never if not any(k in r for k in NEEDS_A_BUILT_CHECKOUT)]


def main(argv: list[str]) -> int:
    if argv[:1] == ["--one"]:
        return _one(argv[1], argv[2])
    env = dict(os.environ)
    _with_qmd(env)
    _with_rg(env)
    _with_sandbox(env)
    pg_env = {**env, **_env_file(os.path.join(ROOT, ".env.pg"))}
    if not pg_env.get("KI_DATABASE_URL"):
        print("run_all: no KI_DATABASE_URL in .env.pg or the environment: the Postgres mode cannot run")
        return 1
    if dropped := drop_dead_schemas(pg_env["KI_DATABASE_URL"]):
        print(f"run_all: dropped {len(dropped)} test schemas of ended runs", flush=True)
    embed = None if "--no-embed" in argv else _with_embed(pg_env)
    file_env = {k: v for k, v in env.items() if k not in ("KI_DATABASE_URL", "KB_DATABASE_URL")}
    try:
        runs = {"file": _run("file", "test_*.py", file_env), "postgres": _run("postgres", "test_pg*.py,test_core_is_index.py", pg_env)}
        if not _zone_is_utc():
            for mode, mode_env in (("file", file_env), ("postgres", pg_env)):
                started = time.monotonic()
                runs[f"{mode}, TZ=UTC"] = _run(f"{mode}-utc", ",".join(zone_modules()[mode]), {**mode_env, "TZ": "UTC"})
                print(f"run_all: {mode} with TZ=UTC took {time.monotonic() - started:.0f} s", flush=True)
    finally:
        if embed is not None:
            embed.terminate()
            try:
                embed.wait(timeout=20)
            except subprocess.TimeoutExpired:
                embed.kill()
    ids = sorted({i for seen in runs.values() for i in seen})
    failed = [(i, m) for i in ids for m, seen in runs.items() if seen.get(i, [""])[0] == "failed"]
    never = [(i, "; ".join(sorted({seen[i][1] for seen in runs.values() if i in seen})))
             for i in ids if all(seen[i][0] == "skipped" for seen in runs.values() if i in seen)]
    ran = sum(1 for i in ids if any(seen.get(i, [""])[0] == "ok" for seen in runs.values()))
    print(f"\nrun_all: {len(ids)} tests, {ran} ran, {len(failed)} failed, {len(never)} ran in no mode")
    for i, mode in failed:
        print(f"  FAILED ({mode}) {i}")
    for i, reason in never:
        print(f"  NEVER RAN {i}: {reason}")
    fatal = fatal_never(never, "--fresh-checkout" in argv)
    if len(fatal) < len(never):
        print(f"  ({len(never) - len(fatal)} of them need a built checkout: allowed by --fresh-checkout)")
    return 1 if failed or fatal else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
