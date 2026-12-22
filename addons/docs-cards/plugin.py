"""docs-cards: an index card per document, filled once by the owner's model, filtered as a table (BSL 1.1).

A cheap model reads each document once and fills the fields and the checklist that the project's schema
file names (cards_schema.py), each value with its line and a verbatim quote, checked by script against
the text (cards_build.py). The tool `docs_filter` then answers "every contract under English law with a
source code escrow clause" as a complete list (cards_query.py). The tool `docs_scan` does the same for a
topic no schema names: it finds candidates wide (vectors, regular expressions), has the model judge each
candidate document, and keeps the verdicts (cards_scan.py). Postgres only.

The quotes are document text: the add-on is off by default, and `ki update` with it off empties its
tables (bin/pg_docs.py `sync_stage`). The model is the owner's (KI_CARDS_CMD or KI_CARDS_URL): this
add-on calls no service of its own.
"""
from __future__ import annotations

import os
import sys

NAME = "docs-cards"
BSL = True                    # paid add-on: needs a license or a personal-use declaration (bin/license.py)
DESCRIPTION = ("docs_filter: documents by the fields and checklist of their index cards (a model fills one card "
               "per document from cards/<project>.toml; Postgres); docs_scan: every document on a topic the "
               "cards do not name, judged document by document by the model")
INSTRUCTIONS = ("every document with some property (a party, a law, a date range, a kind of clause), as a "
                "complete list -> docs_filter (first call without `where` shows what can be filtered); a kind of "
                "clause the cards do not name -> docs_scan (a long pass: call again for its progress); ")
LEDGER = True                 # its tool reports every document it names into the provenance ledger
# which content the tool answers for, and its phrase in a documents text (bin/surface.py reads it)
CONTENT = {"docs_filter": (frozenset({"docs"}), "every document with a given fact or clause, by its index card "
                                              "-> docs_filter (without `where` it lists what can be filtered)"),
           "docs_scan": (frozenset({"docs"}), "every document with a kind of clause no card field names, each "
                                            "one judged by a model -> docs_scan (long: call again for the result)")}
HERE = os.path.dirname(os.path.abspath(__file__))

_FILTER = {"type": "object", "description":
           "{\"field\": name, \"op\": \"eq|contains|in|gt|gte|lt|lte|exists|missing\", \"value\": ...} | "
           "{\"check\": name} | {\"check\": name, \"present\": false} | {\"all\": [...]} | {\"any\": [...]} | "
           "{\"not\": {...}}"}

TOOLS = [
    {"name": "docs_filter",
     "description": "Every document whose index card matches a filter, as a complete list: how many match "
                    "first, then each document's path and the matched values with their line and quote. A "
                    "card was filled once per document by a model from the project's schema (fields such as "
                    "parties, dates, governing law; a checklist of clause kinds). Call it without `where` "
                    "first: it lists the fields and checklist items and how many documents have each. "
                    "Combine conditions with all / any / not. A card value is a lead: confirm it in the "
                    "document (docs_get) before you state it. The answer says how many documents have no "
                    "card yet; find those with search.",
     "inputSchema": {"type": "object", "properties": {
         "where": _FILTER,
         "show": {"type": "array", "items": {"type": "string"},
                  "description": "more fields or checklist items to print for each document"},
         "verified_only": {"type": "boolean",
                           "description": "only values whose quote was found in the text (default false)"},
         "project": {"type": "string", "description": "project name(s), comma-separated, or 'all'"}}}},
    {"name": "docs_scan",
     "description": "Every document that has a topic the index cards do not name (\"every contract with a most "
                    "favored nation clause\"), as a complete list: a search finds candidates wide (vectors for "
                    "the definition and the model's paraphrases of it, regular expressions), then a model reads "
                    "the found passages of each candidate and says yes / no / unsure with line and quote. The "
                    "answer counts first, lists every yes with its quote (unverified when the quote is not in "
                    "the text), and names every document it could not judge. A pass takes minutes: the call "
                    "answers within seconds with its progress; call again with the same topic for the result. "
                    "A topic asked again is answered from what was kept, without a new pass; a changed "
                    "document is judged again. Try dry_run first on a large collection: it counts candidates "
                    "and tokens.",
     "inputSchema": {"type": "object", "properties": {
         "topic": {"type": "string", "description": "a short name, e.g. 'most favored nation'"},
         "definition": {"type": "string", "description": "the topic in plain words, as a definition; needed on "
                                                        "the first call (a new one judges every document again)"},
         "hints": {"type": "array", "items": {"type": "string"},
                   "description": "regular expressions you expect in such a clause (ripgrep syntax)"},
         "all_documents": {"type": "boolean", "description": "judge every document, read whole (costly; for "
                                                             "a small collection)"},
         "dry_run": {"type": "boolean", "description": "count the candidates and the tokens, judge nothing"},
         "continue": {"type": "boolean", "description": "after a pass a limit stopped: judge what is left"},
         "cancel": {"type": "boolean", "description": "stop the running pass"},
         "show_no": {"type": "boolean", "description": "list the documents judged no too"},
         "path": {"type": "string", "description": "only this folder (or a glob)"},
         "project": {"type": "string", "description": "project name(s), comma-separated, or 'all'"}},
         "required": ["topic"]}},
]


def _mods():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import cards_build
    import cards_query
    return cards_build, cards_query


def call(name, args, allowed, core):
    if name not in ("docs_filter", "docs_scan"):
        raise ValueError(f"docs-cards has no tool {name}")
    import pg_backend
    if not pg_backend.on():
        raise core.ToolError(f"{name} works in Postgres mode only (KI_DATABASE_URL)")
    _b, q = _mods()
    projects, _label, _auto = core.scope_projects(args, allowed)
    names = sorted(projects if projects is not None else
                   (core.PROJECTS if allowed is None else set(core.PROJECTS) & set(allowed)))
    names = [n for n in names if n in core.DOC_PROJECTS]
    coll_of = {n: f"{core.COLLECTION}-{n}" for n in names}

    def note(coll, path, lines):
        project = coll[len(core.COLLECTION) + 1:]
        for line in (lines or [None]):
            core.note_source(project, path, line, "doc", coll)

    if name == "docs_scan":
        import cards_scan
        import pg
        key = pg_backend._key()
        db = pg.connect(*key)
        db.autocommit = True          # each statement and each `with db.transaction()` commits on its own
        try:
            return cards_scan.run(db, args, core, names, allowed, note, key)
        except cards_scan.ScanError as e:
            raise core.ToolError(f"docs_scan: {e}") from e
        finally:
            db.rollback()
            db.close()
    try:
        with pg_backend.conn() as db:
            return q.run(db, args, names, coll_of, note)
    except q.FilterError as e:
        raise core.ToolError(f"docs_filter: {e}") from e


def build(core):
    """`ki build` / `ki update`: fill the cards that are missing or old (after the docs sync)."""
    import pg_backend
    if not pg_backend.on():
        sys.stderr.write("ki: docs-cards works in Postgres mode only; no card is made\n")
        return
    import pg
    b, _q = _mods()
    db = pg.connect()
    try:
        b.build(db, log=print)
    finally:
        db.close()


def missing():
    b, _q = _mods()
    import cards_schema
    if b.model_from_env() is None:
        return "no model: set KI_CARDS_CMD, or KI_CARDS_URL and KI_CARDS_MODEL"
    if not cards_schema.all_schemas():
        return f"no schema file in {cards_schema.folder()} (<project>.toml)"
    return None
