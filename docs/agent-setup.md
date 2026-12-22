# Set up Knowledge Index (for an AI agent)

This page is written for an AI agent that installs Knowledge Index for a person. Do every step in order, in
one task. Stop and ask the person only where a step says so. At the end, show the person the output of the
check in step 6.

Knowledge Index (KI) indexes related code repositories and their docs, and answers an agent over MCP:
a code graph across repositories, search over the docs, exact text search over the code (the optional `code-grep` add-on).

## 1. Pick the install

| Install | For | Needs |
|---|---|---|
| **Docker** (the product) | one developer or a team; Linux, macOS and Windows | Docker with Docker Compose |

The product is one Docker stack: Postgres with pgvector, the embedding server and KI. There is no other
variant to choose. The earlier file-based prototype (`uv tool install knowledge-index`, one developer, no Docker,
Linux or macOS, no Windows) stays in its own repository,
[github.com/xamresor/knowledge-index](https://github.com/xamresor/knowledge-index). Use it only if the person
asks for it by name.

## 2. Find the repositories

List the code repositories the person wants in the index (ask when unsure). For each one note its name, the
folders with code, the folder with docs, and whether it is a Laravel app (an `artisan` file in its root) or a
frontend that calls one.

## 3. Install and start

Get `docker/compose.postgres.yml` from https://github.com/xamresor/postgres-knowledge-index (or clone it), then
follow [Docker, Postgres](docker.md#postgres-database-embedding-server-and-ki-in-one-command): make a folder with
`compose.postgres.yml`, `.env` (two random secrets) and `config/`, then `docker compose -f compose.postgres.yml up -d`.
The image comes ready from `ghcr.io/xamresor/postgres-knowledge-index`; nothing to build. The first index build runs
by itself. The KI answers on `http://127.0.0.1:8899/mcp`.

## 4. Configure and build

Write `ki.projects.toml` with one `[[project]]` per repository from step 2 (all keys:
[configuration](configuration.md)). In Docker the paths are the ones inside the container (`/code/<name>/...`).

```toml
[[project]]
name   = "api"
code   = ["/code/api/app"]
docs   = "/code/api/docs"
routes = "/etc/knowledge-index/routes/api.json"   # only for an API: its route table

[[project]]
name   = "web"
code   = ["/code/web/src"]
calls  = ["/code/web/src"]
serves = "api"                   # only when "api" has routes
```

The image has no PHP. For a Laravel app, write its route table once with
`php artisan route:list --json > config/routes/api.json` (in the app's own container or checkout; see
[route tables](docker.md#route-tables-from-the-app-s-container)). Another backend can name an OpenAPI file in
`routes`. To try the stack first, copy the demo: `examples/demo/src` to `./code` and `examples/demo/config` to
`./config`.

Build: `docker compose -f compose.postgres.yml exec ki ki build`. A build of a
few repositories takes about a minute; the first one also downloads the embedding model.

## 5. Connect the agent and set the rules

Get the setup bundle and run its installer. It copies the `ki` skill, adds two hooks (a reminder and a guard
that makes the KI the first search tool), adds the rule to `CLAUDE.md`, and registers the MCP server. A
repeat changes nothing; what is already there stays.

A client that knows Skills over MCP (extension `io.modelcontextprotocol/skills`) also gets the `ki` skill straight from
the server (`skills/list`, `resources/read` on `skill://ki/SKILL.md`), always in the server's version. The bundle is
still needed for the hooks, the rule and for clients without the extension.

```bash
# write it in the container, then copy it out
docker compose -f compose.postgres.yml exec ki ki-claude-setup --out /tmp/ki-claude-setup.zip
docker compose -f compose.postgres.yml cp ki:/tmp/ki-claude-setup.zip .

python3 -m zipfile -e ki-claude-setup.zip ki-claude-setup
```

Then, for the repository the person works in (`--project`), or without `--project` for every project of
this user:

```bash
# the token is the KI_API_TOKEN from .env; keep it in the environment, never in a file in git
export KI_TOKEN=<the token>
python3 ki-claude-setup/install.py --project /path/to/repo --mcp-url http://127.0.0.1:8899/mcp
```

For the file-based prototype use `--mcp-command ki-mcp` instead of `--mcp-url`.

On **Windows** run `py -3` (or `python`) instead of `python3`, and set the token with
`$env:KI_TOKEN = "<the token>"` in PowerShell or `setx KI_TOKEN "<the token>"` to keep it. The hooks then use
the same interpreter; name another one with `--python`.

With `--project`, `.mcp.json` gets the server with the header `Authorization: Bearer ${KI_TOKEN}`: the
token stays in the environment of each person. Commit `.mcp.json`, `.claude/` and `CLAUDE.md` so the team gets
the same setup.

**Next to other search tools**, say in the prompt what KI holds and when to use it, for example: "For
questions about the documents in `<folder>`, start with the `ki` search tool (`mcp__ki__search`); read a hit
with `mcp__ki__docs_get`. Use Grep only for exact strings." Name the tools in full: two tools may both be
called `search`. In a bench over a folder of contracts, an agent with KI next to its own file tools made no
KI search call at all (0 of 3 runs). A documents-only KI now describes itself as a search over its
documents; whether the agent then picks it is not measured.

## 6. Check

Run the same installer with `--check` and the same `--project`:

```bash
python3 ki-claude-setup/install.py --project /path/to/repo --check
```

Every line must say `PASS`: `skill`, `hooks`, `rule`, `mcp config`, `guard` (a Grep before any ki call is
refused) and `mcp answers` (the server answered a call). For a `FAIL` line, fix what it names and run the
check again. Then tell the person to restart Claude Code, and show them the check output.

## If you are Codex

Steps 1–4 are the same. Step 5 is not: the installer above writes Claude Code files. Do this instead, then
check: call the `version` tool and show the person the answer.

1. Register the server (it goes into `~/.codex/config.toml`):
   ```bash
   # the token stays in the environment variable KI_TOKEN
   codex mcp add ki --url http://127.0.0.1:8899/mcp --bearer-token-env-var KI_TOKEN
   ```
2. Let the ki tools run without a prompt each time: add `default_tools_approval_mode = "approve"` under
   `[mcp_servers.ki]` in `~/.codex/config.toml`. Ask the person first: it changes their approval settings.
   Without it, `codex exec` refuses every ki call when the approval policy is `never`.
3. Copy the skill from the setup bundle: `ki-claude-setup/skills/ki` to `~/.codex/skills/ki`.
4. Add the rule to `AGENTS.md` (the repository's, or `~/.codex/AGENTS.md` for every project):
   > Code search starts with ki: before `grep`, `rg` or `find` on code you do not know, ask the `ki` MCP tools
   > that fit the question: `graph_affected` for who calls X or what breaks, `contracts_search` for an endpoint,
   > `graph_explain` for a symbol, `search` for how something works. Exact text (a field name, a config key, an
   > error message) is grep work: `code_grep` if the `code-grep` add-on is on, else `grep` or `rg`.

   The guard hook from step 5 does not cover Codex, because Codex searches through the shell. The rule is the
   only thing that holds it.

## If you are Cursor

Steps 1–4 are the same. For step 5:

1. Add the server to `.cursor/mcp.json` in the repository (or `~/.cursor/mcp.json` for every project):
   ```json
   { "mcpServers": { "ki": { "url": "http://127.0.0.1:8899/mcp",
                             "headers": { "Authorization": "Bearer ${env:KI_TOKEN}" } } } }
   ```
   Keep the token in the environment, never in
   the file.
2. Add the rule as `.cursor/rules/ki.mdc` with `alwaysApply: true` in its front matter and the same text as the
   Codex rule above. Cursor reads `AGENTS.md` too.
3. Ask the person to open Cursor's MCP settings and check that `ki` shows as connected, then call `version`.

These two routes follow each tool's own documentation as of 2026-11. If a command or key differs in the
installed version, use that version's way and keep the same three parts: the server, the rule, the check.

## Keep it fresh

Nothing to do with the Docker stack: its `refresh` service checks the checkouts under `/code` once a minute and
rebuilds when one has a new commit. Mount git checkouts (with `.git`) so it sees them. Tell the person that a
new commit reaches the index within about a minute plus the build time.
