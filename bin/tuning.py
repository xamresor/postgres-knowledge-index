#!/usr/bin/env python3
"""Settings that tune search and the build, per project: the registry, the profiles, one resolver.

Why this module exists
----------------------
One KI often holds code, a wiki and an archive of contracts or scans. They want different settings: how a
document is cut into chunks, which OCR languages read a scan, how keyword and vector results are joined.
Before this module each of those knobs was an env variable for the whole server. Now a project may carry
its own values, and a value is found in this order:

  1. the project's own value      `[project.settings]` under its `[[project]]` block in ki.projects.toml
  2. the project's profile        `profile = "<name>"` in the same block: a named set of values
  3. the server setting           the env variable (`KI_...`), else `settings.json` (bin/settings.py file)
  4. the built-in default         the `default` of the registry entry below

A server without any profile or `[project.settings]` behaves exactly as before: steps 1 and 2 are empty,
and step 3 reads the same env variables the code read before, with the same reading of a bad value.

  * **The registry** (`REGISTRY`): every tunable setting once, with its env variable, type, allowed
    values, default, scope (`project` or `server`), when a change takes effect (`rebuild`, `at once`,
    `restart`), what it changes and what it costs. docs/tuning.md holds a table generated from it
    (`ki settings doc --write docs/tuning.md`); a test fails when the two differ.
  * **Profiles**: bin/profiles.toml ships with KI; `<config>/profiles.toml` holds the owner's own. An own
    profile of the same name replaces the shipped one. A profile may set only registered project settings;
    a bad key or value is an error that names the file, the profile and the key.
  * **Build-time settings**: the build stores the values it built a project with (its "build signature";
    Postgres: the row `build_settings:<project>` of state_kv, else <data>/cache/build-settings.json). The
    next build says which ones changed and rebuilds what they touch; an answer over a project whose own
    or profile value changed since says "rebuild needed" instead of silently using the old index.
  * **Never fails an answer.** A broken profile or project value is skipped (the next layer answers) and
    listed by `problems()`; the build (`bin/ki`) and `ki settings check` stop on it.

Adding a setting is one `Tunable(...)` entry in REGISTRY; code reads it with `value(key, project)`. A switch
(onoff, switch, choice) also says its `status`: `stable` = released at least two minor versions ago and unchanged,
or measured with a result this repository names, and no known open limit that changes answers; `experimental` =
newer, measured on one corpus or in one run only, with such a limit, or never tried with a real client. `why`
holds the fact behind it. tests/test_switches.py fails without them.

CLI (`ki settings ...`):
  show [project]          every setting, its value and where the value comes from
  get <key> [project]     one value
  check                   validate ki.projects.toml and the profiles; exit 1 with the errors
  env <project>           KEY=value lines of the build-time settings of a project (bin/ki uses them)
  changed <project>...    the build-time settings that changed since the project's last build
  mark-built <project>... store the build signature of these projects
  doc [--write <file>]    the generated tables of docs/tuning.md (print, or replace them in the file)
  profiles                the profiles and their values
  measure <questions> ... top-5 hits and answer sizes per variant of settings (bin/tune_eval.py)
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import json
import math
import os
import re
import sys
import threading
import time
import tomllib
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths  # noqa: E402
import settings as admin_settings  # noqa: E402  (bin/settings.py: the run-time settings of the admin page)

HERE = os.path.dirname(os.path.abspath(__file__))
SHIPPED_PROFILES = os.path.join(HERE, "profiles.toml")
LANGS_RE = re.compile(r"[A-Za-z_]+(\+[A-Za-z_]+)*")


class TuningError(ValueError):
    """A profile or project value that cannot be used: names the file, the profile or project, the key."""


@dataclass(frozen=True)
class Tunable:
    key: str
    env: str
    kind: str                     # choice | switch (0/1) | onoff | int | number | langs (tesseract) | text
    default: str
    scope: str                    # project: may differ per project | server: one value for the server
    applies: str                  # rebuild | at once | restart
    what: str                     # one line: what it changes
    cost: str                     # one line: what it costs
    choices: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    backend: str = "both"         # both | postgres | qmd
    status: str = ""              # stable | experimental: required for every onoff, switch and choice
    why: str = ""                 # one short line: the fact behind the status, with the number where there is one
    measured: str = "not measured"  # one short line with a number and where it was measured, or "not measured"
    zero: bool = False            # int: `0` is allowed too (it switches the thing off), besides minimum and up
    below: str = "clamp"          # int, number: a server value under `minimum` -> `clamp` to it | `default`
    auto: str = ""                # int: `auto` is allowed too; this says what it means
    admin: bool = False           # also a run-time setting of bin/settings.py: it owns the server value
    secret: bool = False          # never printed (a key): `show` and `get` say only whether it is set
    build_tool: bool = False      # read by a tool bin/ki runs at build time: handed to it as its env variable
    extra: dict = field(default_factory=dict, compare=False)

    def allowed(self) -> str:
        if self.kind == "choice":
            return " / ".join(f"`{c}`" for c in self.choices)
        if self.kind == "switch":
            return "`0` / `1`"
        if self.kind == "onoff":
            return "`on` / `off`"
        if self.kind in ("int", "number"):
            word = "a whole number" if self.kind == "int" else "a number"
            low = self.minimum or 0
            text = f"{word} from {low:,}" if self.maximum is None else f"{low:,}–{self.maximum:,}"
            if self.zero:
                text = f"`0` or {text}"
            if self.auto:
                text = f"`auto` or {text}"
            return text
        if self.kind == "langs":
            return "tesseract languages joined by `+`"
        return "text"


def _admin(key: str, kind: str, scope: str, applies: str, what: str, cost: str, **kw) -> Tunable:
    """A setting that is also on the Settings page (bin/settings.py). That module owns its env variable,
    default and lower limit and reads its server value (env, then settings.json or the Postgres table); this
    registry adds the project layers and the docs. So the two registries cannot disagree."""
    s = admin_settings.REGISTRY[key]
    if s.minimum is not None:
        kw.setdefault("minimum", s.minimum)
    return Tunable(key, s.env, kind, s.default, scope, applies, what, cost, admin=True, **kw)


# Adding a setting: one entry here. Keep the key short and in snake_case, the env variable `KI_<KEY>`.
REGISTRY: dict[str, Tunable] = {t.key: t for t in (
    Tunable("chunking", "KI_CHUNKING", "choice", "sections", "project", "rebuild",
            "How a document is cut into pieces for the vectors: `sections` = one piece per section with its "
            "heading path in front; `qmd` = pieces of up to 900 tokens with an overlap.",
            "`sections` makes more, smaller pieces: more vectors to embed and store.",
            choices=("sections", "qmd"), backend="postgres",
            measured="not measured against `qmd` on the contract and Latvian sets; `sections` was the setting "
                     "of the bench runs (29 of 29 contract point questions, 20 of 22 Latvian documents in the top 5)",
            status="stable", why="Default `sections` since 0.16.0. On 224 held-out questions recall@5 went from 0.79 (`qmd`) to 0.89."),
    Tunable("docs_fusion", "KI_DOCS_FUSION", "choice", "sum", "project", "at once",
            "How keyword and vector results are joined: `sum` = one keyword list for the whole question plus "
            "the vector list, equal weights; `qmd` = a keyword list per word, the first one double, a bonus "
            "for a first place.",
            "None: both run the same queries.",
            choices=("sum", "qmd"), backend="postgres",
            status="stable", why="In KI since before 0.16.0 and unchanged; the two ways were not measured against each other here."),
    Tunable("docs_mode", "KI_DOCS_MODE", "choice", "light", "server", "restart",
            "Docs search engine: `light` = keywords and vectors, no reranker; `full` = with an LLM reranker "
            "(qmd only); `bm25` = keywords only, no model.",
            "`light` keeps the embedding model loaded; `full` loads a reranker model too and is slow on a "
            "CPU; `bm25` loads no model.",
            choices=("light", "full", "bm25"),
            measured="keywords alone (`mode: lex`) found the right Latvian document in the top 5 for 7 of 22 "
                     "questions, keywords and vectors for 20 of 22",
            status="stable", why="In KI since before 0.16.0; keywords and vectors found 20 of 22 Latvian documents, keywords alone 7."),
    Tunable("ocr_langs", "KI_OCR_LANGS", "langs", "eng", "project", "rebuild",
            "Tesseract languages for scans, in the order tried, e.g. `lav`, `lav+eng`, `eng+rus`.",
            "Tesseract tries every listed language (time per language not measured); the order matters: "
            "`eng` first lost Latvian letters with diacritics.",
            measured="62 pages of Latvian scans, letters with diacritics kept: `lav` 99.8%, `lav+eng` 96.1%, "
                     "`eng+lav` 95.1%; on 361 pages KI's `eng+lav` kept 94.8%"),
    Tunable("ocr_max_pages", "KI_OCR_MAX_PAGES", "int", "200", "project", "rebuild",
            "OCR reads at most this many pages of a scanned PDF and says when it stopped early.",
            "Build time grows with the pages: 361 pages took about 115 minutes, one page after another "
            "(before `ocr_jobs`).",
            minimum=1, measured="361 scanned pages: about 115 minutes of OCR, one page at a time"),
    Tunable("extract", "KI_EXTRACT", "switch", "1", "project", "rebuild",
            "`0` skips text extraction from PDF, office files, mails and scans: only Markdown is searched.",
            "`1` runs the extraction tools at build time (OCR for scans is the slow part).",
            choices=("0", "1"),
            status="stable", why="In KI since before 0.16.0; the switch has not changed. Its effect on answers is not measured."),
    Tunable("ocr", "KI_OCR", "onoff", "on", "project", "rebuild",
            "`off`: the build reads no scan and no picture (no OCR), and drops the text it read from them before. "
            "Text layers of PDF files are still read.",
            "`on` needs `tesseract`; OCR is the slow part of a build.",
            measured="361 scanned pages: about 115 minutes, one page at a time",
            status="stable", why="OCR is in KI since before 0.16.0; `lav` kept 99.8% of the letters with diacritics on 62 "
                "Latvian pages. The switch is new in 0.23.2."),
    Tunable("in_code_docs", "KI_IN_CODE_DOCS", "switch", "1", "project", "rebuild",
            "`0` leaves out the documents inside the code folders (a package README, a vendor's API spec).",
            "`1` indexes more documents: more to extract and embed at build time.",
            choices=("0", "1"),
            status="stable", why="Since 0.17.0, not changed since. Its effect on answers is not measured."),
    Tunable("page_chars", "KI_PAGE_CHARS", "int", "6000", "server", "restart",
            "Characters per page of a long answer; a call can still ask for 1,000-50,000 with `page_length`.",
            "Bigger pages: fewer calls, more tokens in each answer.",
            minimum=1000, maximum=50_000),

    # --- docs search in the database (Postgres) -------------------------------------------------------------
    Tunable("docs_timeout", "KI_DOCS_TIMEOUT", "number", "20", "project", "at once",
            "Seconds one docs search may run in the database. Past it the answer says the search stopped and how "
            "to narrow it. `0` = no limit.",
            "A longer limit lets one broad query hold a database connection longer.",
            backend="postgres",
            measured="a 20-word keyword query on 510 contracts: more than 12 minutes before the one-pass keyword "
                     "search, 0.04 s after; 16 of 587 compared queries timed out in the old code"),
    Tunable("docs_max_words", "KI_DOCS_MAX_WORDS", "int", "32", "project", "at once",
            "Most different words one keyword query keeps; a question searched word by word keeps as many "
            "keyword lines. The shortest words go first, and the answer names them.",
            "More words: a slower keyword query on a big index.",
            minimum=1, below="default", backend="postgres"),
    Tunable("docs_lex_split", "KI_DOCS_LEX_SPLIT", "onoff", "on", "project", "at once",
            "`on`: a plain question in `lex` mode (every question under `docs_mode = bm25`) is searched word by "
            "word and the scores are summed. `off`: one query that wants every word in the document. Quoted "
            "parts stay phrases; `-word` keeps the query as written.",
            "`on` runs one keyword query per word.",
            measured="keywords alone, the right document in the top 5: 22 Latvian legal questions 7 (off) -> 17 "
                     "(on); 28 English contract questions 11 -> 28 (with `docs_number_terms`)",
            status="stable", why="New in 0.22.0, measured on two corpora: 7 -> 17 of 22 Latvian and 11 -> 28 of 28 English questions."),
    Tunable("docs_number_terms", "KI_DOCS_NUMBER_TERMS", "onoff", "on", "project", "rebuild",
            "`on`: a number written with dots, dashes or slashes (`2021-43-01`, `4.1`) is also stored as one "
            "keyword term. The next build writes the keyword terms again; nothing is embedded again.",
            "A few more keyword terms per document.",
            backend="postgres",
            measured="keywords alone, the right Latvian document in the top 5: 17 -> 19 of 22",
            status="experimental", why="New in 0.22.0; its own effect was measured on one corpus only (17 -> 19 of 22)."),
    Tunable("docs_refuse", "KI_DOCS_REFUSE", "onoff", "on", "server", "at once",
            "`on`: `search` says `not found` when the best document holds too few of the question's words, and shows the "
            "nearest hits as weak. `off`: the nearest hits as they are. A call's `refuse` overrides it.",
            "`off`: a question the documents do not answer gets an answer that looks like one.",
            measured="123 Markdown files, 48 questions: confident wrong answers 0.42 -> 0.23, recall@5 0.92 -> 0.87",
            status="experimental", why="Measured on one corpus: confident wrong answers 0.42 -> 0.23, but 2 of 38 questions "
                "with an answer were refused. The switch is new in 0.23.2, the check is older than 0.16.0."),
    Tunable("rebuild_note", "KI_REBUILD_NOTE", "onoff", "on", "server", "at once",
            "`on`: an answer over a project whose build settings changed since its last build starts with "
            "`[rebuild needed: ...]`.",
            "One line, only while a rebuild is due.",
            status="experimental", why="The note is new in 0.22.0; not measured whether an agent acts on it."),
    Tunable("docs_extract_budget", "KI_DOCS_EXTRACT_BUDGET", "number", "15", "project", "at once",
            "Seconds one answer may spend extracting PDF and office files when the index keeps no text (no "
            "add-on `docs-text`). A scan is never OCR-ed at answer time; a file that ran out of time with at "
            "least half the budget is not tried again until it changes. `0` = extract nothing at answer time.",
            "A longer budget: a slower answer when many hits are PDF or office files.",
            backend="postgres"),

    # --- docs_get: reading a part (also on the Settings page, bin/settings.py) ------------------------------
    _admin("docs_whole_chars", "int", "project", "at once",
            "`docs_get` without a range gives a document up to this many characters whole; a longer one as its "
            "headings and first lines. `0` = always whole.",
            "Higher: more whole documents, more tokens per read.",
            zero=True,
            measured="one agent run on 510 contracts replayed: 362,651 characters of `docs_get` output became "
                     "131,741 with one read at the hit line; that read held the answer for 11 of 28 questions"),
    _admin("docs_read_lines", "int", "project", "at once",
            "Lines `docs_get` reads from `line` when the call does not say `lines`.",
            "More lines: more tokens per read, fewer second reads."),
    _admin("docs_part_chars", "int", "project", "at once",
            "A section, or lines read from `line` without `lines`, stop at this many characters and say where "
            "the rest goes on. `0` = no budget.",
            "Higher: more tokens per read.",
            zero=True),
    _admin("docs_hit_section", "choice", "project", "at once",
            "`on`: each docs hit of `search` names its line and the section around it, to read with `docs_get`.",
            "About 60 characters per hit.",
            choices=("on", "off"),
            status="experimental", why="New in 0.22.0; its effect on an agent is not measured."),

    Tunable("grep", "KI_GREP", "onoff", "on", "server", "at once",
            "`on`: the tool `grep` is offered, one exact text search over code and documents; `docs_grep` is then "
            "not listed, but still answers. `off`: `docs_grep` is listed instead.",
            "None until it is called.",
            status="experimental", why="New in 0.22.2; not measured alone."),
    Tunable("table_rows", "KI_TABLE_ROWS", "int", "5000", "server", "rebuild",
            "Rows per sheet of an Excel, CSV or TSV file that go into the text of the document. They are found by "
            "exact words and get no vectors. `0` = only the sheet names, the column names and the number of rows.",
            "More rows: more keyword terms in the index and longer documents.", zero=True),
    # --- what an agent's run over documents costs ---------------------------------------------------------
    Tunable("docs_brief", "KI_DOCS_BRIEF", "onoff", "off", "project", "at once",
            "`on`: `search`, `grep`, `docs_grep`, `docs_filter` and `docs_scan` answer in a short form: a "
            "document by its file name, one line per hit or document, lines of code under the name of their file, values "
            "marked `verified at line N`. A call's `detail: true` gives the full form, `detail: false` the short one.",
            "Titles, scores and context lines are not shown; quotes are cut to about 100 characters.",
            status="experimental", why="Measured on one corpus of English contracts: agent tokens 461k -> 174k a session, and recall on "
                "lists the card schema does not name fell from 0.61 to 0.46."),
    Tunable("docs_check", "KI_DOCS_CHECK", "onoff", "on", "server", "at once",
            "`on`: `grep` (or `docs_grep`) and `docs_filter` take `docs`, a list of document names: one call says for each "
            "listed document whether it holds the pattern (with the line), or gives its card values.",
            "The argument's description, about 60 tokens per tool list.",
            status="experimental", why="New in 0.23.1, measured only together with short answers. On by default because it only adds an "
                "argument."),
    Tunable("docs_instructions", "KI_DOCS_INSTRUCTIONS", "choice", "cheap", "server", "at once",
            "The instructions over documents: `standard` = which tool for which question; `cheap` = the "
            "cheapest path first (cards, then the exact list, then search; a pass only for a topic no card names; "
            "read only what is still open); a view with code too gets the same path in one sentence.",
            "None over documents only: the cheap text is the shorter one. With code too: about 15 tokens a session.",
            choices=("standard", "cheap"),
            status="experimental", why="`cheap` is new in 0.23.1 and was measured only together with short answers, on one corpus."),

    # --- docs_grep: exhaustive text search -------------------------------------------------------------------
    Tunable("docs_grep", "KI_DOCS_GREP", "onoff", "on", "server", "at once",
            "`on`: the tool `docs_grep` is offered.",
            "None until it is called; a call reads the text of every document in scope.",
            measured="4 patterns on 510 contracts: the same document sets as `grep -rilE` (17, 5, 11, 8 "
                     "documents), 0.2-0.5 s a call",
            status="experimental", why="New in 0.22.0; compared with `grep` on 4 patterns over one corpus (the same documents)."),
    Tunable("docs_grep_timeout", "KI_DOCS_GREP_TIMEOUT", "number", "20", "project", "at once",
            "Seconds one `docs_grep` call may take, also its SQL statement timeout. Documents not reached are "
            "listed as not searched, never dropped.",
            "A longer limit holds a worker and a database connection longer.",
            minimum=1, maximum=600),
    Tunable("docs_grep_lines", "KI_DOCS_GREP_LINES", "number", "5", "project", "at once",
            "Matching lines shown per document with `lines: true`; the call's `limit` overrides it.",
            "More lines: a longer answer.",
            minimum=1, maximum=100),
    Tunable("docs_grep_line_chars", "KI_DOCS_GREP_LINE_CHARS", "int", "300", "project", "at once",
            "Characters shown of one line of a document in `grep` and in `docs_grep` with `lines: true`: a window "
            "around the match.",
            "Fewer: a shorter answer, less context around the match.",
            minimum=60, maximum=2000),
    Tunable("docs_grep_fold", "KI_DOCS_GREP_FOLD", "onoff", "on", "project", "at once",
            "`on`: `docs_grep` ignores accents ('Riga' finds 'Rīga'); the call's `fold` overrides it.",
            "None measured.",
            status="experimental", why="New in 0.22.0; not measured."),
    Tunable("docs_grep_cache_mb", "KI_DOCS_GREP_CACHE_MB", "number", "64", "server", "at once",
            "Megabytes of PDF and office text `docs_grep` keeps in memory between calls. `0` = none.",
            "Server memory; with `0` every call extracts every PDF again.",
            minimum=0, maximum=4096),

    # --- add-on docs-cards: index cards made by a model (Postgres) ------------------------------------------
    Tunable("cards_cmd", "KI_CARDS_CMD", "text", "", "server", "at once",
            "Add-on `docs-cards`: a command that reads a prompt on stdin and prints the card (JSON). Read at "
            "each build.",
            "The owner's model: its time and tokens.", backend="postgres"),
    Tunable("cards_url", "KI_CARDS_URL", "text", "", "server", "at once",
            "Add-on `docs-cards`: else an OpenAI-compatible chat endpoint (base URL).",
            "The owner's model: its time and tokens.", backend="postgres"),
    Tunable("cards_key", "KI_CARDS_KEY", "text", "", "server", "at once",
            "Add-on `docs-cards`: the endpoint's key (optional). Never printed.",
            "None.", backend="postgres", secret=True),
    Tunable("cards_model", "KI_CARDS_MODEL", "text", "", "server", "at once",
            "Add-on `docs-cards`: the model name at the endpoint.",
            "Depends on the model.", backend="postgres",
            measured="20 contracts with a small model: 19 cards, 272 of 274 values found in the text, about 24k "
                     "model tokens per contract"),
    Tunable("cards_dir", "KI_CARDS_DIR", "text", "", "server", "at once",
            "Add-on `docs-cards`: the folder of the card schemas (`<project>.toml`). Empty = `<config>/cards`.",
            "None.", backend="postgres"),
    Tunable("cards_max_chars", "KI_CARDS_MAX_CHARS", "int", "200000", "project", "at once",
            "Add-on `docs-cards`: characters of a document one prompt holds; a longer one is cut (head and "
            "tail). Cards made from the next build on.",
            "Higher: more model tokens per document.",
            minimum=2000, backend="postgres"),
    Tunable("cards_max_calls", "KI_CARDS_MAX_CALLS", "int", "200", "server", "at once",
            "Add-on `docs-cards`: model calls of one build; the rest wait for the next build. `0` = none.",
            "Higher: a longer, costlier build.",
            minimum=0, backend="postgres"),
    Tunable("cards_jobs", "KI_CARDS_JOBS", "int", "4", "server", "at once",
            "Add-on `docs-cards`: model calls side by side.",
            "Load on the model endpoint.",
            minimum=1, backend="postgres"),
    Tunable("cards_budget", "KI_CARDS_BUDGET", "int", "3000000", "server", "at once",
            "Add-on `docs-cards`: tokens (in and out) one build may spend; no new call starts past it. `0` = no "
            "limit.",
            "The cap on model spending per build.",
            minimum=0, backend="postgres"),
    Tunable("cards_attempts", "KI_CARDS_ATTEMPTS", "int", "3", "project", "at once",
            "Add-on `docs-cards`: failed tries of one document (same content, same schema) before it is left "
            "alone.",
            "Each try is a model call.",
            minimum=1, backend="postgres"),
    Tunable("cards_timeout", "KI_CARDS_TIMEOUT", "int", "300", "server", "at once",
            "Add-on `docs-cards`: seconds one model call may take.",
            "A slow model holds a build longer.",
            minimum=5, backend="postgres"),
    Tunable("cards_quote_window", "KI_CARDS_QUOTE_WINDOW", "int", "3", "project", "at once",
            "Add-on `docs-cards`: lines around the stated line where a value's quote is looked for first; else "
            "anywhere in the document.",
            "None measured.",
            minimum=0, backend="postgres"),
    Tunable("docs_scan", "KI_DOCS_SCAN", "onoff", "off", "server", "at once",
            "Add-on `docs-cards`: `on` offers the tool `docs_scan`: for a topic the cards do not name, a small model reads "
            "every candidate document and says yes, no or unsure. `off`: the tool is not offered and no pass runs; "
            "`docs_filter` still answers from the verdicts kept before.",
            "Tokens of the owner's model and minutes of waiting: about 1.3 million tokens a topic on 510 contracts.",
            backend="postgres",
            measured="one agent session on 510 English contracts: 2.8 to 6.9 million small-model tokens and 12 to 24 "
                     "minutes, against 5 minutes without; precision 0.11 to 0.15 on a broad topic",
            status="experimental", why="A pass costs 2.8 to 6.9 million small-model tokens in one agent session and 12 to 24 "
                "minutes against 5; precision was 0.11 to 0.15 on a broad topic. Nobody has shown that it pays back."),
    # docs_scan: one pass crosses the projects of its scope, so its limits are the server's
    Tunable("scan_max_candidates", "KI_SCAN_MAX_CANDIDATES", "int", "400", "server", "at once",
            "Add-on `docs-cards`, `docs_scan`: candidate documents one topic keeps (found by the most searches "
            "first); the rest are named as not judged.",
            "One model call per candidate.",
            minimum=1, backend="postgres",
            measured="measured 2026-12-22 on 510 English contracts, two topics: about 310 candidates held 0.86-0.90 "
                     "of the labelled documents"),
    Tunable("scan_max_calls", "KI_SCAN_MAX_CALLS", "int", "400", "server", "at once",
            "Add-on `docs-cards`, `docs_scan`: model calls of one pass; past it the pass stops and says how to "
            "continue.",
            "Model tokens.",
            minimum=1, backend="postgres"),
    Tunable("scan_budget", "KI_SCAN_BUDGET", "int", "1500000", "server", "at once",
            "Add-on `docs-cards`, `docs_scan`: tokens (in and out) one pass may spend; no new call starts past "
            "it. `0` = no limit.",
            "Model tokens.",
            minimum=0, backend="postgres",
            measured="measured 2026-12-22 on 510 English contracts, a small model: about 1.3 million tokens a topic "
                     "(about 4,000 a judged document)"),
    Tunable("scan_jobs", "KI_SCAN_JOBS", "int", "4", "server", "at once",
            "Add-on `docs-cards`, `docs_scan`: model calls side by side within one pass.",
            "Load on the model endpoint.",
            minimum=1, maximum=32, backend="postgres"),
    Tunable("scan_time", "KI_SCAN_TIME", "int", "1800", "server", "at once",
            "Add-on `docs-cards`, `docs_scan`: seconds one pass may run; no new call starts past it.",
            "A long pass holds model capacity.",
            minimum=10, backend="postgres",
            measured="measured 2026-12-22 on 510 English contracts: about 3 minutes a topic with 6 calls side by side"),
    Tunable("scan_vec_k", "KI_SCAN_VEC_K", "int", "300", "server", "at once",
            "Add-on `docs-cards`, `docs_scan`: nearest chunks taken per vector query (the definition and each "
            "paraphrase): the width of the candidate search. `0` = no vector leg.",
            "More candidates to judge.",
            minimum=0, maximum=20000, backend="postgres",
            measured="measured 2026-12-22 on 510 English contracts, two topics: the vector leg alone found 0.86-0.90 "
                     "of the labelled documents, the text patterns alone 0.19-0.37"),
    Tunable("scan_doc_chars", "KI_SCAN_DOC_CHARS", "int", "10000", "server", "at once",
            "Add-on `docs-cards`, `docs_scan`: characters of passages one judging prompt holds, the best "
            "passages first.",
            "Tokens per call. Too few: the clause of a long document is not shown to the model.",
            minimum=1000, backend="postgres"),
    Tunable("scan_wait", "KI_SCAN_WAIT", "int", "10", "server", "at once",
            "Add-on `docs-cards`, `docs_scan`: seconds a call waits for its pass, its own or one that runs already. "
            "Past them it answers when to call again. A value longer than a pass (600) makes one call enough.",
            "Holds the request that long: the client's and a proxy's own time limits must be longer.",
            minimum=0, maximum=1800, backend="postgres",
            measured="5 finished passes on 510 English contracts took 4 to 7 minutes; with 10 seconds, agents asked "
                     "for the progress in 129 of 134 calls a run"),
    Tunable("scan_cards", "KI_SCAN_CARDS", "onoff", "on", "server", "at once",
            "Add-on `docs-cards`, `docs_scan`: `on` compares a new topic with the checklist of the card schema first. "
            "When a check is the same thing under another name, the list comes from the cards and no pass runs "
            "(`force: true` runs it). `off`: every new topic gets a pass.",
            "One small model call for a new topic, kept with it.",
            backend="postgres",
            measured="recorded runs on 510 English contracts: 3 of 6 passes a run were for topics the cards held, about "
                     "1.2 million tokens each; there the cards' lists had F1 0.64-0.87, the passes' 0.46-0.78",
            status="experimental", why="New in 0.23.1. On 21 recorded topics one small model mapped 4 to a card check, all correctly, and "
                "sent 6 that a check covers in part to a pass. Acts only when `docs_scan` is on."),

    # --- calls that take minutes ------------------------------------------------------------------------------
    Tunable("mcp_tasks", "KI_MCP_TASKS", "onoff", "on", "server", "at once",
            "`on`: a client that declares the MCP extension `io.modelcontextprotocol/tasks` gets a task handle for a "
            "`docs_scan` that has to work, and asks for the result with `tasks/get`; no request stays open. Other "
            "clients see no difference.",
            "None for a client without the extension. With it, one short request every 5 seconds per running task.",
            backend="postgres",
            status="experimental", why="New in 0.23.1, not tried with a real client. On by default because it acts only for a client that "
                "asks for it."),
    Tunable("http_progress", "KI_HTTP_PROGRESS", "onoff", "off", "server", "at once",
            "`on`: `ki-http` answers a long call that waits more than 5 seconds as an event stream, with a progress "
            "line every 5 seconds, when the client accepts one. A proxy that closes silent requests then leaves it open.",
            "None measured, and not yet tried with a real client or proxy: off by default. A proxy in front must pass a "
            "stream.",
            status="experimental", why="New in 0.23.1, not tried with a real client or proxy."),

    Tunable("mcp_skills", "KI_MCP_SKILLS", "onoff", "on", "server", "at once",
            "`on`: the server offers its skills (how to use KI) over MCP, as `skills/list`, `skills/get` and resources.",
            "None until a client reads one.",
            status="experimental", why="Since 0.16.0 and unchanged, but no client that reads skills this way is named as "
                "tried. The switch is new in 0.23.2."),

    # --- OCR and the build ------------------------------------------------------------------------------------
    Tunable("ocr_jobs", "KI_OCR_JOBS", "int", "auto", "project", "at once",
            "Pages of one scan read side by side; the text keeps the page order. Read by the next build.",
            "Memory: at worst jobs x `KI_EXTRACT_MAX_MEM_MB`; CPU cores.",
            minimum=1, auto="half the cores, at most 4", build_tool=True,
            measured="a 34-page scan: 492 s with 1 job, 171 s with 4"),
    Tunable("embed_query_timeout", "KI_EMBED_QUERY_TIMEOUT", "number", "10", "server", "at once",
            "Seconds a docs search waits for the vector of the question. Past it the answer comes from keywords and "
            "says so. A server that is down is then left alone for 30 s: searches answer from keywords at once; one "
            "that is only slow is asked again, until three questions in a row had no answer in time. At most 4 "
            "questions are sent side by side; one that finds no place in half of this time is answered from keywords. A build "
            "waits `KI_EMBED_TIMEOUT` (60 s) per request and sends as many texts at once as the server does in 0.3 of "
            "this time, 8 at most.",
            "Too short for a model that is loaded at the first question: it answers from keywords until the model is "
            "in memory.",
            minimum=1, backend="postgres"),
    Tunable("embed_release", "KI_EMBED_RELEASE", "text", "auto", "server", "at once",
            "After a build embedded new text: `auto` restarts `ki-embed.service` to free its memory only when it "
            "runs, serves `KI_EMBED_URL` and belongs to this instance; `off` never; a unit name restarts that "
            "unit.",
            "A restart reloads the model (about 1.5 s) on the next embedding.",
            backend="postgres"),

    Tunable("tools_off", "KI_TOOLS_OFF", "text", "", "server", "at once",
            "Tools this server does not offer, by name, comma-separated: not listed, not named in the instructions, and a "
            "call is refused. With `code_grep` or `docs_grep` off, `grep` leaves that half out. `version` always stays: "
            "it is how one checks which server answers.",
            "An agent that needs the tool has to find another way."),

    # --- what the server tells an agent (also on the Settings page, bin/settings.py) ------------------------
    _admin("tools_by_content", "choice", "server", "at once",
            "`on`: the instructions and the tool list follow what the caller's projects hold; a documents-only "
            "view lists no code tools. `off`: every tool and the code text.",
            "None.",
            choices=("on", "off"),
            measured="next to other search tools, one documents project: an agent called KI in 9 of 9 runs, before in "
                     "0 of 3",
            status="experimental", why="New in 0.22.0; tried on one documents project: with it an agent used KI in 9 of 9 runs, before in 0 "
                "of 3."),
)}


@dataclass(frozen=True)
class EnvSwitch:
    """A behaviour that is switched by an env variable of its own, read outside this registry."""
    env: str
    default: str
    what: str
    status: str
    why: str


ENV_SWITCHES: tuple[EnvSwitch, ...] = (
    EnvSwitch("KI_CONTRACT_EDGES", "1", "`0` hides other projects' ends of HTTP edges from a limited caller.",
              "stable", "Since 0.16.0; not measured."),
    EnvSwitch("KI_DOC_BRIDGE", "5", "Documents read to find names for a code search in Postgres mode; `0` = none.",
              "stable", "Since 0.17.0; its own effect is not measured."),
    EnvSwitch("KI_FEEDBACK_URL", "the author's address", "`off` hides the Feedback page of `/admin`.",
              "stable", "Since before 0.16.0. It sends only what a person types and submits there."),
    EnvSwitch("KI_LOCAL_PATHS", "on", "`ki-mcp` ends an answer with the folders of the code on this machine; `off` = not.",
              "stable", "Since 0.17.0, unchanged. Added after an agent guessed a folder and failed seven reads."),
    EnvSwitch("KI_MAP", "1", "The build writes a map of the code, one page per domain; `0` = none.",
              "stable", "Since 0.17.0; its effect on answers is not measured."),
    EnvSwitch("KI_READ_TOKEN", "unset", "`ki-api`: a second key that only reads; tools that write are not offered to it.",
              "experimental", "New in 0.23.1; tried in tests only."),
    EnvSwitch("KI_REBUILD", "on", "`off`: the Rebuild button of the admin pages starts nothing.",
              "stable", "Since 0.19.0; nothing in an answer depends on it."),
    EnvSwitch("KI_RECEIPT_KEY", "unset", "A key set here adds a signed receipt to every answer; unset = none.",
              "stable", "Since 0.21.0, unchanged. It convinces the owner of the key, not a third party."),
    EnvSwitch("KI_REFRESH_FOLDERS", "on", "`ki-refresh` also builds when a folder without git changes; `off` = not.",
              "experimental", "New in 0.22.0; not measured."),
    EnvSwitch("KI_REFUSE_UNKNOWN", "1", "`0`: a question word that no document holds no longer makes an answer weak by "
              "itself (one rule of `docs_refuse`).",
              "stable", "Since before 0.16.0, unchanged since 0.17.0; its own effect is not measured."),
    EnvSwitch("KI_WARM", "1", "`0`: one process per graph or docs call instead of workers that stay loaded.",
              "stable", "Since before 0.16.0; answers are the same, only slower without it."),
)

# What the server does without being asked and has no switch for, on purpose: (what, why).
NO_SWITCH: tuple[tuple[str, str], ...] = (
    ("access", "Access checks, the limits on reading code and the audit log guard the data: no switch, by rule."),
    ("cleaning", "Secrets and invisible characters are removed from every answer: a protection, no switch."),
    ("provenance", "The sources of an answer in `_meta` are a written contract that gateways and the audit rely on."),
    ("usage log", "Counts and the log of calls are part of the trail. The alert on many files is a number: "
                  "`code_files_alert_per_hour = off`."),
)

# The Tunable fields a profile file may hold besides setting keys.
PROFILE_META = ("description",)

# Values that win over every layer, for this process only: bench/tune_eval.py sets them in the process that
# measures one variant. Empty in a server and in a build.
OVERRIDE: dict[str, str] = {}


# ---------------------------------------------------------------------------------------------------- values
def _int(t: Tunable, raw: str) -> int | None:
    try:
        n = int(str(raw).strip())
    except ValueError:
        return None
    return n


def _float(raw: str) -> float | None:
    try:
        n = float(str(raw).strip())
    except ValueError:
        return None
    return n if math.isfinite(n) else None


OFF_WORDS = ("off", "0", "false", "no")
ON_WORDS = ("on", "1", "true", "yes")


def _num_text(n: float) -> str:
    return f"{n:g}"


def check_value(t: Tunable, raw) -> str:
    """A value from a profile or a project: normalised, or TuningError with the allowed values."""
    if isinstance(raw, bool):
        raw = ("on" if raw else "off") if t.kind == "onoff" else ("1" if raw else "0")
    value = str(raw).strip()
    if t.kind == "choice" or t.kind == "switch":
        value = value.lower()
        if value in (t.choices or ("0", "1")):
            return value
        raise TuningError(f"`{t.key}` = {raw!r}: use one of {', '.join(t.choices or ('0', '1'))}")
    if t.kind == "onoff":
        value = value.lower()
        if value in ON_WORDS or value in OFF_WORDS:
            return "on" if value in ON_WORDS else "off"
        raise TuningError(f"`{t.key}` = {raw!r}: use on or off")
    if t.kind == "int":
        if t.auto and value.lower() == "auto":
            return "auto"
        n = _int(t, value)
        if n is not None and n == 0 and t.zero:
            return "0"
        if n is None or (t.minimum is not None and n < t.minimum) or (t.maximum is not None and n > t.maximum):
            raise TuningError(f"`{t.key}` = {raw!r}: {t.allowed()}")
        return str(n)
    if t.kind == "number":
        n = _float(value)
        if n is None or n < (t.minimum or 0) or (t.maximum is not None and n > t.maximum):
            raise TuningError(f"`{t.key}` = {raw!r}: {t.allowed()}")
        return _num_text(n)
    if t.kind == "langs":
        if LANGS_RE.fullmatch(value):
            return value
        raise TuningError(f"`{t.key}` = {raw!r}: tesseract languages joined by '+', e.g. lav+eng")
    return value


def coerce(t: Tunable, raw: str) -> str:
    """A server value (env variable, settings.json): read as the code read the env variable before the
    registry, so a server without profiles behaves as before. Never fails."""
    value = str(raw).strip()
    if t.kind == "choice":
        value = value.lower()
        return value if value in t.choices else t.default
    if t.kind == "switch":
        return "0" if value == "0" else "1"     # before: only "0" switched it off
    if t.kind == "onoff":
        word = value.lower()      # any other word: the default, so a slip never switches on what is off by default
        return "on" if word in ON_WORDS else "off" if word in OFF_WORDS else t.default
    if t.kind == "int":
        if t.auto and value.lower() == "auto":
            return "auto"
        n = _int(t, value)
        if n is None:
            return t.default
        if t.zero and n == 0:
            return "0"
        if t.minimum is not None and n < t.minimum:
            if t.below == "default":
                return t.default
            n = t.minimum
        if t.maximum is not None:
            n = min(t.maximum, n)
        return str(n)
    if t.kind == "number":
        n = _float(value)
        if n is None:
            return t.default
        if t.minimum is None:          # no lower limit: a negative value reads as the default
            return t.default if n < 0 else _num_text(n)
        n = max(t.minimum, n)
        if t.maximum is not None:
            n = min(t.maximum, n)
        return _num_text(n)
    return value


# ---------------------------------------------------------------------------------------------------- files
_lock = threading.Lock()
_cache: dict = {}


def reset() -> None:
    """Forget the parsed files (tests write them faster than an mtime moves)."""
    with _lock:
        _cache.clear()


def _stamp(path: str) -> tuple:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return (0, 0, 0)


def _toml(path: str) -> tuple[dict, str | None]:
    """(data, error) of a TOML file, parsed once per change. A missing file is ({}, None)."""
    stamp = _stamp(path)
    with _lock:
        hit = _cache.get(("toml", path))
        if hit and hit[0] == stamp:
            return hit[1], hit[2]
    data, err = {}, None
    if stamp != (0, 0, 0):
        try:
            with open(path, "rb") as f:
                data = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError) as e:
            data, err = {}, f"{path}: {e}"
    with _lock:
        _cache[("toml", path)] = (stamp, data, err)
    return data, err


def own_profiles_file() -> str:
    return str(paths.config_file("profiles.toml"))


def projects_file() -> str:
    return str(paths.config_file("ki.projects.toml"))


def _load_profiles(path: str, source: str, errors: list[str]) -> dict[str, dict]:
    data, err = _toml(path)
    if err:
        errors.append(err)
        return {}
    out = {}
    table = data.get("profile", {})
    if not isinstance(table, dict):
        errors.append(f"{path}: use [profile.<name>] tables")
        return {}
    for name, body in table.items():
        if not isinstance(body, dict):
            errors.append(f"{path}: profile {name!r}: not a table")
            continue
        values, bad = {}, False
        for key, raw in body.items():
            if key in PROFILE_META:
                continue
            t = REGISTRY.get(key)
            if t is None:
                errors.append(f"{path}: profile {name!r}: unknown setting `{key}` "
                              f"(known: {', '.join(k for k, v in REGISTRY.items() if v.scope == 'project')})")
                bad = True
                continue
            if t.scope != "project":
                errors.append(f"{path}: profile {name!r}: `{key}` is a server setting; set it with {t.env}")
                bad = True
                continue
            try:
                values[key] = check_value(t, raw)
            except TuningError as e:
                errors.append(f"{path}: profile {name!r}: {e}")
                bad = True
        out[name] = {"values": values, "description": str(body.get("description", "")).strip(),
                     "source": source, "bad": bad}
    return out


def profiles(strict: bool = False) -> dict[str, dict]:
    """name -> {"values", "description", "source": shipped | own}. strict: raise on the first error."""
    errors: list[str] = []
    found = _load_profiles(SHIPPED_PROFILES, "shipped", errors)
    found.update(_load_profiles(own_profiles_file(), "own", errors))
    if strict and errors:
        raise TuningError(errors[0])
    return found


def _blocks() -> tuple[dict[str, dict], str | None]:
    """name -> the [[project]] table of ki.projects.toml (hand-written ones; synced projects have none)."""
    data, err = _toml(projects_file())
    found = data.get("project", [])
    out = {}
    if isinstance(found, list):
        for b in found:
            if isinstance(b, dict) and isinstance(b.get("name"), str):
                out.setdefault(b["name"], b)
    return out, err


def _project_layers(project: str | None) -> tuple[dict[str, str], str | None, dict[str, str]]:
    """(the project's own checked values, its profile name, the profile's values). Bad values are left out."""
    if not project:
        return {}, None, {}
    block = _blocks()[0].get(project)
    if not block:
        return {}, None, {}
    own = {}
    raw = block.get("settings", {})
    if isinstance(raw, dict):
        for key, v in raw.items():
            t = REGISTRY.get(key)
            if t is None or t.scope != "project":
                continue
            try:
                own[key] = check_value(t, v)
            except TuningError:
                continue
    name = block.get("profile")
    prof = profiles().get(name) if isinstance(name, str) else None
    return own, (name if prof else None), (prof["values"] if prof else {})


def problems() -> list[str]:
    """Every error of ki.projects.toml's profile and settings keys and of the profile files."""
    errors: list[str] = []
    found = _load_profiles(SHIPPED_PROFILES, "shipped", errors)
    found.update(_load_profiles(own_profiles_file(), "own", errors))
    blocks, err = _blocks()
    if err:
        return errors   # bin/ki reports a broken project file itself
    cfg = projects_file()
    for name, block in blocks.items():
        prof = block.get("profile")
        if prof is not None and (not isinstance(prof, str) or prof not in found):
            errors.append(f"{cfg}: project {name!r}: unknown profile {prof!r} "
                          f"(known: {', '.join(sorted(found))})")
        raw = block.get("settings")
        if raw is None:
            continue
        if not isinstance(raw, dict):
            errors.append(f"{cfg}: project {name!r}: `settings` must be a table ([project.settings])")
            continue
        for key, v in raw.items():
            t = REGISTRY.get(key)
            if t is None:
                errors.append(f"{cfg}: project {name!r}: unknown setting `{key}` in [project.settings]")
            elif t.scope != "project":
                errors.append(f"{cfg}: project {name!r}: `{key}` is a server setting; set it with {t.env}")
            else:
                try:
                    check_value(t, v)
                except TuningError as e:
                    errors.append(f"{cfg}: project {name!r}: {e}")
    return errors


