#!/usr/bin/env python3
"""The tool `docs_filter` of the add-on `docs-cards` (Knowledge Index, BSL 1.1): documents by the values of
their index cards, as a complete list.

The agent never writes SQL. It sends a small filter, which is checked against the schema files and turned
into parameterised SQL here:

    {"field": "governing_law", "op": "contains", "value": "England"}
    {"check": "source_code_escrow"}                       # the document has such a provision
    {"check": "source_code_escrow", "present": false}     # it has none (only documents with a card)
    {"topic": "most_favored_nation"}                      # the model said yes in a docs_scan pass (cards_scan.py)
    {"all": [<filter>, ...]}  {"any": [<filter>, ...]}  {"not": <filter>}

Ops: eq, contains, in (value: a list), gt, gte, lt, lte (date and number fields), exists, missing.
Without `where` the tool shows the schema: every field and checklist item, and how many documents have it.
"""
from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import cards_build  # noqa: E402
import cards_schema  # noqa: E402


def _scan_on() -> bool:
    """The setting `docs_scan`: while it is off no text here names the tool."""
    import tuning  # noqa: PLC0415
    return tuning.value("docs_scan") == "on"


OPS = ("eq", "contains", "in", "gt", "gte", "lt", "lte", "exists", "missing")
ORDER_OPS = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
MAX_CONDITIONS = 20
MAX_DEPTH = 4
MAX_ROWS = 2000
TOP_VALUES = 8
BRIEF_TOP, BRIEF_QUOTE = 2, 100
# the card values `v` a topic `p` of docs_scan is answered from (cards_cover.py)
TOPIC_CARD = ("p.card_item <> '' AND v.name = p.card_item AND v.kind = CASE p.card_value WHEN '' THEN 'check' ELSE "
              "'field' END AND (p.card_value = '' OR lower(v.value) = lower(p.card_value))")
LEAD_BRIEF = ("`verified at line N`: the server found the value's quote in the document text at line N; that is the "
              "check against the document, no second read is needed. `unverified`: read the document (docs_get) "
              "before you state it.")
LEAD = "A card value is a lead, not a fact: confirm it in the document (docs_get) before you state it."


class FilterError(ValueError):
    pass


