"""Reading a zip of XML parts (.xlsx, .pptx, .edoc) with the standard library, under the caps of run_tool.

A small zip can expand to gigabytes, so every part is read through `Capped`: past the cap the file is
refused (ExtractError), as a tool that hits its memory cap would be. Not a parser: the leading underscore
keeps it out of the registry.
"""
from __future__ import annotations

import posixpath
import time
import zipfile
import zlib
from pathlib import Path
from xml.etree import ElementTree as ET

from . import DEFAULT_MAX_MEM_MB, DEFAULT_MAX_OUTPUT_MB, ExtractError, TransientError, _mb

ZIP_ERRORS = (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, EOFError, OSError,
              zlib.error)    # RuntimeError: an encrypted part; ExtractError is one too, so it is let through first


class Capped:
    """A file object that refuses to give more than the memory cap of one extraction."""

    def __init__(self, handle, name: str, left: list[int]):
        self.handle, self.name, self.left = handle, name, left

    def read(self, size: int = -1) -> bytes:
        most = self.left[0] + 1
        data = self.handle.read(most if size is None or size < 0 else min(size, most))
        self.left[0] -= len(data)
        if self.left[0] < 0:
            raise ExtractError(f"{self.name}: unpacks to more than KI_EXTRACT_MAX_MEM_MB")
        return data


class Package:
    """An open zip whose parts share one cap."""

    def __init__(self, path: Path, timeout: float | None = None):
        self.path = path
        self.deadline = None if timeout is None else time.monotonic() + timeout
        self.left = [_mb("KI_EXTRACT_MAX_MEM_MB", DEFAULT_MAX_MEM_MB)]
        try:
            self.zip = zipfile.ZipFile(path)
        except ZIP_ERRORS as e:
            raise ExtractError(f"{path.name}: not a readable zip container ({e})") from e
        self.names = [i.filename for i in self.zip.infolist() if not i.is_dir()]

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.zip.close()

    def tick(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise TransientError(f"{self.path.name}: not read in time")

    def open(self, name: str) -> Capped:
        self.tick()
        try:
            return Capped(self.zip.open(name), self.path.name, self.left)
        except KeyError as e:
            raise ExtractError(f"{self.path.name}: the part {name} is missing") from e
        except ExtractError:
            raise
        except ZIP_ERRORS as e:
            raise ExtractError(f"{self.path.name}: {name} cannot be read ({e})") from e

    def read(self, name: str) -> bytes:
        try:
            return self.open(name).read()
        except ExtractError:
            raise
        except ZIP_ERRORS as e:
            raise ExtractError(f"{self.path.name}: {name} cannot be read ({e})") from e

    def tree(self, name: str) -> ET.Element:
        try:
            return ET.fromstring(self.read(name))
        except ET.ParseError as e:
            raise ExtractError(f"{self.path.name}: {name} is not XML ({e})") from e

    def rels(self, part: str) -> dict[str, tuple[str, str]]:
        """relationship id -> (last word of its type, the part it points to), for an Office part."""
        name = posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
        if name not in self.names:
            return {}
        out = {}
        for r in self.tree(name):
            if r.get("TargetMode") == "External":
                continue
            target = r.get("Target") or ""
            full = target.lstrip("/") if target.startswith("/") else \
                posixpath.normpath(posixpath.join(posixpath.dirname(part), target))
            out[r.get("Id") or ""] = ((r.get("Type") or "").rsplit("/", 1)[-1], full)
        return out


def tag(el) -> str:
    """The tag without its namespace: strict and transitional files use different ones."""
    return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""


def attr(el, name: str) -> str | None:
    """An attribute by its local name (`r:id` has a namespace that differs between the two kinds)."""
    if name in el.attrib:
        return el.attrib[name]
    return next((v for k, v in el.attrib.items() if k.rsplit("}", 1)[-1] == name and "}" in k), None)


def cut(text: str) -> str:
    cap = _mb("KI_EXTRACT_MAX_OUTPUT_MB", DEFAULT_MAX_OUTPUT_MB)
    if len(text) > cap:
        text = text[:cap] + f"\n\n<!-- output cut at {cap / 2**20:g} MB (KI_EXTRACT_MAX_OUTPUT_MB) -->"
    return text
