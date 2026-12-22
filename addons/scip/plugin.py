"""scip: precise calls, references and implements edges from SCIP indexes (Knowledge Index, BSL 1.1).

`ki update` runs link_graph on the graph being built, after the data-layer links and before the
typed-call linker (bin/plugins.py, link_scip.py has the details). The coverage report of the core reads
which files an index covers by itself (bin/scip_index.py).
"""
from __future__ import annotations

import os
import sys

NAME = "scip"
BSL = True                    # paid add-on: needs a license or a personal-use declaration (bin/license.py)
DESCRIPTION = ("ki update adds precise calls and references edges from SCIP indexes (needs a SCIP indexer "
               "or a ready index.scip)")
STATUS = "stable"
WHY = ("Since before 0.16.0. On one Laravel API 10 of 10 checked edges were real; `scip-php` still missed calls "
       "to Eloquent model methods.")
TOOLS: list = []
HERE = os.path.dirname(os.path.abspath(__file__))


def _impl():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import link_scip
    return link_scip


def call(name, args, allowed, core):  # no tools of its own
    raise ValueError(f"scip has no tool {name}")


def link_graph(graph_path: str, repos_dir: str, specs: list[str]) -> None:
    _impl().main([graph_path, repos_dir, *specs])


def build_inputs(specs: list[str]) -> list[str]:
    return _impl().build_inputs(specs)


def missing() -> str | None:
    """No indexer on the PATH: only ready index files are read."""
    import shutil
    import lang
    tools = [ix for _, ix in lang.scip_indexers()]
    if not any((ix.env and os.environ.get(ix.env, "").strip()) or shutil.which(ix.command[0]) for ix in tools):
        return (f"no SCIP indexer on the PATH ({', '.join(ix.command[0] for ix in tools)}): "
                "only ready index files are read")
    return None
