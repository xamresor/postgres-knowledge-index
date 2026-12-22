"""How every spreadsheet format writes its text: the summary of each sheet, then its rows.

The summary (sheet, column names, number of rows) is what a question in plain words can hit, so it gets a
vector. The rows are for exact words: a price, an invoice number, a name. They stand between two marker
lines, and the doc index makes keyword terms of them but no vectors (pg_docs.embedding_chunks): a sheet of
5,000 rows would need hundreds of vectors that all look the same.

KI_TABLE_ROWS: rows per sheet that go into the text (default 5000). 0 = the summary only, no row leaves
the file.
"""
from __future__ import annotations

import os
import re

ROWS_START = "<!-- table rows: exact words only, no vectors -->"
ROWS_END = "<!-- end of table rows -->"
DEFAULT_ROWS = 5000
MAX_COLUMNS = 200
MAX_CELL = 500


def max_rows() -> int:
    try:
        return max(0, int(float(os.environ.get("KI_TABLE_ROWS", DEFAULT_ROWS))))
    except (ValueError, OverflowError):
        return DEFAULT_ROWS


def cell(value: str) -> str:
    """One cell on one line; `|` separates cells, and no cell can write a marker or a heading."""
    text = re.sub(r"\s+", " ", value).strip().replace("|", "/").replace("<!--", "< !--")
    return text if len(text) <= MAX_CELL else text[:MAX_CELL] + "…"


class Sheet:
    """Collects the rows of one sheet as they are read: the first row with text gives the column names."""

    def __init__(self, name: str, keep: int):
        self.name, self.keep = re.sub(r"\s+", " ", name).strip(), keep
        self.header: list[str] | None = None
        self.count = 0
        self.rows: list[str] = []

    def add(self, cells: list[str], number: int | None = None) -> None:
        cells = [cell(c) for c in cells]
        while cells and not cells[-1]:
            cells.pop()
        if not any(cells):
            return
        if self.header is None:
            self.header = cells
            return
        self.count += 1
        if len(self.rows) < self.keep:
            extra = len(cells) - MAX_COLUMNS
            text = " | ".join(cells[:MAX_COLUMNS]) + (f" | (and {extra} more cells)" if extra > 0 else "")
            self.rows.append(f"{number}: {text}" if number else text)


def render(title: str, sheets: list[Sheet]) -> str:
    """The markdown of a workbook: all summaries first, then the rows sheet by sheet. Empty sheets are out."""
    sheets = [s for s in sheets if s.header]
    if not sheets:
        return ""
    out = [f"# {title}", ""]
    for s in sheets:
        if s.name:
            out += [f"## {s.name}", ""]
        names = [c[:100] for c in s.header if c]
        more = f" (and {len(names) - MAX_COLUMNS} more)" if len(names) > MAX_COLUMNS else ""
        out += [f"Columns: {', '.join(names[:MAX_COLUMNS])}{more}", "", f"{s.count} rows", ""]
    for s in sheets:
        if not s.rows:
            continue
        out += [ROWS_START, f"## Rows: {s.name}" if s.name else "## Rows", ""]
        out += [" | ".join(s.header[:MAX_COLUMNS]), *s.rows]
        if s.count > len(s.rows):
            out.append(f"({s.count - len(s.rows)} more rows are not in the index: KI_TABLE_ROWS)")
        out += [ROWS_END, ""]
    return "\n".join(out)