def tools_off() -> frozenset:
    """The names of the setting `tools_off`, without `version` (it always answers)."""
    return frozenset(n.strip() for n in value("tools_off").split(",") if n.strip()) - {"version"}


def server_problems() -> list[str]:
    """Mistakes in a server setting. Apart from `problems`: they stop no build and no server start."""
    names = {n.strip() for n in value("tools_off").split(",") if n.strip()}
    if not names:
        return []
    try:
        import ki_core  # noqa: PLC0415
        import plugins  # noqa: PLC0415
        known = set(ki_core.TOOLS_BY_NAME) | {"usage"} | plugins.tool_names()
    except Exception as e:  # noqa: BLE001 — a check never stops what asks for it
        return [f"KI_TOOLS_OFF (tools_off): the names were not checked: {e}"]
    out = [f"KI_TOOLS_OFF (tools_off): no tool is named {n!r}" for n in sorted(names - known)]
    if "version" in names:
        out.append("KI_TOOLS_OFF (tools_off): `version` stays on: it is how one checks which server answers")
    return out


def warn_server(say) -> None:
    """One warning line per mistake, at the start of a server."""
    for line in server_problems():
        say(f"warning: {line}")


# ---------------------------------------------------------------------------------------------------- resolve
def _server(t: Tunable) -> tuple[str, str]:
    if t.admin:          # bin/settings.py owns these: env, then its file or table, its reading of a bad value
        where, env = admin_settings.source(t.key)
        val = admin_settings.get(t.key)
        return val, (f"env {env}" if where == "env" else "settings.json" if where == "file" else "default")
    raw = os.environ.get(t.env, "")
    if raw.strip():
        return coerce(t, raw), f"env {t.env}"
    try:
        values = admin_settings._file_values()   # settings.json, or the settings table in Postgres mode
    except Exception:  # noqa: BLE001 — a server value that cannot be read: the default answers
        values = {}
    if t.key in values and str(values[t.key]).strip():
        return coerce(t, values[t.key]), "settings.json"
    return t.default, "default"


