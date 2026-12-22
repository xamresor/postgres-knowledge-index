#!/usr/bin/env python3
"""Fill the index cards (add-on `docs-cards`, Knowledge Index, BSL 1.1): one model call per document.

At the end of `ki build` / `ki update` (plugin `build`), for each project with a schema file
(cards_schema.py) and each of its documents that is new or changed (by content hash) or whose schema
changed, one call to the owner's model fills the card. The document goes into the prompt with its
lines numbered, together with the schema; nothing else (no question of anyone).

The model:
  KI_CARDS_CMD     a command; it reads the prompt on stdin and prints the answer (a JSON object). The
                   JSON of `claude -p --output-format json` is understood too (its `result` and `usage`).
  KI_CARDS_URL     else an OpenAI-compatible chat endpoint (base URL, e.g. http://127.0.0.1:11434/v1),
  KI_CARDS_KEY     with its key (optional) and
  KI_CARDS_MODEL   the model name.
Only the standard library talks to it.

Every value carries its evidence: a line number and a verbatim quote. A script then looks for the quote
in the document at that line (KI_CARDS_QUOTE_WINDOW lines around it), else anywhere in the document (the
line is corrected then). A quote that is not in the text leaves the value `unverified`; the tool shows it so.

Limits (each one a setting, read through one function below): characters per document (a longer one is
cut to its head and tail, and the card says which lines the model did not read), calls per build, calls
side by side, a token budget per build, attempts per document. A failed call (an error, no JSON, a
timeout) is recorded on the document and tried again at the next build, up to the attempts; the build
itself never fails because of the model.

CLI: cards_build.py build [--project P] [--dry-run]    (Postgres: KI_DATABASE_URL)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import cards_schema  # noqa: E402  (puts bin/ on the path)


# ============================================================================ settings
# Read through bin/tuning.py (registry, `ki settings show`): the env variables work as before; the ones marked
# per project also take the project's value from ki.projects.toml or its profile.
def _int(key: str, project: str | None = None) -> int:
    import tuning  # noqa: PLC0415
    return int(tuning.value(key, project))


def max_chars(project: str | None = None) -> int:
    """KI_CARDS_MAX_CHARS (per project): characters of numbered text one prompt holds; a longer document is cut."""
    return _int("cards_max_chars", project)


def max_calls() -> int:
    """KI_CARDS_MAX_CALLS: model calls of one build; the rest wait for the next build. 0 = no card is filled."""
    return _int("cards_max_calls")


def jobs() -> int:
    """KI_CARDS_JOBS: model calls side by side."""
    return _int("cards_jobs")


def budget() -> int:
    """KI_CARDS_BUDGET: tokens (in + out) one build may spend; no new call starts past it. 0 = no limit."""
    return _int("cards_budget")


def attempts(project: str | None = None) -> int:
    """KI_CARDS_ATTEMPTS (per project): failed tries of one document (same content, same schema) before it is
    left alone."""
    return _int("cards_attempts", project)


def timeout() -> int:
    """KI_CARDS_TIMEOUT: seconds one model call may take."""
    return _int("cards_timeout")


def quote_window(project: str | None = None) -> int:
    """KI_CARDS_QUOTE_WINDOW (per project): lines around the stated line where the quote is looked for first."""
    return _int("cards_quote_window", project)


HEAD_SHARE = 0.7     # of a cut document: this much from the start, the rest from the end
QUOTE_CHARS = 400
VALUE_CHARS = 300
LIST_ITEMS = 30


# ============================================================================ the prompt
def number_lines(text: str, limit: int) -> tuple[str, str]:
    """The text with `N: ` before each line, at most `limit` characters. A longer text keeps its head
    (HEAD_SHARE) and its tail, with one marker line between; the line numbers stay those of the whole
    document. -> (numbered text, '' or which lines were left out)."""
    lines = text.split("\n")
    longest = max(200, limit // 4)
    rows = [f"{i}: {ln[:longest]}" for i, ln in enumerate(lines, 1)]
    total = sum(len(r) + 1 for r in rows)
    if total <= limit:
        return "\n".join(rows), ""
    head, size = [], 0
    for r in rows:
        if size + len(r) + 1 > limit * HEAD_SHARE:
            break
        head.append(r)
        size += len(r) + 1
    tail, size = [], 0
    for r in reversed(rows[len(head):]):
        if size + len(r) + 1 > limit * (1 - HEAD_SHARE):
            break
        tail.append(r)
        size += len(r) + 1
    tail.reverse()
    first, last = len(head) + 1, len(rows) - len(tail)
    cut = f"lines {first}-{last} of {len(rows)} not read (document longer than {limit} characters)"
    return "\n".join(head + [f"[... {cut} ...]"] + tail), cut


SYSTEM = ("You fill a catalog card for one document. You answer with ONE JSON object and nothing else: "
          "no text before or after it, no code fences.")

PROMPT = """Fill the catalog card of the document below.{about}

