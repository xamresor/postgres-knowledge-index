#!/usr/bin/env python3
"""The files of an indexed project, read where they live: the one filter between a project and the KI.

A project's code is never copied into the KI data folder. Every reader takes the project's files
through this module: the build (the manifest that decides "unchanged", and the short-lived copy that
graphify reads, see `stage`), the enrichers (bin/enrich.py, link_data.py, link_php_calls.py,
link_rationale.py, link_scip.py), repo_map's unused scan, code_grep and the code-grep publish into
Postgres.

A code folder `/x/api/app` is seen as `app/...`: the folder's own name is the first part of every path,
so node paths (`source_file`) and ids keep the form they had when the build staged a copy under
`repos/<project>/<folder name>/`.

The filter (it was the rsync line of bin/ki):
  * left out by name, at any depth below the listed folder: EXCLUDE_NAMES and EXCLUDE_GLOBS
    (`vendor`, `node_modules`, `tests`, build output, images, `*.json`, `*.lock`, ...);
  * secrets: `.env` and `.env.*` (but `.env.example`), key and credential files and data dumps by name
    (SECRET_NAMES, SECRET_GLOBS: `*.pem`, `id_rsa*`, `.npmrc`, `*.sql`, ...), and `bootstrap/cache` (the
    DB password and APP_KEY after `config:cache`). `bootstrap/cache` is matched with the listed folder's own name, so
    `code = [".../bootstrap"]` still leaves out its `cache/`;
  * the listed folder itself is always taken, also when it is a symlink or carries an excluded name
    (`code = [".../public"]`);
  * a symlink whose target is absolute or leaves the listed folder (checked on the link text, as rsync
    --safe-links does) is left out; a symlinked folder is not walked into; devices, pipes and sockets
    are left out.

Where the folders come from (`Tree.open`):
  * a JSON file `{"data": <data dir>, "projects": {name: [[folder name, path], ...]}}` (bin/ki writes it
    for a build: `sources` below), or
  * a folder laid out like the old stage, `<dir>/<project>/<folder name>/...` (tests and old callers);
    it is walked as it is, without the filter.

CLI (bin/ki):
  project_files.py manifest <folder>...           one line per file: path, size, mtime (the "unchanged" check)
  project_files.py stage <dest> <folder>...       the filtered copy for graphify; exit 1 on an error or no files
  project_files.py sources <out.json> <data> <project>=<folder>[,<folder>...]...
  project_files.py secret-globs                   the names and globs of secret files, one per line
"""
from __future__ import annotations

import fnmatch
import json
import os
import posixpath
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Files that hold keys, passwords or data dumps by their very name. 2026-12-17: before, only `.env*` and
# `bootstrap/cache` were left out, and code_read answered `api:docker-compose.override.yml`, `deploy/id_rsa`
# or a `*.sql` dump verbatim. Left out of the build, of every tool that reads code, and (`secret`, below)
# of the docs roots. A name-based list: it does not find a password typed into an ordinary source file;
# for that the answers pass ki_core.redact_secrets.
SECRET_NAMES = frozenset({
    ".env", ".npmrc", ".pypirc", ".netrc", ".htpasswd", ".git-credentials", "docker-compose.override.yml",
})
SECRET_GLOBS = (
    ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "id_rsa*", "id_ed25519*",
    "id_ecdsa*", "*.tfvars", "*.tfstate*", "*.kdbx", "*.sqlite", "*.dump",
    "secrets.*",
    # Dumps and data files, not code (narrowed 2026-12-18, one day after the list was written): `*.sql` took
    # schema and migration files out of a CODE index, and `credentials.*` hid source files such as
    # `credentials.ts`. A dump is named as one; a credentials file is data, by its extension.
    "*dump*.sql", "*backup*.sql", "*.sql.gz", "*.sql.zip",
    "credentials.json", "credentials.yml", "credentials.yaml", "credentials.xml", "credentials.csv",
    "credentials.txt", "credentials.md", "credentials.ini", "credentials.toml", "credentials.env", "credentials.*.enc",
)
EXCLUDE_NAMES = frozenset({
    ".git", "vendor", "node_modules", "storage", "public", "dist", "build", ".next", ".nuxt",
    ".output", "coverage", ".turbo", ".cache", "tests", "graphify-out",
}) | SECRET_NAMES
EXCLUDE_GLOBS = (
    "*.png", "*.svg", "*.jpg", "*.jpeg", "*.gif", "*.ico", "*.webp", "*.bmp", "*.pdf",
    "*.woff", "*.woff2", "*.ttf", "*.eot", "*.map", "*.min.js", "*.min.css", "*.lock", "*.json",
) + SECRET_GLOBS
INCLUDE_NAMES = frozenset({".env.example"})
EXCLUDE_PATHS = (("bootstrap", "cache"),)


