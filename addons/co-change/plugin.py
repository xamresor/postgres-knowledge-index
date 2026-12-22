"""co-change — files that change together, from git history (Knowledge Index Pro, BSL 1.1).

The code graph sees calls, imports and routes. It does not see that a migration, its model, the API
resource and the Vue form are always edited in the same commit: that coupling lives in the history. At
the end of `ki update` this add-on reads `git log` of every indexed repository once and keeps the
pairs of files that changed together often. Two tools then use it:

  co_change       the files that usually change with this one (any project, frontend included)
  co_change_gaps  for a diff: files that usually change with the changed ones but are not in it
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections import Counter

NAME = "co-change"
BSL = True                    # paid add-on: needs a license or a personal-use declaration (bin/license.py)
DESCRIPTION = "files that change together, from git history (co_change, co_change_gaps)"
STATUS = "stable"
WHY = "Since before 0.16.0; the counting has not changed since 0.21.0. Its effect on answers is not measured."
SINCE = "18.months"
MAX_COMMITS = 4000
MAX_FILES_PER_COMMIT = 30      # a mass rename or a formatter run says nothing about coupling
MIN_TOGETHER = 3
GIT_TIMEOUT = {"rev-parse": 30, "log": 300}   # seconds; a git that hangs (a dead mount) must not hold the build
MIN_RATIO = 0.4                # together / changes of the rarer file
# build output, lock files and caches change with everything and mean nothing
NOISE = re.compile(r"(\.tsbuildinfo|\.lock|lock\.json|lock\.yaml|\.map|\.min\.js|/dist/|/build/|/\.next/|"
                   r"/public/(js|css|build)/|/storage/|/node_modules/|/vendor/)$|(/dist/|/build/|/\.next/|/vendor/)")

# which content the tools answer for (bin/surface.py): git history of code, so not in a documents-only view
CONTENT = {"co_change": (frozenset({"code"}), ""), "co_change_gaps": (frozenset({"code"}), "")}

TOOLS = [
    {"name": "co_change",
     "description": "Files that usually change in the same commit as this one, from git history: the "
                    "coupling the code graph cannot see (a migration with its model, resource and Vue "
                    "form). Give a file path or a part of it.",
     "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {
         "file": {"type": "string", "description": "a file path or its end, e.g. 'Models/Order.php'"},
         "project": {"type": "string", "description": "the project of the file, when the path is ambiguous"},
         "limit": {"type": "integer", "description": "how many partners (default 15)"}},
                     "required": ["file"]}},
    {"name": "co_change_gaps",
     "description": "For a diff: the files that usually change together with the changed ones but are "
                    "missing from it. A reminder of what a pull request may have forgotten.",
     "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {
         "diff": {"type": "string", "description": "unified diff text (git diff base...head)"},
         "files": {"type": "array", "items": {"type": "string"}, "description": "instead of a diff: paths"}}}},
]


def _store(core) -> str:
    return os.path.join(os.path.dirname(core.GRAPH), "cochange.json")


def _code_dirs(core) -> dict[str, list[str]]:
    """project -> its code folders, from ki.projects.toml (the core's own tiny reader rules)."""
    try:
        with open(core.paths.config_file("ki.projects.toml"), encoding="utf-8") as f:
            txt = f.read()
    except OSError:
        return {}
    out = {}
    for block in re.split(r"(?m)^\[\[project\]\]\s*$", txt)[1:]:
        name = re.search(r'(?m)^\s*name\s*=\s*"([^"]+)"', block)
        code = re.search(r"(?m)^\s*code\s*=\s*(.+)$", block)
        if name and code:
            out[name.group(1)] = [os.path.normpath(p) for p in re.findall(r'"([^"]+)"', code.group(1).split("#", 1)[0])]
    # A git project names its folders relative to the repository. With `keep_repo` the build writes where
    # the repository lives into <data>/cache/sources.json: take the folders from there.
    try:
        with open(os.path.join(core.KI, "cache", "sources.json"), encoding="utf-8") as f:
            kept = json.load(f).get("projects") or {}
    except (OSError, ValueError):
        kept = {}
    for project, dirs in kept.items():
        if not any(os.path.isabs(p) for p in out.get(project, [])):
            out[project] = [os.path.normpath(p) for _base, p in dirs]
    return out


def _git(core, folder: str, command: str, *args: str) -> str | None:
    """The output of one git command in an indexed folder, or None when it failed or took too long."""
    # 2026-12-17: core.GIT_SAFE, as every git command in an indexed folder (bin/ki_core.py)
    try:
        p = subprocess.run(["git", *getattr(core, "GIT_SAFE", ()), "-C", folder, command, *args], capture_output=True,
                           text=True, errors="replace", timeout=GIT_TIMEOUT[command])
    except subprocess.TimeoutExpired:
        print(f"  co-change: git {command} in {folder} took over {GIT_TIMEOUT[command]} s: left out")
        return None
    return p.stdout if p.returncode == 0 else None


def build(core) -> None:
    dirs = _code_dirs(core)
    roots: dict[str, list[tuple[str, str]]] = {}       # git root -> [(project, code dir)]
    for project, ds in dirs.items():
        for d in ds:
            top = _git(core, d, "rev-parse", "--show-toplevel")
            if top is not None:
                roots.setdefault(top.strip(), []).append((project, d))
    changes: Counter = Counter()
    together: Counter = Counter()
    for root, owners in roots.items():
        log = _git(core, root, "log", "--no-merges", f"--since={SINCE}", f"-n{MAX_COMMITS}", "--name-only",
                   "--pretty=format:@@")
        for commit in (log or "").split("@@"):
            files = set()
            for rel in filter(None, (x.strip() for x in commit.splitlines())):
                if NOISE.search("/" + rel):
                    continue
                full = os.path.join(root, rel)
                for project, d in owners:
                    if full.startswith(d + os.sep):
                        files.add(f"{project}:{os.path.basename(d)}/{os.path.relpath(full, d)}")
                        break
            if not 1 < len(files) <= MAX_FILES_PER_COMMIT:
                changes.update(files)
                continue
            changes.update(files)
            fs = sorted(files)
            for i, a in enumerate(fs):
                for b in fs[i + 1:]:
                    together[(a, b)] += 1
    pairs = []
    for (a, b), n in together.items():
        ratio = n / min(changes[a], changes[b])
        if n >= MIN_TOGETHER and ratio >= MIN_RATIO:
            pairs.append([a, b, n, round(ratio, 2)])
    pairs.sort(key=lambda p: (-p[2], p[0]))
    tmp = _store(core) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"built": time.strftime("%Y-%m-%d %H:%M"), "since": SINCE, "pairs": pairs,
                   "changes": dict(changes)}, f)
    os.replace(tmp, _store(core))
    print(f"  co-change: {len(pairs)} pairs from {len(roots)} repositories")


