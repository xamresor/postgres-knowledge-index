"""The OLE compound file (the container of .msg and .xls), read with the standard library: a small file system of
512- or 4096-byte sectors, chained through an allocation table. [MS-CFB]. Every chain is bounded by the
size of the file, so a damaged or hostile one ends."""
from __future__ import annotations

import struct

from . import ExtractError

MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_END = 0xFFFFFFFA       # this value and above: no next sector


class Ole:
    def __init__(self, data: bytes, name: str):
        self.data, self.name = data, name
        if data[:8] != MAGIC or len(data) < 512:
            raise ExtractError(f"{name}: not an OLE file")
        try:
            self._open()
        except (struct.error, IndexError, ValueError) as e:
            why = e if isinstance(e, ValueError) else "it is cut, or its tables are wrong"
            raise ExtractError(f"{name}: damaged OLE file ({why})") from e

    def _open(self) -> None:
        d = self.data
        self.size = 1 << min(struct.unpack_from("<H", d, 30)[0], 16)
        self.mini = 1 << min(struct.unpack_from("<H", d, 32)[0], 16)
        n_fat, first_dir = struct.unpack_from("<I", d, 44)[0], struct.unpack_from("<I", d, 48)[0]
        self.cutoff, first_mini = struct.unpack_from("<II", d, 56)
        difat, _n_difat = struct.unpack_from("<II", d, 68)
        if self.size < 512 or self.mini < 16:
            raise ValueError("bad sector size")
        self.most = len(d) // self.size + 1
        fat_at = [x for x in struct.unpack_from("<109I", d, 76) if x < _END]
        seen = set()
        while difat < _END and difat not in seen:
            seen.add(difat)
            words = self._words(difat)
            fat_at += [x for x in words[:-1] if x < _END]
            difat = words[-1]
        self.fat: list[int] = []
        for at in fat_at[:min(n_fat, self.most)]:
            self.fat += self._words(at)
        raw = self._chain(first_dir)
        self.entries = []
        for i in range(0, len(raw) - 127, 128):
            e = raw[i:i + 128]
            n = struct.unpack_from("<H", e, 64)[0]
            left, right, child = struct.unpack_from("<III", e, 68)
            start, size = struct.unpack_from("<IQ", e, 116)
            self.entries.append((e[:max(0, min(n, 64) - 2)].decode("utf-16-le", "replace"), e[66], left, right,
                                 child, start, size & 0xFFFFFFFF if self.size == 512 else size))
        self.minifat = []
        chain = self._chain(first_mini)
        self.minifat = list(struct.unpack(f"<{len(chain) // 4}I", chain[:len(chain) // 4 * 4]))
        root = self.entries[0]
        self.ministream = self._chain(root[5])[:root[6]]

    def _sector(self, n: int) -> bytes:
        at = (n + 1) * self.size
        return self.data[at:at + self.size]

    def _words(self, n: int) -> tuple[int, ...]:
        raw = self._sector(n)
        if len(raw) < self.size:
            raise ValueError("a sector is outside the file")
        return struct.unpack(f"<{self.size // 4}I", raw)

    def _chain(self, n: int) -> bytes:
        out, steps = [], 0
        while n < _END and n < len(self.fat) and steps < self.most:
            out.append(self._sector(n))
            n, steps = self.fat[n], steps + 1
        return b"".join(out)

    def stream(self, entry) -> bytes:
        start, size = entry[5], entry[6]
        if size >= self.cutoff:
            return self._chain(start)[:size]
        out, n, steps = [], start, 0
        while n < _END and n < len(self.minifat) and steps <= len(self.minifat):
            out.append(self.ministream[n * self.mini:(n + 1) * self.mini])
            n, steps = self.minifat[n], steps + 1
        return b"".join(out)[:size]

    def children(self, entry) -> dict[str, tuple]:
        """name -> entry of a folder's content (type 1 = folder, 2 = stream)."""
        out, todo, seen = {}, [entry[4]], set()
        while todo:
            i = todo.pop()
            if i >= len(self.entries) or i in seen:
                continue
            seen.add(i)
            e = self.entries[i]
            out[e[0]] = e
            todo += [e[2], e[3]]
        return out
