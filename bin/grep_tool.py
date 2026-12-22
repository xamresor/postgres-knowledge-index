#!/usr/bin/env python3
"""grep: one exact text search over the code and the documents, with the options agents know from grep.

Why this module exists
----------------------
`code_grep` searched code and `docs_grep` documents, so an agent had to know beforehand where a word stands,
and neither showed the lines around a match, only the files, or only the counts. Agents know those options
from the Grep tool of their own client and from grep itself. This tool has them, over both kinds of content:

    mode: content  matching lines (with `context` lines around each)
          files    the files and documents that match
          count    the same with the number of matching lines

Nothing new is searched here: the code part is ki_core.code_grep (same access rules, hidden files and daily
quota), the documents part is ki_core.docs_grep (complete, counted, accents folded, unreadable documents
named). `code_grep` stays listed because installed hooks and rules name it; `docs_grep` answers when it is
called, but is not listed next to this tool. A shell line (`grep … | sort`) is not emulated: run_code does that.
"""
from __future__ import annotations

import itertools
import re

MODES = ("content", "files", "count")
WHERE = ("all", "code", "docs")
CONTEXT_MAX = 10
#: The spellings of Claude Code's Grep tool and of grep's own flags -> this tool's arguments.
ALIASES = {"-i": "ignore_case", "case_insensitive": "ignore_case", "-C": "context", "head_limit": "limit",
           "max_results": "limit", "output_mode": "mode", "include": "glob"}
MODE_ALIASES = {"files_with_matches": "files", "lines": "content"}
_ROW = re.compile(r"^([A-Za-z0-9][\w.-]*):([^:\n]+):(\d+):(.*)$")
# the short form of the code part: `project:path`, then `  12: match`, `  11- line`, `  --`
_GROUP_HEAD, _GROUP_ROW = re.compile(r"[A-Za-z0-9][\w.-]*:[^\s:].*$"), re.compile(r"  (?:\d+[:-] |--\n)")
_BRIEF_COUNT = re.compile(r"(?m) \(\d+\)$")
_COUNT_ROW = re.compile(r"^([A-Za-z0-9][\w.-]*:[^\n]+):(\d+)$")
_KEY_BEGIN, _KEY_END = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY"), re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY")

TOOL = {
    "name": "grep",
    "description": "Exact text search with a regular expression over the code and the documents (Markdown, PDF, "
                   "Word, Excel, mails and other indexed files): config keys, SQL, error messages, names, numbers, "
                   "or 'find every file that mentions X'. mode: content = the matching lines, files = only which "
                   "files match, count = how many lines in each. Documents come as a complete, counted list. Not for "
                   "who calls a method or what breaks: graph_affected. Not for a question in plain words: search.",
    "inputSchema": {"type": "object", "properties": {
        "pattern": {"type": "string", "description": "regular expression (ripgrep syntax)"},
        "mode": {"type": "string", "enum": list(MODES), "description": "content (default), files or count"},
        "where": {"type": "string", "enum": list(WHERE), "description": "all (default), code or docs"},
        "context": {"type": "integer", "description": f"content: lines shown before and after each match "
                                                      f"(default 0, max {CONTEXT_MAX})"},
        "ignore_case": {"type": "boolean"},
        "glob": {"type": "string", "description": "only files matching this, e.g. '*.php' or 'contracts/**'"},
        "path": {"type": "string", "description": "only this folder (same as glob '<folder>/**')"},
        "docs": {"type": "array", "items": {"type": "string"},
                 "description": "check these documents only (names as answers print them, up to 200): one line for "
                                "each, the matching line with its number or 'no match'. Cheaper than a docs_get per "
                                "document"},
        "detail": {"type": "boolean", "description": "true = the full form, false = the short one: short document names, "
                                                       "code lines under the name of their file"},
        "limit": {"type": "integer", "description": "code: lines or files returned (default 50, max 500); "
                                                    "documents: lines shown per document (default 5, max 100)"},
        "project": {"type": "string", "description": "limit to these project(s): a name, several "
                                                    "comma-separated, or 'all'. Default: all the caller may see"}},
                    "required": ["pattern"]}}


