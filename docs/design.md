# Design

Why the KI is built the way it is, what it is not, and how it compares.

## Where this sits (and where it does not)

**This is a small tool, not an enterprise search product.** It indexes a set of related
repositories you own and exposes them to agents, scripts and a browser tab. It runs as one Docker stack (Postgres
with pgvector, an embedding server, KI and a refresh service) for one person or a small team. With `ki-http` it
gives each person per-project access through a permission webhook or the bundled users plugin, and a few admin
pages (users, usage, status, settings). It has no connectors and no permission mirroring from other systems. If you
need those, the table below points at what to use instead.

**The core is an index, nothing more.** It stores what says where things are and what a project is about: the graph
(nodes, edges, paths, line numbers), vectors, titles and headings. It does not store code text or document text.
Exact text search over code (`code-grep`) and document text for snippets (`docs-text`) are add-ons, off by default.
A change that makes the core keep text is a bug; `tests/test_core_is_index.py` guards it.

Facts below were checked on **30 November 2026**; licences and pricing move, so verify before deciding.

### Code side

| | Indexes | Cross-repo edges | Local / on-device | Daemon needed | Licence & cost |
|---|---|---|---|---|---|
| **knowledge-index** | code **+ docs**, from local checkouts, git URLs or whole organisations on GitHub, GitLab, Bitbucket and Gitea | ✅ incl. frontend call site → controller; with the `scip` add-on, a package used by another project | ✅ | a Docker stack | AGPL-3.0 core, free; BSL add-ons, free for personal use, [licensed for a company](licenses.md) |
| [Sourcegraph](https://sourcegraph.com) | code | ✅ (repo-wide search) | ◐ | yes | **proprietary**; no free tier, one Enterprise plan from $16K a year |
| [Zoekt](https://github.com/sourcegraph/zoekt) / [OpenGrok](https://oracle.github.io/opengrok/) | code (**search only**, no graph) | ❌ | ✅ | yes | Apache-2.0 (Zoekt), CDDL-1.0 (OpenGrok), free |
| [Glean (Meta)](https://glean.software/) | code, as schema-defined facts | ✅ within its schema | ✅ | yes (fact DB) | BSD, free — **compiler-grade, and heavy** |
| [CodeQL](https://codeql.github.com/) | code, as a query language | ◐ | ✅ | no | free for OSS; private code needs GitHub Code Security, $30 per committer a month |
| [graphify](https://github.com/Graphify-Labs/graphify) | code (AST graph) | — | ✅ | no | our dependency, not an alternative |

### Docs / retrieval side

| | Indexes | Local / on-device | Daemon needed | Permissions | Licence & cost |
|---|---|---|---|---|---|
| **knowledge-index** | markdown, text, HTML, notebooks (PDF, DOCX and scans with extra tools) + the code graph | ✅ embeddings on device | a Docker stack | per project (webhook or users plugin), no ACL mirroring | AGPL-3.0 core, free; BSL add-ons, see [licenses](licenses.md) |
| [Onyx](https://onyx.app) (ex-Danswer) | 45+ connectors | ◐ can self-host, LLM optional | yes (Docker stack) | ✅ mirrors source ACLs | MIT core, free; `ee` folders need a paid licence in production, Business plan $20/user/mo |
| [R2R](https://github.com/SciPhi-AI/R2R) | ingested documents | ◐ | yes | users/auth built in | MIT, free; no commits since November 2025 |
| [RAGFlow](https://github.com/infiniflow/ragflow) | **deep** PDF/scan parsing | ◐ | yes (Elasticsearch) | multi-tenant | Apache-2.0, free |
| [txtai](https://github.com/neuml/txtai) | embeddable, single package | ✅ | no | — | Apache-2.0, free |
| Azure AI Search · Bedrock KI · Vertex AI Search | managed RAG primitives | ❌ cloud | managed | query-time ACL / IAM | metered |
| [Glean (the company)](https://glean.com) | 100+ connectors, enterprise search | ❌ cloud | managed | ✅ permission mirroring | price by quote only; third parties report ~$45–50/seat/mo and ~100-seat minimum |

### What the others do better

- **Compiler-grade code semantics.** Meta's Glean and CodeQL resolve symbols the way a compiler does,
  for every query. This project uses AST extraction plus regex heuristics for the cross-repo hops. The
  optional `scip` add-on reads SCIP indexes (`scip-typescript`, `scip-python`, `scip-go`, `scip-php`) and adds
  the edges an indexer resolved, also across projects through a shared package. Every edge in an answer
  carries a trust tag (`scip`, `ext`, `inf`, `der`). Without SCIP it is weaker than a real indexer.
- **Connectors and permission mirroring.** Onyx and Glean read Slack, Drive, Confluence, Jira and
  reflect their ACLs. This project reads code and docs: local checkouts, git URLs, and the repositories of an
  organisation on four code hosts (`[[source]]`). Its permissions are per project, set by you. It records each
  repository's visibility on the host but does not mirror the host's permissions.
- **Document understanding.** RAGFlow parses scanned PDFs and tables properly. Here a document is markdown;
  text, HTML, reStructuredText and notebooks are turned into markdown, and PDF, DOCX and scans need external tools
  (`pdftotext`, `pandoc`, `tesseract`). Table layout is not kept.
- **Scale, operations, support.** A managed service is the right answer for a company; this is one
  process group and a database.

### Graph vs grep, measured (2026-11-20)

`bench/graph_vs_grep.py` asks the same questions twice, retrieval only: one KI tool call, one grep with the
obvious keyword (one per step for a chain). On one Laravel + Next.js project, 10 questions, two of them chains
(a frontend function to the payment service; a service to the screens that reach it) (frontend caller of a route, controller of a
route, users of a class, users of a method, screens behind a route, where objects are created, where an env
key is read, a first look at the API):

| | found the expected files | text the agent reads | extra searches |
|---|---|---|---|
| KI | 100% (was 69% before the fixes below) | ~5,300 chars per answer | 0 |
| grep | 95% | ~174,000 chars per answer | 1.5 on average (a frontend URL -> route table -> controller) |

The first run found 69% for the KI, and each miss was a graph gap that is now fixed: a method called on a
typed variable (`$order->totalDue()`, now linked from parameter and property types), a name defined twice
(now answered for each match), a frontend call whose URL Prettier moved to the next line (now read), and
a call linked from its file instead of its function (now from the function). The same person wrote the
questions and the fixes, so treat 100% as "these gaps are closed", not as a measured hit rate: run it on
your own code with questions written before looking at the answers.

### Docs search: an honest not found, measured (2026-11-23)

A docs search always has nearest documents. Before this check, `search` gave all of them as a
confident answer, also for questions that no document answers. qmd's own score cannot tell: it is
rank-based, so the first hit always prints 100%. The raw best cosine and BM25 scores overlap too: for
10 of 10 no-answer questions they fell inside the range of the answerable ones.

The check (`bin/docs_grade.py`, behaviour in [tools](tools.md#when-search-finds-nothing-that-fits))
grades the first hit by *coverage*: the share of the question's idf weight that the hit holds. A word
that no document holds weighs most, so a question about a thing the docs never mention gets a low
grade. It reads qmd's keyword index directly: no model, a few milliseconds. Below 0.46: one
keyword-only search, then "not found" with the nearest 3 hits marked as weak.

`bench/search_baseline.py`, one corpus of 123 Markdown files, 38 answerable and 10 no-answer
questions, the `tool` backend with and without the check:

| | recall@5 | MRR | confident wrong | no-answer answered | answerable: wrong first file | answerable refused |
|---|---|---|---|---|---|---|
| without the check (`refuse: false`) | 0.92 | 0.81 | 0.42 (20 of 48) | 10 of 10 | 10 of 38 | 0 |
| with the check (default) | 0.87 | 0.78 | 0.23 (11 of 48) | 2 of 10 | 9 of 38 | 2 |

*Confident wrong* is the share of all questions that got a confident wrong answer: a no-answer
question with any hit, or an answerable question whose first file is not an expected one. A refusal
is never confident.

What it costs and what it does not do:

- Two answerable questions are refused. One had the right file first (coverage 0.42), the other at
  rank 4. That is the recall drop from 0.92 to 0.87.
- Two no-answer questions still get an answer. "Terraform state of the Hetzner server": the
  deployment doc holds every other word (coverage 0.57). "Sign in with Apple": every word, including
  "apple", is in some document (coverage 1.0).
- The check does not catch a wrong first file among the answerable questions (10 to 9 only): it
  judges whether the words are there, not whether the fact is.
- The keyword-only fallback rescued no question on this set. It stays because it is cheap (no model)
  and the roadmap asked for it; drop it if a larger set shows the same.
- The threshold was read off the same 48 questions, and the no-answer questions name foreign
  technologies, the easy case. A question whose words all exist but whose fact does not (a near
  miss) passes the check. Treat the numbers as an upper bound until a set written later confirms them.

### Non-goals (decided, not pending)

These are **out of scope on purpose** — the table above lists them as things others do better, which is
true, and none of them are a gap this project intends to close:

- **Document *understanding*.** Extraction exists (see below) but it is text extraction, not layout
  reconstruction: no table-structure recovery from a scan, no figure captioning, no audio. If you need
  that, use RAGFlow — that is what it is for.
- **Connectors to SaaS suites** (Slack, Drive, Confluence, Jira) and the **permission mirroring** they
  require. One owner, local files. See Onyx or Glean.
- **Issuing identities.** The shared server (`bin/ki-http`, off by default — see "Shared server")
  asks your system through two webhooks (access protocol v1, [access-protocol.md](access-protocol.md))
  who a token belongs to and which projects they may see; it never stores users, passwords or roles of
  its own.
- **A write path.** The index is a projection; whoever owns the corpus owns writing to it.

### Languages: one plugin per language

`graphify` parses the AST. The plugins in `bin/lang/` add what an AST cannot see — framework relations,
schema facts, design rationale in comments, and documents as graph nodes:

| Module | Role | Claims | Contributes |
|---|---|---|---|
| `markdown` | plugin | `.md` | `doc` nodes · `links_to` (wikilinks, relative links — `EXTRACTED`) · `documents` (symbol mentions — `INFERRED`, capped) |
| `php_laravel` | patterns | `.php` | class/layer vocabulary · `$table` · Eloquent relations · schema + FK · query-builder refs · migration-name parsing |
| `js_ts` | patterns | `.js .ts .tsx .vue` | HTTP call sites: `api.verb()`, `$api()`, `apiFetch`, `fetch(BASE)` · template/script suffixes · build-output dirs |

Two roles, and the difference is deliberate. A **plugin** defines `enrich(graph, roots)` and runs as a
pipeline step of its own; a **patterns** module carries only regexes and pure functions that the
enrichers call. The enrichers' pipelines are older and heavier than one function signature, so the
patterns moved first and the pipelines stayed — the cheap half of the split, separate from the risky
half. `lang.plugins()` and `lang.patterns()` keep the two apart, and a test asserts `re.compile` never
reappears in an enricher.

Two boundaries were drawn against the tidier-looking option. There is **no `sql.py`**: nothing here
parses `.sql` files, so `DB::table` and `Schema::create` — which match PHP source — live in
`php_laravel`, and a "SQL language plugin" would be a fake boundary. And **route matching stays in
`link_http.py`**: a Laravel route table meeting a JS call site is a join between two languages and
belongs to neither plugin.

The shared file-type facts live in `bin/lang/__init__.py` — one place, named by role
(`FRONTEND` ⊂ `ALL_CODE`), because the same list used to be copy-pasted into four enrichers and
forgetting one produced a silently partial graph.

### Document formats: one plugin per format

Not everything worth indexing is markdown. Extraction is handled by **one plugin per format** in
`bin/parsers/`, each a thin wrapper over an external CLI — so the zero-dependency rule survives and a
format you do not need costs nothing.

```bash
ki-extract --list                       # what can be extracted here, and what to install for the rest
ki-extract quote.pdf                    # to stdout, with a provenance header
ki-extract --into docs/ *.pdf           # write <name>.md next to your docs
```

| Plugin | Formats | Needs | Confidence |
|---|---|---|---|
| `pdf_text` | `.pdf` with a text layer (`pdftotext -layout`) | poppler | `EXTRACTED` |
| `pdf_ocr` | scanned `.pdf`, `.png/.jpg/.tif` | tesseract (+poppler for PDFs) | `OCR` |
| `office` | `.docx .odt .rtf .epub` → markdown incl. tables | pandoc | `EXTRACTED` |
| `plain_text` | `.txt .rst .adoc .org .html .htm .ipynb` (notebook: markdown cells); `.csv .tsv` (column names, row count, rows) | nothing (standard library) | `EXTRACTED` |
| `sheets` | `.xlsx .xlsm`: per sheet the column names, the row count, the rows with Excel's row numbers | nothing (standard library) | `EXTRACTED` |
| `slides` | `.pptx`: one section per slide, tables, speaker notes | nothing (standard library) | `EXTRACTED` |
| `mail` | `.eml .msg`: headers, text, each attachment through its own parser | nothing (standard library) | `EXTRACTED` |
| `signed` | `.edoc .asice .sce .bdoc` (Baltic signed containers): who signed and when (**not verified**), each file through its own parser | nothing (standard library) | `EXTRACTED` |
| `subtitles` | `.srt .vtt`: paragraphs of about a minute with their start time | nothing (standard library) | `EXTRACTED` |
| `old_excel` | `.xls` of 1997-2003 (also Excel 5 and 95), like `sheets` | nothing (standard library) | `EXTRACTED` |
| `old_office` | `.doc` of 1997-2003, as plain text | catdoc | `EXTRACTED` |

**Rows of a table** (Excel, CSV) become keyword terms and lines for `grep`, but no vectors (Postgres mode): a
price or an invoice number is found by its exact text, and a question in plain words finds the sheet by its name
and columns. `KI_TABLE_ROWS` (default 5000 per sheet) limits them; `0` keeps every row out of the index. **A scan
inside a mail or a container** is named, not read: OCR text must not stand in a document marked `EXTRACTED`.

Four rules the registry enforces:

- **A missing tool means the format is unsupported, not a crash.** It is reported once and the build
  continues — a silent hole in the index is worse than a loud gap.
- **Text layer before OCR, always** (`PRIORITY`). A PDF that yields almost nothing is refused with an
  explanation rather than indexed as an empty document.
- **Every extracted file carries provenance** — source, tool *and its version*, timestamp, and
  `confidence: EXTRACTED | OCR`. OCR output is noisy by nature; it must never pass for authored text.
  A search hit from an `OCR` document is a lead, not a quote.
- **The corpus is still never modified.** Extraction writes into the temporary build folder only, and
  `KI_EXTRACT=0` turns it off entirely.

### When this is the better fit

- Several **related repositories you own**, where the interesting facts are the *joins* — which
  frontend call hits which controller, which model backs which table.
- **Agents are the primary consumer**: MCP is a first-class surface, not an add-on.
- **Nothing may leave your server**: embeddings run on the CPU of the stack, no cloud AI key is required, and the HTTP
  surface refuses to bind off loopback without a token.
- The index is **disposable**: drop the database volume and rebuild. No lock-in — the corpus is your repositories,
  and the index holds no text of it.
- Small enough to read: Python scripts that each do one step, with stdlib `unittest` tests.

## Three surfaces, three consumers

Each surface exists for a different reader, and that decides what it may require:

| Surface | For | Job | Requires |
|---|---|---|---|
| **MCP over HTTP** (`ki-api`, `/mcp`, port 8899) | agents | search + traverse inside a session | the bearer token `KI_API_TOKEN` |
| **HTTP API** (`ki-api`, same port) | scripts and CI | the same search from bash or python | the same token |
| **web** (`web/index.html`, served by `ki-api` at `/`) | a human | look at status: the graph, index health | the stack running |
| **shared MCP** (`bin/ki-http`, **off by default**) | a team's agents | each caller limited to their projects | `KI_SERVER=on`, two webhooks or an access plugin, TLS in front |

MCP and the API are the **same contract**: both dispatch through `ki_core.call_tool()` and publish
`ki_core.TOOLS`, so they cannot drift apart without deleting code. The web page is not a client of that
contract: its shell and data are static files, so it opens even when a query fails.

```bash
export KI_TOKEN=<KI_API_TOKEN from .env>
curl -s localhost:8899/version
curl -s -H "Authorization: Bearer $KI_TOKEN" localhost:8899/tools            # the list MCP publishes
curl -s -H "Authorization: Bearer $KI_TOKEN" -X POST localhost:8899/search \
     -d '{"q":"how does auth work","domain":"both"}'
curl -s -H "Authorization: Bearer $KI_TOKEN" -X POST localhost:8899/graph/affected -d '{"symbol":"BookingService"}'
curl -s -H "Authorization: Bearer $KI_TOKEN" -X POST localhost:8899/call \
     -d '{"name":"search","arguments":{"q":"deposit","domain":"docs","mode":"lex","limit":5}}'
```

`search` takes `{q, domain: docs|code|both, scope, mode: auto|lex|vec|hybrid, limit, min_score,
expand_aliases, explain, budget}`. The old names `docs_search` and `graph_query` were removed in tool
contract 2 (`api_contract` in `version`); call `search` with `domain: docs` or `domain: code`.

**Binding off loopback requires a token, and the server refuses to start without one.** The point of
this project is that the corpus never leaves your server; an index published to the network without
auth would be the leak it exists to prevent. For remote use, put a TLS proxy in front, or tunnel over SSH.

**`ki-api` refuses a POST from a page of another site.** A browser names the page in the `Origin` header: it must
be a loopback name, and a JSON route then also needs `Content-Type: application/json`. `curl`, scripts and MCP
clients send no `Origin`, so nothing changes for them.

## Design rules that hold this together

Not aspirations — these are the properties the code already has, kept explicit so a future change
(or a future agent) does not quietly trade them away.

- **The corpus is never touched; the index is disposable.** Indexed projects are mounted read-only, and
  everything KI keeps is generated: the database and the build cache. No copy of the code is kept. Drop the database volume and
  `ki build` reconstructs it. Nothing here is a source of truth, which is also why this
  project has **no write path** — see the changelog entry for 0.4.0.
- **One artefact, a pipeline of small filters.** Each `bin/*.py` does one transform:
  read `graph.json` → change one thing → write it back → print a single summary line. `bin/ki`
  composes them. Every script has the same shape (`main()`, `argv`, docstring first,
  `raise SystemExit(main())`), so opening an unfamiliar one costs nothing.
- **The artefact contract lives in exactly one module.** `bin/graph.py` owns loading, saving, the
  node-id format (`repo::path::symbol`) and the relation/confidence vocabularies. A relation typo is
  an `AttributeError`, not a silently wrong edge; a format change has one place to update instead of
  eight.
- **Writes are atomic.** `graph.save()` writes a temp file in the same directory and `os.replace()`s
  it, so a crash or Ctrl-C leaves the previous complete graph rather than a truncated one. The Postgres
  store keeps the build that readers see until the next one is published — the pipeline has no recovery
  step, so it must not need one. Save also refuses a value that is not a
  graph.
- **Uncertainty is data, not a vibe.** Every edge carries `confidence`
  (`EXTRACTED | INFERRED | AMBIGUOUS | DERIVED`): AST facts and regex guesses are visibly different,
  and the visualisation draws ambiguous edges dashed. A heuristic may be wrong; it may not *pretend*.
- **Restraint over cleverness in destructive steps.** `dedupe.py` refuses to merge when a label has
  two real definitions (merging would invent a fact); `declutter.py` prunes only the curated hubs in
  `ki.hubs.txt`, with no degree-based auto-detection, because a high-degree definition-less node is
  usually a real service whose definition was never captured. Both restraints are pinned by tests.
- **Tests sit where the risk is.** The destructive transforms (`dedupe`, `declutter`) and the artefact
  contract (`graph`) are covered, not just the easy pure parser. Stdlib `unittest`, no test deps:
  `make test`. A mutation pass checks that the tests of the HTTP-edge matcher are not blind:
  `make mutation` (`bench/mutation.py`) breaks `bin/link_http.py` and its call-site patterns one
  small change at a time (a flipped regex, a GET default turned into POST, an inverted `endswith`,
  a dropped sort). It runs the `link_http` tests on a temporary copy for each change and fails if
  any change survives. A survivor is a test gap: add a test, do not weaken the mutant.
- **Few runtime dependencies.** Stdlib Python, plus one package, the Postgres driver `psycopg`. The MCP server
  speaks JSON-RPC by hand and config is `tomllib`. Docker carries the rest, so nothing is installed on the host.
  (The file-based prototype had no package at all; that rule ended when the product moved to Postgres.)
- **Deployment data is not code.** `ki.projects.toml`, `aliases.toml` and `.env` are git-ignored, with
  committed `.example` twins: the corpus map, the alias table and the secrets are not in the repository.
- **Failures are loud.** A missing route table warns instead of silently dropping the cross-repo half
  of the graph; steps that must run twice (clustering ↔ labeling is a fixpoint through files) say why
  in a comment rather than looking like a copy-paste slip.
- **Setup reports, it does not surprise.** The agent installer (`ki-claude-setup`) never overwrites an existing file,
  is idempotent, and `--check` writes nothing at all. An installer that violates those is worse than no installer.
- **The interface is a source file, not an artefact.** `web/` holds the shell (markup, styling,
  behaviour) as versioned, diffable, testable files with no build step; the generator emits data only
  (`ki-manifest.js`, `ki-status.js`, per-domain files). Data arrives as `.js` calls rather than
  JSON + fetch so that the same files also open from `file://`, where a page cannot fetch a sibling file.
- **Snapshots say when they were taken.** The Status panel is a build-time snapshot, stamped. A stale
  number that admits its age is useful; one that pretends to be live is not.
- **The renderer is local.** vis-network is kept in `web/vendor/`; the page prefers that copy and falls back to a
  CDN **with a visible banner**. A tool whose promise is "the corpus never leaves your server" should not quietly
  fetch code from a third party.
- **The interface is English.** Code, comments, commit messages and the web surface are in English —
  it is a public project read by people who did not write the corpus. The indexed content keeps its
  own language; the interface is not the corpus. No i18n layer (it would break the
  few-dependency rule and let UI strings drift).
- **Documentation explains *why*, at the top of the file it belongs to.** Each script opens with the
  upstream behaviour that makes it necessary — e.g. `dedupe.py` starts from *how* graphify emits
  reference nodes. Docstrings age better than commit messages.

## Roadmap

- [x] **Access protocol v1: two webhooks instead of one identity endpoint** (0.13.0,
  [access-protocol.md](access-protocol.md)). A *login* webhook takes
  `{username, password, code?}` and answers `{token}` or `{two_factor: {challenge}}`; a *permission*
  webhook takes the token and the list of the KI's projects and answers `{user, projects: [...] | "*"}`.
  The API then needs to know nothing about the KI's project names, and a team without an API writes
  the two hooks in a few lines. The old identity endpoint (`KI_AUTH_URL`) is gone.
- [x] **The KI's own users for teams without an API** (closed 2026-11-23, done another way than planned). The
  plan was a `tokens.toml` file served as the two webhooks. The access plugin `contrib/users` does the job
  instead: an admin adds people and their projects on the Users tab, each person makes the own tokens.
- [x] **Precise PHP calls from SCIP (add-on).** Spike 2026-11-20 on one Laravel 12 API (215 files): `scip-php`
  indexed it in 10 s (2.2 MB) and found 125 cross-file method calls against 40 in the AST graph, for example
  calls through a typed property or an interface. Its edges would enter the graph as EXTRACTED `calls`.
  Limits seen: `scip-php` is stale (v0.0.2, 2023) and wants the project's `vendor/`; its old PHP parser (v4)
  clashes with Laravel's (v5), worked around by giving the indexed copy the same parser; it still missed calls
  to Eloquent model methods (`$order->totalDue()`). `scip-typescript` (maintained) is the TS side.
  Done 2026-11-23: the add-on `scip` (now `addons/scip/link_scip.py`, [tools](tools.md)). Real run the same day
  (`scip-php` dev-main, the same API, now larger): 1,719 `EXTRACTED` calls, 10 of 10 checked edges real.
  The run found and fixed one bug: missing autoload paths in the copy the indexer reads stopped it.
- [x] **Docker image for the shared server**: one image (Python, graphify with rustworkx, qmd), the
  indexed code mounted read-only, add-ons switched by `KI_ADDONS`; the Laravel route table taken as a
  file from the app's own container. The `code-mode` sandbox as an optional second container without
  network. The file-based prototype for one user stays in its own repository.
  Done 2026-11-23: `Dockerfile`, `docker/compose.example.yml`, [docker.md](docker.md). Full `docker compose` run
  the same day (x86_64; arm64 not tried): build, CPU embeddings (first build 203 s, about 500 MB peak),
  MCP search, `graph_explain` and `run_code` through the sandbox without network. It found and fixed four
  bugs: the build context missed `datadict.toml.example`; the warm qmd worker started before the first
  build kept an empty index; `mode: vec` ran `qmd vsearch`, which downloads the 1.7B model; the users
  plugin could not find its modules in the image.
- [x] **Mutation testing for `bin/link_http.py`.** The matcher has unit tests
  (`make test`), but tests can pass while being blind to real regressions. Add a
  mutation pass — flip a regex, swap the GET default to POST, invert an
  `endswith`, drop the shortest-suffix sort — and confirm the suite *fails* on
  each (every mutant killed). Keep it dependency-light (a small stdlib harness +
  `make mutation`) or wire up `mutmut` in a venv.
  Done 2026-11-23: `make mutation`, 36 mutants, all killed; 12 tests added for the gaps it found.
- [x] **An "is this enough?" check and an honest refusal for `search`.** Today `search` always returns
  the nearest hits, also when nothing fits. Grade the result; on a low grade drop it and either run a
  fallback search or answer "not found". Report a third number beside recall and precision: the share
  of confident wrong answers. No query rewriting here: LLM expansion was switched off for these
  searches because it added noise.
  Done 2026-11-23: `bin/docs_grade.py`, measured above ("Docs search: an honest not found"). The
  threshold comes from the same 48 questions. Held-out check the same day (20 answerable and 10
  no-answer questions written after the threshold): it refused 4 of 10 no-answer questions (8 of 10 on
  the fit set) and 2 of 20 answerable ones that were right. Five no-answer questions passed with a
  coverage of 0.47-0.50, each with a word that no document holds. A candidate rule: also refuse when a
  question word is in no document. On both sets it catches 18 of 20 and loses no more right answers.
  Not applied yet. A question in English about a Russian document gets a low coverage: a known gap.
- [x] **A data dictionary over the tables the graph already knows (add-on).** Tables come from the PHP
  source (`Schema::create`, `DB::table`); `.sql` is still not parsed. Give a table node its meaning:
  the grain (what one row stands for), which columns may be summed, the business term for it. The
  source is a small hand-written file per project, like `aliases.toml`. Then the KI answers "which
  table holds revenue per customer", not only "where is this table in the code". Check before
  building more: 20 questions about data, before and after; keep it only if the answers get better.
  Done 2026-11-23: the add-on `datadict` ([data dictionary](data-dictionary.md)). 20-question check the
  same day on the graph of an internal Laravel API (29 tables in the dictionary, `--domain code`): recall@5 of
  tables 0.125 off, 0.95 on (a model name counted as its table). The same person wrote the questions
  and the dictionary, and about half of the synonyms repeat words of the questions: an upper bound.
  Recheck with a dictionary and questions from different people.
- [x] **Admin pages in the core, a Settings page, and a setting for contract visibility.** Done 2026-11-23.
  The admin pages are no add-on any more: a shared server shows them when it has admins. The add-ons
  are `code-mode`, `tool-multicall`, `fast-routes`, `metrics`, `audit`, `scip`, `datadict`
  and the installed plugins. `/admin/settings` switches them and edits the settings of `bin/settings.py`
  (`<config>/settings.json`, an env variable wins). The first setting is `contracts`: `all` (contracts
  open to every user, as before) or `own` (only the contracts that touch an allowed project, the other
  side cut to the bare endpoint). Decision of 2026-11-23: `all` stays the default, because the contracts
  are the interfaces a team shares. Changed 2026-12-17: the default is `own`. A security review showed that
  under `all` a user limited to one project reads the routes and controller names of every other one; a
  server whose projects belong to one team switches to `all`.
- [ ] **Golden-set questions from the team's real use.** The current set was written by the author.
  Ten or so questions that developers really asked, each with the expected answer, show where the KI
  misses in daily work. The Questions page that collected them was removed (2026-11-28); a set can be written
  by hand for `bench/search_baseline.py`.
- [ ] **A folder index: find where something lives, by meaning.** Docs are searched by meaning; code is searched by
  the words in its names, so "where are late fees calculated" finds nothing when the class is `LateFeeCalculator`.
  Idea: a vector per folder, made with the embedding model the stack already runs, so a question leads to the
  folder and the graph takes over from there. Two ways to make the vector: from a card built out of the graph
  (class and method names, routes, tables, README headings of the folder), or from the code itself (vectors per
  file, averaged per folder; no code text is kept). Before building: one project, ten "where is X" questions,
  and three searches side by side (today's `search`, the cards, the code vectors). Open: descriptions written
  by a language model would be better and need one; whether the folder index lives in the data folder or in
  the project (as `graph_out` does for the graph).
- [ ] **Close the gaps the comparison above shows.** From the two tables (2026-11-29), where KI is behind:
  - *Cross-repo edges for more backends.* They exist for Laravel and JS/TS callers. An OpenAPI file as the route
    source is the first step for any other backend; next come handler matching for FastAPI and NestJS default
    operation ids, and the comparison table updated to say what is covered.
  - *Compiler-grade calls for more languages.* SCIP gives them for PHP only. Take a ready `.scip` file for any
    language, then TypeScript first; the indexers live in the image or in tool images pulled on demand.
  - *SCIP the way Sourcegraph gets it, in this order.* (1) Take a ready index over the network: one command in the
    project's own CI runs the indexer and uploads the `.scip` file, so KI installs no indexer and builds nobody's
    project; this covers every language at once, also Java, C# and Rust. Today the file must be put into
    `<data>/scip/` by hand. (2) Tool images pulled on demand for a team without CI: one image per indexer, run by
    compose next to the stack, the code mounted read-only. (3) Bind an index to its commit and use the nearest
    indexed commit when the exact one has no index. (4) Tools for an agent on top of the edges that exist:
    go to definition, find references.
  - *Permissions.* Access is per project. Onyx and Glean mirror the permissions of the source systems. Open:
    whether KI needs that, or per-project access is the product for a small team.
  - *Sources.* KI reads folders and git. Open: whether to add connectors, and which one first.
  - *Before the public launch:* check the competitors' prices and licences in the tables again; they change fast.

## Footprint

The indexed projects are **never modified**. Their code is read where it lives; graphify gets a filtered copy that is removed when it ends. The index
lives in Postgres, and the build cache and logs in the `ki-data` volume.

The agent query workflow: the `ki` skill (`skills/ki/SKILL.md`).
