-- builds and the graph. `attrs` holds the node or edge exactly as graph.json has it, so a view
-- read back from the database is the same dict the file gave. The other columns are copies that
-- the queries filter and join on. `seq` is the position in graph.json: answers list edges in that
-- order, and SQL has no order without it.
CREATE TABLE meta (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE builds (
  id bigserial PRIMARY KEY, kind text NOT NULL DEFAULT 'graph',
  started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
  head jsonb NOT NULL DEFAULT '{}', links_key text NOT NULL DEFAULT 'links');
CREATE TABLE nodes (
  build_id bigint NOT NULL REFERENCES builds ON DELETE CASCADE, seq integer NOT NULL,
  id text NOT NULL, project text NOT NULL, label text NOT NULL, type text NOT NULL,
  attrs jsonb NOT NULL, PRIMARY KEY (build_id, id));
CREATE INDEX nodes_project ON nodes (build_id, project);
CREATE INDEX nodes_label ON nodes (build_id, lower(label));
CREATE TABLE edges (
  build_id bigint NOT NULL REFERENCES builds ON DELETE CASCADE, seq integer NOT NULL,
  source text NOT NULL, target text NOT NULL, relation text NOT NULL,
  attrs jsonb NOT NULL, PRIMARY KEY (build_id, seq));
CREATE INDEX edges_source ON edges (build_id, source);
CREATE INDEX edges_target ON edges (build_id, target);

-- The nodes a caller limited to `allowed` may see: bin/access.py `filter_graph`, rule for rule.
--   real      a node of an allowed project
--   pseudo    a table or a domain anchor linked to a real node
--   contract  a node of another project that an http_request edge links to a real node (keep only)
CREATE FUNCTION view_nodes(b bigint, allowed text[], keep boolean)
RETURNS TABLE (id text, kind text) LANGUAGE sql STABLE AS $$
  WITH real AS (SELECT n.id FROM nodes n WHERE n.build_id = b AND n.project = ANY (allowed)),
  adj AS (
    SELECT e.relation, e.target AS other FROM edges e JOIN real r ON r.id = e.source WHERE e.build_id = b
    UNION ALL
    SELECT e.relation, e.source FROM edges e JOIN real r ON r.id = e.target WHERE e.build_id = b),
  ext AS (
    SELECT a.other AS id, n.project, bool_or(a.relation = 'http_request') AS http
    FROM adj a JOIN nodes n ON n.build_id = b AND n.id = a.other
    WHERE n.project <> ALL (allowed) GROUP BY a.other, n.project)
  SELECT r.id, 'real' FROM real r
  UNION ALL SELECT x.id, 'pseudo' FROM ext x WHERE x.project IN ('domain', 'db')
  UNION ALL SELECT x.id, 'contract' FROM ext x WHERE keep AND x.http AND x.project NOT IN ('domain', 'db')
$$;
