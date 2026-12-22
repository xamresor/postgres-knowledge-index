-- The ad hoc topics of the add-on `docs-cards` (addons/docs-cards/cards_scan.py, tool `docs_scan`): a topic
-- that no card schema names ("every contract with a most favoured nation clause"), checked document by
-- document by the owner's model. Rows exist only while the add-on is on: a verdict holds a quote of the
-- document, so `pg_docs.py sync` empties these tables with the cards when the add-on is off.
-- doc_topics       one per project and topic name: the caller's definition and regex hints, the model's
--                  search expansion (paraphrases, patterns), and what the last pass did
--                  fp           hash of the definition: a new definition judges every document again
--                  scope_fp     hash of the documents (path and content hash) the candidates were found in;
--                               a corpus that changed finds its candidates again
-- doc_topic_docs   one per candidate document of a topic
--                  legs         which searches found it: vec0 (the definition), vec1.. (the paraphrases),
--                               hint0.. (the caller's patterns), pat0.. (the model's patterns), all
--                  verdict      pending | yes | no | unsure | failed | no_text
--                  hash         the content hash the verdict was made from: another hash = judged again
--                  line, quote, verified   the evidence; `verified` = a script found the quote in the text
-- doc_scan_jobs    one per pass: the server thread that runs it beats `beat_at`; a running pass whose beat
--                  stopped (a restart) reads as `lost`, never as running
CREATE TABLE doc_topics (
  id bigserial PRIMARY KEY,
  project text NOT NULL,
  name text NOT NULL,
  definition text NOT NULL,
  hints text[] NOT NULL DEFAULT '{}',
  fp text NOT NULL,
  expansion jsonb,
  scope_fp text NOT NULL DEFAULT '',
  model text NOT NULL DEFAULT '',
  tokens_in bigint NOT NULL DEFAULT 0,
  tokens_out bigint NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now(),
  judged_at timestamptz,
  UNIQUE (project, name));
CREATE TABLE doc_topic_docs (
  topic_id bigint NOT NULL REFERENCES doc_topics ON DELETE CASCADE,
  doc_id bigint NOT NULL REFERENCES doc_documents ON DELETE CASCADE,
  legs text[] NOT NULL DEFAULT '{}',
  rank double precision NOT NULL DEFAULT 0,
  lines integer[] NOT NULL DEFAULT '{}',
  verdict text NOT NULL DEFAULT 'pending',
  hash text NOT NULL DEFAULT '',
  line integer,
  quote text NOT NULL DEFAULT '',
  verified boolean NOT NULL DEFAULT false,
  reason text NOT NULL DEFAULT '',
  error text NOT NULL DEFAULT '',
  attempts integer NOT NULL DEFAULT 0,
  model text NOT NULL DEFAULT '',
  tokens_in bigint NOT NULL DEFAULT 0,
  tokens_out bigint NOT NULL DEFAULT 0,
  judged_at timestamptz,
  PRIMARY KEY (topic_id, doc_id));
CREATE INDEX doc_topic_docs_verdict ON doc_topic_docs (topic_id, verdict);
CREATE TABLE doc_scan_jobs (
  id bigserial PRIMARY KEY,
  name text NOT NULL,
  scope text NOT NULL,                -- the projects, the glob and the mode of the call
  status text NOT NULL,               -- running | done | stopped | failed | lost | cancelled
  phase text NOT NULL DEFAULT '',
  dry boolean NOT NULL DEFAULT false,
  owner text NOT NULL DEFAULT '',     -- host:pid of the server that runs it
  counts jsonb NOT NULL DEFAULT '{}',
  stop_reason text NOT NULL DEFAULT '',
  error text NOT NULL DEFAULT '',
  cancel boolean NOT NULL DEFAULT false,
  started_at timestamptz NOT NULL DEFAULT now(),
  beat_at timestamptz NOT NULL DEFAULT now(),
  finished_at timestamptz);
CREATE UNIQUE INDEX doc_scan_jobs_one_running ON doc_scan_jobs (name, scope) WHERE status = 'running';