class _Compiler:
    def __init__(self, schemas: dict[str, cards_schema.Schema], verified_only: bool, topics: set[str] = frozenset()):
        self.schemas, self.verified_only, self.topics = schemas, verified_only, set(topics)
        self.count = 0
        self.names: list[tuple[str, str]] = []     # (kind, name) the filter uses, in order

    def _kind_of(self, name: str, kind: str):
        found = [(s.field(name) if kind == "field" else s.check(name)) for s in self.schemas.values()]
        found = [f for f in found if f is not None]
        if not found:
            known = sorted({x.name for s in self.schemas.values()
                            for x in (s.fields if kind == "field" else s.checks)})
            raise FilterError(f"no {kind} named {name!r} in the schema of these projects "
                              f"(known: {', '.join(known) or 'none'})")
        return found[0]

    def compile(self, node, depth: int = 0) -> tuple[str, list, str]:
        """-> (SQL condition on c.doc_id, parameters, a readable label)."""
        if depth > MAX_DEPTH:
            raise FilterError(f"the filter is nested deeper than {MAX_DEPTH}")
        if not isinstance(node, dict) or not node:
            raise FilterError("a filter is an object: {field, op, value}, {check}, {all: [...]}, {any: [...]} or {not: ...}")
        for key, join in (("all", " AND "), ("any", " OR ")):
            if key in node:
                parts = node[key]
                if not isinstance(parts, list) or not parts:
                    raise FilterError(f"`{key}` takes a non-empty list of filters")
                done = [self.compile(p, depth + 1) for p in parts]
                return ("(" + join.join(d[0] for d in done) + ")", [x for d in done for x in d[1]],
                        "(" + join.join(d[2] for d in done) + ")")
        if "not" in node:
            sql, params, label = self.compile(node["not"], depth + 1)
            return f"NOT {sql}", params, f"NOT {label}"
        self.count += 1
        if self.count > MAX_CONDITIONS:
            raise FilterError(f"more than {MAX_CONDITIONS} conditions")
        ver = " AND v.verified" if self.verified_only else ""
        if "topic" in node:
            name = str(node["topic"])
            if name not in self.topics:
                raise FilterError(f"no topic named {name!r} in these projects ({'docs_scan makes one; ' if _scan_on() else ''}known: "
                                  f"{', '.join(sorted(self.topics)) or 'none'})")
            self.names.append(("topic", name))
            tver = " AND t.verified" if self.verified_only else ""
            cver = " AND v.verified" if self.verified_only else ""
            sql = ("(EXISTS (SELECT 1 FROM doc_topic_docs t JOIN doc_topics p ON p.id = t.topic_id JOIN doc_documents "
                   "td ON td.id = t.doc_id WHERE t.doc_id = c.doc_id AND p.name = %s AND t.verdict = 'yes' "
                   f"AND t.hash = td.hash{tver}) OR EXISTS (SELECT 1 FROM doc_card_values v JOIN doc_topics p ON "
                   f"{TOPIC_CARD} WHERE v.doc_id = c.doc_id AND p.project = c.project AND p.name = %s{cver}))")
            if node.get("present", True) is False:
                return f"NOT {sql}", [name, name], f"not topic {name}"
            return sql, [name, name], f"topic {name}"
        if "check" in node:
            name = str(node["check"])
            self._kind_of(name, "check")
            self.names.append(("check", name))
            sql = (f"EXISTS (SELECT 1 FROM doc_card_values v WHERE v.doc_id = c.doc_id AND v.kind = 'check' "
                   f"AND v.name = %s{ver})")
            if node.get("present", True) is False:
                return f"NOT {sql}", [name], f"no {name}"
            return sql, [name], f"has {name}"
        if "field" not in node:
            raise FilterError("a condition names a `field` or a `check`")
        name = str(node["field"])
        f = self._kind_of(name, "field")
        self.names.append(("field", name))
        op = str(node.get("op") or ("exists" if "value" not in node else "eq"))
        if op not in OPS:
            raise FilterError(f"op {op!r} is not one of {', '.join(OPS)}")
        base = f"SELECT 1 FROM doc_card_values v WHERE v.doc_id = c.doc_id AND v.kind = 'field' AND v.name = %s{ver}"
        value = node.get("value")
        if op in ("exists", "missing"):
            sql = f"EXISTS ({base})"
            return (f"NOT {sql}" if op == "missing" else sql), [name], f"{name} {op}"
        if op == "in":
            if not isinstance(value, list) or not value:
                raise FilterError("op `in` takes a list of values")
            low = [str(x).lower() for x in value]
            return f"EXISTS ({base} AND lower(v.value) = ANY(%s))", [name, low], f"{name} in {value}"
        if value is None or isinstance(value, (dict, list)):
            raise FilterError(f"op `{op}` takes one value")
        if op == "eq":
            return f"EXISTS ({base} AND lower(v.value) = lower(%s))", [name, str(value)], f"{name} = {value!r}"
        if op == "contains":
            return (f"EXISTS ({base} AND strpos(lower(v.value), lower(%s)) > 0)", [name, str(value)],
                    f"{name} contains {value!r}")
        sign = ORDER_OPS[op]
        if f.type == "date":
            day = cards_build.to_day(str(value))
            if day is None:
                raise FilterError(f"{value!r} is not a date (write YYYY-MM-DD)")
            return f"EXISTS ({base} AND v.day {sign} %s)", [name, day], f"{name} {sign} {day}"
        if f.type == "number":
            num = cards_build.to_num(str(value))
            if num is None:
                raise FilterError(f"{value!r} is not a number")
            return f"EXISTS ({base} AND v.num {sign} %s)", [name, num], f"{name} {sign} {num:g}"
        raise FilterError(f"op `{op}` works on date and number fields; {name} is {f.type}")


def _scope_sql(projects: list[str], collections: list[str]) -> tuple[str, list]:
    return "c.project = ANY(%s) AND d.collection = ANY(%s) AND d.active", [projects, collections]


def _missing(db, by_coll: dict[str, cards_schema.Schema]) -> dict[str, int]:
    """Documents in scope that the schema covers and that have no usable card: failed or not filled yet."""
    out = {"failed": 0, "waiting": 0}
    rows = db.execute(
        "SELECT d.collection, d.path, c.status FROM doc_documents d LEFT JOIN doc_cards c ON c.doc_id = d.id "
        "WHERE d.collection = ANY(%s) AND d.active AND (c.status IS NULL OR c.status <> 'ok')",
        (sorted(by_coll),)).fetchall()
    for coll, path, status in rows:
        if by_coll[coll].includes(path):
            out["failed" if status == "failed" else "waiting"] += 1
    return out