def resolve(key: str, project: str | None = None) -> tuple[str, str]:
    """-> (value, source). Source: `project`, `profile <name>`, `env KI_...`, `settings.json`, `default`."""
    t = REGISTRY[key]
    if key in OVERRIDE:
        return OVERRIDE[key], "override"
    if t.scope == "project" and project:
        own, prof_name, prof = _project_layers(project)
        if key in own:
            return own[key], "project"
        if key in prof:
            return prof[key], f"profile {prof_name}"
    return _server(t)


def value(key: str, project: str | None = None) -> str:
    return resolve(key, project)[0]


def value_for(key: str, projects) -> str:
    """The value for a call over several projects: theirs when they all agree, else the server value."""
    if key in OVERRIDE:
        return OVERRIDE[key]
    found = {value(key, p) for p in projects or ()}
    return found.pop() if len(found) == 1 else _server(REGISTRY[key])[0]


def project_of_collection(name: str) -> str | None:
    """`ki-<project>` and `ki_contracts-<project>` (KI_COLLECTION) -> the project; anything else None."""
    pre = os.environ.get("KI_COLLECTION", "ki")
    for head in (f"{pre}_contracts-", f"{pre}-"):
        if name.startswith(head) and len(name) > len(head):
            return name[len(head):]
    return None


