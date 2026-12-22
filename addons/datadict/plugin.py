"""datadict: the meaning of each table, from a hand-written file per project (Knowledge Index, BSL 1.1).

The core asks it through three hooks (bin/plugins.py): `search` (its code half) gets a "Data dictionary"
block, `graph_explain` of a table shows its meaning and reads a business term as the table it names, and
`problems` gets the mistakes of the files. datadict.py has the file format and the rules.
"""
from __future__ import annotations

import os
import sys

NAME = "datadict"
BSL = True                    # paid add-on: needs a license or a personal-use declaration (bin/license.py)
DESCRIPTION = ("data dictionary: the meaning of each table (term, grain, summable columns) from "
               "datadict/<project>.toml, in search, graph_explain and problems")
STATUS = "experimental"
WHY = ("The matching of names changed in 0.23.1 (letters of any script, accents). Its effect on answers is not "
       "measured.")
TOOLS: list = []
INSTRUCTIONS = ("which table holds some data -> search (its data dictionary block names the table, grain and "
                "the columns that may be summed); ")
HERE = os.path.dirname(os.path.abspath(__file__))


def _dd():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import datadict
    return datadict


def call(name, args, allowed, core):  # no tools of its own
    raise ValueError(f"datadict has no tool {name}")


def _scope(args: dict, allowed: set[str] | None) -> set[str] | None:
    """Whose data dictionaries a call reads: the named projects, else every project the caller may
    see (a dictionary is small, so a session's own scope is not narrowed further)."""
    want = (args.get("project") or "").strip()
    if want and want.lower() != "all":
        names = {n.strip() for n in want.split(",") if n.strip()}
        return names if allowed is None else names & allowed
    return allowed


def question(part: str, args: dict, allowed, core):
    """graph_explain: a business term that names no node is read as the table it stands for."""
    if part != "graph_explain":
        return args, ""
    dd = _dd()
    book = dd.entries(_scope(args, allowed))
    symbol = args["symbol"]
    low = symbol.strip().lower()
    # Only the nodes the caller may see decide: a node of a hidden project must not change the answer.
    if book and not any(r[0].lower() == low and (allowed is None or r[2] in allowed)
                        for r in core.labels(core.GRAPH)):
        tables = dd.term_tables(symbol, book)
        if len(tables) == 1:
            return {**args, "symbol": tables[0]}, f"[data dictionary: {symbol!r} is the table {tables[0]}]\n\n"
        if tables:
            return args, f"[data dictionary: {symbol!r} names several tables: {', '.join(tables)}; ask for one]\n\n"
    return args, ""


def answer(part: str, args: dict, allowed, out: str, core) -> str:
    dd = _dd()
    if part == "search_code":
        return dd.with_search(out, args["q"], dd.entries(_scope(args, allowed)))
    if part == "graph_explain":
        return dd.with_explain(out, dd.entries(_scope(args, allowed)))
    return out


def problems(allowed, core) -> list[dict]:
    return _dd().problems(core._graph_arg(), allowed, set(core.PROJECTS))
