#!/usr/bin/env python3
r"""code_grep over the table `code_files`: the indexed code in Postgres, searched like ripgrep searches it.

Why this module exists
----------------------
The file backend runs ripgrep in each project's own folders for every code_grep call, so the server needs
the code on its disk. This backend stores the files at publish time (bin/pg_publish.py, one row per
file) and searches them with a Postgres regular expression, with a trigram index to skip the files that
cannot match. The answer is the text ki_core.code_grep prints from ripgrep's output.

What ripgrep does and this module copies:
  * which files: no symlinks, no binary files (a NUL byte), no hidden files or folders unless a glob
    names them, `-g` globs with gitignore rules (a later glob wins, a whitelist drops the rest);
  * order: by path, compared folder by folder (`--sort path`), lines in file order;
  * at most 20 matching lines per file (`--max-count 20`), a line of 300 bytes or more with its line
    end printed as "[Omitted long matching line]" (`--max-columns 300`);
  * Python reads ripgrep's output in text mode: "\r\n" and a lone "\r" both end a line there.

The regular expression: ripgrep uses Rust's syntax, Postgres its own (ARE). `translate()` rewrites the
common constructs and refuses the rest with a clear message:
  rewritten   \b \B -> \y \Y;  \< \> -> \m \M;  \z -> \Z;  \xNN \x{..} \u.. -> \uNNNN / \UNNNNNNNN;
              (?P<n>..) (?<n>..) -> (..);  (?i) (?x) at the start -> embedded options;
              (?m) (?s) (?U) (?u) are dropped (one line at a time, they change nothing).
  rewritten   a scoped flag (?i:..) (?-i:..) and a flag in the middle (?i) (?-i): ARE has neither, so
              inside its reach every letter becomes a class of both cases (a -> [aA], [a-c] -> [a-cA-C]).
  rewritten   the Unicode classes of UNICODE_CLASSES (\p{L} \p{Lu} \p{Ll} \p{Nd} \p{Cyrillic} ...,
              also \pL, \P{..}, \p{sc=..}) -> a bracket class of the database locale or a
              block of code points.
  refused     like ripgrep: look-around, back-references, \n (a line has no line end).
  refused     unlike ripgrep: a Unicode class that UNICODE_CLASSES does not hold, (?x) in the middle,
              nested classes and class set operations ([a[b]] && -- ~~), \D \S \W inside [..], the
              flag R, other escapes ARE does not share.
  differs     \w \d \s, case folding and the Unicode classes follow the database locale (Unicode in
              en_US.utf8) and whole blocks of code points, not Rust's Unicode tables: \p{L} is the
              locale's "alpha", a script is its main blocks. A letter with a case partner of another
              length (ß) and Rust's extra folds (the Kelvin sign for k) are not folded.

Known differences from ripgrep, all at the edges:
  * graphify-out/ at the top of a project is never stored. ripgrep's later `-g` wins over the
    `-g !graphify-out/**` that ki_core puts first, so a glob such as `*` or `*.json` searches graphify's
    caches there; here it does not.
  * A file with a NUL byte is skipped whole. ripgrep prints the matches it found before a NUL that
    comes late in a big file (and a warning line).
  * `.git` folders are not stored (the staged copies have none); `.ignore` / `.rgignore` files are
    not read; UTF-16 files are not transcoded; a byte that is not UTF-8 is stored as U+FFFD, so the
    300-byte rule counts 3 bytes for it.
  * A timed-out project shows the timeout note only; ripgrep's lines found before the timeout are lost.

Speed: the answer holds at most `room` lines, and they come in path order. `grep()` therefore asks for the
files in growing batches of that order (BATCH, then four times more each time) and stops when the room is
full. A pattern that many files match reads a few files, not all of them; a rare pattern costs a few
statements more, each helped by the trigram index.
  * A bad pattern is refused with this module's or Postgres's message, not with ripgrep's.
"""
from __future__ import annotations

import json
import os
import re
import threading