def enabled() -> bool:
    """KI_GREP (server): the tool grep is offered (default on)."""
    import tuning  # noqa: PLC0415
    return tuning.value("grep") == "on"


def normal(args: dict) -> dict:
    """The arguments with the known other spellings turned into this tool's; its own name wins."""
    out = {k: v for k, v in args.items() if k not in ALIASES}
    for old, new in ALIASES.items():
        if old in args:
            out.setdefault(new, args[old])
    if isinstance(out.get("mode"), str):
        out["mode"] = MODE_ALIASES.get(out["mode"], out["mode"])
    return out


def windows(rows: list[str], numbers: list[int], around: int) -> list[tuple[int, bool, str]]:
    """The lines of a file within `around` of the matches -> (number, is a match, text), each line once.
    A line inside a private key is not shown: the pass over the answer knows a key by its whole block."""
    want = sorted({k for n in numbers for k in range(max(1, n - around), min(len(rows), n + around) + 1)})
    if not want:
        return []
    hidden, inside = set(), False
    for k, line in enumerate(rows, 1):
        if _KEY_BEGIN.search(line):
            inside = True
        if inside:
            hidden.add(k)
        if _KEY_END.search(line):
            inside = False
        if k >= want[-1]:
            break
    hits = set(numbers)
    return [(k, k in hits, "[a line of a private key]" if k in hidden else rows[k - 1].strip("\r")) for k in want]


def _finder(pattern: str, ignore_case: bool):
    """text -> where the longest plain word of the pattern stands in it, None when there is none: only the window
    of a cut line depends on it. (Python does not run the caller's pattern: it could take minutes on one line.)"""
    found = re.findall(r"\w{2,}", re.sub(r"\\.", " ", pattern))
    literals = sorted({w.lower() if ignore_case else w for w in found}, key=lambda w: (-len(w), w))

    def at(text: str) -> int | None:
        text = text.lower() if ignore_case else text
        return next((k for w in literals if (k := text.find(w)) >= 0), None)
    return at


def cutter(pattern: str, ignore_case: bool, chars: int):
    """text -> at most `chars` characters of it around the match, as the documents part cuts its lines."""
    import docs_grep  # noqa: PLC0415
    at = _finder(pattern, ignore_case)
    return lambda text: text if len(text) <= chars else docs_grep._snippet(text, at(text), chars)


def grouped(lines: list[str], cut) -> list[str]:
    """code_grep's rows in the short form: `project:path` once, then `  12: match` for each line. A file with one
    line keeps its row `project:path:12: match`, which is shorter. `cut(text)` shortens a long line."""
    out: list[str] = []
    rows = [(m.group(1) + ":" + m.group(2), m.group(3), cut(m.group(4).strip())) if (m := _ROW.match(ln)) else (None, "", ln)
            for ln in lines]
    for name, same in itertools.groupby(rows, key=lambda r: r[0]):
        found = list(same)
        if name is None:
            out += [text for _name, _n, text in found]
        elif len(found) == 1:
            out.append(f"{name}:{found[0][1]}: {found[0][2]}")
        else:
            out += [name, *(f"  {n}: {text}" for _name, n, text in found)]
    return out


def header_above(page: str, rest: str, longest: int) -> str:
    """The `project:path` line the first rows of a page belong to, when the short form was cut inside a file."""
    if not _GROUP_ROW.match(rest):
        return ""
    head = next((ln for ln in reversed(page.split("\n")) if not ln.startswith("  ")), "")
    return head + "\n" if _GROUP_HEAD.match(head) and len(head) < longest else ""


