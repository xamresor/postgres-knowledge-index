# Tuning search and the build: settings, profiles, recipes

> **Domain:** settings · **Component:** `bin/tuning.py`, `bin/profiles.toml`, `bin/tune_eval.py` · **See also:** [configuration](configuration.md), [tools](tools.md)

Out of the box KI is set for the average case: mixed documents, questions about one fact. This page says
which setting changes what, what it costs, and what to pick for your kind of documents and questions.
A setting with scope `project` can differ per project, and be set back again.

Numbers on this page come from one measurement unless a line says otherwise. They were measured on 510
English contracts (CUAD) and 45 Latvian legal texts (20 of them scanned), one to three runs: trust the
direction, not the decimals. Where nothing was measured, the page says "not measured". Where a default is
a judgement, it says "a judgement, not measured".

## How a value is found

A setting has one value per project. KI looks in four places and takes the first value it finds:

1. **The project's own value:** `[project.settings]` under the project's block in `ki.projects.toml`.
2. **The project's profile:** `profile = "<name>"` in the same block. A profile is a named set of values.
3. **The server setting:** the env variable (`KI_CHUNKING`, `KI_OCR_LANGS`, ...), else `settings.json`.
   Five settings are also on the Settings page of `/admin` (`docs_whole_chars`, `docs_read_lines`,
   `docs_part_chars`, `docs_hit_section`, `tools_by_content`): their server value is the one that page
   reads and writes (`bin/settings.py`: the env variable, else its file or its Postgres table).
4. **The built-in default** of the setting.

A server with no profile and no `[project.settings]` behaves as before: the env variables work as they did.

A search over several projects takes their value when they all agree, and the server value when they do
not. A secret (`cards_key`) is never printed: `ki settings show` says only `(set)` or `(not set)`.

```toml
[[project]]
name    = "archive"
docs    = "/srv/archive/scans"
profile = "scans"            # a named set of values (table below)

[project.settings]           # this project's own values: they win over the profile
ocr_langs = "lav"            # the language of the scans first

[[project]]
name = "shop-api"
code = ["/srv/shop/api/app"]
docs = "/srv/shop/api/docs"
profile = "code"
```

`[project.settings]` belongs to the `[[project]]` block above it. Only settings with scope `project` may
appear there or in a profile. A server setting (scope `server`) is set with its env variable.

Commands:

- `ki settings show <project>`: every setting, its value and where the value came from (`project`,
  `profile scans`, `env KI_OCR_LANGS`, `settings.json`, `default`).
- `ki settings check`: checks `ki.projects.toml` and the profiles. A profile that does not exist, an
  unknown setting or a value that is not allowed is an error with its name. The build stops on it too.
