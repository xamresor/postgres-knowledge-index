#!/usr/bin/env python3
"""The tool `docs_scan` of the add-on `docs-cards` (Knowledge Index, BSL 1.1): every document that has a
topic no card schema names, checked one document at a time by the owner's model. Postgres only.

Why this module exists
----------------------
A question "find every contract with a most favoured nation clause" over a few hundred documents, when the
topic is not a field of the cards: on a 510-contract bench every search method stayed at recall 0.33 or
below. Two thirds to three quarters of the misses were contracts no search of the agent ever returned (the
clause says "no other sponsor shall receive any benefit of greater value", not "most favored"); a single
regex reached 0.61 for one topic and 74 candidates to read for the other; the agent stopped after one to
three searches. This tool does the whole pass for the agent:

  1. **Expansion.** One cheap model call per project writes paraphrases of the definition, in the documents'
     own style, and regular expressions for other wordings. It sees titles of that project only, and searches
     only that project. Its output is shown in the answer, to callers who may see the project.
  2. **Candidates, wide on purpose.** Vector search over the chunks with a large k (KI_SCAN_VEC_K) for the
     definition and each paraphrase; `docs_grep` with the caller's hints and the model's patterns; or every
     document (`all_documents`). Each candidate keeps which search found it (`legs`), so a pass can be
     measured per leg.
  3. **Judging.** The model reads the found passages of ONE document (the matched lines with some lines
     around them, numbered as in the document; the whole document only in `all_documents` mode) and says
     yes / no / unsure with a line and a verbatim quote. A script looks the quote up in the text
     (cards_build.Text). A "yes" whose quote is not there stays a "yes", marked unverified, and is not
     counted as confirmed.
  4. **The result is kept** (bin/pg_migrations/025_doc_topics.sql): the topic, its definition, the
     expansion, and per document the verdict with the content hash it was made from. The same topic asked
     again is answered from the tables, without a model call. A document whose content hash changed, or a
     new document, is judged at the next call; `docs_filter` can combine the topic with card fields
     (`{"topic": name}`).

A pass takes minutes. The call starts it in a thread of the server and waits KI_SCAN_WAIT seconds for its
end; then it answers with the result, or with how far the pass is and when to call again. The same call
again waits for the running pass in the same way. (With a wait of 10 seconds an agent asked for the
progress up to 219 times in one session, each time a turn of its own: hence a wait that can be longer than
a pass.) A topic has one running pass in a project at a time: the verdicts are kept per topic, and a pass over
other documents would drop the candidates of the first. A call for such a pass waits for the first one, or
says to call again. The pass beats its row in
doc_scan_jobs; a running pass whose beat stopped (the server restarted) reads as `lost`, and the answer
says how to start it again. Verdicts are stored one by one, so a new pass goes on where the old one ended.

A topic the index cards already hold gets no pass: cards_cover.py compares a new topic with the items of the card
schema, and the list comes from the cards, in the same form. `force: true` runs the pass all the same.

A client that takes MCP tasks (bin/mcp_tasks.py) does not wait: its call stores a handle in the column `tasks` of
the pass's row (026_scan_tasks.sql) and ends. Any server on this database answers for the handle; the result is
written from the kept verdicts when it is asked for.

Every limit is a setting, read through one function below; a limit that stops a pass is named in the
answer, with the count of candidates left and how to go on (`continue: true`). `dry_run: true` stops after
the candidates and answers their count and an estimate of the tokens.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import cards_build  # noqa: E402  (puts bin/ on the path through cards_schema)
import cards_cover  # noqa: E402


# ============================================================================ settings (one function each)
def _int(name: str, default: int, low: int = 0, high: int | None = None) -> int:
    """A server setting of bin/tuning.py (registry, `ki settings show`); the env variable works as before."""
    import tuning  # noqa: PLC0415
    try:
        v = int(tuning.value(name[3:].lower()))
    except (ValueError, KeyError):
        v = default
    v = max(low, v)
    return min(high, v) if high is not None else v


def enabled() -> bool:
    """The setting `docs_scan`. Off: no pass starts, and a running one asks the model nothing more."""
    import tuning  # noqa: PLC0415
    return tuning.value("docs_scan") == "on"


def max_candidates() -> int:
    """KI_SCAN_MAX_CANDIDATES: candidate documents one topic keeps (the best by how many searches found
    them, then by vector distance). Those past it are named in the answer as not judged."""
    return _int("KI_SCAN_MAX_CANDIDATES", 400, 1)


def max_calls() -> int:
    """KI_SCAN_MAX_CALLS: model calls of one pass (the expansion and one per judged document)."""
    return _int("KI_SCAN_MAX_CALLS", 400, 1)


def budget() -> int:
    """KI_SCAN_BUDGET: tokens (in + out) one pass may spend; no new call starts past it. 0 = no limit."""
    return _int("KI_SCAN_BUDGET", 1_500_000)


def jobs() -> int:
    """KI_SCAN_JOBS: model calls side by side within one pass."""
    return _int("KI_SCAN_JOBS", 4, 1, 32)


def time_limit() -> int:
    """KI_SCAN_TIME: seconds one pass may run; no new call starts past it."""
    return _int("KI_SCAN_TIME", 1800, 10)


def vec_k() -> int:
    """KI_SCAN_VEC_K: nearest chunks taken per vector query (the definition and each paraphrase)."""
    return _int("KI_SCAN_VEC_K", 300, 0, 20_000)


def doc_chars() -> int:
    """KI_SCAN_DOC_CHARS: characters of passages one judging prompt holds (the best passages first)."""
    return _int("KI_SCAN_DOC_CHARS", 10_000, 1_000)


def wait_seconds() -> int:
    """KI_SCAN_WAIT: seconds a call waits for its pass (its own, or one that runs already) before it answers
    when to call again. Set longer than a pass takes, one call gives the result."""
    return _int("KI_SCAN_WAIT", 10, 0, 1800)


PARAPHRASES = 5          # paraphrases the expansion asks for
PATTERNS = 8             # regular expressions the expansion may propose
BEFORE, AFTER = 3, 6     # lines shown around a matching line
CHUNKS_PER_DOC = 8       # chunks of one candidate shown, the nearest to any query first
LINE_CHARS = 1500        # characters of one line in a prompt
QUOTE_CHARS = 400
LOST_AFTER = 120         # seconds without a beat: a running pass is lost
BEAT = 5                 # seconds between beats
LIST_MAX = 300           # documents named per group in an answer
TITLES = 8               # document titles shown to the expansion (their language and kind)
PROMPT_VERSION = "3"     # part of the topic fingerprint: a new prompt judges again
POLL = 1.0               # seconds between looks at a pass a call waits for
AGAIN = (15, 600)        # the least and the most seconds an answer says to wait before the one call again
AGAIN_START = 120        # ... while the pass has judged too little to tell
LEAD_BRIEF = ("`verified at line N`: the server found the quote in the document text at line N, so no docs_get is "
              "needed to check it. Whether it meets your question is yours to say from the quote: drop those that do "
              "not. `unverified` and unsure ones: read the document first.")
LEAD = "A verdict is the model's reading of the passages: confirm it in the document (docs_get) before you state it."


class ScanError(ValueError):
    pass


# ============================================================================ prompts
SYSTEM = ("You check documents for one topic. You answer with ONE JSON object and nothing else: no text "
          "before or after it, no code fences.")

EXPAND = """A search must find EVERY document of a collection that has the following.

Topic: {name}
Definition: {definition}
{hints}Some titles of the documents: {titles}

Write:
- "paraphrases": {n} sentences, each one a different way the documents themselves may word such a provision,
  in their own style and language. Vary the words: each paraphrase should share few words with the others.
- "patterns": up to {m} regular expressions (ripgrep syntax, matched case-insensitively against one line of
  text) that find such provisions in other wordings than the obvious one. Documents vary the key nouns and verbs
  (synonyms, other forms): cover them with alternations such as (a|b|c). Prefer 2-5 words joined by \\s+ or
  by .{{0,40}}; no pattern should match nearly every document of this kind.

Answer with one JSON object: {{"paraphrases": ["..."], "patterns": ["..."]}}"""

JUDGE = """Topic: {name}
Definition: {definition}

Below are {what} of the document {path}. Each line starts with its line number and ": ".
"[...]" marks lines left out.

Does the document contain a provision that matches the definition? Judge by meaning, not by words. A
provision counts when it is a case of the definition, even a narrow one: it may cover only part of what the
definition names, use quite other words, or sit inside a longer clause about something else.
A provision that only touches the same subject is not enough: it must itself state what the definition
asks for. First find the words that do so; if there are none, the answer is no.
Answer with one JSON object:
{{"verdict": "yes" | "no" | "unsure", "line": <line number>, "quote": "<words copied from that line>", "reason": "<at most 20 words>"}}
- yes: a passage states such a provision. "quote": at most 40 words of it, copied exactly.
- no: no passage does. Leave "line" and "quote" out.
- unsure: only when a passage that may match is cut off or garbled, so you cannot read it. Quote it.
Copy the quote exactly: no paraphrase, no "..." inside, no line numbers.