Answer with one JSON object of this shape:
{{"fields": {{"<field name>": {{"value": "...", "line": <line number>, "quote": "<words copied from that line>"}}}},
 "checks": {{"<item name>": {{"section": "<section number or heading>", "line": <line number>, "quote": "<words copied from that line>"}}}}}}

Rules:
- Every value needs the number of the line where the document says it, and a quote of at most 30 words
  copied exactly from the document: no paraphrase, no "..." inside, no line numbers in the quote.
- A field the document does not state: leave it out. Never guess.
- A list field: "value" is a list of objects, each {{"value", "line", "quote"}}.
- A date field: the value as YYYY-MM-DD when the day is known, else as the document writes it.
- A number field: the number only, with its unit or currency in front of or after it.
- An enum field: exactly one of its allowed values.
- A checklist item goes into "checks" only when the document has such a provision; leave the others out.

Fields:
{fields}

Checklist:
{checks}

DOCUMENT {path} (each line starts with its number and ": ")
{text}"""


def prompt(schema: cards_schema.Schema, path: str, numbered: str) -> str:
    fields = "\n".join(f"- {f.name} ({f.type}{': one of ' + ', '.join(f.values) if f.type == 'enum' else ''}): "
                       f"{f.ask}" for f in schema.fields) or "(none)"
    checks = "\n".join(f"- {c.name}: {c.ask}" for c in schema.checks) or "(none)"
    about = f" The documents: {schema.about}" if schema.about else ""
    return PROMPT.format(about=about, fields=fields, checks=checks, path=path, text=numbered)


# ============================================================================ the model
class ModelError(Exception):
    pass


class Model:
    """The owner's model: a command (KI_CARDS_CMD) or an OpenAI-compatible endpoint (KI_CARDS_URL)."""

    def __init__(self, cmd: str = "", url: str = "", key: str = "", model: str = ""):
        self.cmd, self.url, self.key, self.model = cmd, url.rstrip("/"), key, model

    @property
    def name(self) -> str:
        return self.model or (shlex.split(self.cmd)[0] if self.cmd else "")

    def ask(self, text: str, system: str = SYSTEM) -> tuple[str, dict]:
        """-> (the answer text, usage {"in": tokens, "out": tokens, "estimated": bool}). `system`: the
        first line of the prompt (the topic pass of cards_scan.py has its own)."""
        if self.cmd:
            return self._ask_cmd(text, system)
        return self._ask_http(text, system)

    def _ask_cmd(self, text: str, system: str = SYSTEM) -> tuple[str, dict]:
        try:
            p = subprocess.run(shlex.split(self.cmd), input=system + "\n\n" + text, capture_output=True,
                               text=True, timeout=timeout())
        except subprocess.TimeoutExpired as e:
            raise ModelError(f"no answer within {timeout()} s") from e
        except OSError as e:
            raise ModelError(f"the command does not run: {e}") from e
        if p.returncode != 0:
            raise ModelError(f"the command ended with {p.returncode}: {(p.stderr or p.stdout).strip()[:200]}")
        out, usage = p.stdout, {}
        try:   # the JSON of `claude -p --output-format json`: the answer is its `result`
            wrap = json.loads(out)
            if isinstance(wrap, dict) and isinstance(wrap.get("result"), str) and "fields" not in wrap \
                    and "verdict" not in wrap:
                if wrap.get("is_error"):
                    raise ModelError(f"the model said: {wrap['result'][:200]}")
                u = wrap.get("usage") or {}
                usage = {"in": int(u.get("input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
                         + int(u.get("cache_read_input_tokens") or 0),
                         "out": int(u.get("output_tokens") or 0)}
                out = wrap["result"]
        except (ValueError, TypeError):
            pass
        return out, usage or _estimate(text, out)

    def _ask_http(self, text: str, system: str = SYSTEM) -> tuple[str, dict]:
        url = self.url if self.url.endswith("/chat/completions") else f"{self.url}/chat/completions"
        body = json.dumps({"model": self.model, "temperature": 0,
                           "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": text}]}).encode()
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=timeout()) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise ModelError(f"HTTP {e.code}: {e.read()[:200]!r}") from e
        except (OSError, ValueError) as e:
            raise ModelError(f"the endpoint did not answer: {e}") from e
        try:
            out = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as e:
            raise ModelError("the endpoint's answer has no choices[0].message.content") from e
        u = data.get("usage") or {}
        usage = {"in": int(u.get("prompt_tokens") or 0), "out": int(u.get("completion_tokens") or 0)}
        return out, usage if usage["in"] or usage["out"] else _estimate(text, out)


