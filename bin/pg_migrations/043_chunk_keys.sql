-- doc_chunks.text_key: a keyed hash of what the vector was made from (model, title, text; bin/pg_docs.py text_key),
-- so an edited document embeds only the chunks whose text is new. NULL in rows of an older index: the next build
-- fills it in for the documents that did not change.
ALTER TABLE doc_chunks ADD COLUMN IF NOT EXISTS text_key text;
CREATE INDEX IF NOT EXISTS doc_chunks_text_key ON doc_chunks (text_key) WHERE text_key IS NOT NULL;