def with_context(lines: list[str], around: int, read, cut=None) -> tuple[list[str], dict[str, int]]:
    """code_grep's rows with the lines around them, as grep -C prints them: `project:path:12: match`,
    `project:path-11- line`, `--` between two places. `read(project, path)` -> the file's lines or None.
    `cut`: the short form, the file's name once and long lines cut by it (see `grouped`).
    -> (rows, file -> lines added, for the quota)."""
    groups: list[tuple[str, str, dict[int, str]]] = []
    other: list[str] = []
    for ln in lines:
        m = _ROW.match(ln)
        if not m:
            other.append(ln)
            continue
        proj, path, n, text = m.group(1), m.group(2), int(m.group(3)), m.group(4).strip()
        if not groups or groups[-1][:2] != (proj, path):
            groups.append((proj, path, {}))
        groups[-1][2][n] = text
    out: list[str] = []
    added: dict[str, int] = {}
    for proj, path, hits in groups:
        name = f"{proj}:{path}"
        rows = read(proj, path)
        if rows is None:
            flat = [f"{name}:{n}: {t}" for n, t in hits.items()]
            out += grouped(flat, cut) if cut else (["--"] if out else []) + flat
            continue
        last = None
        if cut:
            out.append(name)
            for n, hit, text in windows(rows, list(hits), around):
                if last is not None and n > last + 1:
                    out.append("  --")
                last = n
                out.append(f"  {n}: {cut(hits[n])}" if hit else f"  {n}- {cut(text.expandtabs(4)[:300].rstrip())}")
                if not hit:
                    added[name] = added.get(name, 0) + 1
            continue
        for n, hit, text in windows(rows, list(hits), around):
            if out and (last is None or n > last + 1):
                out.append("--")
            last = n
            if hit:
                out.append(f"{name}:{n}: {hits[n]}")
            else:
                out.append(f"{name}-{n}- {text.expandtabs(4)[:300].rstrip()}")
                added[name] = added.get(name, 0) + 1
    return out + other, added


def _code(core, args: dict, allowed, mode: str, around: int, cut=None,
          raw: list[str] | None = None) -> tuple[str, list[str], str]:
    """-> (the `[projects: …]` line, rows, the words for the summary). `cut`: the short form (`grouped`);
    `raw` then gets the rows as code_grep wrote them, for the list of sources."""
    import code_guard  # noqa: PLC0415
    sub = {k: args[k] for k in ("pattern", "glob", "path", "ignore_case", "limit", "project") if args.get(k) is not None}
    out = core._code_grep_guarded(sub, allowed, count=mode != "content")
    head, _, body = out.partition("\n\n")
    body, stopped, _ = body.partition("\n\n(stopped at ")
    if body.startswith("(no "):
        return head, [], "code: no match" if body.startswith("(no matches") else "code: none indexed here"
    rows = body.split("\n")
    if mode == "content":
        n = sum(1 for r in rows if _ROW.match(r))
        files = len({m.group(1, 2) for r in rows if (m := _ROW.match(r))})
        if cut:
            raw.append(body)
            rows = core.clean_answer(body).split("\n")      # a secret is found by its whole text: before a line is cut
        if around:
            clean = (lambda text: cut(core.clean_answer(text))) if cut else None
            rows, added = with_context(rows, around, lambda p, f: core._code_lines(p, f, allowed), clean)
            code_guard.charge(added)
        elif cut:
            rows = grouped(rows, cut)
        what = f"code: {n} line{'s' if n != 1 else ''} in {files} file{'s' if files != 1 else ''}"
        unit = "lines"
    else:
        found = [m for r in rows if (m := _COUNT_ROW.match(r))]
        notes = [r for r in rows if not _COUNT_ROW.match(r)]
        what = f"code: {len(found)} file{'s' if len(found) != 1 else ''}"
        rows = [m.group(1) + (f"  {m.group(2)} line{'s' if m.group(2) != '1' else ''}" if mode == "count" else "")
                for m in found] + notes
        unit = "files"
    if stopped:
        what += f" (stopped at the limit of {unit}: raise 'limit' or narrow the pattern)"
    return head, rows, what


