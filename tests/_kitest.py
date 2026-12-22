"""Shared test bootstrap: import a `bin/` script as a module.

The scripts in `bin/` are executables, not an installed package: at runtime Python puts the script's
own directory on `sys.path[0]`, which is why `import graph` works there. Tests run from elsewhere, so
they need the same directory on the path — done once here instead of re-deriving importlib
boilerplate in every test file.
"""
from __future__ import annotations

import atexit
import importlib.util
import json
import math
import os
import random
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.request
from types import ModuleType
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.abspath(os.path.join(HERE, "..", "bin"))

# The tests cover the add-ons too: switch them all on unless a test says otherwise.
os.environ.setdefault("KI_ADDONS", "code-mode,tool-multicall,fast-routes,metrics,audit")
os.environ.setdefault("KI_ROUTE_ENGINE", os.path.join(HERE, "..", "addons", "fast-routes", "rx_routes.py"))
# The paid add-ons (BSL, addons/) need a license or a personal-use declaration: the tests declare it the
# documented way, from the environment (bin/license.py). tests/test_license.py and test_seats.py remove it.
os.environ.setdefault("KI_LICENSE_PERSONAL", "Knowledge Index tests")


# --- the data home: never the checkout ------------------------------------------------------------------
# Without KI_HOME a checkout is its own data home (bin/paths.py), so a test wrote its usage records into the
# checkout's logs/, next to those of a server that runs from it. Every test process gets a temporary KI_HOME,
# also when the shell has one (it may be a live server's); a test that needs its own sets it. A child of a test
# process (it has KI_TEST_GUARD) keeps the home its parent gave it.
def _temp_home() -> None:
    if os.environ.get("KI_TEST_GUARD") == "1" and os.environ.get("KI_HOME"):
        return
    home, owner = tempfile.mkdtemp(prefix="ki-test-home-"), os.getpid()
    os.environ["KI_HOME"] = home
    atexit.register(lambda: os.getpid() == owner and shutil.rmtree(home, ignore_errors=True))


_temp_home()

if BIN not in sys.path:
    sys.path.insert(0, BIN)
# The modules of the paid add-ons in addons/<name>/ (link_scip, datadict, metrics, audit, rx_routes): the
# tests import them by name, as each plugin.py does.
ADDONS = os.path.abspath(os.path.join(HERE, "..", "addons"))
CONTRIB = os.path.abspath(os.path.join(HERE, "..", "contrib"))
for _name in ("scip", "datadict", "metrics", "audit", "fast-routes"):
    _dir = os.path.join(ADDONS, _name)
    if _dir not in sys.path:
        sys.path.append(_dir)


# --- the guard: a test never reaches a live database -------------------------------------------------
# On 2026-11-27 a file-backend test module ran in a shell with .env.pg loaded: its build fixtures ran bin/ki
# with KI_DATABASE_URL inherited and published fixture builds into the live schema `ki`. Two rules hold
# for every test process (tests/test_test_guard.py):
#   1. KI_DATABASE_URL is visible only to the test classes of the Postgres modules (`test_pg*`, `_pgtest`),
#      which work in a schema of their own. Every other class runs its class fixtures and its tests with the
#      variable removed, so the processes it starts do not get it either. Removing (not refusing) keeps
#      `python -m unittest discover` green in a shell with .env.pg loaded: the file tests run as file tests.
#   2. KI_TEST_GUARD=1 (inherited by child processes): bin/pg.py `connect` refuses the live schema `ki`.
os.environ["KI_TEST_GUARD"] = "1"
# A docs sync in a test never restarts the real embed unit of this machine (bin/embed_client.py
# release_after_build): the other tests of the run may be using it. tests/test_embed_release.py sets its own.
os.environ["KI_EMBED_RELEASE"] = "off"

PG_TEST_MODULES = ("test_pg", "_pgtest", "test_core_is_index")


def _uses_database(cls) -> bool:
    return str(getattr(cls, "__module__", "")).startswith(PG_TEST_MODULES)


class _WithoutDatabase:
    """Remove KI_DATABASE_URL, and its old name KB_DATABASE_URL (a child process would copy it back to
    KI_DATABASE_URL), for a block of a file-backend test class; put them back after the block."""

    NAMES = ("KI_DATABASE_URL", "KB_DATABASE_URL")

    def __init__(self, cls):
        self.active = cls is not None and not _uses_database(cls)
        self.saved: dict[str, str] = {}

    def __enter__(self):
        if self.active:
            for name in self.NAMES:
                if name in os.environ:
                    self.saved[name] = os.environ.pop(name)

    def __exit__(self, *exc):
        for name, value in self.saved.items():
            if name not in os.environ:
                os.environ[name] = value
        return False


