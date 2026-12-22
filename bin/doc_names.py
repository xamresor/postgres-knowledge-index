#!/usr/bin/env python3
"""Short names of documents: the shortest thing an answer can print that every document tool accepts back.

Why this module exists
----------------------
An answer that lists 60 documents as `qmd://<collection>/<path>.md  "<title>"` spends about 170 characters on
each. The file name alone (`acme-supply-agreement`) says the same when no other document of the caller has
it. So a brief answer (setting `docs_brief`) prints:

  * the file name without `.md`, when it is the only one among the documents the caller may see;
  * else the path inside its project without `.md`, when that is the only one;
  * else the full `qmd://` path.

`resolve` is the way back, for docs_get, docs_grep, docs_filter and docs_scan: a short name, a path, both
with or without `.md`, in any case, and the original file name too (`Report_2020 v1.2`: the index turns its
signs into dashes). A name several documents have is never guessed: the caller gets the candidates.

Only the paths in the index are read, never a text.
"""
from __future__ import annotations

import re
import sqlite3

CANDIDATES_SHOWN = 10


class Ambiguous(ValueError):
    """A name that several documents have; `.uris` are the documents."""

    def __init__(self, name: str, uris: list[str]):
        self.name, self.uris = name, uris
        shown = ", ".join(u[len("qmd://"):] for u in uris[:CANDIDATES_SHOWN])
        more = f" and {len(uris) - CANDIDATES_SHOWN} more" if len(uris) > CANDIDATES_SHOWN else ""
        super().__init__(f"{name!r} names {len(uris)} documents: {shown}{more}. Pass one of these paths.")


def bare(path: str) -> str:
    """The path without its `.md`."""
    return path[:-3] if path.lower().endswith(".md") else path


def _listed(collections: list[str]) -> list[tuple[str, str]]:
    """(collection, path) of the active documents of these collections."""
    import pg_docs  # noqa: PLC0415
    if not collections:
        return []
    if pg_docs.enabled():
        with pg_docs.conn() as db:
            rows = db.execute("SELECT collection, path FROM doc_documents WHERE active AND collection = ANY(%s) "
                              "ORDER BY collection, path", (collections,)).fetchall()
            db.rollback()
        return [(c, p) for c, p in rows]
    import surface  # noqa: PLC0415
    index = surface._qmd_index()
    rows = _in_qmd(index, collections) if index else []
    if rows:
        return rows
    import ki_core  # noqa: PLC0415
    cut = len(ki_core.COLLECTION) + 1      # an index without them: the files, as docs_grep lists them
    return [(d["coll"], d["path"]) for c in collections for d in ki_core._docs_walk(c[cut:])]


def _in_qmd(index: str, collections: list[str]) -> list[tuple[str, str]]:
    con = sqlite3.connect(f"file:{index}?mode=ro", uri=True, timeout=2)
    try:
        marks = ",".join("?" * len(collections))
        return list(con.execute(f"SELECT collection, path FROM documents WHERE active = 1 AND collection IN ({marks}) "
                                "ORDER BY collection, path", collections))
    finally:
        con.close()


class Names:
    """The documents one caller may see, by name."""

    def __init__(self, docs: list[tuple[str, str]]):
        self.docs = docs
        self.by_leaf: dict[str, list[tuple[str, str]]] = {}
        self.by_path: dict[str, list[tuple[str, str]]] = {}
        for coll, path in docs:
            key = bare(path).lower()
            self.by_path.setdefault(key, []).append((coll, path))
            self.by_leaf.setdefault(key.rsplit("/", 1)[-1], []).append((coll, path))

    def short(self, coll: str, path: str) -> str:
        """The shortest name that `resolve` turns back into this document."""
        name = bare(path)
        leaf = name.rsplit("/", 1)[-1]
        for text in (leaf, name):
            if text.startswith(("[", "=")):      # an answer writes its own lines that way
                continue
            if self._find(text.lower()) == [(coll, path)]:
                return text
        return f"qmd://{coll}/{path}"

    def short_uri(self, uri: str) -> str:
        coll, _, path = uri[len("qmd://"):].partition("/")
        return self.short(coll, path)

    def _find(self, key: str) -> list[tuple[str, str]]:
        """A whole path first, then a file name, then the end of a path."""
        if key in self.by_path:
            return self.by_path[key]
        leaf = key.rsplit("/", 1)[-1]
        found = self.by_leaf.get(leaf, [])
        return [d for d in found if ("/" + bare(d[1]).lower()).endswith("/" + key)] if leaf != key else found

    def resolve(self, name: str) -> str | None:
        """The `qmd://` path of a name; None when it names no document here. Raises Ambiguous."""
        import pg_docs  # noqa: PLC0415
        text = name.strip().strip("/")
        if not text or text.startswith("#"):
            return None
        if text.startswith("qmd://"):
            coll, _, path = text[len("qmd://"):].partition("/")
            hit = [d for d in self.by_path.get(bare(path).lower(), []) if d[0] == coll]
            return f"qmd://{hit[0][0]}/{hit[0][1]}" if hit else None
        found = self._find(bare(text).lower())
        if not found:
            try:      # the name of the file on disk: the index changed its spaces, dots and underscores
                found = self._find(bare(pg_docs.handelize(text if text.lower().endswith(".md") else text + ".md")).lower())
            except ValueError:
                found = []
        if len(found) > 1:
            raise Ambiguous(name, [f"qmd://{c}/{p}" for c, p in found])
        return f"qmd://{found[0][0]}/{found[0][1]}" if found else None


def narrow(docs: list[dict], glob: str, asked: str) -> list[dict]:
    """The documents ({"coll", "path"}) a glob names. `asked` is what the caller wrote (a glob, a folder or a
    document name). When the glob itself matches nothing: the document of that name, or the same glob in the
    index's spelling (small letters, dashes for underscores, spaces and dots)."""
    import pg_code  # noqa: PLC0415
    want = pg_code.Glob(glob)
    found = [d for d in docs if want.matches(d["path"], False)]
    if found or not docs or want.negated:
        return found
    if not any(c in asked for c in "*?[{"):
        table = Names([(d["coll"], d["path"]) for d in docs])
        try:
            uri = table.resolve(asked)
            uris = {uri} if uri else set()
        except Ambiguous as e:       # a glob may name several documents
            uris = set(e.uris)
        return [d for d in docs if f"qmd://{d['coll']}/{d['path']}" in uris]
    stem, dot, ext = glob.rpartition(".")
    if not dot or not re.fullmatch(r"\w{1,5}", ext):
        stem, dot, ext = glob, "", ""
    loose = pg_code.Glob((re.sub(r"[_\s.]+", "-", stem) + dot + ext).lower())
    return [d for d in docs if loose.matches(d["path"].lower(), False)]


def names(allowed=None) -> Names:
    """The names of the documents of the caller's projects (`allowed` None: every project). Empty when the
    index cannot be read: an answer then prints full paths, and a name falls through to the old lookup."""
    import access  # noqa: PLC0415
    import ki_core  # noqa: PLC0415
    projects = ki_core.PROJECTS if allowed is None else set(ki_core.PROJECTS) & set(allowed)
    try:
        docs = _listed([f"{ki_core.COLLECTION}-{p}" for p in sorted(projects)])
    except Exception:  # noqa: BLE001 — see above
        return Names([])
    if allowed is not None:
        docs = [(c, p) for c, p in docs if access.doc_allowed(f"qmd://{c}/{p}", allowed)]
    return Names(docs)
