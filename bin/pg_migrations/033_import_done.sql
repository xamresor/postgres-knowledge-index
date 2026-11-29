-- bin/pg_state.py import: one row when the import of a data folder finished. A second import refuses to
-- run without --again: it would bring back what was deleted in the database since (a user with the old
-- password, a revoked client, a used refresh token).
CREATE TABLE state_import (
    id     boolean PRIMARY KEY DEFAULT true CHECK (id),
    at     timestamptz NOT NULL DEFAULT now(),
    source text NOT NULL DEFAULT '',
    runs   integer NOT NULL DEFAULT 1
);

-- A database that holds state already (an import before this table, or a server that ran on it) counts
-- as imported.
INSERT INTO state_import (source)
SELECT 'before migration 033'
WHERE EXISTS (SELECT 1 FROM state_kv WHERE key LIKE 'imported:%')
   OR EXISTS (SELECT 1 FROM users)
   OR EXISTS (SELECT 1 FROM oauth_clients)
   OR EXISTS (SELECT 1 FROM oauth_tokens)
   OR EXISTS (SELECT 1 FROM settings);
