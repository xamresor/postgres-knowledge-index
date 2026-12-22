"""The matrix of KI_VECTOR_KEY (bin/vector_key.py): orthogonal, made from the key alone, cached in a private
file. No database: the search over rotated vectors is tests/test_pg_vector_key.py.

Building the 768 x 768 matrix in pure Python takes half a minute, so this module is the only one that builds
it, once; the others put a cheap orthogonal matrix into the cache (tests/_kitest.py `cache_rotation`).
"""
from __future__ import annotations

import math
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from _kitest import cache_rotation

import vector_key

KEY_A, KEY_B = "test-key-alpha", "test-key-beta"
DIMS = vector_key.DIMS


def dot(x, y) -> float:
    return sum(a * b for a, b in zip(x, y))


def unit_vector(seed: int) -> list[float]:
    rng = random.Random(seed)
    v = [rng.gauss(0, 1) for _ in range(DIMS)]
    n = math.sqrt(dot(v, v))
    return [x / n for x in v]


class _Home(unittest.TestCase):
    """A data home of its own, and nothing left in the cache of the module."""

    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.mkdtemp()
        cls.env = mock.patch.dict(os.environ, {"KI_HOME": cls.home})
        cls.env.start()
        vector_key._CACHE.clear()

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        vector_key._CACHE.clear()
        shutil.rmtree(cls.home, ignore_errors=True)


class Matrix(_Home):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.q = vector_key.matrix(KEY_A)

    def test_orthogonal(self):
        q = self.q
        self.assertEqual((len(q), len(q[0])), (DIMS, DIMS))
        for i in range(0, DIMS, 53):                  # Q Q^T = I on a sample of row pairs
            for j in range(0, DIMS, 59):
                self.assertAlmostEqual(dot(q[i], q[j]), 1.0 if i == j else 0.0, delta=1e-9)

    def test_deterministic_and_keyed(self):
        small = vector_key.build_matrix(KEY_A, 12)
        self.assertEqual(small, vector_key.build_matrix(KEY_A, 12))
        self.assertNotEqual(small, vector_key.build_matrix(KEY_B, 12))

    def test_rotation_keeps_lengths_and_angles(self):
        a, b = unit_vector(1), unit_vector(2)
        ra, rb = vector_key.rotate(a, KEY_A), vector_key.rotate(b, KEY_A)
        self.assertAlmostEqual(dot(ra, ra), 1.0, places=9)
        self.assertAlmostEqual(dot(ra, rb), dot(a, b), places=9)
        self.assertNotEqual(ra, a)

    def test_cache_file_is_private(self):
        path = vector_key._cache_path(vector_key.fingerprint(KEY_A))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        vector_key._CACHE.clear()
        with mock.patch.object(vector_key, "build_matrix", side_effect=AssertionError("built again")):
            self.assertEqual(vector_key.matrix(KEY_A), self.q)      # read back from the file

    def test_no_key_is_a_no_op(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("KI_VECTOR_KEY", None)
            v = [0.5] * DIMS
            self.assertIs(vector_key.rotate(v), v)
            self.assertEqual(vector_key.fingerprint(), "")

    def test_fingerprint(self):
        self.assertEqual(len(vector_key.fingerprint(KEY_A)), 16)
        self.assertNotEqual(vector_key.fingerprint(KEY_A), vector_key.fingerprint(KEY_B))


class CheapMatrix(_Home):
    """The stand-in of the other modules is a rotation too: else their searches would prove nothing."""

    def test_it_is_orthogonal_keyed_and_read_from_the_cache(self):
        for key in (KEY_A, KEY_B):
            cache_rotation(key)
        vector_key._CACHE.clear()
        with mock.patch.object(vector_key, "build_matrix", side_effect=AssertionError("built")):
            q, other = vector_key.matrix(KEY_A), vector_key.matrix(KEY_B)
        self.assertNotEqual(q, other)
        for i in range(0, DIMS, 53):
            for j in range(0, DIMS, 59):
                self.assertAlmostEqual(dot(q[i], q[j]), 1.0 if i == j else 0.0, delta=1e-9)
        a, b = unit_vector(1), unit_vector(2)
        ra = vector_key.rotate(a, KEY_A)
        self.assertAlmostEqual(dot(ra, vector_key.rotate(b, KEY_A)), dot(a, b), places=9)
        self.assertGreater(max(abs(x - y) for x, y in zip(ra, a)), 1e-3)      # it does move the vector


if __name__ == "__main__":
    unittest.main()