def projects_of(collections) -> list[str]:
    return [p for p in (project_of_collection(c) for c in collections or ()) if p]


# ---------------------------------------------------------------------------------------------------- build
def build_keys() -> list[str]:
    """The settings a build is made with (its signature): a change needs a rebuild."""
    return [k for k, t in REGISTRY.items() if t.applies == "rebuild" and t.scope == "project"]


def build_env(project: str) -> dict[str, str]:
    """env variable -> value of every build-time setting of the project (what bin/ki hands its tools), and of
    the project settings a build tool reads without needing a rebuild (`ocr_jobs`)."""
    keys = build_keys() + [k for k, t in REGISTRY.items() if t.build_tool and t.scope == "project"]
    return {REGISTRY[k].env: value(k, project) for k in keys}


def signature(project: str) -> dict[str, list[str]]:
    """key -> [value, source] of every build-time setting of the project."""
    return {k: list(resolve(k, project)) for k in build_keys()}


def _sig_file() -> str:
    return os.path.join(str(paths.data_home()), "cache", "build-settings.json")


SIG_TTL = 10.0   # seconds an answering process trusts the stored signatures it read


def stored(project: str, fresh: bool = False) -> dict | None:
    """The signature the last build stored for the project; None when it stored none (an older build)."""
    if ki_env.pg_configured():
        key = ("pg-sig", project)
        with _lock:
            hit = _cache.get(key)
        if hit and not fresh and time.monotonic() - hit[0] < SIG_TTL:
            return hit[1]
        try:
            import pg_state  # noqa: PLC0415
            raw = pg_state.kv_get(f"build_settings:{project}")
        except Exception:  # noqa: BLE001 — the database is down: no claim either way
            return None
        sig = json.loads(raw) if raw else None
        with _lock:
            _cache[key] = (time.monotonic(), sig)
        return sig
    data, _err = _json(_sig_file())
    sig = data.get(project)
    return sig if isinstance(sig, dict) else None