PASSAGES
{text}"""


def parse_json(text: str) -> dict:
    s = (text or "").strip()
    start = s.find("{")
    if start < 0:
        raise ValueError("the answer holds no JSON object")
    try:
        data, _end = json.JSONDecoder().raw_decode(s, start)
    except ValueError as e:
        raise ValueError(f"the answer holds no valid JSON object: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("the answer is not a JSON object")
    return data


def slug(topic: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (topic or "").strip().lower()).strip("_")[:48]
    if not s or not s[0].isalpha():
        raise ScanError("`topic` needs a short name that starts with a letter, e.g. 'most favored nation'")
    return s


def fingerprint(definition: str) -> str:
    return hashlib.sha256(f"{PROMPT_VERSION}\n{definition.strip()}".encode()).hexdigest()[:16]


# ============================================================================ the documents
class Scope:
    """The documents of one call: projects, glob, access, and their texts."""

    def __init__(self, core, projects: list[str], glob: str, allowed, all_docs: bool, asked: str = ""):
        self.asked = asked or glob            # the glob, folder or document name as the caller wrote it
        self.core, self.projects, self.glob, self.allowed, self.all_docs = core, projects, glob, allowed, all_docs
        self.colls = {f"{core.COLLECTION}-{p}": p for p in projects}
        self.key = json.dumps({"projects": projects, "glob": glob, "all": all_docs}, sort_keys=True)

    def docs(self, db) -> dict[int, dict]:
        import access
        out = {}
        for i, coll, path, title, h in db.execute(
                "SELECT id, collection, path, title, hash FROM doc_documents WHERE active AND collection = ANY(%s) "
                "ORDER BY collection, path", (sorted(self.colls),)).fetchall():
            uri = f"qmd://{coll}/{path}"
            if self.allowed is not None and not access.doc_allowed(uri, self.allowed):
                continue
            out[i] = {"id": i, "coll": coll, "path": path, "title": title, "hash": h, "uri": uri,
                      "project": self.colls[coll]}
        if self.glob:
            import doc_names
            out = {d["id"]: d for d in doc_names.narrow(list(out.values()), self.glob, self.asked)}
        return out


def fp_of(docs: dict[int, dict]) -> str:
    h = hashlib.sha256()
    for d in sorted(docs.values(), key=lambda d: (d["coll"], d["path"])):
        h.update(f"{d['coll']}/{d['path']}:{d['hash']}\n".encode())
    return h.hexdigest()[:16]


class Texts:
    """The text of a document as docs_grep reads it: the stored text of `docs-text`, else the staged file
    of the build when its hash still matches, else the file on this server (a PDF by its text layer)."""

    def __init__(self, db, core):
        self.db, self.core = db, core
        self._staged: dict[str, dict] = {}
        self._cache: dict[int, str | None] = {}

    def get(self, d: dict) -> str | None:
        if d["id"] in self._cache:
            return self._cache[d["id"]]
        text = self._read(d)
        if len(self._cache) > 64:
            self._cache.clear()
        self._cache[d["id"]] = text
        return text

    def _read(self, d: dict) -> str | None:
        import pg_docs
        if pg_docs.keep_text():
            row = self.db.execute("SELECT doc FROM doc_content WHERE hash = %s", (d["hash"],)).fetchone()
            if row and row[0]:
                return row[0]
        if d["coll"] not in self._staged:
            row = self.db.execute("SELECT path FROM doc_collections WHERE name = %s", (d["coll"],)).fetchone()
            self._staged[d["coll"]] = pg_docs.read_collection(row[0]) if row and row[0] else {}
        f = self._staged[d["coll"]].get(d["path"])
        if f and f["hash"] == d["hash"]:
            return f["content"]
        path = self.core._doc_file(d["coll"], d["path"])
        if not path:
            return None
        if path.lower().endswith(self.core._DOCS_EXTRACTED):
            import docs_grep as dg
            text, _why = dg.text_layer(path, time.monotonic() + 60)
            return text
        try:
            with open(path, encoding="utf-8", errors="replace", newline="") as fh:
                return fh.read()
        except OSError:
            return None


def _line_starts(text: str) -> list[int]:
    """Start offset (UTF-16 units, as the chunk positions count) of each line."""
    import pg_docs
    u = pg_docs.to_units(text)
    starts, at = [0], u.find("\n")
    while at >= 0:
        starts.append(at + 1)
        at = u.find("\n", at + 1)
    return starts


def _line_of(starts: list[int], pos: int) -> int:
    import bisect
    return max(1, bisect.bisect_right(starts, pos))


# ============================================================================ candidates
def vector_leg(db, emb, queries: list[str], docs: dict[int, dict], k: int, log) -> tuple[dict[int, dict], list]:
    """(doc id -> {"legs": {vec0, ..}, "sim": best similarity, "chunks": [(similarity, hash, pos)]}, the
    query vectors as SQL literals)."""
    import pg_docs
    import vector_key
    out: dict[int, dict] = {}
    if not queries or k <= 0:
        return out, []
    if emb is None:
        log("no embedding endpoint: the vector search is skipped")
        return out, []
    if not db.execute("SELECT 1 FROM doc_chunks WHERE model = %s LIMIT 1", (emb.model,)).fetchone():
        log(f"no vectors of model {emb.model}: the vector search is skipped")
        return out, []
    vector_key.check(pg_docs.stored_key_fp(db))
    vectors = [vector_key.rotate(v) for v in emb.embed_queries(queries, background=True)]
    by_hash: dict[str, list[int]] = {}
    for i, d in docs.items():
        by_hash.setdefault(d["hash"], []).append(i)
    colls = sorted({d["coll"] for d in docs.values()})
    lits = ["[" + ",".join(repr(float(x)) for x in v) + "]" for v in vectors]
    for qi, lit in enumerate(lits):
        with db.transaction():
            pg_docs.arm_vectors(db)
            rows = db.execute(
                "SELECT c.hash, c.pos, c.embedding <=> %s::vector AS dist FROM doc_chunks c WHERE c.model = %s AND "
                "c.hash IN (SELECT hash FROM doc_documents WHERE active AND collection = ANY(%s)) "
                "ORDER BY dist LIMIT %s", (lit, emb.model, colls, k)).fetchall()
        for h, pos, dist in rows:
            for i in by_hash.get(h, []):
                e = out.setdefault(i, {"legs": set(), "sim": -1.0, "chunks": []})
                e["legs"].add(f"vec{qi}")
                e["sim"] = max(e["sim"], 1 - float(dist))
                e["chunks"].append((1 - float(dist), h, pos))
    db.rollback()
    return out, lits


def best_chunks(db, model: str, lits: list, hashes: list[str], per_doc: int) -> dict[str, list]:
    """Every chunk of these contents against every query: the `per_doc` best chunks of each content
    -> hash -> [(similarity, hash, pos)]. The global top k finds the document; the passage that answers
    may be another chunk of it, one that ranked below k."""
    best: dict[tuple, float] = {}
    if not lits or not hashes:
        return {}
    for lit in lits:
        for h, pos, dist in db.execute("SELECT hash, pos, embedding <=> %s::vector FROM doc_chunks WHERE model = %s "
                                       "AND hash = ANY(%s)", (lit, model, sorted(set(hashes)))).fetchall():
            best[(h, pos)] = max(best.get((h, pos), -1.0), 1 - float(dist))
    db.rollback()
    out: dict[str, list] = {}
    for (h, pos), sim in best.items():
        out.setdefault(h, []).append((sim, h, pos))
    return {h: sorted(v, reverse=True)[:per_doc] for h, v in out.items()}


_GREP_DOC = re.compile(r"^qmd://([^/\s]+)/(\S+): (\d+) lines?")
_GREP_LINE = re.compile(r"^  L(\d+): ")


def grep_leg(core, scope: Scope, pattern: str) -> tuple[dict[tuple[str, str], list[int]], str]:
    """(coll, path) -> matching line numbers, through the tool docs_grep itself; '' or why it failed."""
    args = {"pattern": pattern, "ignore_case": True, "lines": True, "limit": 100,
            "detail": True,      # _GREP_DOC reads the full rows, also where docs_brief is on
            "project": ",".join(scope.projects)}
    if scope.glob:      # as the caller wrote it: docs_grep resolves the name of a document only from `path`
        args["glob" if scope.asked == scope.glob else "path"] = scope.asked
    try:
        out = core.docs_grep(args, scope.allowed)
    except core.ToolError as e:
        return {}, str(e)
    found: dict[tuple[str, str], list[int]] = {}
    cur = None
    for ln in out.split("\n"):
        m = _GREP_DOC.match(ln)
        if m:
            cur = (m.group(1), m.group(2))
            found[cur] = []
            continue
        m = _GREP_LINE.match(ln)
        if m and cur is not None:
            found[cur].append(int(m.group(1)))
        elif not ln.startswith("  "):
            cur = None
    if not found and "nothing can be searched" in out:
        return {}, "no document text on this server"
    return found, ""


def spans_for(text: str, chunks: list, hits: list[tuple[float, int]], chunk_ends: dict) -> list[list[int]]:
    """Passages of one document, best first: [score, first line, last line]."""
    starts = _line_starts(text)
    n = len(starts)
    out = []
    for sim, h, pos in sorted(chunks, reverse=True)[:CHUNKS_PER_DOC]:
        end = chunk_ends.get((h, pos)) or pos + 1500
        a, b = _line_of(starts, pos), _line_of(starts, max(pos, end - 1))
        out.append([sim, max(1, a - 1), min(n, b + 1)])
    for score, line in hits:
        if 1 <= line <= n:
            out.append([score, max(1, line - BEFORE), min(n, line + AFTER)])
    out.sort(key=lambda s: -s[0])
    return out


def chunk_ends(db, hashes: list[str]) -> dict:
    """(hash, pos) -> the position where the next chunk of that content starts (the end of this one)."""
    out = {}
    if not hashes:
        return out
    rows = db.execute("SELECT hash, pos FROM doc_chunks WHERE hash = ANY(%s) ORDER BY hash, seq",
                      (sorted(set(hashes)),)).fetchall()
    db.rollback()
    for (h, pos), nxt in zip(rows, rows[1:] + [(None, None)]):
        out[(h, pos)] = nxt[1] if nxt[0] == h and nxt[1] and nxt[1] > pos else None
    return out


def passages(text: str, flat: list[int], limit: int, whole: bool) -> tuple[str, bool]:
    """The numbered passages of a document for the prompt -> (text, the whole document was shown)."""
    if whole:
        numbered, cut = cards_build.number_lines(text, limit)
        return numbered, not cut
    lines = text.split("\n")
    spans = [(flat[i], flat[i + 1]) for i in range(0, len(flat) - 1, 2)]
    keep: list[tuple[int, int]] = []
    size = 0
    for a, b in spans:                       # best first, until the room is used
        cost = sum(min(len(lines[k - 1]), LINE_CHARS) + 8 for k in range(a, b + 1) if 1 <= k <= len(lines))
        if keep and size + cost > limit:
            continue
        keep.append((a, b))
        size += cost
    show = sorted({k for a, b in keep for k in range(a, b + 1) if 1 <= k <= len(lines)})
    rows, last = [], 0
    for k in show:
        if k != last + 1:
            rows.append("[...]")
        rows.append(f"{k}: {lines[k - 1][:LINE_CHARS]}")
        last = k
    if show and last < len(lines):
        rows.append("[...]")
    return "\n".join(rows), False


# ============================================================================ the store
def _migrated(db) -> None:
    import pg
    if not getattr(_migrated, "done", None) == pg.SCHEMA + os.environ.get("KI_PG_SCHEMA", ""):
        pg.migrate(db)
        _migrated.done = pg.SCHEMA + os.environ.get("KI_PG_SCHEMA", "")


def topics_for(db, projects: list[str], name: str, definition: str, hints: list[str] | None) -> tuple[dict[str, int], list[str]]:
    """The topic row of each project, made or updated. -> ({project: topic id}, notes for the answer)."""
    notes = []
    ids = {}
    fp = fingerprint(definition) if definition else ""
    with db.transaction():
        for p in projects:
            row = db.execute("SELECT id, definition, hints, fp FROM doc_topics WHERE project = %s AND name = %s",
                             (p, name)).fetchone()
            if row is None:
                if not definition:
                    raise ScanError(f"no topic {name!r} yet: the first call gives its `definition`")
                ids[p] = db.execute("INSERT INTO doc_topics (project, name, definition, hints, fp) VALUES "
                                    "(%s, %s, %s, %s, %s) RETURNING id",
                                    (p, name, definition, hints or [], fp)).fetchone()[0]
                continue
            tid, old_def, old_hints, old_fp = row
            ids[p] = tid
            if definition and fp != old_fp:
                db.execute("DELETE FROM doc_topic_docs WHERE topic_id = %s", (tid,))
                db.execute("UPDATE doc_topics SET definition = %s, hints = %s, fp = %s, expansion = NULL, "
                           "scope_fp = '', judged_at = NULL, card_item = '', card_value = '', card_key = '' "
                           "WHERE id = %s",
                           (definition, hints if hints is not None else list(old_hints), fp, tid))
                notes.append(f"{p}: a new definition: every document is judged again")
            elif hints is not None and list(old_hints) != hints:
                db.execute("UPDATE doc_topics SET hints = %s, scope_fp = '' WHERE id = %s", (hints, tid))
                notes.append(f"{p}: new hints: the candidates are searched again")
    return ids, notes


def job_row(db, job_id: int) -> dict | None:
    r = db.execute("SELECT id, name, scope, status, phase, dry, owner, counts, stop_reason, error, started_at, "
                   "beat_at, finished_at, extract(epoch FROM now() - beat_at), "
                   "extract(epoch FROM coalesce(finished_at, now()) - started_at) FROM doc_scan_jobs WHERE id = %s",
                   (job_id,)).fetchone()
    if r is None:
        return None
    keys = ("id", "name", "scope", "status", "phase", "dry", "owner", "counts", "stop_reason", "error",
            "started_at", "beat_at", "finished_at", "silent", "took")
    return dict(zip(keys, r))


def _lock_topic(db, name: str) -> None:
    """Until the end of the transaction: no other call, of any server, starts a pass of this topic or changes it."""
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || ' docs_scan ' || %s, 0))", (name,))


def running_job(db, name: str, projects: list[str]) -> dict | None:
    """The running pass of this topic in one of these projects, whatever documents it covers."""
    for scope, in db.execute("SELECT scope FROM doc_scan_jobs WHERE name = %s AND status = 'running' AND "
                             "jsonb_exists_any(scope::jsonb -> 'projects', %s) ORDER BY id", (name, projects)).fetchall():
        job = last_job(db, name, scope)            # marks a lost one
        if job and job["status"] == "running":
            return job
    return None


def last_job(db, name: str, scope: str) -> dict | None:
    r = db.execute("SELECT id FROM doc_scan_jobs WHERE name = %s AND scope = %s ORDER BY id DESC LIMIT 1",
                   (name, scope)).fetchone()
    if r is None:
        return None
    job = job_row(db, r[0])
    if job["status"] == "running" and _is_lost(job):
        db.execute("UPDATE doc_scan_jobs SET status = 'lost', finished_at = now(), "
                   "error = 'no sign of life from the server that ran it (restarted or stopped)' "
                   "WHERE id = %s AND status = 'running'", (job["id"],))
        job = job_row(db, r[0])
    return job


_THREADS: dict[int, threading.Thread] = {}
_STARTING: set[int] = set()      # passes with a row and no running thread yet: neither lost nor to be joined
OWNER = f"{socket.gethostname()}:{os.getpid()}"


def _is_lost(job: dict) -> bool:
    if job["owner"] == OWNER:
        t = _THREADS.get(job["id"])
        return t is None or (job["id"] not in _STARTING and not t.is_alive())
    return float(job["silent"] or 0) > LOST_AFTER


def _start(db, job_id: int) -> None:
    """Start the thread of a pass whose row says that it runs. When the system gives no thread the pass has failed."""
    try:
        _THREADS[job_id].start()
    except (RuntimeError, MemoryError) as e:
        db.rollback()
        db.execute("UPDATE doc_scan_jobs SET status = 'failed', error = %s, phase = 'end', finished_at = now() "
                   "WHERE id = %s", (f"the server could not start the pass ({e})"[:500], job_id))
        db.commit()
        del _THREADS[job_id]
    finally:
        _STARTING.discard(job_id)


# ============================================================================ the pass
class Pass:
    """One pass in a thread of its own, with a connection of its own. Settings are read at the start."""

    def __init__(self, job_id: int, core, scope: Scope, topic_ids: dict[str, int], name: str, dry: bool,
                 model, emb, conn_key: tuple[str, str]):
        self.job_id, self.core, self.scope, self.topic_ids, self.name, self.dry = job_id, core, scope, topic_ids, name, dry
        self.model, self.emb, self.conn_key = model, emb, conn_key
        self.cfg = {"max_candidates": max_candidates(), "max_calls": max_calls(), "budget": budget(),
                    "jobs": jobs(), "time": time_limit(), "vec_k": vec_k(), "doc_chars": doc_chars(),
                    "attempts": cards_build.attempts(), "window": cards_build.quote_window()}
        self.counts = {"candidates": 0, "judge": 0, "judged": 0, "failed": 0, "calls": 0, "tokens_in": 0,
                       "tokens_out": 0, "estimated": False, "legs": {}, "over_cap": 0, "est_tokens_in": 0}
        self.notes: list[str] = []
        self.t0 = time.monotonic()
        self._beat = 0.0

    # -------------------------------------------------------------- helpers
    def beat(self, db, phase: str | None = None, force: bool = False) -> bool:
        """Write the progress; -> True when the caller asked to cancel."""
        now = time.monotonic()
        if not force and now - self._beat < BEAT:
            return False
        self._beat = now
        row = db.execute("UPDATE doc_scan_jobs SET beat_at = now(), counts = %s" + (", phase = %s" if phase else "")
                         + " WHERE id = %s RETURNING cancel",
                         (json.dumps({**self.counts, "notes": self.notes}),) + ((phase,) if phase else ())
                         + (self.job_id,)).fetchone()
        db.commit()
        return bool(row and row[0])

    def spend(self, usage: dict) -> None:
        self.counts["calls"] += 1
        self.counts["tokens_in"] += int(usage.get("in") or 0)
        self.counts["tokens_out"] += int(usage.get("out") or 0)
        self.counts["estimated"] |= bool(usage.get("estimated"))

    def ask(self, ex, db, text: str) -> tuple[str, dict]:
        """One model call in the pool, beating while it runs."""
        fut = ex.submit(self.model.ask, text, SYSTEM)
        while True:
            done, _ = wait([fut], timeout=BEAT)
            if done:
                return fut.result()
            self.beat(db)

    # -------------------------------------------------------------- run
    def run(self) -> None:
        import pg
        db = pg.connect(*self.conn_key)
        db.autocommit = True          # each write commits on its own: the progress is seen at once
        status, reason, error = "done", "", ""
        try:
            with ThreadPoolExecutor(self.cfg["jobs"]) as ex:
                self.beat(db, "expand", force=True)
                self.expand(ex, db)
                self.beat(db, "candidates", force=True)
                self.candidates(db)
                if self.dry:
                    self.estimate(db)
                else:
                    self.beat(db, "judge", force=True)
                    reason = self.judge(ex, db)
                    if reason == "cancelled":
                        status = "cancelled"
                    elif reason:
                        status = "stopped"
        except Exception as e:  # noqa: BLE001 — a pass ends with a status, never with a hang
            db.rollback()
            status, error = "failed", self.core._short_reason("docs_scan", e)[:500]     # the detail goes to the log
        finally:
            try:
                db.rollback()
                db.execute("UPDATE doc_scan_jobs SET status = %s, stop_reason = %s, error = %s, phase = 'end', "
                           "counts = %s, finished_at = now(), beat_at = now() WHERE id = %s",
                           (status, reason if status != "cancelled" else "", error,
                            json.dumps({**self.counts, "notes": self.notes}), self.job_id))
                if self.counts["calls"]:
                    db.execute("UPDATE doc_topics SET model = %s, judged_at = now() WHERE id = ANY(%s)",
                               (self.model.name if self.model else "", list(self.topic_ids.values())))
                db.commit()
            finally:
                db.close()

    def expand(self, ex, db) -> None:
        """The paraphrases and patterns of each project, made once from the titles of that project alone: a caller
        may see one of the projects and not the others."""
        rows = db.execute("SELECT project, definition, hints, expansion FROM doc_topics WHERE id = ANY(%s) ORDER BY id",
                          (list(self.topic_ids.values()),)).fetchall()
        db.rollback()
        self.definition, self.hints = rows[0][1], list(rows[0][2])
        self.expansions = {p: own_expansion(p, exp) for p, _d, _h, exp in rows}
        docs = list(self.scope.docs(db).values())
        db.rollback()
        for p, have in self.expansions.items():
            titles = [d["title"] for d in docs if d["project"] == p][:TITLES]
            if have or not titles:
                continue
            if self.model is None:
                self.note("no model: the definition and the hints are searched without paraphrases")
            elif self.counts["calls"] >= self.cfg["max_calls"]:
                self.note(f"KI_SCAN_MAX_CALLS={self.cfg['max_calls']} reached: some projects are searched without paraphrases")
            else:
                self.expansions[p] = self.expand_one(ex, db, p, titles)

    def expand_one(self, ex, db, project: str, titles: list[str]) -> dict:
        """The model call for one project -> its expansion, kept with its topic; {} when the call failed."""
        hints = f"Patterns the asker suggests: {'; '.join(self.hints)}\n" if self.hints else ""
        text = EXPAND.format(name=self.name.replace("_", " "), definition=self.definition, hints=hints,
                             titles="; ".join(titles), n=PARAPHRASES, m=PATTERNS)
        usage: dict = {}
        try:
            answer, usage = self.ask(ex, db, text)
            data = parse_json(answer)
            para = [str(x).strip()[:400] for x in (data.get("paraphrases") or []) if str(x).strip()][:PARAPHRASES]
            pats = [str(x).strip()[:300] for x in (data.get("patterns") or []) if str(x).strip()][:PATTERNS]
            have = {"project": project, "paraphrases": para, "patterns": pats, "dropped": [], "model": self.model.name,
                    "tokens_in": int(usage.get("in") or 0), "tokens_out": int(usage.get("out") or 0),
                    # tokens the model's client adds to every call (a command-line client's own prompt)
                    "overhead": 0 if usage.get("estimated") else
                    max(0, int(usage.get("in") or 0) - len(SYSTEM + text) // 4)}
        except (cards_build.ModelError, ValueError) as e:
            self.note(f"the expansion call failed ({e}); only the definition and the hints are searched")
            return {}
        finally:
            self.spend(usage)
        db.execute("UPDATE doc_topics SET expansion = %s, tokens_in = tokens_in + %s, tokens_out = tokens_out + %s "
                   "WHERE id = %s", (json.dumps(have), have["tokens_in"], have["tokens_out"], self.topic_ids[project]))
        db.commit()
        return have

    def note(self, text: str) -> None:
        """A note for the answer, once: several projects may give the same one."""
        if text not in self.notes:
            self.notes.append(text)

    def candidates(self, db) -> None:
        docs = self.scope.docs(db)
        db.rollback()
        fp = fp_of(docs) + ("A" if self.scope.all_docs else "") + hashlib.sha256(
            json.dumps([self.hints, {p: e.get("patterns") for p, e in sorted(self.expansions.items())},
                        self.cfg["vec_k"], self.cfg["max_candidates"]])
            .encode()).hexdigest()[:8]
        old = {r[0]: r[1] for r in db.execute("SELECT id, scope_fp FROM doc_topics WHERE id = ANY(%s)",
                                               (list(self.topic_ids.values()),)).fetchall()}
        db.rollback()
        legs_count: dict[str, int] = {}
        if all(v == fp for v in old.values()):
            self.counts["candidates"] = db.execute(
                "SELECT count(*) FROM doc_topic_docs WHERE topic_id = ANY(%s) AND verdict <> 'over_cap'",
                (list(self.topic_ids.values()),)).fetchone()[0]
            db.rollback()
            self.notes.append("the documents did not change since the last search: its candidates are kept")
            for (legs,) in db.execute("SELECT legs FROM doc_topic_docs WHERE topic_id = ANY(%s)",
                                      (list(self.topic_ids.values()),)).fetchall():
                for leg in legs:
                    legs_count[leg] = legs_count.get(leg, 0) + 1
            db.rollback()
            self.counts["legs"] = legs_count
            return
        found: dict[int, dict] = {}
        if self.scope.all_docs:
            for i in docs:
                found[i] = {"legs": {"all"}, "sim": 0.0, "chunks": [], "hits": []}
        lits, dropped = {}, {}
        for project in self.topic_ids:
            mine = {i: d for i, d in docs.items() if d["project"] == project}
            dropped[project] = []
            if mine:
                lits[project] = self.search_project(db, project, mine, found, dropped[project])
        for f in found.values():
            for leg in f["legs"]:
                legs_count[leg] = legs_count.get(leg, 0) + 1

        def groups(legs):
            return len({re.sub(r"\d+$", "", x) for x in legs}), len(legs)

        order = sorted(found, key=lambda i: (-groups(found[i]["legs"])[0], -groups(found[i]["legs"])[1],
                                             -found[i]["sim"], docs[i]["path"]))
        cap = self.cfg["max_candidates"]
        keep, over = order[:cap], order[cap:]
        for project, vectors in lits.items():     # the passages: the best chunks of each candidate, not only the top k
            if vectors and not self.scope.all_docs:
                mine = [i for i in keep if docs[i]["project"] == project]
                top = best_chunks(db, self.emb.model, vectors, [docs[i]["hash"] for i in mine], CHUNKS_PER_DOC)
                for i in mine:
                    found[i]["chunks"] = top.get(docs[i]["hash"], found[i]["chunks"])
        ends = chunk_ends(db, [h for i in keep for _s, h, _p in found[i]["chunks"]])
        texts = Texts(db, self.core)
        rows = []
        for i in keep:
            f, d = found[i], docs[i]
            text = texts.get(d)
            flat: list[int] = []
            if text is not None and not self.scope.all_docs:
                for _s, a, b in spans_for(text, f["chunks"], f["hits"], ends):
                    flat += [a, b]
            rows.append((i, sorted(f["legs"]), float(f["sim"]), flat, d["project"]))
        db.rollback()
        with db.transaction():
            for p, tid in self.topic_ids.items():
                db.execute("UPDATE doc_topic_docs SET legs = '{}', lines = '{}', rank = 0 WHERE topic_id = %s", (tid,))
                db.execute("DELETE FROM doc_topic_docs WHERE topic_id = %s AND verdict IN ('pending', 'over_cap')", (tid,))
            for k, (i, legs, sim, flat, p) in enumerate(rows):
                db.execute("INSERT INTO doc_topic_docs (topic_id, doc_id, legs, rank, lines) VALUES (%s, %s, %s, %s, %s) "
                           "ON CONFLICT (topic_id, doc_id) DO UPDATE SET legs = EXCLUDED.legs, rank = EXCLUDED.rank, "
                           "lines = EXCLUDED.lines", (self.topic_ids[p], i, legs, len(rows) - k, flat))
            for i in over:
                d = docs[i]
                db.execute("INSERT INTO doc_topic_docs (topic_id, doc_id, legs, verdict) VALUES (%s, %s, %s, 'over_cap') "
                           "ON CONFLICT (topic_id, doc_id) DO UPDATE SET legs = EXCLUDED.legs",
                           (self.topic_ids[d["project"]], i, sorted(found[i]["legs"])))
            for p, tid in self.topic_ids.items():
                db.execute("UPDATE doc_topics SET scope_fp = %s, expansion = %s WHERE id = %s",
                           (fp, json.dumps({"project": p, **self.expansions[p], "dropped": dropped[p]}), tid))
        self.counts.update({"candidates": len(keep), "over_cap": len(over), "legs": legs_count})

    def search_project(self, db, project: str, docs: dict[int, dict], found: dict[int, dict], dropped: list[str]) -> list:
        """The searches of one project, with its own paraphrases and patterns, into `found` (doc id -> legs, best
        similarity, chunks, matching lines); a pattern that cannot be used goes into `dropped`. -> the query vectors."""
        expansion = self.expansions[project]
        queries = [self.definition] + list(expansion.get("paraphrases") or [])
        vec, lits = vector_leg(db, self.emb, queries, docs, self.cfg["vec_k"], self.note)
        for i, e in vec.items():
            f = found.setdefault(i, {"legs": set(), "sim": -1.0, "chunks": [], "hits": []})
            f["legs"] |= e["legs"]
            f["sim"] = max(f["sim"], e["sim"])
            f["chunks"] += e["chunks"]
        self.beat(db)
        s = self.scope
        scope = Scope(s.core, [project], s.glob, s.allowed, s.all_docs, s.asked)
        by_uri = {(d["coll"], d["path"]): i for i, d in docs.items()}
        pats = [(f"hint{k}", p) for k, p in enumerate(self.hints)] + \
               [(f"pat{k}", p) for k, p in enumerate(expansion.get("patterns") or [])]
        for leg, p in pats:
            hits, why = grep_leg(self.core, scope, p)
            self.beat(db)
            if why:
                dropped.append(f"{p}: {why}")
                continue
            score = 0.5 + 0.5 * (1 - len(hits) / len(docs))     # a rare pattern is the more telling
            for key, lines in hits.items():
                i = by_uri.get(key)
                if i is None:
                    continue
                f = found.setdefault(i, {"legs": set(), "sim": -1.0, "chunks": [], "hits": []})
                f["legs"].add(leg)
                f["hits"] += [(score, ln) for ln in lines]
        return lits

    def todo(self, db) -> list[tuple]:
        rows = db.execute(
            "SELECT t.doc_id, t.topic_id, t.lines, t.attempts, t.verdict, d.hash <> t.hash FROM doc_topic_docs t "
            "JOIN doc_documents d ON d.id = t.doc_id AND d.active WHERE t.topic_id = ANY(%s) AND t.verdict <> 'over_cap' "
            "AND (t.verdict IN ('pending', 'no_text') OR (t.verdict = 'failed' AND t.attempts < %s) "
            "OR (t.verdict IN ('yes', 'no', 'unsure') AND t.hash <> d.hash)) ORDER BY t.rank DESC, t.doc_id",
            (list(self.topic_ids.values()), self.cfg["attempts"])).fetchall()
        db.rollback()
        return rows

    def prompt(self, d: dict, text: str, flat: list[int]) -> str:
        whole = self.scope.all_docs or not flat
        shown, all_shown = passages(text, flat, self.cfg["doc_chars"] if not whole else cards_build.max_chars(), whole)
        what = "all lines" if all_shown else ("the beginning and the end" if whole else "passages found by a search")
        return JUDGE.format(name=self.name.replace("_", " "), definition=self.definition, what=what,
                            path=d["uri"][len("qmd://"):], text=shown)

    def estimate(self, db) -> None:
        docs = self.scope.docs(db)
        texts = Texts(db, self.core)
        total = 0
        n = 0
        for doc_id, _tid, flat, *_ in self.todo(db):
            d = docs.get(doc_id)
            text = texts.get(d) if d else None
            if text is None:
                continue
            total += (len(SYSTEM) + len(self.prompt(d, text, list(flat)))) // 4 + \
                int(self.expansions[d["project"]].get("overhead") or 0)
            n += 1
        db.rollback()
        self.counts.update({"judge": n, "est_tokens_in": total})

    def judge(self, ex, db) -> str:
        docs = self.scope.docs(db)
        db.rollback()
        todo = [r for r in self.todo(db) if r[0] in docs]      # the topic may hold documents outside this scope
        self.counts["judge"] = len(todo)
        texts = Texts(db, self.core)
        model = self.model
        cfg = self.cfg
        running: dict = {}
        reason = ""
        queue = list(todo)
        while queue or running:
            while queue and len(running) < cfg["jobs"] and not reason:
                if not enabled():
                    reason = "docs_scan was switched off (KI_DOCS_SCAN)"
                elif self.counts["calls"] >= cfg["max_calls"]:
                    reason = f"KI_SCAN_MAX_CALLS={cfg['max_calls']} model calls reached"
                elif cfg["budget"] and self.counts["tokens_in"] + self.counts["tokens_out"] >= cfg["budget"]:
                    reason = f"KI_SCAN_BUDGET={cfg['budget']} tokens reached"
                elif time.monotonic() - self.t0 >= cfg["time"]:
                    reason = f"KI_SCAN_TIME={cfg['time']} seconds reached"
                if reason:
                    break
                doc_id, tid, flat, attempts, _v, _stale = queue.pop(0)
                d = docs[doc_id]
                text = texts.get(d)
                if text is None:
                    self.store(db, tid, doc_id, d["hash"], {"verdict": "no_text"}, attempts)
                    continue
                self.counts["calls"] += 1          # counted when started, so the cap holds with calls in flight
                prompt = self.prompt(d, text, list(flat))
                running[ex.submit(_judge_one, model, prompt, text, cfg["window"])] = (doc_id, tid, d["hash"], attempts)
            if not running:
                break
            done, _ = wait(list(running), timeout=BEAT, return_when=FIRST_COMPLETED)
            for fut in done:
                doc_id, tid, h, attempts = running.pop(fut)
                res = fut.result()
                self.counts["calls"] -= 1
                self.spend(res.get("usage") or {})
                self.store(db, tid, doc_id, h, res, attempts)
            if self.beat(db) and not reason:
                reason = "cancelled"
                queue.clear()
        return reason

    def store(self, db, tid: int, doc_id: int, h: str, res: dict, attempts: int) -> None:
        """Keep one verdict. The row must be there: without it the model would be paid for nothing."""
        u = res.get("usage") or {}
        v = res.get("verdict")
        with db.transaction():
            if v in ("yes", "no", "unsure"):
                kept = db.execute("UPDATE doc_topic_docs SET verdict = %s, hash = %s, line = %s, quote = %s, verified = %s, "
                           "reason = %s, error = '', attempts = 0, model = %s, tokens_in = %s, tokens_out = %s, "
                           "judged_at = now() WHERE topic_id = %s AND doc_id = %s",
                           (v, h, res.get("line"), res.get("quote") or "", bool(res.get("verified")),
                            res.get("reason") or "", self.model.name, int(u.get("in") or 0), int(u.get("out") or 0),
                            tid, doc_id)).rowcount
            elif v == "no_text":
                kept = db.execute("UPDATE doc_topic_docs SET verdict = 'no_text', hash = %s, judged_at = now() "
                                  "WHERE topic_id = %s AND doc_id = %s", (h, tid, doc_id)).rowcount
            else:
                kept = db.execute("UPDATE doc_topic_docs SET verdict = 'failed', hash = %s, error = %s, attempts = %s, "
                                  "model = %s, judged_at = now() WHERE topic_id = %s AND doc_id = %s",
                                  (h, (res.get("error") or "")[:300], attempts + 1, self.model.name, tid,
                                   doc_id)).rowcount
            if not kept:
                raise ScanError("the candidates of this pass are gone (a build removed the topic or its documents): "
                                "call docs_scan again")
            if v != "no_text":
                self.counts["judged" if v in ("yes", "no", "unsure") else "failed"] += 1
            db.execute("UPDATE doc_topics SET tokens_in = tokens_in + %s, tokens_out = tokens_out + %s WHERE id = %s",
                       (int(u.get("in") or 0), int(u.get("out") or 0), tid))


def own_expansion(project: str, expansion: dict | None) -> dict:
    """The expansion of a topic when it was made from the titles of this project alone, else {}. Older versions
    kept one expansion, made from the titles of every project of the first caller, with each of them."""
    return expansion if expansion and expansion.get("project") == project and expansion.get("model") else {}


def _judge_one(model, prompt: str, text: str, window: int) -> dict:
    """One model call for one document. Never raises: a failure is a result."""
    usage: dict = {}
    try:
        answer, usage = model.ask(prompt, SYSTEM)
        data = parse_json(answer)
        verdict = str(data.get("verdict") or "").strip().lower()
        if verdict not in ("yes", "no", "unsure"):
            raise ValueError(f"the verdict {verdict!r} is not yes, no or unsure")
        quote = str(data.get("quote") or "")[:QUOTE_CHARS]
        line = data.get("line")
        ok, line = (False, None) if verdict == "no" else cards_build.Text(text).find(quote, line, window)
        if verdict == "no":
            quote = ""
        return {"verdict": verdict, "line": line, "quote": quote, "verified": ok,
                "reason": str(data.get("reason") or "")[:200], "usage": usage}
    except (cards_build.ModelError, ValueError) as e:
        return {"verdict": None, "error": str(e), "usage": usage}
    except Exception as e:  # noqa: BLE001 — one document never stops the pass
        return {"verdict": None, "error": f"{type(e).__name__}: {e}", "usage": usage}


# ============================================================================ the tool
def _hints(args: dict) -> list[str]:
    h = args.get("hints")
    if h is None:
        return []
    if isinstance(h, str):
        h = [h]
    if not isinstance(h, list):
        raise ScanError("`hints` is a list of regular expressions")
    out = [str(x).strip() for x in h if str(x).strip()]
    if len(out) > 10 or any(len(x) > 300 for x in out):
        raise ScanError("`hints`: at most 10 patterns of at most 300 characters")
    return out


def _wait(db, job_id: int, name: str, scope: str, core, seconds: float, own: bool = True) -> dict:
    """The job once its pass has ended, or as it is after `seconds`. The pass may run in this process or in
    another one, so its row is read; the client hears of the progress while it waits."""
    until = time.monotonic() + seconds
    while True:
        job = job_row(db, job_id)
        db.rollback()
        if job["status"] == "running" and _is_lost(job):
            job = last_job(db, name, scope) or job
        left = until - time.monotonic()
        if job["status"] != "running" or left <= 0:
            return job
        c = job["counts"] or {}
        if core.tell_progress(f"docs_scan {name}: " + (
                f"{job['phase']}, {c.get('judged', 0) + c.get('failed', 0)} of {c.get('judge', 0)} documents judged"
                if own else "waiting for another pass of this topic")) is False:
            return job                       # the client left: the pass goes on, this call does not
        t = _THREADS.get(job_id) if job["owner"] == OWNER else None
        if t is not None and job_id not in _STARTING:
            t.join(min(POLL, left))
        else:
            time.sleep(min(POLL, left))


# ============================================================================ a pass as an MCP task
def _topic_fps(db, projects: list[str], name: str) -> dict[str, tuple[int, str, list]]:
    """project -> (topic id, fingerprint of the definition, hints)."""
    rows = db.execute("SELECT project, id, fp, hints FROM doc_topics WHERE name = %s AND project = ANY(%s)",
                      (name, projects)).fetchall()
    db.rollback()
    return {p: (i, fp, list(h)) for p, i, fp, h in rows}


def _same_work(db, job: dict, projects: list[str], name: str, definition: str, hints, dry: bool, go_on: bool) -> bool:
    """Does the running pass do what this call asks? Else the call must wait for it and then start its own."""
    topics = _topic_fps(db, projects, name)
    return job["dry"] == dry and not go_on and set(topics) == set(projects) and all(
        (not definition or fp == fingerprint(definition)) and (hints is None or hints == had)
        for _i, fp, had in topics.values())


def _keep_task(db, task, job_id: int, projects: list[str], name: str, notes: list[str]) -> None:
    """Store the handle of this call with its pass; drop the handles of passes that ended too long ago."""
    entry = {"who": task.who, "at": datetime.now(timezone.utc).isoformat(), "projects": projects, "notes": notes,
             "args": {**task.args, "project": ",".join(projects)},      # the projects it had, also after a new grant
             "fps": {p: fp for p, (_i, fp, _h) in _topic_fps(db, projects, name).items()}}
    db.execute("UPDATE doc_scan_jobs SET tasks = '{}' WHERE tasks <> '{}' AND finished_at < now() - %s * interval '1 second'",
               (task.ttl,))
    kept = db.execute("UPDATE doc_scan_jobs SET tasks = tasks || jsonb_build_object(%s::text, %s::jsonb) WHERE id = %s",
                      (task.key, json.dumps(entry), job_id)).rowcount
    task.made = kept == 1


def task_state(db, key: str, cancel: bool = False) -> dict | None:
    """What bin/mcp_tasks.py needs to know about the task with this key (the contract: bin/plugins.py)."""
    _migrated(db)
    r = db.execute("SELECT id, tasks -> %s FROM doc_scan_jobs WHERE jsonb_exists(tasks, %s)", (key, key)).fetchone()
    if r is None:
        return None
    job_id, entry = r
    if cancel:
        db.execute("UPDATE doc_scan_jobs SET cancel = true WHERE id = %s AND status = 'running'", (job_id,))
    job = job_row(db, job_id)
    if job["status"] == "running" and _is_lost(job):
        last_job(db, job["name"], job["scope"])        # marks it lost
        job = job_row(db, job_id)
    c = job["counts"] or {}
    seen = f"{c.get('judged', 0) + c.get('failed', 0)} of {c.get('judge', 0)} documents judged"
    status = {"running": "working", "cancelled": "cancelled"}.get(job["status"], "completed")
    return {"status": status, "message": f"docs_scan {job['name']}: "
            + (f"{job['phase']}, " if status == "working" else f"{job['status']}, ") + seen,
            "created": datetime.fromisoformat(entry["at"]), "updated": job["finished_at"] or job["beat_at"],
            "who": entry["who"], "projects": entry["projects"], "tool": "docs_scan", "args": entry["args"],
            "record": {"job": job_id, "fps": entry["fps"], "notes": entry["notes"]}}


def _task_result(db, record: dict, scope: Scope, name: str, note, show_no: bool, brief: bool) -> str:
    """The answer of the call behind a finished task, from what its pass kept. Starts nothing."""
    topics = _topic_fps(db, scope.projects, name)
    job = job_row(db, record["job"])
    if job is None or not topics:
        raise ScanError(f"the verdicts of {name!r} are no longer kept: call docs_scan again")
    notes = list(record["notes"])
    if any(fp != record["fps"].get(p) for p, (_i, fp, _h) in topics.items()):
        notes.append("the topic got a new definition after this task: the verdicts are those of the new one")
    ids = {p: i for p, (i, _fp, _h) in topics.items()}
    if job["dry"]:
        return dry_answer(db, ids, scope, name, job, notes)
    return result(db, ids, scope, name, note, job, notes, show_no, brief)


def run(db, args: dict, core, projects: list[str], allowed, note, conn_key: tuple[str, str],
        brief: bool = False) -> str:
    """The answer of docs_scan over these projects (the caller may see each of them)."""
    _migrated(db)
    name = slug(str(args.get("topic") or ""))
    definition = " ".join(str(args.get("definition") or "").split())[:1000]
    hints = _hints(args)
    glob = core._grep_glob(args)
    all_docs = bool(args.get("all_documents"))
    dry = bool(args.get("dry_run"))
    if not projects:
        raise ScanError("no documents project in scope")
    scope = Scope(core, projects, glob, allowed, all_docs, str(args.get("glob") or args.get("path") or ""))
    show_no = bool(args.get("show_no"))
    seconds = float(args["wait"]) if isinstance(args.get("wait"), (int, float)) and 0 <= args["wait"] <= 1800 \
        else wait_seconds()
    task = core.task_call()
    if task is not None and task.record:
        return _task_result(db, task.record, scope, name, note, show_no, brief)
    job = running_job(db, name, projects)
    own = job is None or job["scope"] == scope.key
    if job:
        if args.get("cancel") and not own:
            return (f"[docs_scan: the running pass of {name!r} is over other documents than this call names; "
                    "`cancel: true` stops it with the project, path and glob it was started with]")
        if args.get("cancel"):
            db.execute("UPDATE doc_scan_jobs SET cancel = true WHERE id = %s", (job["id"],))
            db.commit()
            return f"[docs_scan: pass {job['id']} of {name!r} is asked to stop; call again for what it judged]"
        if task is not None and own and _same_work(db, job, projects, name, definition,
                                           hints if args.get("hints") is not None else None, dry,
                                           bool(args.get("continue"))):
            _keep_task(db, task, job["id"], projects, name, [])
            return progress(job, name)
        job = _wait(db, job["id"], name, job["scope"], core, seconds, own)
        if job["status"] == "running":
            return progress(job, name) if own else busy(job, name)
        # it ended while this call waited: go on, as a call made now would
    if args.get("cancel"):
        return f"[docs_scan: no pass of {name!r} is running]"
    if not definition and set(_topic_fps(db, projects, name)) != set(projects):
        definition = cards_cover.named(name, projects)
    with db.transaction():
        _lock_topic(db, name)
        job = running_job(db, name, projects)         # one that started a moment ago: its topic stays as it is
        if job is None:
            ids, notes = topics_for(db, projects, name, definition, hints if args.get("hints") is not None else None)
    if job:
        return progress(job, name) if job["scope"] == scope.key else busy(job, name)
    tids = list(ids.values())
    docs = scope.docs(db)
    db.rollback()
    if args.get("force"):
        cards_cover.keep(db, ids, None, cards_cover.FORCED)
    compared: list[str] = []
    held, usage = cards_cover.decide(db, ids, name, docs, compared)
    if held:
        return result(db, ids, scope, name, note, None, compared, show_no, brief)
    marks = [sf or "" for (sf,) in db.execute("SELECT scope_fp FROM doc_topics WHERE id = ANY(%s)", (tids,)).fetchall()]
    real = db.execute("SELECT id FROM doc_scan_jobs WHERE name = %s AND scope = %s AND NOT dry ORDER BY id DESC "
                      "LIMIT 1", (name, scope.key)).fetchone()
    db.rollback()
    last = job_row(db, real[0]) if real else None
    db.rollback()
    changed = any(not m.startswith(fp_of(docs) + ("A" if all_docs else "")) for m in marks)
    go_on = bool(args.get("continue")) and _left(db, tids, cards_build.attempts(), docs) > 0
    # a pass starts by itself for a new topic, definition or hints, for new or changed documents, and for
    # candidates a dry run left; candidates a limit or a restart left wait for `continue: true`
    pending = db.execute("SELECT count(*) FROM doc_topic_docs WHERE topic_id = ANY(%s) AND verdict = 'pending' "
                         "AND doc_id = ANY(%s)", (tids, list(docs))).fetchone()[0]
    db.rollback()
    if not (dry or last is None or changed or go_on or notes or _stale_count(db, tids, docs)
            or (pending and last["status"] == "done")):
        return result(db, ids, scope, name, note, last, notes, show_no, brief)
    model = cards_build.model_from_env()
    if model is None and not dry:
        raise ScanError("no model: the owner sets KI_CARDS_CMD, or KI_CARDS_URL and KI_CARDS_MODEL "
                        "(dry_run works without one)")
    import pg_docs
    emb = pg_docs.embedder()
    cards_cover.keep(db, ids, None)              # a topic with a pass is answered from its verdicts
    with db.transaction():
        _lock_topic(db, name)
        job = running_job(db, name, projects)
        if job is None:
            job_id = db.execute("INSERT INTO doc_scan_jobs (name, scope, status, phase, dry, owner) VALUES "
                                "(%s, %s, 'running', 'start', %s, %s) RETURNING id",
                                (name, scope.key, dry, OWNER)).fetchone()[0]
            p = Pass(job_id, core, scope, ids, name, dry, model, emb, conn_key)
            t = threading.Thread(target=p.run, name=f"docs_scan-{job_id}", daemon=True)
            _STARTING.add(job_id)                    # before others see the row: without a thread it reads as lost
            _THREADS[job_id] = t
    if job:                                          # another call started one a moment ago
        return progress(job, name) if job["scope"] == scope.key else busy(job, name)
    p.notes += compared
    if usage:
        p.spend(usage)                           # the comparison with the cards counts as a call of this pass
    try:
        if task is not None:
            _keep_task(db, task, job_id, projects, name, notes)
    finally:
        _start(db, job_id)
    job = _wait(db, job_id, name, scope.key, core, seconds if task is None else 0)
    if job["status"] == "running":
        return progress(job, name, notes)
    if job["dry"]:
        return dry_answer(db, ids, scope, name, job, notes)
    return result(db, ids, scope, name, note, job, notes, show_no, brief)


def _stale_count(db, ids: list[int], docs: dict[int, dict]) -> int:
    n = db.execute("SELECT count(*) FROM doc_topic_docs t JOIN doc_documents d ON d.id = t.doc_id "
                   "WHERE t.topic_id = ANY(%s) AND t.verdict IN ('yes', 'no', 'unsure') AND t.hash <> d.hash "
                   "AND t.doc_id = ANY(%s)", (ids, list(docs))).fetchone()[0]
    db.rollback()
    return n


def _left(db, ids: list[int], attempts: int, docs: dict[int, dict]) -> int:
    n = db.execute("SELECT count(*) FROM doc_topic_docs t JOIN doc_documents d ON d.id = t.doc_id AND d.active "
                   "WHERE t.topic_id = ANY(%s) AND (t.verdict IN ('pending', 'no_text') OR "
                   "(t.verdict = 'failed' AND t.attempts < %s)) AND t.doc_id = ANY(%s)",
                   (ids, attempts, list(docs))).fetchone()[0]
    db.rollback()
    return n


def _ago(sec) -> str:
    sec = int(sec or 0)
    return f"{sec // 60}m{sec % 60:02d}s" if sec >= 60 else f"{sec}s"


def again_in(job: dict) -> int:
    """Seconds until the pass is probably done, from its pace so far."""
    c = job["counts"] or {}
    done, all_ = c.get("judged", 0) + c.get("failed", 0), c.get("judge", 0)
    if job["phase"] != "judge" or done < 5 or not all_:
        return AGAIN_START
    # the whole pass so far counts, its search too: rather a little late than one more call
    return int(min(AGAIN[1], max(AGAIN[0], float(job["took"] or 0) / done * (all_ - done) + 5)))


def progress(job: dict, name: str, notes: list[str] | None = None) -> str:
    c = job["counts"] or {}
    head = (f"[docs_scan: pass {job['id']} of {name!r} is running ({_ago(job['took'])}); phase {job['phase']}; "
            f"{c.get('judged', 0) + c.get('failed', 0)} of {c.get('judge', 0)} documents judged, "
            f"{c.get('candidates', 0)} candidates; tokens {c.get('tokens_in', 0):,} in, {c.get('tokens_out', 0):,} out. "
            f"Do not poll: call docs_scan again with the same topic ONCE, in about {again_in(job)} seconds, and do "
            f"other questions until then; `cancel: true` stops it.]")
    return "\n".join([head] + [f"note: {n}" for n in (notes or [])])


def busy(job: dict, name: str) -> str:
    """The answer while a pass of this topic runs over other documents. No counts: they are of documents the
    caller may not see."""
    return (f"[docs_scan: another pass of {name!r} over other documents is running; a topic has one pass at a time in "
            f"a project. Do not poll: make this call again ONCE, in about {again_in(job)} seconds, and do other "
            "questions until then.]")


def _topic_rows(db, ids: dict[str, int]) -> list:
    return db.execute("SELECT id, project, definition, hints, expansion, model, tokens_in, tokens_out, judged_at "
                      "FROM doc_topics WHERE id = ANY(%s) ORDER BY project", (list(ids.values()),)).fetchall()


def _expansion_lines(topics) -> list[str]:
    out = []
    t = topics[0]
    out.append(f"Definition: {t[2]}")
    if t[3]:
        out.append(f"Your hints: {' | '.join(t[3])}")
    for t in topics:
        exp = own_expansion(t[1], t[4])
        if exp.get("paraphrases") or exp.get("patterns"):
            of = f" for project {t[1]}" if len(topics) > 1 else ""
            out.append(f"Search expansion by the model{of} ({exp['model']}, one call):")
            out += [f"  paraphrase: {p}" for p in exp.get("paraphrases") or []]
            out += [f"  pattern: {p}" for p in exp.get("patterns") or []]
        if (t[4] or {}).get("project") == t[1]:
            out += [f"  pattern not used: {d}" for d in t[4].get("dropped") or []]
    return out


def _leg_line(legs: dict) -> str:
    groups: dict[str, int] = {}
    for k, v in sorted(legs.items()):
        groups[k] = v
    return ", ".join(f"{k} {v}" for k, v in groups.items()) or "none"


def dry_answer(db, ids, scope: Scope, name: str, job: dict, notes: list[str]) -> str:
    c = job["counts"] or {}
    topics = _topic_rows(db, ids)
    db.rollback()
    n = len(scope.docs(db))
    db.rollback()
    calls = c.get("judge", 0)
    est_in = c.get("est_tokens_in", 0)
    head = (f"[docs_scan dry run: {c.get('candidates', 0)} candidates of {n} documents for {name!r}"
            + (f", {c.get('over_cap', 0)} more past KI_SCAN_MAX_CANDIDATES" if c.get("over_cap") else "")
            + f"; {calls} need a verdict: about {calls} model calls and {est_in:,} input tokens (+ about "
            f"{calls * 80:,} output); no document was judged. The same call without dry_run judges them.]")
    out = [head] + _expansion_lines(topics)
    out.append(f"Candidates by search: {_leg_line(c.get('legs') or {})}")
    out += [f"note: {x}" for x in notes + list(c.get("notes") or [])]
    return "\n".join(out)


def result(db, ids: dict[str, int], scope: Scope, name: str, note, job: dict | None, notes: list[str],
           show_no: bool = False, brief: bool = False) -> str:
    docs = scope.docs(db)
    topics = _topic_rows(db, ids)
    held = cards_cover.kept(db, ids)              # the index cards answer: no pass, no job
    rows = cards_cover.card_rows(db, docs, *held) if held else db.execute(
        "SELECT t.doc_id, t.verdict, t.line, t.quote, t.verified, t.reason, t.error, t.legs, d.hash <> t.hash "
        "FROM doc_topic_docs t JOIN doc_documents d ON d.id = t.doc_id AND d.active WHERE t.topic_id = ANY(%s)",
        (list(ids.values()),)).fetchall()
    db.rollback()
    by: dict[str, list] = {}
    for r in rows:
        if r[0] not in docs:
            continue                             # outside the glob or the caller's access
        v = r[1]
        if v in ("yes", "no", "unsure") and r[8]:
            v = "changed"
        by.setdefault(v, []).append(r)
    yes = sorted(by.get("yes", []), key=lambda r: (docs[r[0]]["coll"], docs[r[0]]["path"]))
    ver = sum(1 for r in yes if r[4])
    unjudged = {k: by.get(k, []) for k in ("pending", "failed", "no_text", "over_cap", "changed", "no_card", "cut")}
    n_un = sum(len(v) for v in unjudged.values())
    c = (job or {}).get("counts") or {}
    head = (f"[docs_scan: {len(yes)} documents say yes to {name!r} ({ver} with a quote found in the text, "
            f"{len(yes) - ver} unverified); {len(by.get('no', []))} no, {len(by.get('unsure', []))} unsure, "
            f"{n_un} not judged; {len(docs)} documents in scope"
            + ("" if held else f", {sum(len(v) for k, v in by.items() if k != 'over_cap')} were candidates")
            + f"; projects: {', '.join(scope.projects)}"
            + (f"; glob {scope.glob}" if scope.glob else "") + "]")
    import cards_query
    out = [head, LEAD_BRIEF if brief else LEAD]
    if held:
        job = None
        if not brief:
            out[1] = cards_query.LEAD
        out.insert(1, f"No pass was run: the index cards hold this topic as {'the value' if held[1] else 'check'} "
                      f"`{cards_cover.label(*held)}` ({cards_cover.items(scope.projects).get(held, '')}) and this list "
                      f"comes from them, the same as docs_filter {cards_cover.where(*held)}. If you mean something "
                      "else, the same call with `force: true` runs a pass (minutes).")
    if brief:
        import doc_names
        table = doc_names.names(scope.allowed)
    if job and not (brief and job["status"] == "done"):
        state = {"done": "finished", "stopped": f"stopped: {job['stop_reason']}", "lost": f"lost: {job['error']}",
                 "failed": f"failed: {job['error']}", "cancelled": "cancelled"}.get(job["status"], job["status"])
        out.append(f"Last pass {job['id']}: {state}; {_ago(job['took'])}; {c.get('calls', 0)} model calls, tokens "
                   f"{c.get('tokens_in', 0):,} in, {c.get('tokens_out', 0):,} out"
                   + (" (estimated from characters)" if c.get("estimated") else "")
                   + (f"; candidates by search: {_leg_line(c.get('legs') or {})}" if c.get("legs") else ""))
    if not brief:
        out += _expansion_lines(topics)
    t = topics[0]
    if t[5] and not brief:
        out.append(f"{'Compared with the cards' if held else 'Judged'} by: {t[5]}; tokens of this topic so far {sum(x[6] for x in topics):,} in, "
                   f"{sum(x[7] for x in topics):,} out")
    out += [f"note: {x}" for x in notes + list(c.get("notes") or [])]

    def shown(d: dict) -> str:
        return table.short(d["coll"], d["path"]) if brief else d["uri"]

    def line_of(r) -> list[str]:
        d = docs[r[0]]
        flag = "" if r[4] else "  [unverified: the quote was not found in the text]"
        q = f' "{r[3]}"' if r[3] else ""
        where = f"line {r[2]}:" if r[2] else ""
        if note:
            note(d["coll"], d["path"], [r[2]] if r[2] else [])
        if brief:
            text = f': "{cards_query.cut(r[3])}"' if r[3] else ""
            return [f"{shown(d)}: {cards_query.verdict(r[4], r[2])}{text}"]
        return [f"{d['uri']}  {d['title']}", f"   {where}{q}{flag}" + (f"  ({r[5]})" if r[5] else "")]

    if yes:
        out.append(f"\nYes ({len(yes)}):")
        for k, r in enumerate(yes[:LIST_MAX], 1):
            a, *b = line_of(r)
            out += [f"{k}. {a}", *b]
        if len(yes) > LIST_MAX:
            out.append(f"... and {len(yes) - LIST_MAX} more (narrow with `path`)")
    uns = sorted(by.get("unsure", []), key=lambda r: docs[r[0]]["path"])
    if uns:
        out.append(f"\nUnsure ({len(uns)}): read these yourself")
        for r in uns[:LIST_MAX]:
            a, *b = line_of(r)
            out += [f"- {a}", *b]
    if n_un:
        out.append(f"\nNot judged ({n_un}): the list above may miss these")
        why = {"pending": "not reached (a limit stopped the pass)", "failed": "the model call failed",
               "no_text": "no text on this server", "over_cap": "past KI_SCAN_MAX_CANDIDATES (weaker matches)",
               "changed": "changed since it was judged", "no_card": "no index card of the present schema",
               "cut": "no such provision in the part of it the card was made from"}
        for k, rs in unjudged.items():
            if not rs:
                continue
            out.append(f"{why[k]} ({len(rs)}):")
            for r in sorted(rs, key=lambda r: docs[r[0]]["path"])[:LIST_MAX]:
                d = docs[r[0]]
                if note:
                    note(d["coll"], d["path"], [])
                out.append(f"  {shown(d)}" + (f"  ({r[6][:120]})" if k in ("failed", "no_card", "cut") and r[6] else ""))
            if len(rs) > LIST_MAX:
                out.append(f"  ... and {len(rs) - LIST_MAX} more")
        if unjudged["pending"] or unjudged["failed"] or unjudged["no_text"]:
            out.append("To go on: the same call with `continue: true` (a new pass judges only what is left).")
        if held:
            out.append("Read these yourself, or search in them; the next build makes the missing cards.")
        elif unjudged["changed"]:
            out.append("A changed document is judged again by the next call.")
    no = sorted(by.get("no", []), key=lambda r: (docs[r[0]]["coll"], docs[r[0]]["path"]))
    what = "documents whose card names no such provision" if held else "candidates judged no"
    out.append(f"\nNo: {len(no)} {what}" + (" (listed below)" if no and show_no
                                            else " (`show_no: true` lists them)" if no else ""))
    if show_no:
        for r in no[:LIST_MAX]:
            d = docs[r[0]]
            if note:
                note(d["coll"], d["path"], [])
            out.append(f"  {shown(d)}" + (f"  ({r[5]})" if r[5] and not brief else ""))
    if not yes and not uns:
        out.append("(no document says yes)")
    return "\n".join(out)
