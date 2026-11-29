-- docs: what qmd kept in its SQLite index (bin/pg_docs.py has the why).
-- doc_collections  one per project (`ki-<project>`) and one per project for its contract docs
--                  (`ki_contracts-<project>`, out of the default search)
-- doc_content      the text, once per content hash (sha256 of the file)
-- doc_documents    a file of a collection; `path` is qmd's handelized name; inactive = deleted file
-- doc_postings     the keyword index: one row per document, word and field (0 path, 1 title, 2 body),
--                  with the word positions for phrase queries. Only active documents have rows, as
--                  only active documents are in qmd's FTS table.
-- doc_lengths      tokens per active document over the three fields (BM25's document length)
-- doc_chunks       one embedding per chunk of a content hash
CREATE TABLE doc_collections (
  name text PRIMARY KEY, path text NOT NULL DEFAULT '', include_by_default boolean NOT NULL DEFAULT true);
CREATE TABLE doc_content (hash text PRIMARY KEY, doc text NOT NULL);
CREATE TABLE doc_documents (
  id bigserial PRIMARY KEY,
  collection text NOT NULL REFERENCES doc_collections ON DELETE CASCADE,
  path text NOT NULL, title text NOT NULL,
  hash text NOT NULL REFERENCES doc_content,
  active boolean NOT NULL DEFAULT true,
  modified_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (collection, path));
CREATE INDEX doc_documents_hash ON doc_documents (hash);
CREATE TABLE doc_postings (
  doc_id bigint NOT NULL REFERENCES doc_documents ON DELETE CASCADE,
  term text COLLATE "C" NOT NULL,
  field smallint NOT NULL,
  tf integer NOT NULL,
  pos integer[] NOT NULL,
  PRIMARY KEY (term, doc_id, field));
CREATE INDEX doc_postings_doc ON doc_postings (doc_id);
CREATE TABLE doc_lengths (
  doc_id bigint PRIMARY KEY REFERENCES doc_documents ON DELETE CASCADE, ntok integer NOT NULL);
CREATE TABLE doc_chunks (
  hash text NOT NULL REFERENCES doc_content ON DELETE CASCADE,
  seq integer NOT NULL, pos integer NOT NULL, model text NOT NULL,
  embedding vector(768) NOT NULL,
  PRIMARY KEY (hash, seq));
-- Exact scan by default: ~500-1,500 chunks take a few ms. For a large corpus:
--   CREATE INDEX doc_chunks_hnsw ON doc_chunks USING hnsw (embedding vector_cosine_ops);