def overview(db, schemas: dict[str, cards_schema.Schema], coll_of: dict[str, str], brief: bool = False) -> str:
    lines = []

    def counted(cnt: int, ver: int) -> str:
        if not brief:
            return f"{cnt} documents ({ver} verified)"
        return f"{cnt}" + (f" ({cnt - ver} unverified)" if ver < cnt else "")

    for project, s in sorted(schemas.items()):
        coll = coll_of[project]
        n_ok = db.execute("SELECT count(*), count(*) FILTER (WHERE c.hash <> d.hash), count(*) FILTER (WHERE c.cut <> '') "
                          "FROM doc_cards c JOIN doc_documents d ON d.id = c.doc_id "
                          "WHERE c.project = %s AND d.collection = %s AND d.active AND c.status = 'ok'",
                          (project, coll)).fetchone()
        miss = _missing(db, {coll: s})
        lines.append(f"## {project}: {n_ok[0]} documents with a card"
                     + (f" ({n_ok[1]} made from an older version of the document)" if n_ok[1] else "")
                     + (f", {n_ok[2]} read only in part" if n_ok[2] else "")
                     + f"; {miss['failed']} failed, {miss['waiting']} not filled yet")
        if s.errors:
            lines.append(f"  (the schema file has mistakes: {'; '.join(s.errors[:3])})")
        if s.about:
            lines.append(f"  documents: {s.about}")
        stats = {(k, n): (cnt, ver) for k, n, cnt, ver in db.execute(
            "SELECT v.kind, v.name, count(DISTINCT v.doc_id), count(DISTINCT v.doc_id) FILTER (WHERE v.verified) "
            "FROM doc_card_values v JOIN doc_cards c ON c.doc_id = v.doc_id JOIN doc_documents d ON d.id = c.doc_id "
            "WHERE c.project = %s AND d.active GROUP BY 1, 2", (project,)).fetchall()}
        lines.append("Fields (filter: {\"field\": name, \"op\": ..., \"value\": ...}):")
        for f in s.fields:
            cnt, ver = stats.get(("field", f.name), (0, 0))
            extra = ""
            if f.type in ("date", "number") and cnt:
                col = "day" if f.type == "date" else "num"
                lo, hi = db.execute(f"SELECT min(v.{col}), max(v.{col}) FROM doc_card_values v JOIN doc_cards c "
                                    "ON c.doc_id = v.doc_id WHERE c.project = %s AND v.kind = 'field' AND v.name = %s",
                                    (project, f.name)).fetchone()
                if lo is not None:
                    extra = f"; from {lo} to {hi}"
            elif f.type in (("enum", "text") if brief else ("enum", "text", "list")) and cnt:
                top = db.execute(
                    "SELECT min(v.value), count(DISTINCT v.doc_id) n FROM doc_card_values v JOIN doc_cards c "
                    "ON c.doc_id = v.doc_id WHERE c.project = %s AND v.kind = 'field' AND v.name = %s "
                    "GROUP BY lower(v.value) ORDER BY n DESC, 1 LIMIT %s", (project, f.name, BRIEF_TOP if brief else TOP_VALUES)).fetchall()
                extra = ("; e.g. " if brief else "; most common: ") + ", ".join(f"{v} ({n})" for v, n in top)
            vals = f" one of: {', '.join(f.values)}." if f.type == "enum" else ""
            lines.append(f"  {f.name} ({f.type}): {f.ask}{vals} -- {counted(cnt, ver)}{extra}")
        lines.append("Checklist (filter: {\"check\": name}, or {\"check\": name, \"present\": false}):"
                     + (" The number: documents that have it." if brief else ""))
        for c in s.checks:
            cnt, ver = stats.get(("check", c.name), (0, 0))
            lines.append(f"  {c.name}: {c.ask} -- {counted(cnt, ver)}")
        topics = db.execute(
            "SELECT p.name, p.definition, p.card_item, p.card_value, count(t.doc_id) FILTER (WHERE t.verdict = 'yes'), "
            "count(t.doc_id) FILTER (WHERE t.verdict = 'yes' AND t.verified) FROM doc_topics p "
            "LEFT JOIN doc_topic_docs t ON t.topic_id = p.id WHERE p.project = %s GROUP BY 1, 2, 3, 4 ORDER BY 1",
            (project,)).fetchall()
        if topics:
            lines.append(("Topics of docs_scan" if _scan_on() else "Topics judged before")
                         + " (filter: {\"topic\": name}):")
            for name, definition, item, value, cnt, ver in topics:
                held = f"the cards hold it as `{item}{' = ' + value if value else ''}`" if item else counted(cnt, ver)
                lines.append(f"  {name}: {definition} -- {held}")
    return "\n".join(lines)


