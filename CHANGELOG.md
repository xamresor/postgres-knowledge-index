# Changelog

All notable changes to **knowledge-index** are recorded here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning is [SemVer](https://semver.org/) with `0.x` semantics: **breaking changes bump the minor**
until the MCP tool contract stabilises at `1.0.0`.

The single source of truth for the current version is the `VERSION` file. It is reported by
`bin/ki --version` and by the MCP server in `initialize` → `serverInfo.version`.

> **Not the same axis:** a consumer may carry its own component-level compatibility field (e.g. a
> plugin/cartridge manifest version). Those numbers and this repo's version are independent and will
> diverge — don't sync them.

## [Unreleased]

### Changed

- Postgres mode: an edited document embeds only the chunks whose text is new. Until now one new line in a long log
  made every vector of that log again, which takes minutes on a server without a GPU. The first build after the
  update adds the keys to the stored vectors (migration 043); nothing is embedded again for it.

## [0.23.3] — 2026-12-23

**After updating, run `ki update` (or `ki docs`) once.** The code map pages already in the index were built
from the whole graph; they stay searchable, with names of other projects, until the documents are built again.
Restart the bundled embedding server too: its fix is in the server itself.

### Security

- A caller limited to some projects saw, in `search` over code on Postgres, the neighbours and the source of
  functions of projects outside its view. Code search now takes the caller's view; a hidden project shows only
  as the far end of an HTTP contract, and only under `contracts: all`.
- The code map showed symbols, routes and tables of other projects in the page of one project. It now has one
  page per domain and project, with that project's members only.
- `api_breaking` printed source lines without the source guard. It now obeys source access and the daily line
  quota; `limit` is at most 50 lines per finding and 500 per answer.
- A community with members outside the caller's view shows as `community <id>`, not under a name that can hold
  a hidden project's folder.
- `explain: true` gives a limited caller no raw keyword scores: they moved with documents it cannot see.
- `docs_scan` makes its search wordings per project, so titles of one project no longer reach callers of
  another. A failed embedding no longer shows the internal address.
- A cursor ends when source access is taken away.
- Code search and `problems` show users of a shared server `project:folder/path`, not paths of the server.
- The refusal of `inbox_put` no longer names its project to a limited caller.
- `ki-api` checks `Origin` on every POST, not only under `/admin`: a page of another site can no longer post to
  a server on the same machine. The server's own page on its public name is allowed.
- A long line in a pasted stack trace froze the server for half a minute (`triage_error`, `triage_ticket`).
  Lines are cut to 2,000 characters and runs of spaces are collapsed before matching.
- `ki-http` closes the connection after a body it did not read, for every method, and answers 400 to
  `Transfer-Encoding`, to two different `Content-Length` values and to a malformed header line. Before, the
  body of a GET could be read as the next request behind a proxy that reuses connections. `ki-api` refuses the
  same requests.
- A new password step ends the pending second-factor challenge; name and token always belong to one person.
- Limits per address count an IPv6 /64 as one client and `::ffff:a.b.c.d` as its IPv4 address; a port in
  `X-Forwarded-For` no longer makes each connection a new client.
- The admin cookie is `Secure` when `KI_PUBLIC_URL` is https.
- `/tokenize` of a remote embedding endpoint gets the API key, as the other calls do.

### Fixed

- KI did not start on Python 3.11 with the add-on `docs-cards` (a syntax error in `cards_query.py`). CI now
  runs the suite on 3.11 and 3.13.
- Switching an add-on on or off reaches its tools without a restart, both ways. One broken plugin tool no
  longer hides the tools of other plugins; a tool with the name of another tool is reported once.
- A dead embedding server cost every search the full timeout. A question now waits `KI_EMBED_QUERY_TIMEOUT`
  (10 s) and, after a failure, searches answer from keywords for 30 s without asking again. A server that is
  only busy with a build does not trip this; a server that answers `/models` but never embeds does, after three
  timeouts in a row. Builds send smaller requests to a slow server.
- A client that left while its request waited blocked the bundled embedding server until a restart.
- The time budget of `search` started before the embedding, and the project filter ran after the best N were
  chosen, so a small project could get an empty answer. The filter is now inside the keyword and the vector
  ranking. With an HNSW index, vector search uses pgvector's iterative scan (see `docs/postgres.md`).
- `docs_scan`: one pass per topic and project runs at a time (parallel passes lost verdicts that were paid
  for); a narrower pass no longer overwrites verdicts outside its scope; `path=<document name>` searches that
  document; a background pass embeds with the long timeout; a call during the start of a pass no longer
  crashes, and a pass that cannot start is marked failed.
- A running MCP task can be read and cancelled after its add-on is switched off.
- Switching `code-grep` on or off takes effect at the next `ki graph`, also when no input changed.
- On a server without ripgrep, `docs_grep` understands `\d`, `\p{L}`, `(?:..)`, `(?i)` and more; a pattern it
  cannot run is an error, no longer an empty answer. With ripgrep it shows a matching line that is not UTF-8.
  `code_grep` without ripgrep reads patterns the same way and searches files that are not UTF-8.
- `docs_get #id` checks the caller's access before it reads.
- `ki remove` also removes the `[project.*]` tables of the project and leaves the file alone when the result
  would not parse.
- An `addons.json` that cannot be read is never overwritten, and no longer switches the access plugin off: the
  last list read stays, and with an access plugin installed and no list read `ki-http` does not start.
- A failed SCIP run no longer uses the index of older code.
- `ki privacy` export and erase cover the admin actions that name the account; what they still miss is listed
  in `docs/privacy-retention.md`.
- Wrong types at `/token` give 400; a users file that cannot be looked up is an outage, not "no users"; a
  second password step during the code step no longer causes a server error.
- A call to an add-on without a license names the license, not the switch.
- Database pools drop dead connections and connect with a 5 s limit; the project list refreshes under a lock;
  the co-change git calls have timeouts.

### Changed

- `co_change`, `co_change_gaps`, `api_breaking`, `triage_error`, `triage_ticket` and `docs_filter` are marked
  read-only, so the read-only key may call them.
- New setting `KI_EMBED_QUERY_TIMEOUT` (see `docs/tuning.md`).
- `docs/server.md` and the home page say what a user without source access still sees (one code line under a
  `search` match), and that hidden documents can move the order of a limited caller's own results.
- CI has a lint job (ruff: unused and undefined names, syntax, mutable defaults).
- The page [Measured](docs/benchmark.md) has two more rows: KI 0.23.2 with no model anywhere and KI 0.23.2
  with index cards and the passes off. Without the passes a session takes 5 to 6 minutes, as with plain grep,
  and the lists are not worse.

## [0.23.2] — 2026-12-22

Every part of the server has a switch, and every switch says how far it is proven.

### Added
- **`KI_DOCS_SCAN` (default `off`): offers `docs_scan`**, the pass of a small model over every candidate
  document. Experimental: a pass cost 2.8 to 6.9 million tokens of the small model in one agent session of the
  bench and took the session from 5 minutes to 12-24, and nobody has shown that it pays back. `docs_filter`
  and the index cards work without it.
- **`KI_TOOLS_OFF`: tools the server does not offer, by name** (`KI_TOOLS_OFF=batch,problems`). Not listed, a
  call refused, not named in the instructions. `version` always stays.
- `KI_OCR`, `KI_DOCS_REFUSE`, `KI_REBUILD_NOTE`, `KI_MCP_SKILLS` (all default `on`): switches for behaviours
  that had none.
- **Every switch and add-on says `stable` or `experimental`, and why**, with the number where there is one:
  the section "Switches" in [tuning](docs/tuning.md), `ki settings show`, `ki addon list`, the Settings page.
  A plugin says it with `STATUS` and `WHY`. A test fails when a tool, an add-on or a behaviour has no switch
  or no status. What guards access, rights and the audit trail has no off switch, on purpose.

### Changed
- **Upgrade note: `docs_scan` is off after the upgrade.** `KI_DOCS_SCAN=on` brings it back. Kept verdicts stay
  in the database, and `docs_filter` answers as before. Switching it off also stops a pass that runs.
- An on/off setting with an unknown word takes its default. Before, it meant on.
- With `code_grep` or `docs_grep` in `KI_TOOLS_OFF`, `grep` searches only the other half.

## [0.23.1] — 2026-12-22

An agent run over documents costs about a third of what it did, and `.xls` files are read correctly.

There is no 0.23.0: its tag was set on a commit without these changes by mistake, and no image was published
under it.

### Added
- **Short answers for documents** (`KI_DOCS_BRIEF`, or `detail` per call): a document is named by its file
  name, a hit is one line, a card value or a pass verdict says `verified at line N`. In `grep` the code lines
  stand under one `project:path` header. The profile `contracts` switches it on, with smaller reads.
- **Many documents in one call**: `docs` on `grep`, `docs_grep` and `docs_filter` answers one line per listed
  document (`KI_DOCS_CHECK`, default on).
- **Instructions that put the cheapest path first** (`KI_DOCS_INSTRUCTIONS`, default `cheap`; `standard`
  restores the text of 0.22).
- **`docs_scan` as an MCP task** (extension `io.modelcontextprotocol/tasks`, 2026-07-28) for clients that
  declare it, over stdio and HTTP (`KI_MCP_TASKS`). `KI_SCAN_WAIT` goes up to 1800 seconds; over stdio the
  server sends progress while a call waits; `ki-http` can stream it (`KI_HTTP_PROGRESS`, default off: not yet
  tried with a real client or proxy).
- **Measured** (2026-12-22, 510 contracts, 37 questions in one agent session, the profile `contracts` with
  `KI_SCAN_WAIT=600` and `batch`, 3 runs, one agent model for all rows): the agent's new tokens 461k -> 174k a
  session, 29 of 29 point questions, mean F1 of 8 lists 0.81 against 0.83. Plain grep on the same model: 294k
  and 0.85; SQL over model-written cards: 263k and 0.87 (one or two runs each). On a held-out set: 205k
  against 426k, F1 0.68 against 0.68. **Not reached:** a session takes 12 to 24 minutes against 5, the passes
  still cost 2.8 to 6.9 M tokens of the small model a session, and lists the card schema does not name lost
  recall on the first set (0.61 -> 0.46). The page [Measured](docs/benchmark.md) has the tables, the prices
  and the calls by tool.
- **`KI_READ_TOKEN`: a second key for `ki-api` that only reads.** Tools that write (`inbox_put`) are not listed for it
  and are refused, also inside `batch` and `run_code`. For a bot or a script that asks questions.

### Changed
- **`docs_scan` answers a topic the index cards already hold from the cards**, without a pass, also under
  another name. One small model call compares a new topic with the card schema; the decision is kept.
  `force: true` runs the pass. `KI_SCAN_CARDS=off` restores the old behaviour. On 21 recorded topics the small
  model mapped 4 to a card check, all correctly, and sent 17 to a pass, 6 of them topics a check covers in part.
  One control session on the held-out questions: 3 topics went to a pass where 6 did, 3.1 M tokens of the small
  model where 6.9 M were spent, 17 minutes against 24; F1 0.64 against 0.67-0.69 (one session).
- A document can be named by its file name; an ambiguous name lists its candidates. A glob that matches
  nothing is tried as a document name. A second `docs_scan` call joins the running pass and says when to call
  again.
- Only `.doc` needs `catdoc` now.
- `make test-all` also runs the tests that touch dates, git or time zones with `TZ=UTC` (about 2.5 minutes).

### Fixed
- **`.xls` files lost letters such as `ā` and the cells after them, and could put garbage into the index**
  (0.22.2): `xls2csv` fails on such letters. KI reads `.xls` itself now, with sheet names and Excel's row
  numbers, and needs no program for it. The next build reads these files again. Output of `catdoc` that is not
  text is refused.
- **A `docs_scan` pass with short answers on lost its text-search candidates** (never released).
- **Code search, triage, the data dictionary and doc-to-code links read names with accents and other scripts
  whole** (`cenradis` finds `Cenrādis`; `CenrādisServiss`, `ЗаказСервис`). No rebuild is needed for search;
  new doc-to-code links appear at the next build.
- The Section line of a hit names the section of the lines shown. A long stdio call no longer blocks other
  calls. A long header line of an extracted document no longer matches a pattern.

## [0.22.2] — 2026-12-22

### Added
- **`grep`: one exact text search over code and documents**, with the options agents know: `mode` (`content`,
  `files`, `count`), `context`, `where`, and the spellings of Claude Code's Grep. It builds on `code_grep` (still
  listed, installed hooks name it) and `docs_grep` (answers, no longer listed next to it). `KI_GREP`.
- **More formats**: Excel (`.xlsx .xlsm .xls`), PowerPoint (`.pptx`), mails with their attachments (`.eml .msg`),
  signed containers of the Baltics (`.edoc .asice .sce .bdoc`; the signer is named, the signature is not
  verified), Word 97-2003 (`.doc`), subtitles (`.srt .vtt`). Only `.doc` and `.xls` need a tool, `catdoc`; it is in
  the image.
- **Rows of tables are searchable.** CSV and TSV gave only their column names; now the rows of every table go into
  the text, up to `KI_TABLE_ROWS` (5000) a sheet, as keyword terms without vectors in Postgres mode.
  **Set `KI_TABLE_ROWS=0` before the next build to keep rows out, as before.**

## [0.22.1] — 2026-12-22

### Fixed
- **`ki/provenance`: a UTC author date is written `+00:00`, never `Z`.** Newer git versions write `Z` for a
  commit made in UTC, so `sources[].git.date` broke the format the contract and its JSON Schema state, and
  differed from `blame.date` in the same answer. Other offsets are unchanged.

### Changed
- **The measured comparison in [tuning](docs/tuning.md) is corrected.** The 0.22.0 text compared KI runs with
  runs of the other methods made a day earlier, on an earlier version of the agent model. Run again on the
  same model (one run each): grep mean F1 0.84 and 300k new tokens, SQL over cards 0.87 and 263k, against KI
  0.83 and 461k. So KI is level or a little behind in quality and costs 1.3 to 1.8 times more, not four
  times. The "before" numbers of 0.22.0 (0.48, 303k) are from the earlier model too.

## [0.22.0] — 2026-12-22

Search over documents, after a bench of 2026-12-21 on 510 English contracts and 45 Latvian legal texts showed
where KI lost: whole documents read at once, no complete lists, slow keyword queries, Latvian keywords.

### Added
- **Settings per project.** `profile` and `[project.settings]` in `ki.projects.toml`, shipped profiles
  (`default`, `code`, `contracts`, `legal`, `scans`, `notes`; your own in `<config>/profiles.toml`), and
  `ki settings show|check|doc|measure`. A build says which build-time setting changed; a search over a stale
  project says "rebuild needed". Every search and build setting of this release is in one registry
  (`bin/tuning.py`), with its scope, when a change applies, what it costs and what was measured:
  [tuning](docs/tuning.md). The env variables work as before. `ki settings show` never prints `KI_CARDS_KEY`.
- **`docs_get` reads a part of a document**: `line`/`lines`, `section`, or a hit's `path:line`. Without them,
  a short document comes whole and a long one as its headings and first lines (`KI_DOCS_WHOLE_CHARS`,
  default 8000); `whole=true` gives the old answer. Docs hits of `search` name their line and section. On a
  replayed agent run over 510 contracts the output of `docs_get` fell from 362,651 to 131,741 characters;
  one such read held the answer for 11 of 28 questions, so an agent often reads twice.
- **`docs_grep`**: every document whose text matches a regular expression, as a complete, counted list
  sorted by path, with the documents it could not search named (a scan without text, a file not on the
  server, the time budget). Accents are ignored by default. On 510 contracts four patterns gave the same
  document sets as `grep -rilE`, 0.2-0.5 s a call. `KI_DOCS_GREP_*`.
- **Add-on `docs-cards`** (Postgres): a model fills an index card per document from a schema
  (`<config>/cards/<project>.toml`) at build time; `docs_filter` lists every document whose card matches a
  filter, with each value's line and quote, and marks the values whose quote was not found. On 20 contracts
  with a small model, 272 of 274 values were found in the text; on 510 contracts 7,698 of 7,739 (13.5 M
  tokens of a small model, 48 minutes). `KI_CARDS_*`.
- **`docs_scan` in the `docs-cards` add-on** (Postgres): every document that has a topic no card field
  names. Candidates come from vectors and `docs_grep`, a model judges each one with a line and a checked
  quote, the pass runs in the background (start, then ask again), and the verdicts are kept, so the same
  topic again is free and `docs_filter` can filter by it. On 510 contracts and two topics with a small
  model: recall 0.57 and 0.81 against checked labels, precision 0.57 and 0.17; about 1.3 million tokens a
  topic. Treat its list as candidates to confirm. `KI_SCAN_*`.
- **Measured after the work** (2026-12-22, 3 agent runs a variant, an agent that has only KI): contract point
  questions 29 of 29 as before; lists the card schema names, mean F1 0.63 → 0.97; lists it does not name,
  recall 0.03 → 0.61; 8 lists together 0.48 → 0.83, level with SQL over cards. On a held-out set of 15
  point questions and 6 lists: 15 of 15, mean F1 0.68, where grep, SQL over cards and all tools together
  reached 0.67-0.70. Latvian: the agent answers from the scanned PDFs themselves, 23 of 23, in half the
  tokens. Next to other tools an agent now calls KI (9 of 9 runs, 0 of 3 before). **Not reached:** a contract
  run got slower and costlier (12 minutes and 461k new tokens against 9 and 303k), because the agent asks a
  running `docs_scan` pass for its progress many times and its answers are long. Details: [tuning](docs/tuning.md).
- **Keyword search word by word.** A plain question in `lex` mode, and every question under
  `KI_DOCS_MODE=bm25`, is searched word by word and summed (`KI_DOCS_LEX_SPLIT`, default on). Numbers such as
  `2021-43-01` are also kept as one term (`KI_DOCS_NUMBER_TERMS`, Postgres, next build). Keywords alone, the
  right document in the top 5: 22 Latvian legal questions 7 -> 17 -> 19; 28 English contract questions
  11 -> 28. A Latvian stemmer was tried and made it worse (17 -> 14): not added.
- **OCR reads pages side by side** (`KI_OCR_JOBS`, default half the cores, at most 4); the text keeps the page
  order. A 34-page scan: 492 s with 1 job, 171 s with 4. For Latvian scans use `KI_OCR_LANGS=lav`: on 62
  pages it kept 99.8% of the letters with diacritics, `lav+eng` 96.1%, `eng+lav` 95.1%.
- **The server describes itself by what it holds.** A documents-only instance describes itself as a search
  over its N documents, lists no graph or route tools, and `search` says what it searches.
  `KI_TOOLS_BY_CONTENT=off` restores the old text. Next to other search tools an agent then called KI in 9 of
  9 runs (0 of 3 before).
- **`ki/provenance` version 1 is a written contract** (`docs/provenance-contract.md`): each field with its
  type and when it is present, stability rules, a fail-closed checklist, and the canonical form behind
  `provenance_sha256`. JSON Schema at `/schemas/ki-provenance-v1.schema.json`.
  `tests/test_provenance_contract.py` freezes the field list. The output is unchanged.
- **The plugin `contrib/inbox`: an agent puts files into the index over MCP.** `inbox_put` saves a text or a small
  binary file into the `docs` folder of the project `inbox`, `inbox_list` shows what is there. Off by default; only
  a caller who may see that project can use it, and a file is replaced only with `replace: true`.
- **`ki-refresh` sees changes in folders without git.** A `code` or `docs` folder that no repository tracks is
  compared by the names, sizes and times of its files (`KI_REFRESH_FOLDERS=off` switches it off).
- **`KI_BIND`** in the stack's `.env`: the host address the port is published on. The default stays `127.0.0.1`.
- **`KI_EMBED_THREADS`**: the number of CPU threads of the embedding server.
- **`signer_fingerprint` in `git` and `blame` of `_meta["ki/provenance"]`**: the fingerprint of the key that
  signed, next to `signer`, for `good` and `good-untrusted`. A `signer` string can be the same for two keys; a
  gateway pins the fingerprint. Asked for by a gateway built on these facts.