def _install_guard() -> None:
    import unittest
    import unittest.suite

    if getattr(unittest.TestCase.run, "_ki_guard", False):
        return
    run = unittest.TestCase.run

    def guarded_run(self, result=None):
        with _WithoutDatabase(type(self)):
            return run(self, result)
    guarded_run._ki_guard = True
    unittest.TestCase.run = guarded_run

    # The class fixtures (setUpClass, tearDownClass) run from the suite, outside TestCase.run.
    suite = unittest.suite.TestSuite
    class_setup = suite._handleClassSetUp
    class_teardown = suite._tearDownPreviousClass

    def guarded_setup(self, test, result):
        with _WithoutDatabase(type(test)):
            return class_setup(self, test, result)

    def guarded_teardown(self, test, result):
        with _WithoutDatabase(getattr(result, "_previousTestClass", None)):
            return class_teardown(self, test, result)
    suite._handleClassSetUp = guarded_setup
    suite._tearDownPreviousClass = guarded_teardown


_install_guard()


def load_script(filename: str, module_name: str | None = None) -> ModuleType:
    """Load `bin/<filename>` (with or without a .py suffix) as an importable module."""
    path = os.path.join(BIN, filename)
    name = module_name or os.path.splitext(os.path.basename(filename))[0].replace("-", "_")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# --- small helpers that several test modules use ---------------------------------------------------------
def write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def exe(path: str, text: str) -> None:
    write(path, text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)


def read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def run(script: str, *args: str) -> str:
    p = subprocess.run([sys.executable, os.path.join(BIN, script), *args], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout


def save_graph(path: str, nodes: list[dict], links: list[dict] | None = None) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"directed": False, "multigraph": False, "graph": {}, "nodes": nodes,
                   "links": links or []}, fh)


def node(nid: str, label: str, repo: str, sf: str, line: int = 1, **kw) -> dict:
    return {"id": nid, "label": label, "repo": repo, "source_file": sf, "source_location": f"L{line}", **kw}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def serve(srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def stop(*servers):
    for s in servers:
        s.shutdown()
        s.server_close()


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def cache_rotation(key: str) -> None:
    """Put an orthogonal matrix for this KI_VECTOR_KEY into the cache of the current KI_HOME, in milliseconds:
    two reflections, I - 2vv^T each, instead of the half minute of vector_key.build_matrix (tested once, in
    tests/test_vector_key.py). The code under test then reads it as the matrix of an earlier build."""
    import vector_key
    dims = vector_key.DIMS
    rng = random.Random(key)

    def unit() -> list[float]:
        v = [rng.gauss(0.0, 1.0) for _ in range(dims)]
        n = math.sqrt(sum(x * x for x in v))
        return [x / n for x in v]
    u, v = unit(), unit()
    uv = sum(a * b for a, b in zip(u, v))
    # (I - 2uu^T)(I - 2vv^T) = I - 2uu^T - 2vv^T + 4(u.v)uv^T
    rows = [tuple((1.0 if i == j else 0.0) - 2 * a * u[j] - 2 * b * v[j] + 4 * uv * a * v[j] for j in range(dims))
            for i, (a, b) in enumerate(zip(u, v))]
    vector_key._write_cache(vector_key.fingerprint(key), rows)


class SearchEngine:
    """Mixin for a TestCase over documents or code on disk: every search of the test runs with this program.
    The server takes ripgrep when it is there and `grep` when it is not, so a machine tests only one of them."""

    engine = ""      # "rg" or "grep"

    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        rg = shutil.which("rg") or os.environ.get("KI_TEST_RG")
        if self.engine == "rg":
            if not rg or not os.access(rg, os.X_OK):
                self.skipTest("ripgrep is not on PATH (or set KI_TEST_RG to its binary)")
            os.symlink(rg, os.path.join(folder, "rg"))
        real = shutil.which
        path = folder + os.pathsep + os.environ.get("PATH", "")
        for p in (mock.patch.dict(os.environ, {"PATH": path}),
                  mock.patch.object(shutil, "which", lambda cmd, *a, **kw: None if cmd == "rg" and self.engine == "grep"
                                    else real(cmd, *a, **kw))):
            p.start()
            self.addCleanup(p.stop)
        super().setUp()