TOP_SKIP = ("graphify-out",)   # ripgrep is told `-g !graphify-out/**`; never stored (see report)
MAX_PER_FILE = 20
MAX_COLUMNS = 300
TIMEOUT_MS = 20_000


def _never_shown(rel: str) -> bool:
    """ki_core._grep_hidden: .env files and Laravel's bootstrap/cache, whatever the glob."""
    return ("/" + rel).find("/bootstrap/cache/") >= 0 or os.path.basename(rel).startswith(".env")


# --- publish --------------------------------------------------------------------------------------
def scan(root: str) -> dict[str, tuple[int, float, str]]:
    """rel path -> (size, mtime, abs path) of every file a code_grep may read under `root`."""
    out = {}
    for d, dirs, files in os.walk(root):
        rel_d = os.path.relpath(d, root)
        rel_d = "" if rel_d == "." else rel_d + "/"
        dirs[:] = [x for x in dirs if not (rel_d == "" and x in TOP_SKIP) and x != ".git"
                   and not os.path.islink(os.path.join(d, x))]
        for fn in files:
            p = os.path.join(d, fn)
            rel = rel_d + fn
            if os.path.islink(p) or _never_shown(rel):
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[rel] = (st.st_size, st.st_mtime, p)
    return out


def clear(db) -> int:
    """The add-on `code-grep` is off: no code text stays in the database. -> rows removed."""
    n = db.execute("DELETE FROM code_files").rowcount
    db.execute("DELETE FROM meta WHERE key = 'code_projects'")
    db.execute("INSERT INTO meta VALUES ('code_version', txid_current()::text) ON CONFLICT (key) DO UPDATE "
               "SET value = EXCLUDED.value")
    return n


def scan_folders(folders: list[tuple[str, str]]) -> dict[str, tuple[int, float, str]]:
    """`scan` over a project's code folders read where they live: the files bin/project_files.py keeps,
    as `<folder name>/...` (the paths of the old stage). Links are skipped, as `scan` skips them."""
    import project_files  # noqa: PLC0415
    out = {}
    for base, folder in folders:
        for rel, p, kind in project_files.walk(folder, base):
            if kind == "link" or _never_shown(rel):
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[rel] = (st.st_size, st.st_mtime, p)
    return out


def publish(db, roots: dict) -> dict[str, int]:
    """Make `code_files` hold the files of each project: project -> a folder laid out like the old stage
    (`scan`), or a list of (folder name, code folder) read in place (`scan_folders`). Only changed files
    are read; a project not in `roots` is removed. Runs inside the caller's transaction. -> counts."""
    stats = {"written": 0, "removed": 0, "kept": 0}
    db.execute("DELETE FROM code_files WHERE project <> ALL (%s)", (sorted(roots),))
    for project, root in sorted(roots.items()):
        have = {p: (s, m) for p, s, m in db.execute(
            "SELECT path, size, mtime FROM code_files WHERE project = %s", (project,))}
        found = scan_folders(root) if isinstance(root, list) else scan(root) if os.path.isdir(root) else {}
        gone = [p for p in have if p not in found]
        if gone:
            db.execute("DELETE FROM code_files WHERE project = %s AND path = ANY (%s)", (project, gone))
            stats["removed"] += len(gone)
        for rel, (size, mtime, path) in sorted(found.items()):
            if have.get(rel) == (size, mtime):
                stats["kept"] += 1
                continue
            try:
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                data = b"\0"
            if b"\0" in data:   # binary: ripgrep skips it (see the report on a late NUL byte)
                if rel in have:
                    db.execute("DELETE FROM code_files WHERE project = %s AND path = %s", (project, rel))
                continue
            db.execute("INSERT INTO code_files (project, path, size, mtime, content) VALUES (%s, %s, %s, %s, %s) "
                       "ON CONFLICT (project, path) DO UPDATE SET size = EXCLUDED.size, mtime = EXCLUDED.mtime, "
                       "content = EXCLUDED.content",
                       (project, rel, size, mtime, data.decode("utf-8", "replace")))
            stats["written"] += 1
    db.execute("INSERT INTO meta VALUES ('code_projects', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
               (json.dumps(sorted(roots)),))
    db.execute("INSERT INTO meta VALUES ('code_version', txid_current()::text) ON CONFLICT (key) DO UPDATE "
               "SET value = EXCLUDED.value")
    return stats


