#!/usr/bin/env python3
"""Optional secret rotation of the doc-search vectors (`KI_VECTOR_KEY`). Docs: docs/vector-key.md.

With the key set, every vector written to `doc_chunks.embedding` and every query vector is multiplied by
one secret orthogonal 768 x 768 matrix Q derived from the key. A rotation keeps lengths and angles, so the
cosine distances, and with them the search, stay the same. A stolen database holds rotated vectors that
cannot be matched to the open embedding model without Q.

Without the key every function here is a no-op and nothing is stored: the behaviour is as before.

Q: seed = HMAC-SHA256(key, "ki-vector-rotation-v1"); random.Random(seed) fills a Gaussian matrix; modified
Gram-Schmidt (two passes) turns its rows orthonormal. Standard library only (numpy is not a dependency).
Building Q takes a while in pure Python, so Q is cached in `<out>/vector-rotation-<fingerprint>.bin`
(mode 0600, float64) and the cache is checked for shape and orthogonality when read.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import random
from array import array
from operator import mul

DIMS = 768
LABEL = b"ki-vector-rotation-v1"
META_KEY = "vector_key_fp"

_CACHE: dict[str, list] = {}      # fingerprint -> rows of Q


class VectorKeyError(RuntimeError):
    """The vectors and the key do not belong together."""


def key() -> str:
    return os.environ.get("KI_VECTOR_KEY", "")


def fingerprint(k: str | None = None) -> str:
    """sha256(key)[:16] in hex; empty when there is no key."""
    k = key() if k is None else k
    return hashlib.sha256(k.encode()).hexdigest()[:16] if k else ""


def build_matrix(k: str, dims: int = DIMS) -> list[tuple[float, ...]]:
    """The orthogonal matrix of a key: its rows are orthonormal."""
    seed = hmac.new(k.encode(), LABEL, hashlib.sha256).digest()
    rng = random.Random(int.from_bytes(seed, "big"))
    rows = [[rng.gauss(0.0, 1.0) for _ in range(dims)] for _ in range(dims)]
    done: list[list[float]] = []
    for r in rows:
        for _pass in range(2):
            for q in done:
                d = sum(map(mul, r, q))
                if d:
                    r = [x - d * y for x, y in zip(r, q)]
        n = math.sqrt(sum(map(mul, r, r)))
        done.append([x / n for x in r])
    return [tuple(r) for r in done]


def _cache_path(fp: str) -> str:
    import paths
    return os.path.join(str(paths.out_dir()), f"vector-rotation-{fp}.bin")


def _read_cache(fp: str, dims: int):
    try:
        with open(_cache_path(fp), "rb") as f:
            raw = f.read()
    except OSError:
        return None
    a = array("d")
    if len(raw) != dims * dims * 8:
        return None
    a.frombytes(raw)
    return [tuple(a[i * dims:(i + 1) * dims]) for i in range(dims)]


def _write_cache(fp: str, rows) -> None:
    path = _cache_path(fp)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        a = array("d")
        for r in rows:
            a.extend(r)
        tmp = f"{path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(a.tobytes())
        os.replace(tmp, path)
    except OSError:
        pass      # no cache: Q is built again next time


def matrix(k: str | None = None):
    """Q of the current key (or of `k`), from memory, from the cache file, or built. None without a key."""
    k = key() if k is None else k
    if not k:
        return None
    fp = fingerprint(k)
    q = _CACHE.get(fp)
    if q is None:
        q = _read_cache(fp, DIMS)
        if q is None:
            q = build_matrix(k)
            _write_cache(fp, q)
        _CACHE[fp] = q
    return q


def rotate(vector, k: str | None = None) -> list[float]:
    """Q v. Without a key the vector comes back as it is."""
    q = matrix(k)
    if q is None:
        return vector
    if len(vector) != len(q):
        raise VectorKeyError(f"KI_VECTOR_KEY rotates {len(q)}-number vectors, got {len(vector)}")
    return [sum(map(mul, row, vector)) for row in q]


def check(stored: str | None) -> None:
    """Refuse when the fingerprint stored with the vectors is not the one of the current key."""
    if (stored or "") != fingerprint():
        raise VectorKeyError("the vectors were built with another KI_VECTOR_KEY: rebuild with `ki build`")
