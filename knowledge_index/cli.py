"""Console entry points for an installed copy.

Each function locates the shipped script and hands the process over to it with `os.execv`, so:

  * there is **one implementation** (the script) rather than a packaged fork of it;
  * signals, exit codes, stdin/stdout stay exactly as they are — which matters for `ki-mcp`, whose
    whole protocol is a stdio pipe, and for `ki-api`, which must die on Ctrl-C.

`bin/` is added to `PYTHONPATH` before handing over, because the scripts import their siblings
(`ki_core`, `graph`, `paths`) the way a directly executed script does.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "bin"

# The old KB_* names still work: a KB_X with no KI_X becomes KI_X. The scripts handed over to inherit it
# (bin/ki_env.py does the same for a script run on its own).
for _name in [n for n in os.environ if n.startswith("KB_")]:
    os.environ.setdefault("KI_" + _name[3:], os.environ[_name])


def _exec(script: str) -> None:
    target = BIN / script
    if not target.is_file():
        sys.exit(f"knowledge-index: missing shipped script {target} (broken installation?)")
    env_path = os.environ.get("PYTHONPATH", "")
    os.environ["PYTHONPATH"] = f"{BIN}{os.pathsep}{env_path}" if env_path else str(BIN)
    argv = [str(target), *sys.argv[1:]]
    try:
        os.execv(str(target), argv)
    except OSError as exc:  # not executable (e.g. a wheel stripped the bit) — run it explicitly
        interpreter = sys.executable if script.endswith(".py") or _is_python(target) else "/bin/bash"
        os.execv(interpreter, [interpreter, str(target), *sys.argv[1:]])
        raise SystemExit(f"knowledge-index: cannot run {target}: {exc}")


def _is_python(path: Path) -> bool:
    try:
        return path.read_bytes()[:30].startswith(b"#!") and b"python" in path.read_bytes()[:30]
    except OSError:
        return False


def ki() -> None:
    """`ki` — build and inspect the index (bash: drives rsync, graphify and qmd)."""
    _exec("ki")


def ki_mcp() -> None:
    """`ki-mcp` — MCP server over stdio, for agents."""
    _exec("ki-mcp")


def ki_api() -> None:
    """`ki-api` — HTTP API, for scripts."""
    _exec("ki-api")


def ki_http() -> None:
    """`ki-http` — shared MCP server over HTTP for a team (off unless KI_SERVER=on)."""
    _exec("ki-http")


def ki_login() -> None:
    """`ki-login` — get a token for a shared KI server and write it into .mcp.json."""
    _exec("ki-login")



def ki_claude_setup() -> None:
    """`ki-claude-setup` — write the zip with the skills, the hooks and install.py for Claude Code."""
    _exec("ki-claude-setup")


def ki_refresh() -> None:
    """`ki-refresh` — rebuild when an indexed checkout has a new HEAD (for cron)."""
    _exec("ki-refresh")


def ki_install() -> None:
    """`ki-install` — first-run setup: requirements, config, the MCP snippet."""
    _exec("install")


def ki_extract() -> None:
    """`ki-extract` — turn a non-markdown document into markdown (one plugin per format)."""
    _exec("extract")
