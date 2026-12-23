<img src="docs/public/icon-512.png" width="72" height="72" alt="Knowledge Index icon" />

<img width="1470" height="840" alt="KI dashboard: the graph of the demo shop" src="docs/public/dashboard-demo.png" />
# Knowledge Index (KI) — GraphRAG for code

**Documentation: [knowledge-index.sereda.lv](https://knowledge-index.sereda.lv)**: getting started, every setting, the shared server.

Listed in the [MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers?search=io.github.xamresor/postgres-knowledge-index), on [Glama](https://glama.ai/mcp/servers/xamresor/postgres-knowledge-index) and on [LobeHub](https://lobehub.com/mcp/xamresor-postgres-knowledge-index).

**One search over several related code projects and their docs, for AI agents.** In a few minutes it builds a
map of the projects (for example a Laravel API and its Vue or React frontends) and answers what depends on
what, which screen calls which route, how to get from A to B across repositories, and what a pull request
touches. A refresh service checks your checkouts once a minute and rebuilds after a new commit: the change is
searchable in about 1-2 minutes. Agents ask it over MCP. Everything runs on your machine; no cloud AI keys needed.
Links from a frontend call to its endpoint exist for Laravel APIs with Vue or React; the code graph and the docs
search work for other languages too.

Built on [**graphify**](https://github.com/Graphify-Labs/graphify) (AST code graph) and
[**qmd**](https://github.com/tobi/qmd) (on-device Markdown search).

> [!TIP]
> **Using it on your own codebase?** It started on one Laravel API with Vue frontends, so other stacks will hit
> rough edges. Fixes, new language plugins and pull requests are very welcome: open an issue or a PR.

## See it first: the demo

A small built graph of a made-up shop ships with the repo:

```bash
make demo         # open the demo dashboard (python3 only, nothing to build)
```

Red edges are routes: a Vue view's `api.get('/orders')` linked to the controller method that serves it.

## Quick start

KI is one Docker stack: Postgres with pgvector, an embedding server, the KI server and a refresh service that
rebuilds the index when a repository gets a new commit. You need Docker with Docker Compose.

```bash
# a folder with docker/compose.postgres.yml, .env (two random secrets) and config/ki.projects.toml
docker compose -f compose.postgres.yml up -d
```

Projects are attached by a path or by git (`ki add <path | url>`). The KI reads the code where it lives and
keeps no copy: its data folder holds only the index and a rebuildable cache.

The first build runs by itself. The MCP server answers on `http://127.0.0.1:8899/mcp` with the token from `.env`.
Every step and file: [Getting started](docs/getting-started.md). Or let your agent do it in one task:
[docs/agent-setup.md](docs/agent-setup.md).

The earlier file-based prototype (one developer, no Docker) lives in its own repository:
[github.com/xamresor/knowledge-index](https://github.com/xamresor/knowledge-index).

## What the agent gets

| Tool | Answers |
|---|---|
| `contracts_search` | a route: its controller, middleware and every file that calls it |
| `graph_explain` | one symbol and all its connections |
| `graph_affected` | what depends on a symbol, across repositories |
| `graph_routes` | several ways from A to B, with the routes on the way |
| `review_context` | a diff: what changed, what depends on it, the routes and screens it reaches, the docs to check |
| `search` | docs and code by meaning |
| `docs_get` | a document by path; with Postgres it needs the add-on `docs-text` (off by default), else read the file in your checkout |
| `grep` | exact text with a regular expression over code and documents: lines with context, only the files, or counts. The code needs the checkouts on the server or the add-on `code-grep` |
| `repo_map` | a first look at a project: what most of the code leans on; with `unused`, dead-code candidates |

Long answers come in pages with a cursor; `connections` and `problems` show the service map and its gaps.

### Real answers

KI 0.20.2 on the public [koel](https://github.com/koel/koel) repository (Laravel API + Vue frontend), indexed as
two projects. Each picture is the text an agent gets, cut where it gets long.

<img width="930" alt="contracts_search: playlist collaboration routes, their controllers and the frontend lines that call them" src="docs/public/answers/contracts-search.png" />

<img width="930" alt="graph_affected: what depends on PlaylistService, with file and line" src="docs/public/answers/graph-affected.png" />

<details>
<summary>Two more: <code>search</code> over the docs and <code>repo_map</code></summary>

<img width="930" alt="search: the docs that answer how a user shares a playlist" src="docs/public/answers/search.png" />

<img width="930" alt="repo_map: domains and the classes most of the code leans on" src="docs/public/answers/repo-map.png" />

</details>

## PDF, scans and office files

KI reads documents as well as code; a project can also be documents only. Put the files in the project's docs folder,
and the build turns them into text and indexes it. This is part of the open core.

| Files | Read with |
|---|---|
| PDF with a text layer | `pdftotext` (`bin/parsers/pdf_text.py`) |
| Scanned PDF, PNG, JPEG, TIFF | OCR with Tesseract (`bin/parsers/pdf_ocr.py`) |
| Word, ODT, RTF, EPUB | `pandoc`, and `catdoc` for the old `.doc` |
| Excel, PowerPoint, mail, HTML, CSV, plain text | KI itself, no extra tool |

A PDF is tried as text first. Only when it has almost none does OCR read it. Text from OCR is marked
`confidence: OCR`: it can have wrong letters, so check a quote or a number against the scan.

The Docker image has these tools, with English OCR. For another language, build the image in a checkout with its Tesseract
package, here Latvian:

```bash
docker build --build-arg EXTRA_PACKAGES="tesseract-ocr-lav" -t knowledge-index:local .
```

Then set two lines in `.env`:

```bash
KI_IMAGE=knowledge-index:local
KI_OCR_LANGS=lav
```

Put the language of the scans first. On 62 pages of Latvian scans, `lav` alone kept 99.8% of the letters with diacritics,
`eng+lav` 95.1% ([how it was measured](docs/tuning.md)). Page limits, parallel pages and the switch that turns OCR off are in the
[configuration reference](docs/configuration.md); all formats are in [Design](docs/design.md#document-formats-one-plugin-per-format).

## Add-ons

Off until you install them; an add-on that is off adds no tool, page or route.

| Add-on | `ki addon install …` gives | Needs |
|---|---|---|
| `tool-multicall` | `batch`: several tool calls in one request | — |
| `code-mode` | `run_code`: a small program that calls the tools, in a sandbox | Node 22+ |
| `code-grep` | `code_grep`: exact text search over the indexed code | — |
| `docs-text` | the document text on the server, for snippets and `docs_get` | Postgres |
| `fast-routes` | `graph_routes` on a Rust core, 2-3x faster (paid for company use) | graphify via uv or pipx |
| `metrics` | `GET /metrics` for Prometheus, Grafana or PMM (paid for company use) | — |
| `audit` | an Audit tab: sign-ins, admin actions, every tool call with user and argument (paid for company use) | the admin pages |
| `scip` | precise edges from SCIP indexes (paid for company use) | a SCIP indexer or a ready `index.scip` |
| `datadict` | the meaning of each table (paid for company use) | a `datadict/<project>.toml` file |
| `docs-cards` | Experimental: an index card per document, filled by your model from your schema: `docs_filter` lists every document with a given fact or clause. `docs_scan`, a pass over every document for other topics, is off by default (paid for company use) | Postgres, a card schema, a model |

The first four are part of the AGPL core. The paid ones are free for personal use: see the License section.
`ki addon list` shows what is on, `ki addon remove <name>` switches one off. The admin pages (`/admin`:
status, charts, usage, sign-in clients, settings) are part of the core: on a shared server they need
`KI_ADMINS` or an access plugin with roles. An add-on can also live
outside this repository, under its own licence: `ki addon install <folder with plugin.py>` (see
`bin/plugins.py` for the names and hooks a plugin defines). A team server with browser
sign-in and access per project: [docs/server.md](docs/server.md); it asks your own system who may see
what through two webhooks, [docs/access-protocol.md](docs/access-protocol.md).

## More

- [The documentation site](https://knowledge-index.sereda.lv): everything below, with search, and the
  [configuration reference](https://knowledge-index.sereda.lv/configuration) of every setting.
- [Install and configure](docs/install.md): requirements, the configuration, the dashboard, wiring the KI
  into each project.
- [The shared server](docs/server.md): sign-in, access per project, speed, admin pages, metrics.
- [Single sign-on](docs/sso.md): sign-in with Okta, Entra ID, Google or Keycloak (OpenID Connect), and SCIM
  provisioning.
- [Review context on pull requests](docs/server.md#review-context-on-pull-requests): what a branch touches.
- [Writing docs the KI can use](docs/documentation-guide.md), and the `doc-organization` skill that
  applies it.
- [Design](docs/design.md): where it sits among similar tools, the plugins, the rules, the roadmap.
- [Security and data flow](docs/security.md): what the KI stores, what leaves your server, how to check the
  image signature, short answers to a security questionnaire. Vulnerabilities: [SECURITY.md](SECURITY.md).
- [Changelog](CHANGELOG.md).
- [Stem Cell](https://github.com/xamresor/stemcell): our second open-source project, small AI workers on your own
  server ([site](https://stemcell.sereda.lv)).

## License

[AGPL-3.0-or-later](LICENSE): free software, use, study, share and modify it. Copyright (C) 2026 Romans Sereda
(author and maintainer). Commercial licences: SIA Mariman, under an exclusive licence from the author. Changed
versions must stay under the AGPL, and that includes running a changed KI as a service for other people: its users
can then ask for the source of what they use. Versions up to 0.13.0 were released under GPL-3.0-or-later.

The core and the add-ons `code-grep`, `docs-text`, `code-mode` and `tool-multicall` are AGPL: free for anyone,
companies too. Ten optional add-ons in `addons/` (`scip`, `audit`, `metrics`, `datadict`, `fast-routes`,
`co-change`, `api-breaking`, `triage`, `review`, `docs-cards`) are under the Business Source License 1.1: free for personal and
non-commercial use; a company that uses them in its work needs a license for one named holder: EUR 15 per seat per
month, or EUR 150 per seat per year, excl. VAT, sold by SIA Mariman (registration no. 40203317803, Latgales iela 315-31, Rīga,
Latvia). A free 30-day trial key covers all of them. See [docs/licenses.md](docs/licenses.md).

Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). A first pull request asks you to sign the
[CLA](CLA.md) once, by a comment.
