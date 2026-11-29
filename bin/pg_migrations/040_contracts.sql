-- The contract layer and the route tables. The file backend keeps them as graphify-out/contracts.json,
-- connections.json, problems.json and <data>/routes.<project>.json. `row` holds one list item exactly
-- as the file has it, so a list read back is the same list; `seq` is its position. `project` is a copy
-- to filter on later.
-- A kind is "built" when meta has the key `index:<kind>` (its value: the publish number). A kind with
-- no key is "not built yet", as a missing file is.
CREATE TABLE index_rows (
  kind text NOT NULL, seq integer NOT NULL, project text NOT NULL DEFAULT '', row jsonb NOT NULL,
  PRIMARY KEY (kind, seq));
CREATE INDEX index_rows_project ON index_rows (kind, project);
CREATE TABLE route_rows (
  project text NOT NULL, seq integer NOT NULL, row jsonb NOT NULL, PRIMARY KEY (project, seq));