def run(core, args: dict, allowed) -> str:
    """The answer of the tool. `core` is ki_core."""
    mode, where = args.get("mode") or "content", args.get("where") or "all"
    listed = args.get("docs") is not None       # a check of listed documents: one line for each, in every mode
    if listed:
        if where == "code":
            raise core.ToolError("grep: 'docs' lists documents: it goes with documents only (where: docs)")
        where = "docs"
    around = max(0, min(int(args.get("context") or 0), CONTEXT_MAX)) if mode == "content" else 0
    code_on, docs_on = core.tool_on("code_grep"), core.tool_on("docs_grep")
    import surface  # noqa: PLC0415
    names, _label, _ = core.scope_projects({**args, "project": args.get("project") or "all"}, allowed)
    has_code = bool(surface.split(names)[0])
    if where == "code" and not code_on:
        raise core.ToolError(core.switched_off("code_grep") or
                             "grep: this server shows no code text to you (no code on the server and the add-on "
                             "`code-grep` is off, or your access has no source code)")
    if where == "docs" and not docs_on:
        raise core.ToolError(core.switched_off("docs_grep") or
                             "grep: the search over documents is off here (KI_DOCS_GREP)")
    head, parts, facts = "", [], []
    cut, raw = None, []
    scope = sorted(core.PROJECTS) if names is None else sorted(names)
    if core.docs_brief(args, scope):
        import docs_grep  # noqa: PLC0415
        cut = cutter(str(args.get("pattern") or ""), bool(args.get("ignore_case")), docs_grep.line_chars(scope))
    if where != "docs" and code_on and has_code:
        try:
            head, rows, what = _code(core, args, allowed, mode, around, cut, raw)
        except core.ToolError as e:
            if where == "code" or "bad pattern" in str(e):
                raise core.ToolError(str(e).replace("code_grep: ", "grep: ", 1)) from None
            rows, what = [], "code: not searched (" + str(e).removeprefix("code_grep: ").rstrip(".") + ")"
        facts.append(what)
        if rows:
            parts.append(("code", "\n".join(rows)))
    elif where == "all" and has_code:
        facts.append("code: not searched (no code text on this server for you)")
    if where != "code" and docs_on:
        sub = {k: args[k] for k in ("pattern", "glob", "path", "ignore_case", "project", "docs", "detail")
               if args.get(k) is not None}
        if listed:
            sub.update({"limit": min(args["limit"], 100)} if args.get("limit") else {})
        elif mode == "content":
            sub.update(lines=True, context=around, **({"limit": min(args["limit"], 100)} if args.get("limit") else {}))
        try:
            out = core.docs_grep(sub, allowed)
        except core.ToolError as e:
            raise core.ToolError(str(e).replace("docs_grep: ", "grep: ", 1)) from None
        dhead, _, body = out.partition("\n\n")
        head = head or dhead
        if body.startswith("[docs_grep: "):
            total, _, body = body.partition("\n")
            facts.append(total.removeprefix("[docs_grep: ").rstrip("]"))
            if mode == "files" and not listed:
                rows, gap, unread = body.partition("\n\nNot searchable (")
                if "one line per document: name (matching lines)" in facts[-1]:      # the brief form
                    facts[-1] = facts[-1].replace(": name (matching lines)", "")
                    rows = _BRIEF_COUNT.sub("", rows)
                else:
                    rows = re.sub(r"(?m)^(qmd://\S+)  \d+ lines?  ", r"\1  ", rows)
                body = rows + gap + unread
        else:
            facts.append("documents: not searched")
        if body.strip():
            parts.append(("docs", body.strip("\n")))
    core._note_grep("\n".join(raw))      # the short rows do not name the file again
    head = head or f"[projects: {_label}]"
    text = parts[0][1] if len(parts) == 1 else "\n\n".join(f"=== {name} ===\n{body}" for name, body in parts)
    return f"{head}\n\n[grep: {'; '.join(facts) or 'nothing to search here'}]\n{text}".rstrip("\n")
