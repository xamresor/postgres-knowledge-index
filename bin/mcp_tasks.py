#!/usr/bin/env python3
"""A long tool call as an MCP task (extension `io.modelcontextprotocol/tasks`, MCP 2026-07-28).

Why this module exists
----------------------
A tool call of several minutes holds one request open, and a client or a proxy with its own time limit cuts
it. With this extension the call returns a handle at once; the client asks for the state with short requests
(`tasks/get`) until the result is there. The specification: `specification/2026-07-28/tasks.md` of the
repository `modelcontextprotocol/ext-tasks`.

  * The client says in the `_meta` of EACH request that it knows the extension (`declared`). A request that
    does not say so is answered as before.
  * The server decides whether a call becomes a task. Here: a tool that its plugin names in `TASKS`, and only
    when there is something to wait for. Every other call gets its plain result.
  * `tasks/get`, `tasks/cancel` and `tasks/update` need the capability too (-32021 without it). An unknown, an
    expired and another caller's task get the same error (-32602).

This module owns the protocol, the id and the access check. The work and its state are the plugin's, in its own
tables (the contract is in bin/plugins.py). The id is 256 random bits; the plugin gets and stores only its
SHA-256. The result is made when it is asked for, by the same tool call with the rights the caller has then, so
the server keeps no answer text.

Not here, because the specification leaves it to the server: `notifications/tasks` (this server has no
`subscriptions/listen`). `input_required` and `failed` never occur: no tool asks for input, and the end of a
tool call, an error too, is a tool result, which is `completed`.
"""
from __future__ import annotations

import hashlib
import secrets
import sys
import time
from datetime import datetime, timezone

import ki_core

EXT = "io.modelcontextprotocol/tasks"
CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities"
METHODS = ("tasks/get", "tasks/update", "tasks/cancel")
MISSING_CAPABILITY = -32021
TTL = 24 * 3600.0          # seconds a handle works after its creation
POLL_MS = 5000             # how often a client should ask: the pass writes its progress every 5 seconds
UNKNOWN = "no such task: the id is unknown, expired or not yours"


class Task:
    """One tool call that may become a task (ki_core.TASK while the call runs). A tool that goes on after
    its answer stores `key` with its work and sets `made`. With `record` set, the call is the reading of the
    result of a finished task: the tool answers from that work and starts nothing."""

    def __init__(self, args: dict | None = None, who: str | None = None, record: dict | None = None):
        self.id = secrets.token_urlsafe(32)
        self.key = _key(self.id)
        self.args, self.who, self.record = dict(args or {}), who, record
        self.ttl = TTL
        self.made = False


def _key(task_id: str) -> str:
    return hashlib.sha256(task_id.encode("utf-8", "surrogatepass")).hexdigest()


def _plugins(running: bool = False) -> list:
    """The plugins with a tool that can be a task, when the setting `mcp_tasks` is on. `running`: also those whose
    add-on is off now. The switch starts no new work, but a task that runs can still be watched and cancelled."""
    import tuning  # noqa: PLC0415
    if tuning.value("mcp_tasks") != "on":
        return []
    out: list = []
    for name, mod in list(ki_core.PLUGIN_TOOLS.items()):     # a copy: an add-on switched on meanwhile adds to it
        if name in (getattr(mod, "TASKS", None) or ()) and mod not in out \
                and not ki_core.switched_off(name) and (running or not ki_core.plugin_off(name)):
            out.append(mod)
    return out


def _off() -> str | None:
    """Why no tool here can be a task, when the owner switched the tools off that could; else None."""
    said = [ki_core.switched_off(name) for name, mod in list(ki_core.PLUGIN_TOOLS.items())
            if name in (getattr(mod, "TASKS", None) or ())]
    return next(filter(None, said), None)


def declared(params) -> bool:
    """Did this request name the extension? Only the request itself counts, never an earlier one."""
    at = params
    for step in ("_meta", CLIENT_CAPS, "extensions", EXT):
        at = at.get(step) if isinstance(at, dict) else None
    return isinstance(at, dict)


