#!/usr/bin/env python3
r"""docs_grep: every document whose text matches a regular expression, as a complete list.

Why this module exists
----------------------
`search` ranks documents and gives the best page of them. A question like "find every contract with an
escrow clause" needs the whole list, and the agent must know it is whole: on a corpus of 510 contracts an
agent with only `search` wrote "this list is probably incomplete" and stopped (list F1 0.48 against 0.74
for plain grep). `code_grep` is exact, but it searches code only. This module searches the text of the
indexed documents and says how many matched, how many were searched and which ones could not be.

Where the text comes from (the core keeps no document text, CONTRIBUTING.md):
  * the stored text of the add-on `docs-text` (Postgres mode): searched in SQL with the regular expression
    that bin/pg_code.py translates for `code_grep`;
  * else the files on this server, as `docs_get` reads them (ki_core._doc_file): Markdown and text files
    are searched by ripgrep (grep -E without it), as `code_grep` searches code; a PDF or office file by
    its text layer (bin/parsers, never OCR at answer time), kept in memory per file and mtime.
A document with neither (a scan without stored text, a file that is not on this server) is counted apart,
so the agent knows the list has holes.

The pattern is ripgrep's syntax in both backends; without ripgrep it is rewritten for `grep -E` (`ere`), and
what cannot be rewritten is refused with a message, never searched as something else.

Diacritics: `fold_diacritics` rewrites each letter of the pattern into the class of its accented forms
(`a` -> `[aàáâãäåāăą]`, `ā` -> the same class), so "Riga" finds "Rīga" and "Rīga" finds "Riga", without
touching the text. A letter written as a combining sequence (NFD) in the text is not folded.
"""
from __future__ import annotations

import base64
import inspect
import json
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from pathlib import Path


# ============================================================================ settings (one function each)
# Read through bin/tuning.py: the env variable works as before; the per-project ones also take the value of
# the projects a call searches (`projects`, when they agree), from ki.projects.toml or a profile.
def _tuning():
    import tuning  # noqa: PLC0415
    return tuning


def enabled() -> bool:
    """KI_DOCS_GREP (server): the tool docs_grep is offered (default on)."""
    return _tuning().value("docs_grep") == "on"


def timeout_seconds(projects=()) -> float:
    """KI_DOCS_GREP_TIMEOUT: the time one call may take in all (seconds, default 20, 1-600). It is also the
    statement timeout of the SQL. Documents not searched in time are counted, never dropped silently."""
    return float(_tuning().value_for("docs_grep_timeout", projects))


LINES_MAX = 100


def lines_per_doc(projects=()) -> int:
    """KI_DOCS_GREP_LINES: matching lines shown per document with `lines: true` (default 5, 1-100);
    the argument `limit` overrides it for one call."""
    return int(float(_tuning().value_for("docs_grep_lines", projects)))


def line_chars(projects=()) -> int:
    """KI_DOCS_GREP_LINE_CHARS: characters shown of one matching line, a window around the match."""
    return int(float(_tuning().value_for("docs_grep_line_chars", projects)))


def fold_default(projects=()) -> bool:
    """KI_DOCS_GREP_FOLD: diacritics are folded unless the call says `fold: false` (default on)."""
    return _tuning().value_for("docs_grep_fold", projects) == "on"


def cache_chars() -> int:
    """KI_DOCS_GREP_CACHE_MB (server): text layers of PDF and office files kept in memory between calls
    (default 64 MB of text, 0 = none). Without it every call extracts every PDF again."""
    return int(float(_tuning().value("docs_grep_cache_mb")) * 2**20)


LINE_CHARS = 300        # characters of one matching line shown, when the caller names no other number
CHECK_CHARS = 120       # the same, one line per listed document (`docs`)
CHECK_MAX = 200         # documents one call may list in `docs`
BATCH = 64              # files per ripgrep run: a timeout loses at most one batch


