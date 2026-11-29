#!/usr/bin/env bash
# The path of a new user, end to end, against a real image (make smoke).
#
# It does what docs/getting-started.md and docs/docker.md tell a new user to do:
#   1. a folder with compose.postgres.yml, a .env and config/ki.projects.toml, the demo shop as ./code;
#   2. docker compose up -d, then the first build (exec ki ki build);
#   3. the agent's calls over MCP at /mcp with the bearer token: repo_map, contracts_search,
#      graph_explain, search, connections (code_grep is an add-on, off by default: not called);
#   4. a new commit in a demo repository, ki update, and the change is in the answers;
#   5. docker compose down -v, also when a step fails.
#
# Settings (environment):
#   KI_SMOKE_IMAGE    the image (default ghcr.io/xamresor/postgres-knowledge-index:latest);
#                     a local build: docker build -t knowledge-index:local . && KI_SMOKE_IMAGE=knowledge-index:local
#   KI_SMOKE_PORT     the host port of the KI (default: a free port; never 8899 of a running stack)
#   KI_SMOKE_PROJECT  the compose project name (default ki-smoke-<pid>): its own containers, volumes, network
#   KI_SMOKE_KEEP=1   leave the stack and the folder in place for a look (prints how to remove them)
#   KI_SMOKE_TIMEOUT  seconds to wait for the stack and for each build (default 900)
#
# The stack publishes only the KI port, on 127.0.0.1; the database and the embedding server get no host
# port, so the run cannot collide with another stack. The first start downloads the embedding model
# (about 330 MB) into the run's own volume; down -v removes it.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
IMAGE="${KI_SMOKE_IMAGE:-ghcr.io/xamresor/postgres-knowledge-index:latest}"
PROJECT="${KI_SMOKE_PROJECT:-ki-smoke-$$}"
TIMEOUT="${KI_SMOKE_TIMEOUT:-900}"
PORT="${KI_SMOKE_PORT:-$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/ki-smoke.XXXXXX")"
STEP="setup"
FAILS=0

say()  { printf '\n== %s\n' "$*"; }
ok()   { printf '  ok   %s\n' "$*"; }
bad()  { printf '  FAIL %s\n' "$*"; FAILS=$((FAILS + 1)); }
dc()   { docker compose -p "$PROJECT" -f "$WORK/compose.postgres.yml" --env-file "$WORK/.env" "$@"; }

