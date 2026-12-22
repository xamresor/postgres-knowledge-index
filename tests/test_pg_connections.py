"""The connections to Postgres: the pools after a restart of the server, the time limit of a connect, and the one
answer to "is Postgres on". Needs a database (see _pgtest.py)."""
from __future__ import annotations

import os
import socket
import time
import unittest
from unittest import mock

from _pgtest import PgCase


class AfterARestart(PgCase):
    """A restart ends every session. pg_terminate_backend does the same to the ones it is given."""

    def end_sessions(self, pids: list[int]) -> None:
        for pid in pids:
            self.db.execute("SELECT pg_terminate_backend(%s)", (pid,))
        end = time.monotonic() + 10
        while self.db.execute("SELECT count(*) FROM pg_stat_activity WHERE pid = ANY(%s)", (pids,)).fetchone()[0]:
            self.assertLess(time.monotonic(), end, "the sessions did not end")
            self.db.rollback()
            time.sleep(0.02)
        self.db.rollback()
        time.sleep(0.1)

    def fill(self, block, count: int) -> list[int]:
        """`count` connections open at once, so all of them wait in the pool afterwards."""
        if not count:
            return []
        with block() as db:
            pid = db.execute("SELECT pg_backend_pid()").fetchone()[0]
            return [pid, *self.fill(block, count - 1)]

    def test_the_read_pool_gives_no_dead_connection(self):
        import pg_backend
        pg_backend.reset()
        pids = self.fill(pg_backend.conn, 4)
        self.assertEqual(len(set(pids)), 4)
        with pg_backend.conn() as db:            # a live one is used again
            self.assertIn(db.execute("SELECT pg_backend_pid()").fetchone()[0], pids)
        self.end_sessions(pids)
        for _ in range(4):
            with pg_backend.conn() as db:
                self.assertNotIn(db.execute("SELECT pg_backend_pid()").fetchone()[0], pids)

    def test_the_state_pool_gives_no_dead_connection(self):
        import pg
        import pg_state
        with mock.patch.object(pg, "SCHEMA", self.schema):
            pg_state.drop_connections()
            self.addCleanup(pg_state.drop_connections)
            url = os.environ["KI_DATABASE_URL"]
            made = [pg_state._connect((url, self.schema)) for _ in range(3)]
            pids = [db.execute("SELECT pg_backend_pid()").fetchone()[0] for db in made]
            pg_state._pool[(url, self.schema)] = list(made)
            with pg_state.session() as db:       # a live one is used again
                self.assertIn(db.execute("SELECT pg_backend_pid()").fetchone()[0], pids)
            self.end_sessions(pids)
            for _ in range(3):
                with pg_state.session() as db:
                    self.assertNotIn(db.execute("SELECT pg_backend_pid()").fetchone()[0], pids)


class Connect(PgCase):
    def test_a_silent_host_ends_in_an_error(self):
        import pg
        with socket.create_server(("127.0.0.1", 0)) as silent, mock.patch.object(pg, "CONNECT_TIMEOUT", 2), \
                mock.patch.dict(os.environ):
            os.environ.pop("PGCONNECT_TIMEOUT", None)
            start = time.monotonic()
            with self.assertRaises(pg.psycopg.OperationalError):
                pg.connect(f"postgresql://ki@127.0.0.1:{silent.getsockname()[1]}/ki", self.schema)
            self.assertLess(time.monotonic() - start, 10)

    def test_the_url_and_the_variable_of_libpq_win(self):
        import pg
        with mock.patch.dict(os.environ):
            os.environ.pop("PGCONNECT_TIMEOUT", None)
            self.assertEqual(pg._timeout("postgresql://ki@db/ki"), {"connect_timeout": pg.CONNECT_TIMEOUT})
            self.assertEqual(pg._timeout("postgresql://ki@db/ki?connect_timeout=30"), {})
            os.environ["PGCONNECT_TIMEOUT"] = "30"
            self.assertEqual(pg._timeout("postgresql://ki@db/ki"), {})


class OneAnswer(PgCase):
    def test_blanks_in_the_url_switch_nothing_apart(self):
        import pg
        import pg_backend
        import pg_state
        url = os.environ["KI_DATABASE_URL"]
        for value, on in ((" ", False), ("", False), (f" {url} ", True)):
            with self.subTest(value=value.replace(url, "<url>")), mock.patch.dict(os.environ, {"KI_DATABASE_URL": value}):
                self.assertEqual((pg.configured(), pg_backend.on(), pg_state.enabled()), (on, on, on))
                if on:
                    with pg_backend.conn() as db:
                        self.assertEqual(db.execute("SELECT 1").fetchone()[0], 1)
        pg_backend.reset()


if __name__ == "__main__":
    unittest.main()
