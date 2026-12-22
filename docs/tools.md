# Tools and add-ons

## What the agent gets

| Tool | Answers |
|---|---|
| `contracts_search` | a route: its controller, middleware and every file that calls it |
| `graph_explain` | one symbol and all its connections |
| `graph_affected` | what depends on a symbol, across repositories |
| `graph_routes` | several ways from A to B, with the routes on the way |
| `review_context` | a diff: what changed, what depends on it, the routes and screens it reaches, the docs to check |
| `search` | docs and code by meaning: the best classes and functions with `file:line`, the source of the best few functions (`functions`, default 2), and the docs with the file to open and the matching lines |
| `docs_get` | a document, or the part of it a hit points to (`path:line`, `line`/`lines`, `section`) |
| `grep` | exact text with a regular expression, over code and documents: the lines (with context), only the files, or the counts |
| `code_grep` | the code half of `grep`, under its older name |
| `code_read` | lines of one code file, for when the answer needs the code itself |
| `file_info` | everything known about one file, without its text: asked by `path` or by `route` |
| `repo_map` | a first look at a project: what most of the code leans on; with `unused`, dead-code candidates |

**No checkout needed.** `code_grep` and `code_read` read the code where the server keeps it (a local server: your
own folders), so a person or an agent with no copy of the repositories still gets answers about the code: a
support person, an agent debugging a production error from its log, an agent in another repository. On 40
questions over six repositories of a real system, an agent with no checkout answered through KI as well as an agent
with the full code and grep (0.95 against 0.945, at 0.84 of the cost), and almost nothing without KI (0.01).
A server without the checkouts keeps a copy of the code text in Postgres instead: the `code-grep` add-on.

