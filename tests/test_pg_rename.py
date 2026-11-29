"""The schema of an install made before the rename kb -> ki is renamed when the new name is asked for."""
from __future__ import annotations

import os
import unittest

import _pgtest
from _pgtest import PgCase


class SchemaRenameTest(PgCase):
    def test_old_schema_becomes_the_new_one_with_its_data(self):
        import pg
        old, new = f"ki_test_old_{os.getpid()}", f"ki_test_new_{os.getpid()}"
        try:
            self.db.execute(f'CREATE SCHEMA "{old}"')
            self.db.execute(f'CREATE TABLE "{old}".t (x int)')
            self.db.execute(f'INSERT INTO "{old}".t VALUES (7)')
            self.db.commit()
            self.assertTrue(pg.rename_legacy_schema(self.db, new, old=old))
            self.assertEqual(self.db.execute(f'SELECT x FROM "{new}".t').fetchone()[0], 7)
            self.assertIsNone(self.db.execute("SELECT to_regnamespace(%s)", (old,)).fetchone()[0])
            self.assertFalse(pg.rename_legacy_schema(self.db, new, old=old))     # nothing left to rename
        finally:
            self.db.rollback()
            for name in (old, new):
                self.db.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
            self.db.commit()

    def test_an_existing_new_schema_is_left_alone(self):
        import pg
        old, new = f"ki_test_old2_{os.getpid()}", f"ki_test_new2_{os.getpid()}"
        try:
            self.db.execute(f'CREATE SCHEMA "{old}"')
            self.db.execute(f'CREATE SCHEMA "{new}"')
            self.db.commit()
            self.assertFalse(pg.rename_legacy_schema(self.db, new, old=old))
            self.assertIsNotNone(self.db.execute("SELECT to_regnamespace(%s)", (old,)).fetchone()[0])
        finally:
            self.db.rollback()
            for name in (old, new):
                self.db.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
            self.db.commit()

    def test_only_the_live_names_have_a_legacy_name(self):
        import pg
        self.assertEqual(pg.LEGACY_SCHEMAS["ki"], "kb")
        self.assertFalse(pg.rename_legacy_schema(self.db, "something_else"))


if __name__ == "__main__":
    unittest.main()
