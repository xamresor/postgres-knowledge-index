-- bin/oauth.py: the refresh and access tokens of the browser sign-in, so that a restart of the server
-- asks nobody to sign in again (the file backend: logs/oauth-tokens.json). `kind` is 'refresh', 'access'
-- or 'spent' (a used refresh token, remembered to find a stolen one). `key` is the SHA-256 of the client's
-- token. `data` is the entry as the file has it: the token of the login webhook in it is sealed with the
-- client's token, so a reader of the table or of a dump opens nothing.
CREATE TABLE oauth_tokens (
    kind text NOT NULL CHECK (kind IN ('refresh', 'access', 'spent')),
    key  text NOT NULL,
    data jsonb NOT NULL,
    PRIMARY KEY (kind, key)
);