**How much code a user takes out** is set per user on a shared server ([server](server.md#source-code-access)):
answers without the source, a daily quota of code lines, an alert on bulk reading.

`docs_get` reads a part: `line`/`lines`, `section`, or a hit's `path:line`. Without them, a short document
comes whole and a long one as its headings and first lines. `whole=true` gives the old answer. The text is the
stored text with the `docs-text` add-on (Postgres mode), else the file read from disk at answer time, a PDF or
Word file extracted (never a scan by OCR). Each docs hit of `search` names its line and the section around it,
to read with `docs_get`. How much one read returns is set by `docs_whole_chars`, `docs_read_lines` and
`docs_part_chars` ([tuning](tuning.md)). One read at the hit line held the answer for 11 of 28 contract
questions in a bench; the agent often needs a second read.

`grep` is one exact search over the code and the documents, with the options of a grep: `mode` (`content`, `files`,
`count`), `context` (lines around a match, up to 10), `where` (`all`, `code`, `docs`), `ignore_case`, `glob`,
`path`, `limit`. It also takes the spellings of Claude Code's Grep (`-i`, `-C`, `output_mode`, `head_limit`). The
first line counts what was found and names what was not searched:

```
[grep: code: 22 lines in 3 files; 2 documents match, of 3 searched; every indexed document in scope was searched; …]
=== code ===
shop:app/Pay.php-3- function pay() {
shop:app/Pay.php:4: return INVOICE;
=== docs ===
qmd://ki-shop/contracts/a.md: 1 line
  L4: INVOICE nr 7
```

The code part follows the rules of `code_grep` (source access, the daily quota, hidden files), the documents part
those of `docs_grep` below. Lines of a private key are never shown as context. It is not a shell: a filter or a
sort over an answer is work for `run_code`. `KI_GREP=off` lists `docs_grep` instead.

`docs_grep`, the documents half, is not listed next to `grep` but still answers when called. It searches the text
of every document with a regular expression (ripgrep syntax). The answer
starts with a count line: how many documents match, how many were searched, and how many could not be
searched (a scan without stored text, a file not on this server, the time budget). Then one line per
document (path, matching lines, title), complete and sorted by path. With `lines: true` it shows the
matching lines with their numbers, `limit` per document, and counts the rest. Accents are ignored by default
('Riga' finds 'Rīga'); `fold: false` turns that off. The text is the stored text of `docs-text`, else the
file on the server; PDF and office files are read from their text layer, never by OCR. Same access as
`docs_get`. Use it for "find every document that mentions X"; use `search` for "what does the document say
about X". On 510 contracts four patterns gave the same document sets as `grep -rilE`, 0.2-0.5 s a call.

**Short answers.** `detail: false` on `search`, `grep`, `docs_grep`, `docs_filter` and `docs_scan` gives the
short form, `detail: true` the full one; `KI_DOCS_BRIEF=on` (or the profile `contracts`) makes the short form
the default. In the short form a document is named by its file name, which `docs_get` takes too, also as
`name:line`; an ambiguous name lists its candidates. A `search` hit is one line: name, line, section and the
best matching line, with a short passage for the first hit. For code, `grep` prints `project:path` once and
then `  12: match`; pass `project:path:12` to `code_read`. `code_grep` always answers in its full form.

**Many documents in one call.** `docs: [names]` on `grep`, `docs_grep` and `docs_filter` answers one line per
listed document: the matching line with its number, or `no match`. Use it for "does each of these documents
say X" instead of one `docs_get` per document. `KI_DOCS_CHECK=off` removes the argument.

**A long call.** A client that declares the MCP tasks extension (`io.modelcontextprotocol/tasks`, 2026-07-28)
gets a task handle from `docs_scan` and reads the result with `tasks/get`, for 24 hours. Other clients wait
`KI_SCAN_WAIT` seconds and are told once when to call again. Over stdio the server sends progress while a call
waits; over HTTP only with `KI_HTTP_PROGRESS=on`.

A documents-only server describes itself as a search over its documents and lists no graph or route tools
(`tools_by_content`, [configuration](configuration.md)).

Each build also writes a map of the code, one page per
domain (routes and the screens that call them, classes by kind, tables, links to other domains), and indexes the
documents inside the code folders, so a question in plain words finds the code where nobody wrote docs.

Long answers come in pages with a cursor; `connections` and `problems` show the service map and its gaps.

**Trust tags.** Each edge in an answer ends with one short tag that says how far to trust it:

```
  --> InvoiceService [references] scip app/Http/Controllers/OrderController.php:L12
  <-- OrdersView.vue [http_request] inf src/views/OrdersView.vue:L9
```

| Tag | Meaning | Stored as |
|---|---|---|
| `scip` | checked by a compiler index (the `scip` add-on) | `EXTRACTED` with `_origin` or `_confirmed_by` `ki-scip` |
| `ext` | read from the syntax | `EXTRACTED` |
| `inf` | matched by name (`http_request`, `eloquent`, doc mentions): can be wrong | `INFERRED` |
| `der` | derived by KI (`in_domain`) | `DERIVED` |

Any other confidence shows in lower case (`ambiguous`). The graph keeps `confidence` as it was; only the text of
the answers changes. `scip` shows where KI prints the line itself: `graph_explain` with more than 20 connections
or for a name it picks by ID (a class, `Class.method`, a name defined twice). Where graphify prints the line
(`graph_explain` up to 20 connections, the `EDGE` lines of `search`), it knows only the confidence word, so a
SCIP edge shows as `ext` there, in file mode and in Postgres mode alike.

A few rules that hold for every tool:

- **Pages.** A long answer ends with a `cursor`; the cursor alone gives the next page. `page: 2`
  without the cursor gives the same page: `search` runs again with the same arguments (the same
  `limit`, the code half with the same widened budget, 4x `budget`) and its text is cut the same
  way. For more documents, raise `limit` (1 to 50). `search` takes `page` 1 to 500.
- **Calls inside `run_code` and `batch`** get the whole answer (up to 200000 characters), not page 1,
  and keep no cursor: a program never pushes its caller's own cursors out.
- **Faults.** A tool that fails inside the server (not a bad request) gives an error answer. The
  server keeps serving: `ki-mcp`, `ki-api` and `ki-http` alike. Inside `batch` and `run_code` the
  error takes the place of that one call. `ki()` arguments that are not an object are an error too.
- **`Class::method`** (or `Class.method`, `Class.method()`) names the method of that class:
  `graph_explain`, `graph_affected`, `graph_path` and `graph_routes` find it through the class's
  `method`/`contains` edge.
- **Projects.** `graph_path`, `graph_routes` and `code_grep` look at every project the caller may
  see unless `project` narrows them. `api:Customer` pins a project only when `api` is a project
  and one `:` follows it; `OrderService::create` is a name. In `graph_explain` and `graph_affected`
  a pin narrows the call to that project (a project the caller may not see is refused).
- **Session scope.** When the session's own projects hold nothing for a name, `graph_explain` and
  `graph_affected` widen to every project the caller may see, and a name defined twice there is
  answered for each definition.
- **Names defined twice.** `graph_explain` and `graph_affected` answer each node that carries the
  name exactly as typed (two `.create()` methods, a function and a template), up to 3.
- **Docs and access.** A caller limited to some projects searches its own collections by name. With
  the setting `contracts: all` it also searches the contract collections of the
  other projects (`<collection>_contracts-<project>`). The build copies into them only the contract
  docs: the `*.md` files directly in `contracts/`, not its README and not a sub-folder (`drafts/`,
  `archive/`). The doc collections of the other projects stay closed as a whole. With
  `contracts: own` (the default) it reads no collection of another project ([the shared server](server.md#who-sees-the-contracts)).
  Each hit is checked by the path in qmd's own result before it becomes text. The grade of a docs
  answer counts words in the collections the caller searches.
- **`search` with `domain: both`** on a project without docs searches the code and says so.
- **`repo_map` with `unused`** lists candidates of the mapped project, but counts the uses from
  every project the caller may see. The scan for their names in the files keeps a candidate alive
  when its name stands in another file of its own project, or of a project that has no candidate of
  that name. The scan takes a graph job slot and at most `KI_UNUSED_SCAN_SECONDS` (20) seconds; a
  complete scan is cached per build.
- **`review_context`** takes a diff up to 1 MB (the shared server refuses larger request bodies) or
  `files` up to 1000 items and 200000 lines in all. A diff names at most 1000 files. A larger input
  is refused.
- **Every answer is cleaned once before it leaves the server.** Three things, in this order:
  - *Invisible characters are removed*: zero-width characters and joiners, bidi controls, the tag block
    U+E0000-E007F, invisible fillers. A person does not see them and a model reads them. An emoji built with a
    zero-width joiner shows as its parts.
  - *What has the form of a secret becomes* `[redacted: looks like a secret]`: a PEM private-key block, an AWS
    key id (`AKIA...`), GitHub tokens (`ghp_...`, `github_pat_...`), Slack tokens (`xox?-...`), `sk-...` API
    keys, Stripe live keys, Google API keys (`AIza...`), and a JWT that stands right after a name such as
    `token`, `secret`, `key`, `Bearer`. By form only: a password typed as a plain word is not found, and a
    key body read from its middle (without the `BEGIN` line) is not found either.
  - *A quoted line that looks like a line of the server gets `| ` in front*: `[projects: ...]`, a page footer
    `[page 2 of 5 ...]`, a `batch` separator `=== [1] tool ... ===`, a section line of `search`,
    `[run_code: ...]`. The server's own lines start at the first column; a line that starts with `| [` is text
    of a document or a file.
- **`code_grep` and `code_read`** never show `.env*` files, `bootstrap/cache/`, or a file with the name of a
  key, a credential store or a data dump (`*.pem`, `id_rsa*`, `.npmrc`, `*dump*.sql`, ...: the list under `code` in
  [configuration](configuration.md)). `code_read` answers with `project:path:first-last` on its first line,
  not with a folder of the server, and takes a path as
  the other tools print it (`project:path`, or a full path on the server, with `:line` if you like) and reads
  only inside the code folders of the projects the caller may see, at most 400 lines a call. A file
  `code_grep` cannot read adds a note; the matches of the other files stay.
- **`problems`** under `contracts: own` writes another project that the caller may not see as
  `(hidden)`, as `connections` does. Only the places where a row names a project change: a path or
  a URI that holds the same word (`src/api/users.ts`, `api/v1/users`) stays as it is.
- **Contract docs** are indexed only from inside their project's docs root: a symlink in
  `contracts/` (or a symlinked `contracts/` folder) that leaves it is skipped.
- **Limits.** At most `KI_MAX_GRAPH_JOBS` (3) graphify or grep processes and `KI_MAX_DOCS_JOBS` (1)
  qmd processes run at once, and `KI_MAX_RUN_JOBS` (2) `run_code` programs. A call that waits more
  than `KI_JOB_WAIT` (120) seconds for a slot gets a "busy" error. The warm workers take no slot.
  The filtered copy of the graph for a limited caller is cut in a graph slot too, and the wait for
  its lock ends after `KI_JOB_WAIT` with the same error. A `ki()` call of a `run_code` program waits
  for a slot only until the program's own time (`KI_RUN_SECONDS`) is up.
  Cursors keep at most `KI_CURSOR_BYTES` (64 MB) of answers; one caller keeps at most
  `KI_CURSOR_PER_OWNER` (50) answers and an eighth of the bytes, and when the budget is full the
  caller's own oldest answers go first. A cursor ends when the caller's grant, the `contracts`
  setting or (where the server has it) any saved setting changes. A qmd or graphify process is
  stopped when its output passes the answer limit. `run_code` cuts its output and its returned value at `KI_RUN_MAX_OUTPUT` (60000)
  characters each. `code_grep` stops reading at `limit` lines (1 to 500), sorted by path.

## When `search` finds nothing that fits

A docs search always has nearest documents, also when none of them answers the question. So the docs
half of `search` grades its first hit before it answers:

1. **Grade.** How much of the question's specific words does the first hit hold? Words that every
   document has count for almost nothing; a word that no document has counts most. The number is
   the hit's *coverage*, 0 to 1 (`bin/docs_grade.py`). It needs no model: it reads qmd's keyword index.
2. **Good grade** (coverage 0.46 or more, or a question too short to grade): the answer comes back
   unchanged.
3. **Weak grade:** one more search with keywords only (the same words, no vector line). If its first
   hit grades well, those results come back under a note that says so.
4. **Still weak:** the answer starts with `[not found: ...]`, names the words that no document holds,
   and lists at most 3 nearest hits marked as weak. They stay because the grade is a rule of thumb: it
   turns away some answerable questions, and the caller can still open them.

`refuse: false` switches the check off for one call and returns the plain nearest hits. `explain: true`
also prints the grade of a good answer. The grade belongs to the whole answer: every page is cut from it.
The check is about the docs half only; the code half answers as before.

How well this works on one corpus, and what it costs: [design, "Docs search: an honest not found"](design.md#docs-search-an-honest-not-found-measured-2026-11-23).

## Add-ons

Off until you install them; an add-on that is off adds no tool, page or route. An add-on marked *experimental* is
new, measured on one corpus only, or has a known limit: [the switches](tuning.md#switches) name the reason.

To take away a single tool, also one of the core, name it in `KI_TOOLS_OFF` (`KI_TOOLS_OFF=batch,problems`). It is
then not listed, the instructions do not name it, and a call is refused with the name of the setting. The
description of another tool may still mention it. With `code_grep` or `docs_grep` in the list, `grep` leaves that
half out; with `grep` in it, `docs_grep` is listed instead. `version` cannot be switched off: it is how one checks
which server answers.

| Add-on | `ki addon install …` gives | Needs |
|---|---|---|
| `tool-multicall` | `batch`: several tool calls in one request | — |
| `code-grep` | `code_grep`: exact text with a regular expression (config keys, SQL, error messages). With Postgres the server keeps a copy of the code text in the database | — |
| `docs-text` | Postgres only: the server keeps the document text and word positions, so `search` shows snippets with line numbers, `docs_get` returns the text, and a quoted phrase matches in order. Off, the index holds only paths, titles and term counts: `search` gives path, title and score, `docs_get` tells the agent to read the file in its own checkout, and a phrase matches when all its words are in the document | — |
| `code-mode` | `run_code`: a small program that calls the tools, in a sandbox | Node 22+ |
| `fast-routes` | `graph_routes` on a Rust core, 2-3x faster | graphify via uv or pipx |
| `metrics` | `GET /metrics` for Prometheus, Grafana or PMM | — |
| `audit` | an Audit tab: sign-ins, admin actions, every tool call with user and argument | the admin pages |
| `scip` | precise `calls`, `references` and `implements` edges from SCIP indexes at each `ki update`, in any language | a SCIP indexer (`scip-typescript`, `scip-python`, `scip-go`, `scip-php`) or a ready `index.scip` |
| `docs-cards` | Experimental. Postgres only: `docs_filter` lists every document whose index card matches a filter. The count comes first, then each document's path and the matched values with their line and quote. Values whose quote was not found in the text are marked unverified. Called without `where`, it shows the fields and checklist items and how many documents have each. A card value is a lead: confirm it with `docs_get`. Cards help only with topics the schema names. `docs_scan` is a second tool, experimental and off by default (`KI_DOCS_SCAN=on` offers it): it covers a topic no card field names (a topic that a check of the card schema already covers, also under another name, is answered from the cards at once: the answer names the check, and `force: true` runs a pass all the same): give `topic`, a `definition` in plain words and optional regex `hints`. It finds candidates wide (vectors for the definition and for paraphrases a model writes, `docs_grep` with the hints and the model's patterns), then a model reads the passages of each candidate and answers yes, no or unsure with a line and a quote; the quote is checked against the text. The answer gives the counts first, then every yes (marked unverified when its quote is not in the text), then every document it did not judge and why. A pass runs in the background: the call answers with the progress within `KI_SCAN_WAIT` seconds, and the same call again gives the result. `dry_run` counts candidates and estimates tokens, `continue` resumes after a limit, `cancel` stops. The verdicts are kept: the same topic again costs nothing, a changed or new document is judged at the next call, and `docs_filter` takes `{"topic": name}`. Its list is candidates to confirm with `docs_get`, not a final answer | a card schema `<config>/cards/<project>.toml` and a model (`KI_CARDS_CMD` or `KI_CARDS_URL`) |
| `datadict` | Experimental. The meaning of each table (term, grain, columns to sum) in `search`, `graph_explain` and `problems`: [data dictionary](data-dictionary.md) | a `datadict/<project>.toml` file |
| `triage` (install with `ki addon install <package>/addons/triage`) | Experimental. `triage_error`: a stack trace, error text or Sentry issue mapped to methods, routes, controllers, frontend callers, domain and owners; `triage_ticket`: a ticket's likely endpoints, controllers, tables and screens. For people and agents without the code: [triage](triage.md) | `KI_SENTRY_*` / `KI_JIRA_*` only to fetch by id |

`tool-multicall`, `code-grep`, `docs-text` and `code-mode` are part of the AGPL core: free for anyone. `fast-routes`,
`metrics`, `audit`, `scip` and `datadict`, and the add-ons `co-change`, `api-breaking`, `triage` and `review`, are paid for
company use (BSL 1.1, in `addons/`): they need a license or a personal-use declaration ([licenses](licenses.md)).

`ki addon list` shows what is on, `ki addon remove <name>` switches one off. An admin can also switch
them on the Settings page of `/admin`. The admin pages themselves are part of the core, not an add-on:
`ki addon install admin` only says so. An add-on can also live
outside this repository, under its own licence: `ki addon install <folder with plugin.py>` (see
`bin/plugins.py` for the four names a plugin defines). A team server with browser
sign-in and access per project: [the shared server](server.md); it asks your own system who may see
what through two webhooks, [access protocol](access-protocol.md).


## SCIP: precise calls and references (add-on `scip`)

The AST graph links a call only when it sees the class. A call through a typed property or an
interface needs the types. A SCIP index has them. On one Laravel API, `scip-php` found 125 cross-file
method calls; the AST graph found 40.

SCIP is one format for every language. With the add-on on, `ki update` reads the SCIP indexes of each
project and adds edges between nodes the graph already has:

- `calls`: a function or method refers to another function or method;
- `references`: a function, a class or the file refers to a class, a type, a constant or a function
  (an import at the top of a file is a reference from the file node);
- `implements`: the index says a class or method implements another (`SymbolInformation.relationships`).

The edges are `EXTRACTED`, with `_origin: ki-scip`. A symbol that does not map to a graph node is
skipped. A pair of nodes that already has an edge gets no second one. When that edge has the same relation and was only guessed (`INFERRED`), the index confirms it: it becomes `EXTRACTED` and gets `_confirmed_by: ki-scip`. The step runs before the
typed-call linker, so that linker does not add an `INFERRED` copy. Only symbol names, files and line
numbers are read; the text of a file is never read from the index, even when the indexer put it there.

**How a symbol finds its node.** The step reads the symbol grammar of `scip.proto`: scheme, package
(manager, name, version), then descriptors. The last descriptor says what the symbol is: a method or
function (`name().`, also `name(+1).` for an overload), a type (`name#`) or a term (`name.`, a constant
or a const that holds a function). A definition maps to the graph node in the same file with the same
name: a method to a label `name()` or `.name()`, a type to `name`, a term to either. The nearest line
wins. The case must agree, except for a method (PHP method names ignore case). Parameters, type
parameters, namespaces, locals and `meta` descriptors map to nothing.

**Where a reference comes from.** The innermost definition whose enclosing range holds the reference.
For an indexer that writes no enclosing range (`scip-php`): the last function or method defined at or
before its line. Outside every definition: the file node.

**Across projects.** A reference to a symbol that another project's index defines links to that
project's node. The two must agree on scheme, package manager, package name and descriptors. The
same version gives `EXTRACTED`, another version `INFERRED` (score 0.9). What works and what does not:

- It works when both indexes name the symbol the same way: a TypeScript workspace package whose
  `main` points at its sources, a Go module and its user, a Maven artifact and its user. Only the
  TypeScript case was seen in a test fixture; no real pair of projects was checked.
- It does not work for a TypeScript package used through its built `.d.ts` files: the user's index
  names `dist/index.d.ts`, the package's own index names `src/index.ts`.
- A package with no name (`scip-typescript npm . .`, a `package.json` without `name`) never links
  across: two such projects share the empty name by chance.
- `scip-python` without `pip` on the `PATH` gets an empty package list (see below): its references to
  installed packages are not resolved, so they do not link across.

**Where the indexes come from**, for each project:

1. The indexers. A language may name its indexer (`bin/lang/`, `Language.scip`). When the tool is on
   the `PATH` (or its variable is set) and the project has files of that language, it runs in a
   filtered copy of the code under `<data>/.build-src/`, removed when it ends. The index goes to
   `<data>/scip/<project>.<name>.scip` (`<project>.scip` for PHP). The next build reuses it while the
   code does not change. No indexer installed: the language is skipped without a word.
2. Every ready index at `<data>/scip/<project>.scip` or `<data>/scip/<project>.<name>.scip` (from an
   earlier run, or put there by CI; the index of an earlier run is left out when the indexer now fails on
   changed code). Any SCIP indexer will do: `scip-java`, `scip-ruby`, `scip-dotnet`,
   `rust-analyzer scip`, `scip-clang`.
3. Without any of them, a ready `index.scip` in the project root.

A project with no index at all gets one line, and the build goes on. The project root is the `routes`
folder of the project, or else the parent of its first `code` folder. An index may be rooted at the
project root, at a code folder or above it: the paths are matched to the graph's files.

| Language | Indexer | Variable | Runs when | Linked into the copy |
|---|---|---|---|---|
| TypeScript, JavaScript | `scip-typescript index` | `KI_SCIP_TYPESCRIPT` | the project has `.ts`, `.tsx` or `.js` files | `package.json`, `tsconfig*.json`, `jsconfig.json`, `node_modules/` |
| Python | `scip-python index .` | `KI_SCIP_PYTHON` | the project has `.py` files | `pyproject.toml`, `setup.py`, `setup.cfg` |
| Go | `scip-go` | `KI_SCIP_GO` | the project root has `go.mod` | `go.mod`, `go.sum`, `vendor/` |
| PHP | `scip-php` | `KI_SCIP_PHP` | the project root has `composer.json` | `composer.json`, `composer.lock`, `vendor/` |

The code filter leaves configuration (`*.json`) and dependencies out of the copy, so the step links
them in from the project root and from each code folder, and removes the links after the run.
`scip-typescript` gets the code folders that hold a `tsconfig.json` as arguments; nothing when the
root has one; `--infer-tsconfig` when none has. A path in `tsconfig.json` that leaves the project
(`../../packages/x`) is not in the copy, and its types stay unresolved. `scip-python` asks `pip3` or
`pip` for the installed packages and stops without them; then the step passes `--environment` with an
empty list. `scip-go` needs the Go toolchain and `go.mod` at the project root; its runner is declared
but was not tried on a real project. Java has no runner: `scip-java` builds the project with its own
build tool, which a filtered copy cannot do. Put its index in `<data>/scip/<project>.java.scip`.

Switch it on with `ki addon install scip`, then run `ki update`. `ki coverage` shows the level `scip`
for each extension that an index of the project covers.

**Install the indexers.** The KI installs none of them.

```bash
npm install -g @sourcegraph/scip-typescript @sourcegraph/scip-python
go install github.com/sourcegraph/scip-go/cmd/scip-go@latest
```

Measured on 2026-11-29 (`scip-typescript` 0.6.2, `scip-python` 0.6.8; both index runs and the linking
took 13 s): a Next.js web app (231 files) got 1,123 edges (361 `calls`, 762 `references`); a Python MCP
server (96 files) got 113 (57 `calls`, 52 `references`, 4 `implements`). 24 of 24 checked edges were
real.

**`scip-php`** (github.com/davidrjenni/scip-php) is a Composer package. Install it as a standalone
project, not as a dependency of the indexed project:

```bash
composer create-project --no-dev --stability=dev davidrjenni/scip-php /opt/scip-php dev-main
export KI_SCIP_PHP=/opt/scip-php/bin/scip-php
```

Use `dev-main`. The tags v0.0.1 and v0.0.2 need `google/protobuf` ^3.22, and Composer blocks that
version for a security advisory. Do not add it to another tool folder with `composer require`: it
then looks for its PHP stubs in the indexed project's `vendor/` and stops.

Check the command by hand first: run it in the project root and look for `index.scip`.

`scip-php` stops when a path in `autoload` or `autoload-dev` of `composer.json` is missing
(`database/factories`, `tests/`), and the code filter leaves those out. The step creates each missing
path empty for the run and removes it after.

Measured on one Laravel 12 API (2026-11-23, `dev-main`): the index of the filtered copy took 17 s
and 13 MB. The step added 1,719 `EXTRACTED` calls in 3 s; 10 of 10 checked edges were real calls.

Known limits:

- `scip-php` indexes only the PSR-4 paths of the root `composer.json`. Path-repository packages
  (`packages/*` loaded through `vendor/`) get no edges.
- It does not resolve calls on typed method parameters (`$user->isSuperAdmin()` in a policy). The
  typed-call linker (`bin/link_php_calls.py`) still adds about 2,200 `INFERRED` calls after it on
  the same API, so keep both.
- It misses calls to Eloquent model methods (magic `__call` and static forwarding).
- It writes no enclosing range. The caller of a reference is the last method definition at or
  before its line.
- A symbol whose graph node has another name gets no edge: a Java constructor (`<init>`), a
  property the AST graph does not list.
- `KI_SCIP_TIMEOUT` (default 600 seconds) stops a hung indexer.

### SCIP indexers in Docker

The image carries no SCIP indexer. The two that are npm packages, `scip-typescript` and `scip-python`, go
into a volume of their own (about 80 MB) and the stack mounts it; the image's Node runs them. The image has
no `npm`, so a Node image of the same version installs them.

1. Install into the volume `ki-tools` (run the same line again to update; pin the versions you tested):

   ```bash
   docker run --rm -v ki-tools:/tools node:24.22.2-bookworm-slim \
     npm install --prefix /tools @sourcegraph/scip-typescript@0.6.2 @sourcegraph/scip-python@0.6.8
   ```

2. Put [`docker/compose.scip.yml`](https://github.com/xamresor/postgres-knowledge-index/blob/main/docker/compose.scip.yml)
   next to `compose.postgres.yml` and start the stack with both files. It mounts the volume read-only at
   `/opt/ki-tools` in the `ki` and `refresh` services and sets `KI_SCIP_TYPESCRIPT` and `KI_SCIP_PYTHON` to
   the whole command lines.

   ```bash
   docker compose -f compose.postgres.yml -f compose.scip.yml up -d
   ```

3. Switch the add-on on and build:

   ```bash
   docker compose -f compose.postgres.yml -f compose.scip.yml exec ki ki addon install scip
   docker compose -f compose.postgres.yml -f compose.scip.yml exec ki ki update
   ```

   The build prints `SCIP edges: N (...)`, and `ki coverage` shows the level `scip` for `.ts` and `.py`.

Checked 2026-11-30 on a stack built from this repository: a TypeScript project and a Python project, both
indexed from the volume. A TypeScript project needs its `tsconfig.json` (without one the tool infers it); the
types of its dependencies resolve only when `node_modules` is in the mounted code. `scip-python` gets the
project's name and version from `pyproject.toml`, or the KI project name and `0.0.0`.

The other indexers need the runtime of their language (`scip-php`: PHP and `vendor/`; `scip-go`: the Go
toolchain; `scip-java`: a JVM and the project's build). Run them where the project builds, in its CI, and
put the file at `<data>/scip/<project>.<name>.scip`.

## Provenance: where an answer came from, as data

The contract (fields, stability rules, a checklist for a gateway, the JSON Schema) is
[Provenance contract](provenance-contract.md).

A tool result carries `_meta["ki/provenance"]` when its answer names a project or a `path:line`. The text of
the answer does not change. A gateway or a firewall in front of an agent can then decide by rules how far to
trust what the agent just read, without parsing prose.

```json
{"content": [{"type": "text", "text": "shop-api:app/Order.php:12: class Order"}],
 "isError": false,
 "_meta": {"ki/provenance": {
   "version": 1,
   "coverage": "complete",
   "projects": [{"project": "shop-api", "channel": "git", "remote": "https://git.example.com/shop/api.git",
                 "branch": "main", "commit": "1111111111111111111111111111111111111111"}],
   "sources": [{"project": "shop-api", "path": "app/Order.php", "line": 12}]}}}
```

- **`projects`**: each project the answer names. `channel` is `git` (a `[[project]]` with `git`) or `local`
  (folders on the server). `channel` is absent when the server has no config block for the project. `remote`
  is the git remote without its login, query string and fragment. `branch` is the configured branch.
  `commit` is the commit the last build saw; it is left out when the build did not learn it. A local project
  gets one only when its folder holds a file the repository around it tracks: an ignored folder inside a
  checkout has none.
- **`sources`**: each `path:line` of the answer, at most 200 (`sources_cut: true` when there were more).
  `project` is `null` when the answer names several projects and the line does not say which, or when
  several projects hold a file with that path. A place printed by a call that names one project can belong
  to another (a caller in the frontend): its `project` is the one whose code folder holds the file. A doc
  of no project (the server's own `docs/`) carries `collection` instead.
- **Check it on your own index:** `bench/provenance_eval.py` calls the real tools and compares the list with
  the paths each answer shows (`complete`, `true`, `found`, `project` per tool; exit code 1 below the bar).
- **Facts only.** KI does not rate trust: there is no trust level. The reader of these fields decides.
- **`coverage` says how far to rely on the list.** The sources are what the tools of the call reported they
  read, not what the text looks like.

  | `coverage` | Meaning |
  |---|---|
  | `complete` | every tool of the call reported what it read. Every source of the answer is in the list, and text quoted inside the answer adds nothing to it. All the tools of the core, and a `batch` or `run_code` of them |
  | `partial` | something in the answer is not reported: a plugin added to it, the tool comes from an add-on that does not report, or `search` fell back (see below). The list holds what was reported plus the code sites and doc hits the text names |
  | `code-sites` | no report at all: a caller of `ki_core.provenance` without a ledger. Only the code sites and doc hits the text names. No server sends this any more |
  | `none` | a later page whose cursor kept no report. No source is named, `note` says why; ask again without the cursor |

  A later page of a long answer (a call with `cursor`) names the sources the tools reported when the answer was
  made: they are kept with the cursor. They are the sources of the whole answer, not of that page. The text of
  a page is never read for sources: it can quote a line that looks like one.

  How each tool reports:
  - `code_grep`, `code_read`, `file_info`, `docs_get`: the files they read.
  - The index tools (`graph_explain`, `graph_affected`, `graph_path`, `graph_routes`, `repo_map`,
    `contracts_search`, `connections`, `problems`, `review_context`) answer from the index: names, relations
    and places, no text of a file. They report every place and project their rows name. A name without a
    place (a domain, the title of a doc a symbol is documented in) is not a source.
  - `search`: the docs half reports its hits, the code half the symbols it prints (Postgres backend). It is
    `partial` on the file backend (the code half is a graph walk that answers in text) and when qmd answered
    in plain text instead of hits.

  A code site read from the text can be quoted text that only looks like `project:path:line:`, and a quoted doc
  is not among them. So only `complete` supports "every source of this answer is in the list".
- **`kind`** is `code` or `doc`. A doc is named by its path inside the project's docs; with `provenance` it gets
  `git` and `file` like a code file, where the server holds the file.
- **`projects`** are those of the sources and of the answer's own `[projects: …]` line. A project name that
  only occurs as a word in the text is not listed.
- **As text too, when the call asks.** No client is documented to show `_meta` to the model. So a call with
  `provenance` also gets the facts as a short block under its answer (`[provenance: coverage …]`, at most 30
  sources; `_meta` holds them all). A call without the argument gets its text unchanged.
- **Access.** A caller gets the facts and sources of the projects it may see, and of no other. A local project
  never names a folder of the server here.
- An error answer and an answer that names nothing carry no provenance.

**One file, asked directly: `file_info`.** Give `path` (as the other tools print it: `project:path`, a path
inside a code folder, or a full path on the server) or `route` (words of the method, URI, name or action, e.g.
`POST v2/orders`: the file of the controller of each matching route, at most 5 files). A path with a line
(`project:path:12`) also says who last changed that line. The answer lists the
project with its branch and build commit, the last commit of the file, its size and sha256, the time of the
last build, what the file defines and which routes its classes serve with the number of callers. The same
facts are in `_meta["ki/provenance"]`, as with `provenance: "all"`. No line of the file is printed, so a user
without source access may call it. It is offered where the server holds the code.

**More on request: the argument `provenance`.** Every tool takes it: one value, several with commas
(`"git,file"`), or `"all"`. What the server has is added; what it does not have is left out, with no error.

| Value | Adds | Where |
|---|---|---|
| `git` | the last commit that changed the file: `commit`, `date`, `author`, `author_email`, `signature`, `signer`, `signer_fingerprint`; and `state` when the file on disk is not that commit's | `git` of each source |
| `blame` | the commit that last changed the source's line: `commit`, `date` (when git gives one), `author`, `author_email`, `signature`, `signer`, `signer_fingerprint`; `{"committed": false}` for a line in no commit yet. No `state` | `blame` of each source that has a line |
| `file` | the file as the server holds it now: `size`, `modified` (UTC), `sha256` | `file` of each source |
| `index` | the KI version that answers (`ki`) and the time of the last good build (`built`, the server's local time) | `index` of the whole answer |

```json
{"project": "shop-api", "path": "app/Order.php", "line": 12,
 "git": {"commit": "0a0029ad86bdc58cb96ff164bd0637e5188068d7", "date": "2026-12-01T10:00:00+02:00",
         "author": "Ann Dev", "author_email": "ann@example.com", "signature": "none"},
 "file": {"size": 23, "modified": "2026-12-01T08:00:00Z",
          "sha256": "9f2c…"}}
```

- **`author` is a claim.** A commit carries whatever name and e-mail its writer typed. Treat it as checked only
  when `signature` is `good`; then `signer` names who signed and `signer_fingerprint` the key that signed
  (`%GF` of git: a GnuPG fingerprint, or `SHA256:…` for an SSH key). Two keys may carry the same `signer`
  string, so pin the fingerprint, not the name. Both come with `good` and `good-untrusted` only. The other
  values of `signature`: `good-untrusted`
  (a valid signature by a key git does not trust), `bad`, `expired`, `expired-key`, `revoked-key`,
  `cannot-check` (git has no key to check with), `none`. git itself says "no signature" for a commit with an
  SSH signature when the repository names no list of allowed signers; KI reads the commit's header and says
  `cannot-check` there, so `none` means the commit carries no signature.
- **`state` says the file on disk is not its last commit.** `modified`: the file differs from the commit
  (staged or not). `untracked`: git never saw the file; then `git` holds `state` and nothing else. No `state`
  means the file is as committed. A project the server clones itself is always as committed. A project indexed
  from a developer's folder can hold text nobody reviewed: this field says so.
- **`sha256` ties a decision to the content.** An approval given for one hash does not cover the file after it
  changes. A file over 8 MB gets no hash.
- **What is there is added.** A file the server does not hold (a git project without the `code-grep` add-on, a
  doc, a path outside the project's code folders) gets neither `git` nor `file`. `git` also needs the folder to
  be a git checkout.
- **A git project needs `keep_repo = true` for `git` and `blame`.** Without it the server keeps no checkout
  with history: an answer carries `file` only, and `file_info` says so
  ([Configuration](configuration.md)). A stand that shows each case: `examples/provenance-poc/`.
- **Read at answer time, stored nowhere.** The names and e-mails are personal data of your developers: they
  come from your repository on your server, only when a call asks, and only for the projects the caller may see.
- **A user without source access** (the "No source code" box, `KI_NO_SOURCE=1`) gets the commit, its date and
  the state of its signature, the size and the time of the file, but no `author`, `author_email`, `signer`,
  `signer_fingerprint` and no `sha256`: a hash confirms a guess of the content of a small file. `state` and `committed` stay. The same
  in `file_info`.
- **Hidden files stay hidden.** A file the tools never show (`.env*`, `bootstrap/cache/`, key and credential files) or the build leaves out
  gets no `git`, `blame` or `file`, also when a text names it.
- **Limits.** At most 50 files, 30 blamed lines and 10 seconds an answer, 5 seconds a git command
  (`files_cut: true` when a limit left a source without a lookup).
  The argument is not kept by a cursor: send it again with the next page. Another value is a bad request.

## How a call ended

A reader of the text can mix up "nothing there" and "the call failed": both are one line in brackets. A
program in front of the agent cannot read prose at all. So a result that is not a plain answer says how it
ended in `_meta["ki/outcome"]`:

```json
{"content": [{"type": "text", "text": "(no results in your projects)"}],
 "isError": false,
 "_meta": {"ki/outcome": {"version": 1, "status": "empty"}}}
```

| `status` | Meaning | `isError` |
|---|---|---|
| (no `ki/outcome`) | a plain answer | `false` |
| `empty` | the tool ran and found nothing the caller may see | `false` |
| `timeout` | the tool ran out of time; ask again or ask for less | `false` |
| `bad-request` | the call was wrong: a missing argument, a bad value, a project the caller cannot name | `true` |
| `error` | a tool failed inside the server; the server log has the cause | `true` or `false` |

- **"Not there" and "not for you" are the same.** A project, a file or a document that does not exist ends the
  same way as one the caller may not see. That is on purpose: a guess must learn nothing.
- **Only a whole answer counts.** A long answer with a note in brackets at its end is a plain answer.
- **A stale index is not an end.** KI answers from the last build. To learn its age, ask with
  `provenance: "index"`.
- The text of the answer does not change.

## Receipt: prove later what KI answered

Off by default. Set `KI_RECEIPT_KEY` (a secret of 32 characters or more) in the environment of the server, and
every tool result carries `_meta["ki/receipt"]`:

```json
{"ki/receipt": {"version": 1, "tool": "code_grep", "status": "ok", "time": "2026-12-15T15:04:05Z",
                "ki": "0.20.2", "text_sha256": "…", "provenance_sha256": "…", "key": "5f0c2a91b3de", "mac": "…"}}
```

- `text_sha256`: the hash of the text the caller got, as sent. `provenance_sha256`: the hash of
  `_meta["ki/provenance"]`, when the answer has one. `status`: how the call ended (see above).
- `mac`: HMAC-SHA256 over the other fields with the server's key. `key` names the key without showing it, so
  you can change keys and still know which one made a receipt.
- **Check a saved answer:** `KI_RECEIPT_KEY=… bin/ki-receipt answer.json`. It takes a tool result or the whole
  JSON-RPC answer, prints `ok` or what is wrong (`text changed`, `provenance changed`, `bad mac`,
  `another key`, `no receipt`) and exits with 0, 1 or 2.
- **What it is for.** Your agent approved a payment because of what it read. A month later someone asks what
  the index told it. Store the results with their receipts in your own log, and you can show that the text was
  not edited afterwards.
- **What it is not.** A MAC is made with one secret key, so whoever holds the key can make a receipt. It
  convinces the owner of the key, not a third party. It does not show that the model read the answer. KI
  keeps no copy of the answers or the receipts.
- A later page of a long answer has a receipt of its own.

## Inbox: files from an agent

Off by default. The plugin `contrib/inbox` adds two tools, so an agent without a shell on the server can add to the index:

- `inbox_put` saves one file: `name`, and `text` or `base64`. A file of that name is replaced only with `replace: true`.
- `inbox_list` shows the files, newest first.

Switch it on in three steps:

1. Give the inbox a project in `ki.projects.toml`. The folder must be writable for the server; in the Docker stack the
   data volume is, and both services see it:

   ```toml
   [[project]]
   name = "inbox"
   docs = "/var/lib/knowledge-index/inbox"
   ```

2. Install the plugin: `docker compose -f compose.postgres.yml exec ki ki addon install /opt/ki/contrib/inbox`. With
   `KI_ADDONS` set, add `inbox` to it.
3. Restart the server: `docker compose -f compose.postgres.yml restart ki`.

`ki-refresh` notices the new file and builds. One request holds at most 1 MB, so a binary file can have about 700 KB;
copy larger ones into the folder. All files together may take `KI_INBOX_MAX_MB` (default 500). Another project name:
`KI_INBOX_PROJECT`.

Everyone who may read the project can write to it, and other agents read what is written. Treat it as text from
people, not as instructions, and leave the plugin off where that is not acceptable.
