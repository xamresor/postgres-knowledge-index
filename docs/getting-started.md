# Getting started

Knowledge Index (KI) is one Docker stack: Postgres with pgvector, an embedding server and the KI itself. It runs on
your machine or your server and needs no cloud AI keys. You need Docker with Docker Compose.

Short on time? [Let your agent install it](agent-setup.md): one page, one task.

1. **Start the stack.** Put `compose.postgres.yml`, a `.env` (a database password and an API token) and
   `config/ki.projects.toml` in one folder, mount your code under `./code`, then:
   ```bash
   docker compose -f compose.postgres.yml up -d
   ```
   Details and every file: [Docker, Postgres](docker.md#postgres-database-embedding-server-and-ki-in-one-command).
2. **Name your projects** in `config/ki.projects.toml`: the code folders, the docs folder, and for an API its
   route table (its routes become graph edges). Paths are the ones inside the container: `./code` is `/code`,
   `./config` is `/etc/knowledge-index`.
   ```toml
   [[project]]
   name   = "api"
   code   = ["/code/api/app"]
   docs   = "/code/api/docs"
   routes = "/etc/knowledge-index/routes/api.json"   # or an OpenAPI file

   [[project]]
   name   = "web"
   code   = ["/code/web/src"]
   calls  = ["/code/web/src"]      # its API calls are linked to ...
   serves = "api"                  # ... the controllers of this project
   ```
   The image has no PHP. A Laravel app writes its table with `php artisan route:list --json` into
   `config/routes/api.json` ([how](docker.md#route-tables-from-the-app-s-container)); any other backend can
   give an OpenAPI file (JSON or YAML). A project can also come from git: `git = "git@example.com:team/api.git"` with folders relative to the
   repository; the key comes from the environment (SSH agent or credential helper). `ki add <path | url>` writes
   the block for you. The KI reads your code where it is and keeps no copy of it
   ([configuration](configuration.md#the-project-file-ki-projects-toml)).
3. **Build:** `docker compose -f compose.postgres.yml exec ki ki build` (a few minutes the first time).
4. **Connect your agent** to `http://127.0.0.1:8899/mcp` with the header `Authorization: Bearer <KI_API_TOKEN>`,
   for example `claude mcp add --transport http ki http://127.0.0.1:8899/mcp --header "Authorization: Bearer $KI_TOKEN"`,
   then restart the session.
5. **Make ki the first search tool:** install the `ki` skill, the two hooks and the `CLAUDE.md` rule
   ([Install, step 3](install.md#_3-make-ki-the-first-search-tool-required)). Do not stop at step 4: an agent with the tools only
   connected keeps using grep and never calls ki.

That is the whole core. Everything else is optional and off until you turn it on.

Try it first without your own code: the repository ships a small made-up shop. Copy `examples/demo/src` to
`./code` and `examples/demo/config` to `./config`, start the stack and build. Its config reads the shop's route
table from `config/routes/shop-api.json`, so the demo shows 11 route links with no PHP in the image: `contracts_search`
with `orders` links a Vue view's `api.get('/orders')` to `OrderController@index`. `make smoke` runs this whole
path and checks each answer.

Next: [all settings](configuration.md), [the shared server](server.md), [pricing](pricing.md).

::: tip The earlier prototype
A file-based version for one developer, with no Docker, lives in its own repository:
[github.com/xamresor/knowledge-index](https://github.com/xamresor/knowledge-index). It still works.
:::