def _json(path: str) -> tuple[dict, str | None]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return (data if isinstance(data, dict) else {}), None
    except (OSError, ValueError) as e:
        return {}, str(e)


def mark_built(projects) -> None:
    """Store the build signature of these projects (the end of a docs build)."""
    sigs = {p: signature(p) for p in projects}
    if ki_env.pg_configured():
        import pg_state  # noqa: PLC0415
        for p, sig in sigs.items():
            pg_state.kv_set(f"build_settings:{p}", json.dumps(sig, sort_keys=True))
        with _lock:
            for p in sigs:
                _cache.pop(("pg-sig", p), None)
        return
    path = _sig_file()
    data, _err = _json(path)
    data.update(sigs)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


def changed(project: str, fresh: bool = False) -> list[tuple[str, str, str]]:
    """[(key, value at the last build, value now)] of the build-time settings that changed. Nothing when
    the last build stored no signature (a build before this module)."""
    old = stored(project, fresh)
    if not old:
        return []
    out = []
    for key, (now, _src) in signature(project).items():
        was = old.get(key)
        if was and was[0] != now:
            out.append((key, was[0], now))
    return out


def _stale(project: str) -> list[tuple[str, str, str]]:
    """The changes an answering process can be sure of: those of a project or profile value. A server
    value may differ between the server's env and the build's env, so it is left to the build."""
    old = stored(project)
    if not old:
        return []
    out = []
    for key, (now, src) in signature(project).items():
        was = old.get(key)
        if not was or was[0] == now:
            continue
        if src == "project" or src.startswith("profile") or was[1] == "project" or str(was[1]).startswith("profile"):
            out.append((key, was[0], now))
    return out


