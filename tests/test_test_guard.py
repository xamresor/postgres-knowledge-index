#!/usr/bin/env python3
"""The test guard of tests/_kitest.py: a test of the file backend never reaches a live database.

On 2026-11-27 a file-backend test module ran in a shell with .env.pg loaded. Its build fixtures ran
`bin/ki` with KI_DATABASE_URL inherited and published fixture builds into the live schema `ki`. The
guard has two parts:

  * KI_DATABASE_URL is visible only to the test classes of the Postgres modules (`test_pg*`, `_pgtest`):
    every other class runs its class fixtures and its tests without it, and so do the processes it starts.
  * KI_TEST_GUARD=1 is set for the test process and its children: `pg.connect` then refuses the live
    schema `ki` before it connects. The Postgres tests always work in a schema of their own.
"""
from __future__ import annotations

import glob
import os
import subprocess
import sys
import textwrap
import unittest

from _kitest import BIN, HERE

ROOT = os.path.dirname(HERE)

PROBE = textwrap.dedent('''
    import json, os, subprocess, sys, types, unittest
    sys.path.insert(0, {here!r})
    import _kitest  # noqa: F401  (installs the guard)
    seen = {{}}

    def child():
        return subprocess.run([sys.executable, "-c", "import os; print(os.environ.get('KI_DATABASE_URL', ''))"],
                              capture_output=True, text=True).stdout.strip()

    def make(module):
        mod = types.ModuleType(module)
        sys.modules[module] = mod

        class Probe(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                seen[module + ":class"] = os.environ.get("KI_DATABASE_URL", "")

            def test_env(self):
                seen[module + ":test"] = os.environ.get("KI_DATABASE_URL", "")
                seen[module + ":child"] = child()

            @classmethod
            def tearDownClass(cls):
                seen[module + ":teardown"] = os.environ.get("KI_DATABASE_URL", "")
        Probe.__module__ = module
        Probe.__qualname__ = "Probe"
        mod.Probe = Probe
        return Probe

    suite = unittest.TestSuite()
    for name in ("test_some_file_feature", "test_pg_some_feature", "test_other_file_feature"):
        suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(make(name)))
    result = unittest.TextTestRunner(stream=open(os.devnull, "w")).run(suite)
    seen["ok"] = result.wasSuccessful()
    seen["after"] = os.environ.get("KI_DATABASE_URL", "")
    print(json.dumps(seen))
''')

URL = "postgresql://nobody@127.0.0.1:1/nothing"


class Guard(unittest.TestCase):
    def probe(self) -> dict:
        import json
        env = {**os.environ, "KI_DATABASE_URL": URL}
        env.pop("KI_TEST_GUARD", None)
        p = subprocess.run([sys.executable, "-c", PROBE.format(here=HERE)], env=env, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout.strip().splitlines()[-1])

    def test_a_file_test_and_its_children_never_see_the_database(self):
        seen = self.probe()
        self.assertTrue(seen["ok"])
        for module in ("test_some_file_feature", "test_other_file_feature"):
            for where in ("class", "test", "child", "teardown"):
                self.assertEqual(seen[f"{module}:{where}"], "", f"{module} {where}")

    def test_a_postgres_test_keeps_the_database(self):
        seen = self.probe()
        for where in ("class", "test", "child", "teardown"):
            self.assertEqual(seen[f"test_pg_some_feature:{where}"], URL, where)
        self.assertEqual(seen["after"], URL)      # the process gets it back after each class

    def test_the_live_schema_is_refused_in_a_test_process(self):
        code = ("import sys; sys.path.insert(0, %r); import pg\n"
                "for schema in ('ki', 'ki_test_guard_probe'):\n"
                "    try:\n"
                "        pg.connect(%r, schema)\n"
                "    except Exception as e:\n"
                "        print(schema, type(e).__name__, str(e).splitlines()[0][:80])\n") % (BIN, URL)
        env = {**os.environ, "KI_TEST_GUARD": "1"}
        p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        lines = dict(line.split(" ", 1) for line in p.stdout.strip().splitlines())
        self.assertIn("live schema", lines.get("ki", ""), p.stdout + p.stderr)
        # another schema is not refused by the guard: it gets as far as the connection (or psycopg)
        self.assertNotIn("live schema", lines.get("ki_test_guard_probe", ""))

    def test_the_guard_is_on_in_this_process(self):
        self.assertEqual(os.environ.get("KI_TEST_GUARD"), "1")

    def test_every_test_module_loads_the_guard(self):
        """A module that imports neither _kitest nor _pgtest would run without the guard when run alone."""
        missing = []
        for path in sorted(glob.glob(os.path.join(HERE, "test_*.py"))):
            with open(path, encoding="utf-8") as f:
                text = f.read()
            if "import _kitest" not in text and "from _kitest import" not in text and "_pgtest" not in text:
                missing.append(os.path.basename(path))
        self.assertEqual(missing, [])


