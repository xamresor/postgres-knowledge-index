"""Word files of 1997-2003 (.doc) -> text, via `catdoc`. Excel files of that time: old_excel.py.

One small package (about 1 MB) instead of LibreOffice (about 500 MB). It gives plain text: headings and
bold are lost, and the text of a table comes cell by cell. Many files named .doc are something else
inside; the first bytes decide: RTF goes to catdoc too, a zip is a renamed .docx and is refused with that
hint, HTML is read as HTML, plain UTF-8 text as it is (catdoc would take it for a Windows code page).
catdoc prints the bytes of a damaged or unknown file as if they were text, so output with the control
characters of binary data is refused.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import EXTRACTED, ExtractError, run_tool
from ._ole import MAGIC
from ._zipxml import cut

EXTENSIONS = (".doc",)
REQUIRES = ("catdoc",)
CONFIDENCE = EXTRACTED
PRIORITY = 40

# Never in the text of a document. A real .doc gives none; binary data read as text gives about 10 in 100.
_BINARY = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f\ufffd]")
PIECE = 2000           # characters looked at together: garbage after 100 good pages counts too


def other_content(path: Path, head: bytes) -> str | None:
    """The text of an HTML page with an old Office name; None = not HTML. A zip is a new Office file."""
    if head.startswith(b"PK\x03\x04"):
        raise ExtractError(f"{path.name}: a new Office file with an old name; rename it to {path.suffix}x")
    if re.match(rb"(?:\xef\xbb\xbf)?\s*<(?:!doctype\s+html|html|\?xml|table|meta)", head, re.I):
        from .plain_text import _html, _read  # noqa: PLC0415
        return _html(_read(path))
    return None


def only_text(name: str, text: str) -> str:
    """The text without stray control characters; ExtractError when a piece of it is binary data (1 in 100
    characters, and at least 5)."""
    for at in range(0, len(text), PIECE):
        piece = text[at:at + PIECE]
        if len(_BINARY.findall(piece)) >= max(5, len(piece) // 100):
            raise ExtractError(f"{name}: catdoc gave binary data, not text (a damaged file or not a Word file)")
    return _BINARY.sub("", text)


def _plain(path: Path) -> str | None:
    """The text of a plain UTF-8 file with the name .doc; None = something else."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    return None if _BINARY.search(text) else text


def extract(path: Path, timeout: float = 120) -> str:
    with open(path, "rb") as fh:
        head = fh.read(512)
    text = other_content(path, head)
    if text is None and not head.startswith((MAGIC, b"{\\rtf")):
        text = _plain(path)
    if text is None:
        out, _err = run_tool(["catdoc", "-w", "-d", "utf-8", str(path)], timeout=timeout)
        text = re.sub(r"\n{3,}", "\n\n", only_text(path.name, out.replace("\f", "\n\n")))
    text = text.strip()
    if not text:
        raise ExtractError(f"{path.name}: no text")
    return cut(text)
