"""api-breaking — does this diff break a frontend that calls the API? (Knowledge Index Pro, BSL 1.1)

A backend change that removes a field from a response, renames a request field or drops a route
compiles and passes its own tests, and breaks a screen in another repository. The core's
`review_context` already knows which routes a diff reaches and who calls them; this add-on looks at
what the diff takes away and searches the frontends for code that still uses it:

  * a key removed from an API resource, a form request's rules, a model's $fillable/$appends/casts,
    or an array a controller returns ('deposit_due' => ...): every frontend line that still reads it;
  * a route removed or changed in routes/*.php: the frontend call sites of the old one.
"""
from __future__ import annotations

import re
import subprocess

NAME = "api-breaking"
BSL = True                    # paid add-on: needs a license or a personal-use declaration (bin/license.py)
DESCRIPTION = "api_breaking: what a backend diff removes that a frontend still uses"
STATUS = "stable"
WHY = "Since before 0.16.0; the comparison has not changed. How many breaks it finds is not measured."
KEY_RE = re.compile(r"""^[-+]\s*['"]([A-Za-z_][\w.]*)['"]\s*(?:=>|,|\])""")
ROUTE_RE = re.compile(r"""^[-+].*Route::(get|post|put|patch|delete|match|any)\(\s*['"]([^'"]+)['"]""", re.I)
API_FILE_RE = re.compile(r"(Http/Resources|Http/Requests|Http/Controllers|Models|Transformers|Serializer)")
COMMON = {"id", "data", "type", "name", "status", "message", "errors", "created_at", "updated_at", "required",
          "nullable", "string", "integer", "boolean", "array", "sometimes", "date", "numeric", "email"}

# which content the tool answers for (bin/surface.py): a backend diff against frontend code
CONTENT = {"api_breaking": (frozenset({"code"}), "")}

TOOLS = [{
    "name": "api_breaking",
    "description": "For a backend diff: response or request fields it removes and routes it drops that "
                   "frontend code still uses, with the frontend lines. Run it on a pull request that "
                   "touches API resources, form requests, models, controllers or route files.",
    "inputSchema": {"type": "object", "properties": {
        "diff": {"type": "string", "description": "unified diff text (git diff base...head)"},
        "limit": {"type": "integer", "description": "frontend lines per finding (default 8, max 50)"}},
        "required": ["diff"]},
    "annotations": {"readOnlyHint": True}}]
LIMIT, LIMIT_MAX = 8, 50
LINES_MAX = 500               # source lines in one answer, over all its findings (as code_grep)


def _removed(diff: str) -> tuple[dict[str, set[str]], list[tuple[str, str]]]:
    """-> ({removed key: files it was removed from}, [(verb, uri) of removed routes])."""
    removed: dict[str, set[str]] = {}
    added: set[str] = set()
    routes_out, routes_in = [], set()
    path = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[4:].removeprefix("b/")
            continue
        if line.startswith(("--- ", "@@", "diff ")):
            continue
        r = ROUTE_RE.match(line)
        if r and "routes/" in path:
            item = (r.group(1).upper(), r.group(2).strip("/"))
            (routes_out.append(item) if line[0] == "-" else routes_in.add(item))
            continue
        m = KEY_RE.match(line)
        if m and API_FILE_RE.search(path) and path.endswith(".php"):
            key = m.group(1).split(".")[0]
            if line[0] == "-":
                removed.setdefault(key, set()).add(path)
            else:
                added.add(key)
    keys = {k: v for k, v in removed.items() if k not in added and k not in COMMON and len(k) > 2}
    return keys, [r for r in routes_out if r not in routes_in]


# The folders the build leaves out (bin/project_files.py EXCLUDE_NAMES): dependencies and build output.
SKIP_DIRS = ("node_modules", "vendor", "dist", "build", "graphify-out", ".git", ".next", ".nuxt", ".output",
             "coverage", ".turbo", ".cache", "storage")


_HIT = re.compile(r"(.+?:\d+):(.*)", re.S)        # a line of `grep -n`


