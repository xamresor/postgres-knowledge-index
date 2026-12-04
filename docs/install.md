# Install and configure

The short path is [Getting started](getting-started.md); an agent can do all of it from
[Set up by an AI agent](agent-setup.md). This page has the details: what the stack holds, where its settings
live, and how to wire Knowledge Index (KI) into the agent of each project.

The product is a Docker stack: Postgres with pgvector, an embedding server and KI. Docker with Docker
Compose is the only requirement. On a Kubernetes cluster, the Helm chart runs the same image with several
server replicas and a build CronJob, against a Postgres you run ([Kubernetes](kubernetes.md)). What to back up
and how to restore it: [Backup and restore](backup.md). (An earlier file-based prototype for one
developer lives in its own repository: [github.com/xamresor/knowledge-index](https://github.com/xamresor/knowledge-index).)

## What the stack holds

`docker/compose.postgres.yml` starts four services. Details of each are in [Docker](docker.md).

| Service | Does |
|---|---|
| `db` | Postgres 17 with pgvector. Holds the whole index in one database. |
| `embed` | Makes the vectors for docs search, on the CPU, with no cloud AI key. |
| `ki` | Answers the agents over MCP (`/mcp`) and shows the dashboard and the admin pages. |
| `refresh` | Rebuilds the index once a minute when a git checkout under `/code` has a new commit. |

Everything runs on your machine or your server. The core is an index only: the graph, vectors, titles and
headings. It does not keep a copy of your code text or document text. Those are two add-ons, off by default
([tools](tools.md)).

## What you get

- The MCP endpoint `http://127.0.0.1:8899/mcp` with the tools of [tools](tools.md): `search`, `graph_routes`,
  `graph_explain`, `graph_affected`, `contracts_search`, `connections`, `problems`, `repo_map`, `review_context`,
  and `version`. `batch` and `run_code` are add-ons.
- The dashboard at `http://127.0.0.1:8899/`: the graph by domain, and a Status panel (index health, the alias
  table). It is a versioned shell without a build step; the graph data comes from the last build.
- The graph in the database: every node has a `repo`, and `http_request` edges link frontend call sites to the
  backend controllers across repositories.

`graph_routes` gives several ways from one place to another with the HTTP routes on the way
(`from: "shop-web:OrdersView.vue", to: "api:Order"`). Every tool but `version` takes `page` and
`page_length`; a long answer ends with a `cursor` that serves its next pages for 10 minutes without
running the query again.

## Configuration

The project list is `config/ki.projects.toml`, mounted read-only at `/etc/knowledge-index`. Name each project, its
code folders, its docs folder and, for a Laravel API, the app folder. Paths are the ones inside the container,
under `/code`. All keys are in the [configuration reference](configuration.md). A missing or empty code folder,
or two code folders with the same folder name, make the build exit non-zero; the project keeps its previous graph
until the folder is back.

Secrets and folders go in `.env` next to the compose file (`docker/postgres.env.example`): `KI_DB_PASSWORD`,
`KI_API_TOKEN`, and optionally `KI_CONFIG_DIR`, `KI_CODE_DIR` and `KI_REFRESH_EVERY`.

The embedding model is the one `embed` serves. It downloads once (about 330 MB) into the `ki-models` volume. To
index with keywords only, see `KI_QMD_BACKEND` in the [configuration reference](configuration.md).

## Install into a project

Each consuming project needs three things: the **MCP server config** so its agent can query KI, the **`ki`
skill** so the agent knows when and how to use it, and the **priority** (two hooks and a rule) so the agent
asks KI before it greps. A setup with the first one only works badly: the agent has the tools and does not use them.

The quick way is the installer from the setup bundle (`ki-claude-setup`), which does all three and checks them:
see [Set up by an AI agent, step 5](agent-setup.md#_5-connect-the-agent-and-set-the-rules). The rest of this
section is what it writes, for a setup by hand.

### 1. MCP server config

Add the `ki` server to the project's `.mcp.json` (`mcpServers` object). The token is `KI_API_TOKEN` from `.env`;
keep it in the environment of each person, not in the file:

```json
{
  "mcpServers": {
    "ki": {
      "type": "http",
      "url": "http://127.0.0.1:8899/mcp",
      "headers": { "Authorization": "Bearer ${KI_TOKEN}" }
    }
  }
}
```

Restart the agent session to load it. For a server that is not on your own machine, put a TLS proxy in front
of port 8899 and use its address.

`batch` runs up to 10 calls in one request (add-on `tool-multicall`). `run_code` (add-on `code-mode`) runs a
short JavaScript program that calls the tools through `ki(tool, args)` and returns only what it needs. The
program runs in QuickJS compiled to WebAssembly, inside a Node process started with the permission model
(`--permission`, read access to `sandbox/` only): no network, no files, no child processes, at most 30 tool
calls and 20 s. The image has Node and the packages.

### 2. The `ki` skill

The canonical skill is [`skills/ki/SKILL.md`](../skills/ki/SKILL.md). The setup bundle (`ki-claude-setup`)
carries a copy; copy it into the project so it travels with the repository:

```bash
# a project that reads skills straight from .claude/skills:
cp -r ki-claude-setup/skills/ki /path/to/project/.claude/skills/ki
```

Match each project's existing skill layout (check a sibling skill: some use `.ai/skills` + a
`.claude/skills` symlink, others use `.claude/skills` directly). Restart the session to pick it up.

A second skill, [`skills/doc-organization/SKILL.md`](../skills/doc-organization/SKILL.md), is the checklist
version of [`docs/documentation-guide.md`](documentation-guide.md): agents follow it when they write,
move or tidy a project's docs, so new docs land where the KI links them to the code. Copy it the same
way, or once for every project into `~/.claude/skills/doc-organization`.

### 3. Make ki the first search tool (required)

**The setup is not done after step 1.** A connected server gives the agent the tools, but nothing makes it use them first.
The skill fires only on the agent's own judgement, and the `ki` MCP tools can be **deferred** behind a
tool-search index when a project has many MCP servers. The agent then greps and never asks the graph.
An agent that follows this page for a person does this step too, not only the connection.

Three parts set the priority. Do all three in the consuming project (or once in `~/.claude`):

| Part | File | What it does |
|---|---|---|
| Guard hook | [`skills/ki/install/ki-guard.py`](../skills/ki/install/ki-guard.py), `PostToolUse` + `PreToolUse` | Until the session calls a `ki` tool once, a Grep or Glob over the project and a search sub-agent come back with a note that names the `ki` tool to use (soft, the default). `KI_GUARD=hard` refuses them instead; `KI_GUARD=off` does nothing. Soft is the default because agents often send `ki` and Grep in one turn: a refusal then wastes a call (29 in 54 runs of the 2026-12-01 bench). |
| Reminder hook | [`skills/ki/install/ki-reminder.py`](../skills/ki/install/ki-reminder.py), `UserPromptSubmit` | Adds a one-line reminder to a prompt that asks how code connects (EN + RU triggers; extend `TRIGGERS`). |
| Rule | `CLAUDE.md` | Tells the agent, and through it the sub-agents, to start every search with `ki`. |

```bash
# 1. copy the hooks (do not symlink: a project extends TRIGGERS and SEARCH_AGENTS)
mkdir -p /path/to/project/.claude/hooks
cp ki-claude-setup/hooks/ki-reminder.py ki-claude-setup/hooks/ki-guard.py /path/to/project/.claude/hooks/

# 2. wire them in .claude/settings.json (merge: keep the hooks and keys that are there)
```
```json
{
  "hooks": {
    "UserPromptSubmit": [
      { "hooks": [ { "type": "command",
        "command": "python3 \"$CLAUDE_PROJECT_DIR/.claude/hooks/ki-reminder.py\" 2>/dev/null || true",
        "statusMessage": "Checking for ki-graph relevance" } ] }
    ],
    "PostToolUse": [
      { "matcher": "Grep|Glob|Agent|Task",
        "hooks": [ { "type": "command",
        "command": "python3 \"$CLAUDE_PROJECT_DIR/.claude/hooks/ki-guard.py\" 2>/dev/null || true" } ] }
    ],
    "PreToolUse": [
      { "matcher": "Grep|Glob|Agent|Task",
        "hooks": [ { "type": "command",
        "command": "python3 \"$CLAUDE_PROJECT_DIR/.claude/hooks/ki-guard.py\" 2>/dev/null || true" } ] }
    ]
  }
}
```

3\. Add the rule to `CLAUDE.md` of the project (or to `~/.claude/CLAUDE.md`):

```markdown
## Code search
Ask the `ki` MCP tools before Grep, Glob or a search sub-agent, unless you already know the file. Pick the tool by the question:
- who calls X, what breaks if X changes -> `graph_affected` (the call sites, also across repos)
- an endpoint, a frontend call, which controller serves a URL -> `contracts_search`
- one symbol and its neighbours -> `graph_explain`; how A reaches B -> `graph_routes`
- how something works, where the docs say it -> `search`
Exact text (a field name, a config key, an error message) is a job for grep: `code_grep` or Grep.
When you delegate a search to a sub-agent, tell it the same.
The index is as old as its last build: read the lines it names before you change them, but do not repeat its search with grep.
```

The rule has no "for a non-trivial question" clause on purpose. An agent that may judge a search as
trivial goes to Grep.

**How the guard decides.** It reads the session transcript (JSON lines) and counts only an assistant
`tool_use` block whose name starts with `mcp__ki__`. A failed call counts too. A text match is wrong:
Claude Code writes the names of the deferred tools into the transcript at the start of every session.

The guard lets these through, so a session cannot get stuck:

- Grep in one known file, Glob without a wildcard, an agent that is not a search agent.
- Every call inside a sub-agent. The Agent call that started it was already checked.
- A session where `ki` is not connected: no `ki` tools in the transcript and no `ki` entry in
  `.mcp.json` or `~/.claude.json`.
- Its own errors: it fails open.

Settings of the guard (environment variables): `KI_GUARD=off` switches it off, `KI_GUARD_SERVER`
names the MCP server when it is not `ki`, `KI_GUARD_PATHS` (folders, `:` between them) limits the
guard to the folders that the index covers. Set `KI_GUARD_PATHS` when the hook is in `~/.claude`:
without it the guard asks for one `ki` call also in a project that the index does not hold.

Not covered: `grep`, `rg` and `find` through the Bash tool, and what a sub-agent does after its start.
The rule in `CLAUDE.md` and the reminder cover those. See SKILL.md "How to use it well", points 5–6.

### 4. Verify the install

Run from the project root, with `KI_TOKEN` set. Every line should report present/YES. The installer's own
`--check` runs the same kind of test.

```bash
# 1. MCP server registered, and the server answers
python3 -c "import json;print('ki url:',json.load(open('.mcp.json'))['mcpServers']['ki']['url'])"
curl -fsS -H "Authorization: Bearer $KI_TOKEN" http://127.0.0.1:8899/version >/dev/null && echo "server answers: YES"

# 2. skill reachable (whichever layout the project uses)
test -f .claude/skills/ki/SKILL.md && echo "skill: YES"

# 3. reminder hook present, valid, and actually fires on a sample prompt
test -f .claude/hooks/ki-reminder.py && echo "hook script: present"
jq -e '.hooks.UserPromptSubmit' .claude/settings.json >/dev/null && echo "hook wired: YES"
echo '{"prompt":"how does auth work"}' | python3 .claude/hooks/ki-reminder.py | jq -e .hookSpecificOutput >/dev/null && echo "hook fires: YES"

# 4. guard hook present, wired, and adds its note to a sweep in a session that never called ki
test -f .claude/hooks/ki-guard.py && echo "guard script: present"
jq -e '.hooks.PostToolUse[] | select(.matcher | test("Grep"))' .claude/settings.json >/dev/null && echo "guard wired: YES"
t=$(mktemp); echo '{"type":"attachment","attachment":{"type":"deferred_tools_delta","addedLines":["mcp__ki__search"]}}' > "$t"
echo "{\"hook_event_name\":\"PostToolUse\",\"tool_name\":\"Grep\",\"tool_input\":{\"pattern\":\"x\"},\"cwd\":\"$PWD\",\"transcript_path\":\"$t\"}" \
  | python3 .claude/hooks/ki-guard.py | jq -e '.hookSpecificOutput.additionalContext' >/dev/null && echo "guard notes: YES"
grep -q '^## Code search' CLAUDE.md && echo "rule in CLAUDE.md: YES"
```

Then **restart the agent session** (or open `/hooks` once) so it loads the new `.mcp.json` server,
the skill, and the freshly-created `settings.json`; the settings watcher only tracks `.claude/` if a
settings file existed there at session start.

After an update of the KI, restart the agent session too. An open session keeps the MCP server process it
started with; the `version` tool then shows a `restart` line with both versions.

## The dashboard

The dashboard is two halves that meet in the browser: a hand-written shell (`web/index.html`, `web/app.js`,
`web/style.css`, in git) and the data of the last build (the graph split per domain, not in git: it is a map of
the indexed projects' code, and those are usually private). The `ki` container serves both at
`http://127.0.0.1:8899/`, so the page and its docs search share one origin and no CORS header is ever sent (one
would let any open website read the index from 127.0.0.1).

The sidebar has three inputs and a domain list:

| Control | Does |
|---|---|
| **Filter** | finds nodes by name, click to jump |
| **graphify query** | "how does X work": a scoped subgraph as text |
| **docs search** | searches the indexed docs by meaning |
| **Domains** | tick to show or hide a domain; click a name to expand it |

How the split works: the shell opens with only one node per domain (`ki-manifest.js`). A domain's members load
from `ki-graph-data/<domain>.js` when you double-click it; cross-domain edges come from `_cross.js`, search from
`_index.js`. Every data file is a `<script>` that calls a function in `app.js` (`kiManifest(...)`, `kiRecv(...)`).
The domains expand on demand and edges reroute, so a codebase of 5k+ files stays usable: the page never renders
the whole graph at once.

## Prototype

The file-based prototype (`uv tool install knowledge-index`, `make install`, `make build`, qmd collections as the
doc store, `bin/ki-mcp` over stdio, cron for refresh) is one developer on one machine. It is not part of this
product. Its code and docs are in [github.com/xamresor/knowledge-index](https://github.com/xamresor/knowledge-index).
