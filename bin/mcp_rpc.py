#!/usr/bin/env python3
"""MCP JSON-RPC over HTTP, shared by bin/ki-http (the team server) and bin/ki_api.py (the local API).

One place decides what a message gets: a notification (no `id`) runs nothing and gets no answer, a
message without `"jsonrpc": "2.0"` is an invalid request, a fault inside a tool is an error answer of
that message, and a fault outside a tool is an internal error of that message. A batch has at most
MAX_BATCH messages, checked before anything runs, and its answers stop at MAX_RESPONSE bytes: the
messages after that get an error answer and do not run. So one request cannot make the server build a
reply of hundreds of megabytes (16 000 `tools/list` fit into a 750 KI body).
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import json
import sys
import time
from email.errors import MultipartInvariantViolationDefect, NoBoundaryInMultipartDefect, StartBoundaryNotFoundDefect
from http.server import ThreadingHTTPServer

import ki_core
import mcp_skills
import mcp_tasks

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_BATCH = 50                      # messages in one batch
MAX_RESPONSE = 16 * 1024 * 1024     # bytes of the answers of one batch

CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)


class QuietServer(ThreadingHTTPServer):
    """The HTTP server of ki-http and ki-api. A client that closes its connection before the answer is
    written (an agent that stopped, a browser tab that went away) is not a fault of the server: it gets
    one log line. Every other exception keeps the traceback of the standard library."""

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, CLIENT_GONE):
            host = client_address[0] if client_address else "?"
            sys.stderr.write(time.strftime("%Y-%m-%d %H:%M:%S ")
                             + f"{host} closed the connection before the answer ({type(exc).__name__})\n")
            sys.stderr.flush()
            return
        super().handle_error(request, client_address)


MALFORMED = "malformed header line"
# What the parser notes about the header of a multipart body: it gets the headers alone and misses the parts.
_NO_BODY_YET = (MultipartInvariantViolationDefect, NoBoundaryInMultipartDefect, StartBoundaryNotFoundDefect)


def headers_malformed(headers) -> bool:
    """Did the parser of the standard library (http.client.parse_headers) leave out a header line? At a line that is
    no header (no colon, a space before it) it notes a defect and takes the rest for a body; at an empty line made of
    bare carriage returns it does so without a defect. A Content-Length or a Host in that rest is not seen, while a
    proxy in front may have seen it. (`message/*` is refused too: its body is always parsed. No route takes one.)"""
    return bool(headers.get_payload()) or any(not isinstance(d, _NO_BODY_YET) for d in headers.defects)


def progress_token(params) -> str | int | None:
    """The progressToken of a request, when it has one of an allowed type."""
    meta = params.get("_meta") if isinstance(params, dict) else None
    token = meta.get("progressToken") if isinstance(meta, dict) else None
    return token if isinstance(token, (str, int)) and not isinstance(token, bool) else None


def rpc_result(mid, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def rpc_error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _log(msg: str) -> None:
    sys.stderr.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")


def handle_message(msg, *, call, instructions, extra_tools=(), extra_calls=None, on_call=None,
                   on_initialize=None, log=_log, provenance=None, tools=None, caller=None) -> dict | None:
    """One JSON-RPC message -> answer (None for a notification). Never raises.

    `call(name, args) -> text` runs a core tool (ToolError = an error answer). `instructions()` is the
    text of `initialize`. `extra_tools` are schemas besides the core's, answered by
    `extra_calls[name](args) -> text`. `on_call(name, args, ok, seconds)` counts a core tool call.
    `provenance(text, want, ledger) -> dict | None` (`want`: the call's argument `provenance`; `ledger`:
    what the tools of the call reported, ki_core.sources_ledger) names the sources of a core tool's answer for the result's `_meta`
    (ki_core.provenance with the caller's projects); without it the result carries none. `tools()` is the
    core tool list of the caller (ki_core.tools with the caller's projects); without it, every project's.
    `caller`: (its projects or None = every one, its name or None = local) for calls as tasks
    (bin/mcp_tasks.py); without it this server has no tasks."""
    def one(m) -> dict | None:
        return _handle(m, call, instructions, extra_tools, extra_calls or {}, on_call, on_initialize, log,
                       provenance, tools or ki_core.tools)
    try:
        return mcp_tasks.answer(msg, *caller, one) if caller else one(msg)
    except Exception as e:  # noqa: BLE001 — one bad message must not drop the connection
        log(f"rpc: internal error {type(e).__name__}: {str(e)[:200]}")
        if not isinstance(msg, dict) or "id" not in msg:
            return None
        return rpc_error(msg.get("id"), -32603, "internal error")


def _handle(msg, call, instructions, extra_tools, extra_calls, on_call, on_initialize, log,
            provenance=None, tools=None) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
    method, mid = msg.get("method"), msg.get("id")
    if "id" not in msg:
        # A notification gets no answer, and a request without an id is a notification: it never
        # starts a tool (notifications/initialized and any other).
        return None
    params = msg.get("params") or {}
    if method == "initialize":
        asked = params.get("protocolVersion") if isinstance(params, dict) else None
        proto = asked if asked in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        if on_initialize:
            on_initialize()
        return rpc_result(mid, {
            "protocolVersion": proto,
            "capabilities": {"tools": {}, **mcp_skills.capabilities()},
            "serverInfo": {"name": "ki", "version": ki_core.VERSION, "apiContract": ki_core.API_CONTRACT},
            "instructions": instructions()})
    if method == "server/discover":   # MCP 2026-07-28: what initialize says, without a session
        return rpc_result(mid, {
            "supportedVersions": ["2026-07-28", *SUPPORTED_PROTOCOLS],
            "capabilities": {"tools": {}, **mcp_skills.capabilities()},
            "serverInfo": {"name": "ki", "version": ki_core.VERSION, "apiContract": ki_core.API_CONTRACT},
            "instructions": instructions()})
    if method in ("skills/list", "skills/get", "resources/list", "resources/read"):
        try:
            return rpc_result(mid, mcp_skills.handle(method, params))
        except mcp_skills.SkillError as e:
            return rpc_error(mid, -32602, str(e))
    if method == "ping":
        return rpc_result(mid, {})
    if method == "tools/list":
        return rpc_result(mid, {"tools": [*(tools or ki_core.tools)(), *extra_tools]})
    if method == "tools/call":
        if not isinstance(params, dict):
            return rpc_error(mid, -32602, "params must be an object")
        name, args = params.get("name", ""), params.get("arguments") or {}
        if not isinstance(name, str):
            return rpc_error(mid, -32602, "name must be a string")
        if name in extra_calls:
            return rpc_result(mid, {"content": [{"type": "text", "text": extra_calls[name](args)}], "isError": False})
        if not ki_core.known_tool(name):
            return rpc_error(mid, -32602, f"unknown tool: {name}")
        if not isinstance(args, dict):
            return rpc_error(mid, -32602, "arguments must be an object")
        want = ki_core.provenance_want(name, args)   # read now: the call takes it out of the arguments
        t0 = time.monotonic()  # ki_core limits the processes at once (KI_MAX_*_JOBS, bounded wait)
        led, fault = None, None
        try:
            with ki_core.sources_ledger() as led:     # what the tools of this call read
                text, err = call(name, args), False
        except ki_core.ToolError as e:
            text, err, fault = f"(error: {e})", True, "bad-request"
        except Exception as e:  # noqa: BLE001 — a fault in a tool is an error answer, not a dropped socket
            log(f"call tool={name} failed: {type(e).__name__}: {str(e)[:200]}")
            text, err, fault = f"(error: the tool failed inside the server: {type(e).__name__})", True, "error"
        if on_call:
            on_call(name, args, not err, time.monotonic() - t0)
        result = {"content": [{"type": "text", "text": text}], "isError": err}
        if provenance and not err:
            result = ki_core.with_provenance(result, text, fn=provenance, want=want, ledger=led)
        # how the call ended when not with a plain answer, and a receipt when the server has a key
        return rpc_result(mid, ki_core.finish_result(result, name, text, fault))
    return rpc_error(mid, -32601, f"method not found: {method}")


def handle_payload(payload, one) -> tuple[int, dict | list | None]:
    """A parsed POST body -> (HTTP status, JSON body or None for 202). `one(msg)` answers one message."""
    if payload == []:
        return 400, rpc_error(None, -32600, "invalid request: an empty batch")
    if isinstance(payload, dict):
        answer = one(payload)
        if answer is not None and (answer.get("error") or {}).get("code") == mcp_tasks.MISSING_CAPABILITY:
            return 400, answer      # MCP 2026-07-28 names this status
        return (200, answer) if answer is not None else (202, None)
    if not isinstance(payload, list):
        return 400, rpc_error(None, -32600, "invalid request")
    if len(payload) > MAX_BATCH:
        return 400, rpc_error(None, -32600, f"invalid request: a batch has {MAX_BATCH} messages at most")
    answers, size = [], 0
    for msg in payload:
        if size > MAX_RESPONSE:   # the rest does not run; a request among it gets an error answer
            if not isinstance(msg, dict) or "id" in msg:
                answers.append(rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32000,
                                         "the answer is too large: send fewer messages in one batch"))
            continue
        answer = one(msg)
        if answer is not None:
            answers.append(answer)
            size += len(json.dumps(answer))
    return (200, answers) if answers else (202, None)
