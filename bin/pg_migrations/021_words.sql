-- The words of each collection as they are written (folded to lower case, not stemmed): the
-- vocabulary the "not found" check asks whether a question word is a misspelling or another form of
-- a word the documents hold (bin/docs_grade.py `grade`, bin/pg_docs.py `PgIndex.near`). Per
-- collection, so a caller limited to some projects never learns the words of the others.
CREATE TABLE doc_words (collection text NOT NULL, word text NOT NULL, PRIMARY KEY (collection, word));
CREATE INDEX doc_words_trgm ON doc_words USING gin (word public.gin_trgm_ops);
