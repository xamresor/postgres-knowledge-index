"""metrics: GET /metrics in the Prometheus format, for Prometheus, Grafana or PMM (Knowledge Index, BSL 1.1).

The KI server asks this plugin for the route (bin/plugins.py ROUTES and http); metrics.py renders the page
and decides who may read it (loopback, or KI_METRICS_TOKEN).
"""
from __future__ import annotations

import os
import sys

NAME = "metrics"
BSL = True                    # paid add-on: needs a license or a personal-use declaration (bin/license.py)
DESCRIPTION = "GET /metrics for Prometheus, Grafana or PMM"
STATUS = "stable"
WHY = "Since before 0.16.0, unchanged since 0.21.0. It changes no answer."
TOOLS: list = []
ROUTES = ["/metrics"]
HERE = os.path.dirname(os.path.abspath(__file__))


def _impl():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import metrics
    return metrics


def call(name, args, allowed, core):  # no tools of its own
    raise ValueError(f"metrics has no tool {name}")


def http(req: dict, core):
    """GET /metrics -> (status, headers, body). A request from elsewhere than loopback needs the token."""
    if req["method"] != "GET":
        return None
    metrics = _impl()
    if not metrics.allowed(req["ip"], req["headers"]):
        return 401, {"WWW-Authenticate": 'Basic realm="ki"'}, {"error": "metrics need KI_METRICS_TOKEN"}
    data = metrics.render(req.get("usage"), req.get("oauth")).encode()
    return 200, {"Content-Type": "text/plain; version=0.0.4; charset=utf-8"}, data
