#!/usr/bin/env python3
"""The schema of the index cards of one project (add-on `docs-cards`, Knowledge Index, BSL 1.1).

The owner writes what a card holds, one TOML file per project:

    <config>/cards/<project>.toml     (or KI_CARDS_DIR/<project>.toml)

    about   = "Commercial contracts between companies."   # one line for the model: what the documents are
    include = ["contracts/**"]                             # optional: indexed paths that get a card (globs);
                                                           # default every document of the project
    [[field]]
    name   = "governing_law"                  # a-z, 0-9 and _, starts with a letter
    type   = "text"                           # text | date | number | enum | list
    ask    = "The country or state whose law governs the contract."
    values = ["...", "..."]                   # enum only: the allowed values

    [[check]]
    name = "source_code_escrow"
    ask  = "The source code is deposited with a third party and released to the licensee on set events."

A field is one value per document (a list field: several). A checklist item is a kind of clause or
provision: the model says where the document has one, or leaves it out. Examples:
addons/docs-cards/examples/contracts.toml and laws-rulings.toml.

A changed file (its fingerprint) makes every card of the project be filled again at the next build.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "bin")
if BIN not in sys.path:   # the core next to addons/
    sys.path.insert(0, BIN)
import ki_env  # noqa: E402,F401  (the old KB_* names still work)
import paths  # noqa: E402

TYPES = ("text", "date", "number", "enum", "list")
NAME = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
MAX_FIELDS = 40
MAX_CHECKS = 80
ASK_CHARS = 400


@dataclass
class Field:
    name: str
    type: str
    ask: str
    values: list[str] = field(default_factory=list)


@dataclass
class Check:
    name: str
    ask: str


@dataclass
class Schema:
    project: str
    path: str
    about: str = ""
    include: list[str] = field(default_factory=list)
    fields: list[Field] = field(default_factory=list)
    checks: list[Check] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    fp: str = ""

    def includes(self, path: str) -> bool:
        """Does the indexed path (as the docs search shows it) get a card?"""
        return not self.include or any(fnmatch.fnmatchcase(path, g) for g in self.include)

    def field(self, name: str) -> Field | None:
        return next((f for f in self.fields if f.name == name), None)

    def check(self, name: str) -> Check | None:
        return next((c for c in self.checks if c.name == name), None)


def folder() -> str:
    import tuning  # noqa: PLC0415  (KI_CARDS_DIR, a server setting)
    return tuning.value("cards_dir") or str(paths.config_file("cards"))


def parse(text: str, project: str, path: str = "") -> Schema:
    """A schema from the text of its file. Mistakes go to `errors`; a schema with errors builds no card."""
    s = Schema(project=project, path=path)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        s.errors.append(f"not valid TOML: {e}")
        return s
    s.about = str(data.get("about") or "").strip()[:ASK_CHARS]
    inc = data.get("include") or []
    if not isinstance(inc, list) or not all(isinstance(g, str) for g in inc):
        s.errors.append("include: a list of globs")
    else:
        s.include = list(inc)
    seen: set[str] = set()
    for i, f in enumerate(data.get("field") or []):
        if not isinstance(f, dict):
            s.errors.append(f"field {i + 1}: not a table")
            continue
        name, kind, ask = str(f.get("name") or ""), str(f.get("type") or "text"), str(f.get("ask") or "").strip()
        if not NAME.match(name):
            s.errors.append(f"field {i + 1}: name {name!r} must be a-z, 0-9 and _, starting with a letter")
            continue
        if name in seen:
            s.errors.append(f"field {name}: the name is used twice")
            continue
        if kind not in TYPES:
            s.errors.append(f"field {name}: type {kind!r} is not one of {', '.join(TYPES)}")
            continue
        if not ask:
            s.errors.append(f"field {name}: no `ask` (one line that tells the model what to fill)")
            continue
        values = f.get("values") or []
        if kind == "enum" and (not isinstance(values, list) or not values
                               or not all(isinstance(v, str) and v for v in values)):
            s.errors.append(f"field {name}: an enum needs `values`, a list of words")
            continue
        seen.add(name)
        s.fields.append(Field(name, kind, ask[:ASK_CHARS], list(values) if kind == "enum" else []))
    for i, c in enumerate(data.get("check") or []):
        if not isinstance(c, dict):
            s.errors.append(f"check {i + 1}: not a table")
            continue
        name, ask = str(c.get("name") or ""), str(c.get("ask") or "").strip()
        if not NAME.match(name):
            s.errors.append(f"check {i + 1}: name {name!r} must be a-z, 0-9 and _, starting with a letter")
            continue
        if name in seen:
            s.errors.append(f"check {name}: the name is used twice (fields and checks share one list of names)")
            continue
        if not ask:
            s.errors.append(f"check {name}: no `ask` (its definition in one line)")
            continue
        seen.add(name)
        s.checks.append(Check(name, ask[:ASK_CHARS]))
    if not s.fields and not s.checks and not s.errors:
        s.errors.append("no [[field]] and no [[check]]: nothing to fill")
    if len(s.fields) > MAX_FIELDS:
        s.errors.append(f"{len(s.fields)} fields: at most {MAX_FIELDS}")
    if len(s.checks) > MAX_CHECKS:
        s.errors.append(f"{len(s.checks)} checklist items: at most {MAX_CHECKS}")
    canon = {"about": s.about, "include": s.include,
             "fields": [[f.name, f.type, f.ask, f.values] for f in s.fields],
             "checks": [[c.name, c.ask] for c in s.checks]}
    s.fp = hashlib.sha256(json.dumps(canon, sort_keys=True).encode()).hexdigest()[:16]
    return s


def load(project: str) -> Schema | None:
    path = os.path.join(folder(), f"{project}.toml")
    try:
        with open(path, encoding="utf-8") as f:
            return parse(f.read(), project, path)
    except FileNotFoundError:
        return None
    except OSError as e:
        return Schema(project=project, path=path, errors=[f"cannot read: {e}"])


def all_schemas(allowed: set[str] | None = None) -> dict[str, Schema]:
    """project -> its schema, for every `<project>.toml` in the folder (errors included)."""
    out: dict[str, Schema] = {}
    try:
        names = sorted(os.listdir(folder()))
    except OSError:
        return out
    for n in names:
        project, ext = os.path.splitext(n)
        if ext == ".toml" and not n.startswith(".") and (allowed is None or project in allowed):
            s = load(project)
            if s is not None:
                out[project] = s
    return out


if __name__ == "__main__":   # cards_schema.py check [file.toml ...]: print the mistakes
    files = sys.argv[2:] if sys.argv[1:2] == ["check"] else []
    items = [(os.path.splitext(os.path.basename(p))[0], p) for p in files] or \
        [(k, v.path) for k, v in all_schemas().items()]
    bad = 0
    for project, p in items:
        with open(p, encoding="utf-8") as fh:
            s = parse(fh.read(), project, p)
        print(f"{p}: {len(s.fields)} fields, {len(s.checks)} checklist items"
              + (f", {len(s.errors)} mistakes" if s.errors else ", fine"))
        for e in s.errors:
            print(f"  - {e}")
        bad += bool(s.errors)
    sys.exit(1 if bad else 0)
