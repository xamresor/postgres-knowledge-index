-- bin/oauth.py with several server processes on one database: the rows decide, not the memory of a
-- process. A revoke deletes the tokens of one client, the reuse of a used refresh token ends every token
-- of one sign-in (`tid`), and a new pair prunes the oldest tokens of its client. These indexes keep
-- those statements off a scan of the whole table.
CREATE INDEX oauth_tokens_client ON oauth_tokens ((data->>'client_id'));
CREATE INDEX oauth_tokens_tid ON oauth_tokens ((data->>'tid'));
