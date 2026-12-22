"""Documents inside a document: the attachments of a mail, the files of a signed container.

Each one goes through the parser of its own format. OCR is left out: the text of the outer document is
marked EXTRACTED, and recognised text must never look like text somebody wrote. A scan inside is named,
not read.
"""
from __future__ import annotations

import contextvars
import os
import re
import tempfile
from pathlib import Path

from . import OCR, ExtractError, TransientError, runnable

MAX_DEPTH = 3          # a mail in a container in a mail
MAX_FILES = 200
_depth: contextvars.ContextVar[int] = contextvars.ContextVar("ki_inside_depth", default=0)


def label(name: str) -> str:
    """A file name from inside a file: one line, no path."""
    name = re.sub(r"[\x00-\x1f\x7f]+", " ", name.replace("\\", "/").rsplit("/", 1)[-1])
    return re.sub(r"\s+", " ", name).strip()[:200] or "unnamed"


def _deeper(text: str) -> str:
    """Headings one level down twice, so the parts of an inner document stay under its own heading."""
    return re.sub(r"(?m)^(#{1,4})(?=[ \t])", r"##\1", text)


def section(name: str, data: bytes) -> list[str]:
    """The lines for one inner file: its name as a heading, then its text or why there is none."""
    name = label(name)
    out = [f"## File: {name}", ""]
    ext = os.path.splitext(name)[1].lower()
    if _depth.get() >= MAX_DEPTH:
        return [*out, "(not read: too many documents inside each other)", ""]
    if ext == ".md":
        return [*out, _deeper(data.decode("utf-8", "replace")).strip(), ""]
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
        return [*out, f"({len(data)} bytes, not read: no known format)", ""]
    token = _depth.set(_depth.get() + 1)
    try:
        with tempfile.TemporaryDirectory(prefix="ki-inside-") as folder:
            path = Path(folder, "file" + ext)       # never the name from inside: it is somebody else's
            path.write_bytes(data)
            mods = runnable(path)
            readers = [m for m in mods if m.CONFIDENCE != OCR]
            why = "no parser for this format on this machine" if not mods else "a scan or picture: not read"
            for module in readers:
                try:
                    text = module.extract(path)
                except TransientError:
                    raise
                except ExtractError as e:
                    why = str(e).replace(path.name, name)
                    continue
                return [*out, _deeper(text.replace(f"# {path.name}\n", "", 1)).strip(), ""]
    finally:
        _depth.reset(token)
    return [*out, f"({why})", ""]