class DataHome(unittest.TestCase):
    """A checkout is its own data home unless KI_HOME says otherwise (bin/paths.py): without a home of their
    own, tests wrote into the logs/ of the checkout, where a server may keep its own records."""

    PROBE = f"import sys; sys.path.insert(0, {HERE!r}); import _kitest, paths; print(paths.data_home())"

    def home(self, **env) -> str:
        clean = {k: v for k, v in os.environ.items() if k not in ("KI_HOME", "KB_HOME", "KI_TEST_GUARD")}
        p = subprocess.run([sys.executable, "-c", self.PROBE], env={**clean, **env}, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.strip()

    def test_a_test_process_gets_a_temporary_home_and_removes_it(self):
        home = self.home()
        self.assertNotEqual(os.path.realpath(home), os.path.realpath(ROOT))
        self.assertTrue(os.path.basename(home).startswith("ki-test-home-"), home)
        self.assertFalse(os.path.exists(home))

    def test_the_home_of_the_shell_is_not_used(self):
        self.assertNotEqual(self.home(KI_HOME="/srv/a-live-server"), "/srv/a-live-server")

    def test_a_child_of_a_test_keeps_the_home_the_test_gave_it(self):
        self.assertEqual(self.home(KI_HOME="/srv/given", KI_TEST_GUARD="1"), "/srv/given")

    def test_the_audit_tests_write_nothing_into_the_checkout(self):
        def logs() -> dict[str, tuple]:
            found = {}
            for d, _dirs, files in os.walk(os.path.join(ROOT, "logs")):
                for name in files:
                    st = os.stat(os.path.join(d, name))
                    found[os.path.join(d, name)] = (st.st_mtime_ns, st.st_size)
            return found
        env = {k: v for k, v in os.environ.items() if k not in ("KI_HOME", "KB_HOME", "KI_TEST_GUARD")}
        before = logs()
        p = subprocess.run([sys.executable, "-m", "unittest", "test_admin.Admin.test_audit_records_sign_ins_and_actions",
                            "test_admin.Admin.test_audit_off_records_nothing_and_has_no_page"],
                           cwd=HERE, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        self.assertEqual(logs(), before)


class FreshCheckout(unittest.TestCase):
    """CI runs the suite in a fresh checkout: no built KI and no reference files in tests/real. With
    --fresh-checkout the tests that need them may run in no mode; every other skip still fails the run."""

    def setUp(self):
        sys.path.insert(0, HERE)
        import run_all
        self.run_all = run_all

    def test_only_the_tests_that_need_a_built_checkout_are_let_through(self):
        never = [("a", "no built KI in this checkout"), ("b", "no reference qmd index (tests/real)"),
                 ("c", "no real api graph (tests/real/README.md)"), ("d", "no ripgrep found")]
        self.assertEqual(self.run_all.fatal_never(never, fresh=False), never)
        self.assertEqual(self.run_all.fatal_never(never, fresh=True), [("d", "no ripgrep found")])

    def test_ci_has_the_programs_whose_tests_skip_without_them(self):
        """2026-12-22: the .doc parser was only ever tested with a stand-in for catdoc."""
        self.assertEqual(len(self.run_all.fatal_never([("t", "no catdoc found")], fresh=True)), 1)
        with open(os.path.join(HERE, "..", ".github", "workflows", "tests.yml"), encoding="utf-8") as f:
            self.assertRegex(f.read(), r"apt-get install .*\bcatdoc\b")


class DeadSchemas(unittest.TestCase):
    """run_all.py drops the schemas of test processes that have ended, and nothing else.
    (tests/test_pg_dead_schemas.py does it in the database.)"""

    def test_only_a_test_schema_with_the_pid_of_an_ended_process(self):
        sys.path.insert(0, HERE)
        import run_all
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()                    # reaped: no process has this pid
        dead, live = ended.pid, os.getpid()
        self.assertEqual(run_all.dead_schemas([
            f"ki_test_{dead}", f"ki_test_vk_plain_{dead}",                             # these two
            f"ki_test_{live}", f"ki_test_vk_plain_{live}", "ki_test_1", "ki_test_probe", "ki_test_",
            "ki", "kb", "public", f"ki_{dead}", f"ki_bench_{dead}", f"my_ki_test_{dead}", f"ki_test_a_{dead}_old",
        ]), [f"ki_test_{dead}", f"ki_test_vk_plain_{dead}"])


class SecondZone(unittest.TestCase):
    """2026-12-22: a release had a test that fails only in UTC. CI runs in UTC, a laptop does not."""

    def setUp(self):
        sys.path.insert(0, HERE)
        import run_all
        self.run_all = run_all

    def test_the_modules_with_git_dates_run_in_utc_too(self):
        found = self.run_all.zone_modules()
        for name in ("test_provenance_contract.py", "test_provenance.py", "test_extract.py"):
            self.assertIn(name, found["file"])
        self.assertIn("test_pg_privacy.py", found["postgres"])
        for name in self.run_all.ZONE_SLOW:
            self.assertTrue(os.path.exists(os.path.join(HERE, name)), name)
            self.assertNotIn(name, found["file"] + found["postgres"])


if __name__ == "__main__":
    unittest.main()
