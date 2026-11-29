-- Server state that the file backend keeps in JSON files and SQLite: tool usage, settings, add-ons,
-- registered OAuth clients, the users of the users plugin and the build history of the admin pages.
-- bin/pg_state.py, bin/pg_usage.py and bin/pg_users.py read and write these tables.

-- One counter per store: a save bumps it. A reader that cached a table compares one number instead
-- of reading the table again (the file backend compares an mtime). `SELECT ... FOR UPDATE` on the
-- row is the lock that a read, change and write takes against other processes (the flock of a file).
CREATE TABLE state_rev (name text PRIMARY KEY, rev bigint NOT NULL DEFAULT 0);
INSERT INTO state_rev (name) VALUES ('settings'), ('addons'), ('users');

-- Small named values: the git heads of the last build (logs/heads.txt).
CREATE TABLE state_kv (key text PRIMARY KEY, value text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now());

-- bin/usage.py. `store` is the name of the old database (usage-local, usage): ki-mcp and ki-http
-- keep their counters apart, as their two SQLite files did. `ts` is Unix seconds, as in SQLite.
CREATE TABLE usage_calls (
  store text NOT NULL, ts double precision NOT NULL, tool text NOT NULL, "user" text NOT NULL,
  project text NOT NULL, ok boolean NOT NULL, seconds double precision NOT NULL, arg text NOT NULL DEFAULT '');
CREATE INDEX usage_calls_ts ON usage_calls (store, ts);
CREATE INDEX usage_calls_tool_ts ON usage_calls (store, tool, ts);
CREATE TABLE usage_events (
  store text NOT NULL, ts double precision NOT NULL, "user" text NOT NULL, action text NOT NULL,
  detail text NOT NULL DEFAULT '');
CREATE INDEX usage_events_ts ON usage_events (store, ts);
CREATE TABLE usage_labels (
  store text NOT NULL, tool text NOT NULL, arg text NOT NULL, project text NOT NULL,
  expected text NOT NULL DEFAULT '', no_answer boolean NOT NULL DEFAULT false,
  skip boolean NOT NULL DEFAULT false, by text NOT NULL DEFAULT '', ts double precision NOT NULL,
  PRIMARY KEY (store, tool, arg, project));
CREATE TABLE usage_legacy (store text NOT NULL, snapshot jsonb NOT NULL);

-- bin/settings.py and bin/addons.py.
CREATE TABLE settings (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE addons (name text PRIMARY KEY);

-- bin/oauth.py: the registered clients. `data` is the client record as oauth-clients.json has it.
CREATE TABLE oauth_clients (client_id text PRIMARY KEY, data jsonb NOT NULL);

-- contrib/users/plugin.py: one row per user. `rec` is the record as users.json has it: the password
-- as scrypt with its salt, every token and reset link as its SHA-256 only.
CREATE TABLE users (name text PRIMARY KEY, rec jsonb NOT NULL);

-- The build history of the admin pages: one row per line of logs/builds.log ('builds'),
-- logs/build-steps.log ('steps') and logs/refresh.log ('refresh').
CREATE TABLE build_log (
  id bigserial PRIMARY KEY, kind text NOT NULL, at timestamptz NOT NULL DEFAULT now(), line text NOT NULL);
CREATE INDEX build_log_kind ON build_log (kind, id);

-- logs/index-history.json: the headline numbers of each graph build, the last 60 kept.
CREATE TABLE index_history (id bigserial PRIMARY KEY, built text NOT NULL UNIQUE, facts jsonb NOT NULL);
