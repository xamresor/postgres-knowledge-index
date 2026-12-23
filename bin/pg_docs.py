#!/usr/bin/env python3
"""Docs search in Postgres: the part of qmd that the KI uses, on its own tables.

Why this module exists
----------------------
The file backend hands the docs to qmd: `qmd update` indexes the staged folders into a SQLite file,
`qmd embed` adds vectors, and every docs search and `docs_get` runs through qmd. This backend keeps the
same data in Postgres (bin/pg_migrations/020_docs.sql) and answers the same way, so bin/ki_core.py can
switch with `KI_DATABASE_URL` and print the same text.

Ported from qmd 2.5.3 (MIT licensed, github.com/tobi/qmd), dist/store.js, function for function:
  path names        handelize, extractTitle, getDocid
  keyword search    searchFTS: FTS5 `porter unicode61` (bin/pg_lex.py) and bm25(1.5, 4.0, 1.0) in SQL
  vector search     searchVec: the 3 x limit nearest chunks, then the documents, best chunk per file
  fusion            structuredSearch without the reranker: reciprocalRankFusion (k = 60, first list
                    twice the weight, top-rank bonus), 40 candidates, best chunk by keyword overlap
  chunks            chunkDocument (break-point scoring, code fences kept whole)
  snippets          extractSnippet with the `@@ -start,count @@ (N before, M after)` header
  get               the `qmd get` CLI: qmd:// paths, #docid, collection/path, a path ending, a file name

Positions and lengths are counted in UTF-16 code units, as JavaScript counts them, so chunk positions
and snippet cuts land where qmd's land also in a text with emoji.

Known differences from qmd (on purpose or not worth the code):
  * Several collections in one search: each sub-query searches their union once. qmd's MCP worker made
    one list per collection; the qmd CLI searched every collection and dropped the others afterwards.
    For one collection, or for all default collections, the three agree.
  * The searched collections are filtered inside the ranking. qmd ranks the whole index, takes the first
    200 documents (or 60 chunks) and filters those, so a small collection beside a large one lost its hits.
  * Vectors of a deleted document's content are dropped at the end of a build. qmd kept them in its
    vector table, where they took places among the nearest chunks and then were filtered out.
  * The embedding chunks are qmd's first, character-based pass (2,700 characters, 15% overlap). qmd then
    split a chunk again when its tokenizer counted more than 900 tokens; that needs the model's
    tokenizer and did not happen once in the real corpus (tests/test_pg_docs.py checks the positions).
  * CJK text is not spaced into single characters before indexing; no reranker (KI_DOCS_MODE=full);
    no path contexts; symbolic links in a docs folder are skipped.

CLI: `pg_docs.py sync <stage> [<contract stage>]` (what bin/ki runs), `pg_docs.py status`.
"""
from __future__ import annotations
import ki_env  # noqa: F401  (the old KB_* names still work: bin/ki_env.py)

import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata

import embed_client
from parsers import _tables
import pg
import pg_backend
import pg_lex
import tuning
import vector_key

try:
    import psycopg
except ImportError:  # the file backend runs without it
    psycopg = None

K1, B = 1.2, 0.75                     # FTS5 bm25 constants
FIELD_WEIGHTS = (1.5, 4.0, 1.0)       # filepath, title, body: qmd's bm25(documents_fts, 1.5, 4.0, 1.0)
RRF_K = 60
CANDIDATES = 40                       # qmd RERANK_CANDIDATE_LIMIT
CHUNK_CHARS, CHUNK_OVERLAP, CHUNK_WINDOW = 3600, 540, 800          # chunkDocument
EMBED_CHARS, EMBED_OVERLAP, EMBED_WINDOW = 2700, 405, 600          # chunkDocumentByTokens, first pass
EXCLUDE_DIRS = {"node_modules", ".git", ".cache", "vendor", "dist", "build"}
JS_SPACE = pg_lex._JS_SPACE


# ============================================================================ connection, settings
def enabled() -> bool:
    """The Postgres backend is on (bin/pg_backend.py: KI_DATABASE_URL set, psycopg importable)."""
    return pg_backend.on()


def keep_text() -> bool:
    """The add-on `docs-text` is on: the server keeps the document text (and word positions) for
    snippets, `docs_get` and phrase search. Off (the default) the index holds no text (CONTRIBUTING.md, hard rule)."""
    import addons
    return addons.on("docs-text")


def docs_timeout(projects=()) -> float:
    """Setting `docs_timeout` (KI_DOCS_TIMEOUT, bin/tuning.py): seconds one docs search may run in the
    database (all its statements together), default 20. 0 = no limit. A bad server value reads as the
    default. Per project: the value of the searched projects when they agree, else the server value."""
    return float(tuning.value_for("docs_timeout", projects))


def max_words(projects=()) -> int:
    """Setting `docs_max_words` (KI_DOCS_MAX_WORDS): the most different words (or quoted phrases) one keyword
    query keeps, default 32. Over it, the shortest words are left out and the answer names them. A bad
    server value reads as the default. Per project as docs_timeout."""
    return int(tuning.value_for("docs_max_words", projects))


class TimedOut(Exception):
    """A docs search ran past KI_DOCS_TIMEOUT. The message tells the agent how to narrow the query."""

    def __init__(self, seconds: float):
        super().__init__(
            f"docs search stopped after {seconds:g} s (KI_DOCS_TIMEOUT): the query is too broad for this index. "
            f"Narrow it: fewer and rarer words, a quoted phrase, a project or scope, or mode \"vec\"")


def number_terms(project: str | None = None) -> bool:
    """Setting `docs_number_terms` (KI_DOCS_NUMBER_TERMS, per project): `on` (the default) = the keyword
    index also holds each number written with dots, dashes or slashes as one term, its digits joined
    (`2021-43-01` -> `20214301`, bin/pg_lex.py `joined_numbers`); `off` = only its parts, as FTS5 keeps them.
    Read at build time; a change is noticed by the next build, which writes the keyword terms of every
    document again (no embedding)."""
    return tuning.value("docs_number_terms", project) == "on"


def term_rule(project: str | None = None) -> str:
    """The rule the keyword terms of a document are made by, stored per collection in `meta`: a build
    under another rule writes the terms again. `porter` = FTS5 `porter unicode61` alone, the rule of every
    index built before the rule was stored."""
    return "porter+numbers" if number_terms(project) else "porter"


def _rule_key(collection: str) -> str:
    return f"docs_terms:{collection}"


def prefix() -> str:
    return os.environ.get("KI_COLLECTION", "ki")


def contract_prefix() -> str:
    return f"{prefix()}_contracts-"


def embedder():
    """The configured embedding endpoint, None for keyword search only (bin/embed_client.py)."""
    return embed_client.from_env()


def conn():
    """A pooled connection for one read (bin/pg_backend.py `conn`, a context manager)."""
    return pg_backend.conn()


# ============================================================================ text helpers
def to_units(s: str) -> str:
    """`s` as a string of UTF-16 code units (an astral character becomes two surrogates), so lengths,
    positions and slices count as in JavaScript."""
    if not s or max(s) < "\U00010000":
        return s
    b = s.encode("utf-16-le")
    return "".join(chr(b[i] | (b[i + 1] << 8)) for i in range(0, len(b), 2))


_SURROGATE = re.compile("[\ud800-\udfff]")


def from_units(u: str) -> str:
    """Back from code units; a pair cut in half becomes U+FFFD, as it does in qmd's output."""
    if not _SURROGATE.search(u):
        return u
    return u.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def js_trim(s: str) -> str:
    return s.strip(JS_SPACE)


