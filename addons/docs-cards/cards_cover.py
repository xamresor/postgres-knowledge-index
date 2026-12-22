#!/usr/bin/env python3
"""Does an index card already answer a topic of `docs_scan`? (add-on `docs-cards`, Knowledge Index, BSL 1.1)

An agent took a topic from the cards with `docs_filter` and then started a pass for the same topic under another
name ("non-disparagement" is the check `no_bad_mouthing`): half of the passes of a measured run. So `docs_scan`
compares a new topic with the checklist (and the values of the enum fields) of the project's schema first:

  1. **Free**: the same definition, word for word once case and punctuation are gone, or the name of a checklist
     item without a definition. An item's name with a definition of its own is not taken here: it may narrow it.
  2. **One small model call** for the rest: the topic and the items in, one item and how the two relate out. Only
     "same" counts. A wrong "same" hides documents; a wrong "none" costs the pass that ran before.

Embeddings do not decide. Measured on 28 contract checks with the shipped embedding model: topics that ARE a check
scored 0.53-0.61 against it, "a licence that extends to the licensee's affiliates" scored 0.50-0.54 against the
wider check `licence_granted`, with the same lead over the second best. The vectors see the subject, not whether
one is a special case of the other.

The cards answer only when they are there: nearly every document in scope has a card of its present text and of the
present schema (MIN_CARDS). The decision is kept with the topic (bin/pg_migrations/027_topic_cards.sql).
"""
from __future__ import annotations

import hashlib
import json
import re

import cards_build
import cards_schema

MIN_CARDS = 0.9          # share of the documents in scope that need a usable card
PROMPT_VERSION = "1"
FORCED = "force"         # card_key of a topic whose caller wants a pass

SYSTEM = ("You compare a topic with a list of items. You answer with ONE JSON object and nothing else: no text "
          "before or after it, no code fences.")

MATCH = """Every document of a collection was read once, and a card notes which of the items below it has. Somebody now
asks for every document on a topic. Is one item the same thing, so that its documents are the documents asked for?

Topic: {name}
Definition: {definition}

Items, each with what the reader looked for:
{items}

Compare meanings, not words: an item may have quite another name and be the same thing. Take the item nearest to
the topic and say how the topic relates to it:
- "same": a reader who looks for the item and one who looks for the topic pick the same provisions. A definition
  that only adds synonyms, examples or detail to the item is the same.
- "narrower": the topic is a special case of the item: a further condition, or only a certain kind, party or object.
- "wider": the topic also asks for something the item leaves out.
- "none": no item is about it.
A wrong "same" hides documents. When you are not sure, do not answer "same".
Answer with one JSON object:
{{"item": "<the item, copied exactly>" | "none", "relation": "same" | "narrower" | "wider" | "none", "reason": "<at most 20 words>"}}"""


def enabled() -> bool:
    """KI_SCAN_CARDS: docs_scan answers from the index cards when they hold the topic."""
    import tuning  # noqa: PLC0415
    return tuning.value("scan_cards") != "off"


def label(item: str, value: str) -> str:
    return f"{item} = {value}" if value else item


def where(item: str, value: str) -> str:
    """The filter of docs_filter that gives the same list."""
    return json.dumps({"field": item, "value": value} if value else {"check": item}, ensure_ascii=False)


def items(projects: list[str]) -> dict[tuple[str, str], str]:
    """(name, enum value or '') -> what the card's reader looked for: the items every project's schema has alike."""
    common: dict | None = None
    for p in projects:
        s = cards_schema.load(p)
        if s is None or s.errors:
            return {}
        own = {(c.name, ""): c.ask for c in s.checks}
        own.update({(f.name, v): f.ask for f in s.fields if f.type == "enum" for v in f.values})
        common = own if common is None else {k: a for k, a in common.items() if own.get(k) == a}
    return common or {}


def key(have: dict) -> str:
    canon = json.dumps([PROMPT_VERSION, sorted([*k, a] for k, a in have.items())])
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", (text or "").replace("_", " ").lower())


def same_text(definition: str, have: dict) -> tuple[str, str] | None:
    """The checklist item with this definition."""
    return next((k for k, ask in have.items() if not k[1] and _words(definition) == _words(ask)), None)


def named(name: str, projects: list[str]) -> str:
    """What the checklist item of this name looks for: the definition of a topic that came without one, or ''."""
    if not enabled():
        return ""
    return next((ask for (item, value), ask in items(projects).items() if not value and _words(item) == _words(name)), "")


def ask_model(model, name: str, definition: str, have: dict) -> tuple[tuple[str, str] | None, dict]:
    """One call -> (the item that is the same as the topic, or None; the usage). Raises ModelError, or ValueError
    with the usage as its attribute."""
    import cards_scan
    by_label = {label(*k): k for k in have}
    text = MATCH.format(name=name.replace("_", " "), definition=definition,
                        items="\n".join(f"- {lb}: {have[k]}" for lb, k in by_label.items()))
    answer, usage = model.ask(text, SYSTEM)
    try:
        data = cards_scan.parse_json(answer)
    except ValueError as e:
        e.usage = usage
        raise
    same = str(data.get("relation") or "").strip().lower() == "same"
    return (by_label.get(str(data.get("item") or "").strip()) if same else None), usage


