# Docker

Knowledge Index (KI) runs as a Docker stack. One image carries everything KI needs: Python, graphify with
rustworkx, Node and qmd's embedding engine. The indexed code comes in read-only. The image is the only install
path: with Docker Compose (this page) or on Kubernetes ([Kubernetes](kubernetes.md)). (The earlier file-based prototype, one developer and no Docker, is a separate repository:
[github.com/xamresor/knowledge-index](https://github.com/xamresor/knowledge-index).)

The stack is [`docker/compose.postgres.yml`](../docker/compose.postgres.yml) with four services: `db`, `embed`,
`ki` and `refresh`. How to start it is in [the Postgres section](#postgres-database-embedding-server-and-ki-in-one-command);
the rest of this page is the image, the volumes and the options.

## What is in the image

| Part | Version | Where |
|---|---|---|
| Python | 3.13.18 (`python:3.13.18-slim-bookworm`) | the base image |
| graphify | `graphifyy==0.9.25`, with `rustworkx==0.18.1` | the venv `/opt/ki` |
| knowledge-index | this checkout, with the Postgres driver (`psycopg`) and `PyYAML` (OpenAPI specs in YAML) | the venv `/opt/ki` |
| Node | 24.22.2 (from `node:24.22.2-bookworm-slim`) | `/usr/local/bin/node` |
| qmd (embedding engine) | `@tobilu/qmd@2.5.3` | `/usr/local/bin/qmd` |
| run_code sandbox | `sandbox/` with its packages | `/opt/ki/sandbox` |
| rsync, git, ripgrep | Debian bookworm | system packages |
| poppler-utils, pandoc, catdoc, tesseract-ocr | Debian bookworm | system packages: the text of PDF, office files and scans |

The `Dockerfile` pins every version. `tests/test_docker.py` fails when a pin is missing.

The server runs as the user `ki` (uid 10001), not as root.

## Image

The image is published: `ghcr.io/xamresor/postgres-knowledge-index:latest`. The compose file uses it; nothing to
build. To build your own (for example with extra packages), run in the root of the checkout:

```bash
docker build -t knowledge-index:local .
```

and set `KI_IMAGE=knowledge-index:local` in `.env`. To check an image end to end before you rely on it, run
`make smoke` in the checkout (`IMAGE=knowledge-index:local make smoke` for your own build): it starts the stack
with the demo under its own name and port, builds, calls the tools over MCP, makes a commit, updates, and
removes everything. `.dockerignore` is an allow-list: your `ki.projects.toml`, `aliases.toml`,
`users.json`, `smtp.env` and the built index never go into the image.

The image reads every format KI has a parser for ([design](design.md)), scans with OCR in English. For scans in other languages add their
packages and name them in `.env` (`KI_OCR_LANGS=eng+deu`). `--build-arg EXTRACTORS=` builds an image without these tools:

```bash
docker build --build-arg EXTRA_PACKAGES="tesseract-ocr-deu" -t knowledge-index:local .
```

The image leaves out the CUDA and Vulkan builds of llama.cpp (about 670 MB). For a GPU host, keep them with
`--build-arg KEEP_GPU=1` and run the container with `QMD_FORCE_CPU=0`.

## Postgres: database, embedding server and KI in one command

[`docker/compose.postgres.yml`](../docker/compose.postgres.yml) starts four containers: `db` (Postgres 17 with
pgvector 0.8.7), `embed` (vectors for the docs search on qmd's engine, `bin/embed_server.mjs`), `ki` (the KI
on the Postgres backend) and `refresh` (rebuilds after a new commit). The same image runs `embed` and `ki`; it carries the Postgres driver (`psycopg` 3.3.9).

1. Put three things in one folder: `compose.postgres.yml`, a `.env` made from
   [`docker/postgres.env.example`](../docker/postgres.env.example) (a database password and an API token), and
   `config/ki.projects.toml` with paths under `/code`. The code itself goes in `./code`, or set `KI_CODE_DIR`.
2. Start (the image is pulled from ghcr.io):

   ```bash
   docker compose -f compose.postgres.yml up -d
   docker compose -f compose.postgres.yml exec ki ki build     # the first build
   ```

3. Connect the agent to `http://127.0.0.1:8899/mcp` with the header `Authorization: Bearer <KI_API_TOKEN>`.

The first start of `embed` downloads the embedding model (about 330 MB) into the `ki-models` volume. The `ki` container
brings the schema up to date (`pg.py migrate`) each time it starts. All data lives in the `ki-pgdata` volume; back it up with
`docker compose exec db pg_dump -U ki ki > ki.sql` (user and database are `ki`; an install that started before the rename may still use `kb`: check `KI_DB_USER` and
`KI_DB_NAME` in `.env`). What else to keep and a tested restore: [Backup and restore](backup.md).

The port is published on `127.0.0.1` of the host only, unless `KI_BIND` in `.env` names another address of the host, for
example the one in your home or office network. That is plain HTTP: anyone on the network can read the token on its
way. Do it only on a network you trust, never on a public address. `KI_PORT` in `.env` moves it to another host port (the
default is 8899; inside the container it stays 8899). To serve a team, put a TLS proxy in front of it.
For sign-in per person instead of one shared token, run `ki-http` as in [shared server](server.md).

## One token, or sign-in per person

The stack serves MCP with `ki-api`, on port 8899 inside the container, with one shared token (`KI_API_TOKEN`).
The compose file publishes the port on `127.0.0.1` of the host only. Put a TLS proxy in front of it to serve a
team (`examples/server/nginx-ki.conf`).

For sign-in per person, run `ki-http` instead ([shared server](server.md)). It starts only with `KI_SERVER=on` and
a permission webhook (`KI_PERMISSION_URL`), or an access plugin; without them it exits with a message that says
what is missing. It listens on `0.0.0.0:8790` inside the container.

## Volumes

| Path in the container | Mode | Holds |
|---|---|---|
| `/var/lib/knowledge-index` | read-write, a named volume | the build cache (per-project graphs, git mirrors of `git` projects), build logs, the embedding model cache, and the files of the optional pieces (`admins.txt`, `users.json`). No copy of your code: a build reads `/code` in place, and its temporary folders are removed when it ends |
| `/etc/knowledge-index` | read-only | `ki.projects.toml`, `ki.hubs.txt` (the `config/` folder next to the compose file) |
| `/code/<project>` | read-only | the indexed code, one mount per project (`./code` in the compose file). Mount git checkouts with their `.git`, so `refresh` sees new commits. A `git` project needs no mount: the KI fetches it (keys from the environment, for example a mounted SSH agent socket) |
| `/etc/knowledge-index/routes` | read-only | the route tables of the Laravel apps (`config/routes/<project>.json`, see below) |

The index itself is in the `ki-pgdata` volume, in Postgres. The `ki-models` volume holds the embedding model.

Write the paths in `ki.projects.toml` as the container sees them:

```toml
[[project]]
name   = "api"
code   = ["/code/api/app"]
docs   = "/code/api/docs"
routes = "/etc/knowledge-index/routes/api.json"   # the route table the app wrote (below)

[[project]]
name   = "web"
code   = ["/code/web/src"]
calls  = ["/code/web/src"]
serves = "api"
```

## Environment

All `KI_*` variables work as described in the [configuration reference](configuration.md). The image sets
these:

| Variable | Value in the image | Why |
|---|---|---|
| `KI_HTTP_HOST` | `0.0.0.0` | for `ki-http`: the port must be reachable from outside the container |
| `KI_HTTP_PORT` | `8790` | for `ki-http` (the stack's `ki-api` gets `--port 8899`) |
| `XDG_DATA_HOME` | `/var/lib` | data goes to `/var/lib/knowledge-index` |
| `XDG_CONFIG_HOME` | `/etc` | config comes from `/etc/knowledge-index` |
| `XDG_CACHE_HOME` | `/var/lib/knowledge-index/cache` | the qmd index and model stay in the data volume |
| `QMD_CONFIG_DIR` | `/var/lib/knowledge-index/qmd` | the qmd collection list stays in the data volume |
| `QMD_FORCE_CPU` | `1` | embeddings run on the CPU; the image has no GPU builds of llama.cpp |

The `ki` and `refresh` services take `KI_DATABASE_URL`, `KI_EMBED_URL` and `KI_API_TOKEN` from the compose file. A build
in a container cannot answer a question, so a setting that is otherwise asked once is set here.

### Repositories from GitHub, GitLab, Bitbucket or Gitea

A `[[source]]` block in `config/ki.projects.toml` brings in every repository of an organisation, group,
workspace or project ([configuration](configuration.md#projects-from-a-code-host-source)); no mount under
`/code` is needed. The token goes into `.env`, next to the other secrets:

```bash
KI_GITHUB_TOKEN=github_pat_...      # read-only scopes are enough
KI_GITLAB_TOKEN=glpat-...
KI_BITBUCKET_TOKEN=...              # an access token or an API token
KI_BITBUCKET_USER=ann               # only for a Bitbucket personal token: the account's user name for git
KI_GITEA_TOKEN=...                  # Gitea, Forgejo, Codeberg
```

Only the `refresh` service gets them (`compose.postgres.yml` passes `KI_GITHUB_TOKEN`, `KI_GITLAB_TOKEN`,
`KI_BITBUCKET_TOKEN`, `KI_BITBUCKET_USER` and `KI_GITEA_TOKEN` from `.env`); the serving `ki` service has
none. A variable named by `token_env` must be added to the
`refresh` service's `environment` the same way. `refresh` runs `ki sync` once an hour (`KI_SYNC_INTERVAL`)
and builds when the list changed. `ki update` also syncs first when a sync is due. To sync or build by hand,
run the command in that service (the `ki` service has no tokens, so a private repository fails there):

```bash
docker compose -f compose.postgres.yml exec refresh ki sync
docker compose -f compose.postgres.yml exec refresh ki update
```

The token stays in the process environment: the list in the data volume, the git mirrors and the logs never
hold it.

## Add-ons

`KI_ADDONS` switches add-ons on, comma-separated. It overrides `addons.json`:

```yaml
KI_ADDONS: tool-multicall,fast-routes,metrics
```

The admin pages need no add-on: they are part of the core. `code-grep` and `docs-text` keep text on the server and are
off by default ([tools](tools.md)). The BSL add-ons (`fast-routes`, `metrics`, `audit`, `scip`, `datadict`, `co-change`, `api-breaking`, `review`, `docs-cards`) are in
`addons/`: free for personal use, a license for a company's work ([licenses](licenses.md)). With only environment
variables, declare personal use with `KI_LICENSE_PERSONAL: "Your Name"` or set a key with `KI_LICENSE`.
Call logs and the `audit` add-on stay on your server, and they hold the arguments of the queries.

- The plugin `inbox` lets an agent put files into the index over MCP ([tools](tools.md#inbox-files-from-an-agent)).
- `fast-routes` works at once: rustworkx is in the image (a paid add-on: a key or a personal-use declaration).
- `code-mode` works in the `ki` container (Node and the packages are in the image); the separate sandbox container is below.
- A plugin needs its folder in the data volume. For KI's own users, the image has the plugin. A `ki-http` that has
  no access plugin and no permission webhook does not start, so `exec` may have no container to enter. Use a
  one-off container, before the first `up` or with the `ki` service stopped:

  ```bash
  docker compose -f compose.postgres.yml run --rm --no-deps ki ki addon install /opt/ki/contrib/users
  docker compose -f compose.postgres.yml run --rm --no-deps ki python3 /opt/ki/contrib/users/plugin.py add admin --admin
  ```

  The second command prints the key of the first admin. `ki addon install` writes `addons.json`;
  when `KI_ADDONS` is set, add `users` to it too.

Restart the container after a change: `docker compose -f compose.postgres.yml restart ki`.

## Route tables from the app's container

There is no PHP in the image, so `bin/ki` cannot run `php artisan route:list`. The Laravel app writes its
route table in its own container, and the KI reads the file.

1. In the app's deploy step (or in a cron job on the host), write the table into `config/routes/` next to the
   compose file:

   ```bash
   docker compose -f /srv/shop/compose.yml exec -T api php artisan route:list --json > config/routes/api.json.new \
     && mv config/routes/api.json.new config/routes/api.json
   ```

2. Name the file in the project: `routes = "/etc/knowledge-index/routes/api.json"`. The `refresh` service rebuilds
   when the file changes.

The bundled demo does the same: `examples/demo/config/routes/shop-api.json`. Another folder works too: mount it,
set `KI_ROUTES_DIR` to it, and the KI reads `$KI_ROUTES_DIR/<project>.json` for each project with `routes`.

A `routes` value that ends in `.json`, `.yaml` or `.yml` is read as the table itself (or as an OpenAPI spec),
also outside Docker. A broken or missing file keeps the previous table, as a failed `artisan` run does.

## Update and rebuild

The index follows the code. With `compose.postgres.yml` the `refresh` service does it for you: once a minute
(`KI_REFRESH_EVERY` in `.env`, in seconds) it runs `ki-refresh`, which rebuilds only when a checkout under
`/code` has a new commit, or the config changed. It also makes the first build after `up`. Mount git checkouts
(with their `.git`) so it can see new commits; a folder without git is rebuilt only when the config changes.

By hand, or with the older `compose.yml`, run an update after the indexed checkouts change:

```bash
docker compose -f compose.yml exec -T ki ki-refresh        # only when a checkout has a new HEAD
docker compose -f compose.yml exec -T ki ki update         # always
```

Without the `refresh` service, put the first line in the host crontab, once a minute, as in
`examples/server/crontab.txt`.
The server sees the new graph without a restart. One build runs at a time: while another build runs,
`ki update` stops at once with exit code 75 and `busy`. Run it again when the build ends.

A new version of the KI, graphify or qmd is a new image:

```bash
docker compose -f compose.postgres.yml pull
docker compose -f compose.postgres.yml up -d               # recreates the containers
docker compose -f compose.postgres.yml exec -T ki ki update
```

The data volume stays. A new graphify version rebuilds the graphs of every project on the next update.

An agent session keeps the MCP connection it opened. Over HTTP, `up -d` restarts the server and the client
connects again. A stdio server (`ki-mcp`, the file-based prototype) keeps running the old code until the
session restarts. The `version` tool says so: its answer gets a `restart` line when the running process is
older than the installed files.

## The sandbox container (code-mode)

`run_code` runs an agent's program in QuickJS inside Node. On a server without Docker, the KI starts that
Node process itself. With Docker, the sandbox can live in its own container:

- no network (`network_mode: none`);
- a read-only root, no Linux capabilities, `no-new-privileges`;
- none of the KI volumes: no index, no config, no code;
- limits on memory, processes and CPU.

The two containers share one volume with a Unix socket. The sandbox container runs
`sandbox/socket-server.mjs`. It listens on the socket and starts one `runner.mjs` for each connection, with
the same limits as outside Docker: the Node permission model, CPU seconds and open files. The KI server
connects to the socket when `KI_SANDBOX_SOCKET` is set. Each `ki()` call of the program comes back over the
socket and runs in the KI server with the caller's own rights.

The separate container is defined in [`docker/compose.example.yml`](../docker/compose.example.yml) (the profile
`code-mode`); `compose.postgres.yml` does not have it. Copy the service from there into your compose file. To switch it on:

1. Add `code-mode` to `KI_ADDONS` of the `ki` service.
2. Start with the profile: `docker compose -f compose.postgres.yml --profile code-mode up -d`.

Without `KI_SANDBOX_SOCKET`, the KI server starts the runner in its own container. The image has Node and the
sandbox packages, so that works too, with less isolation. When `KI_SANDBOX_SOCKET` is set and the sandbox
container is down, `run_code` answers that the sandbox service does not answer.

`KI_SANDBOX_MAX` (default `4`) limits the programs that run at once. Keep `KI_RUN_SECONDS` the same in
both containers.