def excluded(parts: list[str] | tuple[str, ...]) -> bool:
    """Is the entry `parts` (the listed folder's name first) left out? parts[0] is never tested alone:
    the listed folder is the owner's word."""
    for i in range(1, len(parts)):
        name = parts[i]
        if name in INCLUDE_NAMES:
            continue
        if name in EXCLUDE_NAMES or any(fnmatch.fnmatchcase(name, g) for g in EXCLUDE_GLOBS):
            return True
        for pat in EXCLUDE_PATHS:
            n = len(pat)
            if i + 1 >= n and tuple(parts[i + 1 - n:i + 1]) == pat:
                return True
    return False


def secret(parts: list[str] | tuple[str, ...]) -> bool:
    """Does any part of this path carry a secret's name (SECRET_NAMES, SECRET_GLOBS)? For a docs root,
    where the code excludes do not apply (a PDF and a `build/` folder are documents there) but a key file
    or a dump is as secret as in the code. Every part is tested, the first one too."""
    return any(name not in INCLUDE_NAMES
               and (name in SECRET_NAMES or any(fnmatch.fnmatchcase(name, g) for g in SECRET_GLOBS))
               for name in parts)


def _unsafe_link(target: str, inside: str) -> bool:
    """rsync --safe-links: an absolute target, or one that climbs out of the listed folder.
    `inside` is the link's folder below the listed folder ("" at its top)."""
    if not target or target.startswith("/"):
        return True
    norm = posixpath.normpath(posixpath.join(inside, target)) if inside else posixpath.normpath(target)
    return norm == ".." or norm.startswith("../")


def _real_kept(path: str, folder: str, base: str) -> bool:
    """Does `path` (maybe a link, maybe behind a linked folder) really lie in `folder`, at a place the
    filter keeps? `notes.php -> .env` and `conf.php -> bootstrap/cache/config.php` stay inside the
    folder, so --safe-links lets them pass; a reader that works in place would open the secret."""
    real, root = os.path.realpath(path), os.path.realpath(folder)
    if real != root and not real.startswith(root + os.sep):
        return False
    rel = os.path.relpath(real, root)
    return rel == "." or not excluded([base] + rel.split(os.sep))