def _estimate(prompt_text: str, answer: str) -> dict:
    return {"in": len(prompt_text) // 4, "out": len(answer) // 4, "estimated": True}


def model_from_env() -> Model | None:
    """KI_CARDS_CMD, else KI_CARDS_URL with KI_CARDS_KEY and KI_CARDS_MODEL (server settings, bin/tuning.py)."""
    import tuning  # noqa: PLC0415
    cmd = tuning.value("cards_cmd").strip()
    url = tuning.value("cards_url").strip()
    if not cmd and not url:
        return None
    return Model(cmd, url, tuning.value("cards_key"), tuning.value("cards_model"))


def parse_answer(text: str) -> dict:
    """The JSON object of an answer (fences and words around it are tolerated). Raises ValueError."""
    s = text.strip()
    start = s.find("{")
    if start < 0:
        raise ValueError("the answer holds no JSON object")
    try:   # the first whole object; words after it (a note, a closing fence) are left
        data, _end = json.JSONDecoder().raw_decode(s, start)
    except ValueError as e:
        raise ValueError(f"the answer holds no valid JSON object: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("fields", {}), dict) \
            or not isinstance(data.get("checks", {}), dict):
        raise ValueError("the answer is not {\"fields\": {...}, \"checks\": {...}}")
    return data


# ============================================================================ evidence
_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-",
                         "\u2014": "-", "\u00a0": " ", "\u2026": "..."})
_LINE_NO = re.compile(r"^\s*\d+:\s")


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).translate(_QUOTES).lower()
    return re.sub(r"\s+", " ", s).strip()


def _parts(quote: str) -> list[str]:
    q = _LINE_NO.sub("", quote or "")
    q = norm(q).strip(" \"'`.,;:")
    return [p.strip(" \"'`.,;:") for p in q.split("...") if len(p.strip(" \"'`.,;:")) >= 3]


def _in_order(hay: str, parts: list[str]) -> int:
    """Where the first part starts when all parts occur in order, else -1."""
    at, first = 0, -1
    for p in parts:
        i = hay.find(p, at)
        if i < 0:
            return -1
        first = i if first < 0 else first
        at = i + len(p)
    return first


class Text:
    """A document for the quote check: its normalised lines and their joined form."""

    def __init__(self, text: str):
        self.lines = [norm(ln) for ln in text.split("\n")]
        self.starts, at = [], 0
        for ln in self.lines:
            self.starts.append(at)
            at += len(ln) + 1
        self.joined = " ".join(self.lines)

    def find(self, quote: str, line, window: int) -> tuple[bool, int | None]:
        """(the quote is in the text, the line it starts on). Near the stated line first (a quote may run
        over line ends), then anywhere."""
        parts = _parts(quote)
        try:
            line = int(line)
        except (TypeError, ValueError):
            line = None
        if not parts:
            return False, line if line and 1 <= line <= len(self.lines) else None
        if line and 1 <= line <= len(self.lines):
            lo, hi = max(1, line - window), min(len(self.lines), line + window)
            near = " ".join(self.lines[lo - 1:hi])
            i = _in_order(near, parts)
            if i >= 0:
                return True, self._line_at(self.starts[lo - 1] + i)
        i = _in_order(self.joined, parts)
        if i >= 0:
            return True, self._line_at(i)
        return False, line if line and 1 <= line <= len(self.lines) else None

    def _line_at(self, pos: int) -> int:
        import bisect
        return bisect.bisect_right(self.starts, pos)


_MONTHS = {m: i for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july", "august",
                                        "september", "october", "november", "december"), 1)}