def stale_note(collections) -> str:
    """A line for the head of a docs answer when a searched project needs a rebuild; '' otherwise.
    `collections` empty = every project. Never raises. The setting `rebuild_note` switches it off."""
    try:
        if value("rebuild_note") != "on":
            return ""
        projects = projects_of(collections) if collections else sorted(_blocks()[0])
        parts = []
        for p in sorted(set(projects)):
            ch = _stale(p)
            if ch:
                parts.append(f"{p} (" + ", ".join(f"{k}: {a} -> {b}" for k, a, b in ch) + ")")
        if not parts:
            return ""
        return ("[rebuild needed: build settings changed since the last build of " + "; ".join(parts)
                + ". These answers come from the old index until `ki update` runs]\n\n")
    except Exception:  # noqa: BLE001 — a note is an extra, never a reason to fail the answer
        return ""


# ---------------------------------------------------------------------------------------------------- show, doc
def show(project: str | None = None) -> str:
    rows = [("setting", "value", "source", "scope", "applies", "env", "status")]
    for key, t in REGISTRY.items():
        val, src = resolve(key, project)
        trial = "experimental" if t.status == "experimental" and is_on(t, val) else ""
        rows.append((key, shown(t, val), src, t.scope, t.applies, t.env, trial))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]
    head = f"project {project}" if project else "server (no project)"
    if project:
        _own, prof, _vals = _project_layers(project)
        head += f", profile {prof}" if prof else ", no profile"
    return head + "\n" + "\n".join(lines) + "\n"