def _fps(projects) -> dict[str, str]:
    return {p: s.fp for p, s in ((p, cards_schema.load(p)) for p in projects) if s is not None}


def card_rows(db, docs: dict[int, dict], item: str, value: str) -> list[tuple]:
    """A row per document in the shape `cards_scan.result` reads from doc_topic_docs. A document whose card says
    nothing of its present text is no "no": no_card | changed | cut (a long document read in part)."""
    fps = _fps({d["project"] for d in docs.values()})
    ids = list(docs)
    cards = {r[0]: r[1:] for r in db.execute(
        "SELECT doc_id, status, hash, schema_fp, cut, error FROM doc_cards WHERE doc_id = ANY(%s)", (ids,)).fetchall()}
    found = {r[0]: r[1:] for r in db.execute(
        "SELECT DISTINCT ON (doc_id) doc_id, line, quote, verified FROM doc_card_values WHERE doc_id = ANY(%s) AND "
        "name = %s AND kind = %s AND (%s = '' OR lower(value) = lower(%s)) ORDER BY doc_id, seq",
        (ids, item, "field" if value else "check", value, value)).fetchall()}
    db.rollback()
    out = []
    for i, d in docs.items():
        status, h, fp, cut, error = cards.get(i) or ("", "", "", "", "")
        line, quote, verified = found.get(i) or (None, "", False)
        if status != "ok" or fp != fps.get(d["project"]):
            verdict, line, quote, verified = "no_card", None, "", False
        elif h != d["hash"]:
            verdict = "changed"
        else:
            verdict = "yes" if i in found else "cut" if cut else "no"
        out.append((i, verdict, line, quote, verified, "", error if status == "failed" else cut if verdict == "cut" else "",
                    [], False))
    return out


def filled(db, docs: dict[int, dict]) -> bool:
    """Do the cards know (nearly) every document in scope as it is now?"""
    fps = _fps({d["project"] for d in docs.values()})
    good = sum(1 for i, h, fp in db.execute("SELECT doc_id, hash, schema_fp FROM doc_cards WHERE status = 'ok' AND "
                                            "doc_id = ANY(%s)", (list(docs),)).fetchall()
               if h == docs[i]["hash"] and fp == fps.get(docs[i]["project"]))
    db.rollback()
    return bool(docs) and good >= MIN_CARDS * len(docs)


def kept(db, ids: dict[str, int]) -> tuple[str, str] | None:
    """The item these topics (project -> topic id) are answered from."""
    rows = db.execute("SELECT DISTINCT card_item, card_value FROM doc_topics WHERE id = ANY(%s)",
                      (list(ids.values()),)).fetchall()
    db.rollback()
    return tuple(rows[0]) if len(rows) == 1 and rows[0][0] else None


def keep(db, ids: dict[str, int], found: tuple[str, str] | None, stamp: str | None = None) -> None:
    """Store the item, or that there is none; `stamp`: what it was compared with (None: leave it)."""
    item, value = found or ("", "")
    db.execute("UPDATE doc_topics SET card_item = %s, card_value = %s, card_key = coalesce(%s, card_key) "
               "WHERE id = ANY(%s)", (item, value, stamp, list(ids.values())))
    db.commit()


def decide(db, ids: dict[str, int], name: str, docs: dict[int, dict], notes: list[str]) -> tuple[tuple[str, str] | None, dict]:
    """-> (the item of the cards that answers this topic, or None: a pass; the usage of the model call, {} without
    one). A topic a pass has judged stays with its pass."""
    if not enabled():
        return None, {}
    tids = list(ids.values())
    rows = db.execute("SELECT card_key, definition FROM doc_topics WHERE id = ANY(%s) ORDER BY id", (tids,)).fetchall()
    judged = db.execute("SELECT 1 FROM doc_topic_docs WHERE topic_id = ANY(%s) AND verdict NOT IN "
                        "('pending', 'over_cap') LIMIT 1", (tids,)).fetchone()
    db.rollback()
    if judged or any(k == FORCED for k, _d in rows):
        return None, {}
    have = items(sorted(ids))
    if not have or not filled(db, docs):
        return None, {}
    stamp, definition = key(have), rows[0][1]
    if all(k == stamp for k, _d in rows):
        return kept(db, ids), {}
    found, usage = same_text(definition, have), {}
    if found is None:
        model = cards_build.model_from_env()
        if model is None:
            return None, {}
        try:
            found, usage = ask_model(model, name, definition, have)
        except (cards_build.ModelError, ValueError) as e:
            notes.append(f"the comparison with the index cards failed ({e})")
            return None, {"in": 0, "out": 0, **getattr(e, "usage", {})}
        finally:
            db.rollback()
        db.execute("UPDATE doc_topics SET tokens_in = tokens_in + %s, tokens_out = tokens_out + %s, model = %s "
                   "WHERE id = %s", (int(usage.get("in") or 0), int(usage.get("out") or 0), model.name, tids[0]))
        usage = {"in": 0, "out": 0, **usage}
    keep(db, ids, found, stamp)
    return found, usage