def _frontends(core, allowed) -> tuple[list[tuple[str, str | None, str]], list[str]]:
    """Every project that calls an API (it shows up as a caller) -> ([(project, folder name, folder)],
    [callers with no code on disk]). The code is read where it lives: the core's code_roots gives the
    folders of each project (<data>/cache/sources.json, written by the build). A git project without
    `keep_repo` has no checkout between builds, so it cannot be searched."""
    repos = sorted({c["repo"] for r in core._visible_routes(allowed) for c in r.get("callers", [])})
    roots = core.code_roots(repos)
    found = [(p, base, folder) for p in repos for base, folder in roots.get(p, [])]
    return found, [p for p in repos if not roots.get(p)]


def _uses(root: str, base: str | None, key: str, limit: int) -> list[tuple[str, str]]:
    """-> [("file:line", the text of that line)]"""
    pat = rf"(\.|\?\.|\[['\"]|['\"]){re.escape(key)}(\b|['\"])"
    p = subprocess.run(["grep", "-RnEI", "--include=*.ts", "--include=*.tsx", "--include=*.js", "--include=*.jsx",
                        "--include=*.vue", *(f"--exclude-dir={d}" for d in SKIP_DIRS), "-m", "5", "-e", pat, "."],
                       cwd=root, capture_output=True, text=True, errors="replace", timeout=20)
    lead = f"{base}/" if base else ""
    rows = [_HIT.match(ln.removeprefix("./")) for ln in p.stdout.splitlines()[:limit]]
    return [(lead + m.group(1), m.group(2)[:200]) for m in rows if m]


def _source_refused() -> str:
    """Why this caller gets no line of code now (bin/code_guard.py), "" when it does."""
    import code_guard
    try:
        code_guard.check("api_breaking")
    except code_guard.Refused as e:
        return str(e)
    return ""


def call(name, args, allowed, core) -> str:
    import code_guard
    limit = max(1, min(int(args.get("limit") or LIMIT), LIMIT_MAX))
    refused = _source_refused()
    printed: dict[str, int] = {}        # file -> lines of code in this answer
    keys, routes_gone = _removed(str(args["diff"]))
    fronts, missing = _frontends(core, allowed)
    names = sorted({p for p, _, _ in fronts})
    gap = (f"\nnot searched (no code on disk; for a git project set `keep_repo = true`): {', '.join(missing)}"
           if missing else "")
    out = []
    for key, files in sorted(keys.items()):
        hits = []
        for where, text in [(f"{proj}:{at}", text) for proj, base, root in fronts
                            for at, text in _uses(root, base, key, limit)][:limit]:
            if refused or sum(printed.values()) >= LINES_MAX:
                hits.append(where)
                continue
            hits.append(f"{where}:{text}")
            file = where.rpartition(":")[0]
            printed[file] = printed.get(file, 0) + 1
        if hits:
            out.append(f"- field `{key}` removed in {', '.join(sorted(f.rsplit('/', 1)[-1] for f in files))}; "
                       f"still read by the frontend:\n" + "\n".join(f"    {h}" for h in hits))
    code_guard.charge(printed)
    if routes_gone:
        rows = core._visible_routes(allowed)
        for verb, uri in routes_gone:
            callers = [c for r in rows if uri in r.get("uri", "") and verb in r.get("method", "")
                       for c in r.get("callers", [])]
            out.append(f"- route {verb} /{uri} removed or changed; "
                       + ("called from: " + "; ".join(f"{c['repo']} {c['at']}" for c in callers[:limit])
                          if callers else "no frontend call site found in the index"))
    if not out:
        checked = f"{len(keys)} removed field(s), {len(routes_gone)} removed route(s)"
        return f"(no breaking use found: {checked}, frontends searched: {', '.join(names) or 'none'}){gap}"
    head = (f"Possible breaking changes for the frontends ({', '.join(names)}). Field names are "
            "matched as text: a field of another object with the same name shows up too.")
    note = f"\n(places without their code: {refused})" if refused and keys else ""
    return head + "\n" + "\n".join(out) + note + gap