# ============================================================================ diacritics
def _families() -> dict[str, str]:
    """letter -> every letter with the same base letter and case (the letter itself included)."""
    groups: dict[str, set[str]] = {}
    extra = {"ł": "l", "Ł": "L", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D", "ħ": "h", "Ħ": "H", "ı": "i"}
    for cp in list(range(0xC0, 0x250)) + list(range(0x1E00, 0x1F00)):
        ch = chr(cp)
        base = extra.get(ch)
        if base is None:
            parts = unicodedata.normalize("NFD", ch)
            if len(parts) < 2 or not parts[0].isascii() or not parts[0].isalpha() \
                    or not all(unicodedata.combining(p) for p in parts[1:]):
                continue
            base = parts[0]
        groups.setdefault(base, {base}).add(ch)
    for ch, base in extra.items():
        groups.setdefault(base, {base}).add(ch)
    out: dict[str, str] = {}
    for base, members in groups.items():
        text = base + "".join(sorted(members - {base}))
        for m in members:
            out[m] = text
    return out


FAMILY = _families()
_QUANT = re.compile(r"\{\d*,?\d*\}")
_GROUP_HEAD = re.compile(r"\(\?(?:P?<[A-Za-z_][A-Za-z0-9_]*>|[a-zA-Z]*(?:-[a-zA-Z]+)?[:)])")


def _escape_end(p: str, i: int) -> int:
    r"""The index after the escape at p[i] (`\x`, `\p{..}`, `\x{..}`, `\u{..}`, `\xNN`)."""
    c = p[i + 1:i + 2]
    if c in ("p", "P", "x", "u", "U") and p[i + 2:i + 3] == "{":
        j = p.find("}", i + 3)
        return j + 1 if j >= 0 else len(p)
    if c in ("p", "P"):
        return i + 3
    if c == "x":
        return i + 4
    return i + 2


def fold_diacritics(pattern: str) -> str:
    """`pattern` with each letter that has accented forms replaced by the class of them all, inside and
    outside [..]. Escapes, group heads, flags and quantifiers are copied as they are."""
    out, i, n = [], 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\":
            j = _escape_end(pattern, i)
            out.append(pattern[i:j])
            i = j
            continue
        if c == "(":
            m = _GROUP_HEAD.match(pattern, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                continue
        if c == "{":
            m = _QUANT.match(pattern, i)
            if m:
                out.append(m.group(0))
                i = m.end()
                continue
        if c == "[":
            j = i + 1
            body = ["["]
            if pattern[j:j + 1] == "^":
                body.append("^")
                j += 1
            first = True
            while j < n and (pattern[j] != "]" or first):
                d = pattern[j]
                if d == "\\":
                    k = _escape_end(pattern, j)
                    body.append(pattern[j:k])
                    j = k
                elif d == "[" and re.match(r"\[:\^?[a-z]+:\]", pattern[j:]):
                    k = pattern.index(":]", j + 2) + 2
                    body.append(pattern[j:k])
                    j = k
                elif pattern[j + 1:j + 2] == "-" and pattern[j + 2:j + 3] not in ("", "]", "\\", "["):
                    lo, hi = d, pattern[j + 2]
                    body.append(f"{lo}-{hi}")
                    adds = sorted({x for b, fam in FAMILY.items() if len(b) == 1 and lo <= b <= hi
                                   for x in fam if not lo <= x <= hi})
                    body.append("".join(adds))
                    j += 3
                else:
                    body.append(FAMILY.get(d, d))
                    j += 1
                first = False
            if j >= n:              # an unclosed class: the regex engine says so
                out.append(pattern[i:])
                break
            body.append("]")
            out.append("".join(body))
            i = j + 1
            continue
        fam = FAMILY.get(c)
        out.append(f"[{fam}]" if fam else c)
        i += 1
    return "".join(out)


# ============================================================================ ripgrep / grep over files
class BadPattern(ValueError):
    pass


def _rg() -> str | None:
    return shutil.which("rg")


def _cmd(pattern: str, ignore_case: bool) -> list[str]:
    rg = _rg()
    if rg:
        cmd = [rg, "--no-config", "--json", "--no-ignore", "--hidden", "--text", "-e", pattern]
        if ignore_case:
            cmd.append("-i")
        return cmd
    rx, ignore_case = ere(pattern, ignore_case)
    cmd = ["grep", "-EnHZa", "-e", rx]
    if ignore_case:
        cmd.append("-i")
    return cmd


# What bin/pg_code.py leaves in a translated pattern -> `grep -E`: outside and inside [..].
_ERE = {"d": "[[:digit:]]", "D": "[^[:digit:]]", "w": r"\w", "W": r"\W", "s": r"\s", "S": r"\S",
        "y": r"\b", "Y": r"\B", "m": r"\<", "M": r"\>", "A": "^", "Z": "$"}
_ERE_CLASS = {"d": "[:digit:]", "w": "[:alnum:]_", "s": "[:space:]"}
_CONTROL = {"t": "\t", "r": "\r", "f": "\f", "v": "\v", "a": "\a"}
_RANGE_MAX = 2000       # characters of one range that is written out
_ERE_QUANT = re.compile(r"(?:[*+?]|\{\d+(?:,\d*)?\}|\{,\d+\})")


def ere(pattern: str, ignore_case: bool) -> tuple[str, bool]:
    """ripgrep's syntax for `grep -E` -> (pattern, ignore case). `grep -E` reads `\\d` as the letter d, `(?:` and
    `+?` as something else again, and says nothing. bin/pg_code.py reads the pattern and refuses what has no
    counterpart, as for the stored text; this rewrites its result. BadPattern for the rest."""
    import pg_code  # noqa: PLC0415
    by_hand = bool(ignore_case and pg_code._BY_HAND.search(pattern))
    try:
        p = pg_code.translate(pattern, fold=by_hand)
    except pg_code.Unsupported as e:
        raise BadPattern(str(e)) from None
    ignore_case = ignore_case and not by_hand
    if m := re.match(r"\(\?([a-z]+)\)", p):
        if "x" in m.group(1):
            raise BadPattern("the flag (?x) needs ripgrep on this server")
        ignore_case, p = True, p[m.end():]
    out, i = [], 0
    while i < len(p):
        c = p[i]
        if c == "\\":
            char, i = _ere_char(p, i)
            out.append(_ERE[p[i - 1]] if char is None else _ere_literal(char))
        elif c == "[":
            text, i = _ere_class(p, i)
            out.append(text)
        elif p.startswith("(?:", i):
            out.append("(")
            i += 3
        elif m := _ERE_QUANT.match(p, i):
            out.append(m.group(0))
            i = m.end() + (p[m.end():m.end() + 1] == "?")      # a lazy quantifier matches the same lines
        elif c == "{":
            raise BadPattern("a { that is not a repetition is written \\{")
        else:
            out.append(c)
            i += 1
    rx = "".join(out)
    if len(rx.encode()) > 100_000:       # one argument of a program holds 128 KB
        raise BadPattern("too many ranges of letters: this pattern needs ripgrep on this server")
    return rx, ignore_case


def _ere_char(p: str, i: int) -> tuple[str | None, int]:
    """The escape at p[i] -> (the character it means, None for a class or a border; the next index)."""
    c = p[i + 1]
    if c in "uU":
        end = i + (6 if c == "u" else 10)
        code = int(p[i + 2:end], 16)
        if code in (0, 10) or 0xD800 <= code < 0xE000:
            raise BadPattern(f"the code point {code:x} cannot be searched")
        return chr(code), end
    return _CONTROL.get(c) or (None if c.isalnum() else c), i + 2


def _ere_literal(c: str) -> str:
    return "\\" + c if c in r".[{()*+?^$|" + "\\" else c


def _ere_class(p: str, i: int) -> tuple[str, int]:
    """The class at p[i]. In `grep -E` a backslash inside [..] is a plain character, so `]`, `[`, `^` and `-`
    are written where they mean themselves: `]` first, `-` last, `^` not first."""
    i += 1
    negate = p[i] == "^"
    i += negate
    body, plain, first = [], set(), True
    while first or p[i] != "]":
        first = False
        if m := re.match(r"\[:\^?[a-z]+:\]", p[i:]):
            if "^" in m.group(0):
                raise BadPattern(f"{m.group(0)} inside [..] is not supported")
            body.append(m.group(0))
            i += m.end()
            continue
        char, i = _ere_char(p, i) if p[i] == "\\" else (p[i], i + 1)
        if char is None:
            body.append(_ERE_CLASS[p[i - 1]])
        elif p[i] == "-" and p[i + 1] != "]":
            last, i = _ere_char(p, i + 1) if p[i + 1] == "\\" else (p[i + 1], i + 2)
            if last is None or {char, last} & set("[]-"):
                raise BadPattern("this range inside [..] is not supported: write its characters one by one")
            if last.isascii():
                body.append(f"{char}-{last}")
                continue
            # grep orders other letters by the locale: such a range is an error or matches nothing
            letters = {chr(k) for k in range(ord(char), ord(last) + 1)}
            if not 0 < len(letters) <= _RANGE_MAX:
                raise BadPattern(f"the range {char}-{last} needs ripgrep on this server")
            plain |= letters & set("[]^-")
            body.append("".join(sorted(letters - set("[]^-"))))
        elif char in "[]^-":
            plain.add(char)
        else:
            body.append(char)
    text = "".join(["]" if "]" in plain else "", *body, *(c for c in "[^-" if c in plain)])
    if text.startswith("^") and not negate:
        text = "-^" if "-" in plain else None
    return (f"[{'^' if negate else ''}{text}]" if text else r"\^"), i + 1


def grep_env() -> dict:
    env = dict(os.environ)
    env.setdefault("LC_ALL", "C.UTF-8")    # grep -E reads a class of letters by characters, not bytes
    return env


def check_pattern(pattern: str, ignore_case: bool) -> None:
    """Raise BadPattern with the engine's message when the pattern does not compile."""
    cmd = _cmd(pattern, ignore_case)
    try:
        p = subprocess.run([*cmd, "-"] if _rg() else cmd, input="", capture_output=True, text=True, timeout=10,
                           env=grep_env())
    except subprocess.TimeoutExpired:
        raise BadPattern("the pattern took too long to compile") from None
    if p.returncode not in (0, 1):
        raise BadPattern(" ".join(p.stderr.split())[:300] or f"exit {p.returncode}")


def _snippet(line: str, start: int | None, chars: int = LINE_CHARS) -> str:
    line = line.rstrip("\r\n")
    if len(line) <= chars:
        return line.strip()
    s = 0 if start is None else max(0, min(start - chars // 3, len(line) - chars))
    cut = line[s:s + chars].strip()
    return ("…" if s > 0 else "") + cut + ("…" if s + chars < len(line) else "")


# The header KI writes over an extracted document (parsers.with_provenance) is not its text: its date and path
# matched every PDF (2026-12-22: a search for dates gave 36 of 36 documents). Read on the whole line: a window
# around the match hides what the line is.
_HEADER = re.compile(r"extracted_(?:from|by|tool|at): |confidence: (?:EXTRACTED|OCR)\s*$|<!-- Generated from .*Do not edit")
_HEADER_LINES = 10


def _is_header(n: int, line: str) -> bool:
    return n <= _HEADER_LINES and bool(_HEADER.match(line))


def _line_bytes(lines: dict) -> bytes:
    """The matching line of a ripgrep --json message: `text`, or base64 in `bytes` when it is not UTF-8."""
    if "bytes" in lines:
        return base64.b64decode(lines["bytes"])
    return (lines.get("text") or "").encode("utf-8")


def _parse_rg(out: str, chars: int = LINE_CHARS) -> tuple[dict[str, list], set[str]]:
    """ripgrep --json -> (path -> [(line number, shown text)], paths finished)."""
    found: dict[str, list] = {}
    done: set[str] = set()
    for raw in out.splitlines():
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        kind, data = msg.get("type"), msg.get("data") or {}
        path = (data.get("path") or {}).get("text")
        if path is None:
            continue
        if kind == "match":
            line = _line_bytes(data.get("lines") or {})
            text = line.decode("utf-8", "replace")
            subs = data.get("submatches") or []
            start = len(line[:subs[0]["start"]].decode("utf-8", "replace")) if subs else None
            n = int(data.get("line_number") or 0)
            if not _is_header(n, text):
                found.setdefault(path, []).append((n, _snippet(text, start, chars)))
        elif kind == "end":
            done.add(path)
    return found, done


def _place(pattern: str, ignore_case: bool):
    """text -> where the match starts, for grep, which does not say (None when Python reads the pattern
    differently): only the window shown depends on it."""
    try:
        rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
    except re.error:
        return lambda _text: None
    return lambda text: m.start() if (m := rx.search(text)) else None


def _parse_grep(out: str, chars: int = LINE_CHARS, place=lambda _text: None) -> dict[str, list]:
    found: dict[str, list] = {}
    for raw in out.split("\n"):
        if "\0" not in raw:
            continue
        path, _, rest = raw.partition("\0")
        num, _, text = rest.partition(":")
        if num.isdigit() and not _is_header(int(num), text):
            found.setdefault(path, []).append((int(num), _snippet(text, place(text), chars)))
    return found


def _run(cmd: list[str], deadline: float, stdin: str | None = None) -> tuple[str, bool]:
    """-> (stdout, finished in time)."""
    left = deadline - time.monotonic()
    if left <= 0:
        return "", False
    try:
        p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, errors="replace",
                           timeout=left, env=grep_env(), stdin=None if stdin is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "", False
    return p.stdout, True


def grep_files(files: list[str], pattern: str, ignore_case: bool, deadline: float,
               chars: int = LINE_CHARS) -> tuple[dict[str, list], set[str]]:
    """Search files on disk -> (file -> [(line, text)], files not searched in time)."""
    found: dict[str, list] = {}
    late: set[str] = set()
    cmd = _cmd(pattern, ignore_case)
    for k in range(0, len(files), BATCH):
        batch = files[k:k + BATCH]
        out, ok = _run([*cmd, "--", *batch], deadline)
        if _rg():
            got, done = _parse_rg(out, chars)
            if not ok:
                late.update(f for f in batch if f not in done)
                got = {f: v for f, v in got.items() if f in done}
        else:
            got = _parse_grep(out, chars, _place(pattern, ignore_case)) if ok else {}
            if not ok:
                late.update(batch)
        found.update(got)
    return found, late


def grep_text(text: str, pattern: str, ignore_case: bool, deadline: float,
              chars: int = LINE_CHARS) -> list | None:
    """Search one text (a PDF's text layer) -> [(line, text)], None when the time ran out."""
    cmd = _cmd(pattern, ignore_case)
    if _rg():
        out, ok = _run([*cmd, "-"], deadline, text)
        if not ok:
            return None
        got, _ = _parse_rg(out, chars)
    else:
        out, ok = _run([*cmd, "--label=-", "-"], deadline, text)
        if not ok:
            return None
        got = _parse_grep(out, chars, _place(pattern, ignore_case))
    return next(iter(got.values()), [])


# ============================================================================ text layers of PDF and office files
_LAYERS: dict[str, tuple[float, str]] = {}
_LAYERS_LOCK = threading.Lock()
SCAN = "scan without stored text"
NO_TOOL = "no text extractor for this format on this server"
UNREADABLE = "the file could not be read"
MISSING = "the file is not on this server"
LATE = "not searched: the time budget ran out"


def text_layer(path: str, deadline: float) -> tuple[str | None, str | None]:
    """The text of a PDF or office file from its text layer, as `docs_get` shows it (with the provenance
    header) -> (text, None) or (None, why not). Never OCR: a scan is reported, not read."""
    import parsers  # noqa: PLC0415
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None, UNREADABLE
    with _LAYERS_LOCK:
        hit = _LAYERS.get(path)
    if hit and hit[0] == mtime:
        return hit[1], None
    mods = [m for m in parsers.runnable(path) if m.CONFIDENCE != parsers.OCR]
    if not mods:
        known = any(m.CONFIDENCE != parsers.OCR for m in parsers.registry().get(Path(path).suffix.lower(), []))
        return None, NO_TOOL if known else SCAN
    why = SCAN
    for module in mods:
        left = deadline - time.monotonic()
        if left <= 0:
            return None, LATE
        try:
            if "timeout" in inspect.signature(module.extract).parameters:
                body = module.extract(Path(path), timeout=left)
            else:
                body = module.extract(Path(path))
        except parsers.TransientError:
            return None, LATE if time.monotonic() >= deadline else UNREADABLE
        except parsers.ToolFailed:
            why = UNREADABLE
            continue
        except parsers.ExtractError:
            continue
        text = parsers.with_provenance(body, Path(path), module)
        _remember(path, mtime, text)
        return text, None
    return None, why


def _remember(path: str, mtime: float, text: str) -> None:
    cap = cache_chars()
    if len(text) > cap:
        return
    with _LAYERS_LOCK:
        _LAYERS[path] = (mtime, text)
        while sum(len(t) for _, t in _LAYERS.values()) > cap:
            _LAYERS.pop(next(iter(_LAYERS)))


# ============================================================================ stored text (add-on docs-text)
def grep_stored(db, ids: list[int], pattern: str, ignore_case: bool, deadline: float,
                chars: int = LINE_CHARS) -> dict[int, list] | None:
    """Search the stored text of these documents in SQL -> id -> [(line, text)]; None past the deadline.
    The pattern is translated as for code_grep (bin/pg_code.py); BadPattern for one it cannot run."""
    import psycopg  # noqa: PLC0415

    import pg_code  # noqa: PLC0415
    by_hand = bool(ignore_case and pg_code._BY_HAND.search(pattern))
    try:
        rx = pg_code.translate(pattern, fold=by_hand)
    except pg_code.Unsupported as e:
        raise BadPattern(str(e)) from None
    m = re.match(r"^\(\?([a-z]+)\)", rx)
    file_rx = f"(?n{m.group(1)}){rx[m.end():]}" if m else f"(?n){rx}"
    ci = ignore_case and not by_hand
    op, flags = ("~*", "i") if ci else ("~", "")
    sql = (f"SELECT d.id, l.n, left(l.line, 20000), regexp_instr(l.line, %(rx)s, 1, 1, 0, %(flags)s) "
           f"FROM doc_documents d JOIN doc_content c ON c.hash = d.hash CROSS JOIN LATERAL ("
           f"  SELECT t.line, t.n FROM regexp_split_to_table(c.doc, E'\\n') WITH ORDINALITY AS t(line, n) "
           f"  WHERE t.line {op} %(rx)s) l "
           f"WHERE d.id = ANY(%(ids)s) AND c.doc <> '' AND c.doc {op} %(file_rx)s ORDER BY d.id, l.n")
    left = int((deadline - time.monotonic()) * 1000)
    if left <= 0:
        return None
    try:
        with db.transaction():
            db.execute(f"SET LOCAL statement_timeout = {left}")
            rows = db.execute(sql, {"rx": rx, "file_rx": file_rx, "ids": ids, "flags": flags}).fetchall()
    except psycopg.errors.QueryCanceled:
        return None
    except psycopg.errors.InvalidRegularExpression as e:
        raise BadPattern(str(e).strip()[:300]) from None
    out: dict[int, list] = {}
    for doc_id, n, line, pos in rows:
        if not _is_header(int(n), line):
            out.setdefault(doc_id, []).append((int(n), _snippet(line, (pos - 1) if pos else None, chars)))
    return out


# ============================================================================ the answer
def summary(matched: int, searched: int, holes: dict[str, list], lines_mode: bool, matched_lines: int,
            shown: int, brief: bool = False) -> str:
    """The first line under `[projects: …]`; bin/ki_core.paginate repeats it on every page and adds the
    page."""
    word = "document" if matched == 1 else "documents"
    head = f"[docs_grep: {matched} {word} match, of {searched} searched"
    missing = sum(len(v) for v in holes.values())
    if missing:
        head += f"; {missing} not searchable (listed at the end), so the list may miss documents"
    else:
        head += "; every indexed document in scope was searched"
    if lines_mode:
        head += f"; {matched_lines} matching lines, up to {shown} shown per document"
    else:
        head += "; one line per document: name (matching lines)" if brief else "; one line per document, by path"
    return head + "]"


def check_summary(asked: int, matched: int, holes: int, unknown: int) -> str:
    """The first line of a call that lists its documents (`docs`)."""
    head = f"[docs_grep: {matched} of {asked} listed documents match, {asked - matched - holes - unknown} do not"
    if holes:
        head += f", {holes} could not be searched"
    if unknown:
        head += f", {unknown} names not resolved"
    return head + "; each line shown was read in the document text now, it needs no second read]"