def to_day(value: str) -> dt.date | None:
    s = norm(value).replace(",", " ")
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", s)
    try:
        if m:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.search(r"\b(\d{1,2})[./](\d{1,2})[./](\d{4})\b", s)        # 01.06.2010: day first
        if m:
            return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        m = re.search(r"\b([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?\s+(\d{4})\b", s)   # June 1 2010
        if m and m.group(1) in _MONTHS:
            return dt.date(int(m.group(3)), _MONTHS[m.group(1)], int(m.group(2)))
        m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:day of\s+)?([a-z]+)\s+(\d{4})\b", s)   # 1 June 2010
        if m and m.group(2) in _MONTHS:
            return dt.date(int(m.group(3)), _MONTHS[m.group(2)], int(m.group(1)))
    except ValueError:
        return None
    return None


def to_num(value: str) -> float | None:
    m = re.search(r"-?\d[\d,\s]*(?:\.\d+)?", value or "")
    if not m:
        return None
    try:
        return float(re.sub(r"[,\s]", "", m.group(0)))
    except ValueError:
        return None


def values(card: dict, schema: cards_schema.Schema, text: Text, window: int) -> list[dict]:
    """The rows of doc_card_values from a parsed answer, each checked against the text. Names that are not
    in the schema and values of the wrong shape are dropped."""
    rows: list[dict] = []

    def evidence(item) -> tuple[int | None, str, bool, str]:
        if not isinstance(item, dict):
            return None, "", False, ""
        quote = str(item.get("quote") or "")[:QUOTE_CHARS]
        ok, line = text.find(quote, item.get("line"), window)
        return line, quote, ok, str(item.get("section") or "")[:120]

    for f in schema.fields:
        got = (card.get("fields") or {}).get(f.name)
        if got is None:
            continue
        if f.type == "list":
            items = got.get("value") if isinstance(got, dict) else got
            items = items if isinstance(items, list) else [got] if isinstance(got, dict) else []
        else:
            items = [got]
        seq = 0
        for item in items[:LIST_ITEMS]:
            raw = item.get("value") if isinstance(item, dict) else item
            if raw is None or isinstance(raw, (dict, list)):
                continue
            value = str(raw).strip()[:VALUE_CHARS]
            if not value:
                continue
            if f.type == "enum":
                match = next((v for v in f.values if v.lower() == value.lower()), None)
                if match is None:
                    continue          # not one of the allowed values: dropped, as a wrong name is
                value = match
            line, quote, ok, section = evidence(item)
            rows.append({"kind": "field", "name": f.name, "seq": seq, "value": value,
                         "num": to_num(value) if f.type == "number" else None,
                         "day": to_day(value) if f.type == "date" else None,
                         "section": section, "line": line, "quote": quote, "verified": ok})
            seq += 1
    for c in schema.checks:
        got = (card.get("checks") or {}).get(c.name)
        if not got or (isinstance(got, dict) and got.get("present") is False):
            continue
        line, quote, ok, section = evidence(got if isinstance(got, dict) else {})
        rows.append({"kind": "check", "name": c.name, "seq": 0, "value": "yes", "num": None, "day": None,
                     "section": section, "line": line, "quote": quote, "verified": ok})
    return rows


# ============================================================================ the build
def _collection(project: str) -> str:
    import pg_docs
    return f"{pg_docs.prefix()}-{project}"


