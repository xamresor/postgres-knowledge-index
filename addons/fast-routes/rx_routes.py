"""graph_routes on rustworkx (add-on `fast-routes`, Knowledge Index, BSL 1.1, addons/LICENSE).

The same Dijkstra as bin/routes.py with a Rust core: 2-3x faster there (measured 2026-11-19). bin/routes.py
loads this file in the graph worker when the server names it in KI_ROUTE_ENGINE. rustworkx comes from
graphify's environment (`ki addon install fast-routes`); without it the core's networkx answers.
"""
from __future__ import annotations

try:
    import rustworkx as rx
except ImportError:  # pragma: no cover - depends on the environment
    rx = None


def usable() -> bool:
    return rx is not None


def prepare(g):
    """The weighted networkx graph as a rustworkx graph: (graph, index of node id). Edge payload = the price."""
    rg = rx.PyGraph(multigraph=False)
    index = {n: rg.add_node(n) for n in g.nodes}
    for a, b, d in g.edges(data=True):
        rg.add_edge(index[a], index[b], d["w"])
    return rg, index


def cheapest(handle, s: str, t: str, extra: dict) -> list[str] | None:
    """The cheapest path with the edge prices multiplied by `extra`; None when there is none."""
    rg, index = handle
    changed = []
    for (a, b), factor in extra.items():  # apply this request's penalties, undo them after
        for eid in rg.edge_indices_from_endpoints(index[a], index[b]):
            changed.append((eid, rg.get_edge_data_by_index(eid)))
            rg.update_edge_by_index(eid, changed[-1][1] * factor)
    try:
        paths = rx.dijkstra_shortest_paths(rg, index[s], target=index[t], weight_fn=float)
        return [rg[i] for i in paths[index[t]]] if index[t] in paths else None
    finally:
        for eid, w in changed:
            rg.update_edge_by_index(eid, w)