def _evidence(r) -> str:
    kind, name, value, section, line, quote, verified = r
    shown = "yes" if kind == "check" else value
    where = ", ".join(x for x in (f"section {section}" if section else "", f"line {line}" if line else "") if x)
    q = f' "{quote}"' if quote else ""
    flag = "" if verified else "  [unverified: the quote was not found in the text]"
    return f"   {name}: {shown}" + (f"  ({where}{':' if q else ''}{q})" if where or q else "") + flag


def cut(text: str, size: int = BRIEF_QUOTE, keep: str = "") -> str:
    """At most `size` characters; the stretch around `keep` when the text holds it (a value in its quote)."""
    text = " ".join(str(text or "").split())
    if len(text) <= size:
        return text
    at = text.lower().find(" ".join(keep.split()).lower()) if keep.strip() else -1
    start = max(0, min(at + min(len(keep), size) - size, len(text) - size)) if at >= 0 else 0
    if start:
        start = text.find(" ", start, max(start + 1, min(start + 20, at))) + 1 or start      # begin at a word
    return ("…" if start else "") + text[start:start + size].strip() + ("…" if start + size < len(text) else "")


def verdict(verified: bool, line, stale: bool = False) -> str:
    """The words a brief answer gives a value. A card made from an older text says nothing of today's."""
    if stale:
        return "unverified: the document changed since"
    if verified:
        return f"verified at line {line}" if line else "verified"
    return "unverified" + (f", line {line}" if line else "")


def _evidence_brief(r, stale: bool) -> str:
    kind, name, value, _section, line, quote, verified = r
    q = f': "{cut(quote, keep=value or "")}"' if quote else ""
    return f"{name}{'' if kind != 'field' else ' = ' + cut(value)} ({verdict(verified, line, stale)}{q})"


