"""Excel workbooks (.xlsx, .xlsm) -> markdown, on the standard library only.

An .xlsx is a zip of XML parts. Read: the cell values as Excel stored them (a formula gives its last
result, not its text), shared strings, dates by the cell's number format, hidden sheets too (marked).
Not read: charts, comments, pictures, macros. How the text looks: _tables.py.
"""
from __future__ import annotations

import datetime
import re
from pathlib import Path
from xml.etree import ElementTree as ET

from . import EXTRACTED, ExtractError
from ._tables import Sheet, max_rows, render
from ._zipxml import ZIP_ERRORS, Package, attr, cut, tag

EXTENSIONS = (".xlsx", ".xlsm")
REQUIRES: tuple[str, ...] = ()
CONFIDENCE = EXTRACTED
PRIORITY = 30
TABLES = True          # the text depends on KI_TABLE_ROWS (bin/extract)

DATE_IDS = {14, 15, 16, 17, 18, 19, 20, 21, 22, 27, 30, 36, 45, 46, 47, 50, 57}
_NOT_FORMAT = re.compile(r'"[^"]*"|\\.|\[(?!h|m|s)[^\]]*\]|_.|\*.', re.I)
_ELAPSED = re.compile(r"\[(h+|m+|s+)\]", re.I)
_REF = re.compile(r"([A-Z]{1,3})(\d+)")


def _column(ref: str) -> int | None:
    m = _REF.match(ref)
    if not m:
        return None
    n = 0
    for ch in m.group(1):
        n = n * 26 + ord(ch) - 64
    return n - 1


def is_date_format(code: str) -> bool:
    """Is this number format a date or a time of day?"""
    code = _NOT_FORMAT.sub("", code)
    return bool(re.search(r"[ymdhs]", code.split(";")[0], re.I)) and not _ELAPSED.search(code) \
        and "general" not in code.lower()


def _date_styles(pkg: Package, part: str | None) -> set[int]:
    """Indexes of the cell styles whose number format is a date or a time."""
    if not part or part not in pkg.names:
        return set()
    root = pkg.tree(part)
    custom = {}
    for el in root.iter():
        if tag(el) == "numFmt":
            custom[el.get("numFmtId")] = is_date_format(el.get("formatCode") or "")
    xfs = next((el for el in root if tag(el) == "cellXfs"), None)
    out = set()
    for i, xf in enumerate(xfs if xfs is not None else ()):
        fmt = xf.get("numFmtId") or "0"
        if custom.get(fmt, fmt.isdigit() and int(fmt) in DATE_IDS):
            out.add(i)
    return out


def _date(value: str, epoch1904: bool) -> str:
    """Excel's day number as an ISO date; days before 1900-03-01 count from a leap day that never was."""
    try:
        days = float(value)
        if not 0 <= days < 2_958_466:
            return value
        if epoch1904:
            moment = datetime.datetime(1904, 1, 1) + datetime.timedelta(days=days)
        elif days < 1:
            moment = datetime.datetime(1900, 1, 1) + datetime.timedelta(days=days)
        else:
            moment = datetime.datetime(1899, 12, 30 if days >= 60 else 31) + datetime.timedelta(days=days)
    except (ValueError, OverflowError):
        return value
    moment = (moment + datetime.timedelta(microseconds=500_000)).replace(microsecond=0)
    if days < 1:
        return moment.strftime("%H:%M:%S")
    return moment.strftime("%Y-%m-%d") if not (moment.hour or moment.minute or moment.second) \
        else moment.strftime("%Y-%m-%d %H:%M:%S")


def _number(value: str) -> str:
    """0.1+0.2 is stored as 0.30000000000000004: 15 digits, as Excel shows it. A long id stays as it is."""
    if not re.search(r"[.eE]", value):
        return value
    try:
        text = format(float(value), ".15g")
    except ValueError:
        return value
    return value if "e" in text else text


def _text(el) -> str:
    """The text of a shared or inline string, without its phonetic reading (rPh)."""
    out = []
    for child in el:
        name = tag(child)
        if name == "t":
            out.append(child.text or "")
        elif name == "r":
            out += [t.text or "" for t in child if tag(t) == "t"]
    return "".join(out)


def _strings(pkg: Package, part: str | None) -> list[str]:
    out: list[str] = []
    if not part or part not in pkg.names:
        return out
    for _event, el in ET.iterparse(pkg.open(part)):
        if tag(el) == "si":
            out.append(_text(el))
            el.clear()
            if len(out) % 5000 == 0:
                pkg.tick()
    return out


def _value(c, strings: list[str], dates: set[int], epoch1904: bool) -> str:
    kind = c.get("t") or "n"
    if kind == "inlineStr":
        return next((_text(x) for x in c if tag(x) == "is"), "")
    v = next((x.text or "" for x in c if tag(x) == "v"), "")
    if kind == "s":
        return strings[int(v)] if v.isdigit() and int(v) < len(strings) else ""
    if kind == "b":
        return "TRUE" if v == "1" else "FALSE"
    if kind == "n" and v:
        style = c.get("s") or "0"
        return _date(v, epoch1904) if style.isdigit() and int(style) in dates else _number(v)
    return v


def _read_sheet(pkg: Package, part: str, sheet: Sheet, strings, dates, epoch1904) -> None:
    number, parents = 0, []
    for event, el in ET.iterparse(pkg.open(part), events=("start", "end")):
        if event == "start":
            parents.append(el)
            continue
        parents.pop()
        if tag(el) != "row":
            continue
        r = el.get("r") or ""
        number = int(r) if r.isdigit() else number + 1
        cells: list[str] = []
        for c in el:
            if tag(c) != "c":
                continue
            at = _column(c.get("r") or "")
            if at is not None and at < 16_384:
                cells += [""] * (at - len(cells))
            cells.append(_value(c, strings, dates, epoch1904))
        sheet.add(cells, number)
        if parents:
            parents[-1].clear()          # the rows read so far: a big sheet stays small in memory
        if number % 2000 == 0:
            pkg.tick()


def extract(path: Path, timeout: float | None = None) -> str:
    keep = max_rows()
    with Package(path, timeout) as pkg:
        try:
            book = next((t for k, t in pkg.rels("").values() if k == "officeDocument"), "xl/workbook.xml")
            root, rels = pkg.tree(book), pkg.rels(book)
            by_kind = {kind: target for kind, target in rels.values()}
            epoch1904 = any(tag(el) == "workbookPr" and el.get("date1904") in ("1", "true") for el in root)
            strings = _strings(pkg, by_kind.get("sharedStrings"))
            dates = _date_styles(pkg, by_kind.get("styles"))
            sheets = []
            for el in root.iter():
                if tag(el) != "sheet":
                    continue
                kind, part = rels.get(attr(el, "id") or "", ("", ""))
                if kind != "worksheet" or part not in pkg.names:
                    continue             # a chart sheet, a macro sheet
                hidden = " (hidden sheet)" if (el.get("state") or "visible") != "visible" else ""
                sheet = Sheet((el.get("name") or "Sheet") + hidden, keep)
                _read_sheet(pkg, part, sheet, strings, dates, epoch1904)
                sheets.append(sheet)
        except ET.ParseError as e:
            raise ExtractError(f"{path.name}: damaged XML ({e})") from e
        except ExtractError:
            raise
        except ZIP_ERRORS as e:
            raise ExtractError(f"{path.name}: cannot be read ({e})") from e
    text = render(path.name, sheets).strip()
    if not text:
        raise ExtractError(f"{path.name}: no cell with text")
    return cut(text)