def plan(db, schemas: dict, log) -> tuple[list[dict], dict]:
    """The documents that need a card now, and counts. Drops the cards nothing needs any more."""
    import pg_docs
    stats = {"unchanged": 0, "gave_up": 0, "unreadable": 0, "projects": 0, "schema_errors": 0}
    good = {p: s for p, s in schemas.items() if not s.errors}
    for p, s in schemas.items():
        if s.errors:
            stats["schema_errors"] += 1
            log(f"  docs-cards [{p}]: the schema {s.path} has mistakes, no card is made:")
            for e in s.errors[:10]:
                log(f"    - {e}")
    with db.transaction():
        db.execute("DELETE FROM doc_cards c USING doc_documents d WHERE d.id = c.doc_id AND NOT d.active")
        db.execute("DELETE FROM doc_cards WHERE NOT project = ANY(%s)", (sorted(schemas),))
    todo = []
    for project, schema in sorted(good.items()):
        row = db.execute("SELECT path FROM doc_collections WHERE name = %s", (_collection(project),)).fetchone()
        if not row:
            log(f"  docs-cards [{project}]: no indexed docs of this project")
            continue
        stats["projects"] += 1
        files = pg_docs.read_collection(row[0])
        docs = db.execute(
            "SELECT d.id, d.path, d.hash, c.hash, c.schema_fp, c.status, c.try_key, c.attempts "
            "FROM doc_documents d LEFT JOIN doc_cards c ON c.doc_id = d.id "
            "WHERE d.collection = %s AND d.active ORDER BY d.path", (_collection(project),)).fetchall()
        drop = []
        for doc_id, path, h, c_hash, c_fp, status, try_key, tries in docs:
            if not schema.includes(path):
                if status is not None:
                    drop.append(doc_id)
                continue
            if status == "ok" and c_hash == h and c_fp == schema.fp:
                stats["unchanged"] += 1
                continue
            key = f"{h}:{schema.fp}"
            if try_key == key and tries >= attempts(project):
                stats["gave_up"] += 1
                continue
            f = files.get(path)
            if not f or f["hash"] != h:
                stats["unreadable"] += 1      # the staged file changed or went since the docs sync
                continue
            todo.append({"doc_id": doc_id, "project": project, "path": path, "hash": h, "schema": schema,
                         "content": f["content"], "key": key, "tries": tries if try_key == key else 0})
        if drop:
            with db.transaction():
                db.execute("DELETE FROM doc_cards WHERE doc_id = ANY(%s)", (drop,))
    db.commit()
    return todo, stats


def fill(job: dict, model: Model) -> dict:
    """One model call for one document. Never raises: a failure is a result."""
    numbered, cut = number_lines(job["content"], max_chars(job["project"]))
    text = prompt(job["schema"], f"{_collection(job['project'])}/{job['path']}", numbered)
    t0 = time.monotonic()
    usage: dict = {}
    try:
        answer, usage = model.ask(text)
        card = parse_answer(answer)
        rows = values(card, job["schema"], Text(job["content"]), quote_window(job["project"]))
        return {"ok": True, "rows": rows, "cut": cut, "usage": usage, "sec": time.monotonic() - t0}
    except (ModelError, ValueError) as e:     # a failed answer still cost its tokens
        error = str(e)
    except Exception as e:  # noqa: BLE001 — a build never fails because of the model
        error = f"{type(e).__name__}: {e}"
    return {"ok": False, "error": error[:300], "cut": cut, "usage": usage, "sec": time.monotonic() - t0}


def store(db, job: dict, res: dict, model_name: str) -> None:
    """Write one result: the card and its values, or the failure. A failure keeps an older good card."""
    u = res.get("usage") or {}
    with db.transaction():
        if res["ok"]:
            db.execute(
                "INSERT INTO doc_cards (doc_id, project, hash, schema_fp, status, error, try_key, attempts, cut, "
                "model, tokens_in, tokens_out, made_at) VALUES (%s, %s, %s, %s, 'ok', '', %s, 0, %s, %s, %s, %s, now()) "
                "ON CONFLICT (doc_id) DO UPDATE SET project = EXCLUDED.project, hash = EXCLUDED.hash, "
                "schema_fp = EXCLUDED.schema_fp, status = 'ok', error = '', try_key = EXCLUDED.try_key, attempts = 0, "
                "cut = EXCLUDED.cut, model = EXCLUDED.model, tokens_in = EXCLUDED.tokens_in, "
                "tokens_out = EXCLUDED.tokens_out, made_at = now()",
                (job["doc_id"], job["project"], job["hash"], job["schema"].fp, job["key"], res["cut"], model_name,
                 int(u.get("in") or 0), int(u.get("out") or 0)))
            db.execute("DELETE FROM doc_card_values WHERE doc_id = %s", (job["doc_id"],))
            with db.cursor().copy("COPY doc_card_values (doc_id, kind, name, seq, value, num, day, section, line, "
                                  "quote, verified) FROM STDIN") as copy:
                for r in res["rows"]:
                    copy.write_row((job["doc_id"], r["kind"], r["name"], r["seq"], r["value"], r["num"], r["day"],
                                    r["section"], r["line"], r["quote"], r["verified"]))
        else:
            db.execute(
                "INSERT INTO doc_cards (doc_id, project, status, error, try_key, attempts, cut, model) "
                "VALUES (%s, %s, 'failed', %s, %s, %s, %s, %s) ON CONFLICT (doc_id) DO UPDATE SET "
                "error = EXCLUDED.error, try_key = EXCLUDED.try_key, attempts = EXCLUDED.attempts, "
                "model = EXCLUDED.model",
                (job["doc_id"], job["project"], res["error"], job["key"], job["tries"] + 1, res["cut"], model_name))