def _result(mid, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code: int, message: str, data: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message, **({"data": data} if data else {})}}


def _stamp(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _find(mods: list, key: str, allowed: set[str] | None, who: str | None, cancel: bool = False) -> dict | None:
    """The state of a task of this caller, or None. The caller must be the one that started it and must
    still see every project the task works on."""
    for mod in mods:
        state = mod.task(key, ki_core)
        if state is None:
            continue
        known = set(ki_core.PROJECTS) if allowed is None else set(allowed)
        if state["who"] != who or not state["projects"] or not set(state["projects"]) <= known \
                or time.time() - state["created"].timestamp() >= TTL:
            return None
        return mod.task(key, ki_core, cancel=True) if cancel else state
    return None


def _shown(task_id: str, state: dict) -> dict:
    return {"taskId": task_id, "status": state["status"], "statusMessage": state["message"],
            "createdAt": _stamp(state["created"]), "lastUpdatedAt": _stamp(max(state["created"], state["updated"])),
            "ttlMs": int(TTL * 1000), "pollIntervalMs": POLL_MS}


def answer(msg, allowed: set[str] | None, who: str | None, handle) -> dict | None:
    """One JSON-RPC message -> its answer, with tasks in front of `handle(msg)`, the server's own handler.
    `allowed` = the projects of the caller (None = every one), `who` = its name (None = a local server)."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "id" not in msg:
        return handle(msg)
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params")
    if method not in METHODS and method != "server/discover" and not (method == "tools/call" and declared(params)):
        return handle(msg)
    mods = _plugins(running=method in METHODS)
    if not mods:
        if method in METHODS and (off := _off()):
            return _error(mid, -32601, f"no tasks here: {off}")
        return handle(msg)
    if method == "server/discover":
        out = handle(msg)
        caps = out["result"]["capabilities"]
        caps["extensions"] = {**caps.get("extensions", {}), EXT: {}}
        return out
    if method == "tools/call":
        return _call(msg, mods, who, handle)
    if not declared(params):
        return _error(mid, MISSING_CAPABILITY, "Missing required client capability",
                      {"requiredCapabilities": {"extensions": {EXT: {}}}})
    task_id = params.get("taskId")
    state = _find(mods, _key(task_id), allowed, who, method == "tasks/cancel") if isinstance(task_id, str) else None
    if state is None:
        return _error(mid, -32602, UNKNOWN)
    if method != "tasks/get":      # tasks/update: no task asks for input, so every response in it is one to ignore
        return _result(mid, {"resultType": "complete"})
    out = {"resultType": "complete", **_shown(task_id, state)}
    if state["status"] == "completed":
        token = ki_core.TASK.set(Task(record=state["record"]))
        try:       # what the call itself would have returned
            got = handle({"jsonrpc": "2.0", "id": mid, "method": "tools/call",
                          "params": {"name": state["tool"], "arguments": dict(state["args"])}})
        finally:
            ki_core.TASK.reset(token)
        if "error" in got:
            out.update(status="failed", error=got["error"])
        else:
            out["result"] = got["result"]
    return _result(mid, out)


def _call(msg: dict, mods: list, who: str | None, handle) -> dict | None:
    params = msg["params"]
    name, args = params.get("name"), params.get("arguments")
    mod = ki_core.PLUGIN_TOOLS.get(name) if isinstance(name, str) else None
    if mod not in mods or name not in mod.TASKS or not isinstance(args, dict):
        return handle(msg)
    task = Task(args, who)
    token = ki_core.TASK.set(task)
    try:
        out = handle(msg)
    finally:
        ki_core.TASK.reset(token)
    if not task.made or "error" in out:
        return out
    state = mod.task(task.key, ki_core)
    if state is None:       # not kept: the plain answer of the call says how to go on
        sys.stderr.write(f"ki: the task of a {name} call was not stored\n")
        return out
    return _result(msg["id"], {"resultType": "task", **_shown(task.id, state)})
