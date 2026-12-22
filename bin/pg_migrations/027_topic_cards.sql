-- A topic of `docs_scan` that the index cards already hold (add-on `docs-cards`, addons/docs-cards/cards_cover.py):
-- its list comes from doc_card_values, and no pass runs.
-- card_item, card_value  the checklist item ('' as value), or the enum field and its value; '' = a topic of its own.
--                        Set only while the topic has no pass: a pass that starts empties them
-- card_key               what the comparison was made against: a hash of the items of the schema; '' = not compared,
--                        'force' = the caller asked for a pass
ALTER TABLE doc_topics ADD COLUMN card_item text NOT NULL DEFAULT '';
ALTER TABLE doc_topics ADD COLUMN card_value text NOT NULL DEFAULT '';
ALTER TABLE doc_topics ADD COLUMN card_key text NOT NULL DEFAULT '';
