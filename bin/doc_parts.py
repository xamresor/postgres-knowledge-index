#!/usr/bin/env python3
"""Parts of a document: its headings, the section around a line, a range of lines, an outline.

Why: `docs_get` used to answer with the whole document. On a corpus of long contracts an agent read
whole contracts page by page to find one clause (2026-12-21 bench: 53-83 `docs_get` calls per run, up to
48,000 characters each). A search hit names the line and the section it is in; `docs_get` reads that part.

Everything here works on the text that `docs_get` already holds (read from disk, from qmd or from the
add-on `docs-text`); nothing is stored. Line numbers are those of the text `docs_get` shows: for a PDF or an
office file that is the extracted text, not a page of the file.

Headings: Markdown headings (`#` to `######`, not inside a code fence). A text with fewer than
MD_ENOUGH of them (a contract converted to text has none) also gets plain headings: a short line after a
blank line that is in capitals ("RECITALS"), starts with ARTICLE / SECTION / SCHEDULE ... and a number,
or is a number with a short title ("5.2 Term"). Plain headings sit below every Markdown heading; a
deeper number ("5.2" under "5.") sits deeper.
"""
from __future__ import annotations

import re

MD_ENOUGH = 3            # this many Markdown headings: plain headings are not looked for
PLAIN_MAX = 80           # a plain heading is a line of at most this many characters
OUTLINE_MAX = 60         # headings listed in an outline
HEAD_LINES, HEAD_CHARS = 20, 1500   # the first lines an outline shows, and at most this many characters
PATH_SHOWN = 3           # components of a heading path a search hit shows
SEP = " › "

_MD = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(```|~~~)")
_WORD = re.compile(r"(?i)^(article|section|schedule|exhibit|appendix|annex|part|chapter)\s+"
                   r"([0-9]+[0-9.]*|[ivxlc]+)\b[.:]?")
_NUMBERED = re.compile(r"^(\d{1,2}(?:\.\d{1,2})*)\.?\s+([A-Z][^.;:!?]{0,60})\.?$")
_LETTERS = re.compile(r"[A-Za-z\u00c0-\u024f\u0400-\u04ff]{3,}")


def _plain_level(s: str) -> int | None:
    """The level of a plain heading (7 and deeper), or None when the line is no heading."""
    if not 3 <= len(s) <= PLAIN_MAX or s[-1] in ",;":
        return None
    if _WORD.match(s):
        return 7
    m = _NUMBERED.match(s)
    if m:
        return 7 + m.group(1).count(".")
    if _LETTERS.search(s) and s == s.upper() and not s.endswith("."):
        return 7
    return None


def headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """[(line number from 1, level, text)] of the headings of a text, in order."""
    md, plain, fence = [], [], False
    for n, line in enumerate(lines, 1):
        if _FENCE.match(line):
            fence = not fence
            continue
        if fence:
            continue
        m = _MD.match(line)
        if m:
            md.append((n, len(m.group(1)), m.group(2).strip()))
            continue
        s = line.strip()
        if s and (n == 1 or not lines[n - 2].strip()):
            level = _plain_level(s)
            if level is not None:
                plain.append((n, level, " ".join(s.split())))
    if len(md) >= MD_ENOUGH:
        return md
    return sorted(md + plain)


def _end(heads: list[tuple[int, int, str]], i: int, lines: list[str]) -> int:
    """The last line of the section that heading i opens (blank lines at its end left out)."""
    level = heads[i][1]
    end = next((h[0] - 1 for h in heads[i + 1:] if h[1] <= level), len(lines))
    while end > heads[i][0] and not lines[end - 1].strip():
        end -= 1
    return end


def _is_title(heads, i: int) -> bool:
    """The document's title heading: a level-1 Markdown heading on its first lines, the only one."""
    n, level, _ = heads[i]
    return level == 1 and n <= 2 and sum(1 for h in heads if h[1] == 1) == 1


def section_at(lines: list[str], line: int, heads=None) -> tuple[list[str], int, int] | None:
    """(heading path, first line, last line) of the innermost section that holds `line`; None when no
    heading but the title stands above it."""
    heads = headings(lines) if heads is None else heads
    stack: list[int] = []
    for i, (n, level, _t) in enumerate(heads):
        if n > line:
            break
        while stack and heads[stack[-1]][1] >= level:
            stack.pop()
        stack.append(i)
    stack = [i for i in stack if not _is_title(heads, i)]
    if not stack:
        return None
    i = stack[-1]
    return [heads[j][2] for j in stack], heads[i][0], _end(heads, i, lines)


def _norm(s: str) -> str:
    return " ".join(s.lower().strip().strip("#").strip().rstrip(":").split())


def find_section(lines: list[str], spec: str, heads=None) -> tuple[list[str], int, int] | None:
    """The section a heading text or a heading path names ("Terms › Payment", also with `>` or `/`)."""
    heads = headings(lines) if heads is None else heads
    parts = [_norm(p) for p in re.split(r"\s*(?:›|>|/)\s*", spec) if _norm(p)]
    if not parts or not heads:
        return None
    paths = []
    for i, (n, _l, _t) in enumerate(heads):
        found = section_at(lines, n, heads)
        paths.append((i, [_norm(x) for x in found[0]] if found else [_norm(heads[i][2])]))
    exact = [(i, p) for i, p in paths if p and p[-1] == parts[-1]]
    pick = next((i for i, p in exact if p[-len(parts):] == parts), None)
    if pick is None and exact:
        pick = exact[0][0]
    if pick is None:
        pick = next((i for i, p in paths if p and p[-1].startswith(parts[-1])), None)
    if pick is None:
        pick = next((i for i, p in paths if p and parts[-1] in p[-1]), None)
    if pick is None:
        return None
    found = section_at(lines, heads[pick][0], heads)
    if found is None:    # the title itself: the whole document
        return [heads[pick][2]], heads[pick][0], len(lines)
    return found


def shown_path(path: list[str]) -> str:
    return SEP.join(path[-PATH_SHOWN:])


def numbered(lines: list[str], start: int, end: int) -> str:
    """Lines start..end (from 1, inclusive) as `N: text`, the way qmd and docs_get number them."""
    return "\n".join(f"{n}: {lines[n - 1]}" for n in range(start, end + 1))


def outline(lines: list[str], heads=None) -> str:
    """The headings of a text as `N: heading`, indented by depth, at most OUTLINE_MAX of them."""
    heads = headings(lines) if heads is None else heads
    if not heads:
        return "(no headings)"
    top = min(h[1] for h in heads)
    rows = [f"{'  ' * min(4, level - top)}{n}: {text}" for n, level, text in heads[:OUTLINE_MAX]]
    if len(heads) > OUTLINE_MAX:
        rows.append(f"(+{len(heads) - OUTLINE_MAX} more headings: read a part to see them)")
    return "\n".join(rows)


def head_lines(lines: list[str]) -> str:
    """The first HEAD_LINES lines, numbered, at most HEAD_CHARS characters (the last one cut with …)."""
    out, size = [], 0
    for n, text in enumerate(lines[:HEAD_LINES], 1):
        room = HEAD_CHARS - size
        if room <= 0:
            break
        row = f"{n}: {text}"
        if len(row) > room:
            out.append(row[:room] + "…")
            break
        out.append(row)
        size += len(row) + 1
    return "\n".join(out)
