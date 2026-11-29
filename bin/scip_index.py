#!/usr/bin/env python3
"""The file paths a SCIP index covers: what the coverage report (bin/lang_coverage.py) needs.

SCIP (https://github.com/sourcegraph/scip) is a protobuf file. This module reads only its wire format
and the path of each document. The edges from an index are the paid add-on `scip`
(addons/scip/link_scip.py, BSL 1.1), which reads the same wire format with these two functions.
"""
from __future__ import annotations


def _varint(buf: bytes, pos: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")


def fields(buf: bytes):
    """Yield (field number, wire type, value) of one message. Value: int (varint) or bytes."""
    pos, end = 0, len(buf)
    while pos < end:
        key, pos = _varint(buf, pos)
        num, wt = key >> 3, key & 7
        if wt == 0:
            val, pos = _varint(buf, pos)
        elif wt == 2:
            size, pos = _varint(buf, pos)
            if pos + size > end:
                raise ValueError("truncated field")
            val, pos = buf[pos:pos + size], pos + size
        elif wt == 1:
            val, pos = buf[pos:pos + 8], pos + 8
        elif wt == 5:
            val, pos = buf[pos:pos + 4], pos + 4
        else:
            raise ValueError(f"unsupported wire type {wt}")
        yield num, wt, val


def doc_paths(buf: bytes) -> list[str]:
    """Only the paths of the documents of a SCIP `Index` (field 2, its field 1), without the occurrences."""
    out = []
    for num, wt, val in fields(buf):
        if num == 2 and wt == 2:
            out += [v.decode("utf-8", "replace") for n2, w2, v in fields(val) if n2 == 1 and w2 == 2]
    return out