def _load(core) -> dict:
    try:
        with open(_store(core), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        raise core.ToolError("co-change: no history index yet (it is built by the next ki update)") from None


def _visible(key: str, allowed) -> bool:
    return allowed is None or key.split(":", 1)[0] in allowed


def call(name, args, allowed, core) -> str:
    data = _load(core)
    pairs = [p for p in data["pairs"] if _visible(p[0], allowed) and _visible(p[1], allowed)]
    if name == "co_change":
        want = str(args["file"]).lstrip("./")
        proj = args.get("project") or ""
        keys = {k for p in pairs for k in p[:2]
                if k.split(":", 1)[1].endswith(want) and (not proj or k.startswith(proj + ":"))}
        if not keys:
            seen = [k for k in data["changes"] if k.split(":", 1)[1].endswith(want) and _visible(k, allowed)]
            if seen:
                return (f"{seen[0]} changed in {data['changes'][seen[0]]} commits in the last {data['since'].replace('.', ' ')}, "
                        f"but no other file changes with it in at least {int(MIN_RATIO * 100)}% of those commits")
            return f"(no file ending with '{want}' in the git history of the indexed code)"
        if len(keys) > 1:
            return "Several files match; pass a longer path:\n" + "\n".join(f"- {k}" for k in sorted(keys)[:20])
        key = keys.pop()
        rows = sorted(((p[1] if p[0] == key else p[0], p[2], p[3]) for p in pairs if key in p[:2]),
                      key=lambda r: (-r[1], r[0]))[: int(args.get("limit") or 15)]
        head = f"{key}: changed in {data['changes'].get(key, 0)} commits in the last {data['since'].replace('.', ' ')}"
        return head + "\n" + "\n".join(
            f"- {other}  together {n}x ({int(r * 100)}% of the rarer file's changes)"
            + ("  [other project]" if other.split(':', 1)[0] != key.split(':', 1)[0] else "")
            for other, n, r in rows)
    # co_change_gaps
    import review
    changed = review.parse_diff(args["diff"]) if args.get("diff") else review.parse_files(args.get("files") or [])
    if not changed:
        raise core.ToolError("co_change_gaps: pass 'diff' or 'files'")
    keys_by_path = {k: k.split(":", 1)[1] for p in pairs for k in p[:2]}
    in_diff = {k for k, path in keys_by_path.items() if any(c == path or c.endswith("/" + path) for c in changed)}
    gaps: dict[str, list[tuple[str, int, float]]] = {}
    for a, b, n, r in pairs:
        for x, y in ((a, b), (b, a)):
            if x in in_diff and y not in in_diff:
                gaps.setdefault(y, []).append((x, n, r))
    if not gaps:
        return "(nothing that usually changes with these files is missing)"
    rows = sorted(gaps.items(), key=lambda kv: -max(n for _, n, _ in kv[1]))[:25]
    return ("Usually changed together with this diff, but not in it:\n"
            + "\n".join(f"- {f}  (with {', '.join(x.split(':', 1)[1].rsplit('/', 1)[-1] for x, _, _ in w[:3])}; "
                        f"{max(n for _, n, _ in w)}x, {int(max(r for _, _, r in w) * 100)}%)" for f, w in rows))
