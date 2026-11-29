-- The staged code that code_grep searches (<data>/repos/<project>), one row per file ripgrep would read.
-- `size` and `mtime` decide at publish time whether the file changed. The trigram index lets a
-- regular expression skip the files that cannot match.
CREATE TABLE code_files (
  project text NOT NULL, path text NOT NULL, size bigint NOT NULL, mtime double precision NOT NULL,
  content text NOT NULL, PRIMARY KEY (project, path));
CREATE INDEX code_files_trgm ON code_files USING gin (content gin_trgm_ops);
