"""Postgres mode of bin/surface.py: documents per file type come from the paths in `doc_documents`, never
from their text. The file backend is in tests/test_surface.py (FileBackendCounts)."""
from __future__ import annotations

import unittest
from unittest import mock

from _pgtest import PgCase

import ki_core
import surface


class DocTypes(PgCase):
    def setUp(self):
        db = self.db
        db.execute("INSERT INTO doc_collections (name) VALUES ('ki-contracts'), ('ki-other'), "
                   "('ki_contracts-contracts')")
        db.execute("INSERT INTO doc_content (hash, doc) VALUES ('h', '')")
        rows = [("ki-contracts", "a.md", True), ("ki-contracts", "sub/b-pdf.md", True),
                ("ki-contracts", "c-PDF.md", True), ("ki-contracts", "my-notes.md", True),
                ("ki-contracts", "gone-pdf.md", False), ("ki-other", "x.md", True),
                ("ki_contracts-contracts", "api.md", True)]
        for coll, path, active in rows:
            db.execute("INSERT INTO doc_documents (collection, path, title, hash, active) "
                       "VALUES (%s, %s, '', 'h', %s)", (coll, path, active))
        db.commit()
        self.addCleanup(self._clean)
        surface.forget()
        self.addCleanup(surface.forget)

    def _clean(self):
        self.db.rollback()
        self.db.execute("DELETE FROM doc_documents")
        self.db.execute("DELETE FROM doc_content")
        self.db.execute("DELETE FROM doc_collections")
        self.db.commit()

    def test_counts_by_file_type(self):
        with mock.patch.object(ki_core, "COLLECTION", "ki"):
            self.assertEqual(surface.doc_types(["contracts"]), {"contracts": {"md": 2, "pdf": 2}})
            self.assertEqual(surface.doc_types(["contracts", "other"]),
                             {"contracts": {"md": 2, "pdf": 2}, "other": {"md": 1}})


if __name__ == "__main__":
    unittest.main()
