"""Subtitles and transcripts (.srt, .vtt) -> markdown: the spoken text in paragraphs of about a minute,
each with the time it starts at, so an answer can point to the moment. Speaker names (`<v Anna>`) stay;
numbers, styles and repeated lines of automatic captions do not."""
from __future__ import annotations

import html
import re
from pathlib import Path

from . import EXTRACTED, ExtractError
from ._zipxml import cut
from .plain_text import _read

EXTENSIONS = (".srt", ".vtt")
REQUIRES: tuple[str, ...] = ()
CONFIDENCE = EXTRACTED
PRIORITY = 30

PARAGRAPH_SECONDS = 60
_TIME = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{2})[.,]\d{1,3}\s*-->\s*(?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3}")
_VOICE = re.compile(r"<v(?:\.[^\s>]*)?\s+([^>]+)>")
_TAG = re.compile(r"</?[a-zA-Z][^>]*>|<\d[\d:.]*>|\{\\[^}]*\}")


def extract(path: Path) -> str:
    cues: list[tuple[int, list[str]]] = []
    lines = _read(path).splitlines()
    for i, line in enumerate(lines):
        m = _TIME.match(line)
        if m:
            cues.append((int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3)), []))
            continue
        if not cues or not line.strip():
            continue
        if line.strip().isdigit() and i + 1 < len(lines) and _TIME.match(lines[i + 1]):
            continue                                                         # the number of the next cue
        text = _VOICE.sub(lambda v: f"{v.group(1).strip()}: ", line)
        text = re.sub(r"\s+", " ", html.unescape(_TAG.sub("", text))).strip()
        if text:
            cues[-1][1].append(text)
    out, start, words, last = [f"# {path.name}", ""], None, [], ""

    def close() -> None:
        if words:
            out.extend([f"[{start // 3600:02}:{start % 3600 // 60:02}:{start % 60:02}] {' '.join(words)}", ""])
            words.clear()

    for at, texts in cues:
        if start is None or at - start >= PARAGRAPH_SECONDS or at < start:
            close()
            start = at
        for text in texts:
            if text != last:
                words.append(text)
            last = text
    close()
    if len(out) == 2:
        raise ExtractError(f"{path.name}: no subtitle with a time and text")
    return cut("\n".join(out).strip())
