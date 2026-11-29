"""Shared bootstrap of the Postgres parity tests: a schema per test class, and a switch between the
file backend and the Postgres one inside a test.

The tests need a database: KI_DATABASE_URL (see .env.pg) and psycopg. Without them `READY` is False
and the classes are skipped. Each class works in a schema of its own (`ki_test_<class>_<pid>`) and
drops it at the end, so two runs never see each other's rows.
"""
from __future__ import annotations

import contextlib
import os
import unittest
from unittest import mock

from _kitest import BIN  # noqa: F401  (puts bin/ on sys.path)

try:
    import pg
    READY = bool(os.environ.get("KI_DATABASE_URL")) and pg.available()
except ImportError:
    READY = False

ROOT = os.path.dirname(BIN)
# The built KI of this checkout (graphify-out/, cache/, routes.*.json). KI_TEST_REAL_KI names another one.
REAL_KI = os.path.abspath(os.environ.get("KI_TEST_REAL_KI") or ROOT)
# Reference files that this checkout does not build itself (git-ignored): see tests/real/README.md.
REAL_DATA = os.path.join(ROOT, "tests", "real")
REAL_GRAPH = os.path.join(REAL_KI, "graphify-out", "graph.json")


@unittest.skipUnless(READY, "no KI_DATABASE_URL or no psycopg")
class PgCase(unittest.TestCase):
    """A schema of its own; `self.db` is connected to it, and so is every connection the code under
    test opens (KI_PG_SCHEMA is set for the class, the graph worker inherits it)."""

    @classmethod
    def setUpClass(cls):
        import pg_backend
        cls.schema = f"ki_test_{cls.__name__.lower()}_{os.getpid()}"
        cls._env = mock.patch.dict(os.environ, {"KI_PG_SCHEMA": cls.schema})
        cls._env.start()
        pg_backend.reset()
        cls.db = pg.connect(schema=cls.schema)
        pg.migrate(cls.db)

    @classmethod
    def tearDownClass(cls):
        import pg_backend
        pg_backend.reset()
        cls.db.rollback()
        cls.db.execute(f'DROP SCHEMA IF EXISTS "{cls.schema}" CASCADE')
        cls.db.commit()
        cls.db.close()
        cls._env.stop()

    @staticmethod
    @contextlib.contextmanager
    def file_mode():
        """The file backend for the block: no KI_DATABASE_URL."""
        with mock.patch.dict(os.environ):
            os.environ.pop("KI_DATABASE_URL", None)
            os.environ.pop("KB_DATABASE_URL", None)      # the old name: a child process would copy it back
            yield
