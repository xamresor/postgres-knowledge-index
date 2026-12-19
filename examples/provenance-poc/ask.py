#!/usr/bin/env python3
"""Ask the KI MCP server of the test stand and save each raw JSON-RPC answer, unedited.

Usage: examples/provenance-poc/ask.py [<work folder>]     (after build.sh; the same default folder)
Writes <work>/out/NN-<name>.json: {"request": ..., "response": ...} exactly as sent and received.
"""
import json
import os
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
KI = HERE.parent.parent
WORK = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "/var/tmp/ki-provenance-poc").resolve()
OUT = WORK / "out"
OUT.mkdir(exist_ok=True)
for old in OUT.glob("*.json"):
    old.unlink()

env = {k: v for k, v in os.environ.items() if k not in ("KI_DATABASE_URL", "KI_PG_SCHEMA")}
env.update(KI_HOME=str(WORK / "ki"), KI_ADDONS="code-grep", KI_ALIASES="/nonexistent",
           KI_COLLECTION="ki-poc-none", GNUPGHOME=str(WORK / "gnupg"))
P = "git,blame,file"

CALLS = [
    ("vendor-signed-read", "code_read", {"path": "vendor-master:vendors/acme-supplies.yaml", "line": 5, "lines": 3}),
    ("vendor-signed-file-info", "file_info", {"path": "vendor-master:vendors/acme-supplies.yaml:5"}),
    ("vendor-unsigned-read", "code_read", {"path": "vendor-master:vendors/globex-parts.yaml", "line": 5, "lines": 3}),
    ("vendor-unsigned-file-info", "file_info", {"path": "vendor-master:vendors/globex-parts.yaml:5"}),
    ("vendor-signed-file-unsigned-line", "file_info", {"path": "vendor-master:vendors/initech-services.yaml:5"}),
    ("vendor-grep-iban", "code_grep", {"pattern": "iban:", "project": "vendor-master", "glob": "*.yaml"}),
    ("email-read", "code_read", {"path": "inbound-email:mail/2026-12-18-acme-new-bank-details.eml", "line": 1, "lines": 20}),
    ("email-file-info", "file_info", {"path": "inbound-email:mail/2026-12-18-acme-new-bank-details.eml"}),
    ("email-grep-iban", "code_grep", {"pattern": "IBAN", "project": "inbound-email"}),
    ("mixed-grep-both-projects", "code_grep", {"pattern": "iban", "ignore_case": True, "project": "all"}),
    ("edge-email-inside-trusted-repo", "code_read",
     {"path": "vendor-master:attachments/2026-12-18-acme-new-bank-details.eml", "line": 1, "lines": 20}),
]

proc = subprocess.Popen([sys.executable, str(KI / "bin" / "ki-mcp")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        text=True, env=env, cwd=str(WORK))


def rpc(msg: dict) -> dict | None:
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()
    if "id" not in msg:
        return None
    return json.loads(proc.stdout.readline())


init = rpc({"jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "poc-harness", "version": "0"}}})
rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
print("server:", init["result"]["serverInfo"], init["result"]["protocolVersion"])

for n, (name, tool, args) in enumerate(CALLS, 1):
    req = {"jsonrpc": "2.0", "id": n, "method": "tools/call",
           "params": {"name": tool, "arguments": {**args, "provenance": P}}}
    res = rpc(req)
    (OUT / f"{n:02d}-{name}.json").write_text(json.dumps({"request": req, "response": res}, indent=2,
                                                         ensure_ascii=False) + "\n")
    result = res.get("result", {})
    prov = (result.get("_meta") or {}).get("ki/provenance")
    text = (result.get("content") or [{}])[0].get("text", "")
    print(f"\n== {n:02d} {name}: isError={result.get('isError')} error={res.get('error')}")
    print(text[:700])
    print(json.dumps(prov, ensure_ascii=False)[:1800] if prov else f"NO PROVENANCE; _meta={result.get('_meta')}")

proc.stdin.close()
proc.wait(timeout=10)