cleanup() {
  local rc=$?
  if [ "$rc" -ne 0 ] || [ "$FAILS" -ne 0 ]; then
    echo; echo "smoke: failed at step: $STEP"
    if [ -f "$WORK/compose.postgres.yml" ]; then
      echo "---- last log lines of the stack"
      dc logs --no-color --tail 40 ki refresh 2>/dev/null || true
    fi
  fi
  if [ "${KI_SMOKE_KEEP:-0}" = 1 ]; then
    echo "kept: $WORK  (remove: docker compose -p $PROJECT -f $WORK/compose.postgres.yml --env-file $WORK/.env down -v; rm -rf $WORK)"
  else
    [ -f "$WORK/compose.postgres.yml" ] && dc down -v --remove-orphans >/dev/null 2>&1 || true
    # The build writes nothing into ./code (read-only mount); the folder is ours alone.
    rm -rf "$WORK"
  fi
  if [ "$rc" -eq 0 ] && [ "$FAILS" -eq 0 ]; then echo "smoke: PASS ($IMAGE)"; else echo "smoke: FAIL ($FAILS checks, exit $rc)"; [ "$rc" -ne 0 ] || rc=1; fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# ---------------------------------------------------------------------------------------------------
STEP="folder"
say "folder $WORK (project $PROJECT, port $PORT, image $IMAGE)"
cp "$ROOT/docker/compose.postgres.yml" "$WORK/"
secret() { python3 -c 'import secrets; print(secrets.token_urlsafe(32))'; }
TOKEN="$(secret)"
umask 077
{
  echo "KI_DB_PASSWORD=$(secret)"
  echo "KI_API_TOKEN=$TOKEN"
  echo "KI_IMAGE=$IMAGE"
  echo "KI_PORT=$PORT"
} >"$WORK/.env"
umask 022
# The demo shop as ./code, each app its own git repository (refresh and update follow commits), and the
# demo's own config. The container runs as uid 10001: the folders must be readable by others.
mkdir -p "$WORK/code" "$WORK/config"
cp -r "$ROOT/examples/demo/src/." "$WORK/code/"
cp -r "$ROOT/examples/demo/config/." "$WORK/config/"
for app in shop-api shop-web; do
  git -C "$WORK/code/$app" init -q -b main
  git -C "$WORK/code/$app" -c user.name=smoke -c user.email=smoke@example.invalid add -A
  git -C "$WORK/code/$app" -c user.name=smoke -c user.email=smoke@example.invalid commit -qm "demo"
done
chmod -R a+rX "$WORK/code" "$WORK/config"
chmod a+rx "$WORK"
ok "compose file, .env, config/ (ki.projects.toml, routes/shop-api.json), code/shop-api, code/shop-web"

# ---------------------------------------------------------------------------------------------------
STEP="up"
say "docker compose up -d"
[ "${KI_SMOKE_PULL:-1}" = 1 ] && [[ "$IMAGE" == */* ]] && dc pull -q ki >/dev/null 2>&1 || true
dc up -d --quiet-pull 2>&1 | tail -n 3
BASE="http://127.0.0.1:$PORT"
deadline=$((SECONDS + TIMEOUT))
until curl -fsS -H "Authorization: Bearer $TOKEN" "$BASE/health" >/dev/null 2>&1; do
  [ "$SECONDS" -lt "$deadline" ] || { bad "the KI did not answer on $BASE/health in ${TIMEOUT}s"; exit 1; }
  sleep 3
done
ok "the KI answers on $BASE/health"
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/mcp" -d '{}' || true)"
if [ "$code" = 401 ]; then ok "/mcp refuses a call without the token (401)"; else bad "/mcp without the token answered $code, not 401"; fi

# One MCP call: tools/call <name> <json arguments> -> the text of the answer on stdout.
mcp() {
  python3 - "$BASE/mcp" "$TOKEN" "$1" "$2" <<'PY'
import json, sys, urllib.request
url, token, name, args = sys.argv[1:5]
def rpc(method, params, mid):
    body = json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)
init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "smoke", "version": "1"}}, 1)
assert "result" in init, init
ans = rpc("tools/call", {"name": name, "arguments": json.loads(args)}, 2)
if "error" in ans:
    sys.exit(f"{name}: error {ans['error']}")
res = ans["result"]
text = "".join(c.get("text", "") for c in res.get("content", []))
if res.get("isError"):
    sys.exit(f"{name}: isError: {text[:500]}")
print(text)
PY
}

# expect <label> <text> <pattern...>: every pattern (grep -E) must be in the text.
expect() {
  local label="$1" text="$2" p miss=""; shift 2
  for p in "$@"; do grep -Eq -- "$p" <<<"$text" || miss="$miss [$p]"; done
  if [ -z "$miss" ]; then ok "$label"; else bad "$label: missing$miss"; printf '%s\n' "$text" | head -n 25 | sed 's/^/       | /'; fi
}

# ---------------------------------------------------------------------------------------------------
STEP="first build"
say "first build: exec ki ki build"
# getting-started step 3. The refresh service may already be making the first build; then ki build
# stops with exit 75 (busy) and the docs say to run it again when that build ends.
deadline=$((SECONDS + TIMEOUT))
while :; do
  set +e; out="$(dc exec -T ki ki build 2>&1)"; rc=$?; set -e
  [ "$rc" -eq 75 ] || break
  [ "$SECONDS" -lt "$deadline" ] || break
  sleep 5
done
if [ "$rc" -eq 0 ]; then ok "ki build exit 0"; else bad "ki build exit $rc"; printf '%s\n' "$out" | tail -n 30 | sed 's/^/       | /'; exit 1; fi
grep -Ei "warning|error" <<<"$out" | grep -v "^ *0 " | sed 's/^/  note /' | head -n 10 || true

# ---------------------------------------------------------------------------------------------------
STEP="tools"
say "the agent's calls over MCP"
t="$(mcp version '{}')";                                   expect "version" "$t" "[0-9]+\.[0-9]+\.[0-9]+"
t="$(mcp repo_map '{}')";                                  expect "repo_map names both projects and their files" "$t" "## shop-api: [1-9][0-9]* files" "## shop-web: [1-9][0-9]* files" "OrderController"
files_before="$(grep -Eo '## shop-api: [0-9]+ files' <<<"$t" | grep -Eo '[0-9]+' || echo 0)"
t="$(mcp contracts_search '{"query": "orders"}')";         expect "contracts_search links the Vue call to the controller" "$t" "/orders" "OrderController" "OrdersView"
t="$(mcp contracts_search '{"query": "api"}')"
n="$(grep -c 'Controller' <<<"$t" || true)"
if [ "${n:-0}" -gt 0 ]; then ok "route contracts: $n lines name a controller"; else bad "route contracts: 0"; fi
t="$(mcp graph_explain '{"symbol": "OrderController"}')";  expect "graph_explain shows the controller and its neighbours" "$t" "OrderController" "Order"
t="$(mcp graph_explain '{"symbol": "orders"}')";          expect "graph_explain shows the FK edges of a table (migrations)" "$t" "\\[fk\\]"
t="$(mcp search '{"q": "checkout invoice", "scope": "docs"}')"; expect "search finds the demo docs" "$t" "checkout|invoices"
t="$(mcp connections '{}' 2>&1 || true)"
expect "connections lists the web -> api link" "$t" "shop-web -> shop-api .*http .*[1-9][0-9]* endpoints"

# ---------------------------------------------------------------------------------------------------
STEP="update"
say "a new commit in shop-api, then ki update"
cat >"$WORK/code/shop-api/app/Services/RefundService.php" <<'PHP'
<?php

namespace App\Services;

use App\Models\Order;

class RefundService
{
    public function refundSmokeOrder(Order $order): void
    {
        $order->status = 'refunded';
        $order->save();
    }
}
PHP
chmod a+r "$WORK/code/shop-api/app/Services/RefundService.php"
git -C "$WORK/code/shop-api" -c user.name=smoke -c user.email=smoke@example.invalid add -A
git -C "$WORK/code/shop-api" -c user.name=smoke -c user.email=smoke@example.invalid commit -qm "Add RefundService"
deadline=$((SECONDS + TIMEOUT))
while :; do
  set +e; out="$(dc exec -T ki ki update 2>&1)"; rc=$?; set -e
  [ "$rc" -eq 75 ] || break
  [ "$SECONDS" -lt "$deadline" ] || break
  sleep 5
done
if [ "$rc" -eq 0 ]; then ok "ki update exit 0"; else bad "ki update exit $rc"; printf '%s\n' "$out" | tail -n 30 | sed 's/^/       | /'; exit 1; fi
t="$(mcp graph_explain '{"symbol": "RefundService"}')";    expect "graph_explain sees the new class" "$t" "RefundService" "refundSmokeOrder"
t="$(mcp repo_map '{"project": "shop-api"}')"
files_after="$(grep -Eo '## shop-api: [0-9]+ files' <<<"$t" | grep -Eo '[0-9]+' || echo 0)"
if [ "$files_after" -eq $((files_before + 1)) ]; then ok "repo_map counts the new file ($files_before -> $files_after files)"
else bad "repo_map: shop-api files $files_before -> $files_after, expected +1"; fi
t="$(mcp search '{"q": "RefundService refundSmokeOrder", "scope": "code"}')"; expect "search over code finds the new method" "$t" "RefundService|refundSmokeOrder"

STEP="done"
[ "$FAILS" -eq 0 ]