- **`examples/provenance-poc/`**: a stand that shows `_meta["ki/provenance"]` on a made-up case, a vendor record
  against an e-mail. Signed and unsigned commits, a signed file with an unsigned line, a plain folder, and the
  raw answers of one run.

### Changed
- **The image reads PDF, office files and scans** (poppler, pandoc, tesseract with English). `--build-arg EXTRACTORS=`
  leaves them out.
- **A first build answers keyword search before the vectors are made.** The words of new projects go in before their vectors; the
  build log says how many chunks are done and about how long the rest takes; vectors are stored as they come, so a
  build that was stopped goes on where it was.

### Fixed
- **A docs keyword search no longer hangs.** It reads all words in one pass: a 20-word query on 510 contracts
  took more than 12 minutes and now 0.04 s, with the same ranking (587 queries compared; 568 gave the same
  documents, order and scores, 16 timed out in the old code). A docs search has a time limit
  (`KI_DOCS_TIMEOUT`, 20 s) and a word cap (`KI_DOCS_MAX_WORDS`, 32); the answer says what it left out.
- **A scanned document is never OCR-ed at answer time.** PDF and office files are extracted within a budget
  per answer (`KI_DOCS_EXTRACT_BUDGET`, 15 s); with `docs-text` the stored text is used and nothing is
  extracted.
- **A second instance no longer restarts the shared embedder.** `KI_EMBED_RELEASE=auto` restarts
  `ki-embed.service` only when the unit belongs to this instance.
- **Embeddings in a container with fewer cores than the machine are no longer about 60 times slower.** The engine
  started one thread per core of the machine and its threads waited for each other. Measured with 4 of 6 cores: a
  query took 2900 ms instead of 45 ms. It now counts the cores it really has and leaves one or two free, because
  another busy program had the same effect.
- **A project without a code file builds.** A folder of `.eml` or `.yaml` files alone failed every build
  ("No code files found") and stayed out of the index. It now gets an empty graph; `code_read`, `code_grep`
  and `file_info` answer for its files.
- **A folder a repository does not track gets no `commit`.** A plain folder inside a checkout, ignored or never
  added, was reported with the `HEAD` of that checkout in `projects[].commit`. Now only a folder with at
  least one tracked file is.
- **`file_info` names `keep_repo`** when a git project has no checkout with history, so no commit, signature
  or blame to report. The docs say it too.
- **The test guard answers before the driver check** (`pg.connect`): on an interpreter without psycopg,
  `make test` failed `test_the_live_schema_is_refused_in_a_test_process`.

### Security
- **`projects[].remote` in `_meta["ki/provenance"]` loses its query string and fragment** as well as its
  login: a token in `?private_token=...` or `#...` of a git URL never reaches an answer. The field keeps its
  name and type.

## [0.21.0] — 2026-12-18

A security release. The review of 2026-12-17 changes three defaults (see "Changed").

### Security
- **The build no longer runs the indexed app.** A Laravel app's routes are read from its `routes/*.php` files.
  Before, the build ran `php artisan route:list` whenever the folder had an `artisan`, so a commit to an indexed
  repository ran as the KI's user with the server's environment. `KI_ROUTES=artisan` asks for the old way; the
  app then gets an emptied environment (`PATH`, `HOME`, `LANG`, `TMPDIR`). The SCIP indexers get no `KI_*` and
  no database variable.
- **A caller that floods the server waits.** `KI_CALL_LIMIT` (600 a minute): per signed-in user in `ki-http`,
  per client address in `ki-api --token`; 429 with `Retry-After`. Before, there was no limit on tool calls.
- **The build's own git calls run no program of a repository** (`bin/ki`, `bin/ki-refresh`): one shell function
  adds the three settings the tools already had.
- **Key and credential files are left out by name**, in code folders and in docs folders: `*.pem`, `*.key`,
  `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `.npmrc`, `.pypirc`, `.netrc`,
  `.htpasswd`, `.git-credentials`, `*.tfvars`, `*.tfstate*`, `*.kdbx`, `*.sqlite`, `*.dump`,
  dumps named as dumps (`*dump*.sql`, `*backup*.sql`, `*.sql.gz`), `docker-compose.override.yml`, `secrets.*`,
  and credentials files that are data (`credentials.json`, `.yml`, `.txt`, `*.enc`, …) (`bin/project_files.py`).
  Narrowed on 2026-12-18 before the tag: the first list had `*.sql` and `credentials.*`, which took schema
  files, raw SQL migrations and modules such as `credentials.ts` out of a code index.
- **`code_read` and `file_info` read a file at the top of a code folder that the build leaves out.** The filter
  never tested the first part of the path: `api:storage/logs/laravel.log`, `api:vendor/...` and `api:tests/...`
  were readable although the build, `code_grep` and the docs said they were not. Fixed.
- **Secrets in answers are redacted.** Every tool answer passes one filter: a PEM private-key block and the
  well-known token formats (AWS, GitHub, Slack, `sk-...`, Stripe live, Google, a JWT after a credential name)
  become `[redacted: looks like a secret]`. By form only, no guessing (`ki_core.redact_secrets`).
- **Invisible characters are removed from every answer** (zero-width, bidi controls, tag characters), and a
  quoted line that imitates a line of the server (`[projects: ...]`, a page footer, a `batch` separator, a
  section line of `search`) gets `| ` in front (`ki_core.strip_invisible`, `_inert`).
- **Provenance of a later page comes from the cursor, never from the text.** The sources the tools reported
  are kept with the cursor. Before, a later page read its sources from its text, where a line of a document
  shaped like `api:app/X.php:10:` became a source with that file's git facts. A cursor without a kept report
  gives `coverage: "none"` and no source.
- **git in indexed folders** runs with `safe.bareRepository=explicit`, `core.fsmonitor=false`,
  `core.hooksPath=/dev/null`, and `git blame` with `--no-textconv`. Before, a committed folder shaped like a
  bare repository made `file_info` and `provenance: "git"` run the program its `config` named (a test shows it).
- **`run_code`**: the Node process gets a memory limit (`RLIMIT_DATA`, `KI_RUN_DATA_MB`, 2048). The server now
  checks whether its Node closes the network under `--permission` (a Node with `--allow-net`), logs a warning
  when it does not, and refuses with `KI_SANDBOX_STRICT=1`. The docs said "no network" without that condition.
- **`ki-api` refuses a request body over 1 MB** (413), as `ki-http` does.
- **`ki vendor` installs the renderer only when its sha256 is the pinned one**; the CDN fallback of the
  dashboard carries the same file's `integrity` hash.
- **`with_source_lines`** (ki-mcp) reads a file only inside its code folder and never one the tools hide.

### Changed
- **Breaking: `contracts` is `own` by default** (it was `all`). A user limited to some projects no longer sees
  the routes, controller names and contract docs of the others. `KI_CONTRACTS=all` or the Settings page
  brings the old behaviour back. A value saved in `settings.json` or set in the environment stays as it is.
- **Breaking: routes come from the route files** unless `KI_ROUTES=artisan` (see above). Routes built in loops
  or from config are not found by reading; a server that needs them sets `KI_ROUTES=artisan` or writes a
  route table (`KI_ROUTES_DIR`).
- **Breaking: the names above leave the index** at the next build. Ordinary code stays: a `credentials.ts`
  module and raw SQL migrations are still indexed; a file named `secrets.*` is not.
- **`code_read` answers with `project:path:first-last`**, not with the path on the server. A user of the
  shared server gets `File: project:folder/path` under a doc hit; a local server still gets the path on disk.
- **`coverage` of provenance**: a later page has the coverage of its answer; the new value `none` replaces
  `code-sites` for a page without a kept report.

### Fixed
- **`code_grep` without ripgrep** said "some files could not be read" at random: the server killed `grep`
  after its output had ended and read the exit code of the kill.

### Added
- **A ready call per tool on the Tools page.** Each form starts with a call that runs as it is on a typical
  web project (`admin.TOOL_EXAMPLES`); `docs_get` names the README of the first project of the server. A test
  checks every example against its tool's schema.

## [0.20.2] — 2026-12-15

### Added
- **How a call ended, as data.** A result that is not a plain answer carries `_meta["ki/outcome"]` with one
  word: `empty` (the tool found nothing the caller may see), `timeout`, `bad-request` or `error`. A plain answer
  carries nothing. A thing that is not there and a thing the caller may not see end the same way. The text
  does not change (`docs/tools.md`, "How a call ended"; `ki_core.outcome`).
- **Receipt of an answer.** With `KI_RECEIPT_KEY` set (32 characters or more), every tool result carries
  `_meta["ki/receipt"]`: the hash of the text the caller got, the hash of its provenance, the tool, the end,
  the time, and an HMAC with the server's key. `bin/ki-receipt` checks a saved answer. Off without the key.
  It convinces the owner of the key, not a third party (`docs/tools.md`, "Receipt").
- **`provenance: "git"` says when a file on disk is not its last commit**: `state` is `modified` or
  `untracked`; left out when the file is as committed. For a project indexed from a developer's folder.
- **Tools page in `/admin`.** Run any tool by hand: the arguments as JSON, then the text an agent would get,
  how the call ended and its `_meta`. The call runs as the signed-in admin, through the same code as an MCP
  call, and is counted in Usage and in the audit events. No script on the page.
- **`docs/threat-model.md`**: what KI defends against, what it leaves to you and what it cannot do.
- **`bench/reproduce/`**: the 20 questions of the Invoice Ninja test, the commits of the code and the steps to
  run it yourself, with the numbers of our run and the one correction we made to them.

### Changed
- An error answer now has `_meta` (with `ki/outcome`); before it had none. It still has no provenance.
- `SECURITY.md` named 0.18 as the supported version; it is 0.20.

## [0.20.1] — 2026-12-15

### Added
- **`bench/provenance_eval.py`: a check of the source list on your own index.** It calls the real tools and
  reads each answer twice: the list in `_meta["ki/provenance"]`, and the paths the text shows. Four numbers
  per tool: `complete`, `true` (a listed source is a real file of its project), `found` (a path the answer
  shows is in the list), `project`. No model, no question file needed. The fixes below came from its first run.
- **A doc of no project names its collection.** A source of kind `doc` without a `project` (the server's own
  `docs/`) carries `collection`, so a reader knows where `server.md` is.

### Fixed
- **A place got the project of the call, not its own.** `graph_affected` with `project` named also prints the
  callers in the frontend; the list gave them the named project. The project of a place is now the one whose
  code folder holds the file. When several other projects hold a file with that path, `project` is `null`.
- **Rows the list did not read.** `- README.md [documents] app/README.md` (a `documents` row outside the code
  folders is a `doc`), `Source: app/X.php` without a line, the namesakes of `graph_explain`
  (`(method, shop-api app/X.php)`), the rows of `problems` (`[web] unknown-route web/lib/x.ts:L306`) and of
  `repo_map` for all projects (the project comes from the `## web:` heading).
- **`provenance: git` on the server's own docs added nothing**: the file was not found.

## [0.20.0] — 2026-12-15

### Added
- Provenance as data. A tool result carries `_meta["ki/provenance"]`: the projects of the answer (channel `git`
  or `local`, the remote without its login, the branch, the commit the last build saw) and its sources, code
  and docs. The tools report what they read into a ledger of the call; `coverage` says whether the list is
  exact (`complete`: every tool of the core; the index tools report the places and projects of their rows),
  reported plus the code sites of the
  text (`partial`), or the code sites of the text only (`code-sites`). The text of the answer is the same.
  Facts only: no trust level. A caller gets the facts of the projects it may see; a user without source access
  gets no names and no hash. For a gateway that rates what an agent reads (`docs/tools.md`, "Provenance";
  `ki_core.provenance`, tests in `tests/test_provenance*.py`, `tests/test_file_info.py`).
- Every tool takes the argument `provenance`, one value or several with commas, or `all`: `git` adds the last
  commit of each source file (commit, date, claimed author and e-mail, the state of the signature, the signer
  of a good one), `blame` the commit of the source's line, `file` its size, time and sha256, `index` the KI version and the time of the last good
  build. Read at answer time and stored nowhere. What the server does not have is left out.
