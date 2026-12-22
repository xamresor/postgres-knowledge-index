"""Excel workbooks of 1997-2003 (.xls; also Excel 5 and 95) -> markdown, on the standard library only.

An .xls is an OLE file (_ole.py) with one stream of records: type, length, data [MS-XLS]. Read: the values as
Excel stored them (a formula gives its last result), sheet names, dates by the cell's number format, hidden
sheets too (marked). Not read: charts, comments, text boxes, macros. How the text looks: _tables.py.

Not `xls2csv` (Debian package catdoc 0.95), which came first here: it takes every UTF-16 character whose low
byte is 00 or 01 (the Latvian letter U+0101, a box line, a CJK space) for a record boundary, loses the letter
and the cells after it, and can print its own memory instead.
"""
from __future__ import annotations

import codecs
import struct
import time
from pathlib import Path

from . import DEFAULT_MAX_MEM_MB, EXTRACTED, ExtractError, TransientError, _mb
from ._ole import MAGIC, Ole
from ._tables import Sheet, max_rows, render
from ._zipxml import cut
from .old_office import other_content
from .sheets import DATE_IDS, _date, _number, is_date_format

EXTENSIONS = (".xls",)
REQUIRES: tuple[str, ...] = ()
CONFIDENCE = EXTRACTED
PRIORITY = 40
TABLES = True          # the text depends on KI_TABLE_ROWS (bin/extract)

BOF, EOF, CONTINUE = 0x809, 0x0A, 0x3C
FILEPASS, CODEPAGE, DATE1904, BOUNDSHEET, SST, FORMAT, XF = 0x2F, 0x42, 0x22, 0x85, 0xFC, 0x41E, 0xE0
LABELSST, LABEL, RSTRING, NUMBER, RK, MULRK = 0xFD, 0x204, 0xD6, 0x203, 0x27E, 0xBD
FORMULA, STRING, BOOLERR = 0x06, 0x207, 0x205
ERRORS = {0x00: "#NULL!", 0x07: "#DIV/0!", 0x0F: "#VALUE!", 0x17: "#REF!", 0x1D: "#NAME?", 0x24: "#NUM!", 0x2A: "#N/A"}
CELL_COST = 100        # bytes of memory one cell takes, about


class Damaged(ValueError):
    """The records do not add up; extract() turns it into one plain sentence."""


