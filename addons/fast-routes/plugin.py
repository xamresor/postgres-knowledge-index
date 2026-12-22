"""fast-routes: graph_routes on rustworkx, 2-3x faster (Knowledge Index, BSL 1.1).

The server names rx_routes.py to the graph worker (bin/plugins.py ROUTE_ENGINE, bin/routes.py); a switch
takes effect after a restart, when the worker starts.
"""
from __future__ import annotations

NAME = "fast-routes"
BSL = True                    # paid add-on: needs a license or a personal-use declaration (bin/license.py)
DESCRIPTION = "graph_routes on rustworkx, 2-3x faster (needs graphify via uv or pipx)"
STATUS = "stable"
WHY = "Since before 0.16.0, unchanged since 0.17.0: the same paths, 2-3x faster than networkx."
TOOLS: list = []
ROUTE_ENGINE = "rx_routes.py"


def call(name, args, allowed, core):  # no tools of its own
    raise ValueError(f"fast-routes has no tool {name}")