- `file_info`: everything known about one file without its text, asked by `path` or by `route` (the file of
  the route's controller): project, branch, build commit, the last commit of the file, size and sha256, the
  time of the last build, what the file defines, the routes it serves. The facts are also in `_meta`.

### Security
- A user with a daily quota of code lines could pass it inside one `batch`: its calls ran side by side and
  each was checked before any had read. With a quota the calls of a batch now run in turn.
- A call inside `batch` ran without its user: the pool thread started with an empty context, so the call was
  taken for a local caller. A user without source access could read code through
  `batch` → `code_read` / `code_grep`, and the daily quota of code lines did not count there. Each call of a
  batch now runs in a copy of the caller's context.

### Fixed
- The commit of a project in the provenance came from the heads of `ki-refresh`: a server built with
  `ki build` or `ki update` alone named no commit, and after a failed build the refresh heads named a commit
  the index did not hold. The build now records the commits it indexed when its graph is done
  (`<data>/logs/build-heads.txt`, or the row `build_heads` in Postgres), and the server reads those. After
  the upgrade the commits appear with the next build.
- A call that asks with `provenance` gets the facts as a short text block under its answer as well: no client
  is documented to show `_meta` of a tool result to the model.
- Code sites with `[id]` and `(group)` folders (`web/app/[category]/(shop)/page.tsx:L15`) are read whole in the
  provenance of an answer.
- The server did not know the projects `ki sync` lists from a code host (`[[source]]`): it read only the
  hand-written `[[project]]` blocks, so a synced project was "unknown project" in the `project` argument and
  had no remote, branch or commit in the provenance. It now reads `<data>/synced-projects.json` as the build
  does (a hand-written block wins on a name). A running server reads its projects again when the config or
  the synced list changes: no restart after `ki sync`.
- Tests that compared with this machine's own data: `test_pg_tools` (real graph) now checks the code search
  of the Postgres backend as the fixture test does; on a qmd patched to join words with OR, `test_pg_docs` checks that
  the Postgres hits are inside qmd's wider list, in its order.
- A commit with an SSH signature that git cannot check (no list of allowed signers) was reported as
  `signature: none`, as git itself says; it is `cannot-check` now, read from the commit's header.
- `ki.projects.toml` is parsed once per change of the file, not on each call that needs a project block.
- Three tests read the checkout's own data folder and failed on a machine with a local build
  (`test_code_grep`, `test_cheap_answers`): they now state whether the server has the code.

## [0.19.0] — 2026-12-04

### Added
- Access from the git host, off by default (`KI_HOST_ACCESS=on`). For every project synced from a `[[source]]`,
  `bin/host_access.py` asks GitHub, GitLab, Bitbucket Cloud and Data Center, or Gitea who may read the
  repository (collaborators and teams, inherited members, repository and project permissions), and keeps the
  answer in `<data>/host-access.json` (Postgres: `state_kv`). A KI user matches a host identity by the e-mail
  the host verified, or by host logins an admin sets (`github:octocat`; Users tab, or
  `contrib/users/plugin.py add|logins ... --github octocat`). `github:`, `gitlab:` and `bitbucket:` name
  github.com, gitlab.com and bitbucket.org only; a self-hosted instance or a Gitea needs `<host>:<login>`
  (`--host`). A host with a port, or a host named like a provider, goes in square brackets:
  `[git.example.com:8443]:ann`, `[gitlab]:ann`; an ambiguous form is refused with a hint. Bitbucket Cloud matches the account id or UUID, never the nickname; a Gitea team counts only with
  code read access. `KI_HOST_ACCESS_MODE`: `union` (hand grants plus host grants, the default) or `host-only`
  (a synced project needs both; a synced project with no host answer yet stays closed). Postgres replicas take
  turns through a database lock. It runs after `ki sync`, on the
  `ki-refresh` tick every `KI_HOST_ACCESS_INTERVAL` seconds, with `ki host-access` and with "Sync now" on the
  Users tab. Short rate limits are waited out (`Retry-After`, `X-RateLimit-Reset`). A failing host keeps its last
  good answer for `KI_HOST_ACCESS_STALE_HOURS`, then its host grants end and the Users tab shows it in red.
  Changes go to the audit hook (`on_event`), compared by host, every login and e-mail. A person the SSO group map refuses gets no host grants.
  Docs: [server.md](docs/server.md#access-from-the-git-host).
- Retention of records that name a person: the setting `retention_days` (`KI_RETENTION_DAYS`, the Settings page;
  default 90, `0` = forever) deletes old tool calls, audit events, code reading alerts and used OAuth refresh tokens
  at the start and once an hour, in both backends. `retention_args_days` (`KI_RETENTION_ARGS_DAYS`) blanks the
  arguments earlier and keeps the counts. The Settings page says what is kept and for how long (`bin/privacy.py`).
- `ki privacy export --user <name>` prints what the server stores about one person as JSON, and
  `ki privacy erase --user <name>` deletes it everywhere (GDPR); `--account` also removes the users-plugin account
  (a failure exits 1, and so does data it could not read or remove; the other stages still run and the counts show
  only what was deleted). An export that cannot read a store, a file or the accounts names it and exits 1. In file mode erase refuses while ki-http
  runs on the data folder (`--force` overrides).
  `ki privacy prune` applies the retention at once.
- `audit` add-on: a SIEM export. Each audit event and tool call goes out as one JSON line to syslog (RFC 5424 over
  UDP, TCP or TLS), an HTTP endpoint (POST batches with an `Authorization` header; Splunk HEC and Elastic `_bulk`
  formats) or stdout (`KI_AUDIT_SINKS`). A bounded queue per sink drops and counts when the receiver is slow or
  down, so a tool call never waits; the counters are on the Audit tab and on `/metrics`. The HTTP sink follows
  no redirect (the token stays with the configured URL); Elastic items refused with 429 or 5xx are sent again. Field schema:
  `docs/privacy-retention.md`.
- Plugin hooks `on_call(store, call)` (each counted tool call) and `metrics()` (more lines for `/metrics`).
- **Paid add-on `triage`** (`addons/triage/`, BSL 1.1), for people and agents without the code. `triage_error`
  takes a stack trace, an error text, a Sentry event or a Sentry issue id, and answers with the methods the frames
  ran in, the HTTP routes and controllers that lead there, the frontend code that calls them, the domain, the
  files that change together with them (with `co-change` on) and their owners (CODEOWNERS). It reads PHP,
  Python, JS/TS, Java/Kotlin, C#, Go, Rust and Ruby traces. `triage_ticket` takes a ticket text or a Jira key and
  ranks the endpoints, controllers, tables and frontend screens it likely touches, with the words that matched.
  Both use the caller's projects only and print no code without source access. Install with
  `ki addon install <package>/addons/triage`. A fetched Sentry or Jira issue is shown only when its project maps
  to one of the caller's projects (`KI_TRIAGE_PROJECTS`, e.g. `sentry:acme/shop-web=web,api; jira:SHOP=api`; Sentry projects are named with their organization, or a bare slug with `KI_SENTRY_ORG`); an
  issue of another project answers like a missing one, and without the map only callers who see every project
  may fetch. Pasted text works for everyone. `KI_SENTRY_URL` and `KI_JIRA_URL` must be https (http only on
  loopback), redirects that change scheme, host or port are refused, and one lookup has one 15 s budget in all.
  A handler with a namespace matches only its own class, in every handler form (`@`, `#`, `::`,
  `module.Class.method`); a long Python traceback keeps its innermost 400 frames.
  New variables: `KI_SENTRY_URL`, `KI_SENTRY_TOKEN`, `KI_JIRA_URL`, `KI_JIRA_TOKEN`, `KI_TRIAGE_PROJECTS`, `KI_SENTRY_ORG`. See
  `docs/triage.md`.
- Single sign-on in the users add-on (`contrib/users`): OpenID Connect with Okta, Microsoft Entra ID, Google
  Workspace, Keycloak or another provider. Authorization Code with PKCE, discovery, ID token signatures
  checked with the provider's keys (RS256, RS384, RS512, ES256; standard library only), and checks of state,
  nonce, `iss`, `aud`, `azp` and `exp`. Both sign-in pages get "Sign in with …". The first sign-in makes the
  user; a group map (`KI_SSO_GROUPS`, `KI_SSO_GROUPS_FILE`) gives projects, the admin right and "no source
  code", and refreshes them at every sign-in; one group with "no source code" takes the source away. An
  account is created or linked by e-mail only when the provider says `email_verified: true`, or with
  `KI_SSO_TRUST_EMAIL=on` (Microsoft Entra sends no such claim); `email_verified` vouches only for the standard
  `email` claim, so another `KI_SSO_EMAIL_CLAIM` counts only when it equals it. After that the provider's subject
  names the account, and the audit and the OAuth step name the account that owns the token. A sign-in reads the SCIM groups and writes the rights in one transaction, and a change of rights drops
  the cached token verdicts at once.
  `KI_SSO_ONLY=on` switches password sign-in off, and keeps it off when the other SSO settings fail to load.
  With Postgres, a sign-in in progress lives in `state_kv`, so the callback may reach any replica. See
  `docs/sso.md`.
- SCIM 2.0 provisioning in the users add-on at `/scim/v2/` (`KI_SCIM_TOKEN`): users (list with
  `userName eq`, get, create, replace, patch, delete) and groups. Group membership feeds the same group map.
  A deactivated or deleted user loses every token and every admin page session at once. PATCH takes paths with the
  schema URN; a path the server cannot apply answers `400 invalidPath`, a duplicate group name `409`, a bad filter
  `400 invalidFilter`.
- Plugin contract: an entry of `ROUTES` that ends in `/*` answers every path under it; plugin routes take
  POST, PUT, PATCH and DELETE with the body, the query and the page helpers (`forget`, `drop_sessions`,
  `audit`). An access plugin may define `sso_info`, `sso_start` and `sso_finish`; ki-http then answers
  `/sso/start` and `/sso/callback`.
- A release tag publishes `server.json` to the MCP Registry from CI (job `registry` in `image.yml`, after the
  image). It signs in by GitHub OIDC, so no registry token is kept or renewed by hand.
- `lhm.plugin.json`, the LobeHub listing (`npx -y @lobehub/market-cli plugin update` after a release). A test
  checks that it and `server.json` name the version in `VERSION`.
- `make release-catalogs`, after a release tag: updates the LobeHub listing and waits (up to 15 minutes) until
  the MCP Registry lists the version CI published.
- The image is signed and carries an SBOM. CI signs each pushed image keyless with cosign (Sigstore, GitHub
  OIDC), adds an SPDX SBOM and SLSA provenance as BuildKit attestations, and attaches a second SPDX SBOM (syft) as
  a signed attestation. `docs/security.md` shows the `cosign verify` command. Images up to 0.18.0 are not signed.
- `SECURITY.md`: supported versions and how to report a vulnerability.
- `docs/security.md`: what the KI stores, every outgoing network call, sign-in, quotas, audit, encryption,
  supply chain, and short answers to a security questionnaire.
- `docs/dpa.md`: a draft Data Processing Agreement (GDPR Article 28), with when a self-hosted install needs one.
  A draft, not reviewed by a lawyer.
- **A Helm chart for Kubernetes** (`deploy/helm/knowledge-index`, [Kubernetes](docs/kubernetes.md)): the server
  (`ki-http` or `ki-api`) as a Deployment (one replica by default; more with `ingress.sticky`) and an `emptyDir`
  data folder, a CronJob that
  runs `ki-refresh` with the build cache on a PVC, an optional embedding server, Service, Ingress, ConfigMap,
  Secrets (`existingSecret` too), a PodDisruptionBudget. Pods run as user 10001 with a read-only root file
  system and no capabilities. Postgres stays external; `deploy/helm/examples/` has a CloudNativePG cluster and
  its values. `tests/test_helm_chart.py` checks the chart without helm.
- `GET /healthz` on `ki-http` and `ki-api`: `200 {"ok": true}` without a token, no webhook, no database. The
  probe of a load balancer or of Kubernetes. `GET /health` of `ki-api` still needs the token.
- `KI_REBUILD=off`: the Rebuild button of the admin pages starts nothing and says why. The chart sets it on the
  replicas, where the CronJob does the builds.
- [Backup and restore](docs/backup.md): what to back up (the schema, `KI_OAUTH_SEAL_KEY` and the other secrets,
  the config), what is rebuildable, pg_dump and pgBackRest, and a restore procedure. `make backup-test`
  (`tests/test_pg_backup.py`) dumps a test schema, restores it and checks that five tools answer the same and
  every table has the same rows. CI installs the Postgres 17 client for it.

### Changed
- `KI_OAUTH_SPENT_DAYS` is capped by `KI_RETENTION_DAYS` when that is shorter.

### Fixed
- Several servers that start together on an empty database no longer fail on the same migration: `pg.py
  migrate` takes an advisory lock, and the schema is created under a lock too.
- The daily count of code lines per user (`code_lines_per_day`) is one atomic add in Postgres. Two server
  processes that counted at the same moment lost lines (a test counted 141 of 600).

## [0.18.0] — 2026-12-03

### Added
- **Routes read from the source, without running the app.** `routes` may name the folder of a Go or Python
  app: the route calls are read from the code (`bin/code-routes`). Go: chi, gin, echo, gorilla/mux, net/http
  patterns and routers built the same way (Gitea's), with groups, mounted route functions and helpers that take
  the router. Python: Django `path`/`re_path`/`include` and helpers with verb keywords, DRF routers, FastAPI,
  Flask and aiohttp decorators with their prefixes. A Laravel app is read from `routes/*.php` when
  `KI_ROUTES=static` is set or `php artisan route:list` fails. Each route names its handler function, so a
  frontend call links to the Go or Python function that serves it. On Gitea: 1506 routes; on Zulip: 620.
  Java and Kotlin (Spring, JAX-RS), C# (ASP.NET Core attributes, inherited `[Route]`, minimal API) and Rust
  (actix-web, axum) are read the same way.
- Frontend calls through a generated SDK (`getXApi(api).op()`) link to the route by its operation name.
- `code_grep` takes `path` (a folder, as agents pass it to Grep) and cuts the indentation after `file:line:`.
- Frontend calls: a function named after its verb (`GET(`${appSubUrl}/x`)`, `POST(url)`), a client that takes
  one options object (`channel.post({url: "/json/x"})`, `$.ajax({type: "POST", url})`), a verb written before
  the path (`request('POST', endpoint('/api/v1/x'))`), and `/api/v1/...` paths.
- Go and Python functions are nodes of type `function`: the code search ranks them and shows their source, and
  the map of the code lists them and the routes they serve. Before, they were plain symbols, left out of both.
  The domain of Go, Rust and C++ code is its folder, of Python its module, of C#, Java and Kotlin its class file.

### Fixed
- The build said "0 source files" for a project in a language other than PHP, JavaScript or Python, though
  graphify had parsed it. It now counts every staged file and names the three most common extensions.

## [0.17.0] — 2026-12-03

### Added
- **Catalog listings.** `server.json` for the official MCP Registry, `glama.json` for Glama, and the image label
  `io.modelcontextprotocol.server.name` the registry checks to tie the image to this repository.
- **Code search of its own in Postgres mode.** `search` (code) ranks the symbols by the question's words in their
  names and paths (rare words weigh more, classes before methods, symbols linked to other strong hits first) and
  by the names the best docs use, instead of graphify's walk from every matching word. On 52 real agent questions
  it found about three times more of the expected facts, in a shorter answer and 15 times faster.
- `search` (code) shows the source of the best matching functions: `functions` (default 2, max 5, 0 = none). It
  picks the method that ties the best hits together (the controller action that takes the form request and calls
  the service), never a constructor or `rules()`. The answer stays within `budget` (default 1500 tokens in
  Postgres mode): the connections are cut first.
- **A map of the code for projects without docs.** Each build writes one page per domain from the graph
  (`bin/project_map.py`, kept in `<data>/map/`): its HTTP routes and the frontend files that call them, its classes
  by kind with file:line and methods, the tables it uses, and which domains it calls and is called by. The doc
  search finds the pages by plain words. `KI_MAP=0` turns it off. Postgres mode.
- **Documents inside the code folders are indexed**: a package README, a vendor's API spec as PDF next to its
  client. Only document formats (Markdown, PDF, Word, ODT, RTF, reST, AsciiDoc). `KI_IN_CODE_DOCS=0` turns it off.
- A doc hit names the file to open and the lines that hold most of the question's words. The index keeps no doc
  text, so a hit used to be a title the agent had to find on disk; the server reads the lines at answer time.
- **How much source code a user takes out** (`bin/code_guard.py`), on a shared server:
  - a user without source code (`--no-source`, the "No source code" box on the Users tab, `source: false` from a
    permission webhook; `KI_NO_SOURCE=1` for a whole server) gets no `code_read`, no `code_grep` and no function
    bodies; the graph, the routes, the map and the docs still answer. Measured on 40 questions: 0.81 of the
    answers against 0.95-0.99 with the code;
  - `code_lines_per_day` (Settings, off by default): lines of code one user may get per day;
  - `code_files_alert_per_hour` (200 by default): an alert in the server log, `logs/code-alerts.log` and on the
    Settings page when one user opens more different code files in an hour.
  A local server is never limited.
- **Reading the code through the server.** `code_read` (new) gives lines of one file of the projects the caller
  may see, never `.env` or Laravel's generated caches. `code_grep` searches the code on the server's disk without the
  `code-grep` add-on (the add-on still keeps a copy in Postgres for a server without checkouts). `docs_get` reads the
  file from disk when the index keeps no text, a PDF or Word file extracted at answer time. Both tools load at once.
  An agent with no checkout answered 30 questions about a six-repo codebase as well as an agent with the code and
  grep (0.950 against 0.945) at 0.84 of the cost.
- **More frontend calls are linked to their routes**: a versioned path kept in a variable, returned by an arrow,
  handed to a component prop or chosen by `? :`; a variable segment in the middle of a path
  (`customers/${id}/${kind}/deleted` reaches both routes, at most four); Android and other Retrofit clients
  (`@GET("v1/...")`, `bin/lang/mobile.py`). On a real build 40% more call sites were linked.
- `contracts_search` with people's words: when no route holds every word, it answers with the routes of the
  controllers that best match the words (by name and by the docs) instead of an empty answer.
- `bench/agent_ab.py`: the same questions to Claude Code with KI and without it, one verdict against a criterion
  fixed before the run, and a list of problems. It reuses the runs without KI (`--plain-from`), stops after a
  round when the verdict is clear, and takes arms with their own model (`ki@haiku`).

### Fixed
- **About a quarter of the graph's edges pointed the wrong way.** `graphify merge-graphs` composes the project
  graphs as undirected networkx graphs and writes each edge in networkx's order: on a real build 3646 of 12881
  edges came out reversed (callee -> caller), so `graph_affected` listed the callees of a method instead of its
  callers, and a TypeScript type had "no affected nodes". The build merges with `bin/graph.py merge` now: the same
  nodes, edges and ids, each edge in the direction its project graph wrote. Rebuild the graph to get it.
- PHP calls through the service container are linked: `$s = app(X::class)`, `resolve(X::class)`,
  `app()->make(X::class)`, `new X(...)`, and `app(X::class)->m()` directly. A closure's typed parameters count for
  the function it sits in, and code outside functions (a `Schedule::call` in `routes/console.php`) calls from its
  file node.

### Changed
- **The guard hook is soft by default.** It no longer refuses a Grep before the first ki call: after the Grep it
  tells the agent which ki tool answers that question. An agent calls ki and Grep in the same turn, so the hard
  guard refused 29 of them in one A/B run, each a wasted turn. `KI_GUARD=hard` brings the refusal back,
  `KI_GUARD=off` turns the guard off. The installer wires it after (soft) and before (hard) Grep.
- The descriptions of the always-loaded tools are shorter (about a fifth less text on every turn of the agent).
- **The CLAUDE.md rule picks the tool by the question.** The old rule ("also a search for one word") made agents
  use `code_grep` for everything: in an A/B run with Claude Code, 47 of 47 ki calls were `code_grep`, never the
  graph. `install.py` replaces the old rule. The guard hook's message, the reminder hook (new triggers: "who
  calls", "call site", "end to end", ...), the `ki` skill and `code_grep`'s description say the same.
- `ki-mcp` (the local stdio server) ends an answer with the real folder of each code folder of the projects it
  names, e.g. `[files on this machine: renget-api: app/ = /src/rentget/apps/api/app/]`. An agent had guessed the
  folder from the project name and failed seven reads in a row. `KI_LOCAL_PATHS=off` turns it off.
- Copyright of the core and the add-ons is held by the author, Romans Sereda. SIA Mariman sells commercial
  licences under an exclusive licence from him. CLA version 1.2 names Romans Sereda as the Maintainer again
  (1.1 named SIA Mariman; no one had signed 1.0 or 1.1).

### Upgrade notes
- **Five add-ons are paid for company use now:** `scip`, `audit`, `metrics`, `datadict` and `fast-routes`. Their
  code moved from `bin/` to `addons/<name>/`, under the Business Source License 1.1 (`addons/LICENSE`). They stay
  free for personal and non-commercial use. An install that has one of them on keeps it on:
  - with a personal-use declaration (`ki license personal "<name>"`, the Settings page, or the new
    `KI_LICENSE_PERSONAL`) everything works as before: the same tools, answers and build output;
  - in a company without a key the add-on does not load, and the server or the command says why and what to do in
    one line (`ki: add-on scip not loaded: ...`). Take a free 30-day trial key or a license, or switch the add-on off
    with `ki addon off <name>`.
- `KI_METRICS=on`, the old switch of `/metrics`, now means "the `metrics` add-on is on", with the same rule.
- The versions up to 0.16.0 of these five add-ons stay under the AGPL, as they were released.
- Nothing changes in your config: the names of the add-ons, `addons.json`, `KI_ADDONS` and the `addons` table are the
  same.

### Changed: one price, per seat, as a monthly or yearly subscription
- The add-ons a company needs to work with the KI stay in the AGPL core, never gated: `code-grep`, `docs-text`,
  `code-mode`, `tool-multicall`. Eight optional add-ons are paid for company use: `scip`, `audit`, `metrics`,
  `datadict`, `fast-routes`, `co-change`, `api-breaking`, `review`.
- One license covers all of them, also add-ons released while it runs: EUR 15 per seat per month, or
  EUR 150 per seat per year, excl. VAT. A seat is one person who uses the KI in the holder's work, directly
  or through their agent. The price per add-on (EUR 20) and the EUR 50 license are gone. Payment is not open yet.
- It is a monthly or yearly subscription through Paddle that renews until cancelled; after cancelling, the key runs to the end
  of the paid period. After each payment (the first one, a renewal, a change of seats) a new key comes by email and
  replaces the old one. A subscription key is valid to the end of the paid period plus 14 days of grace. Seats can
  be added during the year. The 14-day full refund stays for the first payment.
- A free trial key covers all paid add-ons for 30 days.
- The supplier and licensor is SIA Mariman (registration no. 40203317803, Latgales iela 315-31, Rīga, Latvia): the
  terms, the refund policy, the privacy pages, `addons/LICENSE`, the README and the CLA (version 1.1) say so.

### Added
- The key payload has `seats` (a positive whole number) and, for a trial key, `trial: true`. A key without `seats`
  stays valid and counts as unlimited. `ki license show`, `ki addon list` and the License box of `/admin` show the
  seats, "trial" and the expiry date. The key is still checked offline; the KI makes no call to count seats.
- Calm notices, nothing switched off: in the last 14 days of a key, `the key ends on <date>: set the new key from the
  renewal email`; with more active users in the users store than seats, one line that says so. Both show in
  `/admin` (Status and Settings) and in `ki license show`.
- `KI_LICENSE_PERSONAL="<name>"`: the personal-use declaration from the environment, for a setup configured only by
  environment variables (Docker). A stored declaration wins.
- Generic plugin hooks (`bin/plugins.py`), which the five moved add-ons fill and any plugin may use: a build step
  on the graph (`link_graph`, `build_inputs`), extra text for an answer (`question`, `answer`, `problems`,
  `INSTRUCTIONS`), an HTTP route (`ROUTES`, `http`), an audit event listener (`on_event`), an admin tab for any
  plugin (a fourth field places it after a named tab; `req` has `query` and `usage`), an engine for
  `graph_routes` (`ROUTE_ENGINE`, given to the graph worker as `KI_ROUTE_ENGINE`) and `missing()`.
- `bin/scip_index.py`: the core reads which files a SCIP index covers, for `ki coverage`, without the add-on.
- The wheel ships `addons/` next to `bin/`.

## [0.16.0] — 2026-11-29

The first release of Knowledge Index on Postgres: one Docker stack (Postgres with pgvector, an embedding
server, KI and a refresh service). Everything below this heading up to 0.15.1 is new since then.

### Upgrading from 0.15.x
- **The answer format changed.** An edge line ends with one short trust tag (`scip`, `ext`, `inf`, `der`)
  instead of `[EXTRACTED]` and the other confidence words. A program that reads the answer text (`run_code`, a
  script) must look for the tag.
- **Restart open agent sessions** after the update. A session keeps the MCP server process it started with; the
  `version` tool now says so with a `restart` line when the process is older than the installed files.
- **Pull the new image** (`docker compose -f compose.postgres.yml pull && ... up -d`). It now has PyYAML. The
  schema migrates itself when the `ki` container starts.
- `ki update` now runs `ki sync` first when the config has `[[source]]` blocks and a sync is due
  (`KI_SYNC_INTERVAL`, default one hour). Set `KI_SYNC_INTERVAL=off` to keep the old behaviour.

### Added: a check of the new user's path, and CI
- `make smoke` (`tests/smoke/user_path.sh`) does what the getting-started page tells a new user: a folder with
  `compose.postgres.yml`, `.env` and `config/`, the demo shop as `./code`, `up -d`, `ki build`, the agent's calls
  over MCP with the token, a commit in a demo repository, `ki update`, `down -v`. It checks the content of each
  answer (route contracts, the web -> api connection, the new class after the update) and removes the stack
  and its volumes also on a failure. `KI_SMOKE_IMAGE` picks the image (default the published `:latest`); the
  run uses its own compose project and a free port, so it does not touch a running stack.
- `.github/workflows/image.yml` builds and pushes the image to `ghcr.io/xamresor/postgres-knowledge-index` on a
  push to `main` (`:<short sha>`, `:latest`) and on a tag `v1.2.3` that equals `VERSION` (`:<short sha>`,
  `:1.2.3`). `.github/workflows/tests.yml` runs `tests/run_all.py --fresh-checkout` against a pgvector service
  (the flag lets the 8 tests that need a built KI or `tests/real` stay unrun; any other skip fails).

### Fixed
- The Docker demo showed 0 route contracts: the image has no PHP to run the artisan stub. The demo now has its
  own config (`examples/demo/config/ki.projects.toml`, paths under `/code`) and a ready route table
  (`examples/demo/config/routes/shop-api.json`). It shows 11 route links.
- A file node of Python, TSX, Go and every other code language was typed `symbol`, so `repo_map` said
  "0 files" for such a project. Only `.php`, `.js` and `.ts` were files.
- `compose.postgres.yml`: `KI_PORT` sets the host port of the KI (default 8899).
- The image has PyYAML: an OpenAPI spec in YAML works as a route table. A route table written as a YAML list
  becomes JSON instead of being refused.
- A sync error cut the host's message before masking the token, so a token across the cut left its first
  characters in the output.
- SCIP across projects: scip-typescript does not read a symlinked `package.json` and named no package
  (`npm . .`), so a reference from another project never reached it. Small config files are now copied into the
  indexer's copy. Checked live: two TypeScript packages, 5 cross-project edges.
- `php artisan route:list` and the SCIP indexers no longer get the code-host tokens in their environment.
- In Docker a Laravel app lost its FK edges: the migrations were read only from the `routes` folder, and there
  `routes` names a route table file. They are now read next to the first code folder.
- `ki update` with `[[source]]` blocks runs `ki sync` when it is due (see Upgrading).
- Docs site, light theme: the muted text colour has at least 4.6:1 contrast on every background (was 4.4:1 on
  the sidebar).

### Changed: one trust tag per edge in the answers
- An edge line ends with one short tag instead of the confidence word in brackets:
  `--> InvoiceService [references] scip app/Http/...:L12`. `scip` checked by a compiler index (`EXTRACTED` with
  `_origin` or `_confirmed_by` `ki-scip`), `ext` from the syntax (`EXTRACTED`), `inf` matched by name
  (`INFERRED`), `der` derived by KI (`DERIVED`); any other value in lower case. Fewer characters per line
  (graph_explain on the demo graph: 7-10% shorter) and one answer to "how far can I trust this edge".
- The stored graph does not change: `confidence` and `_origin` stay as they were. `bin/graph.py` `trust_tag`
  holds the mapping; `bin/ki_core.py` `graphify_tags` rewrites the lines that graphify prints.
- graphify knows nothing of SCIP: in the lines it prints (`graph_explain` up to 20 connections, the `EDGE` lines
  of `search`) a SCIP edge shows as `ext`, in both modes. KI's own list (`graph_explain` with more connections, or
  a name picked by ID) shows `scip`.
- Breaking for a program that reads the answer text (`run_code`, a script): look for the tag, not `[EXTRACTED]`.
  The server instructions carry a one-line legend; `skills/ki/SKILL.md` and docs/tools.md explain the tags.

### Added: projects from a code host
- `[[source]]` in `ki.projects.toml` names a GitHub organisation or user, or a GitLab group (also GitHub Enterprise
  and a self-hosted GitLab, `url`), with `include` / `exclude` patterns, and `archived`, `forks`, `prefix`, `docs`,
  `clone`, `token_env`, `max_repos`. `ki sync` lists the repositories through the REST API (standard library only)
  and writes `<data>/synced-projects.json`; each repository becomes a git project (name, clone URL, default branch,
  `docs` and the README). Hand-written `[[project]]` blocks win on a name. A repository gone from the host leaves the
  list with its build data; a hand-written project is never touched. `bin/sync_sources.py`.
- `ki-refresh` runs `ki sync` every `KI_SYNC_INTERVAL` seconds (default 3600) when the config has a source.
- Limits: pages followed on the same host only, a rate limit stops with the time to try again, `max_repos`
  (default 500), 200 pages, `KI_SYNC_TIMEOUT` (default 30 s). A failed source keeps its previous list.
- Tokens only from the environment (`KI_GITHUB_TOKEN`, `KI_GITLAB_TOKEN` or `token_env`): in the request header and
  nowhere else, never over plain http to another machine, not through a redirect to another host. git gets them
  through a credential helper in `GIT_CONFIG_*` variables of the build process: no file, no URL. The list records
  host, path and visibility of each repository for a later mapping of host permissions.
- More hosts for `[[source]]`: `host = "bitbucket"` (Cloud: the workspace, API 2.0, pages by the `next` link of the
  answer; Data Center / Server through `url`: the project key, REST 1.0, pages by `nextPageStart`; it lists no
  default branch, so the build fetches the remote's HEAD) and `host = "gitea"` (Gitea, Forgejo, Codeberg; `url`
  required; `mirrors` to include mirrors). Tokens `KI_BITBUCKET_TOKEN` (`Authorization: Bearer`; git user
  `x-token-auth`, or `KI_BITBUCKET_USER` for a personal token, through the new key `user_env`) and `KI_GITEA_TOKEN`
  (`Authorization: token`). The compose file passes them to the `refresh` service only.

- A git project whose repository has no commit yet is skipped with one line (`skipped: the repository is empty`)
  and is not a build error. Bitbucket Data Center: `org = "~name"` lists a user's personal repositories.

- Fixed: text files in test data and build output (`test/fixtures/page.html`, `out/report.html`, `dist/`) entered
  the docs index when the docs folder is the repository root. The plain-text formats now skip those folders
  (`bin/extract`, `NOT_DOCS`); Markdown, PDF and office files are as before.

### Added: SCIP for any language
- An `INFERRED` edge that a SCIP index confirms (same pair, same relation) becomes `EXTRACTED` with
  `_confirmed_by: ki-scip`, instead of staying a guess.
- Fixed: `api-breaking` searched framework build folders (`.next`, `.nuxt`, `coverage`).
- Docs site: one whole header, the sidebar starts under it.
- `docker/compose.scip.yml` and docs/tools.md: `scip-typescript` and `scip-python` installed into a volume and
  mounted into the stack. Fixed: `scip-python` stopped on a project without git; the step names the project and
  its version (from `pyproject.toml`, else the KI project name and `0.0.0`).
- The add-on `scip` reads a SCIP index of any language, not only PHP. Symbols are parsed by the grammar of
  `scip.proto` (scheme, package, descriptors with their suffix), so functions, methods, types and constants map to
  graph nodes for `scip-typescript`, `scip-python`, `scip-go`, `scip-java` and `scip-php` indexes. The typed ranges of
  the current schema (`single_line_range`, `multi_line_range` and their enclosing forms) are read.
- New edges besides `calls`: `references` (to a type, a constant or a function; from the file node for an import at
  the top of a file) and `implements` (from `SymbolInformation.relationships`). All `EXTRACTED`, `_origin: ki-scip`.
- Across projects: a reference to a symbol that another project's index defines (same scheme, package manager,
  package name and descriptors) links to that project's node; the same version is `EXTRACTED`, another `INFERRED`.
  A package without a name never links across.
- A language names its SCIP indexer in `bin/lang/` (`Language.scip`, a `lang.ScipIndexer`): TypeScript and JavaScript
  (`scip-typescript`, `KI_SCIP_TYPESCRIPT`), Python (`scip-python`, `KI_SCIP_PYTHON`), Go (`scip-go`, `KI_SCIP_GO`),
  PHP (`scip-php`, `KI_SCIP_PHP`). The build runs each one that is on the PATH for a project with files of that
  language, in a filtered copy under `<data>/.build-src/` with the config files linked in, removed after. Its index
  goes to `<data>/scip/<project>.<name>.scip` (`<project>.scip` for PHP, as before). No indexer: the language is
  skipped quietly. Every ready `<data>/scip/<project>[.<name>].scip` is read too.
- `ki coverage` shows the level `scip` for the extensions a project's SCIP index covers.
- The build line is now `SCIP edges: N (calls, references, implements, across projects) — <project> N (how)`.

### Added: coverage report, text documents, OpenAPI routes
- `ki coverage` (also at the end of `ki status`): per project, the extensions of its files, how many, and the level the
  KI gives each one (`ast`, `routes`, `calls`, `data` for code; `text`, `links` for documents). Files no parser takes
  are named with the reason: no parser, a tool to install, a document in a code folder, code outside the `code`
  folders. `bin/lang_coverage.py`.
- One descriptor shape for languages: `lang.Language` (name, extensions, comment openers, role, levels). Every module
  in `bin/lang/` declares `LANGUAGES`; `bin/lang/syntax.py` lists the languages graphify parses at syntax level. A new
  language is one new file. The role sets the enrichers read (`ALL_CODE`, `FRONTEND`) did not change.
- Text documents in the docs search, on the standard library: `.txt .rst .adoc .org .html .htm .ipynb` (notebook:
  markdown cells only), and `.csv .tsv` as column names and row count (no row goes into the index).
  `bin/parsers/plain_text.py`. The docs build takes the list of extensions from the parser registry
  (`bin/extract --extensions`) instead of a list of its own.
- An OpenAPI 3 or Swagger 2 file as the route table: `routes = "api/openapi.json"` (or `.yaml`, `.yml`; YAML needs
  PyYAML for `python3`), or `KI_ROUTES_DIR/<project>.json`. Its paths become rows of the `route:list` shape, with the
  server base path in front; `x-handler` or `operationId` names the function, which the HTTP linker finds by name in
  the backend's graph. So `http_request` edges and contracts work for a backend that is not Laravel. `bin/openapi.py`.

### Changed: no copy of a project in the data folder
- The code is read where it lives, through one filter: `bin/project_files.py` (the excludes and secret rules of the old
  rsync line, safe links only, no devices). The build, the enrichers (`enrich`, `link_data`, `link_php_calls`,
  `link_rationale`, `link_scip`), repo_map's unused scan, code_grep and the code-grep publish into Postgres take files
  through it. Node paths and ids keep their form (`<folder name>/...`).
- graphify cannot read a project in place without changing node paths (it drops files whose real path leaves its root,
  and it takes one root), so it reads a filtered copy in `<data>/.build-src/<name>/` that is removed when graphify ends
  (also on failure). Its output and cache: `<data>/cache/graphs/<name>/graphify-out` (was `repos/<name>/graphify-out`).
- Docs go to the doc index from a temporary `<data>/.build-docs/` (Markdown and the text extracted from PDF and office
  files) that the end of the build removes. PDFs are therefore extracted again on each build that indexes docs.
- Migration: the old `repos/`, `.docs/` and `.docs-contracts/` are removed after the first build without an error; the
  graphify output in `repos/<name>/graphify-out` moves to the cache first. `code = [...]` works as before.
- Fixed: the add-on `api-breaking` still searched `<data>/repos/<project>`, which no longer exists, and answered
  "no breaking use found" with no frontend searched. It reads the frontends where they live now, leaves out
  `node_modules` and build output, and names a caller it could not search (a git project without `keep_repo`).
- Fixed: with a listed folder `bootstrap`, `bootstrap/cache/` was copied (the trailing-slash rsync change of the same
  day); the filter matches the folder's own name again.

### Added: git projects, graph_out, ki add / remove / clean
- `keep_repo = true` on a `git` project keeps the repository in `<data>/cache/repos/<name>/` between builds (a full
  clone with its history, for `co-change` and `code_grep`). Off, the mirror holds one commit and no history: a file the
  repository deleted is not kept. A `https://<token>@host` URL is refused like one with a password.
- A link inside a project that points at a file the filter leaves out (`notes.php -> .env`) is not read.
- `<data>/repos` is no longer removed whole: only the old stage folders of the KI go, never a folder with a `.git`.
- `git = "<url>"` and `branch` in `ki.projects.toml`: a bare mirror in `<data>/cache/git/<name>.git`, a `git archive`
  checkout for the build only, keys only from the environment (a URL with a password is refused). `ki-refresh` asks the
  remote with `git ls-remote`. With the add-on code-grep on, a checkout stays in `<data>/cache/code-grep/<name>/`.
- `graph_out = "data" | "project"` (default `data`, or `KI_GRAPH_OUT`): `project` writes that project's own graphify
  result into `<project>/graphify-out` (and nothing else there); a read-only project fails loudly.
- `ki add <path | url> [name]`, `ki remove <name>`, `ki clean`. Test: `tests/test_no_source_copy.py`.

### Added: the server ships its skills (Skills over MCP)
- `bin/mcp_skills.py`: both transports (`ki-mcp`, `ki-http`/`ki-api`) answer `skills/list`, `skills/get`, `resources/list`
  and `resources/read` on `skill://<name>/...` (extension `io.modelcontextprotocol/skills`, MCP 2026-07-28), and declare
  `resources` plus the extension in `initialize` and in the new `server/discover`. The skills are the folders of `skills/`
  (`ki`, `doc-organization`); the `install/` folder with the hooks is not part of a skill. An agent connected to ki reads
  how to use ki from ki, and the text changes with the server. `ki-claude-setup` still installs the skill for clients
  without the extension. Test: `tests/test_mcp_skills.py`.

### Changed
- Doc search in Postgres mode cuts documents into vectors by section by default (`KI_CHUNKING=sections`; `KI_CHUNKING=qmd` brings qmd's chunks back; `KI_DOCS_FUSION=sum` was already the default). Rebuild to re-embed. Held-out set of 224 questions: recall@5 0.79 -> 0.89, MRR 0.70 -> 0.80; the "not found" check is as precise as before (0.65 -> 0.67), no retune.

### Added: secret rotation of the doc-search vectors
- `KI_VECTOR_KEY` (`bin/vector_key.py`, `docs/vector-key.md`): stored and query vectors are rotated by a secret orthogonal
  matrix. Results are unchanged; a search with another key is refused ("rebuild with `ki build`"); the key's fingerprint
  is in `meta.vector_key_fp`. Pure Python: about 25 s to build the matrix once per key, about 20 ms per vector.

### Added: licenses for the paid add-ons, and a Feedback page
- **License check** (`bin/license.py`): a key `KI1.<payload>.<signature>` is verified offline with a pure-Python
  Ed25519 (no new dependency). `ki license set <key> | show | clear | personal "<name>"`, env `KI_LICENSE`, and a
  License box on the Settings page. The paid add-ons (`BSL = True` in `plugin.py`: `co-change`, `api-breaking`)
  switch on, and load at start, only with a key that covers them or a declaration of personal, non-commercial use.
  An expired key keeps running add-ons, shows a red notice and refuses a new switch. Core add-ons are not gated.
  See `docs/licenses.md`.
- **Feedback page** in `/admin`: the server posts the message, an optional contact and the KI version to
  `https://admin.sereda.lv/ki/feedback` (nothing else). `KI_FEEDBACK_URL` overrides, `off` hides it.

### Removed: the `questions` add-on
The Questions page, `/admin/questions.json`, the label storage (`usage_labels`, dropped by migration 042) and its
tests are gone. An old `addons.json` or `addons` table that names `questions` is ignored.

### Changed: `code_grep` is the optional `code-grep` add-on, off by default
The server keeps no copy of your code text unless asked: with the add-on off the tool is hidden and refused, and the Postgres build empties `code_files`; an agent searches exact text in its own checkout with `grep` or `rg`.

### Changed: document text is the optional `docs-text` add-on, off by default
With Postgres the index keeps no document text and no word positions unless asked: `search` gives path, title and score without a snippet, `docs_get` tells the agent to read the file in its own checkout, a quoted phrase matches when all its words are in the document, and a rebuild empties `doc_content` and the positions.

### Changed: kb renamed to ki (everything; only the environment names keep an old reading)
The product is Knowledge Index, `ki`. Every technical name follows; there are no `kb*` aliases.
- **Commands:** `ki`, `ki-mcp`, `ki-api`, `ki-http`, `ki-login`, `ki-refresh`, `ki-claude-setup`, `ki-install`,
  `ki-extract` (scripts in `bin/`, entry points in `pyproject.toml`). The `kb*` scripts and entry points are deleted.
  Python modules: `ki_core.py`, `ki_api.py` (tests: `_kitest.py`, `test_ki_*.py`, `ki_http`, `ki_login`).
- **Environment:** `KI_*` is read. A `KB_*` that is set while `KI_*` is not becomes `KI_*` (`bin/ki_env.py` for
  Python, a loop at the top of `bin/ki`, `bin/ki-refresh`, `bin/install`, `bin/embed_server.mjs`,
  `sandbox/socket-server.mjs`, `knowledge_index/cli.py`, `contrib/users/plugin.py`). `KI_*` wins when both are set.
  This is the one kept fallback; it goes in the next major version.
- **MCP server name** `ki` (`ki-mcp` answers `serverInfo.name = "ki"`, tools `mcp__ki__*`). The guard hook still counts
  a call of `mcp__kb__*` as a call of the KI, and `install.py` still replaces the `kb-reminder.py` / `kb-guard.py` hooks
  and the old CLAUDE.md rule text of an older install.
- **Data names:** Postgres schema `ki` (`KI_PG_SCHEMA`; the schema `kb` of an existing install is renamed on the
  first connect by `pg.rename_legacy_schema`, with its data), qmd collection prefix `ki-<project>` (`KI_COLLECTION`
  default `ki`), generated files `graphify-out/ki-*`, `.ki-*` state files, `ki.hubs.txt`, `ki.projects.toml`,
  `~/.claude/ki/token`. An existing install renames these by hand, or rebuilds (`ki build`).
- **Subcommand and target:** `ki kb` is `ki docs`, `make kb` is `make docs`; `run_code` calls `ki(tool, args)` only.
- **Docker:** compose service, volumes (`ki-pgdata`, `ki-models`, `ki-data`), `/opt/ki`, container user `ki` and the
  Postgres user and database `ki`. Config: `ki.projects.toml`, `ki.hubs.txt`.
- **Not renamed:** the token prefixes `kbk_`, `kbs_`, `kbo_`: tokens that are already issued start with them.
- Tests: `tests/test_ki_rename.py` pins the environment fallback, the guard prefix and the absence of `kb*` names.

### Added — an agent sets the KB up in one task; Postgres in Docker
- `docs/agent-setup.md`: one page for an AI agent: pick Local or Team, install, configure, build, connect, set the
  rules, check. The site serves it as `/agent-setup.md` too, and `/llms.txt` points agents to it.
- `install.py` of `kb-claude-setup.zip` registers the MCP server (`--mcp-url` with `Bearer ${KB_TOKEN}`, or
  `--mcp-command kb-mcp`) and checks the whole setup with `--check` (skill, hooks, rule, server config, the guard
  refuses a Grep, the server answers). `--python` names the hook interpreter; on Windows it is `py -3` or `python`.
- `kb-claude-setup --out <zip>` writes the same bundle where the admin pages are off (Docker with a token).
- `docker/compose.postgres.yml`: Postgres with pgvector, the embedding server and the KB; the image carries
  `psycopg` 3.3.9; the schema is migrated when the KB container starts.

- **Postgres: the browser sign-in is safe with several server processes** (2026-11-27, findings 6, 7
  and 9 of the audit of the OAuth state in Postgres).
  - **The rows decide, not the memory of a process.** Each process read the clients and tokens once at
    its start. A refresh token used on one process still worked on another, a client revoked on one still
    worked on another, and the next refresh there wrote the deleted client back. Now a refresh takes its
    row with a lease of its own and swaps it for the new pair in one transaction that also checks the
    client row. A reuse is found also when the first use was on another process, and the overlap pairs
    count over all processes. A revoke and the end of a sign-in delete the rows in one transaction. A
    process re-reads an access token and the client list after 5 seconds (`PG_RECHECK`). It writes a known
    client with `UPDATE` only and never inserts a deleted client again. Migration `032_oauth_shared` adds
    two indexes for these statements.
  - **A second import is refused.** `bin/pg_state.py import` adds what the database does not have, so a
    second run after the switch brought back a deleted user (old password, admin rights), a revoked
    client and used tokens. The import now records that it finished (table `state_import`, migration
    `033_import_done`; a database that holds state already counts as imported). A second run exits with
    code 4 and says why; `--again` runs it on purpose.
  - **A slow database no longer stops every request.** The database round trips of a token check, a
    refresh, a revoke, a registration and the clean-up run outside the lock of the process.
  - **Second review of the change.**
    - A new pair, the end of a sign-in and a revoke lock the client row first. An overlap pair made at
      the moment a reuse ends its sign-in no longer survives. The token limit per client holds when two
      pairs are made at once.
    - A pruned row is never one under a live lease. A lease whose time passed counts as no lease.
    - The import is one transaction under a lock: two imports at once cannot both pass the check, and a
      failure leaves nothing. Token rows with numbers that are not finite are left out.
    - Rows of the format before sealing are sealed one by one at the start, and only while the row is
      unchanged. A start no longer writes back a row that another process ended.
    - During an outage, memory answers an access token for 5 minutes after its last good check at most
      (`PG_OUTAGE_GRACE`). A read that raced an end of the sign-in does not fill the cache.
    - A refused refresh token whose deletion cannot be saved answers `503` and stays refused.
    - An upstream logout is a row of `oauth_logouts` (migration `034_oauth_logouts`), written with the
      deletion of the tokens. It goes only after the users plugin ended the token. `logout` and
      `logout_hash` of the plugin take `raise_errors`, which kb-http passes.
    - Numbers in the rows are compared as `numeric`, inside `CASE`: a value such as `1e400` breaks neither
      the clean-up nor a new pair.
    - A registration counts the clients in the database, so `KB_OAUTH_MAX_CLIENTS` holds over all
      processes.
  - **Third review of the change.**
    - One upstream token can serve several clients, so the lock of the client row did not cover a sign-in.
      Every change of one sign-in now takes an advisory lock of its `tid` first. An end of the sign-in on
      one client also reaches a pair in the making on another client.
    - A code for a token whose sign-in ended starts a new sign-in: the old used tokens of that `tid` and
      its pending logout go. A refresh still refuses an ended sign-in.
    - An old unsealed row of an ended sign-in is deleted at the start, not sealed.
    - A pending logout is claimed in its own short transaction and written back when the logout fails. It
      never ends a sign-in that holds rows again at the claim.
    - A token check that meets a drop of cached rows reads again and never answers from the stale row. A
      new pair is not cached when rows were dropped during its transaction. The outage grace is measured
      after the failed read.
    - Refreshes in progress count against `KB_OAUTH_TOKENS_PER_CLIENT`; without room the answer is `503`.
    - The clean-up runs three short transactions and skips locked rows: it never waits for a new pair.
    - kb-http forgets its cached permission answers also when the users store fails to end a token.
  - **Final review of the change.**
    - A replay of an old used token that raced a new sign-in with the same upstream token no longer ends
      that new sign-in: the end needs the triggering used row to still exist, else the answer is "unknown
      refresh token".
    - A pending logout is claimed with a lease (migration `035_oauth_logout_lease`) and deleted only after
      the logout worked. A failed logout during an outage is no longer lost.
    - During an outage, a token check never answers from a cached entry that was dropped during the read.
    - A code deletes the pending logout of its sign-in as its last statement. Before, it could wait for a
      token row of the clean-up while the clean-up waited for that logout row: a deadlock.

- **Security of the browser sign-in that never ends** (2026-11-26, after an audit of the change below).
  - **The token file is no credential.** `logs/oauth-tokens.json` held the tokens of the login webhook in the
    open; a reader of the file or of a backup could use one as a bearer token and in the password field of
    the pages. An entry is now found by the SHA-256 of the client's token, and the token behind it is sealed
    with that client token (`oauth._seal`). A file of the old format is taken over at the start with no new
    sign-in. `KB_OAUTH_SEAL_KEY` adds a second key that is not in the file, against an old backup together
    with an old token of a client.
  - **A stolen refresh token is found out.** A refresh token works once and the server remembers a used one
    (`KB_OAUTH_SPENT_DAYS`, 90). A used token that comes again ends every token of that sign-in and writes
    "refresh token used twice" to the audit log (`KB_OAUTH_REUSE=log`: only the line). For 60 seconds the
    same client gets a second pair (at most 3), so two sessions that refresh at the same moment both go on;
    a call that meets a refresh of the same token in progress waits for it.
  - **A change is saved before the answer.** A refresh or a sign-in whose save fails answers `503` and
    changes nothing; the old refresh token still works. A revoke that cannot be saved is undone and the
    admin page says so. Before, a restart could bring back a used token or a revoked client. A sign-in
    token that the server knows only by its hash after a restart still ends in the users plugin
    (`logout_hash`).
  - **A page session ends only its own sign-in token.** A person who typed the sign-in token of an agent
    into the password field lost that token when the session ended (`logout_page`).

- **An agent signs in once; a person on the pages for 15 idle minutes** (2026-11-26).
  - The access and refresh tokens of the browser sign-in (`/mcp`, OAuth) are kept in
    `<data>/logs/oauth-tokens.json` (mode 0600). They lived in memory, so every restart or deploy of the
    server sent each person through the browser again.
  - A refresh token has no end date (`KB_OAUTH_REFRESH_DAYS`, default `0`, was 30). A sign-in token of an
    agent in the users plugin has no idle end (`KB_SIGNIN_IDLE_DAYS`, default `0`, was 30 days). An admin
    who revokes the client or disables the person, the person on "My tokens", and a new password still end
    it. A page sign-in token that no session ended still goes after 30 idle days.
  - A session of the admin pages ends after 15 minutes without a request (`KB_ADMIN_SESSION_IDLE`, default
    `900`) and after 8 hours in any case. It was 8 hours flat.

- **Setup: kb is the first search tool, and the setup says so** (2026-11-26). An agent that followed the
  setup steps connected the server and stopped: the priority was a "recommended" step. New hook
  `skills/kb/install/kb-guard.py` (`PreToolUse`, matcher `Grep|Glob|Agent|Task`) refuses a Grep or Glob over
  the project and a search sub-agent until the session calls a `kb` tool once. It counts only an assistant
  `tool_use` block in the transcript: a text match is always true, because Claude Code writes the names of the
  deferred tools into the transcript. It lets through a known file, a call inside a sub-agent and a session
  where `kb` is not connected (`KB_GUARD=off`, `KB_GUARD_SERVER`, `KB_GUARD_PATHS`). The `CLAUDE.md` rule is
  now "start every search of the code with `kb`, also a search for one word", with no clause about hard
  questions. `kb-claude-setup.zip` and its `install.py` install the guard and replace the rule of an older
  installer. The quick start has a step 6, and `docs/install.md` step 3 is required and has the checks.

- **"How to" page: one download sets up Claude Code** (2026-11-24). `kb-claude-setup.zip` holds the `kb` and
  `doc-organization` skills, the `kb-reminder.py` hook and `install.py`. `python3 install.py` installs them into
  `~/.claude` (`--project <repo>`: into the repository), adds the hook to `settings.json` and the rule to
  `CLAUDE.md`, and keeps what is there; a repeat changes nothing. The zip is built from the files of the server
  (`admin.howto_bundle`). The steps by hand stay on the page.
- **Docs search stays fast after an idle time** (2026-11-24). `qmd mcp` unloads its model after 5 minutes
  without a query, so the first search after a pause waited for the load (measured on a 4-core server:
  13.5 s against 1.2 s). `kb-http` and `kb-api` now ask the qmd worker a tiny query every
  `KB_WARM_KEEPALIVE` seconds (default 240; `0` = off, the model then leaves the memory when unused).
  `kb-mcp` of one agent session does not: its model still unloads. (`warm.start_keepalive`)
- **A client that closes its connection is one log line, not a traceback** (2026-11-24). `kb-http` and
  `kb-api` printed the whole `BrokenPipeError` traceback of the standard library when an agent or a browser
  went away before the answer. Both servers now run on `mcp_rpc.QuietServer`; every other exception keeps
  its traceback.

- **"How to" page: set up Claude Code** (2026-11-24). A new panel lists what a person does besides the MCP
  connection: install the `kb` and `doc-organization` skills, add the `kb-reminder.py` hook to
  `.claude/settings.json`, add the rule to `CLAUDE.md`, restart and check. The skills and the hook download
  from `/admin/howto/<file>` (a fixed list in `admin.HOWTO_FILES`; a member can download them too). The
  wheel and the Docker image now ship `skills/`.

Review of the fourth round (2026-11-24). Each fix has a test (`tests/test_audit5.py`).

- **Security: contract docs live in collections of their own.** qmd writes `contracts___private.md`,
  `contracts_/private.md` and `contracts/---/private.md` all as `contracts/private.md`, so a path check let
  such a file of a hidden project through `search` and `docs_get`. The build now copies only the real
  contract files (`<docs>/contracts/*.md`, not the README, regular files inside the docs root) into
  `<data>/.docs-contracts/<project>/`, swapped in whole, and indexes each project as the qmd collection
  `<collection>_contracts-<project>`, out of qmd's default search. A limited caller reads the other
  projects only there under `contracts: all`, and not at all under `own`; their doc collections are closed
  as a whole. Contract doc links (`connections`, `contracts_search`) point into these collections. The
  search grade counts the collections the caller searches.
- **The problem scanner reads call sites like link_http.** It skips a pipe, a device and a link out of the
  calls folder, and reads at most `graph.MAX_SOURCE_BYTES`. A FIFO no longer stops the build under the lock.
- **`review_context` with a path of many segments.** The suffix lookup tries only as many segments as the
  deepest graph file has: linear, not quadratic, in the path length.
- **A failed extraction tool is an error.** `run_tool` checks the exit code: output before a crash (for
  example at the memory cap) is not kept as the document. Only the cut at the output cap keeps its text,
  with its note. OCR still ends at the last page of a PDF.
- **Security: a sign-in token that loses its transaction is ended.** The second submit of one sign-in form
  hands its new upstream token to `on_drop`, so orphan tokens do not fill the token quota of the user.
- **The Rebuild button waits for its own build.** `kb-refresh` writes its pid into `KB_REFRESH_ACK` when it
  holds the lock and starts the build; a lock of cron no longer reads as "Rebuild started".
- **kb-refresh sees every change of an outside route table.** A `routes` file counts by its content hash (over
  64 MB: size, inode and the mtime in nanoseconds); `KB_ROUTES_DIR` adds the inode.
- **Security: a source read cannot be redirected between check and open.** `graph.read_source` opens with
  `O_NOFOLLOW` and, on Linux, checks the opened file itself against the root.
- **A contract doc over 4 MB is left out of the shared copy, with a warning,** instead of a cut copy that reads
  as the whole contract.

Fourth audit round (2026-11-24). Each fix has a test.

- **Security: contract docs under `contracts: all`.** A limited caller sees only the contract docs of other
  projects (`*.md` directly in `contracts/`), not their README or the files in sub-folders. The search grade
  counts the same set.
- **Security: "Forgot the password?" answers at once.** The mail goes from a background worker, so the answer
  time no longer shows whether a name exists.
- **The build lock covers every build.** `bin/kb` build commands take `logs/update.lock`, the lock of
  kb-refresh. A second build exits 75 with `busy`. `kb-refresh --force` during a build exits 75 and writes a
  refresh.log line; a tick without changes no longer takes the lock, so the nightly forced build is not
  skipped silently. The admin Rebuild button says "A build is already running" in that case.
- **The graph is published whole.** Post-processing runs in `<data>/.build/graphify-out`; each file moves in
  with one rename, `graph.json` last. `graph.json.prev` is gone.
- **kb-mcp survives a fault inside a tool** (for example a missing `node`, or `kb()` arguments that are not an
  object): it answers with a tool error and keeps serving. `batch` and `run_code` report the fault of one
  nested call in its place. A slow nested call no longer throws away the output of a `run_code` program.
- **Limits.** `review_context` refuses a diff of more than 1000 files and looks paths up by suffix
  (60 000 files x 1000 paths: 2 s to 0.06 s). The filtered graph copy is cut in a graph job slot.
  Ready route tables must be regular files of at most 64 MB. Extraction tools run with a memory cap
  (`KB_EXTRACT_MAX_MEM_MB`, 2048) and an output cap (`KB_EXTRACT_MAX_OUTPUT_MB`, 20).
- **kb-http reads `KB_PUBLIC_URL` and `KB_PUBLIC_LOGIN_URL` from `<data>/smtp.env`** when the environment has
  none. It refuses to start when `KB_PERMISSION_URL` points to a `/local/permissions` that is not this server.
- **Breaking: usage counts key a caller by the stable login id** (`uname`, `username`, `id`, `uid`) before the
  display `name`. Old usage rows keyed by the display name stay apart.
- **An admin without a project signs in.** A users-plugin admin whose projects are all gone from
  `kb.projects.toml`, or who has none, gets into the admin pages to fix it. MCP still refuses a token without
  a project; a member without a project stays out.
- **Security: a daily cap of password mails.** One user gets at most `KB_RESET_PER_DAY` (3) "forgot" or reset
  mails in 24 hours, on top of one per 5 minutes. Over the cap no mail goes; the answer stays the same.
- **Sign-in fixes.** A browser sign-in that never reached `/token`, a revoked client and an ended refresh token
  end their upstream token. A reload of the password-link page asks to open the link again. An unreadable
  users file gives 503 at sign-in. A users change whose save fails does not stay in memory.
- **Fewer rebuild misses and wrong labels.** kb-refresh rebuilds when `kb.hubs.txt`, `VERSION` or an outside
  `routes` table changes; the post-build signature includes the `calls` folders. `link_http` reads call
  sites only inside their `calls` folder. A controller directly in `Controllers/` no longer puts its file
  name into a label. The dashboard no longer counts `db` and `domain` as projects. `problems` under
  `contracts: own` hides only the project names, not paths that hold the same word.

Audit of 2026-11-23 (four reviews: security, query tools, build, server). Each fix has a test.

- **Security: docs results are authorized on qmd's own hits.** A document line that looked like a result
  header (`qmd://kb-other/...`) could carry text of a hidden project past the filter. The "not found" grade
  and its "in no document" words now count only the caller's collections and contract docs.
- **Security: sessions follow their key.** Every request with a session checks the key again: a removed key,
  a password reset or a lost admin right ends the session. A password reset drops the user's sessions.
- **Security: limits.** Sign-in attempts per address and in total (`KB_LOGIN_LIMIT*`, answer 429); OAuth
  client registration, redirect URIs, open sign-ins, unused clients and refresh tokens (`KB_OAUTH_*`).
  Loopback redirect URIs with a backslash, a user part or control characters are refused. A full list
  of clients or sign-ins pushes out the oldest unused entry instead of blocking new ones.
  `KB_TRUSTED_PROXIES` names a proxy outside loopback (Docker) whose `X-Forwarded-For` counts.
  A reset link is checked and used up in one step.
- **Security: job and memory limits.** Graph, docs and sandbox processes are limited where they start, so
  `batch` and `run_code` cannot pass the limits (`KB_MAX_*_JOBS`, `KB_JOB_WAIT`, then "busy"). The value a
  `run_code` program returns is capped; cursors have a byte budget and a cap per caller; `code_grep` stops
  reading at its limit.
- **Security: `kb-api --token` asks for the token on the dashboard files too.** Extraction never writes
  through a symlink, and docs staging drops links that leave the source tree.
- **Fixed: build.** A failed graphify run no longer marks the old graph as up to date. A missing or empty
  code folder, two code folders with one name, or a broken config fail loudly and keep the previous graph.
  Route-table output that is not JSON keeps the last good table. New migrations rebuild the FK edges. A KB
  with only docs projects builds; a one-project KB gets the project tags its links need. The `scip` add-on no longer forces a rebuild on every run. The config is
  read with `tomllib`.
- **Fixed: graph links.** A call, a rationale comment or an SQL use attaches to its own project, not to a
  same-path file of another one. Controllers in `packages/` get their HTTP edges. FK edges work in the
  installed and Docker layouts. `declutter` keeps the project's own classes. More HTTP clients are
  recognised (`axios`, `$http`, `http`). Docs link method mentions and links with an anchor. Domain colours
  stay the same between builds.
- **Fixed: tools.** `page: 2` without a cursor continues where page 1 ended. `search` over a project without
  docs searches its code. A small project's docs search finds its own documents in a large corpus. A name
  defined twice is answered for each definition. `Class::method` finds the method. `repo_map unused` sees
  uses from other projects. A hung graph worker no longer blocks every caller for minutes.
- **Fixed: server.** Any error inside a tool call gets a JSON-RPC answer instead of a closed connection.
  A broken answer of the login webhook is a sign-in error. The admin "Rebuild now" button works (it tested
  the lock file, which always exists). An OAuth refresh during a webhook outage keeps the refresh token.
  Wrong passwords no longer slow the key checks of everyone. A CLI change of `users.json` is no longer lost
  while the server saves. Notifications get no answer. The Questions page keys on the question itself.
- **Second audit round (2026-11-24).**
  - Security: the Settings page cannot switch off the active access plugin or switch on a second one; an
    admin cannot save their own row without a project; wrong passwords count per name and address; the
    global sign-in and registration caps only tighten each address; a flood of `GET /authorize` cannot push
    out another person's sign-in; requests from the same machine count against the password limit.
  - Security: OAuth access tokens are server tokens (`kbo_...`) that end after `KB_OAUTH_TOKEN_TTL` (8 h);
    the client refreshes them. A restart of the server means one more browser sign-in.
  - Security: an MCP batch has at most 50 messages and 16 MB of answers; permission-webhook checks are
    capped (`KB_AUTH_MAX_CHECKS`); malformed tokens get 401 without a webhook call; `review_context`
    refuses inputs over 1000 files, 200000 lines or 1 MB.
  - Security: a project added without a restart stays filtered; the data dictionary no longer tells
    whether a hidden project has a symbol; a contract doc that links out of its project is not indexed;
    `code_grep` never shows `.env` files; code staging never copies `.env*` or `bootstrap/cache/`; docs are
    read only as regular files inside the docs root, at most 2 MiB, in linear time.
  - Fixed: Eloquent relations resolve inside each project (two Laravel projects with the same model names);
    a project that serves itself gets its HTTP edges; staged copies of removed projects are deleted;
    declutter keeps a memberless base class; typed PHP calls stay in their project; `kb-refresh` logs a
    broken config instead of a traceback each minute; an unreadable docs folder warns and the build goes on;
    duplicate or reserved project names are refused.
  - Fixed: `search` `page: N` without a cursor gives the cursor's page N (`limit` 1-50 for more documents);
    `run_code` and `batch` calls get whole answers and keep no cursor; `Class::method` finds the method;
    `repo_map unused` handles two classes with one name; the add-on cache race; the sandbox service
    survives a failed start; `kb-api /mcp` follows the same message rules as `kb-http`.
  - Changed: `.graphifyignore` is removed; the staging copy is the only file filter, so a checkout, a pip
    install and Docker build the same graph.
  - Security: a caller with a list of projects always gets that list as the graph view, also when the list
    holds every project: only a `"*"` grant and a local caller use the unfiltered graph (a rebuild with a new
    project between the check and the answer showed that project).
  - Security: OAuth: a client revoked during a refresh gets no tokens, a token of a removed client stops at
    once, revoking drops the sign-ins in progress; the access token a refresh replaces ends 60 s later, and a
    client keeps at most `KB_OAUTH_TOKENS_PER_CLIENT` (50) tokens. A refresh checks the token behind the
    wrapper as it is, also when it starts with `kbo_`.
  - Security: the self-call header goes only to this server's own port, not to another service on loopback;
    the Settings page protects the access plugin the server started with by its name, and a plugin can say
    `ACCESS = True` in `plugin.py`.
  - Fixed: the password limit keeps at most 10000 addresses and drops expired ones without a rebuild; two
    processes that cut one filtered graph copy no longer break each other (unique temporary files, a lock);
    a changed document whose extraction fails leaves the index; the `repo_map unused` file scan stops at
    its deadline inside one large folder and says it is incomplete.
- **Third audit round (2026-11-24).**
  - Security: `/local/permissions` answers only this server (403 from the network); kb-http calls its access
    plugin in-process, also through the public URL (`KB_PUBLIC_URL`), so sign-ins count under the person's
    address. `KB_ADMINS` / `admins.txt` match only `uname`, `username`, `id` or `uid`, never the display
    `name` (breaking for a webhook that returns only `name`). Reset and invite links carry the value in the
    fragment (`#t=`), out of access logs. Cursors end when the grant type or a setting changes, and have a
    byte cap per caller.
  - Security: code staging drops links out of the code folder, devices and pipes; linkers and the unused
    scan read only regular files inside their project, with a size cap; qmd and graphify output is read as a
    stream with a limit; `docs_get` refuses a hidden path before qmd runs; extraction has budgets
    (`KB_EXTRACT_MAX_MB`, `KB_OCR_MAX_PAGES`); `problems` writes hidden projects as `(hidden)` under `own`.
  - Fixed (outages): a failed "last used" write (full disk) no longer turns every token check into 503;
    at most 4 password hashes at once; a token revoked during its check is not cached; admin-page sign-ins
    have their own quota and end with their session; "New key" no longer signs the person out; OAuth
    `/token` answers `invalid_client` for a revoked client; `KB_OAUTH=off` keeps the admin pages.
  - Fixed (build): project names are checked (`.`/`..` could reach `rm -rf`); a failed copy keeps the last
    stage; `kb-refresh --force` really rebuilds and builds without a git checkout; declutter drops the
    guessed calls into a curated hub the project defines (api `.log()`); `kb label` re-runs the merge; an
    unknown `serves` name is refused; extraction falls back to OCR; doc mentions resolve in their own
    project first; stale dashboard files are deleted; the wheel and sdist ship `contrib/`.
  - Fixed (tools): `review_context` maps lines to symbols by binary search; long docs questions stay in the
    warm worker; `repo:Name` pins work in `graph_explain` and `graph_affected`; a widened scope answers each
    definition of a name; `contracts_search` under `own` is fast; `code_grep` keeps matches when a file is
    unreadable.
  - Added: `kb addon on|off <name>` (switch only).
- **Docs:** the design doc no longer says the tool has no permissions; server, access protocol and tools
  docs list the new settings.

- **Fixed: a sign-in refused at random with "permission webhook answered 503".** Two copies of the users
  store could write `users.json` through one temporary file, and one of them failed with `FileNotFoundError`.
  Every save now takes its own temporary file, and the plugin and the store load once per process under a lock.
- **Changed: a `5xx` answer of the permission webhook is `503`, not `403`, and is not cached.** Before, one
  outage locked the person out for `KB_AUTH_CACHE_SECONDS`.
- **Build times per step.** `bin/kb` prints the seconds of each step and writes one line per build to
  `logs/build-steps.log`.
- **Fixed: the x labels of the build-time chart overlapped,** and the axis jumped to 1,000 for a 455 s maximum.
  The chart now skips labels that do not fit, and the axis has the steps 4, 6 and 8 too.
- **Add-on `scip`: precise PHP calls.** At `kb update` the add-on reads a SCIP index (`scip-php`, or a ready
  `index.scip`) and adds EXTRACTED `calls` edges between methods the graph already has (`bin/link_scip.py`).
- **Docker image for the shared server.** `Dockerfile`, `docker/compose.example.yml` and `docs/docker.md`: one
  image with graphify, rustworkx and qmd, the code mounted read-only, the `code-mode` sandbox as a second
  container without network (`KB_SANDBOX_SOCKET`). A route table can come from a file (`KB_ROUTES_DIR`).
- **`make mutation`.** A stdlib mutation pass over the HTTP-edge matcher; 12 tests added for the gaps it found.
- **`search`: an honest "not found" for docs.** The first hit is graded by how much of the question's specific
  words it holds; a weak answer tries a keyword-only search, then says "not found" and marks the nearest
  hits as weak. `refuse: false` switches it off. `bench/search_baseline.py` reports the share of confident
  wrong answers (0.42 -> 0.23 on the local set, recall@5 0.92 -> 0.87).
- **Add-on `datadict`: a data dictionary.** A hand-written `datadict/<project>.toml` gives each table its
  term, grain and summable columns; `search`, `graph_explain` and `problems` use it. `bench/datadict_eval.py`
  compares search with the add-on off and on.
- **Fixed:** `kb addon install questions` failed with the usage message.
- **Access plugins.** The core still keeps no users. A plugin that defines `login()` and `permissions()`
  answers the two webhooks inside `kb-http`, at `/local/login` and `/local/permissions`, so a system of your
  own needs no separate webhook service; `kb-http` uses these addresses by default while such a plugin is
  on. The plugin may bring pages to `/admin` (`TABS`, `role()`, `page()`): the core checks the session, the
  csrf value and who may open a tab. See `bin/plugins.py`.
- **Plugin `contrib/users`: the KB's own users, rights and tokens.** An admin adds a person on the Users tab,
  chooses the projects and gives a first key. With it the person signs in to the pages and opens
  "My tokens": the own tokens, one per computer, made and removed by the person. A token
  has the rights of its owner. A person who is no admin reaches only that page and the how-to. The Users tab shows
  who is online; a person who is no admin does not see that list. A key or
  token shows once; `users.json` keeps only its SHA-256. It lives until it is removed, and a change holds
  at once. The first admin: `python3 contrib/users/plugin.py add <name> --admin`. Nobody can remove the own
  last token or the own admin right.
- **Plugin `contrib/users`: passwords and "reset password" by mail.** A user name is the e-mail of the person.
  A new person gets a mail with a link and chooses a password; "Forgot the password?" on the sign-in page,
  "Reset password" of an admin and "Send me a link" on "My tokens" send the same mail. A link works once
  (one hour; three days for the first mail), and a mail is built only from `KB_PUBLIC_URL`. A password is
  kept as scrypt with its own salt; five wrong passwords lock the sign-in of a name for 15 minutes. The
  password also works at the browser sign-in of an agent: each sign-in makes a sign-in token, which ends
  after 30 days without a request or with a new password. Mail settings: `<data>/smtp.env` or `KB_SMTP_*`.
  Without mail an admin gives a first key, as before.
- **Access plugins: pages without a session.** `PUBLIC` and `public_page()` (`bin/plugins.py`). The request
  log no longer holds the query string of an `/admin/` page.
- **Admin pages: a "How to" tab** (`/admin/howto`). It gives the address of the server and the commands that
  connect Claude Code: browser sign-in through `/mcp`, or `kb-login` in the terminal. `KB_PUBLIC_LOGIN_URL`
  is the address of the login webhook that a person can reach; the page shows it in the `kb-login` command.

- **Added: the Questions page of the admin** (`/admin/questions`, add-on `questions`, off by default). It lists
  the questions people asked (calls of `search`, `contracts_search`, `code_grep`); an admin labels each one with
  the path or symbol that must be found, "no answer in the corpus" or "skip". A yellow mark beside the tab counts
  the questions without a label. The labelled questions are a golden set from real use
  (`/admin/questions.json`). Labels live in the usage database and stay after the calls are deleted.
- **Added: the setting `contracts`** (`all` | `own`, env `KB_CONTRACTS`). `all` is the default and keeps the
  old behaviour: every signed-in user sees every contract. `own` shows a limited caller only the contracts
  that touch an allowed project: `contracts_search` cuts a hidden route to its method and URI and drops the
  call sites of hidden projects, `connections` shows the hidden end as `(hidden)`, contract docs of hidden
  projects stay out of `search` and `docs_get`, and the filtered graph keeps no node of another project.
  `KB_CONTRACT_EDGES=0` works as before. A local session is not affected.
- **Added: `bin/settings.py` and the Settings page of the admin** (`/admin/settings`). Settings an admin
  changes at run time live in `<config>/settings.json` (atomic writes, read again when the file changes);
  an env variable wins and locks the value on the page. The page also switches the add-ons (`addons.json`,
  now written atomically), marks the ones that need a restart (`fast-routes`, plugins, the access plugin),
  and says when `code-mode` or `scip` misses a piece. Each change is logged with the admin's name.
- **Changed: the admin pages are part of the core, not an add-on.** kb-http shows them when it has admins
  (`KB_ADMINS`, `admins.txt` or an access plugin with roles); kb-api on loopback without a token. An
  `addons.json` or `KB_ADDONS` that still names `admin` works: the name is ignored. `kb addon install admin`
  and `kb addon remove admin` say so and change nothing.

## [0.15.1] — 2026-11-20

- **Added: the documentation site** [knowledge-index.sereda.lv](https://knowledge-index.sereda.lv), built
  with VitePress from `docs/` (`npm run docs:build`; Node is needed only for the site), with a new
  [configuration reference](docs/configuration.md) of every setting and the project file.
- **The name is Knowledge Index again.** The rename to GGRAG in 0.15.0 is undone: the repository is
  github.com/xamresor/knowledge-index again (the old links never stopped working). The add-ons and the audit
  of 0.15.0 stay.

## [0.15.0] — 2026-11-20

- **Renamed: Knowledge Index is now GGRAG** (graph-grounded RAG for code). The package name, the Python
  module, the data folders and the `kb` commands stay as they are, so nothing breaks for an installed copy.

- **Added: the `audit` add-on** (`kb addon install audit`, free core; off by default): the Audit tab of the
  admin pages (`/admin/audit`) with sign-ins and admin actions (browser
  sign-in, refused sign-in with the reason, admin sign-in and sign-out, rebuild, revoked client) and every
  tool call with its user, projects, argument, time and result, filtered by user, tool or errors. Kept in
  the usage database for 90 days.

- **Added: external add-ons (plugins)** — a folder with a `plugin.py` (NAME, DESCRIPTION, TOOLS, call, and
  optionally build) installed with `kb addon install <folder>` and switched on like any add-on. Its tools
  join the list and go through the core's validation, paging, cursors, usage counting and per-project
  access; its build hook runs at the end of `kb update`. A broken plugin is reported and skipped. A plugin
  keeps its own licence, so paid add-ons can live in a private repository (`bin/plugins.py`).

## [0.14.1] — 2026-11-20

- **Fixed: a frontend call is linked from its enclosing function**, not from the whole file. With the file
  as the source, every function of an API module shared all its routes: `graph_routes` from one function
  could leave through another function's route, and `review_context` listed every importer of the module
  instead of the screens that call the changed route.
- **Fixed: `review_context` counts a controller whose class depends on the change** (constructor
  injection, a property) for all its routes, not only the actions that call it directly.
- **Fixed: frontend calls whose URL is on the next line** (`apiFetch<T>(` then the URL, as Prettier writes
  a long call) were not seen. On the author's Next.js app: 69 -> 111 linked calls.
- **Added: PHP calls through typed variables and properties** (`bin/link_php_calls.py`): `Rental $rental`
  then `$rental->total()`, or a promoted `private Payouts $payouts` then `$this->payouts->book()`, become
  INFERRED `calls` edges. 179 new edges on the author's Laravel app.
- **`graph_explain` / `graph_affected` on a name defined several times** answer for each match (up to
  3) instead of asking the agent to pick one.
- Benchmark questions can be chains (one grep per step). After these fixes, on the author's 10 questions:
  KB 100% of the expected files, grep 95%, with ~33x less text from the KB. The questions were written
  by the same person who fixed the misses they showed: a fresh set is needed before trusting 100%.

## [0.14.0] — 2026-11-20

- **Changed: README intro** — what the KB is in one paragraph: one search over related projects and their docs.

- **Added: `bench/graph_vs_grep.py`** — retrieval benchmark of KB answers against plain grep (expected
  files found, text read, extra searches); the questions live outside git. First run and its three kinds
  of misses: `docs/design.md`, "Graph vs grep, measured".

- **Added: `repo_map`** — a first look at a project within a token budget (default 1500): its domains,
  then the classes and frontend modules most of the code depends on, with their busiest methods and the
  routes they serve (`bin/repomap.py`, idea from Aider's repo map). The budget is split between the
  projects asked for. With `unused: true` it lists dead-code candidates instead: nothing in the graph
  depends on them and their names appear in no other indexed file; code that Laravel or a frontend
  framework wires by convention (jobs, listeners, policies, providers, file-system routes …) is never listed.
- **Added: `code_grep`** — exact text search with a regular expression over the indexed code (config
  keys, SQL, error messages, strings), only in the caller's projects; ripgrep when installed, else grep.

- **Faster first call after a rebuild.** The graph worker remembers the last 8 caller views and cuts
  them again in the background as soon as a build has finished (graph.json stopped changing and the
  build's end mark is newer). Before, the first call of each project set after every `kb update` paid
  2-9 s; on a server that rebuilds after each commit that was most of the slow calls. Measured on the
  author's machine: 5 s → 0.03 s for the first `graph_routes` after a rebuild.

- **Changed: usage counters live in SQLite, one row per call** (`usage-local.sqlite`, `usage.sqlite`;
  stdlib `sqlite3`). kb-api and every session's kb-mcp write the same counters; with the JSON file each
  saved its own copy over it and the last writer won. Rows give real p95 per tool, a "slowest calls"
  panel on the admin usage page and p95 in the `usage` tool. An old JSON file is imported once as totals
  and renamed `*.json.imported`. A diff passed to `review_context` is not stored as an argument.
- **Added: `review_context`.** The tool takes a git diff and answers what it touches:
  changed symbols (grouped by file), what depends on them in every project, the HTTP routes through
  them with their frontend callers, the docs that name the changed code and the NOTE/WHY comments next
  to it (`bin/review.py`, run in the graph worker on the caller's view).
- **Licence: AGPL-3.0-or-later** instead of GPL-3.0-or-later, from this version on. The same terms, plus
  one: whoever runs a changed KB as a network service must offer its users the source. The `version` tool
  and the admin pages show the licence and a source link (`KB_SOURCE_URL` for a changed copy).
  Releases up to 0.13.0 stay under GPL-3.0-or-later.

- **Faster `kb update`: only what changed is rebuilt.** A project whose staged files did not change
  (path, size, mtime, graphify version) keeps its graph; a changed one goes through graphify's
  incremental update, and a full `--force` pass runs only when graphify refuses a smaller graph
  (deleted code). Merging and post-processing are skipped when no input changed (project manifests,
  route tables, docs, config, the KB's own code). The qmd collection round runs only when the
  collection set changed. On the author's machine: 138 s → 10 s with nothing changed. `kb build` and
  `KB_FORCE=1` rebuild everything.

## [0.13.0] — 2026-11-20

- **Breaking: access protocol v1 is the only sign-in and access path** ([docs/access-protocol.md](docs/access-protocol.md)).
  Two webhooks: `KB_LOGIN_URL` (POST user name and password, then the code → `{token}` or
  `{two_factor: {challenge}}`) and `KB_PERMISSION_URL` (POST with the token and the KB's project names
  → `{user, projects: [...] | "*"}`), extra headers in `KB_HOOK_HEADERS`. Every request carries
  `"protocol": 1`. Removed: `KB_AUTH_URL` (GET identity endpoint), `KB_LOGIN_API`, `KB_LOGIN_PATH`,
  `KB_LOGIN_2FA_PATH`, `KB_LOGIN_2FA_SETUP_PATH`, `KB_LOGIN_HEADERS`, the `{data: …}` answer wrapper,
  the separate recovery-code field and the authenticator set-up step in `kb-login` (set it up in your
  own app). `kb-login --api` is now `--login-url`. **Upgrade:** add the two webhooks to your API and
  set `KB_PERMISSION_URL` and `KB_LOGIN_URL`; `kb-http` refuses to start without `KB_PERMISSION_URL`.

- **Changed: the README is a short start page** (94 lines instead of 646): what it is, the demo, five
  install steps, what the agent gets, the optional parts. The details moved to `docs/install.md`,
  `docs/server.md` and `docs/design.md`.
- **Added: add-ons, named by what they do** (`bin/addons.py`, `kb addon list|install|remove <name>`):
  `tool-multicall` (batch), `code-mode` (run_code and its sandbox, installed into the data folder),
  `fast-routes` (rustworkx), `metrics`, `admin`. Off by default; an add-on that is off publishes no tool,
  page or route, and only `kb addon install` fetches its pieces. State in `<data>/addons.json` or
  `KB_ADDONS`. **Upgrade note:** `batch` and `run_code` need `kb addon install tool-multicall` /
  `code-mode` now.
- **Added: the `metrics` add-on serves `GET /metrics`** (`KB_METRICS=on` works too) in the Prometheus text format (graph, docs, storage,
  builds, tool calls, errors, time, p95, memory) for Prometheus or PMM; loopback without a token,
  otherwise `KB_METRICS_TOKEN` as bearer or basic-auth password. No dependency, off by default.
- **Changed: the admin pages, redesigned** (Codex mockups, PMM style): tiles with sparklines from the KB's
  own history, build time and calls per day, graph, docs, storage and answer-time panels; the usage page
  is a Query-Analytics-style table per tool (calls sparkline, rate, mean, errors, p95) with filters by
  project, tool and user. Light and dark.
- **Added: usage is counted by every server** (`bin/usage.py`): kb-mcp and kb-api too (as user `local`),
  with hourly history, per-project counts and recent durations for p95.
- **Added: every build logs its time** (`logs/builds.log`, written by `bin/kb` whatever started it).
- **Fixed: build output was staged as code.** `.next` of a Next.js app (2.1 GB) and other build or cache
  folders (`.nuxt`, `.output`, `coverage`, `.turbo`, `.cache`) are no longer copied.

- **Added: the `doc-organization` skill** (`skills/doc-organization/SKILL.md`): the guide below as a
  checklist agents follow when they write, move or tidy docs.
- **Docs: `docs/documentation-guide.md`** — how to write and keep project docs so the graph links them to
  the code (domains, heads, plans apart, contract docs, links and names in backticks, checks with the KB).

- **Added: local MCP over HTTP and local admin pages in `kb-api`** (`make serve`): `POST /mcp` speaks
  MCP JSON-RPC, `/admin` shows the status, index charts and the rebuild button without sign-in, only
  without a token on loopback; forms carry a per-process token and a cross-site `Origin` is refused.

## [0.12.0] — 2026-11-19

- **Added: `batch`** — up to 10 tool calls in one request, each with the caller's own rights; one failing
  call is reported in its place.
- **Added: `run_code`** — an agent's JavaScript program that calls the tools through `kb(tool, args)` and
  returns only what it needs. Two walls: QuickJS compiled to WebAssembly (no `require`, `process`,
  network, files or timers; 64 MB, a 20 s deadline, 30 calls), inside a Node process with the permission
  model on (read access to `sandbox/` only, no network, no child processes, no writes), plus CPU and
  open-file limits. `run_code` and `batch` cannot be called from inside. Needs `npm ci` in `sandbox/`
  (`quickjs-emscripten` 0.32.0, pinned by the lock file). The program may be TypeScript: Node strips the
  types before QuickJS runs it, and the tool description declares `kb()` and `print()` with types.
- **Added: admin pages at `/admin`** for the users in `KB_ADMINS` or `<data>/admins.txt`: status with a
  rebuild button, an index page with charts (graph make-up, storage, documents and chunks per project,
  build times, answer time per tool, calls per day), usage, and sign-in clients with revoke. API login
  with its second factor, an HttpOnly SameSite=Strict session cookie, CSRF tokens; no scripts.

## [0.11.0] — 2026-11-19

The first outside users on a shared server (a developer team): browser sign-in, speed, paging and
several-way path search. **Breaking:** tool contract 2 — `docs_search` and `graph_query` are gone, use
`search` with `domain: docs` or `domain: code`.

- **Fixed: code search walked the domain anchors.** 2-7 of ~50 shown nodes were empty domain nodes, and a
  search could start from one; `search` with `domain: code` now runs on the graph without them, like
  path search and impact.

- **Added: cursors for long answers.** An answer longer than one page ends with a `cursor`; the next
  pages come from that same answer (`cursor` + `page`, no other arguments) for 10 minutes
  (`KB_CURSOR_TTL`, at most `KB_CURSOR_MAX` = 500 kept). Pages stay consistent even if the index is
  rebuilt meanwhile, and the query does not run again. A cursor works only for the tool, the caller and
  the project set that made it. `search` keeps a widened first answer (4x the hits and the code budget)
  behind its cursor; `search` with `page` and no cursor still pages by running again.

- **Added: `graph_routes` — several ways between two places, with the routes they cross.** Hops are
  priced by kind (calls and requests cheap, imports dearer, inheritance dearest), busy hubs and
  framework classes cost extra, a symbol merged across files costs a jump; Dijkstra finds the cheapest
  way, then again with the used edges made dearer for the next ways. Every HTTP hop prints its method,
  URI and controller. Pin a project in a name: `api:Customer`.
  With `rustworkx` in graphify's environment (`uv tool install graphifyy --with rustworkx`) the search
  runs on its Rust core, 2-3x faster with the same paths; networkx is the fallback.
- **Added: backend-to-backend HTTP calls.** A PHP backend listed with `calls`/`serves` (an API client of
  another service: `Http::get('v2/…')`, `->send($req, 'post', 'v1/…' . $id)`) is linked from its
  enclosing method to the controller of the other service. Test folders are skipped.
- **Added: paging on every tool but `version`: `page` and `page_length`** (characters, 1000-50000,
  default 6000). Lists are cut at blank lines or line ends and say how to get the next page; `search`
  pages docs by hits and code by graph nodes. The old cuts (8000 characters, 25 contracts, graphify's 20
  connections in `graph_explain`) are gone: `graph_explain` lists every connection.
- **Changed: optional arguments carry their `default` in the tool schemas.**

- **Faster: a caller's project set is cut from the graph in memory.** The graphify worker keeps the
  main graph parsed and makes each caller's view (`filter_graph`, and `strip_domains` for path and
  impact) from it, instead of a filtered file written by a subprocess and parsed again. The first call
  for a new project set on a 23k-node graph: 3-5 s -> 0.3-1.6 s, then milliseconds. The same access rules (the same
  function). Memory stays bounded: `KB_GRAPH_VIEWS` (8, two per project set) views and `KB_GRAPH_CACHE_FILES`
  (2) files; the worker measured 575 MB with four project sets. Each networkx graph gets its own
  `graph` attribute dict, so graphify's per-graph index never leaks from one view into another. Label suggestions follow the caller's projects.

- **Faster: long-lived graphify and qmd in the servers** (`bin/warm.py`, `bin/graph_worker.py`). Every
  call used to start graphify (parse a 34 MB graph, build networkx) or qmd (load the embedding model).
  On a 23k-node graph: graph_explain 4-7 s -> 0.01 s, code search 1-4 s -> 0.1 s, docs search 6-8 s ->
  0.2 s, same answers. A failing helper falls back to the old path; `KB_WARM=0` turns them off.
- **Changed: `KB_DOCS_MODE` defaults to `light`** (no LLM reranker). With the reranker a docs search
  took 1-2 minutes on a CPU; `full` is still there for a machine with a GPU.
- **Added: browser sign-in for MCP clients (OAuth 2.1, `bin/oauth.py`).** Protected-resource and
  authorization-server metadata, dynamic client registration, a login page that runs the API's own
  login with its second factor, PKCE S256, loopback redirects only; the access token is the API's dev
  token, so the access check is unchanged. On by default when the login settings are present
  (`KB_OAUTH=off` to disable).

- **Removed (breaking, tool contract 2): `docs_search` and `graph_query`.** They were aliases of
  `search` and confused new users and their skills. Use `search` with `domain: docs` or
  `domain: code`. `version` reports `api_contract: 2`.

- **Changed: `kb-login` keeps the token in a private file, not in a project's `.mcp.json`.** That
  file is often in git, and the server then worked in one project only. The token goes to
  `~/.claude/kb/token` (owner-only); `--add-to-claude` registers the server once in Claude Code's user
  scope with a `headersHelper` (`kb-login --headers`) that reads the file, so a new login changes no
  config. `--env-file` reads the settings without a shell (Windows). `--mcp-json` still exists and
  refuses a file that git tracks.
- **Fixed: `graph_affected` stopped at "ambiguous label" for a model named like its domain anchor**
  (`Order`). It now runs on the graph without anchors, like `graph_path`.
- **Fixed: a call site that lost its path prefix was linked to the wrong controller.**
  `${baseUrl.value}/send` matched the shortest route ending in `/send`. A suffix match now needs a
  base-only prefix (`api`, `v1`) or a single candidate.
- **Added: versioned API paths handed to list and export helpers count as calls**
  (`usePaginatedList(() => \`v2/…\`)`, `exportTable('v2/…')`). The `method:` of a call is no longer
  taken from the next call a few lines down.
- **Changed: `search` runs its docs and code halves in parallel, takes `budget` for the code half, and
  its truncation note names options that exist over MCP** (graphify's note pointed at CLI flags).
- **Added: server `instructions` say which tool answers which question and how far to trust an edge;
  a 401 answer carries a `hint` on how to get a token** (the server has no OAuth).

- **Fixed: a failed build left a half-built graph in place.** `graph.json` is rewritten step by step,
  so a build that died half-way (seen on a server: 104 failed builds in a row) served a graph with no
  `http_request` edges and no domains. The previous graph is now kept aside and put back when the build
  fails.
- **Fixed: one failing `route:list` broke the whole build.** The route table was deleted and the HTTP
  linker then crashed on the missing file. A failed run now keeps the previous table (or an empty one on
  the first build) and says so.

- **Fixed: `graph_path` reported symbols as connected when they only shared a domain.** Path search
  walked the `in_domain` edges, so any two members of a domain were two hops apart through the anchor.
  On the author's graph (5386 nodes) 21 of 105 found paths had no real route at all. Path search now
  runs on a copy of the caller's graph without the domain anchors (`access.path_graph`), cut after the
  access filter. `explain`, the code search and the dashboard still see the anchors.
- **Fixed: `graph_affected` stopped at the repo boundary.** graphify's default relation list does not
  include the relations this project adds, so a controller method showed no frontend callers and a
  table no models. The tool now also walks `http_request`, `eloquent`, `fk`, `sql`, `defines_table`
  and `documents`.
- **Fixed: `bin/install` took a graphify that does not start for an old one.** After a system Python
  upgrade the tool's environment can point at a missing interpreter; this is now reported as such.
- **Tests: `tests/test_graph_routes.py`** — access guards for the graph tools and a run against the
  real graphify (skipped when it is absent), which the stubbed tests could not catch.

- **Fixed: deleted code stayed in the graph.** With graphify's cache kept between builds, `graphify
  update` refused to overwrite a project graph that would shrink. The staged copy is the truth, so the
  build now passes `--force`.
- **Fixed: `KB_HOME` was half-honoured by the build.** Staged repos, route tables and `cluster-only`
  used the package directory instead of the data directory, so an installed or relocated KB clustered
  the wrong graph. `kb.hubs.txt` is read from the config directory when present.

- **Faster: linking docs into the graph took ~75% of a build.** Every doc was searched with one regex
  per symbol label (docs × symbols). Each doc is now split into its standalone tokens once and the
  labels are set lookups. Same edges, checked on a 20k-node graph with 370 docs: 141 s -> 1.1 s.

- **Added: one frontend may call several APIs.** `serves = ["api", "own-api"]` links each call site to
  whichever listed API has the route, and `problems` reports a call as unknown only when none has it.

- **Added: `project` on the graph tools** (`graph_path`, `graph_explain`, `graph_affected`, and the code
  half of `search`). It only narrows: a project outside the caller's `allowed` set is refused with the
  same message as an unknown one. Default = the session's project(s); an empty answer there widens to
  everything the caller may see. Every graph answer starts with `[projects: …]`.

- **Added: a shared MCP server over HTTP, off by default (`bin/kb-http`).** One index on a server for a
  team; each caller sees only their projects. Bearer tokens are checked against an identity endpoint
  you run (`KB_AUTH_URL`), cached per token hash. It refuses to start unless `KB_SERVER=on` and
  `KB_AUTH_URL` are set. Usage counters (`kb-http usage`, MCP tool `usage`), job limits per tool kind,
  `KB_DOCS_MODE=light|bm25` for a small server. Around it: `bin/kb-refresh` (rebuild on a new HEAD,
  for cron), `bin/kb-login` (get a token from your API, write `.mcp.json`; no default addresses),
  templates in `examples/server/`.
- **Added: per-caller project access in the core.** `kb_core.call_tool(name, args, allowed)`: graph
  tools run on a filtered graph copy (`bin/access.py`), doc hits and `docs_get` are checked by their
  resolved path, contract docs stay open to all. `allowed=None` (local use) changes nothing.
- **Added: `contracts_search`, `connections`, `problems` (`bin/contracts.py`).** Routes joined with
  their frontend call sites and contract docs; the service map from `<docs>/contracts/*.md`; the gaps
  between docs and code. Built by `kb update` after the graph.
- **Changed: argument values that start with `-` are refused** for every tool whose argument reaches a
  subprocess, so a value cannot read as a CLI option. MCP answers carry `isError` for a refused call.
- **Changed: docs are staged with `rsync --delete` in place** — search keeps working during a rebuild —
  and the staged docs of a project removed from the config are dropped.
- **Fixed: `$api<Type>('...')` calls were missed** — a TypeScript type argument between the name and
  the call. `php artisan route:list` runs with `LOG_CHANNEL=null`, so the indexed app gets no log files
  from the build; `.kt` files are counted in the staged sources.

- **Changed: one qmd collection per project.** Docs of project `<name>` are indexed as `kb-<name>`
  (the single aggregated `kb` collection is removed on the next `kb kb`). `search` takes a new
  `project` argument: a name, several comma-separated, or `all`. Without it the search is scoped to
  the project(s) owning the session's directory (`KB_SESSION_DIR` or the MCP server's cwd); if that
  scope finds nothing, it widens to all projects by itself. Every docs answer starts with
  `[projects: …]` so the scope is visible. `scope` still takes a raw collection and wins.
- **Fixed: Cyrillic and every other non-ASCII text was cut out of the doc index.** The staged copy
  was forced to ASCII — a workaround for a qmd 0.3.2 chunker crash. qmd ≥ 2.5.3 is required now and
  has no such crash, so the workaround only destroyed text: Russian docs were unsearchable.
- **Fixed: `kb update` did not re-stage docs.** It re-indexed the old staged copy, so new or edited
  docs never reached search until a full `kb build`. `update` now runs the docs stage too.
- **Changed: graphify's cache survives a rebuild.** `repos/<name>/graphify-out/` (with its extraction
  cache) is no longer deleted before each build; only the staged sources are re-copied. Measured: it
  does not make `kb update` noticeably faster (~2.5 min) — the time goes to clustering and enrichment.

- **Added: ask the index from the dashboard.** Two inputs run `graphify query` and the qmd docs search
  through `/search`. They work when the page is opened from `make serve` (<http://127.0.0.1:8899/>),
  which now serves the dashboard on the same origin — no CORS, so no other website can read the index.
  Opened from `file://` the page works as before and says how to enable them.
- **Added: show or hide domains.** Each domain in the sidebar has a checkbox, plus Show all / Hide all.
  Hiding filters what is drawn; expanding and edge rerouting are unaffected.
- **Security: tokenless kb-api answers loopback names only.** A request whose `Host` is not
  127.0.0.1 / localhost / [::1] gets 403, which closes DNS rebinding. With `--token` the token decides.
  This also changes the framing of 2026-07-26: the web page is still usable with nothing running, but
  with the server up it becomes a client of `/search`.

- **Fixed: the dashboard was empty.** Since 0.5.0 `web/index.html` loaded the generated data before
  `app.js`, so `kbManifest(…)` threw a `ReferenceError` and the page showed "no generated data" even
  after a good build. `app.js` now loads first and starts on `load`; a test pins the order.
- **Fixed: builds with a Laravel project crashed.** Since 0.3.1 `link_http.py` read the
  `route:list` table through the graph loader, which rejects anything that is not a graph. It reads
  plain JSON again; a test covers it.
- **Added: a demo.** `examples/demo/` holds a fictional shop (Laravel-style API + Vue) and its built
  dashboard data, so the dashboard can be seen right after cloning: `make demo`. `make demo-build`
  rebuilds it in a throwaway copy of the checkout, because `bin/kb` writes `repos/` and clusters
  relative to the checkout root and would overwrite your own graph.

- **Tables** are a *retrieval* problem, not a format one, and are still open: markdown tables chunk
  badly (a row separated from its header is close to meaningless), which is a chunking fix — repeat the
  header per row-group, or project rows into records. Measured, unfixed. Not the parsers' job.

- **Three surfaces, split by consumer** (framing fixed 2026-07-26 — the reason each exists,
  which decides what each may require):

  | Surface | Consumer | Job | Requires |
  |---|---|---|---|
  | **MCP** (stdio) | agents | search + traverse inside a session | the core; no port, no auth |
  | **HTTP API** | scripts, CI, cron | the same search, callable from bash/python | the core + a port + a token |
  | **web** | a human | *look at status*: the graph, index health, counts | generated data only — **no running process** |

  The consequence that corrects an earlier plan: **the web page is not a third client of the search
  API.** Its job is status, so it must open from `file://` with nothing running. Making it depend on
  the API would break the one property that makes it useful — that it works when nothing works. If
  the API happens to be up, the page may light up extra panels (progressive enhancement), never as a
  requirement.

- ~~**remote canon**: the index lives on a server, local agents reach it over MCP/SSH.~~
  **Deferred, and removed from the roadmap as a feature** (2026-07-27). Since 0.4.0 and 0.7.0 there is
  nothing left to build: install the tool on the box (`uv tool install`), point `KB_HOME` at a data
  directory, and a client reaches it either as `ssh box /abs/path/to/kb-mcp` or through an SSH tunnel to
  a loopback-bound `kb-api`. What remains is a *recipe* plus one prerequisite that lives in the corpus
  repo, not here: the ingest pipeline still assumes a local `qmd update && qmd embed`, and that step
  would lie the moment the index moved. Findings worth keeping regardless: **SQLite over a network
  mount is unsafe** (unreliable locks, page-at-a-time latency) while **plain files over sshfs are
  fine** (the dashboard is just files); embedding is **incremental by content hash**, so the cost to
  fear is the one-off initial embed, not the reindex interval; and a non-interactive SSH shell does
  **not** have `~/.local/bin` on `PATH`, so an MCP command must be an absolute path.
- **1.0.0** — when the MCP tool contract stops changing *and* a second independent consumer exists.

## [0.10.0] — 2026-07-27

### Language plugins, finished (steps 2–3, gated on a measurement)

The migration that stopped at v0.9.0 because the three enrichers had **no tests**. Done in the order
that made it safe, one commit each:

1. **Tests first.** `tests/test_enrichers.py` pins `enrich.py`, `link_data.py` and `link_rationale.py`
   at two levels: the pure functions that were about to move, and the whole scripts run as
   subprocesses against a fixture repo tree (an Eloquent relation, a `$table` declaration, a foreign
   key in a migration, a query-builder reference, a rationale comment). Every assertion checks the
   edge's **confidence** too — the one field that must never drift, because a regex-derived edge
   posing as an AST fact is a lie the rest of the graph rests on.
2. **The move.** `bin/lang/php_laravel.py` (class/layer vocabulary, `$table`, Eloquent relations,
   schema + FK patterns, query-builder refs, migration-name parsing, model scan) and
   `bin/lang/js_ts.py` (API client shapes, template/script suffixes, build-output dirs). The
   enrichers now compile **no patterns at all**, and a test asserts `re.compile` cannot come back.
3. **The leftovers.** With the patterns centralised, three private suffix lists became visible, each
   missing a file type the project has: `dedupe.py` (`.tsx`/`.py` labels treated as class-like, so
   files were merged **by name** — two `page.tsx` in one Next.js repo would collapse into one node),
   `link_rationale.py` (`.tsx` never scanned for markers — 132 files), `link_data.py` (same omission
   in the label index).

**Proven neutral, not assumed.** Same input graph, same three enrichers, before and after: 4731 nodes,
18881 edges, `edge_hash 07f5d50aa1f29ea0`, identical counts by relation and by type. The step-3 fixes
are **latent on the current corpus** and the changelog says so rather than claiming a fix: there are
zero rationale markers in `.tsx` today, and the duplicate `.tsx`/`.py` basenames in the staged repos
do not collide inside a single repo yet. What changed is that the next React repo will not silently
corrupt the graph.

Two boundaries drawn against the tidier-looking option: **no `sql.py`** (nothing parses `.sql`;
`DB::table` and `Schema::create` match PHP source, so a SQL "language plugin" would be a fake
boundary) and **route matching stays in `link_http.py`** (a Laravel route table meeting a JS call site
is a join between two languages and belongs to neither plugin).

The registry now has two tiers: `lang.plugins()` for modules that enrich a graph themselves,
`lang.patterns()` for modules that only carry language knowledge.

### Removed

A sweep for what the refactor made dead: `import json` in 7 files (left over from before `graph.py`
owned all JSON I/O), `import re` in two, `import pathlib` in one, a duplicate `BARE_CLASS` in
`declutter.py`, an unapplied `MAX_LABEL` in `lang/markdown.py`, and `paths.example_file()` (no caller
— `bin/install` resolves the `.example` twins in bash). One replacement rather than a deletion:
`link_http.py` re-split a node id by hand to get the repo tag, which is what `graph.repo_of` exists
for — that inline split was the bypass `graph.py` was written to end.

Tests: **176 → 200**.

## [0.9.0] — 2026-07-27

**Language knowledge becomes plugins, and documents enter the graph.** The four enrichers each carried
**their own copy** of the file-type list — `(".js", ".ts", ".tsx", ".vue")` appeared verbatim in four
files — while framework knowledge (Eloquent, Next/Nuxt HTTP clients) sat in "concern" files rather than
language ones. Adding a language meant editing four places, and forgetting one produced a **silently
partial graph**: the worst failure mode here, because nothing looks broken and edges are simply absent.

### Added
- **`bin/lang/` — the language layer**, with one shared source of truth for file-type facts and a
  plugin registry. The sets are **named by role and not merged**: `FRONTEND` (files that call a
  backend) stays narrower than `ALL_CODE`, because `link_http` deliberately scans only the former and
  a merged list would quietly change what it looks at. Comment openers per language live here too, so
  a new language no longer requires touching rationale extraction.
- **`bin/lang/markdown.py` — the first plugin for a format that is not code**, and the proof the
  contract holds beyond PHP/JS. Documents used to exist only in the search index: findable, but the
  graph could not answer *which document describes this service*. Now:
  - a `doc` node per markdown file under a project's docs root (rendered as an ellipse, legend updated);
  - `links_to` **doc → doc** from `[[wikilink]]` and relative markdown links — `EXTRACTED`, the link is
    literally in the file;
  - `documents` **doc → symbol** from a bare mention — `INFERRED` with a score, never `EXTRACTED`.
  The mention rule is deliberately stingy, because this is where noise would come from: only
  distinctive labels (≥5 chars, CamelCase / `method()` / namespaced), whole-word case-sensitive,
  **ambiguous labels skipped** (same rule as `dedupe.py`: when in doubt, do not invent a fact), and
  capped at 12 per document — a doc mentioning forty symbols is an index, not a description.
- `bin/link_docs.py` as the pipeline step (a module inside a package cannot be executed directly, and
  every other step is a `bin/*.py` script, so the plugin stays importable and testable).
- New relations in the graph contract: `links_to`, `documents`.
- Tests 159 → **176**: the registry (incl. a test that the removed duplication cannot come back), the
  distinctiveness rules, ambiguity skipping, the per-doc cap, partial-word rejection, vendor
  exclusion, and **idempotence** — the pipeline reruns, so nodes must not double.

### Fixed
- Wikilink resolution was broken on the first write: the index was keyed by a composite
  `"repo::path.md"` string and `Path("api::b.md").stem` is `api::b`, so `[[b]]` matched nothing. Two
  separate indexes now — by path for markdown links, by stem for wikilinks. Caught by a test that
  expected two edges and got one.

### Verified on the real graph
`+8 doc nodes, +24 edges` across three doc roots, with `links_to` marked `EXTRACTED` and `documents`
`INFERRED`.

## [0.8.0] — 2026-07-27

**Non-markdown documents can be indexed, one plugin per format.** Reversing the non-goal written a few
hours earlier the same day: tables, scans and PDFs, one file or plugin per parser so they do not mix. The
scope is deliberately narrower than "multimodality": **text extraction** through external CLIs, not layout reconstruction.

The trigger was concrete: two ConnectPay PDFs sit in a corpus and were **invisible to search**, because
the doc index only matches `**/*.md`. `pdftotext -layout` pulls 17k and 31k characters out of them.

### Added
- **`bin/parsers/` — one plugin per format**, each declaring exactly four things (`EXTENSIONS`,
  `REQUIRES`, `CONFIDENCE`, `extract`) so parsers cannot grow into one pile:
  - `pdf_text` — PDFs with a text layer (`pdftotext -layout`; `-layout` matters, pricing decks put
    figures in columns and without it a number loses its row);
  - `pdf_ocr` — scans and images (`pdftoppm` + `tesseract`, languages from `KB_OCR_LANGS`);
  - `office` — `.docx .odt .rtf .epub` → markdown **including tables**, via pandoc.
- **`kb-extract`** (`bin/extract`): `--list` shows what this machine can extract *and what to install
  for the rest*, `--into <dir>` writes `<name>.md`, otherwise stdout.
- **Extraction wired into the doc staging** of `kb build`: non-markdown files under a project's `docs`
  root are extracted into the same staged tree, so the index sees them. `KB_EXTRACT=0` opts out.
- `kb-install` now lists the formats and the missing tools for the rest.
- Tests 143 → **159**, including an end-to-end extraction of a hand-written PDF (the figure that
  matters must survive), the priority order, and the reported-not-crashed rule.

### Rules the registry enforces
- **A missing tool means the format is unsupported, not a crash** — reported once, build continues.
  A silent hole in the index is worse than a loud gap.
- **Text layer before OCR, always.** A PDF that yields almost nothing is *refused with an explanation*
  rather than indexed as an empty document.
- **Every extracted file carries provenance**: source, tool **and its version**, timestamp, and
  `confidence: EXTRACTED | OCR`. OCR output is noisy by nature and must never pass for authored text —
  a hit from an `OCR` document is a lead, not a quote.
- **The corpus is never modified**: extraction writes into the staged copy only.
- **Zero Python dependencies survive** — every parser is a wrapper over an external CLI, like
  `graphify` and `qmd`.

### Fixed
- Tool versions in the provenance header are **validated**. Poppler's `pdftotext` treats `--version` as
  a filename and prints an I/O error, which duly ended up inside a header on the first run; a candidate
  now has to look like a version and not like a complaint.

## [0.7.1] — 2026-07-27

### Changed
- **Scope boundaries are now explicit** (README §Non-goals): multimodality (PDF/scan/image/audio) is
  out, SaaS connectors and permission mirroring are out, a server-side canonical index is a deployment
  recipe rather than a feature, and there is no write path. Nothing was removed from the code — this
  states decisions that were already implicit, so that the comparison table reads as a boundary and not
  as a to-do list.
- The remote-canon roadmap item is struck through with the reasoning and with the findings that stay
  valid either way (SQLite over network mounts, incremental embedding, the SSH `PATH` trap).

## [0.7.0] — 2026-07-26

**Installable as a tool.** `uv tool install knowledge-index` / `pipx install knowledge-index` puts
`kb`, `kb-mcp`, `kb-api` and `kb-install` on `PATH`. Answering the question that prompted this
(«не лучше использовать composer?»): Composer is PHP, and this is Python + bash whose two real
dependencies come from *different* ecosystems — `graphify` via uv/pip, `qmd` via npm. No single
package manager can deliver that stack, which is why `kb-install` (a preflight, not a resolver)
stays.

### Added
- **`pyproject.toml`** (hatchling), version read from the `VERSION` file so there is still one source
  of truth. **No runtime Python dependencies** — standard library only, on purpose.
- **`knowledge_index/` — a thin launcher**, not a rewrite: each entry point `os.execv`s the shipped
  script, so signals, exit codes and the stdio pipe stay exactly as they are (`kb-mcp`'s whole
  protocol is that pipe). `bin/` remains the implementation and a plain checkout keeps working.
- **`bin/paths.py` — the split between code and data**, which packaging forces: `PACKAGE_ROOT`
  (read-only: `bin/`, `web/`, `VERSION`, examples), `DATA_HOME` (`graphify-out/`, `repos/`, `.docs/`),
  `CONFIG_HOME` (`kb.projects.toml`, `aliases.toml`). Installed it follows XDG; `KB_HOME` overrides
  both; **a checkout keeps everything in place, so an existing clone needs no migration**. `bash` and
  Python read the same resolution (`paths.py --sh`), so they cannot disagree.
- **`kb vendor` and `kb open` as subcommands** — they work in both modes, unlike the previous
  Makefile-only versions. The shell is **staged next to the data** when installed, because the page
  loads its data through relative `<script src>` and a `file://` page cannot fetch a sibling.
  A vendored renderer survives an upgrade: staging never touches `vendor/`.
- Tests 132 → **143**: checkout-vs-wheel detection, XDG and `KB_HOME` resolution, examples always
  read from the shipped copy, staging behaviour, and that the shell exports bash evals are complete
  and quoted (an empty one would make a build write to `/`).

### Fixed
- **An installed copy identified itself as a checkout and pointed its data directory at
  site-packages.** The first marker was `VERSION` + `bin/kb` — both of which the wheel ships. The
  marker is now `pyproject.toml`, which a wheel never installs. Caught by actually installing the
  tool and reading `kb --version`, not by reasoning about it.
- `kb-install` now prints the **console-script** path for `.mcp.json` when installed
  (`~/.local/bin/kb-mcp`) instead of a site-packages path that the next reinstall would break.

## [0.6.1] — 2026-07-26

### Added
- **README §"Where this sits (and where it does not)"** — an honest comparison against the code-side
  tools (Sourcegraph, Zoekt/OpenGrok, Meta's Glean, CodeQL) and the retrieval-side ones (Onyx, R2R,
  RAGFlow, txtai, the managed cloud primitives, Glean the company), with a **"what the others do
  better"** section: compiler-grade code semantics, connectors and permission mirroring, document
  understanding, scale and support. Facts stamped July 2026, because licences and pricing move.

### Fixed
- Requirements said python `>= 3.10`; the floor is **3.11** — `tomllib` reads the config and the alias
  table. `bin/install` already checked 3.11, so the README was the wrong half.

## [0.6.0] — 2026-07-26

**The lexical layer stops excluding the answer — without patching qmd.** qmd joins a phrase's terms
with `AND`, so a natural-language question turns every word into a hard filter: the page that holds
the answer is dropped when it lacks one of them, usually a function word. Measured on the 27-question
golden set, asking as a phrase gave **recall 0.14**.

The fix uses qmd's own documented multi-line form instead of forking or patching it: hand it a
**query document** — `intent:` plus one `lex:` line per content word plus a `vec:` line — which qmd
**fuses (RRF)** rather than intersects.

| Same corpus, same unpatched qmd | recall | MRR |
|---|---|---|
| one phrase (`AND` semantics) | 0.142 | 0.167 |
| **query document, one `lex:` per term** | **0.670** | **0.586** |

For comparison, patching qmd's `parseLexQuery` to `OR` reached recall 0.735 / MRR 0.526 — so this
keeps ~90% of the recall gain with *better* ranking and **nothing forked**: no maintenance of someone
else's fast-moving tool, and nothing that a `qmd` upgrade silently reverts.

### Added
- **`bin/query_build.py`** — the query document builder: content-word extraction, stop words for
  Russian and English, compound tokens kept whole (`doc-search`, `shop-api`, `graph.json`,
  `/srv/oldname` are the corpus's most discriminative words and splitting them destroys them), a cap
  of 12 terms, and a hand-written query document passed through untouched.
- **`bin/install` + `make install` / `make check`** — first-run setup: verifies python ≥ 3.11
  (`tomllib`), `graphify ≥ 0.9.25`, `qmd`, `rsync`; creates `kb.projects.toml` and `aliases.toml` from
  their examples; optionally vendors the renderer; prints the ready `.mcp.json` snippet with absolute
  paths and the three surface entry points. **Never overwrites an existing file**, never installs
  another project's tool behind your back (it prints the command), idempotent, and `--check` writes
  nothing at all.
- Tests 119 → **132**: stop words in both languages, compound tokens, ordering and deduplication, the
  term cap, the stop-words-only fallback, and that explicit `mode=lex|vec` is left alone.

### Changed
- `search` with `mode` `auto`/`hybrid` now sends a query document; `mode=lex` and `mode=vec` remain
  verbatim passthroughs, because an explicit mode is the caller's decision.
- **Side effect, deliberate: qmd's own LLM query expansion no longer runs for these searches.** It was
  actively harmful on unknown proper nouns — for one name it invented a domain ("… in philosophy") and
  dragged the vector search off the corpus, giving that question a recall of exactly zero.

### Superseded
- The planned "routing between the lexical and vector legs by question shape" is dropped: the document
  carries both legs and lets RRF weigh them, which needs no classifier and no heuristics about what a
  question "looks like".

## [0.5.0] — 2026-07-26

**The web surface is a source file now.** The whole interface used to be a `TEMPLATE` string inside
`bin/render_viz.py`, rendered into git-ignored `graphify-out/kb-graph.html` — an interface that could
not be diffed, linted or tested, and that nobody could fix without running the pipeline.

### Added
- **`web/` — the versioned shell**: `index.html`, `app.js`, `style.css`. No build step, no framework,
  no placeholders. Opens from `file://`; entry point is `make open`.
- **A Status panel** next to the graph, fed by build-time snapshots: index health (nodes, edges,
  domains, projects, when the graph was built), the docs collection (files, freshness), **the alias
  table** (renames are knowledge, not just configuration), search-quality numbers if a benchmark
  result is present, and the versions of the repo plus both CLIs. Every block is **stamped** — a stale
  number that admits its age is useful, one that pretends to be live is not.
- **`make vendor`** downloads the renderer into `web/vendor/` (git-ignored) so the page works
  offline. The page prefers the local copy and falls back to a CDN **with a visible banner**: a tool
  whose promise is "the corpus never leaves the machine" must not quietly fetch code from a third
  party. This was an inconsistency in the previous shell, which loaded vis-network from unpkg
  unconditionally.
- Tests 104 → **119**: the data contract the shell depends on (manifest keys, super-node `domkey`,
  per-domain member/intra split, cross-domain rerouting, search index shape, stamped status) and the
  shell's own rules — **no `.innerHTML`**, the local renderer first, no leftover placeholders, and the
  UI strings staying English.

### Changed
- **`bin/render_viz.py` emits data only** and takes an output *directory*: `kb-manifest.js`
  (`kbManifest({domains, superNodes, fileMap, dataPath, nodeCount, generatedAt})`), `kb-status.js`,
  and the per-domain `kb-graph-data/*.js` that already existed. The four `__PLACEHOLDER__`
  substitutions are gone.
- **Search results are built with `textContent`.** The old shell assigned node labels into
  `innerHTML`; a repository containing a symbol named `<img onerror=…>` would have executed it. The
  generator additionally escapes `</script` in every emitted file, so a label cannot end the script
  tag early.
- The stale `graphify-out/kb-graph.html` is removed by the build; graphify's own `graph.html` stays as
  the raw upstream view.
- `README.md` and `CLAUDE.md` point at the new entry point; the design rules gained three entries (the
  interface is a source file, snapshots are stamped, the renderer is local).

### Unchanged on purpose
- The lazy data split (one `.js` per domain, `_cross.js`, `_index.js`, loaded on demand) predates this
  release and stays: `.js` calls rather than JSON + fetch is what makes `file://` work.

## [0.4.0] — 2026-07-26

**One core, two machine transports.** The MCP server and a new HTTP API are the same contract:
both dispatch through `kb_core.call_tool()` and publish `kb_core.TOOLS`, so drift between them would
require deleting code rather than forgetting to copy it. The web surface is deliberately **not** part
of this contract — see 0.5.0 in Unreleased.

### Added
- **`bin/kb_core.py` — every operation, once, transport-free.** Schemas, shallow validation, process
  plumbing, label suggestions and dispatch moved out of the MCP server.
- **A generic `search`** replacing two narrow tools:
  `{q, domain: docs|code|both, scope, mode: auto|lex|vec|hybrid, limit, min_score, expand_aliases,
  explain}`. `domain` routes to qmd, to graphify, or to both with labelled sections; `mode` maps onto
  qmd's three entry points; `scope` picks a collection other than the default.
- **`bin/kb-api` + `bin/kb_api.py` — the HTTP adapter for scripts.** `GET /health`, `GET /version`,
  `GET /tools`, `POST /call {name, arguments}` (the MCP shape verbatim), plus ergonomic
  `POST /search`, `POST /graph/{path,explain,affected}`, `GET /doc?path=`. Routing is a **pure
  function** (`dispatch`), so the surface is tested without opening a socket. `make serve` runs it.
- **Security policy, enforced at startup:** default bind `127.0.0.1`; a token
  (`--token` / `KB_API_TOKEN`) is **required** for any non-loopback bind and the server **refuses to
  start** without one — verified live and pinned by tests. Requests off loopback are rejected even if
  that check were bypassed. Remote use means loopback + an SSH tunnel, not a wider bind.
- **`version` operation / `GET /version`** returning `{repo, api_contract, collection, aliases}`:
  the repo release and the surface's contract number are separate axes and are never merged.
- **Validation without a dependency:** required keys, primitive types (a `bool` is not an `integer`
  on the wire), enum membership — read from the same schema dicts the surfaces publish. An unknown
  argument is an error, because a silently ignored `mod=lex` looks like the mode did nothing.
- Tests 62 → **104**: schema/validation, `search` routing by domain, deprecated shims delegating
  rather than duplicating, alias expansion on/off per call, the timeout fallback firing only in
  `auto` mode, and the whole bind/token policy.

### Changed
- `bin/kb-mcp` is now transport only (~60 lines): JSON-RPC framing, `initialize` (now also reporting
  `apiContract`), `tools/list`, `tools/call`. A bad call comes back as tool text an agent can read and
  retry, instead of a protocol error it cannot see.
- **`docs_search` and `graph_query` are deprecated but working** — they translate to `search`, so
  there is one implementation. Callers written against 0.3.x keep working unchanged.
- README gained "Three surfaces, three consumers" with the API reference and the token rule.

## [0.3.1] — 2026-07-26

Refactor and tests, no behaviour change. Cleanup **before** the 0.4.0 core extraction, because the
weaknesses below would have been copied into the new layer.

### Added
- **`bin/graph.py` — the artefact contract in one module:** atomic load/save, the node-id format
  (`repo::path::symbol`) with parse/build, and `Relation` / `Confidence` vocabularies as constants.
  Previously eight scripts re-derived all of this by hand, so a graphify format change broke eight
  files silently and a relation typo produced a silently wrong edge instead of an error.
- **Atomic writes.** `graph.save()` writes a temp file in the same directory, `fsync`s and
  `os.replace()`s it; a failed serialization leaves the previous complete graph and no debris. The
  pipeline rewrites one shared artefact in place and has no recovery step, so a truncated
  `graph.json` was a real failure mode, not a theoretical one. `load`/`save` also refuse a value that
  is not a graph.
- **Tests where the risk is** — 26 → **62**. New: `dedupe` (merge into the single definition, collapse
  when there is none, **leave ambiguous labels untouched**, drop self-loops and duplicate edges, keep
  repos isolated), `declutter` (curated hubs only; a real service with the same degree survives;
  exact label match, so `Model` never eats `ModelFactory`), `graph` (atomicity, shape guards, id
  round-trip incl. namespaced symbols), `alias_expand` (directional, whole-token, path segments,
  partial table degrades instead of breaking). Previously only the pure parser was covered.
- **`tests/_kbtest.py`** — one bootstrap for importing `bin/` scripts, replacing per-file importlib
  boilerplate.
- **README §"Design rules that hold this together"** — the properties the code already has, written
  down so a future change does not trade them away silently.

### Changed
- The eight enrichers now use `graph.load` / `graph.save` / `graph.read_json` / `graph.write_json`
  instead of `json.dump(g, open(path, "w"))`; local variables no longer shadow the module.
- **Silent failure removed from the build:** a failing `php artisan route:list` now warns loudly and
  removes the stale route file, instead of `|| true` quietly dropping the cross-repo half of the graph.
- The clustering ↔ labeling double pass is documented as what it is — a **fixpoint through files**
  (`cluster-only` can renumber community ids, the labels file is keyed by them) — rather than looking
  like a redundant call.
- `bin/kb-mcp` imports its sibling module directly; the `sys.path` insert was unnecessary (a directly
  executed script already has its own directory on `sys.path[0]`).

## [0.3.0] — 2026-07-25

### Added
- **Alias library — directional query expansion** (`bin/alias_expand.py`, wired into the MCP
  `docs_search`). When a query contains an old name, the canonical term is appended before the query
  reaches the index; the original wording is preserved, and the expansion is echoed in the result so
  it is never silent.
  - **Deployment data, not code:** the table lives in a gitignored `aliases.toml`
    (`aliases.toml.example` is committed), exactly like `kb.projects.toml` — it names private
    projects, products and people. A missing file means the feature is simply off.
  - **Directional on purpose (old → canonical).** A symmetric expansion that dumps every spelling
    into the query pulls the *meta* layer to rank 1 — changelogs, planning notes and logs are the
    documents that contain all spellings at once. Measured and rejected.
  - **Matching happens on raw query text, before stemming.** FTS5's `porter unicode61` can collapse a
    brand into an ordinary word (a product named `Bookinger` stems to `booking`), which turns an alias query into a stopword
    query; matching the raw string keeps the alias an alias. Whole-token match, tolerant of path
    separators, so an old path segment (`/srv/oldname`) triggers too.
  - **Measured on a 27-question golden set** (lexical leg): alias-type recall **0.50 → 0.70**, overall
    recall **0.735 → 0.772**, MRR **0.526 → 0.536** — i.e. no rank regression, which was the risk.
    Honest limit: the two questions it rescues land at rank 6–10 (presence restored, rank not), and
    three of five alias questions already worked without it.

### Changed
- Roadmap reordered: the alias library became `0.3.0`; the write path moves to `0.4.0`.

## [0.2.0] — 2026-07-25

First tagged release. State of the tool as it is actually used in two private deployments (a
personal markdown wiki and a codebase indexing itself), not a rewrite.

### Added
- **MCP server** `bin/kb-mcp` (stdio, zero Python dependencies) exposing six tools:
  `graph_query`, `graph_path`, `graph_explain`, `graph_affected`, `docs_search`, `docs_get`.
- **Cross-repo graph edges**: frontend call sites matched to backend controllers
  (`calls` → `serves`), incl. Next/React and Nuxt/ofetch `$api()` matchers, tolerant of a Laravel
  `api/` prefix.
- **`confidence` on edges** — `EXTRACTED | INFERRED | AMBIGUOUS | DERIVED`, so regex-derived edges
  no longer masquerade as AST facts; rendered dotted in the visualisation.
- **rationale nodes** — `NOTE`/`WHY`/`HACK`/`SECURITY`/`RATIONALE` comments become `rationale`
  nodes with `explains` edges (`bin/link_rationale.py`, capped at 8 per file).
- **Doc half**: aggregated docs staged into one qmd collection (`kb` by default, `KB_COLLECTION`
  to override) with a selectable qmd backend (`bin/kb qmd-backend`).
- **Namespace labelling** and clustered graph rendering (`bin/label_namespaces.py`,
  `bin/render_viz.py`).
- **`bin/kb --version`** — prints the repo version plus the resolved `graphify` and `qmd` versions.
- Unit tests for the HTTP matcher, including `{id?}` query-splitting in `norm_path`.

### Changed
- Repository renamed `knowledge-base` → `knowledge-index` (2026-07-05). Old name still appears in
  historical notes; there is no compatibility shim.
- MCP `serverInfo.version` now reports the real version from `VERSION` (it previously reported a
  hardcoded `1.0`, which overstated stability).

### Requirements
- **`graphify >= 0.9.25`** (`Graphify-Labs/graphify`) — the code-graph half.
- **`qmd`** (verified with 2.5.3) — the doc-search half; embeddings run on-device.
- `python3`, `bash`. All generated artefacts (`graphify-out/`, `repos/`, `.docs/`,
  `kb.projects.toml`) are gitignored — a checkout builds them, it does not carry them.

### Known limits
- `qmd` filters by **collection only**; an arbitrary doc-id pre-filter is not supported, so
  fine-grained scoping needs one collection per scope (or an upstream patch).
- The graph covers the languages `graphify` parses; Elixir projects are out of scope.

## [0.1.0] — untagged (pre-2026-07-05)

Retroactive label for the pre-MCP era: a single-repo graphify wrapper under the old name
`knowledge-base`. No tag exists for it; recorded here so the numbering means something.
