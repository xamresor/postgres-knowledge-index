"""Mails (.eml and Outlook's .msg) -> markdown, on the standard library only: subject, sender, receivers,
date, the text (plain text when the mail has it, else the visible text of the HTML), then every attachment
through the parser of its own format (_inside.py). Signatures and encryption (S/MIME, PGP) are not opened."""
from __future__ import annotations

import datetime
import email
import email.policy
import re
import struct
from email.utils import parsedate_to_datetime
from pathlib import Path

from . import EXTRACTED, ExtractError
from ._inside import MAX_FILES, section
from ._ole import Ole
from ._zipxml import cut
from .plain_text import _html

EXTENSIONS = (".eml", ".msg")
REQUIRES: tuple[str, ...] = ()
CONFIDENCE = EXTRACTED
PRIORITY = 30
TABLES = True          # the text depends on KI_TABLE_ROWS (bin/extract)


def _line(value) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\0", "")).strip()


def _body(text: str) -> str:
    """The mail's own text under one heading: a line of it that starts with `#` is not a heading of ours."""
    text = re.sub(r"(?m)^(#{1,6})(?=[ \t])", r"\\\1", text.replace("\r\n", "\n").replace("\0", ""))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _render(path: Path, head: list[tuple[str, str]], subject: str, body: str,
            files: list[tuple[str, bytes]]) -> str:
    if not (subject or body or files):
        raise ExtractError(f"{path.name}: no subject, text or attachment")
    out = [f"# {subject or path.name}", ""]
    out += [f"{k}: {v}" for k, v in head if v]
    out += ["", _body(body), ""]
    for name, data in files[:MAX_FILES]:
        out += section(name, data)
    if len(files) > MAX_FILES:
        out.append(f"({len(files) - MAX_FILES} more attachments are not read)")
    return cut(re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip())


# --- .eml -------------------------------------------------------------------------------------------------
def _part_text(part) -> str:
    try:
        return part.get_content()
    except (LookupError, ValueError, KeyError):          # an unknown charset or a broken transfer encoding
        return (part.get_payload(decode=True) or b"").decode("utf-8", "replace")


def _header(msg, name: str) -> str:
    try:
        return _line(msg.get(name))
    except Exception:  # noqa: BLE001 — the header parser of the standard library raises many kinds on bad headers
        return _line(next((v for k, v in msg.raw_items() if k.lower() == name.lower()), ""))


def _date(value: str) -> str:
    try:
        return parsedate_to_datetime(value).strftime("%Y-%m-%d %H:%M %z").strip()
    except (ValueError, TypeError, IndexError, OverflowError):
        return value


def _eml(path: Path) -> str:
    msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    if not msg.keys():
        raise ExtractError(f"{path.name}: not a mail (no headers)")
    plain: list[str] = []
    rich: list[str] = []
    files: list[tuple[str, bytes]] = []

    def walk(part) -> None:
        kind = part.get_content_type()
        try:
            name, attached = part.get_filename(), part.get_content_disposition() == "attachment"
        except Exception:  # noqa: BLE001 — a broken Content-Disposition: the part is read by its type
            name, attached = None, False
        if kind == "message/rfc822":
            inner = part.get_payload()
            inner = inner[0] if isinstance(inner, list) and inner else inner
            if hasattr(inner, "as_bytes"):
                files.append(((name or _header(inner, "Subject") or "mail").removesuffix(".eml") + ".eml",
                              inner.as_bytes()))
        elif part.is_multipart():
            for child in part.iter_parts() if hasattr(part, "iter_parts") else part.get_payload():
                walk(child)
        elif kind in ("text/plain", "text/html") and not attached and not name:
            (plain if kind == "text/plain" else rich).append(_part_text(part))
        elif name or attached:
            data = part.get_payload(decode=True) or b""
            if attached or not kind.startswith("image/"):       # an inline picture is a logo in a signature
                files.append((name or "attachment", data))

    walk(msg)
    body = "\n\n".join(t for t in plain if t.strip()) or "\n\n".join(_html(t) for t in rich)
    head = [(k, _header(msg, k)) for k in ("From", "To", "Cc")] + [("Date", _date(_header(msg, "Date")))]
    return _render(path, head, _header(msg, "Subject"), body, files)


