"""Text documents -> markdown, on the standard library only: no external tool, so it always runs.

    .txt                 as it is
    .rst .adoc .org      as they are, with their headings turned into markdown headings, so the docs
                         index cuts them by section like a .md file
    .html .htm           the visible text: headings, paragraphs, list items; no script or style
    .ipynb               the markdown cells; code cells are code, not documentation
    .csv .tsv            the column names and the number of rows; no row goes into the index

One parser for all of them, not one file per format: each is a few lines of text handling.
"""
from __future__ import annotations

import csv
import json
import re
from html.parser import HTMLParser
from pathlib import Path

from . import DEFAULT_MAX_OUTPUT_MB, EXTRACTED, ExtractError, _mb

EXTENSIONS = (".txt", ".rst", ".adoc", ".org", ".html", ".htm", ".ipynb", ".csv", ".tsv")
REQUIRES: tuple[str, ...] = ()
CONFIDENCE = EXTRACTED
PRIORITY = 30

MAX_COLUMNS = 200
RST_UNDERLINE = re.compile(r"^([=\-~^\"'`#*+:.])\1{2,}\s*$")
ADOC_HEADING = re.compile(r"^(={1,6})\s+(\S.*)$")
ORG_HEADING = re.compile(r"^(\*{1,6})\s+(\S.*)$")


def _read(path: Path) -> str:
    text = path.read_bytes().decode("utf-8", errors="replace")
    return text[1:] if text.startswith("\ufeff") else text


def _rst(text: str) -> str:
    """Section titles are a line underlined (and maybe overlined) by one punctuation character. The
    level is the order in which each style first appears, as docutils does."""
    lines, out, styles, i = text.splitlines(), [], [], 0
    while i < len(lines):
        line = lines[i]
        over = RST_UNDERLINE.match(line)
        if over and i + 2 < len(lines) and lines[i + 1].strip() and lines[i + 2].strip() == line.strip():
            style, title, i = (line.strip()[0], True), lines[i + 1].strip(), i + 3
        elif (line.strip() and not over and i + 1 < len(lines) and RST_UNDERLINE.match(lines[i + 1])
              and len(lines[i + 1].strip()) >= len(line.strip())):
            style, title, i = (lines[i + 1].strip()[0], False), line.strip(), i + 2
        else:
            out.append(line)
            i += 1
            continue
        if style not in styles:
            styles.append(style)
        out.append("#" * min(6, styles.index(style) + 1) + " " + title)
    return "\n".join(out)


def _marked(text: str, pattern: re.Pattern) -> str:
    """AsciiDoc `== Title` and org `** Title`: the marker length is the level."""
    return "\n".join(pattern.sub(lambda m: "#" * len(m.group(1)) + " " + m.group(2), line)
                     for line in text.splitlines())


class _Html(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg"}
    BLOCK = {"p", "div", "li", "tr", "br", "section", "article", "pre", "blockquote", "dt", "dd", "table"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag == "title":
            self.parts.append("\n\n# ")
        elif re.fullmatch(r"h[1-6]", tag):
            self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag == "title" or re.fullmatch(r"h[1-6]", tag) or tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(re.sub(r"\s+", " ", data))


def _html(text: str) -> str:
    parser = _Html()
    parser.feed(text)
    parser.close()
    lines = (line.strip() for line in "".join(parser.parts).splitlines())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))


def _notebook(path: Path, text: str) -> str:
    try:
        cells = json.loads(text).get("cells") or []
    except (ValueError, AttributeError) as e:
        raise ExtractError(f"{path.name}: not a notebook ({e})") from e
    out = []
    for cell in cells:
        if isinstance(cell, dict) and cell.get("cell_type") == "markdown":
            src = cell.get("source") or ""
            out.append("".join(src) if isinstance(src, list) else str(src))
    return "\n\n".join(out)


def _table(path: Path, text: str) -> str:
    """Column names and the row count. The rows are data, and data does not go into the index."""
    delimiter = "\t" if path.suffix.lower() == ".tsv" else ","
    if delimiter == ",":
        try:
            delimiter = csv.Sniffer().sniff(text[:4096], delimiters=",;|\t").delimiter
        except csv.Error:
            pass
    rows = csv.reader(text.splitlines(), delimiter=delimiter)
    header = next((r for r in rows if any(c.strip() for c in r)), None)
    if not header:
        return ""
    count = sum(1 for r in rows if any(c.strip() for c in r))
    names = [c.strip()[:100] for c in header[:MAX_COLUMNS]]
    more = f" (and {len(header) - MAX_COLUMNS} more)" if len(header) > MAX_COLUMNS else ""
    return f"# {path.name}\n\nColumns: {', '.join(names)}{more}\n\n{count} rows\n"


def extract(path: Path) -> str:
    text, ext = _read(path), path.suffix.lower()
    if ext == ".rst":
        text = _rst(text)
    elif ext == ".adoc":
        text = _marked(text, ADOC_HEADING)
    elif ext == ".org":
        text = _marked(text, ORG_HEADING)
    elif ext in (".html", ".htm"):
        text = _html(text)
    elif ext == ".ipynb":
        text = _notebook(path, text)
    elif ext in (".csv", ".tsv"):
        text = _table(path, text)
    text = text.strip()
    if not text:
        raise ExtractError(f"{path.name}: no text")
    cap = _mb("KI_EXTRACT_MAX_OUTPUT_MB", DEFAULT_MAX_OUTPUT_MB)
    if len(text) > cap:
        text = text[:cap] + f"\n\n<!-- output cut at {cap / 2**20:g} MB (KI_EXTRACT_MAX_OUTPUT_MB) -->"
    return text
