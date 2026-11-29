-- bin/oauth.py: a worker claims a pending upstream logout with a lease instead of deleting the row. The row
-- goes only after the logout worked. When the logout fails and the release cannot be written (the database
-- is down), the lease runs out (`claimed_until`, database time) and another worker takes the row.
ALTER TABLE oauth_logouts ADD COLUMN claimed_by text, ADD COLUMN claimed_until timestamptz;
