"""Signed containers (.edoc of Latvia, .asice, .sce, .bdoc of the Baltics) -> markdown, on the standard library.

An ASiC-E container is a zip: the signed files, and `META-INF/*signatures*.xml` with the signatures. Read:
who signed and when, then every file through the parser of its own format (_inside.py). **The signatures
are not verified**: the text says what the container claims, and says so."""
from __future__ import annotations

import base64
import binascii
import re
from pathlib import Path

from . import EXTRACTED, ExtractError
from ._inside import MAX_FILES, section
from ._zipxml import Package, cut, tag

EXTENSIONS = (".edoc", ".asice", ".sce", ".bdoc")
REQUIRES: tuple[str, ...] = ()
CONFIDENCE = EXTRACTED
PRIORITY = 30
TABLES = True          # the text depends on KI_TABLE_ROWS (bin/extract)

_CN = b"\x06\x03\x55\x04\x03"        # the object identifier 2.5.4.3, commonName


def _der(data: bytes, at: int) -> tuple[int, int, int]:
    """(tag, start of the value, end of the value) of the DER element at `at`."""
    kind, size, at = data[at], data[at + 1], at + 2
    if size & 0x80:
        n = size & 0x7F
        size, at = int.from_bytes(data[at:at + n], "big"), at + n
    return kind, at, at + size


def _signer(cert: bytes) -> str:
    """The common name of the certificate's subject. No other field: the serial number of the subject is
    a personal code."""
    try:
        _k, at, _end = _der(cert, 0)
        _k, at, end = _der(cert, at)                       # TBSCertificate
        fields = []
        while at < end and len(fields) < 8:
            kind, start, stop = _der(cert, at)
            fields.append((kind, start, stop))
            at = stop
        if fields and fields[0][0] == 0xA0:                # the version is optional
            fields.pop(0)
        _kind, start, stop = fields[4]                     # serial, algorithm, issuer, validity, subject
        subject = cert[start:stop]
        i = subject.find(_CN)
        if i < 0:
            return ""
        kind, start, stop = _der(subject, i + len(_CN))
        raw = subject[start:stop]
        return re.sub(r"\s+", " ", raw.decode("utf-16-be" if kind == 0x1E else "utf-8", "replace")).strip()
    except (IndexError, ValueError):
        return ""


def _signatures(root) -> list[str]:
    out = []
    for sig in (el for el in root.iter() if tag(el) == "Signature"):
        when = next((el.text or "" for el in sig.iter() if tag(el) == "SigningTime"), "").strip()
        # KeyInfo holds the signer's certificate; others in the signature belong to the time stamp
        key = next((el for el in sig if tag(el) == "KeyInfo"), sig)
        name = ""
        for el in key.iter():
            if tag(el) == "X509Certificate" and el.text:
                try:
                    name = _signer(base64.b64decode(re.sub(r"\s+", "", el.text)))
                except (binascii.Error, ValueError):
                    name = ""
                break
        out.append(f"Signed by: {name or '(name not readable)'}{f', {when[:40]}' if when else ''} (signature not verified)")
    return out


def extract(path: Path, timeout: float | None = None) -> str:
    out = [f"# {path.name}", ""]
    with Package(path, timeout) as pkg:
        inside = [n for n in pkg.names if n != "mimetype" and not n.upper().startswith("META-INF/")]
        for name in sorted(pkg.names):
            if name.upper().startswith("META-INF/") and "signature" in name.lower() and name.lower().endswith(".xml"):
                try:
                    out += _signatures(pkg.tree(name))
                except ExtractError as e:
                    out.append(f"(a signature file cannot be read: {e})")
        out.append("")
        if not inside:
            raise ExtractError(f"{path.name}: no file in the container")
        for name in inside[:MAX_FILES]:
            pkg.tick()
            out += section(name, pkg.read(name))
        if len(inside) > MAX_FILES:
            out.append(f"({len(inside) - MAX_FILES} more files are not read)")
    return cut("\n".join(out).strip())