# --- .msg: [MS-OXMSG], one stream per property, named by the property's number and type -----------------
def _string(ole: Ole, items: dict, prop: str, codepage: str) -> str:
    if e := items.get(f"__substg1.0_{prop}001F"):
        return ole.stream(e).decode("utf-16-le", "replace")
    if e := items.get(f"__substg1.0_{prop}001E"):
        return ole.stream(e).decode(codepage, "replace")
    return ""


def _fixed(ole: Ole, items: dict, prop: int, skip: int) -> bytes | None:
    """The 8 bytes of a fixed-size property (a date, a number) from the properties stream."""
    e = items.get("__properties_version1.0")
    raw = ole.stream(e)[skip:] if e else b""
    for i in range(0, len(raw) - 15, 16):
        if struct.unpack_from("<I", raw, i)[0] == prop:
            return raw[i + 8:i + 16]
    return None


def _codepage(ole: Ole, items: dict, skip: int) -> str:
    for prop in (0x3FFD0003, 0x3FDE0003):
        raw = _fixed(ole, items, prop, skip)
        n = struct.unpack_from("<I", raw)[0] if raw else 0
        name = "utf-8" if n == 65001 else f"cp{n}"
        try:
            "".encode(name)
        except LookupError:
            continue
        return name
    return "cp1252"


def _message(path: Path, ole: Ole, folder, skip: int, depth: int = 0) -> str:
    items = ole.children(folder)
    cp = _codepage(ole, items, skip)
    body = _string(ole, items, "1000", cp)
    if not body.strip():
        e = items.get("__substg1.0_10130102")
        raw = ole.stream(e) if e else b""
        m = re.search(rb"charset=[\"']?([\w-]+)", raw[:4096], re.I)
        try:
            page = raw.decode(m.group(1).decode() if m else cp, "replace")
        except LookupError:
            page = raw.decode("utf-8", "replace")
        body = _html(page or _string(ole, items, "1013", cp))
    sender = _line(_string(ole, items, "0C1A", cp))
    address = _line(_string(ole, items, "5D01", cp) or _string(ole, items, "0C1F", cp))
    if "@" in address and address != sender:
        sender = f"{sender} <{address}>".strip()
    when = next((raw for p in (0x00390040, 0x0E060040) if (raw := _fixed(ole, items, p, skip))), None)
    date = ""
    if when and (ticks := struct.unpack("<Q", when)[0]):
        try:
            date = (datetime.datetime(1601, 1, 1) + datetime.timedelta(microseconds=ticks // 10)) \
                .strftime("%Y-%m-%d %H:%M +0000")
        except OverflowError:
            pass
    files: list[tuple[str, bytes]] = []
    inner: list[str] = []
    for name in sorted(n for n in items if n.startswith("__attach_version1.0_")):
        att = ole.children(items[name])
        title = _line(_string(ole, att, "3707", cp) or _string(ole, att, "3704", cp) or _string(ole, att, "3001", cp))
        if e := att.get("__substg1.0_3701000D"):               # a mail attached to the mail
            if depth < 3:
                inner += [f"## File: {title or 'mail'}", "",
                          re.sub(r"(?m)^(#{1,4})(?=[ \t])", r"##\1", _message(path, ole, e, 24, depth + 1)), ""]
        elif e := att.get("__substg1.0_37010102"):
            inline = "__substg1.0_3712001F" in att and re.search(r"\.(png|jpe?g|gif|bmp)$", title, re.I)
            if not inline:
                files.append((title or "attachment", ole.stream(e)))
    head = [("From", sender), ("To", _line(_string(ole, items, "0E04", cp))),
            ("Cc", _line(_string(ole, items, "0E03", cp))), ("Date", date)]
    subject = _line(_string(ole, items, "0037", cp))
    if inner and not (subject or body or files):
        subject = path.name
    return "\n\n".join([_render(path, head, subject, body, files), *(["\n".join(inner)] if inner else [])])


def extract(path: Path) -> str:
    if path.suffix.lower() == ".eml":
        return _eml(path)
    ole = Ole(path.read_bytes(), path.name)
    return cut(_message(path, ole, ole.entries[0], 32).strip())