# --- globs, as ripgrep's -g reads them --------------------------------------------------------------
def _glob_regex(glob: str) -> str:
    out, i, n = [], 0, len(glob)
    while i < n:
        c = glob[i]
        if c == "*":
            if glob.startswith("**", i):
                before = i == 0 or glob[i - 1] == "/"
                after = i + 2 == n or glob[i + 2] == "/"
                if before and after:
                    if i + 2 == n:
                        out.append(".*")
                        i += 2
                    else:
                        out.append("(?:.*/)?")
                        i += 3
                    continue
                out.append("[^/]*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = glob.find("]", i + 2 if glob[i + 1:i + 2] in ("!", "^", "]") else i + 1)
            if j < 0:
                out.append(re.escape(c))
            else:
                body = glob[i + 1:j]
                if body[:1] in ("!", "^"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = j + 1
                continue
        elif c == "{":
            j = glob.find("}", i)
            if j < 0:
                out.append(re.escape(c))
            else:
                out.append("(?:" + "|".join(_glob_regex(p) for p in glob[i + 1:j].split(",")) + ")")
                i = j + 1
                continue
        elif c == "\\" and i + 1 < n:
            out.append(re.escape(glob[i + 1]))
            i += 2
            continue
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


class Glob:
    """One `-g` glob: gitignore rules. A glob without a slash matches a name at any depth, one with a
    slash the path from the root; a trailing slash matches folders only; `!` excludes."""

    def __init__(self, glob: str):
        self.negated = glob.startswith("!")
        g = glob[1:] if self.negated else glob
        self.dir_only = g.endswith("/")
        g = g.rstrip("/") if self.dir_only else g
        self.anchored = "/" in g
        self.rx = re.compile(_glob_regex(g.lstrip("/") if self.anchored else g) + r"\Z", re.DOTALL)

    def matches(self, rel: str, is_dir: bool) -> bool:
        if self.dir_only and not is_dir:
            return False
        return bool(self.rx.match(rel if self.anchored else rel.rsplit("/", 1)[-1]))


def visible(paths, globs: list[Glob]) -> list[str]:
    """The paths ripgrep would search with these globs (in order: a later glob wins)."""
    whitelist = any(not g.negated for g in globs)

    def verdict(rel: str, is_dir: bool):
        for g in reversed(globs):
            if g.matches(rel, is_dir):
                return not g.negated
        return None
    dirs: dict[str, bool] = {}

    def dir_ok(d: str) -> bool:
        if d not in dirs:
            parent = d.rsplit("/", 1)[0] if "/" in d else ""
            v = verdict(d, True)
            ok = (not parent or dir_ok(parent)) and v is not False \
                and (v is True or not d.rsplit("/", 1)[-1].startswith("."))
            dirs[d] = ok
        return dirs[d]
    out = []
    for rel in paths:
        if "/" in rel and not dir_ok(rel.rsplit("/", 1)[0]):
            continue
        v = verdict(rel, False)
        if v is False or (v is None and (whitelist or rel.rsplit("/", 1)[-1].startswith("."))):
            continue
        out.append(rel)
    return out


def sort_key(rel: str) -> tuple:
    """`--sort path`: folder by folder, by bytes."""
    return tuple(p.encode("utf-8", "surrogateescape") for p in rel.split("/"))


# --- the pattern ----------------------------------------------------------------------------------
class Unsupported(ValueError):
    """A pattern this backend cannot run the way ripgrep would."""


_START_FLAGS = re.compile(r"^\(\?([a-zA-Z]+)\)")
_FLAG_GROUP = re.compile(r"\(\?([a-zA-Z]*)(?:-([a-zA-Z]+))?([:)])")
# Case folding that Postgres cannot do with its own switch, so translate() writes it into the pattern:
# a (?-i) somewhere (an embedded option holds for the whole pattern), or a Unicode class (under its switch
# Postgres reads "upper" as any letter, also one without a case; Rust reads it as a letter with a case).
_BY_HAND = re.compile(r"\(\?[a-zA-Z]*-[a-zA-Z]*i|\\[pP]")

# Rust's \p{..} names (lower case, without _ - and spaces) -> what stands inside a Postgres bracket.
# A general category is the class of the database locale; a script is its main blocks of code points.
UNICODE_CLASSES = {
    **dict.fromkeys(("l", "letter", "alphabetic"), "[:alpha:]"),
    **dict.fromkeys(("lu", "uppercaseletter", "uppercase"), "[:upper:]"),
    **dict.fromkeys(("ll", "lowercaseletter", "lowercase"), "[:lower:]"),
    **dict.fromkeys(("n", "number", "nd", "decimalnumber"), "[:digit:]"),
    **dict.fromkeys(("whitespace", "space"), "[:space:]"),
    "cyrillic": "\\u0400-\\u052f",
    "greek": "\\u0370-\\u03ff\\u1f00-\\u1fff",
    "latin": "A-Za-z\\u00c0-\\u00d6\\u00d8-\\u00f6\\u00f8-\\u024f",
    "han": "\\u3400-\\u4dbf\\u4e00-\\u9fff",
    "hebrew": "\\u0590-\\u05ff",
    "arabic": "\\u0600-\\u06ff",
}


def _fold(c: str) -> str:
    """The other case of a letter when it is one character and folds back, else ''."""
    o = c.swapcase()
    return o if o != c and len(o) == 1 and o.swapcase() == c else ""


def _unicode_class(p: str, i: int, in_class: bool, ci: bool = False) -> tuple[str, int]:
    """`\p{Name}`, `\pL`, `\P{..}`, `\p{sc=..}` at p[i] -> (the ARE text, the next index). `ci`: case is
    ignored here, so "upper" and "lower" both mean a letter that has a case."""
    negate = p[i + 1] == "P"
    if p[i + 2:i + 3] == "{":
        j = p.find("}", i + 3)
        if j < 0:
            raise Unsupported("bad Unicode class: no closing }")
        name, end = p[i + 3:j], j + 1
    else:
        name, end = p[i + 2:i + 3], i + 3
    key = re.sub(r"[\s_-]", "", name.split("=", 1)[-1]).lower()
    inner = UNICODE_CLASSES.get(key)
    if not inner:
        raise Unsupported(f"the Unicode class \\p{{{name}}} is not supported (supported: L, Lu, Ll, N, Nd, "
                          "White_Space, Cyrillic, Greek, Latin, Han, Hebrew, Arabic)")
    if ci and inner in ("[:upper:]", "[:lower:]"):
        inner = "[:upper:][:lower:]"
    if in_class:
        if negate:
            raise Unsupported("a negated Unicode class (\\P{..}) inside [..] is not supported")
        return inner, end
    return f"[{'^' if negate else ''}{inner}]", end


def translate(pattern: str, fold: bool = False) -> str:
    """A Rust regular expression as a Postgres ARE with the same matches on one line (see the module
    docstring for what is rewritten and what is refused). `fold`: the whole pattern ignores case and
    switches that off somewhere ((?-i)), so the folding is written into the pattern."""
    flags = ""
    while True:
        m = _START_FLAGS.match(pattern)
        if not m:
            break
        for f in m.group(1):
            if f in "ix":
                flags += f
            elif f in "msUu":
                pass
            else:
                raise Unsupported(f"the flag (?{f}) is not supported")
        pattern = pattern[m.end():]
    ci = fold
    if "i" in flags and _BY_HAND.search(pattern):   # see _BY_HAND: the folding goes into the pattern
        flags, ci = flags.replace("i", ""), True
    stack: list[bool] = []                           # the case folding outside each open group
    out, i, n = [], 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\":
            esc, i = _escape(pattern, i, in_class=False, ci=ci)
            out.append(esc)
            continue
        if c == "[":
            cls, i = _class(pattern, i, ci)
            out.append(cls)
            continue
        if c == "(" and pattern.startswith("(?", i):
            rest = pattern[i + 2:]
            m = re.match(r"P?<([A-Za-z_][A-Za-z0-9_]*)>", rest)
            if m:
                stack.append(ci)
                out.append("(")
                i += 2 + m.end()
                continue
            if rest[:1] in ("=", "!") or rest[:2] in ("<=", "<!"):
                raise Unsupported("look-around is not supported")
            m = _FLAG_GROUP.match(pattern, i)
            if not m:
                raise Unsupported("this (?..) group is not supported")
            on, off, end = m.group(1), m.group(2) or "", m.group(3)
            for f in on + off:
                if f == "x":
                    raise Unsupported("the flag (?x) is supported only at the start of the pattern")
                if f not in "imsuU":
                    raise Unsupported(f"the flag (?{f}) is not supported")
            inside = True if "i" in on else False if "i" in off else ci
            if end == ":":           # (?i:..): the flag holds inside this group
                stack.append(ci)
                out.append("(?:")
            ci = inside              # (?i): the flag holds to the end of the enclosing group
            i = m.end()
            continue
        if c == "(":
            stack.append(ci)
        elif c == ")" and stack:
            ci = stack.pop()
        other = _fold(c) if ci else ""
        out.append(f"[{c}{other}]" if other else c)
        i += 1
    return (f"(?{''.join(sorted(set(flags)))})" if flags else "") + "".join(out)


def _hex(code: str, ci: bool = False) -> str:
    v = int(code, 16)
    if v > 0x10FFFF:
        raise Unsupported(f"bad code point: {code}")
    if ci and _fold(chr(v)):
        raise Unsupported("a letter written as a code point under a scoped (?i) is not supported: write the letter")
    return f"\\u{v:04x}" if v <= 0xFFFF else f"\\U{v:08x}"


def _escape(p: str, i: int, in_class: bool, ci: bool = False) -> tuple[str, int]:
    if i + 1 >= len(p):
        raise Unsupported("the pattern ends with a backslash")
    c = p[i + 1]
    if c in "xuU":
        width = {"x": 2, "u": 4, "U": 8}[c]
        if p[i + 2:i + 3] == "{":
            j = p.find("}", i + 3)
            if j < 0 or not re.fullmatch(r"[0-9A-Fa-f]{1,8}", p[i + 3:j]):
                raise Unsupported(f"bad escape \\{c}{{..}}")
            return _hex(p[i + 3:j], ci), j + 1
        code = p[i + 2:i + 2 + width]
        if not re.fullmatch(rf"[0-9A-Fa-f]{{{width}}}", code):
            raise Unsupported(f"bad escape \\{c}")
        return _hex(code, ci), i + 2 + width
    if c == "n":
        raise Unsupported("a line has no line end: \\n never matches (ripgrep refuses it too)")
    if c.isdigit():
        raise Unsupported("back-references are not supported")
    if c in "pP":
        return _unicode_class(p, i, in_class, ci)
    if in_class:
        if c in "DSW":
            raise Unsupported(f"\\{c} inside [..] is not supported")
        if c in "dswtrfva":
            return "\\" + c, i + 2
    else:
        table = {"b": "\\y", "B": "\\Y", "<": "\\m", ">": "\\M", "A": "\\A", "z": "\\Z"}
        if c in table:
            return table[c], i + 2
        if c in "dDsSwWtrfva":
            return "\\" + c, i + 2
    if c.isalnum():
        raise Unsupported(f"the escape \\{c} is not supported")
    return "\\" + c, i + 2


def _class(p: str, i: int, ci: bool = False) -> tuple[str, int]:
    """A bracket class at p[i]. `ci`: a scoped (?i) holds here, so each letter and each range of letters
    gets its other case."""
    out, j = ["["], i + 1
    if p[j:j + 1] == "^":
        out.append("^")
        j += 1
    first = True
    while j < len(p):
        c = p[j]
        if c == "]" and not first:
            out.append("]")
            return "".join(out), j + 1
        if c == "\\":
            esc, j = _escape(p, j, in_class=True, ci=ci)
            out.append(esc)
        elif c == "[":
            m = re.match(r"\[:\^?[a-z]+:\]", p[j:])
            if not m:
                raise Unsupported("nested classes are not supported")
            name = m.group(0)
            out.append("[:upper:][:lower:]" if ci and name in ("[:upper:]", "[:lower:]") else name)
            j += m.end()
        elif p.startswith(("&&", "--", "~~"), j):
            raise Unsupported("class set operations are not supported")
        elif ci and p[j + 1:j + 2] == "-" and p[j + 2:j + 3] not in ("", "]", "\\", "["):
            lo, hi = c, p[j + 2]                      # a range under (?i): add the range of the other case
            flo, fhi = _fold(lo), _fold(hi)
            out.append(f"{lo}-{hi}")
            if flo and fhi and ord(fhi) - ord(flo) == ord(hi) - ord(lo):
                out.append(f"{flo}-{fhi}")
            elif flo or fhi or any(_fold(chr(k)) for k in range(ord(lo), min(ord(hi), ord(lo) + 4096) + 1)):
                raise Unsupported(f"the range {lo}-{hi} under a scoped (?i) is not supported: write both cases")
            j += 3
        else:
            out.append(c + (_fold(c) if ci else ""))
            j += 1
        first = False
    raise Unsupported("unclosed [")


# --- search ---------------------------------------------------------------------------------------
_paths: dict[tuple, tuple[str, list[str]]] = {}
_paths_lock = threading.Lock()


def projects(db) -> list[str]:
    row = db.execute("SELECT value FROM meta WHERE key = 'code_projects'").fetchone()
    return json.loads(row[0]) if row else []


def _visible_paths(db, project: str, glob: str) -> list[str]:
    import pg_backend
    version = db.execute("SELECT value FROM meta WHERE key = 'code_version'").fetchone()
    version = version[0] if version else ""
    key = (pg_backend._key(), project, glob)
    with _paths_lock:
        hit = _paths.get(key)
    if hit and hit[0] == version:
        return hit[1]
    globs = [Glob("!graphify-out/**"), Glob("!.env*")] + ([Glob(glob)] if glob else []) + [Glob("!bootstrap/cache/**")]
    allp = [r[0] for r in db.execute("SELECT path FROM code_files WHERE project = %s", (project,))]
    out = sorted(visible(allp, globs), key=sort_key)
    with _paths_lock:
        _paths[key] = (version, out)
        while len(_paths) > 64:
            _paths.pop(next(iter(_paths)))
    return out


class TimedOut(Exception):
    pass


BATCH = 16   # files of the first statement; each next statement takes four times more


def grep(db, project: str, pattern: str, glob: str, ignore_case: bool, room: int) -> list[str]:
    """The lines ki_core.code_grep would add for one project, at most `room`. Raises Unsupported (or
    psycopg's error) for a bad pattern, TimedOut past TIMEOUT_MS. The files are asked for in growing
    batches of the path order, and the search stops when the room is full."""
    import time

    import psycopg
    by_hand = bool(ignore_case and _BY_HAND.search(pattern))   # -i with a (?-i) inside: fold in the pattern
    rx = translate(pattern, fold=by_hand)
    paths = _visible_paths(db, project, glob)
    if not paths or room <= 0:
        return []
    m = re.match(r"^\(\?([a-z]+)\)", rx)
    file_rx = f"(?n{m.group(1)}){rx[m.end():]}" if m else f"(?n){rx}"
    op = "~*" if ignore_case and not by_hand else "~"
    sql = (f"SELECT f.path, l.n, l.line, (right(f.content, 1) <> E'\\n' AND l.n = "
           f"  length(f.content) - length(replace(f.content, E'\\n', '')) + 1) AS open_end FROM code_files f CROSS JOIN LATERAL ("
           f"  SELECT t.line, t.n FROM regexp_split_to_table("
           f"    CASE WHEN right(f.content, 1) = E'\\n' THEN left(f.content, -1) ELSE f.content END, E'\\n')"
           f"    WITH ORDINALITY AS t(line, n) WHERE t.line {op} %(rx)s ORDER BY t.n LIMIT {MAX_PER_FILE}) l "
           f"WHERE f.project = %(project)s AND f.path = ANY (%(paths)s) AND f.content <> '' "
           f"AND f.content {op} %(file_rx)s")
    order = {p: k for k, p in enumerate(paths)}
    deadline = time.monotonic() + TIMEOUT_MS / 1000
    out: list[str] = []
    start, size = 0, BATCH
    while start < len(paths):
        batch, start, size = paths[start:start + size], start + size, size * 4
        left = int((deadline - time.monotonic()) * 1000)
        if left <= 0:
            raise TimedOut()
        try:
            with db.transaction():
                db.execute(f"SET LOCAL statement_timeout = {left}")
                rows = db.execute(sql, {"rx": rx, "file_rx": file_rx, "project": project, "paths": batch}).fetchall()
        except psycopg.errors.QueryCanceled:
            raise TimedOut() from None
        rows.sort(key=lambda r: (order[r[0]], r[1]))
        for path, n, line, open_end in rows:
            raw = f"./{path}:{n}:{_column_cut(line, open_end)}\n"
            # Python reads ripgrep's output in text mode: "\r\n" and a lone "\r" end a line too
            for ln in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")[:-1]:
                p, _, rest = ln.partition(":")
                p = p.removeprefix("./")
                if _never_shown(p):
                    continue
                out.append(f"{project}:{p}:{rest[:300]}")
                if len(out) >= room:
                    return out
    return out


def count(db, project: str, pattern: str, glob: str, ignore_case: bool, room: int) -> list[str]:
    """`project:path:<matching lines>` of every file with a match, in path order, at most `room`: what
    `ripgrep -c` counts. Errors as in grep()."""
    import time

    import psycopg
    by_hand = bool(ignore_case and _BY_HAND.search(pattern))
    rx = translate(pattern, fold=by_hand)
    paths = _visible_paths(db, project, glob)
    m = re.match(r"^\(\?([a-z]+)\)", rx)
    file_rx = f"(?n{m.group(1)}){rx[m.end():]}" if m else f"(?n){rx}"
    op = "~*" if ignore_case and not by_hand else "~"
    sql = (f"SELECT f.path, (SELECT count(*) FROM regexp_split_to_table("
           f"  CASE WHEN right(f.content, 1) = E'\\n' THEN left(f.content, -1) ELSE f.content END, E'\\n') AS t(line) "
           f"  WHERE t.line {op} %(rx)s) FROM code_files f "
           f"WHERE f.project = %(project)s AND f.path = ANY (%(paths)s) AND f.content <> '' "
           f"AND f.content {op} %(file_rx)s")
    deadline = time.monotonic() + TIMEOUT_MS / 1000
    out: list[str] = []
    start, size = 0, BATCH
    while start < len(paths) and len(out) < room:
        batch, start, size = paths[start:start + size], start + size, size * 4
        left = int((deadline - time.monotonic()) * 1000)
        if left <= 0:
            raise TimedOut()
        try:
            with db.transaction():
                db.execute(f"SET LOCAL statement_timeout = {left}")
                found = dict(db.execute(sql, {"rx": rx, "file_rx": file_rx, "project": project, "paths": batch}).fetchall())
        except psycopg.errors.QueryCanceled:
            raise TimedOut() from None
        out += [f"{project}:{p}:{found[p]}" for p in batch if found.get(p) and not _never_shown(p)]
    return out[:max(0, room)]


def _column_cut(line: str, open_end: bool) -> str:
    """`--max-columns 300`: a line whose bytes, with its line end, are more than 300 is not shown. A
    last line without a line end counts its own bytes only."""
    size = len(line.encode("utf-8")) + (0 if open_end else 1)
    return "[Omitted long matching line]" if size > MAX_COLUMNS else line
