# Configuration reference

Every setting in one place. Knowledge Index reads two kinds of settings:

- **the project file** `ki.projects.toml`: which projects to index and how they connect;
- **environment variables** `KI_*`: where files live, how the servers behave, what is switched on.
- **`<config>/settings.json`**: the few settings an admin changes on the running server, on the Settings
  page of `/admin` (see below). The env variable of such a setting wins over the file.

`ki --version` prints where the project file and the data folder are. A setting that is not set takes the
default shown here.

Many search and build settings can also differ per project: a project names a profile or its own values in
`ki.projects.toml` (`profile`, `[project.settings]`, below). [Tuning](tuning.md) lists those settings with
what each costs, and `ki settings show <project>` prints each value and where it came from. The env variable
is then the server's value, under the project's.

## The project file: `ki.projects.toml`

One `[[project]]` block per project. Only `name` is required; a project with `docs` and no `code` is a
docs-only project. The file is TOML (read with Python's `tomllib`): lists can span lines, strings can
use single quotes, and `#` inside a quoted path is part of the path. A path must not contain `|` or
`,`. A file that is not valid TOML stops the build with the line of the error.

```toml
[[project]]
name   = "api"
code   = ["/srv/shop/api/app"]
docs   = "/srv/shop/api/docs"
routes = "/srv/shop/api"

[[project]]
name   = "web"
code   = ["/srv/shop/web/src"]
calls  = ["/srv/shop/web/src"]
serves = "api"

[[project]]
name   = "billing"
git    = "git@example.com:team/billing.git"   # a git project: folders are relative to the repository
branch = "main"
code   = ["app"]
```

**The KI never keeps a copy of a project.** Code and docs are read where they live, through one filter
(`bin/project_files.py`); the data folder holds only the index and temporary build folders that the end
of each build removes (`.build-src/`, `.build-docs/`) and a rebuildable cache (`cache/`). Attach a project
by a path (also a symlink: `ki add <path>`) or by git (`ki add <url>`); `ki remove <name>` takes it out
again, and `ki clean` deletes everything the KI generated. A whole organisation or group comes in through a
`[[source]]` block and `ki sync` (below).

`ki coverage` (also printed by `ki status`) shows, per project, the extensions of its files, how many,
and the level the KI gives each one: `ast` (symbols and calls from graphify), `routes`, `calls`, `data`
for code; `text` (docs search) and `links` (a graph node) for documents; `scip` where a SCIP index of the
project covers the files ([SCIP](tools.md#scip-precise-calls-and-references-add-on-scip)). A file no parser
takes is listed with the reason.

| Key | Type | Description |
|---|---|---|
| `name` | string | The project's name in answers and in access rules. Letters, digits, `-` and `_`, starting with a letter or a digit (it is a folder name under `cache/graphs/` and in the build folders). Required, unique, and not `db` or `domain` (the build uses those for its own nodes). When the KI has its own `docs/` folder, not the name of that folder either (`KI_SELF_DOCS_NAME`, default `ki`). A key the build does not know (for example `serve`) gives a warning. |
| `code` | list of paths | Folders whose code goes into the graph, read where they live. `vendor`, `node_modules`, `storage`, `public`, `tests`, `graphify-out`, build output, images, fonts, source maps, minified files, `*.json` and `*.lock` are left out. Secrets are never read: `.env` and `.env.*` (except `.env.example`), key and credential files and data dumps by name (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `.npmrc`, `.pypirc`, `.netrc`, `.htpasswd`, `.git-credentials`, `*.tfvars`, `*.tfstate*`, `*.kdbx`, `*.sqlite`, `*.dump`, dumps named as dumps (`*dump*.sql`, `*backup*.sql`, `*.sql.gz`), `docker-compose.override.yml`, `secrets.*`, credentials files that are data (`credentials.json`, `.yml`, `.txt`, `*.enc` and the like; a `credentials.ts` module stays)) and `bootstrap/cache/` (it holds the DB password and `APP_KEY` after `config:cache`; also when the listed folder is `bootstrap` itself). This filter (`bin/project_files.py`) is the only one, so the graph is the same in a checkout, a pip install and Docker, and code_grep, repo_map and the enrichers see the same files. A file is seen as `<folder name>/...`, so two folders of one project must have different folder names. A link that points out of its folder, device files and pipes are left out. A missing or empty folder, or a file that cannot be read, is an error: the project keeps its previous graph, and the build exits non-zero. A folder with files but no code among them (a mailbox, records in YAML) is not an error: the project gets an empty graph, and `code_read`, `code_grep` and `file_info` answer for its files. A listed folder may be a symlink to the real one, and it is taken whatever its name (`public`, `build`); the excludes apply inside it. graphify needs one folder that holds all code folders, so it reads a filtered copy in `<data>/.build-src/<name>/` that is removed as soon as graphify ends. |
| `docs` | path | The docs folder: Markdown is searched; PDF, Word, Excel, PowerPoint, ODT, RTF, EPUB, mails (`.eml .msg`), signed containers (`.edoc .asice`), subtitles (`.srt .vtt`), scans and text files (`.txt .rst .adoc .org .html .ipynb .csv .tsv`; all formats: [design](design.md)) are extracted to text first (`docs/guide.pdf` is searched as `docs/guide.pdf.md`). A symlink that points out of the folder is not indexed. A file or folder with the name of a secret (the list under `code`: `secrets.md`, `credentials.txt`, `*.pem`, `prod-dump.sql` and the like) is not indexed and not read. Text files in test data and build output folders (`test`, `tests`, `fixtures`, `out`, `dist`, `build`, `tmp`, `logs` and the like) are left out. |
| `routes` | path | A Laravel app folder: its `routes/*.php` files give the route table (the build does not run the app; `KI_ROUTES=artisan` asks for `php artisan route:list --json` instead), and its routes become graph edges. Its `database/migrations` give the foreign-key edges between tables. Eloquent relations and `$table` are resolved inside each project; two projects that declare the same table name share one `db::<table>` node. A path that ends in `.json` is a ready route table instead ([Docker](docker.md#route-tables-from-the-app-s-container)); the migrations are then read from `database/migrations` next to the first code folder. A path to an OpenAPI 3 or Swagger 2 file (`.json`, `.yaml`, `.yml`) gives the route table of a backend of any kind: each path and verb is a route, the first server URL (or `basePath`) is put in front, and `x-handler` (`"app/items.py:create_item"`) or else `operationId` names the function that serves it, found by name in the project's graph. The Docker image reads YAML; elsewhere YAML needs PyYAML for `python3`, or give the spec as JSON. An app folder without `artisan` (Go, Python, Java, C#, Rust) is read from its source without running it: the route calls in the Go code (chi, gin, echo, gorilla/mux, net/http, and routers built the same way), or the Django URL lists, DRF routers and FastAPI/Flask/aiohttp decorators in the Python code, Spring and JAX-RS in Java and Kotlin, ASP.NET Core in C#, actix-web and axum in Rust; each route names its handler function (`bin/code-routes <folder>` prints the table). An output that is not a JSON list keeps the previous table. |
| `calls` | list of paths | Folders with frontend or backend code whose HTTP calls are linked to the routes of `serves`. |
| `serves` | string or list | The project(s) whose routes these calls go to, e.g. `"api"` or `["api", "billing-api"]`. Each one must be a project of this file with `routes`. |
| `git` | string | A git project: the repository URL (`https://...`, `ssh://...`, `git@host:path`, or a local path). Each build fetches the branch into a one-commit mirror with no history (`<data>/cache/git/<name>.git`) and checks the branch out into `<data>/.build-src/git/<name>/<repo>/` for that build only. `code`, `docs`, `routes` and `calls` are then relative to the repository; no `code` means the whole repository. Keys come only from the environment (SSH agent, a git credential helper, `GIT_ASKPASS`); git never prompts, and a URL with a password is refused. A failed fetch keeps the previous graph. `ki-refresh` asks the remote with `git ls-remote`. With the add-on `code-grep` on, a checkout stays in `<data>/cache/code-grep/<name>/` for code_grep; switched off, it is removed. `routes` must then name a ready `.json` route table or an OpenAPI file (a checkout has no `vendor/` for artisan). |
| `branch` | string | The branch of a `git` project (default: the remote's default branch). |
| `keep_repo` | `true` / `false` | For a `git` project. Off (the default): the data folder holds a one-commit mirror, and the checkout lives only while the build runs. On: the repository stays in `<data>/cache/repos/<name>/` between builds as a full clone with its history; the add-on `co-change` reads its `git log` and `code_grep` searches it in place. It is also what gives an answer the last commit, the signature and the blame of a file (`provenance: "git,blame"`, [Provenance](tools.md#provenance-where-an-answer-came-from-as-data)): without it only the size and hash of the file are reported. The build resets its work tree to the branch each time. Switching it off removes the kept repository at the next build. |
| `profile` | string | A named set of search and build settings ([tuning](tuning.md)): a shipped one (`default`, `code`, `contracts`, `legal`, `scans`, `notes`) or your own in `<config>/profiles.toml`. An unknown name stops the build. |
| `[project.settings]` | table | The project's own values of the settings with scope `project` ([tuning](tuning.md)), e.g. `ocr_langs = "lav"`. They win over the profile and the server. A server setting, an unknown key or a value that is not allowed stops the build; `ki settings check` lists them. |
| `graph_out` | `"data"` or `"project"` | Where graphify's own result for this project goes (default `"data"`, or `KI_GRAPH_OUT`). `"data"`: `<data>/cache/graphs/<name>/graphify-out`; nothing is written into the project. `"project"`: `<project>/graphify-out`, where `<project>` is the real folder behind the one code folder (also through a symlink) or the folder that holds all code folders. The build writes only that folder there, and a read-only project fails loudly (no fallback to the data folder). It is that project's own graph: no node, edge, route or doc of another project, no cross-project edge. The merged graph, the cross-project edges and every index stay in the data folder (and Postgres), behind the access filter. Not for a `git` project. |

### Projects from a code host: `[[source]]`

A `[[source]]` block names an organisation or a user on GitHub, a group on GitLab, a workspace on Bitbucket
Cloud, a project on Bitbucket Data Center, or an organisation or a user on Gitea (also Forgejo and Codeberg).
Every repository of it becomes a git project, with no `[[project]]` block to write. `ki sync` asks the host's
REST API for the list and writes it to `<data>/synced-projects.json`. That file is generated: `ki sync`
rewrites it, and nothing rewrites `ki.projects.toml`. The build reads both.

```toml
[[source]]
host    = "github"                       # github | gitlab | bitbucket | gitea
org     = "acme"                         # GitHub org or user; GitLab group path, e.g. "acme/backend"
include = ["api-*", "web"]               # repository names (GitLab: the path under the group); default ["*"]
exclude = ["*-old"]

[[source]]
host      = "gitlab"
url       = "https://gitlab.example.com" # a self-hosted GitLab or GitHub Enterprise
org       = "platform"
prefix    = "pl-"                        # project names become pl-<repository>
token_env = "KI_PLATFORM_TOKEN"          # default KI_GITHUB_TOKEN / KI_GITLAB_TOKEN

[[source]]
host = "bitbucket"
org  = "acme-workspace"                  # Bitbucket Cloud: the workspace

[[source]]
host = "bitbucket"
url  = "https://bitbucket.example.com"   # Bitbucket Data Center / Server
org  = "PLAT"                            # the project key

[[source]]
host = "gitea"
url  = "https://codeberg.org"            # required: Gitea, Forgejo or Codeberg
org  = "acme"
```

| Key | Type | Description |
|---|---|---|
| `host` | `"github"`, `"gitlab"`, `"bitbucket"` or `"gitea"` | Required. |
| `org` | string | Required. GitHub: the organisation (a user account works too). GitLab: the group with its full path; subgroups are included. Bitbucket Cloud: the workspace. Bitbucket Data Center: the project key. Gitea: the organisation (a user works too). |
| `url` | string | The host's web address. Default `https://github.com`, `https://gitlab.com` or `https://bitbucket.org`; required for Gitea. The API is `https://api.github.com` or `<url>/api/v3` (GitHub Enterprise), `<url>/api/v4` (GitLab), `https://api.bitbucket.org/2.0` (Bitbucket Cloud) or `<url>/rest/api/1.0` (any other Bitbucket address: Data Center), `<url>/api/v1` (Gitea). No user or password in it. |
| `api_url` | string | The API address, when it is not the default above. For Bitbucket, an address that ends in `/2.0` speaks the Cloud API; any other speaks the Data Center API. |
| `include` / `exclude` | list of patterns | Shell patterns (`*`, `?`, `[...]`) on the repository name; on GitLab on its path under the group (`backend/*`); on Bitbucket on the repository slug. A repository must match an `include` and no `exclude`. |
| `archived` | `true` / `false` | Include archived repositories. Default `false`. Bitbucket Cloud has no archived repositories. |
| `forks` | `true` / `false` | Include forks. Default `false`. |
| `mirrors` | `true` / `false` | Gitea only: include mirrors of other repositories. Default `false`. |
| `prefix` | string | Put in front of every project name of this source. A repository's project name is its name (GitLab: its path under the group, `/` becoming `-`; Bitbucket: its slug), with characters other than letters, digits, `-` and `_` turned into `-`. |
| `docs` | string | The docs folder in each repository. Default `docs`. A repository without it is fine. The `README.md` at the top of the repository is indexed too, unless the docs folder has its own README. |
| `clone` | `"https"` or `"ssh"` | Which clone URL to use. Default `https`. With `ssh` the key comes from the SSH agent, as for any git project. |
| `token_env` | string | The name of the environment variable that holds the token. Default `KI_GITHUB_TOKEN`, `KI_GITLAB_TOKEN`, `KI_BITBUCKET_TOKEN` or `KI_GITEA_TOKEN`. |
| `user_env` | string | The name of the environment variable that holds the user name git gives with the token. Default `KI_BITBUCKET_USER` for Bitbucket, none for the others. Unset, git uses the host's fixed name (see below). |
| `max_repos` | number | The most repositories this source may give after the filters. Default `500`. More is an error: the source keeps its previous list. |

**What a synced repository becomes.** A git project with `name`, `git` (the clone URL), `branch` (the
repository's default branch) and `docs`. The code is the whole repository, through the same file filter as
every project (`bin/project_files.py`). Empty repositories are left out. Bitbucket Data Center lists no
default branch: its projects have none, and the build fetches the remote's `HEAD`; it also cannot tell an
empty repository. The build finds that out itself: a repository with no commit yet is skipped with one line
and is not an error, on any host. For the personal repositories of a Data Center user, give `org = "~name"`. The user name Bitbucket puts
in a clone link (`https://ann@...`) is dropped.

**Hand-written blocks win.** A `[[project]]` with the same name as a synced repository is used instead of
it. To change how one repository is indexed (`code`, `routes`, `calls`, `serves`, `keep_repo`), write a
`[[project]]` block with its name and `git` URL.

**What `ki sync` changes.** A new repository is added to the list. A repository that is gone from the host
(deleted, renamed, archived, now excluded) leaves the list, and its build data goes as with `ki remove`:
its graph, mirror and checkouts. A hand-written project is never touched. A source taken out of the config
takes its projects out at the next build, and its build data at the next `ki sync`. Then run `ki update`,
or let `ki-refresh` do both.

**`ki update` syncs when a sync is due.** With `[[source]]` blocks, `ki update` runs `ki sync` first when
`KI_SYNC_INTERVAL` seconds have passed since the last try (or there was none). A `ki-refresh` tick syncs and
then runs `ki update`, so the host is asked once. A failed sync prints a warning, and the update goes on with
the previous list. `ki sync` by hand always asks the host.

**A failed sync never empties the list.** A source whose listing fails keeps its previous projects, and
`ki sync` exits 1 with the reason: a rate limit (with the time to try again), a timeout, an HTTP error,
more than `max_repos` repositories, more than 200 pages, or an empty answer where the last sync had
repositories. The list notes the error of that source.

**Tokens come only from the environment.** The token goes into the request header (`Authorization: Bearer`
on GitHub and Bitbucket, `PRIVATE-TOKEN` on GitLab, `Authorization: token` on Gitea) and nowhere else: not the config (a `token` key is refused), not
the list, not a log or an error message. It is sent only over https, or over http to this machine. A
redirect or a next page on another host is not followed. Without a token, GitHub lists public repositories
only, with a limit of 60 requests an hour. For the clone and fetch of a private repository, the build gives
git a credential helper through `GIT_CONFIG_*` variables of its own process. The helper reads the same
variable when git asks for a password: the token is in no file, no URL and no command line. It applies to
the host of the source (scheme, name and port), so a hand-written git project on that host gets it too. An
empty helper is put in front of it, so a `store` helper of the user's git config does not save the token.

The user name git gives with the token over HTTPS, per host:

| Host | Token | Git user name |
|---|---|---|
| GitHub | a personal or fine-grained token | `x-access-token` |
| GitLab | a personal, group or project token | `oauth2` |
| Bitbucket Cloud | a workspace, project or repository access token, or an API token (not an app password: Atlassian retires them in 2026) | `x-token-auth`; or the account's user name in `KI_BITBUCKET_USER` |
| Bitbucket Data Center | a project or repository HTTP access token | `x-token-auth` |
| Bitbucket Data Center | a personal HTTP access token | the user's name in `KI_BITBUCKET_USER` |
| Gitea, Forgejo | a personal token | `ki` (any name works: the server reads only the token) |

The listing sends every Bitbucket token as `Authorization: Bearer`: Atlassian accepts an API token that
way too, so the account e-mail of the Basic form is not needed.

**Access from the git host.** Each entry of `synced-projects.json` also records `host`, `path` (the full
repository path, `acme/api`) and `visibility` (`public`, `private`, `internal`). With `KI_HOST_ACCESS=on`, the
people who may read a repository on the host see its project in the KI ([the shared server](server.md#access-from-the-git-host)).

| Variable | Default | Description |
|---|---|---|
| `KI_GITHUB_TOKEN` / `KI_GITLAB_TOKEN` / `KI_BITBUCKET_TOKEN` / `KI_GITEA_TOKEN` | — | The token of a source (or the variable its `token_env` names). Give it read access only: it must list the repositories and read their code. GitHub: a fine-grained token with Contents and Metadata read. GitLab: `read_api` and `read_repository`. Bitbucket and Gitea: read access to the repositories (the names of the permissions differ between versions; see the host's own page). |
| `KI_BITBUCKET_USER` | — | The git user name for a Bitbucket personal token (or the variable a source's `user_env` names). Not a secret, but it lives in the environment next to the token, not in the config. |
| `KI_SYNC_INTERVAL` | `3600` | Seconds between two syncs that `ki-refresh` and `ki update` run (`logs/sync.stamp` holds the time of the last try). `0` = every tick, `off` = never; `ki sync` by hand works always. The output of the last one is in `logs/sync.log`. |
| `KI_SYNC_TIMEOUT` | `30` | Seconds one API request may take (also for the host access run). |
| `KI_HOST_ACCESS` | `off` | `on`: a synced project opens to the people who may read its repository on the host ([access from the git host](server.md#access-from-the-git-host)). Needs the users plugin (`contrib/users`). The tokens need more rights than for the listing; see that section. |
| `KI_HOST_ACCESS_MODE` | `union` | `union`: the projects an admin gives plus the ones the host gives. `host-only`: a synced project needs both; a hand-written project needs the admin's grant only. A project is synced when the snapshot or `synced-projects.json` names it; when that list cannot be read, every project needs a host grant (a missing file means nothing was synced yet). Any other value counts as `host-only`. |
| `KI_HOST_ACCESS_INTERVAL` | `900` | Seconds between two runs on the `ki-refresh` tick (`logs/host-access.stamp`; `0` = every tick). `ki sync`, `ki host-access` and "Sync now" run at once. The output of the last tick run is in `logs/host-access.log`. |
| `KI_HOST_ACCESS_STALE_HOURS` | `24` | A project whose host gave no good answer for this long gives no host grant, and the Users tab shows it in red. Hand grants stay. |
| `KI_HOST_ACCESS_MAX_WAIT` | `60` | The longest rate-limit wait (seconds, from `Retry-After` or `X-RateLimit-Reset`) that a run sits out before it asks again, up to 3 times per request. A longer one fails the project, which keeps its last good answer. |
| `KI_HOST_ACCESS_EMAILS` | `gitlab,bitbucket` | The hosts whose member e-mail addresses match a KI user name. `none` = logins only. Add `gitea` only when your Gitea confirms addresses. GitHub gives none. |

## Where files live

| Variable | Default | Description |
|---|---|---|
| `KI_HOME` | — | One folder for data and config together, e.g. `/srv/ki`. Overrides the two below. |
| `KI_DATA` | `~/.local/share/knowledge-index` (a checkout: the checkout) | Built graphs and indexes, the build cache (`cache/`: per-project graphs, git mirrors), logs, counters, add-on state, the project list of `ki sync` (`synced-projects.json`), the snapshot of access from the git host (`host-access.json`). No copy of a project's code or docs: the temporary build folders `.build-src/` and `.build-docs/` are removed at the end of each build. |
| `KI_CONFIG` | `~/.config/knowledge-index` (a checkout: the checkout) | `ki.projects.toml`, `ki.hubs.txt`, `admins.txt`, `settings.json`. |
| `KI_COLLECTION` | `ki` | Prefix of the docs search collections (`ki-<project>`). |
| `KI_SELF_DOCS_NAME` | `ki` | Project name for a checkout's own `docs/` folder. |
| `KI_ALIASES` | the shipped table | Alias table for search (`term = synonym, synonym`). |

## Building the index

| Variable | Default | Description |
|---|---|---|
| `KI_FORCE` | `0` | `1` rebuilds every project and every step, as `ki build` does. `ki update` otherwise skips what did not change. |
| `KI_EXTRACT` | `1` | `0` skips text extraction from PDF, DOCX and scans, and removes the extracted files. With `1`, a file whose size and mtime did not change is not extracted again. A PDF without a text layer goes on to OCR when `tesseract` is installed. A failed file is tried again when it changes or a new parser for it is installed; a timeout is tried again on the next build. |
| `KI_IN_CODE_DOCS` | `1` | `0` leaves out the documents inside the code folders (Markdown, PDF, Word, ODT, RTF, reST, AsciiDoc next to the code, e.g. a package README or a vendor's API spec). With `1` they are indexed with the project's docs under `ki-in-code/`, and a doc hit names the file in the code folder. |
| `KI_MAP` | `1` | Postgres mode. `0` skips the map of the code: one page per domain and project written from the graph (routes and their frontend callers, classes by kind with file:line, tables, links to other domains; another project shows only as the far end of an HTTP call, and only when the build runs under `contracts: all`), kept in `<data>/map/<project>/` and indexed with the docs under `ki-map/`, so a question in plain words finds the code also where nobody wrote docs. |
| `KI_EXTRACT_MAX_MB` | `200` | A document larger than this is not extracted. |
| `KI_EXTRACT_MAX_OUTPUT_MB` | `20` | The text that one run of an extraction tool (`pandoc`, `pdftotext`, `tesseract`) may write, and the size of every file it writes. Longer output is cut, and the extracted file says so. |
| `KI_EXTRACT_MAX_MEM_MB` | `2048` | The memory (data segment) of one run of an extraction tool. A document that needs more (a zip bomb in a `.docx`, a PNG of huge size in pixels) fails and is reported, and the build goes on. |
| `KI_OCR_LANGS` | `eng` | Tesseract languages for scans, in the order tried, e.g. `eng+lav+rus`. The order matters: put the language of the scans first; for Latvian scans `lav` alone kept the most letters with diacritics ([tuning](tuning.md)). Per project. |
| `KI_OCR_MAX_PAGES` | `200` | OCR reads at most this many pages of a scanned PDF and says when it stopped early. Per project. |
| `KI_OCR_JOBS` | `auto` | Pages of one scan read side by side; the text keeps the page order. `auto`: half the cores, at most 4. Memory at worst: jobs x `KI_EXTRACT_MAX_MEM_MB`. Per project. |
| `KI_OCR` | `on` | `off`: the build reads no scan and no picture, and drops the text it read from them before. Text layers of PDF files are still read. Per project. |
| `KI_DOCS_NUMBER_TERMS` | `on` | Experimental: Postgres mode: a number written with dots, dashes or slashes (`2021-43-01`, `4.1`) is also stored as one keyword term. A change is noticed by the next build, which writes the keyword terms again (nothing is embedded again). Per project. |
| `KI_QMD_BACKEND` | asked once, then remembered | Embeddings: `llama` (on device), `none` (keywords only) or `other` (your own command). |
| `KI_QMD_EMBED_CMD` | — | With `other`: the command that computes embeddings. |
| `KI_REFRESH_WAIT_LOCK` | — | `ki-refresh` waits while your deploy holds this lock file. `ki-refresh` builds when a git HEAD, the config, `ki.hubs.txt`, the KI `VERSION` or a route table (`KI_ROUTES_DIR/*.json`, or a `routes` that names a `.json` file) changed, or when it never built; `ki-refresh --force` runs `KI_FORCE=1 ki update`. While a build runs (or the wait lock is held), `ki-refresh --force` starts nothing: it exits with code 75, writes `busy: ...` on stderr and one line in `logs/refresh.log`. A route table outside `KI_ROUTES_DIR` counts by its content hash (over 64 MB: size, inode and the mtime in nanoseconds). |
| `KI_REFRESH_FOLDERS` | `on` | Experimental: `ki-refresh` also builds when a `code` or `docs` folder that no git repository tracks changes: it compares the names, sizes and times of the files on each tick. `off`: only git HEADs and the other inputs count. Work in a git checkout counts once it is committed. |
| `KI_REFRESH_ACK` | — | Set by the admin "Rebuild" button, not by you: the file into which `ki-refresh` writes its pid once it holds the build lock and starts the build. The button says "started" only after that line. |
| — | `<data>/logs/update.lock` | Not a setting: the build lock. `ki build`, `ki update`, `ki graph`, `ki label`, `ki docs` and `ki-refresh` hold a `flock` on this file while they build, so only one build runs at a time. A second build stops at once with exit code 75 and `busy: ...` on stderr. The file stays after the build; test the lock (`flock -n <file> true` fails while a build runs), not the file. |
| `KI_ROUTES` | — | How a Laravel app's routes are read. Unset or `static`: from its `routes/*.php` files; the build never runs the indexed app. Routes, resources, groups with prefix, middleware, name and controller, and the prefixes `RouteServiceProvider` or `bootstrap/app.php` give a file; not routes built in loops or from config. `artisan`: run `php artisan route:list --json` in the app folder, which finds those too. The app then runs as the KI's user, so use it only for code you trust; it gets an emptied environment (`PATH`, `HOME`, `LANG`, `TMPDIR`, `LOG_CHANNEL=null`: no `KI_*` variable, no database URL, no token), and when it fails the files are read. Before 0.21.0 `artisan` was the default. |
| `KI_ROUTES_DIR` | — | A folder with ready route tables, `<project>.json`. A project with `routes` reads its table there instead of running `php artisan route:list`. The file may also be an OpenAPI document in JSON. |
| `KI_EMBED_RELEASE` | `auto` | Postgres mode: after a docs sync that embedded at least one chunk, restart the embed unit so that it gives its memory back. `bin/embed_server.mjs` keeps the shared GPU memory of a large batch (about 5 GB after a full build on an integrated GPU) until a restart; the next request loads the model again (about 1.5 s). `auto` restarts the user unit `ki-embed.service` only when `systemctl` exists, the unit runs, `KI_EMBED_URL` points at it (a local host and the unit's `KI_EMBED_PORT`, default 11435), and the unit belongs to this instance: its `KI_HOME`, or else its working folder, is this instance's data folder. A unit of another instance is left alone, and the build prints a line that says how to restart it. `off` never restarts. Any other value is the name of the user unit to restart, whoever owns it. A failed restart is a line in the build output, never a failed build. A docs search during the restart answers from keywords, and so do the searches of the next 30 seconds. |
| `KI_EMBED_TIMEOUT` | `60` | Postgres mode: seconds a build waits for one request to the embedding server. |
| `KI_EMBED_QUERY_TIMEOUT` | `10` | Postgres mode: seconds a docs search waits for the vector of the question. Past it the answer comes from keywords and says so. After no connection or a 5xx, or no answer from a server that does not answer `GET /models` within a second either, the server is left alone for 30 seconds: searches answer from keywords at once, then one search tries the server again. A server that is only slow is asked again by the next search; after three timeouts in a row with no answer in between it is left alone too. At most 4 questions are sent to it side by side. A build sends smaller requests to a slow server (8 texts at most, about 0.3 of this time each), so that questions get their turn. Raise it when the model takes longer than this to load at the first question. |
| `KI_EMBED_THREADS` | — | `bin/embed_server.mjs`: the number of CPU threads. Unset: the cores and the CPU quota the process really has (in a container these can be fewer than the machine's), less one or two that stay free for other programs. All cores are no faster on an idle machine and several times slower on a busy one. |

## Answers

| Variable | Default | Description |
|---|---|---|
| `KI_DOCS_MODE` | `light` | Docs search: `light` (no reranker, ~650 MB RAM), `full` (LLM reranker, slow on a CPU), `bm25` (keywords, ~70 MB). |
| `KI_CHUNKING` | `sections` | Postgres mode: how a document is cut into vectors at build time. `sections` = one chunk per section, with its heading path in front (about 300-400 tokens); `qmd` = qmd's 900-token chunks with an overlap. Cut from the files, so it works with the `docs-text` add-on off. Changing it takes a rebuild (`ki build`). |
| `KI_DOCS_FUSION` | `sum` | Postgres mode: how keyword and vector results are joined. `sum` = one keyword list (BM25 summed over the question's words) plus the vector list, equal weights; `qmd` = qmd's way (a list per word, first one double, a bonus for a first place). |
| `KI_DOCS_REFUSE` | `on` | Experimental: `search` says "not found" when the best document holds too few of the question's words ([tools](tools.md#when-search-finds-nothing-that-fits)). `off`: the nearest hits as they are. A call's `refuse` overrides it. |
| `KI_DOCS_LEX_SPLIT` | `on` | A plain question in `lex` mode, and every question under `KI_DOCS_MODE=bm25`, is searched word by word and the scores are summed. `off`: one query that wants every word in the document. Quoted parts stay phrases; `-word` keeps the query as written. Both backends. Per project. |
| `KI_DOCS_TIMEOUT` | `20` | Postgres mode: seconds one docs search may run in the database. Past it the answer says the search stopped and how to narrow it. `0` = no limit. Per project. |
| `KI_DOCS_MAX_WORDS` | `32` | Postgres mode: the most different words one keyword query keeps; a question searched word by word keeps as many keyword lines. The shortest go first, and the answer names them. Per project. |
| `KI_DOCS_EXTRACT_BUDGET` | `15` | Postgres mode without the add-on `docs-text`: seconds one answer may spend extracting PDF and office files. A scan is never OCR-ed at answer time. Hits past the first page of the answer are not extracted. A file that ran out of time with at least half the budget is not tried again until it changes. `0` = extract nothing at answer time. Per project. |
| `KI_DOCS_WHOLE_CHARS` | `8000` (or `settings.json`) | `docs_get` without a range gives a document of up to this many characters whole; a longer one as its headings and first lines. `0` = always whole; else at least 1,000. Per project. |
| `KI_DOCS_READ_LINES` | `40` (or `settings.json`) | Lines `docs_get` reads from `line` when the call does not say `lines`. Per project. |
| `KI_DOCS_PART_CHARS` | `4000` (or `settings.json`) | A section, or lines read from `line` without `lines`, stop at this many characters and say where the rest goes on. `0` = no budget; else at least 500. Per project. |
| `KI_DOCS_HIT_SECTION` | `on` (or `settings.json`) | Experimental: `on`: each docs hit of `search` names its line and the section around it (about 60 characters per hit). Per project. |
| `KI_REBUILD_NOTE` | `on` | Experimental: An answer over a project whose build settings changed since its last build starts with `[rebuild needed: ...]`. `off`: no note. |
| `KI_GREP` | `on` | Experimental: The tool `grep`: one exact text search over code and documents. `off` lists `docs_grep` instead. |
| `KI_TOOLS_OFF` | — | Tools this server does not offer, by name, comma-separated (`batch,problems`): not listed, not named in the instructions, and a call is refused. An unknown name is an error of `ki settings check` and a warning when a server starts. `version` cannot be switched off: it is how one checks which server answers. |
| `KI_DOCS_BRIEF` | `off` | Experimental: Short answers of the document tools and of the code lines of `grep` (see [tools](tools.md)); a call's `detail` overrides it. Per project; the profile `contracts` sets it. |
| `KI_DOCS_CHECK` | `on` | Experimental: The argument `docs` of `grep`, `docs_grep` and `docs_filter`: many documents checked in one call. |
| `KI_DOCS_INSTRUCTIONS` | `cheap` | Experimental: The server's instructions put the cheapest path first on a documents server and add one sentence on a server with code and documents. `standard` = the text of 0.22. |
| `KI_DOCS_GREP_LINE_CHARS` | `300` | Characters of one matching line that `grep` and `docs_grep` show (60-2000). Per project. |
| `KI_TABLE_ROWS` | `5000` | Rows per sheet of an Excel, CSV or TSV file that go into the document's text: found by exact words, no vectors. `0` = only sheet names, column names and the number of rows; set it when tables hold personal data. Changing it takes effect with the next build. |
| `KI_DOCS_GREP` | `on` | Experimental: `off` stops offering the tool `docs_grep`. |
| `KI_DOCS_GREP_TIMEOUT` | `20` | Seconds one `docs_grep` call may take (1-600), also its SQL statement timeout. Documents not reached are listed as not searched. Per project. |
| `KI_DOCS_GREP_LINES` | `5` | Matching lines shown per document with `lines: true` (1-100); the call's `limit` overrides it. Per project. |
| `KI_DOCS_GREP_FOLD` | `on` | Experimental: `docs_grep` ignores accents ('Riga' finds 'Rīga'); the call's `fold` overrides it. Per project. |
| `KI_DOCS_GREP_CACHE_MB` | `64` | Megabytes of PDF and office text `docs_grep` keeps in memory between calls. `0` = none. |
| `KI_TOOLS_BY_CONTENT` | `on` (or `settings.json`) | Experimental: `on`: the instructions and the tool list follow what the caller's projects hold; a documents-only view is described as a search over its documents and lists no code tools. `off`: every tool and the code text, as before. |
| `KI_PAGE_CHARS` | `6000` | Characters per page of a long answer; a call can ask for 1,000-50,000 with `page_length`. |
| `KI_CURSOR_TTL` | `600` | Seconds a long answer stays behind its cursor. |
| `KI_CURSOR_MAX` | `500` | Answers kept behind cursors at once. |
| `KI_CONTRACT_EDGES` | `1` | `0` hides other projects' ends of HTTP edges from a caller limited to some projects. Under `contracts: own` they are hidden anyway. |
| `KI_CONTRACTS` | `own` (or `settings.json`) | Who sees the contracts between services: `own` = only the contracts that touch an allowed project, `all` = every signed-in user, also for projects they may not see ([the shared server](server.md#who-sees-the-contracts)). Set, it overrides `settings.json` and the Settings page shows it locked. A value that is neither reads as `own`. |
| `KI_SESSION_DIR` | the current folder | The folder that decides a session's default projects. |

## Speed

| Variable | Default | Description |
|---|---|---|
| `KI_WARM` | `1` | `0` runs graphify and qmd as one process per call instead of keeping them loaded. |
| `KI_WARM_KEEPALIVE` | `240` | Seconds between the queries that keep the model of the qmd worker loaded in `ki-http` and `ki-api`: qmd unloads an idle model after 5 minutes, and the next search then waits for the load (13.5 s against 1.2 s on a 4-core server). `0` switches it off and frees about 650 MB while nobody searches. |
| `KI_GRAPH_CACHE_FILES` | `2` | Graph files the graph worker keeps parsed. |
| `KI_GRAPH_VIEWS` | `8` | Caller views (one per project set) kept cut in memory; the recent ones are re-cut after each build. |
| `KI_ROUTE_ENGINE` | set by the server when the `fast-routes` add-on is on | the file of the plugin engine that computes `graph_routes` (rustworkx). |
| `KI_MAX_GRAPH_JOBS` | `3` | Graph calls at once on the shared server. |
| `KI_MAX_DOCS_JOBS` | `1` | Docs searches at once on the shared server. |

## Add-ons

| Variable | Default | Description |
|---|---|---|
| `KI_ADDONS` | `<data>/addons.json` | Comma-separated add-ons that are on, overriding the file; `none` switches all off. Names: `code-mode`, `tool-multicall`, `code-grep`, `docs-text`, `fast-routes`, `metrics`, `audit`, `scip`, `datadict`, and installed plugins. The admin pages are core, not an add-on; an old `admin` in the file or the variable is ignored. Set, the switches of the Settings page are read-only. |
| `KI_LICENSE` | stored key | A license key (`KI1.…`) for the paid add-ons. Set, it wins over the key stored with `ki license set` or on the Settings page ([licenses](licenses.md)). |
| `KI_LICENSE_PERSONAL` | — | Your name: declares personal, non-commercial use, like `ki license personal "<name>"`, for a setup configured only by environment (Docker). A stored declaration wins. Nothing checks it ([licenses](licenses.md)). |
| `KI_VECTOR_KEY` | unset | Postgres only. A secret in `.env`. Rotates every stored and query doc-search vector with a secret orthogonal matrix, so a stolen database cannot be read back through the open embedding model. Changing it needs `ki build`. See [vector key](vector-key.md). |
| `KI_RECEIPT_KEY` | unset | A secret of 32 characters or more, in `.env`. Set, every tool result carries a keyed receipt in `_meta["ki/receipt"]`, and `bin/ki-receipt` checks a saved answer against it ([tools](tools.md#receipt-prove-later-what-ki-answered)). A shorter value gives no receipt. Changing the key does not break old answers: each receipt names its key. |
| `KI_FEEDBACK_URL` | `https://admin.sereda.lv/ki/feedback` | Where the Feedback page of `/admin` posts a message (text, contact, KI version, nothing else). `off` hides the page and its tab. |
| `KI_BATCH_MAX` | `10` | Calls in one `batch`. |
| `KI_VENDOR_SHA256`, `KI_VENDOR_URL` | the pinned vis-network 10.1.0 | `ki vendor` only: the sha256 the downloaded renderer must have, and where it is downloaded. A file with another hash is not installed. Set both to move to another version or to a mirror. |
| `KI_RUN_SECONDS` | `20` | Seconds a `run_code` program may run. The time of its `ki()` calls counts; a call that is already running finishes first. |
| `KI_RUN_CALLS` | `30` | Tool calls a `run_code` program may make. |
| `KI_RUN_DATA_MB` | `2048` | Megabytes of writable memory of the Node process of one `run_code` program (`RLIMIT_DATA`); `0` = no limit. The program itself has 64 MB inside QuickJS; this limit holds if that wall breaks. |
| `KI_SANDBOX_STRICT` | — | `1`: refuse `run_code` when this server's Node cannot close the network for the sandbox (a Node whose permission model has no `--allow-net`) and no sandbox service is set. Without it the server writes one warning to its log and runs the program ([security](security.md#who-can-see-what)). |
| `KI_SANDBOX_SOCKET` | — | A Unix socket of the sandbox service (`sandbox/socket-server.mjs`). Set: `run_code` runs there, e.g. in a container without network ([Docker](docker.md#the-sandbox-container-code-mode)). |
| `KI_SANDBOX_MAX` | `4` | Sandbox service only: programs that run at once. |
| `KI_METRICS` | `off` | `on` is the old switch of `/metrics`: it means the `metrics` add-on is on (a paid add-on: it needs a license or a personal-use declaration). |
| `KI_METRICS_TOKEN` | — | Bearer token or basic-auth password for `/metrics` from outside loopback. |
| `KI_CARDS_CMD` | — | `docs-cards` add-on (Postgres): a command that reads a prompt on stdin and prints the card as a JSON object. |
| `KI_CARDS_URL` / `KI_CARDS_KEY` / `KI_CARDS_MODEL` | — | `docs-cards` add-on, when `KI_CARDS_CMD` is not set: an OpenAI-compatible chat endpoint (base URL), its key (optional; never printed by `ki settings show`) and the model name. |
| `KI_CARDS_DIR` | `<config>/cards` | `docs-cards` add-on: the folder of the card schemas, one `<project>.toml` each. |
| `KI_CARDS_MAX_CHARS` | `200000` | `docs-cards` add-on: characters of a document one prompt holds; a longer one is cut. Per project. |
| `KI_CARDS_MAX_CALLS` | `200` | `docs-cards` add-on: model calls of one build; the rest wait for the next build. `0` = none. |
| `KI_CARDS_JOBS` | `4` | `docs-cards` add-on: model calls side by side. |
| `KI_CARDS_BUDGET` | `3000000` | `docs-cards` add-on: tokens (in and out) one build may spend; no new call starts past it. `0` = no limit. |
| `KI_CARDS_ATTEMPTS` | `3` | `docs-cards` add-on: failed tries of one document (same content, same schema) before it is left alone. Per project. |
| `KI_CARDS_TIMEOUT` | `300` | `docs-cards` add-on: seconds one model call may take. |
| `KI_CARDS_QUOTE_WINDOW` | `3` | `docs-cards` add-on: lines around the stated line where a value's quote is looked for first. Per project. |
| `KI_DOCS_SCAN` | `off` | Experimental: `docs-cards` add-on: `on` offers `docs_scan`, a pass of a small model over every candidate document for a topic the cards do not name. Off by default since 0.23.2: a pass costs 2.8 to 6.9 million small-model tokens in one agent session and 12 to 24 minutes against 5, and nobody has shown that it pays back. Off, `docs_filter` still answers from the verdicts kept before. The `KI_SCAN_*` settings act only when it is on. |
| `KI_SCAN_MAX_CANDIDATES` | `400` | `docs-cards` add-on, `docs_scan`: candidate documents one topic keeps; the rest are named as not judged. |
| `KI_SCAN_MAX_CALLS` | `400` | `docs-cards` add-on, `docs_scan`: model calls of one pass: one per judged document and one per project for the wordings to search. |
| `KI_SCAN_BUDGET` | `1500000` | `docs-cards` add-on, `docs_scan`: tokens (in and out) one pass may spend. `0` = no limit. |
| `KI_SCAN_JOBS` | `4` | `docs-cards` add-on, `docs_scan`: model calls side by side, 1-32. |
| `KI_SCAN_TIME` | `1800` | `docs-cards` add-on, `docs_scan`: seconds one pass may run. |
| `KI_SCAN_VEC_K` | `300` | `docs-cards` add-on, `docs_scan`: nearest chunks per vector query: the width of the candidate search. `0` = no vector leg. |
| `KI_SCAN_DOC_CHARS` | `10000` | `docs-cards` add-on, `docs_scan`: characters of passages one judging prompt holds. |
| `KI_SCAN_WAIT` | `10` | `docs-cards` add-on, `docs_scan`: seconds a call waits for its pass before it answers with the progress, 0-1800. A limit of the client or of a proxy in front must be longer. |
| `KI_SCAN_CARDS` | `on` | Experimental: `docs-cards` add-on, `docs_scan`: answer a topic the index cards hold from the cards, after one small model call that compares the topic with the card schema. `off` = every new topic gets a pass. |
| `KI_MCP_SKILLS` | `on` | Experimental: The server offers its skills over MCP (`skills/list`, `skills/get`, resources). |
| `KI_MCP_TASKS` | `on` | Experimental: Long calls as MCP tasks, for clients that declare the tasks extension. Other clients see no difference. Postgres mode. |
| `KI_HTTP_PROGRESS` | `off` | Experimental: `ki-http`: a long call that waits more than 5 seconds is answered as an event stream with a progress line every 5 seconds, when the client accepts one. Not yet tried with a real client or proxy. |
| `KI_DATADICT_DIR` | `<config>/datadict` | Folder of the data dictionary files, one `<project>.toml` each ([data dictionary](data-dictionary.md)). |
| `KI_ADMINS` | `<data>/admins.txt` | Comma-separated user names allowed into `/admin` on the shared server, matched against the `uname`, `username`, `id` or `uid` of the permission webhook (never the display `name`). |
| `KI_SCIP_PHP` | `scip-php` on the `PATH` | Command of the PHP SCIP indexer for the `scip` add-on. It runs in a filtered copy of the project's code under `<data>/.build-src/`, removed when it ends. |
| `KI_SCIP_TYPESCRIPT` | `scip-typescript index --no-progress-bar` when `scip-typescript` is on the `PATH` | Command of the TypeScript and JavaScript SCIP indexer, the whole command line. The step adds the folders that hold a `tsconfig.json`, or `--infer-tsconfig`. |
| `KI_SCIP_PYTHON` | `scip-python index . --quiet` when `scip-python` is on the `PATH` | Command of the Python SCIP indexer, the whole command line. Without `pip3` or `pip` on the `PATH` the step adds `--environment` with an empty package list. |
| `KI_SCIP_GO` | `scip-go` on the `PATH` | Command of the Go SCIP indexer. It runs only when the project root has `go.mod`. |
| `KI_SENTRY_URL` | — | `triage` add-on: the Sentry server, e.g. `https://sentry.io` or your own. `triage_error` with `sentry` reads the latest event of an issue from `<url>/api/0/issues/<id>/events/latest/`. The request always goes here, whatever host an issue URL names ([triage](triage.md)). One lookup has 15 seconds in all, across every request it makes. It must be `https://`; `http://` only for `localhost`, `127.0.0.1` or `::1`, on purpose: a Sentry on your own machine for local development. |
| `KI_SENTRY_ORG` | — | `triage` add-on: the Sentry organization (slug) that a bare `sentry:<project>` entry of `KI_TRIAGE_PROJECTS` means. Without it every Sentry entry must name its organization. |
| `KI_SENTRY_TOKEN` | — | `triage` add-on: a Sentry auth token that may read events (`event:read`), sent as a bearer token. |
| `KI_JIRA_URL` | — | `triage` add-on: the Jira server, e.g. `https://acme.atlassian.net`. `triage_ticket` with `jira` reads the summary, description, components and labels of an issue ([triage](triage.md)). It must be `https://`; `http://` only for `localhost`, `127.0.0.1` or `::1`. |
| `KI_JIRA_TOKEN` | — | `triage` add-on: `email:api-token` for Jira Cloud (sent as basic auth), or a personal access token for Jira Data Center and Server (sent as a bearer token). |
| `KI_TRIAGE_PROJECTS` | — | `triage` add-on: which KI projects hold the code of each Sentry project (by organization and project slug) and Jira project (by key), e.g. `sentry:acme/shop-web=web,api; jira:SHOP=api`. One project slug can exist in several Sentry organizations, so a Sentry entry names its organization; a bare `sentry:shop-web` works only with `KI_SENTRY_ORG` set. A caller limited to some projects may fetch a Sentry or Jira issue only through this map, and only an issue whose organization and project map to one of the caller's projects; any other issue answers as missing. Without the map only callers who see every project may fetch. Pasted text works for everyone ([triage](triage.md#sentry-and-jira)). |
| `KI_GRAPH_OUT` | `data` | The default of `graph_out` for projects that do not set it: `data` or `project`. |
| `KI_SCIP_TIMEOUT` | `600` | Seconds one SCIP indexer run may take. |
| `KI_AUDIT_SINKS` | — | `audit` add-on: where each audit event and tool call goes as one JSON line, comma-separated: `syslog`, `http`, `stdout`. Empty = no export ([SIEM export](privacy-retention.md#siem-export)). |
| `KI_AUDIT_SYSLOG` | `udp://127.0.0.1:514` | The syslog receiver: `udp://host:port`, `tcp://host:port` or `tls://host:port` (RFC 5424). |
| `KI_AUDIT_SYSLOG_CA` | system CAs | TLS only: a PEM file with the CA of the receiver. |
| `KI_AUDIT_SYSLOG_FRAMING` | `octet` | TCP and TLS: `octet` (octet counting, RFC 6587) or `lf` (one message per line). |
| `KI_AUDIT_SYSLOG_FACILITY` | `13` | Syslog facility number (13 = log audit). |
| `KI_AUDIT_HTTP_URL` | — | The HTTP receiver; records go in POST batches. Give the final address: a redirect is not followed (the token would go along), it counts as a failed send. |
| `KI_AUDIT_HTTP_TOKEN` / `KI_AUDIT_HTTP_SCHEME` | — / `Bearer` | Sent as `Authorization: <scheme> <token>`. Splunk HEC: `Splunk`; Elastic API key: `ApiKey`. |
| `KI_AUDIT_HTTP_FORMAT` | `ndjson` | `ndjson` (one object per line), `splunk` (HEC event envelopes), `elastic` (the `_bulk` API; records the answer gives 429 or 5xx are sent again, an answer without a status for every record sends the whole batch again). |
| `KI_AUDIT_HTTP_BATCH` / `KI_AUDIT_HTTP_FLUSH` | `100` / `2` | Records per POST, and seconds a batch waits to fill. |
| `KI_AUDIT_TIMEOUT` | `5` | Seconds of one send (syslog connect, HTTP request). |
| `KI_AUDIT_QUEUE` | `10000` | Records that wait per sink while the receiver is slow or down; more are dropped and counted. |
| `KI_AUDIT_ARGS` | `on` | `off` leaves the argument of a tool call out of the export. |
| `KI_AUDIT_HOST` | the host name | The `host` field of each record. |

## Settings an admin changes at run time: `settings.json`

The Settings page of `/admin` (and `python3 bin/settings.py set <key> <value>`) writes
`<config>/settings.json`, a JSON object such as `{"contracts": "own"}`. The server reads the file again
when it changes: no restart. A key that an env variable sets is locked on the page. `bin/settings.py` is
the registry: each setting with its choices, default, description and env variable.

| Key | Env variable | Default | Choices |
|---|---|---|---|
| `contracts` | `KI_CONTRACTS` | `own` | `all`, `own` ([who sees the contracts](server.md#who-sees-the-contracts)) |
| `retention_days` | `KI_RETENTION_DAYS` | `90` | a whole number of days, at least `1`; `0` keeps forever. Tool calls, audit events, code reading alerts and used OAuth refresh tokens older than this are deleted at the start and once an hour ([retention](privacy-retention.md)) |
| `retention_args_days` | `KI_RETENTION_ARGS_DAYS` | `0` | a whole number of days, at least `1`; `0` = off. After it the argument of a tool call is blanked; the call and its counts stay |
| `tools_by_content` | `KI_TOOLS_BY_CONTENT` | `on` | `on`, `off`: the instructions and the tool list follow what the caller's projects hold |
| `docs_whole_chars` | `KI_DOCS_WHOLE_CHARS` | `8000` | `0`, or a whole number from `1000`: a longer document comes from `docs_get` as an outline |
| `docs_read_lines` | `KI_DOCS_READ_LINES` | `40` | a whole number from `1`: lines `docs_get` reads from `line` |
| `docs_part_chars` | `KI_DOCS_PART_CHARS` | `4000` | `0`, or a whole number from `500`: the character budget of a section or a default line read |
| `docs_hit_section` | `KI_DOCS_HIT_SECTION` | `on` | `on`, `off`: a docs hit names its line and section |

The four `docs_*` settings may also differ per project ([tuning](tuning.md)): the project's value wins over
this file. `ki settings show` reads the same file for their server value.

## The shared server (`ki-http`)

| Variable | Default | Description |
|---|---|---|
| `KI_SERVER` | `off` | Must be `on`, or the server does not start. |
| `KI_HTTP_HOST` | `127.0.0.1` | Address to listen on; put a TLS proxy in front. |
| `KI_HTTP_PORT` | `8790` | Port to listen on. |
| `KI_PERMISSION_URL` | — (required) | The permission webhook: token and project list in, allowed projects out. See [access protocol](access-protocol.md). |
| `KI_LOGIN_URL` | — | The login webhook for browser sign-in, the admin pages and `ki-login`. |
| `KI_HOOK_HEADERS` | — | Extra headers for both webhooks, a JSON object. |
| `KI_AUTH_CACHE_SECONDS` | `60` | How long a permission answer is kept, per token hash. |
| `KI_AUTH_TIMEOUT` | `10` | Timeout of a webhook call, seconds. |
| `KI_AUTH_MAX_CHECKS` / `KI_AUTH_CHECK_WAIT` | `16` / `2` | Permission webhook calls at once; one more waits this many seconds for a slot, then gets `503`. |
| `KI_AUTH_HINT` | a sign-in hint | Text a caller without a valid token gets. |
| `KI_RESET_PER_DAY` | `3` | Users plugin: password mails ("Forgot the password?", "Reset password") one user gets in 24 hours, on top of one per 5 minutes. Over it: no mail, the same answer. |
| `KI_OAUTH` | `on` | `off` turns the browser sign-in of MCP clients off: ready tokens only. The admin pages stay. |
| `KI_OAUTH_TOKEN_TTL` | `28800` | Lifetime of an access token of the browser sign-in, seconds; `expires_in` says the same. A refresh gives a new one while the login webhook's token behind it lives. The tokens are kept in `<data>/logs/oauth-tokens.json`, sealed with the token of the client: a restart asks nobody to sign in again, and the file alone signs nobody in. |
| `KI_OAUTH_REUSE` | `revoke` | What a used refresh token that comes again does: `revoke` ends every token of that sign-in, `log` only writes the audit line. |
| `KI_OAUTH_SPENT_DAYS` | `90` | Days the server remembers a used refresh token; a shorter `KI_RETENTION_DAYS` wins. |
| `KI_OAUTH_SEAL_KEY` | — | Optional second key of the seal of the token file. Keep it outside the data folder and its backups. A change ends every browser sign-in. |
| `KI_OAUTH_REFRESH_DAYS` | `0` | Days after which a refresh token of the browser sign-in ends; `0` = no end. |
| `KI_SIGNIN_IDLE_DAYS` | `0` | Users plugin: days without a request after which a sign-in token of an agent ends; `0` = no end. |
| `KI_SSO_ISSUER` | — | Users plugin: the issuer URL of an OpenID Connect provider. Set, both sign-in pages show "Sign in with …". See [single sign-on](sso.md). |
| `KI_SSO_CLIENT_ID` / `KI_SSO_CLIENT_SECRET` | — | The client of the KI at the provider. The secret may be empty for a public client (PKCE only). |
| `KI_SSO_LABEL` | the issuer's host | The button text after "Sign in with". |
| `KI_SSO_SCOPES` | `openid email profile` | Scopes asked at the provider. |
| `KI_SSO_EMAIL_DOMAINS` | — (any) | Allowed e-mail domains, split by commas. Also checked for a SCIM user. |
| `KI_SSO_EMAIL_CLAIM` | `email` | The ID token claim with the e-mail address. `email_verified` vouches only for the `email` claim: another claim's address counts as verified only when it equals it (or with `KI_SSO_TRUST_EMAIL=on`). |
| `KI_SSO_GROUPS_CLAIM` | `groups` | The ID token claim with the groups; a dotted path works (`realm_access.roles`). |
| `KI_SSO_GROUPS` | — | The group map, inline: `group=projects[:admin,no-source]` split by `;`. Set (or the file), it gives the rights. |
| `KI_SSO_GROUPS_FILE` | — | The group map as a TOML file (`[groups."name"]` with `projects`, `admin`, `no_source`). Adds to `KI_SSO_GROUPS`. |
| `KI_SSO_ONLY` | `off` | `on`: no password sign-in. A key in the password field still works. It holds also when the other SSO settings are wrong. |
| `KI_SSO_TRUST_EMAIL` | `off` | `on`: an e-mail without `email_verified: true` may link an existing account or make a new one (Microsoft Entra sends no such claim). Off: only a verified e-mail does. See [single sign-on](sso.md#linking-an-existing-account). |
| `KI_SCIM_TOKEN` | — | Users plugin: the bearer token of SCIM 2.0 at `/scim/v2/` (32 characters or more). Unset: SCIM is off (`404`). |
| `KI_ADMIN_SESSION_IDLE` | `900` | Seconds without a request after which a session of the admin pages ends (8 hours at most in any case). |
| `KI_LOGIN_ENV` | `<data>/ki-login.env`, then `<data>/deploy/ki-login.env` | A KEY=VALUE file with `KI_LOGIN_URL` and `KI_HOOK_HEADERS`. |
| `KI_USAGE_FILE` | `<data>/logs/usage.json` | Base name of the usage database (`usage.sqlite` next to it). |
| `KI_REBUILD` | `on` | `off`: the Rebuild button of the admin pages starts nothing and says why. For a server replica in Kubernetes, where a CronJob with the build cache does the builds ([Kubernetes](kubernetes.md)). The Helm chart sets it. |
| `KI_SOURCE_URL` | the public repository | Where users find the source of what they use (AGPL); set it for a changed copy. |

With `KI_DATABASE_URL` set, the clients and tokens of the browser sign-in are rows of the database, and
several server processes share them. A process re-reads an access token and the client list after 5
seconds (`PG_RECHECK` in `bin/oauth.py`, no variable): a revoke on one process takes effect on the others
within that time. See [the shared server](server.md).

`GET /healthz` answers `200 {"ok": true}` on `ki-http` and `ki-api` without a token: the probe of a load
balancer or of Kubernetes. It asks no webhook and opens no database connection, so a database outage does
not mark every replica dead at once. `GET /health` of `ki-api` still needs the token.

`bin/pg_state.py import` copies the state files of a data folder into the database once. A second run
is refused with exit code 4: it would bring back what was deleted in the database since (a user with the
old password, a revoked client, a used refresh token). `--again` runs it on purpose. The import is one
transaction under a lock of its own: two imports at once run one after the other, and a failed import
leaves nothing behind, so it may simply run again. A token row whose `exp`, `created` or `when` is not
a finite number is left out.

## Clients

| Variable | Default | Description |
|---|---|---|
| `KI_URL` | — | The shared server's `/mcp` address for `ki-login`. |
| `KI_API_TOKEN` | — | Token for the local HTTP API (`ki-api --token`). With a token, every request needs it, the dashboard files too, so the browser dashboard does not open: use it without a token on loopback, or through an SSH tunnel. |
| `KI_READ_TOKEN` | — | Experimental: A second token for `ki-api` that only reads: tools that write (`inbox_put`, and any plugin tool not marked `readOnlyHint`) are not listed and are refused, also inside `batch` and `run_code`. Needs `KI_API_TOKEN` and must differ from it. For a bot or a script that only asks. |