def is_on(t: Tunable, val: str) -> bool:
    """Does this value switch the behaviour on? For a choice without `on`: its default is the one meant."""
    return val == ("on" if t.kind == "onoff" or "on" in t.choices else "1" if t.kind == "switch" else t.default)


def shown(t: Tunable, val: str) -> str:
    """A value as `show` and `get` print it: a secret only says whether it is set."""
    if t.secret:
        return "(set)" if val else "(not set)"
    return val if val != "" else "(empty)"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def doc_table() -> str:
    """The settings table of docs/tuning.md, made from REGISTRY."""
    lines = ["| Setting | Env variable | Default | Status | Allowed | Scope | A change | What it changes | What it costs "
             "| Measured |", "|---|---|---|---|---|---|---|---|---|---|"]
    for key, t in REGISTRY.items():
        applies = {"rebuild": "needs a rebuild", "at once": "applies at once",
                   "restart": "needs a server restart"}[t.applies]
        where = "" if t.backend == "both" else f" ({'Postgres' if t.backend == 'postgres' else 'qmd'} only)"
        default = f"`{t.default}`" if t.default else "empty"
        lines.append(f"| `{key}` | `{t.env}` | {default} | {t.status or '—'} | {t.allowed()} | {t.scope} | {applies} "
                     f"| {_cell(t.what)}{where} | {_cell(t.cost)} | {_cell(t.measured)} |")
    return "\n".join(lines) + "\n"


