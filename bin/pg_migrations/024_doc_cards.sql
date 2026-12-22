-- The index cards of the add-on `docs-cards` (addons/docs-cards): a model read each document once and
-- filled the fields and the checklist its project's schema file names (<config>/cards/<project>.toml).
-- The tables exist in every schema; they hold rows only while the add-on is on. A quote is document
-- text, so `pg_docs.py sync` empties both tables when the add-on is off (the core keeps no text).
-- doc_cards        one row per document that has a card or a failed try
--                  hash, schema_fp   the content and the schema the stored values were made from
--                  status            ok (values stored) | failed (no values yet)
--                  try_key, attempts the last try (content hash:schema fingerprint) and how often it failed
--                  cut               '' or which lines the model did not read (a long document)
-- doc_card_values  one row per field value (a list field: one per item) and per checklist item found;
--                  `line` and `quote` are the evidence, `verified` says a script found the quote in the text
--                  at or near that line
CREATE TABLE doc_cards (
  doc_id bigint PRIMARY KEY REFERENCES doc_documents ON DELETE CASCADE,
  project text NOT NULL,
  hash text NOT NULL DEFAULT '',
  schema_fp text NOT NULL DEFAULT '',
  status text NOT NULL,
  error text NOT NULL DEFAULT '',
  try_key text NOT NULL DEFAULT '',
  attempts integer NOT NULL DEFAULT 0,
  cut text NOT NULL DEFAULT '',
  model text NOT NULL DEFAULT '',
  tokens_in bigint NOT NULL DEFAULT 0,
  tokens_out bigint NOT NULL DEFAULT 0,
  made_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX doc_cards_project ON doc_cards (project);
CREATE TABLE doc_card_values (
  doc_id bigint NOT NULL REFERENCES doc_cards ON DELETE CASCADE,
  kind text NOT NULL,                 -- field | check
  name text NOT NULL,
  seq integer NOT NULL,               -- the item of a list field, else 0
  value text NOT NULL,                -- as the model wrote it (a check: 'yes')
  num double precision,               -- a number field, when the value reads as a number
  day date,                           -- a date field, when the value reads as a date
  section text NOT NULL DEFAULT '',
  line integer,
  quote text NOT NULL DEFAULT '',
  verified boolean NOT NULL DEFAULT false,
  PRIMARY KEY (doc_id, kind, name, seq));
CREATE INDEX doc_card_values_name ON doc_card_values (kind, name);
