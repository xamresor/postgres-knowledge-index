-- bin/oauth.py: an upstream logout that is still to do. When the last refresh or access row of a sign-in
-- (`tid`, the SHA-256 of the token of the login webhook) is deleted, the same transaction writes this row.
-- Any server process then ends that token upstream (on_drop / on_drop_tid) and deletes the row only after
-- the callback returned without an error. A failed callback or a process that stopped loses nothing.
CREATE TABLE oauth_logouts (
    tid   text PRIMARY KEY,
    since timestamptz NOT NULL DEFAULT now(),
    tries integer NOT NULL DEFAULT 0
);