def profile_table() -> str:
    """The profiles table of docs/tuning.md, made from bin/profiles.toml (shipped profiles only)."""
    errors: list[str] = []
    shipped = _load_profiles(SHIPPED_PROFILES, "shipped", errors)
    lines = ["| Profile | For | Values it sets |", "|---|---|---|"]
    for name, p in shipped.items():
        vals = ", ".join(f"`{k} = {v}`" for k, v in p["values"].items()) or "none: the defaults"
        lines.append(f"| `{name}` | {_cell(p['description'])} | {vals} |")
    return "\n".join(lines) + "\n"


def switches_table() -> str:
    """The section "Switches" of docs/tuning.md: every switch and every add-on with its status and the reason."""
    import addons  # noqa: PLC0415
    head = ["| {} | Default | Status | Why |", "|---|---|---|---|"]
    lines = ["### Settings", "", head[0].format("Setting"), head[1]]
    lines += [f"| `{k}` | `{t.default}` | {t.status} | {_cell(t.why)} |" for k, t in REGISTRY.items() if t.status]
    lines += ["", "### Switches that are an env variable only", "",
              "| Variable | Default | What it switches | Status | Why |", "|---|---|---|---|---|"]
    lines += [f"| `{s.env}` | {s.default if ' ' in s.default or s.default == 'unset' else f'`{s.default}`'} | {_cell(s.what)} "
              f"| {s.status} | {_cell(s.why)} |" for s in ENV_SWITCHES]
    lines += ["", "### Add-ons (`ki addon on` / `ki addon off`)", "", head[0].format("Add-on"), head[1]]
    lines += [f"| `{n}` | off | {st} | {_cell(why)} |" for n, (st, why) in addons.statuses().items()]
    lines += ["", "### Without a switch", "", *(f"- {why}" for _name, why in NO_SWITCH)]
    return "\n".join(lines) + "\n"


def _replace(text: str, name: str, block: str) -> str:
    pat = re.compile(rf"(<!-- {name}-table:start[^>]*-->\n)(.*?)(<!-- {name}-table:end -->)", re.S)
    if not pat.search(text):
        raise TuningError(f"no <!-- {name}-table:start --> ... <!-- {name}-table:end --> markers")
    return pat.sub(lambda m: m.group(1) + block + m.group(3), text, count=1)


def write_doc(path: str) -> bool:
    """Replace the generated tables of `path` -> True when the file changed."""
    with open(path, encoding="utf-8") as f:
        text = f.read()
    new = _replace(_replace(text, "settings", doc_table()), "profiles", profile_table())
    if "<!-- switches-table:start" in new:
        new = _replace(new, "switches", switches_table())
    if new == text:
        return False
    with open(path, "w", encoding="utf-8") as f:
        f.write(new)
    return True


def main(argv: list[str]) -> int:
    cmd, rest = (argv[0], argv[1:]) if argv else ("show", [])
    if cmd == "show" and len(rest) <= 1:
        sys.stdout.write(show(rest[0] if rest else None))
        for e in problems() + server_problems():
            print(f"warning: {e}", file=sys.stderr)
        return 0
    if cmd == "get" and 1 <= len(rest) <= 2:
        if rest[0] not in REGISTRY:
            print(f"unknown setting {rest[0]!r} (known: {', '.join(REGISTRY)})", file=sys.stderr)
            return 2
        print(shown(REGISTRY[rest[0]], value(rest[0], rest[1] if len(rest) > 1 else None)))
        return 0
    if cmd == "check" and not rest:
        bad = problems() + server_problems()
        for e in bad:
            print(f"error: {e}", file=sys.stderr)
        return 1 if bad else 0
    if cmd == "env" and len(rest) == 1:
        for k, v in build_env(rest[0]).items():
            print(f"{k}={v}")
        return 0
    if cmd == "changed":
        for p in rest:
            for key, a, b in changed(p, fresh=True):
                print(f"  [{p}] {key} changed since the last build: {a} -> {b} ({REGISTRY[key].env}); "
                      "its documents are built again")
        return 0
    if cmd == "mark-built":
        mark_built(rest)
        return 0
    if cmd == "doc":
        if rest[:1] == ["--write"] and len(rest) == 2:
            print("updated" if write_doc(rest[1]) else "up to date", rest[1])
            return 0
        if not rest:
            sys.stdout.write(doc_table() + "\n" + switches_table() + "\n" + profile_table())
            return 0
    if cmd == "measure":
        os.execv(sys.executable, [sys.executable, os.path.join(HERE, "tune_eval.py"), *rest])
    if cmd == "profiles" and not rest:
        for name, p in profiles().items():
            vals = ", ".join(f"{k}={v}" for k, v in p["values"].items()) or "(the defaults)"
            print(f"{name:<10} {p['source']:<7} {vals}   {p['description']}")
        return 0
    print(__doc__.split("CLI (`ki settings ...`):", 1)[1].rstrip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