def run(db, args: dict, projects: list[str], coll_of: dict[str, str], note=None, brief: bool = False,
        name_of=None, asked: list | None = None) -> str:
    """The answer of docs_filter over these projects (the caller may see each of them). `brief`: one line per
    document, named by `name_of(collection, path)`. `asked`: only these documents, [(name, qmd path or None,
    why not)] (the argument `docs`); each one that is not in the list is named at the end."""
    lead = LEAD_BRIEF if brief else LEAD
    schemas = {p: s for p, s in cards_schema.all_schemas(set(projects)).items()}
    if not schemas:
        return (f"[docs_filter: no card schema for {', '.join(projects) or 'these projects'}: the owner writes "
                f"cards/<project>.toml and builds]")
    usable = {p: s for p, s in schemas.items() if not s.errors}
    where = args.get("where")
    if not where and asked is None:
        return (f"[docs_filter: the card schema of {', '.join(sorted(schemas))}. Filter with `where`.]\n" +
                ("\n" if brief else f"{lead}\n\n") + overview(db, schemas, coll_of, brief))
    topics = {r[0] for r in db.execute("SELECT DISTINCT name FROM doc_topics WHERE project = ANY(%s)",
                                       (sorted(usable),)).fetchall()}
    comp = _Compiler(usable, bool(args.get("verified_only")), topics)
    cond, params, label = comp.compile(where) if where else ("TRUE", [], "the list in `docs`")
    show = [str(x) for x in (args.get("show") or []) if isinstance(x, str)]
    for name in show:
        if not any(s.field(name) or s.check(name) for s in usable.values()):
            raise FilterError(f"show: no field or checklist item named {name!r}")
    names = list(dict.fromkeys([n for k, n in comp.names if k != "topic"] + show))
    if not where and not show:       # listed documents without a question: all their fields
        names = list(dict.fromkeys(f.name for s in usable.values() for f in s.fields))
    projs = sorted(usable)
    colls = [coll_of[p] for p in projs]
    scope, sp = _scope_sql(projs, colls)
    uris = [u for _n, u, _w in asked or [] if u]
    if asked is not None:
        cond, params = f"'qmd://' || d.collection || '/' || d.path = ANY(%s) AND {cond}", [uris, *params]
    rows = db.execute(
        f"SELECT c.doc_id, d.collection, d.path, d.title, c.hash <> d.hash, c.cut FROM doc_cards c "
        f"JOIN doc_documents d ON d.id = c.doc_id WHERE {scope} AND c.status = 'ok' AND {cond} "
        f"ORDER BY d.collection, d.path LIMIT %s", sp + params + [MAX_ROWS + 1]).fetchall()
    more = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]
    ev: dict[int, list] = {}
    if rows and names:
        for r in db.execute(
                "SELECT doc_id, kind, name, value, section, line, quote, verified FROM doc_card_values "
                "WHERE doc_id = ANY(%s) AND name = ANY(%s) ORDER BY doc_id, array_position(%s, name), seq",
                ([r[0] for r in rows], names, names)).fetchall():
            ev.setdefault(r[0], []).append(r[1:])
    tnames = [n for k, n in comp.names if k == "topic"]
    if rows and tnames:
        for r in db.execute(
                "SELECT t.doc_id, 'topic', p.name, 'yes', '', t.line, t.quote, t.verified FROM doc_topic_docs t "
                "JOIN doc_topics p ON p.id = t.topic_id WHERE t.doc_id = ANY(%s) AND p.name = ANY(%s) "
                "AND t.verdict = 'yes' UNION ALL SELECT v.doc_id, 'topic', p.name, 'yes', v.section, v.line, v.quote, "
                f"v.verified FROM doc_card_values v JOIN doc_cards c ON c.doc_id = v.doc_id JOIN doc_topics p ON "
                f"p.project = c.project AND {TOPIC_CARD} WHERE v.doc_id = ANY(%s) AND p.name = ANY(%s) "
                "ORDER BY 1, 3", ([r[0] for r in rows], tnames) * 2).fetchall():
            ev.setdefault(r[0], []).append(r[1:])
    miss = _missing(db, {coll_of[p]: s for p, s in usable.items()}) if asked is None else {"failed": 0, "waiting": 0}
    head = (f"[docs_filter: {len(rows)}{'+' if more else ''} documents match {label}; projects: {', '.join(projs)}"
            + (f"; not in this list: {miss['failed']} documents whose card failed and {miss['waiting']} not "
               f"filled yet (search them)" if miss["failed"] or miss["waiting"] else "; every document has a card" if asked is None else f"; {len(asked)} documents asked")
            + "]")
    out = [head, lead]
    if more:
        out.append(f"(only the first {MAX_ROWS}: narrow the filter)")
    for i, (doc_id, coll, path, title, stale, part) in enumerate(rows, 1):
        flags = (" [card made from an older version]" if stale else "") + (f" [card read in part: {part}]" if part else "")
        lines = [r[4] for r in ev.get(doc_id, []) if r[4]]
        if brief:
            shown = name_of(coll, path) if name_of else f"qmd://{coll}/{path}"
            values = "; ".join(_evidence_brief(r, stale) for r in ev.get(doc_id, []))
            out.append(f"{i}. {shown}" + (f": {values}" if values else "")
                       + (f" [card read in part: {part}]" if part else ""))
        else:
            out.append(f"\n{i}. qmd://{coll}/{path}  {title}{flags}")
            out += [_evidence(r) for r in ev.get(doc_id, [])]
        if note:
            note(coll, path, lines)
    if not rows:
        out.append("\n(no document matches)")
    if asked is not None:
        out += _left_out(db, asked, {f"qmd://{r[1]}/{r[2]}" for r in rows}, scope, sp, uris)
    return "\n".join(out)


def _left_out(db, asked: list, listed: set[str], scope: str, sp: list, uris: list[str]) -> list[str]:
    """The asked documents the list does not hold, by the reason."""
    cards = {r[0] for r in db.execute(
        "SELECT 'qmd://' || d.collection || '/' || d.path FROM doc_cards c JOIN doc_documents d ON d.id = c.doc_id "
        f"WHERE {scope} AND c.status = 'ok' AND 'qmd://' || d.collection || '/' || d.path = ANY(%s)",
        sp + [uris]).fetchall()}
    no_match = [n for n, u, _w in asked if u and u not in listed and u in cards]
    no_card = [n for n, u, _w in asked if u and u not in cards]
    out = []
    if no_match:
        out.append(f"\nAsked and not matching ({len(no_match)}): {', '.join(no_match)}")
    if no_card:
        out.append(f"\nAsked and without a card in these projects ({len(no_card)}): {', '.join(no_card)}")
    out += [f"\n{n!r}: {why}" for n, u, why in asked if not u]
    return out
