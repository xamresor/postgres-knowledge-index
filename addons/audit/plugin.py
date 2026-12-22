"""audit: the Audit tab of the admin pages, with sign-ins, admin actions and every tool call with its user
and argument, and their export to a SIEM (Knowledge Index, BSL 1.1).

The core passes every event (on_event) and every counted tool call (on_call) to the plugin (bin/plugins.py);
the tab is a plugin page. audit.py has the rows, siem.py the export (syslog, HTTP, stdout).
"""
from __future__ import annotations

import os
import sys

NAME = "audit"
BSL = True                    # paid add-on: needs a license or a personal-use declaration (bin/license.py)
DESCRIPTION = "/admin/audit: sign-ins, admin actions and every tool call with user and argument; SIEM export"
STATUS = "stable"
WHY = "Since before 0.16.0, the SIEM export since 0.19.0; unchanged since 0.21.0. It changes no answer."
TOOLS: list = []
TABS = [("Audit", "/audit", "admin", "Usage")]   # after the Usage tab
HERE = os.path.dirname(os.path.abspath(__file__))


def _impl():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import audit
    return audit


def _siem():
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import siem
    return siem


def call(name, args, allowed, core):  # no tools of its own
    raise ValueError(f"audit has no tool {name}")


def on_event(store, user: str, action: str, detail: str = "") -> None:
    _impl().record(store, user, action, detail)
    _siem().event(store, user, action, detail)


def on_call(store, call: dict) -> None:
    """A counted tool call: only queued for the SIEM sinks (the row itself is the core's)."""
    _siem().call(store, call)


def metrics() -> list[tuple]:
    return _siem().metrics()


def page(req: dict, core):
    if req["path"].rstrip("/") != "/audit" or req["method"] != "GET":
        return 404, "KI admin · audit", "<main><section>Not found.</section></main>"
    return _impl().page(req["base"], req.get("usage"), req.get("query") or {})
