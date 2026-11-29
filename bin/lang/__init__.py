"""Language knowledge for the graph — one plugin per language, one place for the shared facts.

What this is *not*: the AST parser. `graphify` does that. These plugins add what an AST cannot see —
framework relations (an Eloquent `belongsTo`, a `fetch()` call site hitting a route), schema facts,
design rationale in comments, documents as graph nodes.

Why it exists: the four enrichers each carried **their own copy** of the file-type list, and framework
knowledge sat in "concern" files rather than language ones. Adding a language meant editing four
places, and forgetting one produced a **silently partial graph** — the worst failure mode this project
has, because nothing looks broken.

Two things matter about the sets below: they are **named by role, not merged**. `FRONTEND` and
`ALL_CODE` are different questions, and a single `CODE_EXTENSIONS` would quietly change behaviour —
`link_http` deliberately looks at frontend files only, while `enrich` looks at everything.

Two kinds of module live here, and the difference is deliberate:

* **plugins** define `enrich(graph, roots)` and run as a pipeline step of their own (`markdown`);
* **knowledge modules** carry only patterns and pure functions over text, called by the enrichers
  (`php_laravel`, `js_ts`). Their pipelines are older and heavier than one function signature, so
  the regexes moved first and the pipeline stayed put — the cheap half of the split, done separately
  from the risky half.

Shared contract:

    LANGUAGES         tuple[Language, ...]     every module: the languages it describes (see below)
    NAME              str                      short identifier, used in logs
    EXTENSIONS        tuple[str, ...]          files this module claims
    COMMENT_PREFIXES  tuple[str, ...]          comment openers, for rationale extraction
    CONTRIBUTES       dict[str, list[str]]     what it adds to the graph — for status output
    enrich(graph, roots) -> tuple[int, int]    plugins only: (nodes added, edges added), in place

A third kind of module carries only `LANGUAGES`: data, no code (`syntax`, the languages graphify
parses and nothing here adds to). A new language is one such file. `languages()` gathers them all; when
two descriptors claim one extension, the one with more levels wins.

A `Language` record says what the KI gives a language, as levels:

    ast      symbols, calls inside a file, imports (graphify)
    routes   a route table becomes graph targets
    calls    HTTP calls to other services, typed calls between classes
    data     models, tables and foreign keys
    text     a document goes into the docs search
    links    a document is a graph node with its links and mentions

bin/lang_coverage.py reads these levels for the coverage report.
"""
from __future__ import annotations

import importlib
import pkgutil
from dataclasses import dataclass
from pathlib import Path

# --- shared file-type facts ----------------------------------------------------------------------
PHP = (".php",)
FRONTEND = (".js", ".ts", ".tsx", ".vue")        # files that make HTTP calls to a backend
PYTHON = (".py",)
DOCS = (".md",)

#: Everything the enrichers treat as "our code" — the union that used to be copy-pasted around.
ALL_CODE = PHP + FRONTEND + PYTHON

#: Suffixes that mark a *label* as a file rather than a symbol (labels keep their extension).
#: `.vue` is already in ALL_CODE via FRONTEND — this is the same set, named for the question it answers.
FILE_LABEL_SUFFIXES = ALL_CODE

#: What the KI can give a language, in order (see the module docstring).
LEVELS = ("ast", "routes", "calls", "data", "text", "links")


@dataclass(frozen=True)
class Language:
    """One language, as data: what it is called, which files are its own, how a comment starts, its
    role in a project, and the levels the KI gives it."""
    name: str
    extensions: tuple[str, ...]
    comment_prefixes: tuple[str, ...] = ("//", "#")
    role: str = "code"                    # backend | frontend | code | docs
    levels: tuple[str, ...] = ("ast",)


def languages() -> dict[str, Language]:
    """Extension -> the descriptor that claims it. More levels win; on a tie, the first module."""
    table: dict[str, Language] = {}
    for module in _modules():
        for language in getattr(module, "LANGUAGES", ()):
            for ext in language.extensions:
                old = table.get(ext)
                if old is None or len(language.levels) > len(old.levels):
                    table[ext] = language
    return table


def comment_prefixes_for(path: str | Path) -> tuple[str, ...]:
    """Comment openers of a file, from its language descriptor. Rationale extraction needs them, and
    keeping them here is what lets a new language arrive without touching link_rationale."""
    language = languages().get(Path(path).suffix.lower())
    return language.comment_prefixes if language else ("//", "#")


# --- plugin registry -----------------------------------------------------------------------------
def _modules():
    for info in pkgutil.iter_modules([str(Path(__file__).parent)]):
        if not info.name.startswith("_"):
            yield importlib.import_module(f"{__package__}.{info.name}")


def _ordered(modules) -> list:
    return sorted(modules, key=lambda m: (getattr(m, "PRIORITY", 50), m.NAME))


def _named():
    """Modules with code (a NAME); the data-only descriptor files are left out."""
    return (m for m in _modules() if hasattr(m, "NAME"))


def plugins() -> list:
    """Modules that can enrich a graph themselves, in pipeline order (priority, then name)."""
    return _ordered(m for m in _named() if hasattr(m, "enrich"))


def patterns() -> list:
    """Modules that only carry language patterns; the enrichers call into them."""
    return _ordered(m for m in _named() if not hasattr(m, "enrich"))


def describe() -> dict[str, dict]:
    """What each module claims and contributes — for `ki status` and for the dashboard."""
    return {m.NAME: {"extensions": list(m.EXTENSIONS),
                     "role": "plugin" if hasattr(m, "enrich") else "patterns",
                     **getattr(m, "CONTRIBUTES", {})}
            for m in _ordered(_named())}