class Text:
    """Strings out of a record and its CONTINUE records. Where the characters of a string go over the end of a
    record, the next one starts with a byte that says anew if they take one byte or two."""

    def __init__(self, parts: list[bytes], codepage: str | None):
        self.parts, self.codepage = parts, codepage          # codepage: Excel 5/95; None: Excel 97-2003
        self.part = self.at = 0

    def more(self) -> bool:
        """Moves to the next part at the end of one. -> False when nothing is left."""
        while self.part < len(self.parts) and self.at >= len(self.parts[self.part]):
            self.part, self.at = self.part + 1, 0
        return self.part < len(self.parts)

    def take(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            if not self.more():
                raise Damaged("a text ends too early")
            piece = self.parts[self.part][self.at:self.at + n - len(out)]
            self.at += len(piece)
            out += piece
        return out

    def string(self, short: bool = False) -> str:
        left = self.take(1)[0] if short else struct.unpack("<H", self.take(2))[0]
        if self.codepage:
            return self.take(left).decode(self.codepage, "replace")
        flags = self.take(1)[0]
        runs = struct.unpack("<H", self.take(2))[0] if flags & 8 else 0       # bold and colours inside the cell
        extra = struct.unpack("<I", self.take(4))[0] if flags & 4 else 0      # the phonetic reading
        wide, out = flags & 1, b""
        while left:
            here = self.part
            if not self.more():
                raise Damaged("a text ends too early")
            if self.part != here:
                wide = self.take(1)[0] & 1
            rest = self.parts[self.part][self.at:]
            n = min(left, len(rest) // (1 + wide))
            if not n:
                raise Damaged("a character is cut in two")
            raw = rest[:n * (1 + wide)]
            out += raw if wide else raw.decode("latin-1").encode("utf-16-le")
            self.at += len(raw)
            left -= n
        self.take(runs * 4 + extra)
        return out.decode("utf-16-le", "replace")


def _num(value: float) -> str:
    return str(int(value)) if value.is_integer() and abs(value) < 1e21 else _number(repr(value))


def _rk(raw: int) -> float:
    """A number in 30 bits: an integer or the top of a double, the lowest bit = divided by 100."""
    value = float((raw - (1 << 32) if raw & 0x80000000 else raw) >> 2) if raw & 2 \
        else struct.unpack("<d", struct.pack("<Q", (raw & 0xFFFFFFFC) << 32))[0]
    return value / 100 if raw & 1 else value


class Book:
    def __init__(self, data: bytes, name: str, timeout: float | None):
        self.data, self.name = data, name
        self.deadline = None if timeout is None else time.monotonic() + timeout
        self.cells_left = _mb("KI_EXTRACT_MAX_MEM_MB", DEFAULT_MAX_MEM_MB) // CELL_COST
        self.codepage: str | None = None
        self.strings: list[str] = []
        self.sheets: list[tuple[str, int]] = []
        self.dates: list[bool] = []
        self.epoch1904 = False
        self._globals()

    def tick(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise TransientError(f"{self.name}: not read in time")

    def records(self, at: int):
        """(type, [data, data of each CONTINUE]) of one part of the stream, from its BOF to its EOF. A chart
        inside a sheet is a part of its own and is passed over."""
        depth, held, count = 0, None, 0
        while True:
            if at + 4 > len(self.data):
                raise Damaged("it ends too early")
            kind, size = struct.unpack_from("<HH", self.data, at)
            body = self.data[at + 4:at + 4 + size]
            if len(body) < size:
                raise Damaged("it ends too early")
            if not depth and kind != BOF:
                raise Damaged("a sheet does not start where it should")
            at += 4 + size
            count += 1
            if count % 5000 == 0:
                self.tick()
            if kind == CONTINUE:
                if held:
                    held[1].append(body)
                continue
            if held:
                yield held
            held = None
            if kind == BOF:
                depth += 1
                if depth == 1:
                    held = (kind, [body])
            elif kind == EOF:
                depth -= 1
                if not depth:
                    return
            elif depth == 1:
                held = (kind, [body])

    def _globals(self) -> None:
        formats, styles = {}, []
        for kind, parts in self.records(0):
            body = parts[0]
            if kind == BOF:
                version = struct.unpack_from("<H", body)[0]
                if version not in (0x0500, 0x0600):
                    raise ExtractError(f"{self.name}: not an Excel 5-2003 workbook")
                if version == 0x0500:
                    self.codepage = "cp1252"
            elif kind == FILEPASS:
                raise ExtractError(f"{self.name}: encrypted with a password")
            elif kind == CODEPAGE and self.codepage:
                page = struct.unpack("<H", body)[0]
                self.codepage = {10000: "mac_roman", 32768: "mac_roman", 367: "ascii"}.get(page, f"cp{page}")
                try:
                    codecs.lookup(self.codepage)
                except LookupError:
                    self.codepage = "cp1252"
            elif kind == DATE1904:
                self.epoch1904 = body[:1] == b"\1"
            elif kind == BOUNDSHEET:
                start, state, sort = struct.unpack_from("<IBB", body)
                if sort == 0:                                        # not a chart, not a macro sheet
                    name = Text([body[6:]], self.codepage).string(short=True)
                    self.sheets.append((name + (" (hidden sheet)" if state & 3 else ""), start))
            elif kind == SST:
                text = Text(parts, None)
                for _ in range(struct.unpack("<II", text.take(8))[1]):
                    if not text.more():
                        break            # a wrong count; a cell that needs a missing text says so
                    self.strings.append(text.string())
                    if len(self.strings) % 5000 == 0:
                        self.tick()
            elif kind == FORMAT:
                formats[struct.unpack_from("<H", body)[0]] = is_date_format(
                    Text([body[2:]], self.codepage).string(short=bool(self.codepage)))
            elif kind == XF:
                styles.append(struct.unpack_from("<H", body, 2)[0])
        self.dates = [formats.get(f, f in DATE_IDS) for f in styles]

    def value(self, style: int, number: float) -> str:
        text = _num(number)
        return _date(text, self.epoch1904) if style < len(self.dates) and self.dates[style] else text

    def _cells(self, start: int):
        """(row, column, text) of each cell with a value."""
        waits = None                     # the cell of a formula whose text comes in the next STRING record
        for kind, parts in self.records(start):
            body = parts[0]
            if kind == STRING and waits:
                yield *waits, Text(parts, self.codepage).string()
                waits = None
            if kind not in (LABELSST, LABEL, RSTRING, NUMBER, RK, MULRK, FORMULA, BOOLERR):
                continue
            row, column, style = struct.unpack_from("<HHH", body)
            if kind == LABELSST:
                n = struct.unpack_from("<I", body, 6)[0]
                if n >= len(self.strings):
                    raise Damaged("a cell points to a text that is not there")
                yield row, column, self.strings[n]
            elif kind in (LABEL, RSTRING):
                yield row, column, Text([body[6:], *parts[1:]], self.codepage).string()
            elif kind == NUMBER:
                yield row, column, self.value(style, struct.unpack_from("<d", body, 6)[0])
            elif kind == RK:
                yield row, column, self.value(style, _rk(struct.unpack_from("<I", body, 6)[0]))
            elif kind == MULRK:
                for i in range((len(body) - 6) // 6):
                    style, raw = struct.unpack_from("<HI", body, 4 + i * 6)
                    yield row, column + i, self.value(style, _rk(raw))
            elif kind == BOOLERR:
                yield row, column, self.flag(body[6], body[7])
            elif body[12:14] != b"\xff\xff":                         # a formula with a number
                yield row, column, self.value(style, struct.unpack_from("<d", body, 6)[0])
            elif body[6] == 0:
                waits = (row, column)
            elif body[6] in (1, 2):
                yield row, column, self.flag(body[8], body[6] == 2)

    @staticmethod
    def flag(value: int, is_error: int) -> str:
        return ERRORS.get(value, "#ERROR") if is_error else "TRUE" if value else "FALSE"

    def read(self, name: str, start: int, keep: int) -> Sheet:
        self.tick()
        rows: dict[int, dict[int, str]] = {}                         # some writers do not sort the cells
        for row, column, text in self._cells(start):
            self.cells_left -= 1
            if self.cells_left < 0:
                raise ExtractError(f"{self.name}: has more cells than KI_EXTRACT_MAX_MEM_MB allows")
            rows.setdefault(row, {})[column] = text
        sheet = Sheet(name, keep)
        for i, row in enumerate(sorted(rows)):
            cells = rows[row]
            sheet.add([cells.get(c, "") for c in range(max(cells) + 1)], row + 1)
            if i % 500 == 0:
                self.tick()
        return sheet


def _workbook(path: Path, timeout: float | None) -> str:
    ole = Ole(path.read_bytes(), path.name)
    streams = {name.lower(): entry for name, entry in ole.children(ole.entries[0]).items()} if ole.entries else {}
    if "encryptedpackage" in streams:
        raise ExtractError(f"{path.name}: encrypted with a password")
    entry = streams.get("workbook") or streams.get("book")
    if entry is None:
        raise ExtractError(f"{path.name}: no Excel workbook inside")
    keep = max_rows()
    try:
        book = Book(ole.stream(entry), path.name, timeout)
        sheets = [book.read(name, start, keep) for name, start in book.sheets]
    except (Damaged, struct.error, IndexError) as e:
        why = str(e) if isinstance(e, Damaged) else "a record is too short"
        raise ExtractError(f"{path.name}: damaged Excel file ({why})") from e
    return render(path.name, sheets)


def extract(path: Path, timeout: float | None = 120) -> str:
    with open(path, "rb") as fh:
        head = fh.read(512)
    text = other_content(path, head)
    if text is None:
        if not head.startswith(MAGIC):
            raise ExtractError(f"{path.name}: not an Excel 97-2003 file")
        text = _workbook(path, timeout)
    text = text.strip()
    if not text:
        raise ExtractError(f"{path.name}: no cell with text")
    return cut(text)