- `ki settings profiles`: the profiles and their values.
- `ki settings measure`: try settings on your own questions ([below](#measure-on-your-own-documents)).

**Profiles** ship in `bin/profiles.toml`. Your own go into `<config>/profiles.toml` in the same form:

```toml
[profile.archive-lv]
description = "Scanned Latvian court decisions"
ocr_langs = "lav"
ocr_max_pages = "1000"
```

An own profile with the name of a shipped one replaces it whole.

**A change that needs a rebuild.** Some settings act when the index is built (how a document is cut, OCR).
The build stores the values it used for each project. The next `ki update` names each one that changed,
for example `[archive] ocr_langs changed since the last build: eng -> lav`, and builds again what it
touches: every document is extracted again on each build anyway, and in Postgres mode a project whose
`chunking` changed is embedded again. Until that build, a `search` over the project starts with
`[rebuild needed: ...]`, so an agent knows the answer comes from the old index. The answer says so only
for a change in `ki.projects.toml` or a profile: a server's env file and the build's env file may differ,
so a change of an env variable is reported by the build alone.

## The settings

Generated from the registry in `bin/tuning.py` by `ki settings doc --write docs/tuning.md`. A test fails
when this table and the registry differ.

<!-- settings-table:start (generated: ki settings doc --write docs/tuning.md) -->
| Setting | Env variable | Default | Allowed | Scope | A change | What it changes | What it costs | Measured |
|---|---|---|---|---|---|---|---|---|
| `chunking` | `KI_CHUNKING` | `sections` | `sections` / `qmd` | project | needs a rebuild | How a document is cut into pieces for the vectors: `sections` = one piece per section with its heading path in front; `qmd` = pieces of up to 900 tokens with an overlap. (Postgres only) | `sections` makes more, smaller pieces: more vectors to embed and store. | not measured against `qmd` on the contract and Latvian sets; `sections` was the setting of the bench runs (29 of 29 contract point questions, 20 of 22 Latvian documents in the top 5) |
| `docs_fusion` | `KI_DOCS_FUSION` | `sum` | `sum` / `qmd` | project | applies at once | How keyword and vector results are joined: `sum` = one keyword list for the whole question plus the vector list, equal weights; `qmd` = a keyword list per word, the first one double, a bonus for a first place. (Postgres only) | None: both run the same queries. | not measured |
| `docs_mode` | `KI_DOCS_MODE` | `light` | `light` / `full` / `bm25` | server | needs a server restart | Docs search engine: `light` = keywords and vectors, no reranker; `full` = with an LLM reranker (qmd only); `bm25` = keywords only, no model. | `light` keeps the embedding model loaded; `full` loads a reranker model too and is slow on a CPU; `bm25` loads no model. | keywords alone (`mode: lex`) found the right Latvian document in the top 5 for 7 of 22 questions, keywords and vectors for 20 of 22 |
| `ocr_langs` | `KI_OCR_LANGS` | `eng` | tesseract languages joined by `+` | project | needs a rebuild | Tesseract languages for scans, in the order tried, e.g. `lav`, `lav+eng`, `eng+rus`. | Tesseract tries every listed language (time per language not measured); the order matters: `eng` first lost Latvian letters with diacritics. | 62 pages of Latvian scans, letters with diacritics kept: `lav` 99.8%, `lav+eng` 96.1%, `eng+lav` 95.1%; on 361 pages KI's `eng+lav` kept 94.8% |
| `ocr_max_pages` | `KI_OCR_MAX_PAGES` | `200` | a whole number from 1 | project | needs a rebuild | OCR reads at most this many pages of a scanned PDF and says when it stopped early. | Build time grows with the pages: 361 pages took about 115 minutes, one page after another (before `ocr_jobs`). | 361 scanned pages: about 115 minutes of OCR, one page at a time |
| `extract` | `KI_EXTRACT` | `1` | `0` / `1` | project | needs a rebuild | `0` skips text extraction from PDF, office files, mails and scans: only Markdown is searched. | `1` runs the extraction tools at build time (OCR for scans is the slow part). | not measured |
| `in_code_docs` | `KI_IN_CODE_DOCS` | `1` | `0` / `1` | project | needs a rebuild | `0` leaves out the documents inside the code folders (a package README, a vendor's API spec). | `1` indexes more documents: more to extract and embed at build time. | not measured |
| `page_chars` | `KI_PAGE_CHARS` | `6000` | 1,000–50,000 | server | needs a server restart | Characters per page of a long answer; a call can still ask for 1,000-50,000 with `page_length`. | Bigger pages: fewer calls, more tokens in each answer. | not measured |
| `docs_timeout` | `KI_DOCS_TIMEOUT` | `20` | a number from 0 | project | applies at once | Seconds one docs search may run in the database. Past it the answer says the search stopped and how to narrow it. `0` = no limit. (Postgres only) | A longer limit lets one broad query hold a database connection longer. | a 20-word keyword query on 510 contracts: more than 12 minutes before the one-pass keyword search, 0.04 s after; 16 of 587 compared queries timed out in the old code |
| `docs_max_words` | `KI_DOCS_MAX_WORDS` | `32` | a whole number from 1 | project | applies at once | Most different words one keyword query keeps; a question searched word by word keeps as many keyword lines. The shortest words go first, and the answer names them. (Postgres only) | More words: a slower keyword query on a big index. | not measured |
| `docs_lex_split` | `KI_DOCS_LEX_SPLIT` | `on` | `on` / `off` | project | applies at once | `on`: a plain question in `lex` mode (every question under `docs_mode = bm25`) is searched word by word and the scores are summed. `off`: one query that wants every word in the document. Quoted parts stay phrases; `-word` keeps the query as written. | `on` runs one keyword query per word. | keywords alone, the right document in the top 5: 22 Latvian legal questions 7 (off) -> 17 (on); 28 English contract questions 11 -> 28 (with `docs_number_terms`) |
| `docs_number_terms` | `KI_DOCS_NUMBER_TERMS` | `on` | `on` / `off` | project | needs a rebuild | `on`: a number written with dots, dashes or slashes (`2021-43-01`, `4.1`) is also stored as one keyword term. The next build writes the keyword terms again; nothing is embedded again. (Postgres only) | A few more keyword terms per document. | keywords alone, the right Latvian document in the top 5: 17 -> 19 of 22 |
| `docs_extract_budget` | `KI_DOCS_EXTRACT_BUDGET` | `15` | a number from 0 | project | applies at once | Seconds one answer may spend extracting PDF and office files when the index keeps no text (no add-on `docs-text`). A scan is never OCR-ed at answer time; a file that ran out of time with at least half the budget is not tried again until it changes. `0` = extract nothing at answer time. (Postgres only) | A longer budget: a slower answer when many hits are PDF or office files. | not measured |
| `docs_whole_chars` | `KI_DOCS_WHOLE_CHARS` | `8000` | `0` or a whole number from 1,000 | project | applies at once | `docs_get` without a range gives a document up to this many characters whole; a longer one as its headings and first lines. `0` = always whole. | Higher: more whole documents, more tokens per read. | one agent run on 510 contracts replayed: 362,651 characters of `docs_get` output became 131,741 with one read at the hit line; that read held the answer for 11 of 28 questions |
| `docs_read_lines` | `KI_DOCS_READ_LINES` | `40` | a whole number from 1 | project | applies at once | Lines `docs_get` reads from `line` when the call does not say `lines`. | More lines: more tokens per read, fewer second reads. | not measured |
| `docs_part_chars` | `KI_DOCS_PART_CHARS` | `4000` | `0` or a whole number from 500 | project | applies at once | A section, or lines read from `line` without `lines`, stop at this many characters and say where the rest goes on. `0` = no budget. | Higher: more tokens per read. | not measured |
| `docs_hit_section` | `KI_DOCS_HIT_SECTION` | `on` | `on` / `off` | project | applies at once | `on`: each docs hit of `search` names its line and the section around it, to read with `docs_get`. | About 60 characters per hit. | not measured |
| `grep` | `KI_GREP` | `on` | `on` / `off` | server | applies at once | `on`: the tool `grep` is offered, one exact text search over code and documents; `docs_grep` is then not listed, but still answers. `off`: `docs_grep` is listed instead. | None until it is called. | not measured |
| `table_rows` | `KI_TABLE_ROWS` | `5000` | `0` or a whole number from 0 | server | needs a rebuild | Rows per sheet of an Excel, CSV or TSV file that go into the text of the document. They are found by exact words and get no vectors. `0` = only the sheet names, the column names and the number of rows. | More rows: more keyword terms in the index and longer documents. | not measured |
| `docs_brief` | `KI_DOCS_BRIEF` | `off` | `on` / `off` | project | applies at once | `on`: `search`, `grep`, `docs_grep`, `docs_filter` and `docs_scan` answer in a short form: a document by its file name, one line per hit or document, lines of code under the name of their file, values marked `verified at line N`. A call's `detail: true` gives the full form, `detail: false` the short one. | Titles, scores and context lines are not shown; quotes are cut to about 100 characters. | not measured |
| `docs_check` | `KI_DOCS_CHECK` | `on` | `on` / `off` | server | applies at once | `on`: `grep` (or `docs_grep`) and `docs_filter` take `docs`, a list of document names: one call says for each listed document whether it holds the pattern (with the line), or gives its card values. | The argument's description, about 60 tokens per tool list. | not measured |
| `docs_instructions` | `KI_DOCS_INSTRUCTIONS` | `cheap` | `standard` / `cheap` | server | applies at once | The instructions over documents: `standard` = which tool for which question; `cheap` = the cheapest path first (cards, then the exact list, then search; a pass only for a topic no card names; read only what is still open); a view with code too gets the same path in one sentence. | None over documents only: the cheap text is the shorter one. With code too: about 15 tokens a session. | not measured |
| `docs_grep` | `KI_DOCS_GREP` | `on` | `on` / `off` | server | applies at once | `on`: the tool `docs_grep` is offered. | None until it is called; a call reads the text of every document in scope. | 4 patterns on 510 contracts: the same document sets as `grep -rilE` (17, 5, 11, 8 documents), 0.2-0.5 s a call |
| `docs_grep_timeout` | `KI_DOCS_GREP_TIMEOUT` | `20` | 1–600 | project | applies at once | Seconds one `docs_grep` call may take, also its SQL statement timeout. Documents not reached are listed as not searched, never dropped. | A longer limit holds a worker and a database connection longer. | not measured |
| `docs_grep_lines` | `KI_DOCS_GREP_LINES` | `5` | 1–100 | project | applies at once | Matching lines shown per document with `lines: true`; the call's `limit` overrides it. | More lines: a longer answer. | not measured |
| `docs_grep_line_chars` | `KI_DOCS_GREP_LINE_CHARS` | `300` | 60–2,000 | project | applies at once | Characters shown of one line of a document in `grep` and in `docs_grep` with `lines: true`: a window around the match. | Fewer: a shorter answer, less context around the match. | not measured |
| `docs_grep_fold` | `KI_DOCS_GREP_FOLD` | `on` | `on` / `off` | project | applies at once | `on`: `docs_grep` ignores accents ('Riga' finds 'Rīga'); the call's `fold` overrides it. | None measured. | not measured |
| `docs_grep_cache_mb` | `KI_DOCS_GREP_CACHE_MB` | `64` | 0–4,096 | server | applies at once | Megabytes of PDF and office text `docs_grep` keeps in memory between calls. `0` = none. | Server memory; with `0` every call extracts every PDF again. | not measured |
| `cards_cmd` | `KI_CARDS_CMD` | empty | text | server | applies at once | Add-on `docs-cards`: a command that reads a prompt on stdin and prints the card (JSON). Read at each build. (Postgres only) | The owner's model: its time and tokens. | not measured |
| `cards_url` | `KI_CARDS_URL` | empty | text | server | applies at once | Add-on `docs-cards`: else an OpenAI-compatible chat endpoint (base URL). (Postgres only) | The owner's model: its time and tokens. | not measured |
| `cards_key` | `KI_CARDS_KEY` | empty | text | server | applies at once | Add-on `docs-cards`: the endpoint's key (optional). Never printed. (Postgres only) | None. | not measured |
| `cards_model` | `KI_CARDS_MODEL` | empty | text | server | applies at once | Add-on `docs-cards`: the model name at the endpoint. (Postgres only) | Depends on the model. | 20 contracts with a small model: 19 cards, 272 of 274 values found in the text, about 24k model tokens per contract |
| `cards_dir` | `KI_CARDS_DIR` | empty | text | server | applies at once | Add-on `docs-cards`: the folder of the card schemas (`<project>.toml`). Empty = `<config>/cards`. (Postgres only) | None. | not measured |
| `cards_max_chars` | `KI_CARDS_MAX_CHARS` | `200000` | a whole number from 2,000 | project | applies at once | Add-on `docs-cards`: characters of a document one prompt holds; a longer one is cut (head and tail). Cards made from the next build on. (Postgres only) | Higher: more model tokens per document. | not measured |
| `cards_max_calls` | `KI_CARDS_MAX_CALLS` | `200` | a whole number from 0 | server | applies at once | Add-on `docs-cards`: model calls of one build; the rest wait for the next build. `0` = none. (Postgres only) | Higher: a longer, costlier build. | not measured |
| `cards_jobs` | `KI_CARDS_JOBS` | `4` | a whole number from 1 | server | applies at once | Add-on `docs-cards`: model calls side by side. (Postgres only) | Load on the model endpoint. | not measured |
| `cards_budget` | `KI_CARDS_BUDGET` | `3000000` | a whole number from 0 | server | applies at once | Add-on `docs-cards`: tokens (in and out) one build may spend; no new call starts past it. `0` = no limit. (Postgres only) | The cap on model spending per build. | not measured |
| `cards_attempts` | `KI_CARDS_ATTEMPTS` | `3` | a whole number from 1 | project | applies at once | Add-on `docs-cards`: failed tries of one document (same content, same schema) before it is left alone. (Postgres only) | Each try is a model call. | not measured |
| `cards_timeout` | `KI_CARDS_TIMEOUT` | `300` | a whole number from 5 | server | applies at once | Add-on `docs-cards`: seconds one model call may take. (Postgres only) | A slow model holds a build longer. | not measured |
| `cards_quote_window` | `KI_CARDS_QUOTE_WINDOW` | `3` | a whole number from 0 | project | applies at once | Add-on `docs-cards`: lines around the stated line where a value's quote is looked for first; else anywhere in the document. (Postgres only) | None measured. | not measured |
| `scan_max_candidates` | `KI_SCAN_MAX_CANDIDATES` | `400` | a whole number from 1 | server | applies at once | Add-on `docs-cards`, `docs_scan`: candidate documents one topic keeps (found by the most searches first); the rest are named as not judged. (Postgres only) | One model call per candidate. | measured 2026-12-22 on 510 English contracts, two topics: about 310 candidates held 0.86-0.90 of the labelled documents |
| `scan_max_calls` | `KI_SCAN_MAX_CALLS` | `400` | a whole number from 1 | server | applies at once | Add-on `docs-cards`, `docs_scan`: model calls of one pass; past it the pass stops and says how to continue. (Postgres only) | Model tokens. | not measured |
| `scan_budget` | `KI_SCAN_BUDGET` | `1500000` | a whole number from 0 | server | applies at once | Add-on `docs-cards`, `docs_scan`: tokens (in and out) one pass may spend; no new call starts past it. `0` = no limit. (Postgres only) | Model tokens. | measured 2026-12-22 on 510 English contracts, a small model: about 1.3 million tokens a topic (about 4,000 a judged document) |
| `scan_jobs` | `KI_SCAN_JOBS` | `4` | 1–32 | server | applies at once | Add-on `docs-cards`, `docs_scan`: model calls side by side within one pass. (Postgres only) | Load on the model endpoint. | not measured |
| `scan_time` | `KI_SCAN_TIME` | `1800` | a whole number from 10 | server | applies at once | Add-on `docs-cards`, `docs_scan`: seconds one pass may run; no new call starts past it. (Postgres only) | A long pass holds model capacity. | measured 2026-12-22 on 510 English contracts: about 3 minutes a topic with 6 calls side by side |
| `scan_vec_k` | `KI_SCAN_VEC_K` | `300` | 0–20,000 | server | applies at once | Add-on `docs-cards`, `docs_scan`: nearest chunks taken per vector query (the definition and each paraphrase): the width of the candidate search. `0` = no vector leg. (Postgres only) | More candidates to judge. | measured 2026-12-22 on 510 English contracts, two topics: the vector leg alone found 0.86-0.90 of the labelled documents, the text patterns alone 0.19-0.37 |
| `scan_doc_chars` | `KI_SCAN_DOC_CHARS` | `10000` | a whole number from 1,000 | server | applies at once | Add-on `docs-cards`, `docs_scan`: characters of passages one judging prompt holds, the best passages first. (Postgres only) | Tokens per call. Too few: the clause of a long document is not shown to the model. | not measured |
| `scan_wait` | `KI_SCAN_WAIT` | `10` | 0–1,800 | server | applies at once | Add-on `docs-cards`, `docs_scan`: seconds a call waits for its pass, its own or one that runs already. Past them it answers when to call again. A value longer than a pass (600) makes one call enough. (Postgres only) | Holds the request that long: the client's and a proxy's own time limits must be longer. | 5 finished passes on 510 English contracts took 4 to 7 minutes; with 10 seconds, agents asked for the progress in 129 of 134 calls a run |
| `scan_cards` | `KI_SCAN_CARDS` | `on` | `on` / `off` | server | applies at once | Add-on `docs-cards`, `docs_scan`: `on` compares a new topic with the checklist of the card schema first. When a check is the same thing under another name, the list comes from the cards and no pass runs (`force: true` runs it). `off`: every new topic gets a pass. (Postgres only) | One small model call for a new topic, kept with it. | recorded runs on 510 English contracts: 3 of 6 passes a run were for topics the cards held, about 1.2 million tokens each; there the cards' lists had F1 0.64-0.87, the passes' 0.46-0.78 |
| `mcp_tasks` | `KI_MCP_TASKS` | `on` | `on` / `off` | server | applies at once | `on`: a client that declares the MCP extension `io.modelcontextprotocol/tasks` gets a task handle for a `docs_scan` that has to work, and asks for the result with `tasks/get`; no request stays open. Other clients see no difference. (Postgres only) | None for a client without the extension. With it, one short request every 5 seconds per running task. | not measured |
| `http_progress` | `KI_HTTP_PROGRESS` | `off` | `on` / `off` | server | applies at once | `on`: `ki-http` answers a long call that waits more than 5 seconds as an event stream, with a progress line every 5 seconds, when the client accepts one. A proxy that closes silent requests then leaves it open. | None measured, and not yet tried with a real client or proxy: off by default. A proxy in front must pass a stream. | not measured |
| `ocr_jobs` | `KI_OCR_JOBS` | `auto` | `auto` or a whole number from 1 | project | applies at once | Pages of one scan read side by side; the text keeps the page order. Read by the next build. | Memory: at worst jobs x `KI_EXTRACT_MAX_MEM_MB`; CPU cores. | a 34-page scan: 492 s with 1 job, 171 s with 4 |
| `embed_release` | `KI_EMBED_RELEASE` | `auto` | text | server | applies at once | After a build embedded new text: `auto` restarts `ki-embed.service` to free its memory only when it runs, serves `KI_EMBED_URL` and belongs to this instance; `off` never; a unit name restarts that unit. (Postgres only) | A restart reloads the model (about 1.5 s) on the next embedding. | not measured |
| `tools_by_content` | `KI_TOOLS_BY_CONTENT` | `on` | `on` / `off` | server | applies at once | `on`: the instructions and the tool list follow what the caller's projects hold; a documents-only view lists no code tools. `off`: every tool and the code text. | None. | not measured whether an agent now picks KI next to other tools; before, it made 0 KI search calls in 3 of 3 runs |
<!-- settings-table:end -->

## The profiles

Generated from `bin/profiles.toml`. A profile holds a value only with a measurement behind it; the source
is a comment next to the value in that file. Today every profile value equals the built-in default. Such a
value still does something: it wins over a server-wide env variable, so `KI_DOCS_LEX_SPLIT=off` on the
server leaves a `legal` project searched word by word. No measurement supports a value that differs from
the default yet, so no profile has one. Profiles are language-neutral: the OCR language of a scan archive
goes into the project's own `[project.settings]` (recipe below).

<!-- profiles-table:start (generated: ki settings doc --write docs/tuning.md) -->
| Profile | For | Values it sets |
|---|---|---|
| `default` | Mixed content, questions about one fact: the built-in defaults. | none: the defaults |
| `code` | Code repositories with their READMEs and specs next to the code. | `in_code_docs = 1` |
| `contracts` | Long documents of one form (contracts), questions that ask for every document with a clause. | `docs_lex_split = on`, `extract = 1`, `docs_brief = on`, `docs_grep_line_chars = 160`, `docs_read_lines = 15`, `docs_part_chars = 1500`, `docs_whole_chars = 4000` |
| `legal` | Laws and court decisions: long texts with headings, questions about one exact fact. | `docs_lex_split = on`, `docs_number_terms = on`, `chunking = sections` |
| `scans` | Scanned PDFs. Set `ocr_langs` in the project to the language of the scans, that language first. | `extract = 1` |
| `notes` | Short notes and a personal wiki: Markdown only, no code folders. | none: the defaults |
<!-- profiles-table:end -->

## Kinds of search and what each is good at

An agent asks two kinds of questions. A **point question** asks for one fact from one document ("which law
governs contract X?"). A **"find all" question** asks for every document with some property ("every
contract with source code escrow"). The kinds of search below win on different ones.

The numbers come from a bench of 2026-12-21/22: 510 English contracts (CUAD) and 45 Latvian legal texts,
one to three runs each. Trust the direction, not the decimals.

| Kind | Tool in KI | Wins on | Loses on | Costs |
|---|---|---|---|---|
| **Keywords, word by word** (BM25) | `search` with `mode: lex`; the whole engine with `docs_mode = bm25` | exact names, codes, numbers: with `docs_lex_split` and `docs_number_terms` the right document in the top 5 for 19 of 22 Latvian and 28 of 28 English contract questions | another word for the same idea (not measured); a Latvian stemmer was tried and made it worse (17 -> 14 of 22) | no model; cheap at build and at answer |
| **Vectors** | `search` with `mode: vec` | other words for the same idea, other word forms: 18 of 22 Latvian questions in the top 5 | exact codes and rare names (not measured) | an embedding model at build and at answer |
| **Hybrid** (keywords and vectors) | `search` default (`mode: auto`) | point questions: an agent answered 29 of 29 on contracts and 23 of 23 on Latvian texts in each of 3 runs | "find all": mean F1 0.48 on 8 contract lists (0.45-0.51), because a ranked page is not a full list | both of the above |
| **Exhaustive text search** | `docs_grep` (a regular expression over the text of every document) | "find all" by a word or phrase: on 510 contracts it gave the same document sets as `grep -rilE` for 4 patterns, 0.2-0.5 s a call. An agent with plain grep reached mean F1 0.72-0.76 on the lists | a property the text names in many ways: grep recall 0.21-0.29 on "most favoured nation" clauses | reads every document's text: the stored text of `docs-text`, else the files on the server; PDF from their text layer, never OCR |
| **Cards with a filter** | `docs_filter` (add-on `docs-cards`, Postgres) | "find all" by a field the schema names: the bench's own cards (made outside KI) with a filter reached mean F1 0.80-0.83; escrow recall up to 1.00. With the add-on's own cards (510 contracts, 28 checklist items, 7,698 of 7,739 values found in the text) an agent that had only KI reached mean F1 0.97 on six lists the schema names, in each of 3 runs (0.63 before the add-on). On three held-out lists it reached 0.75; the cards alone give 0.74 there, and every other method 0.75-0.78: the cards and the labels set the limit | a topic the schema does not name: recall at most 0.33 for every kind of search | a model reads every document once: about 24k tokens per contract with a small model; 13.5 M tokens of a small model and 48 minutes for the add-on's cards of 510 contracts |
| **Reading a part** | `docs_get` with `line`, `section` or a hit's `path:line` | reading after a hit: one agent run replayed, 362,651 characters of `docs_get` output became 131,741 | one read at the hit line held the answer for 11 of 28 questions; the whole document for 28 of 28. An agent often needs a second read | none |
| **A pass over every document** | `docs_scan` (add-on `docs-cards`, Postgres) | "find all" on a topic no card field names. Measured on 510 English contracts, two topics, a small model: recall 0.57 and 0.81 against checked labels (0.50 and 0.67 against the raw labels), where the best of 14 agent runs with any other method reached 0.29 and 0.33. In full agent runs (3 each, raw labels): recall 0.61 on those two topics, where other methods had 0.17-0.24, and 0.60 on three held-out topics, where other methods had 0.49-0.58. The two topics are the ones the prompt of the pass was tuned on: trust the held-out number | precision: 0.57 on one topic, 0.17 on the other (the model said yes to anything near the topic); 0.15-0.62 in the agent runs. Its list is candidates to confirm, not an answer. A clause deep in a long document can miss the passages the model is shown | a model call per candidate document: about 1.3 million tokens and 3 minutes a topic on 510 contracts; asking the same topic again is free. An agent run with passes took 12 minutes and cost about four times a run with SQL over cards, plus 2-4 M tokens of the small model: the agent asks a running pass for its progress every `scan_wait` seconds (up to 219 calls in one run) |

Notes on these numbers:

- The card result has a leak: the card checklist used the same clause names as the questions. Escrow
  recall 1.00 is a ceiling, not a promise for new topics.
- Missing diacritics changed nothing for any engine in the bench: a question typed without ā, š, ž found
  the same documents. `docs_grep` ignores accents by default (`docs_grep_fold`).
- With KI next to other tools, the agent did not call KI search at all (0 of 3 runs). Since then a
  documents-only KI describes itself as a search over its documents (`tools_by_content`). Whether an agent
  now picks KI next to other tools is not measured. [Agent setup](agent-setup.md) says what to put in the
  prompt.

## Recipes: content and question to settings

Each recipe names the profile, the tools, what to turn, what to expect and what it costs.

### Contracts, and "find every contract that ..."

- **Profile:** `contracts`.
- **Tools:** point questions: `search`, then `docs_get` at the hit's `path:line`. "Find all" by a word or
  phrase: `docs_grep` (the count line says how many documents were searched and which could not be). "Find
  all" by a field the cards know: `docs_filter`, then confirm each value with `docs_get`.
- **Turn:** `docs_lex_split` stays `on`: keywords alone found the right contract in the top 5 for 11 of 28
  questions with one query, 28 of 28 word by word. `docs_whole_chars` and `docs_read_lines` decide how much
  one `docs_get` returns; a smaller read costs fewer tokens and more second reads.
- **Expect:** point questions answered (29 of 29 in 3 of 3 runs). "Find all": an agent that had only KI
  reached mean F1 0.81 on 8 lists (3 runs); the same agent model with plain grep reached 0.85, with SQL over
  the bench's cards 0.87 (one or two runs each). On 6 held-out lists: KI 0.68, the other methods 0.67-0.70.
  It is level with the other methods or a little behind; it does not beat them.
- **Costs:** text extraction at build time; the cards add-on needs a model at build time (13.5 M tokens of a
  small model for 510 contracts). With this profile an agent session of 37 questions took 174k new agent
  tokens, against 461k without its short answers and 263-294k with grep or SQL over cards. It also took 12
  minutes against 5, and its passes spent 2.8 M tokens of the small model. All numbers, prices and the calls
  by tool: [Measured](benchmark.md).
- **Also set:** `KI_SCAN_WAIT=600` (a `docs_scan` call waits for its pass; the client's tool timeout must be
  longer) and the add-on switch `tool-multicall` (`batch`). The bench ran with both.

### Laws, and one exact fact

- **Profile:** `legal`.
- **Tools:** `search` (`mode: auto`), then `docs_get` with `section` or the hit's `path:line`.
- **Turn:** `docs_lex_split` and `docs_number_terms` stay `on`: keywords alone found the right document in
  the top 5 for 7 of 22 Latvian questions as one query, 17 word by word, 19 with numbers such as
  `2021-43-01` kept as one term. `docs_number_terms` needs a rebuild; nothing is embedded again.
- **Expect:** 23 of 23 Latvian point questions in each of 3 runs with hybrid search.
- **Costs:** the embedding model at build and at answer.

### Scans in a language with diacritics

- **Profile:** `scans`, and `ocr_langs` in the project's `[project.settings]`, the language of the scans
  first. For Latvian: `lav` alone. Add a second language only for mixed-language scans.
- **Turn:** `ocr_langs`. On 62 pages of Latvian scans, letters with diacritics kept: `lav` 99.8%, `lav+eng`
  96.1%, `eng+lav` 95.1%. `ocr_jobs` reads pages side by side: a 34-page scan took 492 s with 1 job and
  171 s with 4.
- **Expect:** one wrong letter can make a wrong answer: a case name read as `IDream` instead of `1Dream`
  misled most runs that saw it. KI's OCR read that name right, and KI answered it in 3 of 3 runs. A scan is
  never OCR-ed at answer time: without the add-on `docs-text` its hits say to open the file.
- **Costs:** OCR is slow: 361 pages took about 115 minutes one page at a time. Memory: at worst
  `ocr_jobs` x `KI_EXTRACT_MAX_MEM_MB`. `ocr_max_pages` caps the pages per document.

### Code together with its documentation

- **Profile:** `code`. `in_code_docs = 1` (the default) indexes the READMEs and specs inside the code
  folders.
- **Turn:** `in_code_docs = 0` if vendor documents crowd the hits (its effect was not measured).
- **Expect:** on a public Laravel and React project (20 questions, one run), an agent with KI and no code
  scored 0.963, an agent with the code and grep 0.978 (`bench/reproduce/README.md`).
- **Costs:** more documents to extract and embed.

### A personal wiki of short notes

- **Profile:** `notes` (the defaults).
- **Turn:** nothing measured.
- **Expect:** not measured on a wiki.
- **Costs:** a cheap build: Markdown only, no extraction.

### Limits

- One read at the hit line held the answer for 11 of 28 contract questions. Tell the agent to read on
  (`docs_get` with the next lines or the section) when the first part does not answer.
- Cards answer only what their schema names. A topic outside it needs `docs_grep` or reading.
- Next to other search tools (grep, SQL over cards, another vector search) the agent called KI in 9 of 9 runs
  (0 of 3 before the instructions followed the content). Those runs cost more than the same runs without KI.
- A pass of `docs_scan` gives candidates: precision was 0.15 on a broad topic (price limits). An agent asked a
  running pass for its progress up to 219 times in one run, and started passes for topics the cards name.
- One measurement, 3 runs a variant, 510 English contracts and 45 Latvian legal texts: trust the direction.

## Measure on your own documents

A setting that helps one archive can hurt another. Measure before you keep it.

1. Write 10–30 questions with the document that answers each. Write them before you tune, and keep a few
   apart that you never look at while tuning: otherwise you tune to the questions.
2. Save them as JSON (example: `bench/tune-questions.example.json`):

   ```json
   {"questions": [{"id": "q1", "q": "Which law governs the supply contract with Acme?",
                   "doc": "supply/acme-2024.pdf", "text": "England"}]}
   ```

   `doc` is the end of the expected file's path (a list: any one counts). `text` is optional: a word the
   answer must contain. `project` is optional and scopes the question.
3. Run variants side by side. A variant sets settings for this run only (they win over the project and its
   profile) and the kind of search of the call:

   ```bash
   ki settings measure questions.json \
     --variant "now:" \
     --variant "keywords: mode=lex" \
     --variant "qmd join: docs_fusion=qmd"
   ```

   It prints, per variant: the expected document in the top 5 and in the first place, the expected text in
   the answer, the answer size in characters and about how many tokens that is. It asks no model: it costs
   only time.
4. A setting that needs a rebuild (`chunking`, `ocr_langs`, ...) cannot be tried in one index. Build a
   second KI home with the new value (`KI_HOME=/tmp/ki-b ki build`, or a second Postgres schema with
   `KI_PG_SCHEMA`) and compare: `--variant "b: home=/tmp/ki-b"`.
5. Trust a difference larger than the spread between two runs of the same variant. Run each one twice.
