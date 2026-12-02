#!/usr/bin/env python3
"""Hook that makes the `ki` Code Knowledge Base the first search tool of a session.

Copy this into `.claude/hooks/` and wire it in `.claude/settings.json` for `PostToolUse` (soft mode, the
default) and `PreToolUse` (hard mode) with the matcher `Grep|Glob|Agent|Task` (see docs/install.md,
"Make ki the first search tool"). One script serves both events; each mode acts on its own event only.

Why it exists: a rule in CLAUDE.md and a reminder are advice, and an agent that judges a search
"trivial" goes to Grep anyway. While the session has not called a `ki` tool:
  * soft (default): the search runs, and its result carries a note that names the ki tool to use. An
    agent often sends ki and Grep in one turn; a refusal then cost a wasted call (29 in 54 runs of the
    2026-12-01 bench), a note costs nothing.
  * hard (`KI_GUARD=hard`): the search is refused until the first ki call.
After one ki call, also a failed one, it does nothing.

It lets through, always:
  * a call that is not a search: Grep in one known file, Glob without a wildcard, an agent that is not
    a search agent (extend `SEARCH_AGENTS`);
  * every call inside a sub-agent (the Agent call that started it was already checked);
  * a session where the `ki` server is not connected, so the agent cannot get stuck;
  * a folder outside `KI_GUARD_PATHS`, when that variable is set;
  * any error of its own (it fails open and exits 0).

How it knows that ki was used: it reads the session transcript (JSON lines) and counts only an
assistant block `{"type": "tool_use", "name": "mcp__ki__..."}`. A plain text match is wrong: Claude Code
writes the names of the deferred tools into the transcript at the start of every session.

Not covered: `grep`, `rg` and `find` through the Bash tool.

Environment:
  KI_GUARD=soft|hard|off  soft (default): a note after the search; hard: refuse the search; off: nothing
  KI_GUARD_SERVER=name  the name of the MCP server (default `ki`, tools `mcp__ki__*`; the old name `kb`,
                        tools `mcp__kb__*`, counts too, unless a name is given)
  KI_GUARD_PATHS=a:b    guard only sessions that run under one of these folders (default: everywhere)
The old names KB_GUARD, KB_GUARD_SERVER and KB_GUARD_PATHS are still read (KI_* wins).
"""

import json
import os
import sys



def _env(name: str) -> str:
    """KI_<name>, else the old KB_<name>."""
    return os.environ.get("KI_" + name) or os.environ.get("KB_" + name) or ""


# The server is `ki`; before the rename it was `kb`, and a session that still has that entry works as before.
SERVERS = (_env("GUARD_SERVER"),) if _env("GUARD_SERVER") else ("ki", "kb")
SERVER = SERVERS[0]
PREFIXES = tuple(f"mcp__{name}__" for name in SERVERS)
PREFIX = PREFIXES[0]

# Sub-agent types that search the code. Lower case. No type means general-purpose.
SEARCH_AGENTS = {"", "explore", "general-purpose", "plan"}

REASON = (
    f"ki first: this session has not asked the `{SERVER}` Code Knowledge Base yet. Start the search with a "
    f"{PREFIX}* tool that fits the question: graph_affected for who calls X or what breaks, contracts_search for an "
    "endpoint, graph_explain for a symbol, search for how something works; code_grep only for exact text (a field "
    "name, a config key), never to find callers. If these tools are deferred, load them with the tool search first. After one "
    "ki call, also a failed one, Grep, Glob and search sub-agents work again. If you already know the file, "
    "read it or grep that one file."
)


def is_search(tool: str, tool_input: dict, cwd: str) -> bool:
    """True when the call looks for something whose file is not known yet."""
    if tool == "Grep":
        path = str(tool_input.get("path") or "")
        return not (path and os.path.isfile(os.path.join(cwd, path)))
    if tool == "Glob":
        return any(ch in str(tool_input.get("pattern") or "") for ch in "*?[{")
    if tool in ("Agent", "Task"):
        return str(tool_input.get("subagent_type") or "").lower() in SEARCH_AGENTS
    return False


def transcript_state(path: str) -> tuple[bool, bool]:
    """(the ki tools are listed in the session, a ki tool was called)."""
    listed = False
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not any(p in line for p in PREFIXES):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("type") == "assistant":
                content = (row.get("message") or {}).get("content")
                for block in content if isinstance(content, list) else []:
                    if (isinstance(block, dict) and block.get("type") == "tool_use"
                            and str(block.get("name") or "").startswith(PREFIXES)):
                        return True, True
            elif row.get("type") == "attachment":
                attachment = row.get("attachment") or {}
                if attachment.get("type") == "deferred_tools_delta" and any(
                        str(name).startswith(PREFIXES) for name in attachment.get("addedLines") or []):
                    listed = True
    return listed, False


def _servers(path: str) -> list[dict]:
    """Every `mcpServers` object of one Claude Code config file: its own and the ones per project."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    found = [data.get("mcpServers")]
    projects = data.get("projects")
    if isinstance(projects, dict):
        found += [p.get("mcpServers") for p in projects.values() if isinstance(p, dict)]
    return [s for s in found if isinstance(s, dict)]


def configured(cwd: str) -> bool:
    """True when a config file names the server: `.mcp.json` of the folder or a parent, or `~/.claude.json`.
    Covers a session that lists its tools in full, so the transcript has no deferred list."""
    files = [os.path.join(os.path.expanduser("~"), ".claude.json")]
    folder = os.path.abspath(cwd)
    while True:
        files.append(os.path.join(folder, ".mcp.json"))
        parent = os.path.dirname(folder)
        if parent == folder:
            break
        folder = parent
    return any(name in servers for path in files for servers in _servers(path) for name in SERVERS)


def guarded(cwd: str) -> bool:
    paths = [p for p in _env("GUARD_PATHS").split(os.pathsep) if p]
    if not paths:
        return True
    here = os.path.abspath(cwd)
    return any(here == os.path.abspath(p) or here.startswith(os.path.abspath(p).rstrip(os.sep) + os.sep)
               for p in paths)


def mode() -> str:
    """soft (default), hard, or off."""
    m = _env("GUARD").lower()
    if m in ("off", "0", "false", "no"):
        return "off"
    if m in ("hard", "on", "deny", "1", "true", "yes"):
        return "hard"
    return "soft"


NOTE = (f"Note from the ki guard: this session has not asked the `{SERVER}` Code Knowledge Base yet. For the next "
        "search pick the ki tool by the question: graph_affected for who calls X or what breaks, contracts_search "
        "for an endpoint (plain words work), graph_explain for a symbol, search for how something works. Its "
        "answers give file:line with the code line, so they need no grep to confirm.")


def refuses(payload: dict) -> bool:
    """Is this a search that the guard acts on (the session has not used ki yet)?"""
    if mode() == "off":
        return False
    if payload.get("agent_id"):
        return False
    cwd = str(payload.get("cwd") or os.getcwd())
    tool_input = payload.get("tool_input")
    if not is_search(str(payload.get("tool_name") or ""), tool_input if isinstance(tool_input, dict) else {}, cwd):
        return False
    if not guarded(cwd):
        return False
    listed, used = transcript_state(str(payload.get("transcript_path") or ""))
    if used:
        return False
    return listed or configured(cwd)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        refuse = isinstance(payload, dict) and refuses(payload)
    except Exception:
        return 0
    if not refuse:
        return 0
    event = str(payload.get("hook_event_name") or "PreToolUse")
    if mode() == "hard" and event == "PreToolUse":
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": REASON,
        }}))
    elif mode() == "soft" and event == "PostToolUse":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": NOTE}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