def walk(folder: str, base: str | None = None, errors: list[str] | None = None):
    """Every entry the filter keeps under `folder` -> (path "base/...", absolute path, kind) with kind
    "file" or "link" (a safe symlink; its target may be a folder or missing). Sorted by name, so two
    walks of the same tree give the same order. Folders that cannot be read go into `errors`."""
    folder = folder.rstrip("/") or "/"
    base = base or os.path.basename(folder)

    def rec(abs_dir: str, parts: list[str]):
        try:
            with os.scandir(abs_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as e:
            if errors is not None:
                errors.append(f"{abs_dir}: {e.strerror or e}")
            return
        for e in entries:
            p = parts + [e.name]
            if excluded(p):
                continue
            try:
                if e.is_symlink():
                    target = os.readlink(e.path)
                    if not _unsafe_link(target, "/".join(p[1:-1])) and _real_kept(e.path, folder, base):
                        yield "/".join(p), e.path, "link"
                elif e.is_dir(follow_symlinks=False):
                    yield from rec(e.path, p)
                elif e.is_file(follow_symlinks=False):
                    yield "/".join(p), e.path, "file"
            except OSError as err:
                if errors is not None:
                    errors.append(f"{e.path}: {err.strerror or err}")

    yield from rec(folder, [base])


def manifest(folders: list[str]) -> list[str]:
    """What the build's "unchanged" check hashes: one line per kept file or link."""
    out = []
    for folder in folders:
        for rel, path, kind in walk(folder):
            try:
                if kind == "link":
                    out.append(f"{rel} -> {os.readlink(path)}")
                else:
                    st = os.stat(path, follow_symlinks=False)
                    out.append(f"{rel} {st.st_size} {st.st_mtime_ns}")
            except OSError:
                continue
    return sorted(out)


def stage(dest: str, folders: list[str]) -> tuple[int, list[str]]:
    """The filtered copy of `folders` under `dest/<folder name>/` (mtimes kept, safe links kept as
    links). graphify reads it, and the build removes it when graphify ends. -> (files, errors)."""
    errors: list[str] = []
    files = 0
    for folder in folders:
        folder = folder.rstrip("/")
        base = os.path.basename(folder)
        os.makedirs(os.path.join(dest, base), exist_ok=True)
        for rel, path, kind in walk(folder, base, errors):
            to = os.path.join(dest, rel)
            os.makedirs(os.path.dirname(to), exist_ok=True)
            try:
                if kind == "link":
                    os.symlink(os.readlink(path), to)
                else:
                    shutil.copy2(path, to, follow_symlinks=False)
                    files += 1
            except OSError as e:
                errors.append(f"{path}: {e.strerror or e}")
    return files, errors


class Tree:
    """The code of every project for a reader: (project, source_file) -> the file where it lives."""

    def __init__(self, projects: dict[str, list[tuple[str | None, str]]], data_dir: str, filtered: bool):
        self.projects = projects          # name -> [(folder name, path)]; folder name None = legacy stage
        self.data_dir = data_dir
        self.filtered = filtered

    @classmethod
    def open(cls, arg: str) -> "Tree":
        if os.path.isfile(arg):
            with open(arg, encoding="utf-8") as fh:
                spec = json.load(fh)
            projects = {str(n): [(str(b), str(p)) for b, p in dirs]
                        for n, dirs in (spec.get("projects") or {}).items()}
            return cls(projects, str(spec.get("data") or os.path.dirname(os.path.abspath(arg))), True)
        projects = {}
        if os.path.isdir(arg):
            for name in sorted(os.listdir(arg)):
                p = os.path.join(arg, name)
                if not name.startswith(".") and os.path.isdir(p):
                    projects[name] = [(None, p)]
        return cls(projects, os.path.dirname(os.path.abspath(arg)), False)

    def roots(self, name: str) -> list[tuple[str | None, str]]:
        return self.projects.get(name, [])

    def files(self, exts: tuple[str, ...] | None = None, names: list[str] | None = None):
        """-> (project, source_file, path, root) for every file a reader may open. `root` is the folder
        the real path must stay in (graph.read_source)."""
        for name in (names if names is not None else sorted(self.projects)):
            for base, folder in self.roots(name):
                if base is None:   # a legacy stage folder: walked as it is
                    for dp, dirs, fns in os.walk(folder):
                        dirs.sort()
                        for fn in sorted(fns):
                            if exts is None or fn.endswith(exts):
                                fp = os.path.join(dp, fn)
                                yield name, os.path.relpath(fp, folder).replace(os.sep, "/"), fp, folder
                    continue
                for rel, path, kind in walk(folder, base):
                    if exts is not None and not rel.endswith(exts):
                        continue
                    if kind == "link" and not os.path.isfile(path):
                        continue
                    yield name, rel, path, folder

    def locate(self, name: str, source_file: str) -> tuple[str | None, str | None]:
        """The real path and root of a node's file, or (None, None) when the filter leaves it out."""
        sf = source_file.lstrip("/")
        for base, folder in self.roots(name):
            if base is None:
                return os.path.join(folder, sf), folder
            head, _, rest = sf.partition("/")
            if head == base and rest and not excluded(sf.split("/")):
                path = os.path.join(folder, rest)
                return (path, folder) if _real_kept(path, folder, base) else (None, None)
        return None, None

    def read(self, name: str, source_file: str) -> str | None:
        import graph  # noqa: PLC0415
        path, root = self.locate(name, source_file)
        return graph.read_source(path, root) if path else None


def write_sources(out: str, data: str, specs: list[str]) -> None:
    """The build's map of where each project's code lives (`<project>=<folder>,<folder>`)."""
    projects = {}
    for s in specs:
        name, _, csv = s.partition("=")
        projects[name] = [[os.path.basename(d.rstrip("/")), d.rstrip("/")] for d in csv.split(",") if d]
    tmp = out + ".tmp"
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"data": data, "projects": projects}, fh, indent=1)
    os.replace(tmp, out)


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "manifest":
        sys.stdout.write("".join(line + "\n" for line in manifest(argv[1:])))
        return 0
    if len(argv) >= 3 and argv[0] == "stage":
        files, errors = stage(argv[1], argv[2:])
        for e in errors[:5]:
            print(f"error: {e}", file=sys.stderr)
        if errors:
            return 1
        if files == 0:
            print("no files", file=sys.stderr)
            return 3
        print(files)
        return 0
    if argv == ["secret-globs"]:      # for the docs staging of bin/ki: one name or glob per line
        sys.stdout.write("".join(g + "\n" for g in sorted(SECRET_NAMES) + list(SECRET_GLOBS)))
        return 0
    if len(argv) >= 3 and argv[0] == "sources":
        write_sources(argv[1], argv[2], argv[3:])
        return 0
    print(__doc__.split("CLI (bin/ki):")[1], file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
