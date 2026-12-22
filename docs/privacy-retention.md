# Retention, erasure and the SIEM export

How long a KI server keeps records that name a person, how to export or delete one person's records (GDPR), and
how the `audit` add-on streams its events to a SIEM.

The KI runs on your servers. None of this is sent to us. You are the controller of these records; this page tells
you where they are, so you can write your own record of processing.

## What the server writes about people

| Record | Where (files / Postgres) | Holds | Kept |
|---|---|---|---|
| Tool calls | `<data>/logs/usage.sqlite` and `usage-local.sqlite`, table `calls` / table `usage_calls` | time, user, tool, projects, ok, seconds, the argument (the question asked) | `retention_days`; the argument `retention_args_days` |
| Audit events (`audit` add-on) | the same file, table `events` / `usage_events` | time, user, action (sign-in, refused sign-in, rebuild, revoke, a settings change), detail | `retention_days` |
| Code reading alerts | `<data>/logs/code-alerts.log` / `state_kv` key `code_alerts` (the last 50) | time, user, how many code files in one hour | `retention_days` |
| Totals from before SQLite | table `legacy` / `usage_legacy` (an old `usage.json`, imported once) | calls per user and tool, top arguments, no time per call | names and arguments go once the last day they count is past `retention_days`. The imported file itself (`*.json.imported`) is a copy: the retention run and every erase delete it |
| Used OAuth refresh tokens | `<data>/logs/oauth-tokens.json` / `oauth_tokens` kind `spent` | user, client, when | `KI_OAUTH_SPENT_DAYS` (90), at most `retention_days` |
| Live OAuth tokens and the client list | `oauth-tokens.json`, `oauth-clients.json` / `oauth_tokens`, `oauth_clients` | user, client, end time; per client the users who signed in and when | while they are valid: they are credentials, not logs |
| Accounts (users plugin) | `<data>/users.json` / `users` | name, projects, admin, token labels, created, last used, host logins (`host_logins`), the password as scrypt | until an admin removes the account |

Not written by the KI: the Feedback page sends its text to us and keeps no copy. The build logs
(`builds.log`, `refresh.log`, `sync.log`) name no person.

What the KI does not prune:

- **The server's own output.** ki-http prints sign-ins, admin actions and code reading alerts on stderr. Where that
  goes (journald, a Docker log driver, a file of your process manager) keeps it as long as its settings say. Set
  `MaxRetentionSec=` in `journald.conf`, or `max-size` and `max-file` of the Docker log driver.
- **A SIEM.** What the `audit` add-on sent there follows the SIEM's retention.
- **Backups** of the data folder or the database.

## Retention

One setting: `retention_days`. Set it on the Settings page of `/admin`, or with `KI_RETENTION_DAYS` (the variable
wins and locks the page). Default 90. `0` keeps everything forever. Any other value must be at least 1; a bad value
reads as 90.

Each server deletes the records past it when it starts and then once an hour (the usage store does it at its
first call after the hour). A change on the page counts from the next hour; `ki privacy prune` applies it at once.
Both backends do the same: SQLite deletes from its file, Postgres from the tables, for every store.

`retention_args_days` (`KI_RETENTION_ARGS_DAYS`, default `0` = off) blanks the argument of a tool call earlier. The
row stays, so the Usage page still counts calls per tool, user, project and day. Example: `KI_RETENTION_DAYS=365`
and `KI_RETENTION_ARGS_DAYS=30` keep a year of counts and a month of questions.

The Settings page shows one line under the settings table: what is kept and for how long.

## Export and erase one person

```
ki privacy export --user ann > ann.json     # GDPR Article 15: what the server holds about ann
ki privacy erase --user ann                 # Article 17: delete it
ki privacy erase --user ann --account       # also remove the account of the users plugin
ki privacy erase --user ann --force         # file backend only: erase although ki-http runs (see below)
ki privacy retention                        # the line of the Settings page
ki privacy prune                            # apply the retention now
```

In Docker: `docker compose exec ki ki privacy export --user ann`.

Both commands reach every usage store of the data folder (Postgres: every store in the database), the audit
events of the person, the admin actions on the person's account, the code reading alerts, the old totals, the OAuth tokens and the sign-in list of each client. User names
match without regard to case. The export leaves out secrets (token hashes, sealed tokens, password hashes): they are
no information about the person. The erase prints how many records of each kind it deleted.

Things to know:

- **Admin actions on an account** (`user add`, `user save`, `password set` and the like of the users plugin) are
  events of the admin, with the account name in the detail. The export lists them without the admin's name. The erase
  puts `[erased]` in place of the account name and keeps the event, so the trail of what the admin did stays; the
  command counts them as `names_in_admin_actions`.
- **Not covered** by export and erase: a name inside other text, such as the argument of somebody else's tool call or
  the detail of another event; the id of an account in the detail of a `scim` event (it is made from the name); an
  event of another plugin that names an account in its own way. Search for those by hand.
- **Erase signs the person out of MCP clients**: their OAuth tokens are deleted. Without `--account` the account
  stays, so the person can sign in again; the new calls are recorded as usual.
- **File backend**: a running ki-http keeps the OAuth tokens in memory. The person could go on signing in, and
  the server's next save would write the deleted tokens back. So `erase` refuses while a ki-http of this data
  folder runs, and deletes nothing: stop the server, run the erase, start it again. `--force` erases anyway;
  then restart the server at once. The command finds the server on Linux through `/proc` (a process running
  `ki-http` that holds this folder's `usage.sqlite` open); elsewhere it cannot see it, so stop the server first.
  With Postgres the rows decide, and the other processes see the change within 5 seconds: no restart.
- **`--account` that fails** (a disk or database error, or a users plugin that is installed but cannot be
  loaded) is an error: the command prints what it deleted, says that the account was not removed, and exits
  with 1. Run it again once the cause is fixed.
- **A file or store that cannot be cleaned** is an error too. A missing file means nothing to delete. These are
  named on stderr: an OAuth file or the code alert log that exists but cannot be read, parsed or written; a
  `*.json.imported` copy that cannot be removed; a database error in a SQLite usage store (that store is rolled
  back, the other stores are still erased); a Postgres error (the database part is rolled back as one). The
  rest of the erase still runs, `--account` too. The counts say only what was really deleted, and the command
  exits with 1. Fix the cause and run the erase again.
- **An export that cannot read something** writes no JSON: a half export would look complete. It names the file
  or store on stderr and exits with 1.
- **Retention and erase do not overwrite each other.** Each one changes the old totals of a SQLite store inside
  one write transaction, so the other waits. In Postgres the erase locks the rows of the old totals and of the
  OAuth clients; a sign-in during the erase waits and is kept.
- A record already sent to a SIEM or printed to the server log is not reached. Delete it there.

## SIEM export

The paid add-on `audit` can stream each audit event and each tool call as one JSON line. Switch the add-on on, then
name the sinks:

```
KI_AUDIT_SINKS=syslog,http        # any of: syslog, http, stdout
```

### Delivery

Each sink has its own queue (`KI_AUDIT_QUEUE`, 10000 records) and one sender thread. A tool call only puts a record
into the queue and goes on: a slow or dead receiver never blocks or fails it. A full queue drops the new record and
counts it. A failed send is retried with a growing pause (1 s, doubling, at most 30 s); the records behind it wait
in the queue. A receiver that refuses a batch (HTTP 4xx other than 408 and 429) gets it once: those records count
as rejected. Elastic `_bulk` answers per record: a record with 2xx counts as sent, with 429 or 5xx it is sent again
(only those records), with another status it counts as rejected. An Elastic answer that does not give a status
for every record (cut, not JSON, items missing) counts nothing as sent: the whole batch goes again, so the SIEM
may then hold a record twice. A redirect (3xx) is not followed, because the token would go along to the new
address: it is a failed send, retried, and the last error says so. Set `KI_AUDIT_HTTP_URL` to the final
address. A restart loses what was still queued.

The Audit tab shows per sink: the target, sent, dropped, rejected, errors, the queue and the last error. With the
`metrics` add-on, `/metrics` has:

| Metric | Labels | Meaning |
|---|---|---|
| `ki_audit_export_records_total` | `sink`, `result` = `sent`, `dropped`, `rejected` | records since the start |
| `ki_audit_export_errors_total` | `sink` | failed sends (each was retried) |
| `ki_audit_export_queue` | `sink` | records waiting now |

Alert on `rate(ki_audit_export_records_total{result="dropped"}[5m]) > 0`.

The counters live in the server process. With several ki-http processes, each has its own.

### Syslog (RFC 5424)

```
KI_AUDIT_SYSLOG=tls://siem.example.com:6514    # or udp://host:514, tcp://host:601
KI_AUDIT_SYSLOG_CA=/etc/ssl/siem-ca.pem        # TLS: the receiver's CA, else the system CAs
```

One message per record: `<PRI>1 TIMESTAMP HOST ki PROCID MSGID - JSON`. The facility is 13 (log audit,
`KI_AUDIT_SYSLOG_FACILITY`). The severity is notice for an event, warning for a refused sign-in or a refresh token
used twice, info for a tool call and warning for a failed one. MSGID is `event` or `call`. TCP and TLS frame each
message by octet counting (RFC 6587, as RFC 5425 asks); `KI_AUDIT_SYSLOG_FRAMING=lf` sends one message per line
instead. Example:

```
<110>1 2026-12-03T10:15:02.123Z ki-1 ki 4711 call - {"ts":"2026-12-03T10:15:02.123Z","kind":"call",...}
```

rsyslog: `module(load="imtcp")` and `input(type="imtcp" port="601")`; parse the message with `mmjsonparse`.

### HTTP (Splunk HEC, Elastic, Logstash, Vector)

```
KI_AUDIT_HTTP_URL=https://splunk.example.com:8088/services/collector/event
KI_AUDIT_HTTP_TOKEN=<token>
KI_AUDIT_HTTP_SCHEME=Splunk          # the word before the token in Authorization; default Bearer
KI_AUDIT_HTTP_FORMAT=splunk          # ndjson (default), splunk, elastic
```

Records go in POST batches of up to `KI_AUDIT_HTTP_BATCH` (100), sent when full or after `KI_AUDIT_HTTP_FLUSH`
seconds (2), with `Content-Type: application/x-ndjson`.

| Receiver | URL | `SCHEME` | `FORMAT` |
|---|---|---|---|
| Splunk HEC, event endpoint | `https://<splunk>:8088/services/collector/event` | `Splunk` | `splunk`: `{"time", "host", "source": "ki", "sourcetype": "_json", "event": <record>}` per line |
| Splunk HEC, raw endpoint | `https://<splunk>:8088/services/collector/raw?sourcetype=_json` | `Splunk` | `ndjson` |
| Elasticsearch | `https://<es>:9200/ki-audit/_bulk` (a data stream or an index) | `ApiKey` (or `Bearer`) | `elastic`: `{"create":{}}` and the record with `@timestamp` |
| Logstash `http` input, Vector `http_server`, Fluent Bit `http` | the listener | `Bearer` | `ndjson` |

### stdout (Docker log drivers)

`KI_AUDIT_SINKS=stdout` prints one JSON line per record on the server's stdout, where the Docker log driver
(`json-file`, `fluentd`, `gelf`, `splunk`, `awslogs`) picks it up. It works in ki-http and ki-api, not in ki-mcp
(its stdout is the MCP channel; the Audit tab names the problem).

### Field schema

Every record:

| Field | Type | Example | Meaning |
|---|---|---|---|
| `ts` | string, RFC 3339 UTC with milliseconds | `2026-12-03T10:15:02.123Z` | when it happened |
| `kind` | `event` or `call` | `call` | what follows |
| `host` | string | `ki-1` | the host name, or `KI_AUDIT_HOST` |
| `service` | string | `knowledge-index` | always this |
| `version` | string | `0.18.0` | the KI version |
| `store` | string | `usage` | the usage store: `usage` (ki-http), `usage-local` (ki-mcp, ki-api) |
| `user` | string | `ann` | who; `local` for a local session, `?` when unknown |

A `call` adds:

| Field | Type | Example | Meaning |
|---|---|---|---|
| `tool` | string | `search` | the MCP tool |
| `projects` | string | `api,web` | the `project` argument, comma-separated; `all` when none |
| `ok` | boolean | `true` | false when the tool answered with an error |
| `seconds` | number | `0.21` | how long it took |
| `arg` | string | `payout job` | the main argument (at most 120 characters); empty for a next page and with `KI_AUDIT_ARGS=off` |

An `event` adds:

| Field | Type | Example | Meaning |
|---|---|---|---|
| `action` | string | `sign-in refused` | `sign-in`, `admin sign-in`, `sign-in refused`, `admin sign-in refused`, `browser sign-in`, `refresh token used twice`, `admin sign-out`, `rebuild`, `revoke client`, `license`, `feedback`, a settings change, … |
| `detail` | string | `code: wrong code` | at most 300 characters |

New fields may be added; existing ones keep their name and type.
