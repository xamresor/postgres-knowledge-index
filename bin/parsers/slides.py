"""PowerPoint decks (.pptx) -> markdown, on the standard library only: one section per slide in the order
of the show, its title as the heading, paragraphs, table rows, and the speaker notes. Pictures of text are
not read (no OCR), hidden slides are marked."""
from __future__ import annotations

import re
from pathlib import Path

from . import EXTRACTED, ExtractError
from ._zipxml import Package, cut, tag

EXTENSIONS = (".pptx",)
REQUIRES: tuple[str, ...] = ()
CONFIDENCE = EXTRACTED
PRIORITY = 30


def _rel_id(el) -> str:
    """r:id of <p:sldId id="256" r:id="rId7"/>: the plain `id` next to it is another number."""
    return next((v for k, v in el.attrib.items() if k.startswith("{") and k.endswith("}id")), "")


def _paragraph(p) -> str:
    parts = []
    for el in p.iter():
        name = tag(el)
        if name == "t":
            parts.append(el.text or "")
        elif name in ("br", "tab"):
            parts.append(" ")
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def _placeholder(shape) -> str:
    return next((el.get("type") or "body" for el in shape.iter() if tag(el) == "ph"), "")


def _shapes(node, title: list[str], body: list[str], skip: tuple[str, ...] = ()) -> None:
    """Shapes in the file's order; a table gives one line per row."""
    for el in node:
        name = tag(el)
        if name == "sp":
            kind = _placeholder(el)
            if kind in skip or kind in ("sldNum", "dt", "ftr"):
                continue
            lines = [x for x in (_paragraph(p) for p in el.iter() if tag(p) == "p") if x]
            if kind in ("title", "ctrTitle") and lines and not title:
                title.append(" ".join(lines))
            else:
                body += lines
        elif name == "tbl":
            for row in (x for x in el if tag(x) == "tr"):
                cells = [" ".join(x for x in (_paragraph(p) for p in c.iter() if tag(p) == "p") if x)
                         for c in row if tag(c) == "tc"]
                if any(cells):
                    body.append(" | ".join(cells))
        elif name == "AlternateContent":
            choice = next((x for x in el if tag(x) == "Choice"), None)   # the Fallback says the same again
            if choice is not None:
                _shapes(choice, title, body, skip)
        elif name != "txBody":
            _shapes(el, title, body, skip)


def extract(path: Path, timeout: float | None = None) -> str:
    out = [f"# {path.name}", ""]
    found = False
    with Package(path, timeout) as pkg:
        deck = next((t for k, t in pkg.rels("").values() if k == "officeDocument"), "ppt/presentation.xml")
        rels = pkg.rels(deck)
        order = [rels.get(_rel_id(el), ("", ""))[1] for el in pkg.tree(deck).iter() if tag(el) == "sldId"]
        for n, part in enumerate(order, 1):
            if part not in pkg.names:
                continue
            root = pkg.tree(part)
            title: list[str] = []
            body: list[str] = []
            _shapes(root, title, body)
            notes: list[str] = []
            for kind, target in pkg.rels(part).values():
                if kind == "notesSlide" and target in pkg.names:
                    _shapes(pkg.tree(target), [], notes, skip=("sldImg", "hdr"))
            if not (title or body or notes):
                continue
            found = True
            hidden = " (hidden)" if root.get("show") in ("0", "false") else ""
            out += [f"## Slide {n}{hidden}" + (f": {title[0]}" if title else ""), ""]
            for line in body:
                out += [line, ""]
            if notes:
                out += ["Notes: " + " ".join(notes), ""]
    if not found:
        raise ExtractError(f"{path.name}: no text on any slide (pictures are not read)")
    return cut("\n".join(out).strip())
