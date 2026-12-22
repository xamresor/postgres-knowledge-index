"""Word and Excel files of 1997-2003 (.doc, .xls) -> text, via `catdoc` and its `xls2csv`.

One small package (about 1 MB) instead of LibreOffice (about 500 MB). It gives plain text: headings and
bold are lost, and the text of a .doc table comes cell by cell. Many files named .doc are something else
inside; the first bytes decide: RTF goes to catdoc too, a zip is a renamed .docx or .xlsx and is refused
with that hint, HTML is read as HTML.
"""
from __future__ import annotations

import csv
import io
import re
from pathlib import Path

from . import EXTRACTED, ExtractError, run_tool
from ._tables import Sheet, max_rows, render
from ._zipxml import cut

EXTENSIONS = (".doc", ".xls")
REQUIRES = ("catdoc", "xls2csv")
CONFIDENCE = EXTRACTED
PRIORITY = 40
TABLES = True          # the text depends on KI_TABLE_ROWS (bin/extract)

OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _workbook(path: Path, out: str) -> str:
    """xls2csv ends every sheet with a form feed; the sheet names are not in its output. A form feed inside
    quotes belongs to a cell (text pasted from Word), so a page ends only where the quotes are closed."""
    keep = max_rows()
    sheets, pages, is_open = [], [], False
    for part in out.split("\f"):
        if is_open:
            pages[-1] += "\f" + part
        else:
            pages.append(part)
        is_open ^= part.count('"') % 2 == 1
    for n, page in enumerate(pages, 1):
        sheet = Sheet(f"Sheet {n}" if len([p for p in pages if p.strip()]) > 1 else "", keep)
        try:
            for row in csv.reader(io.StringIO(page, newline="")):
                sheet.add(row)
        except csv.Error as e:
            raise ExtractError(f"{path.name}: unreadable table: {e}") from None
        sheets.append(sheet)
    return render(path.name, sheets)


def extract(path: Path, timeout: float = 120) -> str:
    with open(path, "rb") as fh:
        head = fh.read(512)
    if head.startswith(b"PK\x03\x04"):
        raise ExtractError(f"{path.name}: a new Office file with an old name; rename it to {path.suffix}x")
    if re.match(rb"(?:\xef\xbb\xbf)?\s*<(?:!doctype\s+html|html|\?xml|table|meta)", head, re.I):
        from .plain_text import _html, _read  # noqa: PLC0415
        text = _html(_read(path))
    elif path.suffix.lower() == ".xls":
        if not head.startswith(OLE):
            raise ExtractError(f"{path.name}: not an Excel 97-2003 file")
        out, _err = run_tool(["xls2csv", "-d", "utf-8", "-f", "%Y-%m-%d", str(path)], timeout=timeout)
        text = _workbook(path, out)
    else:
        out, _err = run_tool(["catdoc", "-w", "-d", "utf-8", str(path)], timeout=timeout)
        text = re.sub(r"\n{3,}", "\n\n", out.replace("\f", "\n\n"))
    text = text.strip()
    if not text:
        raise ExtractError(f"{path.name}: no text")
    return cut(text)