def _letter_or_digit(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "LN"


def _emoji_to_hex(segment: str) -> str:
    """qmd emojiToHex: runs of (\\p{So}\\p{Mn}?|\\p{Sk})+ -> their So/Sk code points in hex, joined by '-'."""
    out, i, n = [], 0, len(segment)
    while i < n:
        run_start = i
        while i < n:
            cat = unicodedata.category(segment[i])
            if cat == "So":
                i += 1
                if i < n and unicodedata.category(segment[i]) == "Mn":
                    i += 1
            elif cat == "Sk":
                i += 1
            else:
                break
        if i > run_start:
            run = segment[run_start:i]
            out.append("-".join(f"{ord(c):x}" for c in run if unicodedata.category(c) in ("So", "Sk")))
        else:
            out.append(segment[i])
            i += 1
    return "".join(out)


def _clean(segment: str) -> str:
    """Runs of characters other than letters, digits and '$' become one '-'; no '-' at the ends."""
    out, dash = [], False
    for ch in segment:
        if _letter_or_digit(ch) or ch == "$":
            out.append(ch)
            dash = False
        elif not dash:
            out.append("-")
            dash = True
    return "".join(out).strip("-")


def handelize(path: str) -> str:
    """qmd handelize: the path a file gets in the index (`notes_v2.md` -> `notes-v2.md`)."""
    if not path or not js_trim(path):
        raise ValueError("handelize: path cannot be empty")
    segments = [s for s in path.split("/") if s]
    last = segments[-1] if segments else ""
    stem = re.sub(r"\.[^.]+$", "", last)
    if not any(_letter_or_digit(c) or unicodedata.category(c) in ("So", "Sk") or c == "$" for c in stem):
        raise ValueError(f'handelize: path "{path}" has no valid filename content')
    parts = path.replace("___", "/").split("/")
    out = []
    for idx, seg in enumerate(parts):
        seg = _emoji_to_hex(seg)
        if idx == len(parts) - 1:
            m = re.search(r"(\.[a-z0-9]+)$", seg, re.I)
            ext = m.group(1) if m else ""
            name = seg[:-len(ext)] if ext else seg
            seg = _clean(name) + ext
        else:
            seg = _clean(seg)
        if seg:
            out.append(seg)
    result = "/".join(out)
    if not result:
        raise ValueError(f'handelize: path "{path}" resulted in empty string after processing')
    return result


_TERM = "\n\r\u2028\u2029"   # JavaScript's line terminators: `.` stops at them, `^` and `$` (flag m) see them


def _heading(marks: str) -> re.Pattern:
    """JavaScript /^<marks>\\s+(.+)$/m in Python terms."""
    return re.compile(rf"(?:^|(?<=[{_TERM}])){marks}[{JS_SPACE}]+([^{_TERM}]+)(?=[{_TERM}]|\Z)")


_H12, _H2 = _heading("##?"), _heading("##")
_ORG_TITLE = re.compile(rf"(?:^|(?<=[{_TERM}]))#\+TITLE:[{JS_SPACE}]*([^{_TERM}]+)(?=[{_TERM}]|\Z)", re.I)
_ORG_HEAD = re.compile(rf"(?:^|(?<=[{_TERM}]))\*+[{JS_SPACE}]+([^{_TERM}]+)(?=[{_TERM}]|\Z)")


def extract_title(content: str, filename: str) -> str:
    """qmd extractTitle: the first `#` or `##` heading of a Markdown file, else the file name."""
    ext = filename[filename.rfind("."):].lower() if "." in filename else ""
    title = None
    if ext == ".md":
        m = _H12.search(content)
        if m:
            title = js_trim(m.group(1))
            if title in ("📝 Notes", "Notes"):
                nxt = _H2.search(content)
                if nxt:
                    title = js_trim(nxt.group(1))
    elif ext == ".org":
        m = _ORG_TITLE.search(content) or _ORG_HEAD.search(content)
        title = js_trim(m.group(1)) if m else None
    if title:
        return title
    base = re.sub(r"\.[^.]+$", "", filename).split("/")[-1]
    return base or filename


def docid(h: str) -> str:
    return h[:6]


# ============================================================================ chunks
_BREAKS = [
    (re.compile(r"\n#(?!#)"), 100), (re.compile(r"\n#{2}(?!#)"), 90), (re.compile(r"\n#{3}(?!#)"), 80),
    (re.compile(r"\n#{4}(?!#)"), 70), (re.compile(r"\n#{5}(?!#)"), 60), (re.compile(r"\n#{6}(?!#)"), 50),
    (re.compile(r"\n```"), 80), (re.compile(rf"\n(?:---|\*\*\*|___)[{JS_SPACE}]*\n"), 60),
    (re.compile(r"\n\n+"), 20), (re.compile(r"\n[-*]\s"), 5), (re.compile(r"\n\d+\.\s"), 5),
    (re.compile(r"\n"), 1),
]


def _break_points(text: str) -> list[tuple[int, int]]:
    seen: dict[int, int] = {}
    for pattern, score in _BREAKS:
        for m in pattern.finditer(text):
            if score > seen.get(m.start(), -1):
                seen[m.start()] = score
    return sorted(seen.items())


def _code_fences(text: str) -> list[tuple[int, int]]:
    regions, start = [], None
    for m in re.finditer(r"\n```", text):
        if start is None:
            start = m.start()
        else:
            regions.append((start, m.end()))
            start = None
    if start is not None:
        regions.append((start, len(text)))
    return regions


def _best_cutoff(points, target: int, window: int, fences, decay: float = 0.7) -> int:
    best_score, best = -1.0, target
    start = target - window
    for pos, score in points:
        if pos < start:
            continue
        if pos > target:
            break
        if any(f0 < pos < f1 for f0, f1 in fences):
            continue
        d = (target - pos) / window if window else 0.0
        final = score * (1.0 - d * d * decay)
        if final > best_score:
            best_score, best = final, pos
    return best


def _chunk_units(u: str, max_chars: int, overlap: int, window: int) -> list[tuple[str, int]]:
    if len(u) <= max_chars:
        return [(u, 0)]
    points, fences = _break_points(u), _code_fences(u)
    chunks: list[tuple[str, int]] = []
    pos = 0
    while pos < len(u):
        target = min(pos + max_chars, len(u))
        end = target
        if end < len(u):
            cut = _best_cutoff(points, target, window, fences)
            if pos < cut <= target:
                end = cut
        if end <= pos:
            end = min(pos + max_chars, len(u))
        chunks.append((u[pos:end], pos))
        if end >= len(u):
            break
        nxt = end - overlap
        pos = end if nxt <= chunks[-1][1] else nxt
    return chunks


def chunk_document(content: str, max_chars: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP,
                   window: int = CHUNK_WINDOW) -> list[tuple[str, int]]:
    """qmd chunkDocument -> [(text, position in UTF-16 units)]."""
    return [(from_units(t), p) for t, p in _chunk_units(to_units(content), max_chars, overlap, window)]


EMBED_MAX_TOKENS = 900


def chunk_for_embedding(content: str, count_tokens=None) -> list[tuple[str, int]]:
    """The chunks qmd embeds (chunkDocumentByTokens): a character pass at ~3 characters per token,
    then a chunk over 900 tokens is split again at its real characters per token. `count_tokens`
    (texts -> token counts, without the special tokens) comes from the embedding endpoint; without
    it the second step is skipped."""
    first = _chunk_units(to_units(content), EMBED_CHARS, EMBED_OVERLAP, EMBED_WINDOW)
    if count_tokens is None:
        return [(from_units(t), p) for t, p in first]
    out: list[tuple[str, int]] = []

    def push(u: str, pos: int, tokens: int | None = None) -> None:
        if tokens is None:
            # a token is one unit at least: a shorter text cannot be over the limit
            tokens = (count_tokens([from_units(u)]) or [0])[0] if len(u) > EMBED_MAX_TOKENS else 0
        if tokens <= EMBED_MAX_TOKENS or len(u) <= 1:
            out.append((from_units(u), pos))
            return
        cpt = len(u) / tokens
        safe = math.floor(EMBED_MAX_TOKENS * cpt * 0.95)
        if safe < 1:
            safe = len(u) // 2
        safe = max(1, min(len(u) - 1, safe))
        overlap = 0 if safe <= 1 else max(0, min(safe - 1, math.floor(EMBED_OVERLAP * cpt / 2)))
        window = max(0, math.floor(EMBED_WINDOW * cpt / 2))
        sub = _chunk_units(u, safe, overlap, window)
        if len(sub) <= 1 or len(sub[0][0]) == len(u):
            sub = _chunk_units(u, max(1, len(u) // 2), 0, 0)
        if len(sub) <= 1 or len(sub[0][0]) == len(u):
            out.append((from_units(u), pos))   # qmd cuts it to 900 tokens with the tokenizer here
            return
        for t, p in sub:
            push(t, pos + p)

    for t, p in first:
        push(t, p)
    return out


# ---------------------------------------------------------------------------- chunks by section
# The default since 2026-11-28 (KI_CHUNKING=qmd brings qmd's chunks back): instead of qmd's 900-token chunks with an
# overlap, a chunk is one section of the document, or a few of its paragraphs, with the path of its
# headings in front ("Server › Ports"). Why: a vector then stands for one topic; a chunk stays under
# the ~512 tokens the model reads well; and an edit changes only the chunk it is in, since the borders
# follow headings and blank lines, not a running length. Code fences and tables are never cut inside a
# line group: a long table is cut by rows and each piece repeats the header.
SECTION_TARGET = 1200     # characters a chunk is packed up to (~300-400 tokens)
SECTION_LOW = 200         # a shorter chunk joins the chunk before it
SECTION_JOINED_MAX = 1600
_HEADING_LINE = re.compile(r"^(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}")


def _cut_block(lines: list[str], target: int) -> list[list[str]]:
    """A block longer than `target` cut at line ends; a table repeats its two header lines."""
    head: list[str] = []
    if len(lines) > 2 and lines[0].lstrip().startswith("|") and _TABLE_RULE.match(lines[1]):
        head, lines = lines[:2], lines[2:]
    room = max(1, target - sum(len(h) + 1 for h in head))
    out, cur, size = [], [], 0
    for line in lines:
        if cur and size + len(line) + 1 > room:
            out.append(head + cur)
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 1
    if cur:
        out.append(head + cur)
    return out


def chunk_sections(content: str, target: int = SECTION_TARGET, low: int = SECTION_LOW) -> list[tuple[str, int]]:
    """-> [(text to embed, position of its body in the document)]. See the note above."""
    path: list[tuple[int, str]] = []
    # blocks: (heading path, lines, position); a block is a paragraph, a list, a table or a whole fence
    blocks: list[tuple[tuple[str, ...], list[str], int]] = []
    cur: list[str] = []
    cur_pos = pos = 0
    fence = False

    def close() -> None:
        nonlocal cur
        if cur:
            blocks.append((tuple(t for _, t in path), cur, cur_pos))
            cur = []

    for line in content.split("\n"):
        start, pos = pos, pos + len(line) + 1
        if line.lstrip().startswith("```"):
            if not fence and cur:
                close()
            if not cur:
                cur_pos = start
            cur.append(line)
            fence = not fence
            if not fence:
                close()
            continue
        if fence:
            cur.append(line)
            continue
        m = _HEADING_LINE.match(line)
        if m:
            close()
            level = len(m.group(1))
            path[:] = [p for p in path if p[0] < level] + [(level, m.group(2).strip())]
            continue
        if not line.strip():
            close()
            continue
        if not cur:
            cur_pos = start
        cur.append(line)
    close()

    chunks: list[tuple[tuple[str, ...], str, int]] = []
    open_path, open_lines, open_pos = None, [], 0

    def flush() -> None:
        nonlocal open_path, open_lines
        if open_lines:
            chunks.append((open_path, "\n\n".join(open_lines), open_pos))
        open_path, open_lines = None, []

    for heads, lines, at in blocks:
        text = "\n".join(lines)
        if len(text) > target:
            flush()
            chunks += [(heads, "\n".join(piece), at) for piece in _cut_block(lines, target)]
            continue
        if open_path != heads or sum(map(len, open_lines)) + len(text) > target:
            flush()
            open_path, open_pos = heads, at
        open_lines.append(text)
    flush()

    joined: list[tuple[tuple[str, ...], str, int]] = []
    for heads, text, at in chunks:
        if joined and len(text) < low and len(joined[-1][1]) + len(text) <= SECTION_JOINED_MAX:
            prev = joined[-1]
            own = f"{heads[-1]}\n" if heads and heads != prev[0] else ""
            joined[-1] = (prev[0], f"{prev[1]}\n\n{own}{text}", prev[2])
        else:
            joined.append((heads, text, at))
    if not joined:
        return [(content, 0)]
    return [((" › ".join(heads) + "\n\n" + text) if heads else text, at) for heads, text, at in joined]


def embedding_chunks(content: str, count_tokens=None, project: str | None = None) -> list[tuple[str, int]]:
    """The chunks a document is embedded in: by section (the default since 2026-11-28) or qmd's (KI_CHUNKING=qmd,
    or the project's `chunking`, bin/tuning.py). Cut from the files at build time, so it works with the add-on
    `docs-text` off."""
    if tuning.value("chunking", project) == "qmd":
        return _outside_tables(content, lambda part: chunk_for_embedding(part, count_tokens),
                               lambda part: len(to_units(part)))
    return _outside_tables(content, chunk_sections, len)


_TABLE_ROWS = re.compile(re.escape(_tables.ROWS_START) + r".*?(?:" + re.escape(_tables.ROWS_END) + r"|\Z)", re.S)


def _outside_tables(content: str, chunk, size) -> list[tuple[str, int]]:
    """The chunks of a document without the rows of its tables (bin/parsers/_tables.py): their words are
    keyword terms, and a vector per twenty rows of numbers helps no question."""
    if _tables.ROWS_START not in content:
        return chunk(content)
    out, at = [], 0
    for m in [*_TABLE_ROWS.finditer(content), None]:
        part = content[at:m.start() if m else len(content)]
        if part.strip():
            shift = size(content[:at])
            out += [(text, pos + shift) for text, pos in chunk(part)]
        at = m.end() if m else at
    return out or chunk(content[:1000])


# ============================================================================ snippets
INTENT_STOP_WORDS = {
    "am", "an", "as", "at", "be", "by", "do", "he", "if", "in", "is", "it", "me", "my", "no", "of", "on",
    "or", "so", "to", "up", "us", "we", "all", "and", "any", "are", "but", "can", "did", "for", "get",
    "has", "her", "him", "his", "how", "its", "let", "may", "not", "our", "out", "the", "too", "was",
    "who", "why", "you", "also", "does", "find", "from", "have", "into", "more", "need", "show", "some",
    "tell", "that", "them", "this", "want", "what", "when", "will", "with", "your", "about", "looking",
    "notes", "search", "where", "which"}


def _js_split(s: str) -> list[str]:
    return [t for t in re.split(f"[{JS_SPACE}]+", s) if t]


def intent_terms(intent: str) -> list[str]:
    out = []
    for t in _js_split(intent.lower()):
        i, j = 0, len(t)
        while i < j and not _letter_or_digit(t[i]):
            i += 1
        while j > i and not _letter_or_digit(t[j - 1]):
            j -= 1
        t = t[i:j]
        if len(to_units(t)) > 1 and t not in INTENT_STOP_WORDS:
            out.append(t)
    return out


def extract_snippet(body: str, query: str, max_len: int = 500, chunk_pos: int | None = None,
                    chunk_len: int | None = None, intent: str | None = None) -> tuple[int, str]:
    """qmd extractSnippet -> (line of the best match, snippet with its diff-style header)."""
    u = to_units(body)
    total = u.count("\n") + 1
    search, offset = u, 0
    if chunk_pos is not None and chunk_pos >= 0:
        length = chunk_len or CHUNK_CHARS
        start = max(0, chunk_pos - 100)
        end = min(len(u), chunk_pos + length + 100)
        search = u[start:end]
        if start > 0:
            offset = u[:start].count("\n")
    lines = search.split("\n")
    terms = [to_units(t) for t in _js_split(query.lower())]
    iterms = [to_units(t) for t in intent_terms(intent)] if intent else []
    best, best_score = 0, -1.0
    for i, line in enumerate(lines):
        low = to_units(from_units(line).lower())
        score = sum(1.0 for t in terms if t in low) + sum(0.3 for t in iterms if t in low)
        if score > best_score:
            best_score, best = score, i
    if chunk_pos is not None and chunk_pos >= 0 and best_score <= 0:
        if chunk_pos == 0:
            return extract_snippet(body, query, max_len, None, None, intent)
        start = max(0, chunk_pos - 100)
        best = search[:chunk_pos - start].count("\n") if chunk_pos > start else 0
    first = max(0, best - 1)
    last = min(len(lines), best + 3)
    text = "\n".join(lines[first:last])
    if chunk_pos and chunk_pos > 0 and not js_trim(from_units(text)):
        return extract_snippet(body, query, max_len, None, None, intent)
    if len(text) > max_len:
        text = text[:max_len - 3] + "..."
    abs_start = offset + first + 1
    count = last - first
    header = f"@@ -{abs_start},{count} @@ ({abs_start - 1} before, {total - (abs_start + count - 1)} after)"
    return offset + best + 1, f"{header}\n{from_units(text)}"


def add_line_numbers(text: str, start: int = 1) -> str:
    return "\n".join(f"{start + i}: {line}" for i, line in enumerate(text.split("\n")))


# ============================================================================ fusion
def rrf(lists: list[list[dict]], weights: list[float], k: int = RRF_K, bonus: bool = True) -> list[dict]:
    """qmd reciprocalRankFusion: sum of weight / (k + rank + 1), +0.05 for a first place, +0.02 for a
    second or third. The order of equal scores is the order of first appearance (a stable sort)."""
    scores: dict[str, dict] = {}
    for li, items in enumerate(lists):
        w = weights[li] if li < len(weights) else 1.0
        for rank, r in enumerate(items):
            e = scores.get(r["file"])
            if e is None:
                scores[r["file"]] = {"result": r, "score": w / (k + rank + 1), "top": rank}
            else:
                e["score"] += w / (k + rank + 1)
                e["top"] = min(e["top"], rank)
                if "chunkPos" in r and "chunkPos" not in e["result"]:
                    # where the vector chunk is: the hit's line when the server keeps no text (2026-12-22)
                    e["result"] = {**e["result"], "chunkPos": r["chunkPos"]}
    if bonus:
        for e in scores.values():
            e["score"] += 0.05 if e["top"] == 0 else 0.02 if e["top"] <= 2 else 0.0
    ordered = sorted(scores.values(), key=lambda e: -e["score"])
    return [{**e["result"], "score": e["score"]} for e in ordered]


def _rrf_trace(lists, weights, meta, k: int = RRF_K) -> dict[str, dict]:
    """qmd buildRrfTrace: per file, every list's contribution (for explain)."""
    traces: dict[str, dict] = {}
    for li, items in enumerate(lists):
        w = weights[li] if li < len(weights) else 1.0
        for rank0, r in enumerate(items):
            rank = rank0 + 1
            c = w / (k + rank)
            detail = {"listIndex": li, **meta[li], "rank": rank, "weight": w, "backendScore": r["score"],
                      "rrfContribution": c}
            t = traces.setdefault(r["file"], {"contributions": [], "baseScore": 0.0, "topRank": rank})
            t["contributions"].append(detail)
            t["baseScore"] += c
            t["topRank"] = min(t["topRank"], rank)
    for t in traces.values():
        t["topRankBonus"] = 0.05 if t["topRank"] == 1 else 0.02 if t["topRank"] <= 3 else 0.0
        t["totalScore"] = t["baseScore"] + t["topRankBonus"]
    return traces


def _round2(x: float) -> float:
    """JavaScript Math.round(x * 100) / 100."""
    return math.floor(x * 100 + 0.5) / 100


# ============================================================================ keyword search
def _term_sql(token: str, prefix_match: bool) -> tuple[str, list]:
    if not prefix_match:
        return "term = %s", [token]
    if not token:
        return "true", []
    upper = token[:-1] + chr(ord(token[-1]) + 1)
    return "term >= %s AND term < %s", [token, upper]


def _occurrences(phrase: pg_lex.Phrase) -> tuple[str, list]:
    """SQL (doc_id, field, n) of the occurrences of one phrase: a word (all its postings, also by prefix)
    or consecutive words in one field."""
    tokens, prefix_match = phrase
    if not tokens:
        return "SELECT NULL::bigint AS doc_id, NULL::smallint AS field, 0 AS n WHERE false", []
    if len(tokens) == 1:
        cond, args = _term_sql(tokens[0], prefix_match)
        return f"SELECT doc_id, field, tf AS n FROM doc_postings WHERE {cond}", args
    if not keep_text():
        # No word positions without the add-on `docs-text`: a phrase degrades to "all its words in the
        # same field of the document"; its frequency is the rarest word's. Word order is not checked.
        sels, args = [], []
        for j, t in enumerate(tokens):
            cond, a = _term_sql(t, prefix_match and j == len(tokens) - 1)
            sels.append(f"(SELECT doc_id, field, sum(tf) AS n FROM doc_postings WHERE {cond} GROUP BY 1, 2) p{j}")
            args += a
        sql = f"SELECT p0.doc_id, p0.field, least({', '.join(f'p{j}.n' for j in range(len(tokens)))}) AS n FROM {sels[0]}"
        for j in range(1, len(tokens)):
            sql += f" JOIN {sels[j]} ON p{j}.doc_id = p0.doc_id AND p{j}.field = p0.field"
        return sql, args
    parts, args = [], []
    for j, t in enumerate(tokens):
        cond, a = _term_sql(t, prefix_match and j == len(tokens) - 1)
        parts.append(f"(SELECT doc_id, field, unnest(pos) AS x FROM doc_postings WHERE {cond}) p{j}")
        args += a
    sql = f"SELECT p0.doc_id, p0.field, count(*) AS n FROM {parts[0]}"
    for j in range(1, len(tokens)):
        sql += f" JOIN {parts[j]} ON p{j}.doc_id = p0.doc_id AND p{j}.field = p0.field AND p{j}.x = p0.x + {j}"
    return sql + " GROUP BY 1, 2", args


_WEIGHT = (f"CASE field WHEN 0 THEN {FIELD_WEIGHTS[0]}::float8 WHEN 1 THEN {FIELD_WEIGHTS[1]}::float8 "
           f"ELSE {FIELD_WEIGHTS[2]}::float8 END")


def _units(positive: list, negative: list) -> tuple[list, list[int], int]:
    """The distinct phrases of a query ("units": positive ones first, then negative ones), and for each
    positive phrase, in query order, the number of its unit. A repeated phrase is read once; it still
    counts once per time it is written, as in FTS5."""
    units: list = []
    of: dict = {}
    for ph in positive:
        if ph not in of:
            of[ph] = len(units)
            units.append(ph)
    order = [of[ph] for ph in positive]
    n_pos = len(units)
    for ph in negative:
        if ph not in of:
            of[ph] = len(units)
            units.append(ph)
    return units, order, n_pos


def _match_sql(match: str) -> tuple[list[str], str, list] | None:
    """CTEs and the select of the documents that match an FTS5 string. None when the string has no
    positive phrase.

    The CTE `occ` (u, doc_id, f) holds each unit's weighted frequency per document (see `_units`). All
    single words of the query are read in ONE pass over the postings (a join with the list of words), so
    the cost grows with the postings read, not with a join per word: one CTE per word, joined, ran for
    over 12 minutes with 20 words on 22 672 chunks (2026-12-21). A phrase of several words keeps a
    subquery of its own. The CTE `ph` (k, u) maps each positive phrase, in query order, to its unit."""
    positive, negative = pg_lex.parse_match(match)
    if not positive:
        return None
    units, order, n_pos = _units(positive, negative)
    words, branches, args = [], [], []
    for u, (tokens, prefix_match) in enumerate(units):
        if len(tokens) == 1:
            lo = tokens[0]
            # C collation: the words that start with `lo` are those in [lo, lo with its last letter + 1);
            # the word itself alone is in [lo, lo + U+0001) (a text holds no U+0000)
            hi = (lo[:-1] + chr(ord(lo[-1]) + 1)) if prefix_match else lo + "\x01"
            words.append((u, lo, hi))
        else:
            sql, a = _occurrences((tokens, prefix_match))
            branches.append(f"SELECT {u} AS u, doc_id, sum(n * {_WEIGHT}) AS f FROM ({sql}) o GROUP BY doc_id")
            args += a
    if words:
        values = ", ".join("(%s::int, %s::text COLLATE \"C\", %s::text COLLATE \"C\")" for _ in words)
        branches.insert(0, f"SELECT w.u, p.doc_id, sum(p.tf * {_WEIGHT.replace('field', 'p.field')}) AS f "
                           f"FROM (VALUES {values}) w(u, lo, hi) "
                           f"JOIN doc_postings p ON p.term >= w.lo AND p.term < w.hi GROUP BY 1, 2")
        args = [x for w in words for x in w] + args
    ph = ", ".join(f"({k}, {u})" for k, u in enumerate(order))
    ctes = [f"occ AS ({' UNION ALL '.join(branches)})", f"ph(k, u) AS (VALUES {ph})"]
    having = f"count(*) FILTER (WHERE u < {n_pos}) = {n_pos}"
    if len(units) > n_pos:
        having += f" AND count(*) FILTER (WHERE u >= {n_pos}) = 0"
    sel = f"SELECT doc_id FROM occ GROUP BY doc_id HAVING {having}"
    return ctes, sel, args


def bm25(conn, match: str, limit: int | None = None, collections: list[str] | None = None) -> list[tuple[int, float]]:
    """FTS5 `bm25(documents_fts, 1.5, 4.0, 1.0)` of every active document that matches `match`:
    [(document id, score)], best (most negative) first, ties by id. With `collections` only their documents
    are ranked and count for `limit`; the scores stay those over the whole index (idf, mean length), as
    in qmd.

    Per phrase k: idf = ln((N - hits + 0.5) / (hits + 0.5)), at least 1e-6; f = the phrase's
    occurrences weighted by field. score = -sum idf * f * (k1 + 1) / (f + k1 * (1 - b + b * D / avgdl)),
    D = the document's tokens over all fields, avgdl = the mean D, N = active documents. The sum runs in
    query order (as FTS5 adds the phrases), so the scores are the same floats as one sum written out."""
    built = _match_sql(match)
    if built is None:
        return []
    ctes, sel, args = built
    idf = ("(CASE WHEN ln((s.n - h.h + 0.5) / (h.h + 0.5)) <= 0 THEN 1e-6::float8 "
           "ELSE ln((s.n - h.h + 0.5) / (h.h + 0.5)) END)")
    if collections is not None:
        sel = f"SELECT x.doc_id FROM ({sel}) x JOIN doc_documents d ON d.id = x.doc_id WHERE d.collection = ANY(%s)"
        args = args + [list(collections)]
    term = (f"{idf} * ((o.f * {K1 + 1.0!r}::float8) / (o.f + {K1!r}::float8 * "
            f"(1 - {B!r}::float8 + {B!r}::float8 * l.ntok / (s.tok / s.n))))")
    sql = (f"WITH {', '.join(ctes)}, "
           f"s AS (SELECT count(*)::float8 AS n, sum(ntok)::float8 AS tok FROM doc_lengths), "
           f"h AS (SELECT u, count(*)::float8 AS h FROM occ GROUP BY u), m AS ({sel}) "
           f"SELECT m.doc_id, -sum({term} ORDER BY ph.k) AS score FROM m CROSS JOIN ph "
           f"JOIN occ o ON o.u = ph.u AND o.doc_id = m.doc_id JOIN h ON h.u = ph.u "
           f"JOIN doc_lengths l ON l.doc_id = m.doc_id CROSS JOIN s GROUP BY m.doc_id ORDER BY 2, 1"
           + (" LIMIT %s" if limit else ""))
    rows = conn.execute(sql, args + ([limit] if limit else [])).fetchall()
    return [(r[0], float(r[1])) for r in rows]


def _collection_set(conn, collections: list[str] | None) -> list[str]:
    """Named collections, or the default ones (include_by_default) when none are named."""
    if collections:
        return list(collections)
    return [r[0] for r in conn.execute("SELECT name FROM doc_collections WHERE include_by_default ORDER BY name")]


def _docs(conn, ids: list[int]) -> dict[int, tuple]:
    rows = conn.execute("SELECT d.id, d.collection, d.path, d.title, d.hash, c.doc FROM doc_documents d "
                        "JOIN doc_content c ON c.hash = d.hash WHERE d.id = ANY(%s)", (ids,)).fetchall()
    return {r[0]: r[1:] for r in rows}


_PART = re.compile(r'\s*(?:(AND|NOT)\s+)?("[^"]*"\*?)')


def cap_words(match: str, most: int) -> tuple[str, list[str]]:
    """An FTS5 string of `pg_lex.fts5_query` with at most `most` different positive phrases -> (the
    string, the left-out phrases as written, in query order). The longest phrases stay (the most
    specific words), ties by their place; the kept ones keep their order; negations stay."""
    parts = [(m.group(1), m.group(2)) for m in _PART.finditer(match)]
    positive = list(dict.fromkeys(p for op, p in parts if op != "NOT"))
    if len(positive) <= most:
        return match, []
    keep = set(sorted(positive, key=lambda p: (-len(p.rstrip("*")), positive.index(p)))[:most])
    out = ""
    for op, p in parts:
        if op == "NOT":
            out += f" NOT {p}"
        elif p in keep:
            out += f" AND {p}" if out else p
    return out, [p.rstrip("*").strip('"') for p in positive if p not in keep]


def _capped(query: str) -> str | None:
    """The FTS5 string of one keyword query, cut to max_words(); the left-out words are noted for the
    answer (last_dropped_words)."""
    match = pg_lex.fts5_query(query)
    if not match:
        return None
    match, dropped = cap_words(match, max_words(getattr(_LAST, "projects", ())))
    if dropped:
        _LAST.dropped = list(dict.fromkeys(getattr(_LAST, "dropped", []) + dropped))
    return match


def last_dropped_words() -> list[str]:
    """The words the keyword cap (KI_DOCS_MAX_WORDS) left out of the last search of this thread."""
    return list(getattr(_LAST, "dropped", []))


def _arm(conn) -> None:
    """Inside a search with a time budget: the statement that follows may run for what is left of it."""
    deadline = getattr(_LAST, "deadline", None)
    if deadline is None:
        return
    left = int((deadline - time.monotonic()) * 1000)
    if left <= 0:
        raise TimedOut(_LAST.budget)
    conn.execute(f"SET LOCAL statement_timeout = {left}")


def fts_search(conn, query: str, limit: int, collections: list[str]) -> list[dict]:
    """qmd searchFTS for one `lex:` query in these collections."""
    match = _capped(query)
    if not match:
        return []
    _arm(conn)
    ranked = bm25(conn, match, limit, collections)
    docs = _docs(conn, [i for i, _ in ranked])
    out = []
    for i, score in ranked:
        coll, path, title, h, body = docs[i]
        out.append({"file": f"qmd://{coll}/{path}", "displayPath": f"{coll}/{path}", "title": title,
                    "hash": h, "body": body, "score": abs(score) / (1 + abs(score))})
    return out


def fts_sum_search(conn, queries: list[str], limit: int, collections: list[str]) -> list[dict]:
    """One keyword list for a whole question: BM25 summed over its words (KI_DOCS_FUSION=sum).

    qmd makes a list per word and joins the lists by rank, so a page that is first for one word alone
    beats a page that holds every word. BM25 is a sum over the words by definition; the sum ranks the
    page with all the words first. Measured 2026-11-24 (bench/pg_fusion_lab.py, 38 questions): with the
    vector list, recall@5 0.91 -> 0.97 and MRR 0.80 -> 0.86 against qmd's way."""
    total: dict[int, float] = {}
    for q in queries:
        match = _capped(q)
        if match:
            _arm(conn)
        for i, score in (bm25(conn, match, 500, collections) if match else []):
            total[i] = total.get(i, 0.0) + abs(score)
    ranked = sorted(total.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    docs = _docs(conn, [i for i, _ in ranked])
    out = []
    for i, score in ranked:
        coll, path, title, h, body = docs[i]
        out.append({"file": f"qmd://{coll}/{path}", "displayPath": f"{coll}/{path}", "title": title,
                    "hash": h, "body": body, "score": score / (1 + score)})
    return out


_LAST = threading.local()


def stored_text(conn, collection: str, path: str) -> str | None:
    """The text the index keeps of one active document (add-on `docs-text`), None without it."""
    if not keep_text():
        return None
    row = conn.execute("SELECT c.doc FROM doc_documents d JOIN doc_content c ON c.hash = d.hash "
                       "WHERE d.active AND d.collection = %s AND d.path = %s", (collection, path)).fetchone()
    conn.rollback()
    return row[0] if row and row[0] else None


def last_keywords_counted() -> bool:
    """Did the keyword list take part in the last search of this thread? (ki_core does not grade the
    answer by its words when it did not.)"""
    return getattr(_LAST, "keywords", True)


def keywords_count(conn, words: list[str], hits: list[dict], collections: list[str]) -> bool:
    """Do the keyword results say anything about this question?

    The first keyword hit is graded like an answer (bin/docs_grade.py `coverage`): the share of the
    question's idf weight it holds. Under COVERAGE_MIN the keywords found a page for a stray word, not
    for the question: a question in another language than the documents, or one that shares no words
    with its answer. The vector list then answers alone. Measured 2026-11-25 on 140 questions written
    without sight of the search (half to choose, half to check): Russian questions about English docs,
    first file right 8 -> 17 of 25; the other questions unchanged; the check half MRR 0.85 -> 0.91."""
    import docs_grade
    terms = [w for w in words if docs_grade.fts_query(w)]
    if not hits or not terms:
        return False
    index = PgIndex(conn, list(collections))
    df = {t: index.df(docs_grade.fts_query(t)) for t in terms}
    doc = conn.execute("SELECT id FROM doc_documents WHERE active AND collection || '/' || path = %s",
                       (hits[0]["displayPath"],)).fetchone()
    held = {t for t in terms if doc and index.holds(doc[0], docs_grade.fts_query(t))}
    return docs_grade.coverage(terms, df, held, index.size()) >= docs_grade.COVERAGE_MIN


def fusion(collections=None) -> str:
    """`sum` (the default since 2026-11-25) = one summed keyword list and the vector lists, equal
    weights, no first-place bonus. KI_DOCS_FUSION=qmd = qmd's way: a list per word, the first one
    double, a bonus for a first place. Per project (bin/tuning.py): the value of the searched projects
    when they agree, else the server value."""
    return tuning.value_for("docs_fusion", tuning.projects_of(collections))


def arm_vectors(conn) -> None:
    """Before a vector search with a filter, in the same transaction. The shipped schema has no vector index: every
    chunk of the searched projects is compared, and the answer is exact. An owner of a large index may add an HNSW
    index (020_docs.sql). Postgres then takes the nearest `hnsw.ef_search` (40) chunks of ALL projects and filters
    them afterwards: a small project beside a large one gets few hits or none. pgvector 0.8 can go on reading the
    index until the filter let enough through; that is switched on here when there is such an index. It stops at
    `hnsw.max_scan_tuples` (20,000), so in a much larger index a small project can still miss hits."""
    conn.execute("SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true) FROM pg_extension "
                 r"WHERE extname = 'vector' AND extversion ~ '^(0\.([89]|\d\d)|[1-9])' AND EXISTS "
                 "(SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_am a ON a.oid = c.relam "
                 "WHERE i.indrelid = 'doc_chunks'::regclass AND i.indisvalid AND a.amname = 'hnsw')")


def vec_search(conn, vector: list[float], model: str, limit: int, collections: list[str]) -> list[dict]:
    """qmd searchVec: the limit x 3 nearest chunks (cosine) of the active documents in these collections,
    their documents, the best chunk per file. qmd takes the nearest chunks of the whole index and filters
    afterwards: a small project beside a large one then got nothing."""
    v = "[" + ",".join(repr(float(x)) for x in vector) + "]"
    _arm(conn)
    arm_vectors(conn)
    rows = conn.execute(
        "WITH nn AS (SELECT k.hash, k.pos, k.embedding <=> %s::vector AS dist FROM doc_chunks k WHERE k.model = %s "
        "AND k.hash IN (SELECT hash FROM doc_documents WHERE active AND collection = ANY(%s)) "
        "ORDER BY k.embedding <=> %s::vector LIMIT %s) "
        "SELECT d.collection, d.path, d.title, d.hash, c.doc, nn.pos, nn.dist FROM nn "
        "JOIN doc_documents d ON d.hash = nn.hash AND d.active JOIN doc_content c ON c.hash = d.hash "
        "WHERE d.collection = ANY(%s) ORDER BY nn.dist, d.id",
        (v, model, list(collections), v, limit * 3, list(collections))).fetchall()
    best: dict[str, dict] = {}
    for coll, path, title, h, body, pos, dist in rows:
        f = f"qmd://{coll}/{path}"
        if f not in best or dist < best[f]["dist"]:
            best[f] = {"file": f, "displayPath": f"{coll}/{path}", "title": title, "hash": h, "body": body,
                       "dist": float(dist), "chunkPos": pos}
    out = sorted(best.values(), key=lambda r: r["dist"])[:limit]
    for r in out:
        r["score"] = 1 - r.pop("dist")
    return out


def _validate(searches: list[dict]) -> None:
    """qmd's checks of a query document (validateLexQuery, validateSemanticQuery)."""
    for s in searches:
        q, kind = s["query"], s["type"]
        if re.search(r"[\r\n]", q):
            raise ValueError(f"Structured search ({kind}): queries must be single-line. Remove newline characters.")
        if kind == "lex" and q.count('"') % 2:
            raise ValueError('Structured search (lex): Lex query has an unmatched double quote ("). '
                             "Add the closing quote or remove it.")
        if kind in ("vec", "hyde") and re.search(r'(^|\s)-[\w"]', q):
            raise ValueError(f"Structured search ({kind}): Negation (-term) is not supported in vec/hyde "
                             "queries. Use lex for exclusions.")


def vectors_ready(conn, model: str) -> bool:
    """Does the index hold vectors of this model? Raises vector_key.VectorKeyError when it does and they
    were built with another KI_VECTOR_KEY."""
    if conn.execute("SELECT 1 FROM doc_chunks WHERE model = %s LIMIT 1", (model,)).fetchone() is None:
        return False
    vector_key.check(stored_key_fp(conn))
    return True


def question_vectors(searches: list[dict], embedder, db=None) -> dict:
    """{text: vector} of the vec and hyde sub-queries, for `search(vectors=...)`. Asks the embedding server,
    which can take seconds: without `db` no connection is held meanwhile, and the caller should hold no job
    slot. No request when the index has no vectors of this model. Raises embed_client.EmbedError."""
    texts = list(dict.fromkeys(s["query"] for s in searches if s["type"] in ("vec", "hyde")))
    if not texts or embedder is None:
        return {}
    _validate(searches)
    with contextlib.nullcontext(db) if db is not None else conn() as c:
        ready = vectors_ready(c, embedder.model)
        c.rollback()
    if not ready:
        return {}
    return dict(zip(texts, (vector_key.rotate(v) for v in embedder.embed_queries(texts))))


def search(conn, searches: list[dict], collections: list[str] | None = None, limit: int = 10,
           min_score: float = 0.0, explain: bool = False, intent: str | None = None, embedder=None,
           vectors: dict | None = None) -> list[dict]:
    """qmd structuredSearch without the reranker, and the hits as qmd's MCP `query` tool returns them:
    {file: "collection/path", title, score, snippet, line, docid: "#abc123"[, explain]}.

    `searches` are typed sub-queries ({"type": "lex" | "vec" | "hyde", "query": ...}). `vectors` holds the
    vectors of the vec/hyde ones, made by `question_vectors` with `embedder` (its model names the stored
    vectors). Without them the embedder is asked here, before the time budget starts; it raises
    embed_client.EmbedError when it fails. Without an embedder the vec/hyde ones are skipped, as qmd
    skips them without vectors."""
    _LAST.keywords = True
    _LAST.dropped = []
    if not searches:
        return []
    _validate(searches)
    _LAST.projects = tuning.projects_of(collections)
    budget = docs_timeout(_LAST.projects)
    _LAST.budget = budget
    _LAST.deadline = None
    try:
        if vectors is None:
            vectors = question_vectors(searches, embedder, conn)
        _LAST.deadline = time.monotonic() + budget if budget > 0 else None      # not before the vectors are here
        _arm(conn)       # every statement of this search runs inside the budget (SET LOCAL: until the rollback)
        return _search(conn, searches, collections, limit, min_score, explain, intent, embedder, vectors)
    except Exception as e:
        if psycopg is not None and isinstance(e, psycopg.errors.QueryCanceled) and _LAST.deadline is not None:
            raise TimedOut(budget) from None
        raise
    finally:
        _LAST.deadline = None
        conn.rollback()   # read only: do not hold a snapshot open; ends the SET LOCAL


def _search(conn, searches, collections, limit, min_score, explain, intent, embedder, vectors) -> list[dict]:
    colls = _collection_set(conn, collections)
    lists: list[list[dict]] = []
    meta: list[dict] = []
    summed = fusion(colls) == "sum"
    if summed:
        words = [s["query"] for s in searches if s["type"] == "lex"]
        hits = fts_sum_search(conn, words, 20, colls) if words else []
        if hits:
            lists.append(hits)
            meta.append({"source": "fts", "queryType": "lex", "query": " ".join(words)})
    for s in searches:
        if s["type"] == "lex" and not summed:
            hits = fts_search(conn, s["query"], 20, colls)
            if hits:
                lists.append(hits)
                meta.append({"source": "fts", "queryType": "lex", "query": s["query"]})
    if vectors and vectors_ready(conn, embedder.model):      # again: a build may have ended in between
        for s in searches:
            if s["type"] not in ("vec", "hyde"):
                continue
            hits = vec_search(conn, vectors[s["query"]], embedder.model, 20, colls)
            if hits:
                lists.append(hits)
                meta.append({"source": "vec", "queryType": s["type"], "query": s["query"]})
    _LAST.keywords = True
    if summed and len(lists) > 1 and meta[0]["source"] == "fts" \
            and not keywords_count(conn, words, lists[0], colls):
        lists, meta = lists[1:], meta[1:]      # the keywords found nothing of the question: vectors alone
        _LAST.keywords = False
    if not lists:
        return []
    weights = [1.0] * len(lists) if summed else [2.0 if i == 0 else 1.0 for i in range(len(lists))]
    candidates = rrf(lists, weights, bonus=not summed)[:CANDIDATES]
    traces = _rrf_trace(lists, weights, meta) if explain else {}
    primary = next((s["query"] for s in searches if s["type"] == "lex"), None) \
        or next((s["query"] for s in searches if s["type"] == "vec"), None) or searches[0]["query"]
    q_terms = [to_units(t) for t in _js_split(primary.lower()) if len(to_units(t)) > 2]
    i_terms = [to_units(t) for t in intent_terms(intent)] if intent else []
    out, seen = [], set()
    for i, cand in enumerate(candidates):
        if cand["file"] in seen:
            continue
        seen.add(cand["file"])
        if not cand["body"]:     # add-on `docs-text` off: where the document is, not what it says
            rank = i + 1
            if 1 / rank >= min_score:
                out.append(_hit_without_text(cand, rank, explain, traces))
            if len(out) >= limit:
                break
            continue
        chunks = _chunk_units(to_units(cand["body"]), CHUNK_CHARS, CHUNK_OVERLAP, CHUNK_WINDOW)
        best_i, best_s = 0, -1.0
        for j, (text, _pos) in enumerate(chunks):
            low = to_units(from_units(text).lower())
            score = sum(1 for t in q_terms if t in low) + sum(0.5 for t in i_terms if t in low)
            if score > best_s:
                best_i, best_s = j, score
        best_text, best_pos = chunks[best_i] if chunks else (to_units(cand["body"]), 0)
        rank = i + 1
        score = 1 / rank
        if score < min_score:
            continue
        # no intent here: neither qmd's MCP worker (ki sends none) nor its CLI (only --intent) pass one
        line, snippet = extract_snippet(cand["body"], primary, 300, best_pos, len(best_text))
        hit = {"file": cand["displayPath"], "title": cand["title"], "score": _round2(score),
               "snippet": snippet, "line": line, "docid": f"#{docid(cand['hash'])}"}
        if explain:
            hit["explain"] = _explain(traces, cand, rank, score)
        out.append(hit)
        if len(out) >= limit:
            break
    return out


def _explain(traces: dict, cand: dict, rank: int, score: float) -> dict:
    t = traces.get(cand["file"], {})
    contrib = t.get("contributions", [])
    return {
        "ftsScores": [c["backendScore"] for c in contrib if c["source"] == "fts"],
        "vectorScores": [c["backendScore"] for c in contrib if c["source"] == "vec"],
        "rrf": {"rank": rank, "positionScore": score, "weight": 1.0, "baseScore": t.get("baseScore", 0.0),
                "topRankBonus": t.get("topRankBonus", 0.0), "totalScore": t.get("totalScore", 0.0),
                "contributions": contrib},
        "rerankScore": 0, "blendedScore": score}


def _hit_without_text(cand: dict, rank: int, explain: bool, traces: dict) -> dict:
    """A hit when the server keeps no document text (add-on `docs-text` off): path, title, score and the
    document id. No snippet; `line` is 1 because the server cannot know where in the file the match is.
    A vector hit keeps `chunkPos`, the stored position of its chunk: bin/ki_core.py turns it into a line
    with the file it reads (`_locate_hits`)."""
    score = 1 / rank
    hit = {"file": cand["displayPath"], "title": cand["title"], "score": _round2(score),
           "snippet": "", "line": 1, "docid": f"#{docid(cand['hash'])}"}
    if isinstance(cand.get("chunkPos"), int):
        hit["chunkPos"] = cand["chunkPos"]
    if explain:
        hit["explain"] = _explain(traces, cand, rank, score)
    return hit


# ============================================================================ get
def _is_docid(s: str) -> bool:
    n = _norm_docid(s)
    return len(n) >= 6 and bool(re.fullmatch(r"[a-fA-F0-9]+", n))


def _norm_docid(s: str) -> str:
    n = js_trim(s)
    if len(n) >= 2 and n[0] == n[-1] and n[0] in "\"'":
        n = n[1:-1]
    return n[1:] if n.startswith("#") else n


def _like(s: str) -> str:
    return f"%{s}"


def get(conn, spec: str, cwd: str | None = None, may_read=None) -> str:
    """The text `qmd get <spec>` prints, as bin/ki_core.py `run` returns it (stripped; a miss is
    `[stderr] Document not found: <spec>`). `cwd` resolves a relative file system path. `may_read(path)`:
    a `#docid` names a content, which several projects can hold; the first copy the caller may read is
    meant. It is not an access check: the caller of this function checks the path in the answer."""
    try:
        return _get(conn, spec, cwd or os.getcwd(), may_read)
    finally:
        conn.rollback()


def _get(conn, filename: str, cwd: str, may_read=None) -> str:
    missing = f"[stderr] Document not found: {filename}"
    path, from_line, max_lines = filename, None, None
    m = re.search(r":(\d+):(\d+)$", path)
    if m:
        from_line, max_lines = int(m.group(1)), int(m.group(2))
        path = path[:m.start()]
    else:
        m = re.search(r":(\d+)$", path)
        if m:
            from_line = int(m.group(1))
            path = path[:m.start()]
    if from_line is not None:
        from_line = max(1, from_line)
    sel = ("SELECT d.collection, d.path, c.doc, d.hash, d.title FROM doc_documents d JOIN doc_content c "
           "ON c.hash = d.hash WHERE d.active AND ")
    if _is_docid(path):
        rows = conn.execute("SELECT collection, path FROM doc_documents WHERE active AND hash LIKE %s "
                            "ORDER BY id", (_norm_docid(path) + "%",)).fetchall()
        copies = [f"qmd://{coll}/{rel}" for coll, rel in rows]
        path = next((p for p in copies if may_read is None or may_read(p)), None)
        if path is None:
            return missing
    doc = None
    p = js_trim(path)
    if p.startswith("qmd:") or p.startswith("//"):
        rest = re.sub(r"^/+", "", p[4:] if p.startswith("qmd:") else p)
        mm = re.match(r"^([^/]+)/?(.*)$", rest.split("?")[0])
        if not mm:
            return f"[stderr] Invalid virtual path: {path}"
        coll, rel = mm.group(1), mm.group(2)
        doc = conn.execute(sel + "d.collection = %s AND d.path = %s", (coll, rel)).fetchone() \
            or conn.execute(sel + "d.collection = %s AND d.path ILIKE %s ORDER BY d.id LIMIT 1",
                            (coll, _like(rel))).fetchone()
    else:
        if not path.startswith("/") and not path.startswith("~"):
            parts = path.split("/")
            if len(parts) >= 2 and parts[0] and conn.execute(
                    "SELECT 1 FROM doc_documents WHERE collection = %s AND active LIMIT 1", (parts[0],)).fetchone():
                rel = "/".join(parts[1:])
                doc = conn.execute(sel + "d.collection = %s AND d.path = %s", (parts[0], rel)).fetchone() \
                    or conn.execute(sel + "d.collection = %s AND d.path ILIKE %s ORDER BY d.id LIMIT 1",
                                    (parts[0], _like(rel))).fetchone()
        if not doc:
            fs = os.path.expanduser(path) if path.startswith("~/") else path
            if not fs.startswith("/"):
                fs = os.path.join(cwd, fs)
            fs = os.path.realpath(fs) if os.path.exists(fs) else os.path.normpath(fs)
            best = None
            for name, cpath in conn.execute("SELECT name, path FROM doc_collections WHERE path <> ''"):
                if (fs.startswith(cpath + "/") or fs == cpath) and (best is None or len(cpath) > len(best[1])):
                    best = (name, cpath)
            if best:
                rel = fs[len(best[1]) + 1:] if fs.startswith(best[1] + "/") else ""
                doc = conn.execute(sel + "d.collection = %s AND d.path = %s", (best[0], rel)).fetchone()
            if not doc:
                base = path.split("/")[-1] or path
                doc = conn.execute(sel + "d.path ILIKE %s ORDER BY d.id LIMIT 1", (_like(base),)).fetchone()
    if not doc:
        return missing
    coll, rel, body, h, title = doc
    header = f"qmd://{coll}/{rel}  #{docid(h)}"
    if not body or not keep_text():
        where = f"{coll}/{rel}" + (f", from line {from_line}" if from_line else "") \
            + (f", {max_lines} lines" if max_lines else "")
        return (f"{header}\nTitle: {title}\n---\n\n(the server keeps no document text: the add-on `docs-text` is off. "
                f"Read the file in your own checkout: {where}. To keep the text here: ki addon install docs-text)")
    start = from_line or 1
    if from_line is not None or max_lines is not None:
        lines = body.split("\n")
        body = "\n".join(lines[start - 1:(start - 1 + max_lines) if max_lines is not None else len(lines)])
    return f"{header}\n---\n\n{add_line_numbers(body, start)}".strip()


# ============================================================================ the build
def _walk(folder: str) -> list[str]:
    """qmd's file list of a collection: `**/*.md`, no hidden names, no build or vendor folders, no
    symbolic links. Paths relative to `folder`, sorted."""
    out = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in EXCLUDE_DIRS
                         and not os.path.islink(os.path.join(root, d)))
        for f in sorted(files):
            full = os.path.join(root, f)
            if f.endswith(".md") and not f.startswith(".") and not os.path.islink(full) and os.path.isfile(full):
                out.append(os.path.relpath(full, folder).replace(os.sep, "/"))
    return out


def read_collection(folder: str) -> dict[str, dict]:
    """handelized path -> {rel, content, hash, title} of every non-empty document under `folder`."""
    docs: dict[str, dict] = {}
    if not os.path.isdir(folder):
        return docs
    for rel in _walk(folder):
        try:
            with open(os.path.join(folder, rel), encoding="utf-8", errors="replace", newline="") as f:
                content = f.read()
        except OSError:
            continue
        if not js_trim(content):
            continue
        try:
            path = handelize(rel)
        except ValueError:
            continue
        docs[path] = {"rel": rel, "content": content,
                      "hash": hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest(),
                      "title": extract_title(content, rel)}
    return docs


def _postings(collection: str, path: str, title: str, body: str, keep: bool = True):
    """(rows of doc_postings without the id, number of tokens) of one document. `keep` False (add-on
    `docs-text` off): the positions are empty arrays; the term frequencies stay.

    With KI_DOCS_NUMBER_TERMS a joined number is one more term at the position of its first part; it
    does not count in the document's length (FTS5 would not see it)."""
    rows, ntok = [], 0
    numbers = number_terms(tuning.project_of_collection(collection))
    for field, text in enumerate((f"{collection}/{path}", title, body)):
        positions: dict[str, list[int]] = {}
        toks = pg_lex.tokenize(text)
        ntok += len(toks)
        for i, t in enumerate(toks):
            positions.setdefault(t, []).append(i)
        if numbers:
            for t, i in pg_lex.joined_numbers(text):
                if t not in positions or i not in positions[t]:
                    positions.setdefault(t, []).append(i)
        rows += [(t, field, len(p), sorted(p) if keep else []) for t, p in positions.items()]
    return rows, ntok


def _write_document(conn, doc_id: int, collection: str, path: str, title: str, body: str,
                    keep: bool = True) -> None:
    """Replace the keyword index rows of one active document."""
    conn.execute("DELETE FROM doc_postings WHERE doc_id = %s", (doc_id,))
    conn.execute("DELETE FROM doc_lengths WHERE doc_id = %s", (doc_id,))
    rows, ntok = _postings(collection, path, title, body, keep)
    with conn.cursor().copy("COPY doc_postings (doc_id, term, field, tf, pos) FROM STDIN") as copy:
        for term, field, tf, pos in rows:
            copy.write_row((doc_id, term, field, tf, pos))
    conn.execute("INSERT INTO doc_lengths VALUES (%s, %s)", (doc_id, ntok))


def stored_key_fp(conn) -> str:
    """The fingerprint of the KI_VECTOR_KEY the stored vectors were rotated with ('' = no key)."""
    row = conn.execute("SELECT value FROM meta WHERE key = %s", (vector_key.META_KEY,)).fetchone()
    return row[0] if row else ""


def _align_key(conn, emb, log) -> None:
    """A build with another KI_VECTOR_KEY (or none, or a first one) than the stored vectors have: drop
    every vector, so all of them are made again with the current key, and store the new fingerprint.
    Nothing happens without an embedder (the vectors stay as they are)."""
    if emb is None:
        return
    fp = vector_key.fingerprint()
    same = stored_key_fp(conn) == fp
    conn.rollback()
    if same:
        return
    with conn.transaction():
        n = conn.execute("DELETE FROM doc_chunks").rowcount
        conn.execute("INSERT INTO meta VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                     (vector_key.META_KEY, fp))
    if n:
        log(f"  embeddings: KI_VECTOR_KEY changed; {n} stored vectors dropped, all are made again")


def text_key(model: str, title: str | None, text: str) -> str:
    """What a vector was made from, as a hash: the same key means the same vector. Keyed with KI_VECTOR_KEY when
    there is one, so a stolen database does not confirm a guessed sentence."""
    said = json.dumps([model, title or "", text], ensure_ascii=False).encode("utf-8", "surrogatepass")
    return hmac.new(vector_key.key().encode(), said, hashlib.sha256).hexdigest()


def _add_keys(conn, model: str, whole: dict[str, list[tuple[int, str]]]) -> None:
    """Rows of an index older than `text_key`: the keys of unchanged documents (hash -> [(pos, key), ...]), so
    their next edit already finds the vectors. A document whose chunks begin elsewhere now is left alone."""
    old: dict[str, list[int]] = {}
    for h, pos in conn.execute("SELECT hash, pos FROM doc_chunks WHERE model = %s AND hash = ANY(%s) AND hash IN "
                               "(SELECT hash FROM doc_chunks WHERE text_key IS NULL) ORDER BY hash, seq",
                               (model, list(whole))):
        old.setdefault(h, []).append(pos)
    conn.rollback()
    rows = [(key, h, seq) for h, at in old.items() if at == [pos for pos, _k in whole[h]]
            for seq, (_pos, key) in enumerate(whole[h])]
    if rows:
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany("UPDATE doc_chunks SET text_key = %s WHERE hash = %s AND seq = %s", rows)


def _known_vectors(conn, model: str, keys: list[str]) -> dict[str, list[float]]:
    """The stored vectors (rotated already) of the chunks whose text is not new."""
    out = {}
    for i in range(0, len(keys), 1000):
        for key, v in conn.execute("SELECT DISTINCT ON (text_key) text_key, embedding::text FROM doc_chunks "
                                   "WHERE model = %s AND text_key = ANY(%s) ORDER BY text_key",
                                   (model, keys[i:i + 1000])):
            out[key] = [float(x) for x in v[1:-1].split(",")]
    conn.rollback()
    return out


def _embed_missing(conn, wanted: dict[str, tuple[str, str]], emb, log, project: str | None = None,
                   rechunk: bool = False) -> int:
    """Chunks and vectors of the content hashes in `wanted` (hash -> (content, title)) that have no
    complete set of chunks of this model yet; with `rechunk` (the project's chunking changed since its
    last build) all of them. A chunk whose text is in the index already keeps its vector.
    -> how many chunks were embedded."""
    if emb is None or not wanted:
        return 0
    have = dict(conn.execute("SELECT hash, count(*) FROM doc_chunks WHERE model = %s AND hash = ANY(%s) "
                             "GROUP BY hash", (emb.model, list(wanted))).fetchall())
    conn.rollback()
    todo, whole = [], {}
    for h, (content, title) in sorted(wanted.items()):
        chunks = embedding_chunks(content, getattr(emb, "count_tokens", None), project)
        keys = [text_key(emb.model, title, text) for text, _pos in chunks]
        if have.get(h) == len(chunks) and not rechunk:
            whole[h] = [(pos, key) for (_text, pos), key in zip(chunks, keys)]
            continue
        todo += [(h, seq, pos, text, title, key) for seq, ((text, pos), key) in enumerate(zip(chunks, keys))]
    _add_keys(conn, emb.model, whole)
    known = _known_vectors(conn, emb.model, sorted({row[5] for row in todo}))
    return _embed_in_steps(conn, todo, known, emb, log)


PROGRESS_SECONDS = 15.0   # a long embedding run says how far it is this often


def _embed_in_steps(conn, todo: list[tuple], known: dict[str, list[float]], emb, log) -> int:
    """The vectors of `todo` ((hash, seq, pos, text, title, key), ...; the chunks of a hash side by side): from
    `known` (key -> vector), the others from the endpoint, a batch at a time. A document's vectors are stored as
    soon as all of them are there, so a build that is stopped goes on where it was, and a slow one shows how far
    it is. -> how many chunks were embedded."""
    rows: dict[str, list] = {}
    left: dict[str, int] = {}
    new = []
    for row in todo:
        h, seq, pos, _text, _title, key = row
        rows.setdefault(h, [])
        left.setdefault(h, 0)
        if key in known:
            rows[h].append((seq, pos, key, known[key]))
        else:
            left[h] += 1
            new.append(row)

    def store(hashes: list[str]) -> None:
        with conn.transaction():
            for h in hashes:
                conn.execute("INSERT INTO doc_content (hash, doc) VALUES (%s, '') ON CONFLICT (hash) DO NOTHING", (h,))
                _store_vectors(conn, h, rows.pop(h), emb.model)

    store([h for h, n in left.items() if n == 0])
    start = said = time.monotonic()
    done = 0
    for i in range(0, len(new), embed_client.BATCH):
        part = new[i:i + embed_client.BATCH]
        try:
            vectors = [vector_key.rotate(v) for v in emb.embed_docs([(row[3], row[4]) for row in part])]
        except embed_client.EmbedError as e:
            log(f"    warning: {len(new) - done} of {len(new)} chunks got no vectors this time ({e}); "
                "keyword search still works, the next build goes on from here")
            break
        ready = []
        for (h, seq, pos, _text, _title, key), v in zip(part, vectors):
            rows[h].append((seq, pos, key, v))
            left[h] -= 1
            if left[h] == 0:
                ready.append(h)
        store(ready)
        done += len(part)
        now = time.monotonic()
        if now - said >= PROGRESS_SECONDS and done < len(new):
            said = now
            rest = (now - start) / done * (len(new) - done)
            log(f"    embeddings: {done} of {len(new)} chunks, about {max(1, round(rest / 60))} min left")
    return done


def _store_vectors(conn, h: str, rows: list, model: str) -> None:
    """Replace the vectors of one content hash."""
    conn.execute("DELETE FROM doc_chunks WHERE hash = %s", (h,))
    with conn.cursor().copy("COPY doc_chunks (hash, seq, pos, model, embedding, text_key) FROM STDIN") as copy:
        for seq, pos, key, v in rows:
            copy.write_row((h, seq, pos, model, "[" + ",".join(repr(float(x)) for x in v) + "]", key))


def sync_project(conn, collections: list[tuple[str, str, bool]], emb=None, log=print,
                 project: str | None = None) -> dict:
    """Bring the collections of one project ((name, folder, include_by_default), ...) in line with their
    folders, in one transaction: a search meanwhile sees the old documents whole. The vectors of new
    content are made before the transaction starts. -> counts."""
    _align_key(conn, emb, log)
    read = {name: read_collection(folder) for name, folder, _ in collections}
    wanted: dict[str, tuple[str, str]] = {}
    for docs in read.values():
        for path, d in sorted(docs.items()):
            wanted.setdefault(d["hash"], (d["content"], extract_title(d["content"], path)))
    rechunk = bool(project) and any(k == "chunking" for k, _a, _b in tuning.changed(project, fresh=True))
    embedded = _embed_missing(conn, wanted, emb, log, project, rechunk)
    keep = keep_text()
    # switched on after a build without text: documents whose stored text is empty are written again
    textless = {r[0] for r in conn.execute("SELECT hash FROM doc_content WHERE doc = ''")} if keep else set()
    conn.rollback()
    stats = {"indexed": 0, "updated": 0, "unchanged": 0, "removed": 0, "embedded": embedded}
    stored = {}
    for name, _f, _d in collections:
        row = conn.execute("SELECT value FROM meta WHERE key = %s", (_rule_key(name),)).fetchone()
        has_docs = conn.execute("SELECT 1 FROM doc_documents WHERE collection = %s AND active LIMIT 1",
                                (name,)).fetchone()
        # no rule stored: a new collection takes the current one, an older index was made by `porter`
        stored[name] = row[0] if row else ("porter" if has_docs else None)
    conn.rollback()
    with conn.transaction():
        for name, folder, default in collections:
            rule = term_rule(tuning.project_of_collection(name))
            rewrite = stored[name] is not None and stored[name] != rule
            if rewrite:
                log(f"  keyword terms of {name}: the rule changed ({stored[name]} -> {rule}, KI_DOCS_NUMBER_TERMS); "
                    "the terms of every document are written again (no embedding)")
            if stored[name] != rule:
                conn.execute("INSERT INTO meta VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                             (_rule_key(name), rule))
            conn.execute("INSERT INTO doc_collections (name, path, include_by_default) VALUES (%s, %s, %s) "
                         "ON CONFLICT (name) DO UPDATE SET path = EXCLUDED.path, "
                         "include_by_default = EXCLUDED.include_by_default", (name, os.path.realpath(folder), default))
            existing = {r[1]: r for r in conn.execute(
                "SELECT id, path, hash, title, active FROM doc_documents WHERE collection = %s", (name,))}
            docs = read[name]
            for path, d in docs.items():
                old = existing.get(path)
                if old and old[2] == d["hash"] and old[3] == d["title"] and old[4] and d["hash"] not in textless:
                    stats["unchanged"] += 1
                    if rewrite:
                        _write_document(conn, old[0], name, path, d["title"], d["content"], keep)
                    continue
                # the text goes in only with the add-on `docs-text`; the row stays as the hash's anchor
                conn.execute("INSERT INTO doc_content (hash, doc) VALUES (%s, %s) "
                             "ON CONFLICT (hash) DO UPDATE SET doc = EXCLUDED.doc WHERE doc_content.doc = ''",
                             (d["hash"], d["content"] if keep else ""))
                if old:
                    conn.execute("UPDATE doc_documents SET title = %s, hash = %s, active = true, modified_at = now() "
                                 "WHERE id = %s", (d["title"], d["hash"], old[0]))
                    doc_id = old[0]
                    stats["updated"] += 1
                else:
                    doc_id = conn.execute("INSERT INTO doc_documents (collection, path, title, hash) "
                                          "VALUES (%s, %s, %s, %s) RETURNING id",
                                          (name, path, d["title"], d["hash"])).fetchone()[0]
                    stats["indexed"] += 1
                _write_document(conn, doc_id, name, path, d["title"], d["content"], keep)
            gone = [r[0] for p, r in existing.items() if p not in docs and r[4]]
            if gone:
                conn.execute("UPDATE doc_documents SET active = false WHERE id = ANY(%s)", (gone,))
                conn.execute("DELETE FROM doc_postings WHERE doc_id = ANY(%s)", (gone,))
                conn.execute("DELETE FROM doc_lengths WHERE doc_id = ANY(%s)", (gone,))
                stats["removed"] += len(gone)
            # the vocabulary of the collection (PgIndex.near): written again when a document changed
            have_words = conn.execute("SELECT 1 FROM doc_words WHERE collection = %s LIMIT 1", (name,)).fetchone()
            if gone or not have_words or any(
                    not (existing.get(p) and existing[p][2] == d["hash"] and existing[p][4]) for p, d in docs.items()):
                words: set[str] = set()
                for d in docs.values():
                    words.update(w for w in pg_lex.split_words(d["content"]) if 2 <= len(w) <= 60)
                conn.execute("DELETE FROM doc_words WHERE collection = %s", (name,))
                with conn.cursor().copy("COPY doc_words (collection, word) FROM STDIN") as copy:
                    for w in sorted(words):
                        copy.write_row((name, w))
    return stats


def clear_text(conn) -> int:
    """The add-on `docs-text` is off: no document text and no word positions stay in the database.
    -> rows changed. The rows stay (hashes and term frequencies are index, not text)."""
    with conn.transaction():
        n = conn.execute("UPDATE doc_content SET doc = '' WHERE doc <> ''").rowcount
        n += conn.execute("UPDATE doc_postings SET pos = '{}' WHERE cardinality(pos) > 0").rowcount
    return n


def keep_cards() -> bool:
    """The add-on `docs-cards` is switched on (addons/docs-cards). Its cards hold quotes of the documents,
    so with it off none may stay. Switched on but not licensed counts as on: the cards cost model calls,
    and they stay until the add-on is switched off."""
    import addons
    return "docs-cards" in addons.enabled()


def clear_cards(conn) -> int:
    """The add-on `docs-cards` is off: its tables (bin/pg_migrations/024_doc_cards.sql and the topics of
    025_doc_topics.sql, whose verdicts quote the documents too) are emptied."""
    with conn.transaction():
        conn.execute("DELETE FROM doc_scan_jobs")
        conn.execute("DELETE FROM doc_topics")         # its doc_topic_docs go with it (ON DELETE CASCADE)
        return conn.execute("DELETE FROM doc_cards").rowcount


def sync_stage(conn, stage: str, contract_stage: str | None = None, emb=None, log=print) -> dict:
    """Every project folder of `stage` (bin/ki stages each project's docs into `<stage>/<project>`) and
    its contract docs (`<contract stage>/<project>`), one transaction per project. Collections of
    projects that left the stage are removed; content no document uses and vectors no active document
    uses are dropped. -> counts per project."""
    pg.migrate(conn)
    if not keep_text():
        clear_text(conn)
    if not keep_cards():
        clear_cards(conn)
    names = sorted(n for n in os.listdir(stage) if not n.startswith(".") and os.path.isdir(os.path.join(stage, n))) \
        if os.path.isdir(stage) else []
    cnames = sorted(n for n in os.listdir(contract_stage) if not n.startswith(".")
                    and os.path.isdir(os.path.join(contract_stage, n))) \
        if contract_stage and os.path.isdir(contract_stage) else []
    out, keep, plan, words = {}, set(), [], {}
    for n in sorted(set(names) | set(cnames)):
        colls = []
        if n in names:
            colls.append((f"{prefix()}-{n}", os.path.join(stage, n), True))
        if n in cnames:
            colls.append((f"{contract_prefix()}{n}", os.path.join(contract_stage, n), False))
        keep |= {c[0] for c in colls}
        plan.append((n, colls))
    # Projects that are new to the index: their words first, for all of them, then the vectors, which take
    # minutes to hours on a CPU. Keyword search answers meanwhile.
    if emb is not None:
        for n, colls in plan:
            known = conn.execute("SELECT 1 FROM doc_documents WHERE collection = ANY(%s) LIMIT 1",
                                 ([c[0] for c in colls],)).fetchone()
            conn.rollback()
            if not known:
                words[n] = sync_project(conn, colls, None, log, project=n)
        if words:
            log(f"  {sum(w['indexed'] for w in words.values())} new documents answer keyword search now; "
                "their vectors come next")
    for n, colls in plan:
        out[n] = sync_project(conn, colls, emb, log, project=n)
        if n in words:
            out[n]["indexed"] += words[n]["indexed"]
            out[n]["unchanged"] -= words[n]["indexed"]
    with conn.transaction():
        conn.execute("DELETE FROM doc_collections WHERE (starts_with(name, %s) OR starts_with(name, %s)) "
                     "AND NOT name = ANY(%s)", (f"{prefix()}-", contract_prefix(), sorted(keep)))
        conn.execute("DELETE FROM meta WHERE starts_with(key, 'docs_terms:') AND NOT EXISTS "
                     "(SELECT 1 FROM doc_collections c WHERE 'docs_terms:' || c.name = meta.key)")
        conn.execute("DELETE FROM doc_content c WHERE NOT EXISTS (SELECT 1 FROM doc_documents d WHERE d.hash = c.hash)")
        conn.execute("DELETE FROM doc_chunks k WHERE NOT EXISTS "
                     "(SELECT 1 FROM doc_documents d WHERE d.hash = k.hash AND d.active)")
    return out


# ============================================================================ status, grade index
def status(conn) -> dict[str, dict]:
    """Per collection: active documents, embedded chunks of active documents, default search, folder."""
    try:
        rows = conn.execute(
            "SELECT c.name, c.include_by_default, c.path, "
            "(SELECT count(*) FROM doc_documents d WHERE d.collection = c.name AND d.active), "
            "(SELECT count(*) FROM doc_documents d JOIN doc_chunks k ON k.hash = d.hash "
            " WHERE d.collection = c.name AND d.active) FROM doc_collections c ORDER BY c.name").fetchall()
    finally:
        conn.rollback()
    return {r[0]: {"default": r[1], "path": r[2], "docs": r[3], "chunks": r[4]} for r in rows}


def _edits(a: str, b: str, limit: int) -> int:
    """Edit distance of two words (insert, delete, replace, swap of two neighbours), cut at limit + 1."""
    prev2, prev = None, list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if prev2 is not None and i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return limit + 1
        prev2, prev = prev, cur
    return prev[-1]


class PgIndex:
    """bin/docs_grade.py `Index` on the Postgres tables: how many documents hold a word, does one doc.
    The same scope rules: `collections` (None = every collection less those starting with
    `skip_prefix`)."""

    def __init__(self, conn, collections: list[str] | None = None, skip_prefix: str = ""):
        self.conn = conn
        self.errors = (psycopg.Error, ValueError) if psycopg else (ValueError,)
        if collections is not None:
            self.scope, self.params = " AND d.collection = ANY(%s)", (list(collections),)
        elif skip_prefix:
            self.scope, self.params = " AND NOT starts_with(d.collection, %s)", (skip_prefix,)
        else:
            self.scope, self.params = "", ()

    _cm = None

    def close(self) -> None:
        if self._cm is not None:
            cm, self._cm = self._cm, None
            cm.__exit__(None, None, None)
        else:
            self.conn.rollback()

    def size(self) -> int:
        return self.conn.execute("SELECT count(*) FROM doc_documents d WHERE d.active" + self.scope,
                                 self.params).fetchone()[0]

    def _matching(self, match: str) -> tuple[str, list] | None:
        built = _match_sql(match)
        if built is None:
            return None
        ctes, sel, args = built
        return f"WITH {', '.join(ctes)}, m AS ({sel}) ", args

    def df(self, match: str) -> int:
        m = self._matching(match)
        if m is None:
            return 0
        head, args = m
        return self.conn.execute(head + "SELECT count(*) FROM m JOIN doc_documents d ON d.id = m.doc_id "
                                 "WHERE d.active" + self.scope, (*args, *self.params)).fetchone()[0]

    def doc_id(self, collection: str, path: str) -> int | None:
        row = self.conn.execute("SELECT id FROM doc_documents WHERE active AND collection = %s AND path = %s",
                                (collection, path)).fetchone()
        return row[0] if row else None

    def holds(self, doc: int, match: str) -> bool:
        m = self._matching(match)
        if m is None:
            return False
        head, args = m
        return self.conn.execute(head + "SELECT 1 FROM m WHERE doc_id = %s", (*args, doc)).fetchone() is not None

    def cyrillic(self, doc: int) -> bool | None:
        """Is the document written mostly in Cyrillic letters? None when it is gone."""
        import docs_grade
        row = self.conn.execute("SELECT left(c.doc, 20000) FROM doc_documents d JOIN doc_content c ON c.hash = d.hash "
                                "WHERE d.id = %s", (doc,)).fetchone()
        if row and not row[0]:      # no text kept: judge by the document's words
            row = self.conn.execute("SELECT left(string_agg(term, ' '), 20000) FROM doc_postings "
                                    "WHERE doc_id = %s AND field > 0", (doc,)).fetchone()
        return docs_grade._cyrillic(row[0] or "") if row else None

    def near(self, word: str) -> str | None:
        """A word of the caller's documents that `word` is a misspelling or another form of, or None
        (bin/docs_grade.py `_unknown`). Candidates come from the trigram index of `doc_words`; one
        counts when it is within one edit (two for a word of 8 letters or more), or when one of the
        two is the start of the other, at most 2 letters longer and at most a third longer (an ending:
        `залога` for `залог`; not `graphql` for `graph`). A word under
        4 letters has no near word: too many would fit."""
        word = "".join(pg_lex.split_words(word))
        if len(word) < 4:
            return None
        scope = self.scope.replace("d.collection", "w.collection")
        rows = self.conn.execute(
            "SELECT DISTINCT w.word, similarity(w.word, %s) AS s FROM doc_words w "
            "WHERE w.word %% %s" + scope + " ORDER BY s DESC, w.word LIMIT 40", (word, word, *self.params)).fetchall()
        limit = 2 if len(word) >= 8 else 1
        for cand, _s in rows:
            short, long_ = sorted((cand, word), key=len)
            if len(short) >= 4 and long_.startswith(short) and len(long_) - len(short) <= 2 \
                    and len(short) >= 0.75 * len(long_):
                return cand
            if abs(len(cand) - len(word)) <= limit and _edits(cand, word, limit) <= limit:
                return cand
        return None


def open_index(collections: list[str] | None = None, skip_prefix: str = "") -> PgIndex:
    """A PgIndex on a pooled connection; its close() gives the connection back."""
    cm = pg_backend.conn()
    idx = PgIndex(cm.__enter__(), collections, skip_prefix)
    idx._cm = cm
    return idx


# ============================================================================ CLI
def _say(line: str) -> None:
    """Progress and warnings go to stderr: `ki update` drops the stdout of this step, its log keeps stderr."""
    print(line, file=sys.stderr, flush=True)


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "sync" and len(sys.argv) in (3, 4):
        conn = pg.connect()
        emb = embedder()
        if emb is not None:
            emb.timeout = max(emb.timeout, 600.0)   # a build waits; a search does not
        res = sync_stage(conn, sys.argv[2], sys.argv[3] if len(sys.argv) == 4 else None, emb, _say)
        for name, st in res.items():
            print(f"  [{name}] {st['indexed']} new, {st['updated']} changed, {st['unchanged']} unchanged, "
                  f"{st['removed']} removed, {st['embedded']} chunks embedded")
        if emb is None:
            print("  embeddings: off (KI_EMBED_BACKEND=none) - keyword search only")
        # The local embed unit keeps the GPU memory of this batch until a restart (KI_EMBED_RELEASE).
        embed_client.release_after_build(sum(st["embedded"] for st in res.values()), log=print)
        return 0
    if cmd == "status":
        conn = pg.connect()
        for name, st in status(conn).items():
            print(f"  {name}: {st['docs']} docs, {st['chunks']} chunks{'' if st['default'] else ' (not in the default search)'}")
        return 0
    print("usage: pg_docs.py sync <stage> [<contract stage>] | status", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