def build(db, log=print, projects: list[str] | None = None, dry: bool = False, model: Model | None = None) -> dict:
    """Fill the cards that are missing or old. -> counts. Postgres only."""
    import pg
    pg.migrate(db)
    schemas = cards_schema.all_schemas()
    if projects:
        schemas = {p: s for p, s in schemas.items() if p in projects}
    if not schemas:
        log(f"  docs-cards: no schema file in {cards_schema.folder()} (<project>.toml): no card to make")
    todo, stats = plan(db, schemas, log)
    stats.update({"todo": len(todo), "filled": 0, "failed": 0, "waiting": 0, "tokens_in": 0, "tokens_out": 0,
                  "estimated": False, "values": 0, "verified": 0, "cut": 0})
    if dry:
        chars = sum(min(len(j["content"]), max_chars(j["project"])) for j in todo)
        log(f"  docs-cards: {len(todo)} documents need a card, about {chars // 4:,} input tokens "
            f"(+ the schema per call); {stats['unchanged']} unchanged")
        return stats
    model = model or model_from_env()
    if model is None:
        if todo:
            log(f"  docs-cards: {len(todo)} documents wait for a card: set KI_CARDS_CMD, or KI_CARDS_URL and "
                f"KI_CARDS_MODEL")
        stats["waiting"] = len(todo)
        return stats
    cap, limit = max_calls(), budget()
    spent = 0
    queue = list(todo)
    started = 0
    stop_reason = ""
    with ThreadPoolExecutor(jobs()) as ex:
        running: dict = {}
        while queue or running:
            while queue and len(running) < jobs() and not stop_reason:
                if started >= cap:
                    stop_reason = f"KI_CARDS_MAX_CALLS={cap} reached"
                    break
                if limit and spent >= limit:
                    stop_reason = f"KI_CARDS_BUDGET={limit} tokens reached"
                    break
                job = queue.pop(0)
                running[ex.submit(fill, job, model)] = job
                started += 1
            if not running:
                break
            done, _ = wait(list(running), return_when=FIRST_COMPLETED)
            for fut in done:
                job = running.pop(fut)
                res = fut.result()
                u = res.get("usage") or {}
                spent += int(u.get("in") or 0) + int(u.get("out") or 0)
                stats["tokens_in"] += int(u.get("in") or 0)
                stats["tokens_out"] += int(u.get("out") or 0)
                stats["estimated"] |= bool(u.get("estimated"))
                stats["cut"] += bool(res.get("cut"))
                try:
                    store(db, job, res, model.name)
                except Exception as e:  # noqa: BLE001 — one document never stops the build
                    db.rollback()
                    res = {"ok": False, "error": f"not stored: {e}"}
                if res["ok"]:
                    stats["filled"] += 1
                    stats["values"] += len(res["rows"])
                    stats["verified"] += sum(r["verified"] for r in res["rows"])
                else:
                    stats["failed"] += 1
                    log(f"  docs-cards [{job['project']}] {job['path']}: {res['error']} (tried again at the next build)")
    stats["waiting"] = len(queue)
    est = " (estimated from characters)" if stats["estimated"] else ""
    log(f"  docs-cards: {stats['filled']} cards filled, {stats['failed']} failed, {stats['waiting']} wait for the "
        f"next build{' (' + stop_reason + ')' if stop_reason else ''}; {stats['unchanged']} unchanged; "
        f"{stats['verified']} of {stats['values']} values verified in the text; {stats['cut']} documents read in "
        f"part; tokens {stats['tokens_in']:,} in, {stats['tokens_out']:,} out{est}")
    return stats


def clear(db) -> int:
    """The add-on is off: no card (quotes are document text) stays. -> cards removed."""
    return db.execute("DELETE FROM doc_cards").rowcount


def main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="cards_build.py")
    ap.add_argument("cmd", choices=["build"])
    ap.add_argument("--project", action="append")
    ap.add_argument("--dry-run", action="store_true", help="count what would be filled and the input tokens")
    a = ap.parse_args(argv)
    import pg
    import pg_backend
    if not pg_backend.on():
        print("docs-cards works in Postgres mode only (KI_DATABASE_URL)", file=sys.stderr)
        return 2
    db = pg.connect()
    try:
        build(db, projects=a.project, dry=a.dry_run)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
