# The shared server

One index on one server for a whole team: sign-in through the browser, per-project access, the warm helpers that make answers fast, the admin pages and the Prometheus metrics. It runs in the Docker stack ([Docker](docker.md)). Sign-in per person, and the metrics, are off until you switch them on.

The stack's default is simpler: `ki-api` answers MCP on port 8899 with one shared token (`KI_API_TOKEN`). Use `ki-http`, described here, when each person needs a name and their own projects.

## Shared server (off by default)

One index on one server, reached by every developer's agent over MCP "streamable HTTP", where each
caller sees only the projects they may see. It is the same core: `bin/ki-http` dispatches through
`ki_core.call_tool(name, args, allowed)`, and the access filter (`bin/access.py`) works on the inputs —
graph tools run on a filtered copy of the graph, doc hits are checked by their resolved path. Who sees
the contracts between services is a setting, `contracts`: by default a caller sees only the contracts that
touch a project it may see (see
[who sees the contracts](#who-sees-the-contracts)).

It runs from the same image as the rest of the stack, with the same `KI_DATABASE_URL` ([Docker](docker.md)).

**It does not start unless you switch it on.** A stack never opens this port by accident. Set these in the environment of the container that runs it:

```bash
KI_SERVER=on KI_PERMISSION_URL=https://api.example.com/ki/permissions \
  KI_LOGIN_URL=https://api.example.com/ki/login ki-http   # port 8790; TLS proxy in front
```

Identity is yours, not this tool's. The server talks to your system through **access protocol v1**, two
webhooks ([access-protocol.md](access-protocol.md)): the *login* webhook turns a user name, password
and code into a token; the *permission* webhook gets that token and the KI's project names and answers
with the allowed ones, or `"*"`. Your system needs to know nothing about the KI. 401 stays 401, any
other 4xx refusal is 403, an unreachable webhook, a 5xx answer or a body of another shape is 503 (never cached). Verdicts are cached
`KI_AUTH_CACHE_SECONDS` (60) per SHA-256 of the token; the token is never logged.

| Variable | Default | Meaning |
|---|---|---|
| `KI_SERVER` | `off` | must be `on` |
| `KI_PERMISSION_URL` | — | permission webhook (required) |
| `KI_LOGIN_URL` | — | login webhook: browser sign-in, admin pages, `ki-login` |
| `KI_PUBLIC_LOGIN_URL` | — | the address of the login webhook that a person can reach; the "How to" admin page shows it in the `ki-login` command |
| `KI_PUBLIC_URL` | — | the public address of this server (`https://ki.example.com/ki`): the host of a webhook URL that is this server, the address in a mail of the users add-on, and the base of the single sign-on redirect (`<KI_PUBLIC_URL>/sso/callback`). ki-http reads it, and `KI_PUBLIC_LOGIN_URL`, from the environment, else from `<data>/smtp.env` |
| `KI_HOOK_HEADERS` | — | extra headers for both webhooks, a JSON object |
| `KI_HTTP_HOST` / `KI_HTTP_PORT` | `127.0.0.1` / `8790` | bind address; put a TLS proxy in front |
| `KI_DOCS_MODE` | `light` | no reranker (~650 MB RAM); `full` adds an LLM reranker (1-2 min per search on a CPU); `bm25` = keywords only (~70 MB) |
| `KI_MAX_GRAPH_JOBS` / `KI_MAX_DOCS_JOBS` | `3` / `1` | graphify / qmd processes at once, in any server |
| `KI_MAX_RUN_JOBS` | `2` | `run_code` processes at once |
| `KI_JOB_WAIT` | `120` | seconds a call waits for a free job slot; then it answers "busy" |
| `KI_CURSOR_BYTES` / `KI_CURSOR_PER_OWNER` | `64000000` / `50` | memory of the paging cursors in all / cursors per caller |
| `KI_RUN_MAX_OUTPUT` | `60000` | characters of `run_code` output |
| `KI_AUTH_CACHE_SECONDS` / `KI_AUTH_TIMEOUT` | `60` / `10` | auth cache (refusals too) and the timeout of the permission webhook |
| `KI_AUTH_MAX_CHECKS` / `KI_AUTH_CHECK_WAIT` | `16` / `2` | permission webhook calls at once; one more waits this many seconds, then `503`. A malformed token gets `401` without a call |
| `KI_LOGIN_TIMEOUT` | `30` | the timeout of the login webhook (sign-in pages, `ki-login`) |
| `KI_HTTP_IDLE_TIMEOUT` | `60` | a connection that sends nothing for this long closes |
| `KI_CALL_LIMIT` | `600` | requests one caller may make in a minute at `/mcp` and the tool routes: a signed-in user of `ki-http` by name, the token API (`ki-api --token`) by client address. Over it: 429 with `Retry-After`. No cap over all callers; each replica counts its own. `0` = no limit; the local servers without a token are not limited |
| `KI_LOGIN_LIMIT` / `KI_LOGIN_LIMIT_ALL` / `KI_LOGIN_WINDOW` | `20` / `2000` / `300` | password attempts per client address in the window (seconds) at `/admin/login`, `/authorize` and `/local/login`; then `429`. While all addresses together pass `KI_LOGIN_LIMIT_ALL`, each address gets 5 attempts: a flood slows down, a person at a fresh address still signs in. A request of this machine counts under its address; only ki-http's own calls of its webhooks (in-process, or a secret header of the process) do not. In every limit per address, all addresses of one IPv6 `/64` count as one, and `::ffff:192.0.2.1` counts as `192.0.2.1`. `0` = no limit |
| `KI_CONTRACT_EDGES` | `1` | `0` hides other repos' endpoints of `http_request` edges |
| `KI_CONTRACTS` | `own` | who sees the contracts: `all` or `own`; set, it locks the value of the Settings page ([below](#who-sees-the-contracts)) |
| `KI_USAGE_FILE` | `<data>/logs/usage.json` | tool usage: one SQLite row per call in `usage.sqlite` next to this name (an old `usage.json` is imported once); every call is written at once, rows older than `KI_RETENTION_DAYS` (90) go once an hour ([retention](privacy-retention.md)). `ki-http usage` prints the report with user names; the MCP tool `usage` without |
| `KI_WARM` | `1` | `0` = no long-lived graphify / qmd: one process per call, as before |
| `KI_WARM_KEEPALIVE` | `240` | seconds between the queries that keep the qmd model loaded (qmd unloads it after 5 idle minutes); `0` = off |
| `KI_GRAPH_CACHE_FILES` / `KI_GRAPH_VIEWS` | `2` / `8` | graph files the graphify worker keeps parsed / views it keeps cut in memory (two per caller project set) |
| `KI_OAUTH` | `on` | `off` = no browser sign-in of MCP clients, bearer tokens only. The admin pages and their sign-in stay |
| `KI_LOGIN_ENV` | `<data>/ki-login.env`, then `<data>/deploy/ki-login.env` | a KEY=VALUE file with `KI_LOGIN_URL` and `KI_HOOK_HEADERS` |
| `KI_OAUTH_TOKEN_TTL` | `28800` | lifetime of an access token of the browser sign-in (`kbo_…`), the `expires_in` the client is told. It stands for the login webhook's token; a refresh gives a new one while that token lives. Access and refresh tokens are kept in `<data>/logs/oauth-tokens.json` (mode 0600), so a restart or a deploy asks nobody to sign in again. The file is no credential: an entry is found by the SHA-256 of the client's token, and the token of the login webhook in it is sealed with that client token. A change is on disk before the client gets its answer; a failed write answers `503` and changes nothing |
| `KI_OAUTH_MAX_CLIENTS` / `KI_OAUTH_MAX_URIS` / `KI_OAUTH_MAX_URI_LENGTH` | `1000` / `10` / `512` | registered clients, redirect URIs per client, characters per URI. `/token` answers a client it does not know (revoked by an admin, or pushed out of a full list) with `401 invalid_client`: the MCP client then registers again |
| `KI_OAUTH_MAX_TXNS` / `KI_OAUTH_TXNS_PER_CLIENT` / `KI_OAUTH_TXNS_PER_ADDRESS` | `1000` / `20` / `10` | browser sign-ins in progress, in all, per client and per client address. An address over its limit loses its own oldest; a full list loses one of the busiest address or one older than a minute, never a fresh sign-in of another person: then the new one gets `503` |
| `KI_TRUSTED_PROXIES` | — | proxy addresses or networks besides loopback whose last `X-Forwarded-For` entry is the client (e.g. `172.17.0.0/16` for nginx outside a Docker container) |
| `KI_OAUTH_AUTHORIZE_LIMIT` | `60` | `GET /authorize` per address in 5 minutes |
| `KI_OAUTH_CLIENT_DAYS` / `KI_OAUTH_REFRESH_DAYS` | `1` / `0` | a client nobody signed in with goes after this, and first when the client list is full; a refresh token ends after this many days (`0` = no end: it ends when an admin revokes the client or the token of the login webhook behind it ends) |
| `KI_OAUTH_REUSE` / `KI_OAUTH_SPENT_DAYS` | `revoke` / `90` | a refresh token works once, and the server remembers a used one for this many days. A used token that comes again means a copy in other hands: `revoke` ends every token of that sign-in and writes "refresh token used twice" to the audit log, `log` only writes the line. For 60 seconds after its use the token gives the same client a second pair: two sessions that refresh at the same moment both go on |
| `KI_OAUTH_SEAL_KEY` | — | optional second key of the seal of the token file, kept in the environment of the service and not in the data folder. Without it, a person who holds an old token of a client and an old copy of the file from that time can open that entry. Set it once: a change ends every browser sign-in |
| `KI_SIGNIN_IDLE_DAYS` | `0` | users plugin: a sign-in token of an agent ends after this many days without a request (`0` = no end) |
| `KI_ADMIN_SESSION_IDLE` | `900` | a session of the pages ends after this many seconds without a request, and after 8 hours in any case |
| `KI_OAUTH_TOKENS_PER_CLIENT` | `50` | live access and refresh tokens of one client; the oldest go first. The access token a refresh replaces ends 60 s later |
| `KI_OAUTH_REGISTER_LIMIT` / `KI_OAUTH_REGISTER_LIMIT_ALL` | `20` / `2000` | client registrations per address per hour; then `429`. Over the second, each address gets 5. A registration that cannot be saved gets `503` |

**Speed.** The servers keep two helpers running (`bin/warm.py`): graphify in its own interpreter
with the graph already parsed (`bin/graph_worker.py`), and `qmd mcp` with the embedding model loaded.
On a 23k-node graph a graph lookup drops from 1-6 s to a few milliseconds, a code search from ~6 s to
0.1 s and a docs search from 4-7 s to 0.2 s. The first call for a caller's project set cuts that view from the
parsed graph in memory (~0.3-1.6 s on that graph; then milliseconds). A helper that fails or is missing falls back to the old one-process-per-call path.

**MCP over HTTP.** `POST /mcp` takes one JSON-RPC message or a batch of at most 50; a longer batch gets
`400` before anything runs. The answers of a batch stop at 16 MB: the messages after that get an error
answer and do not run. A notification (no `id`) runs nothing. ki-http and ki-api share these rules
(`bin/mcp_rpc.py`).

**The stack's `ki-api`** (port 8899, published on `127.0.0.1` of the host) answers MCP over HTTP at `/mcp` with the
bearer token `KI_API_TOKEN`, and shows the dashboard at `/`. Binding off loopback without a token is refused.
The admin pages at `/admin` on `ki-api` open without sign-in only on loopback with no token set.

**The KI's own users (the plugin `contrib/users`).** Without a system of your own to answer the two webhooks, let the
server keep the users: `ki addon install contrib/users`, then `python3 contrib/users/plugin.py add <name> --admin` prints the
key of the first admin. That admin adds the other people on the Users tab: a name, the projects (a checkbox per project of the server, or "all" for
all) and the admin right, and gives each person the first key. With it the person signs in to the pages
and opens "My tokens" with the own tokens. The Users tab of an admin also shows who is online (a request
in the last 15 minutes). The person makes one token for each computer or agent and removes a token there. A person who is no
admin reaches only "My tokens" and "How to". An agent sends a token as `Authorization: Bearer <token>`,
or the person signs in with the user name and a token in the password field of the browser sign-in or of
`ki-login`. A key or token shows once; `<data>/users.json` (owner only) keeps its SHA-256. It lives until
its owner or an admin removes it, or an admin disables or removes the user. With the add-on on,
`KI_PERMISSION_URL` and `KI_LOGIN_URL` default to the server itself (`/local/permissions`,
`/local/login`); set them only to use another system. ki-http calls the plugin in-process for both, with
no HTTP request, when the URL is this server: loopback on its own port, or the host of `KI_PUBLIC_URL` /
`KI_PUBLIC_LOGIN_URL` with any path prefix (`https://ki.example.com/ki/local/login`). Each sign-in then counts
under the address of the person, not of the server. ki-http takes `KI_PUBLIC_URL` and `KI_PUBLIC_LOGIN_URL`
from the environment, else from `<data>/smtp.env`. With an access plugin on, ki-http does not start when
`KI_PERMISSION_URL` ends in `/local/permissions` but is not this server: every token would get `403`. A
`KI_LOGIN_URL` of that kind gets a warning in the log. `/local/permissions` answers only this server; from the network it is
`403` (an open, uncached token check would be a proxy to the plugin). `/local/login` stays public for
`ki-login`.

Every password sign-in makes a sign-in token. An agent (browser sign-in of an MCP client, `ki-login`) keeps
its 10 most recently used, and the admin pages their own 10: page sign-ins never push out the token of an
agent. A page sign-in token ends with its session (sign-out, 15 minutes without a request, 8 hours, or an admin
change). A sign-in token of an agent has no end of its own: the person removes it on "My tokens", an admin
disables the person or revokes the client, or a new password ends it. `KI_SIGNIN_IDLE_DAYS` gives it an end
after days without a request. At most 4 password hashes run at once (about 16 MiB each); one
more waits 5 seconds, then the sign-in gets `503`. A users file that cannot be written (a full disk, a
read-only folder) does not stop the tokens: the "last used" time stays in memory, the server logs it once,
and a password sign-in gets a clear `503`.

**Company sign-in.** With the users add-on, people can sign in with the company account (Okta, Microsoft
Entra ID, Google Workspace, Keycloak) through OpenID Connect, and Okta or Entra can create, disable and
remove people over SCIM 2.0. No login webhook service is needed. Setup per provider: [single sign-on](sso.md).

With mail set up (`<data>/smtp.env`, owner only: `KI_SMTP_HOST`, `KI_SMTP_PORT`, `KI_SMTP_USER`,
`KI_SMTP_PASSWORD`, `KI_SMTP_FROM`, `KI_SMTP_TLS`, and `KI_PUBLIC_URL`, the address of the server that goes
into a mail), a user name is the e-mail of the person and nobody hands a key over: a new person gets a mail
with a link and chooses a password. "Forgot the password?" on the sign-in page and "Reset password" on the
Users tab send the same mail. The password signs the person in to the pages and at the browser sign-in of
an agent; tokens stay the way for a header. A "forgot" mail does not end a pending invite: both links work
until one sets the password. The link carries its one-time value after `#` (`/admin/reset#t=…`): a browser
never sends that part, so no access log of nginx or of a proxy keeps it. A small script of the page (the
only script of the admin pages, allowed by its hash in the CSP) puts it into the form. A link of an older
version (`?t=`) still works. "New key" and a save that takes nothing away keep the person signed in; a
revoke, a removal, a disable, a lost admin right or a lost project end the sessions of the person.

One user gets at most one password mail in 5 minutes and `KI_RESET_PER_DAY` (default 3) in 24 hours; the
count lives in the users file, so a restart does not reset it, and an invite does not count. Over the cap,
"Forgot the password?" sends nothing and answers the same as always; "Reset password" of an admin says so.
The answer to "Forgot the password?" comes at once and is the same for every name; one background thread
sends the mail, so the time of the answer does not tell whether a name exists. A reload of the page of a
mail link loses the link value (the page script takes it out of the address): the page then asks to open
the link from the mail again. A users file that cannot be read gives `503` at sign-in, not "wrong
password". A change whose save fails (a full disk) does not stay in memory: the store reads the file again.
A browser sign-in that never reached `/token`, a revoked sign-in client and an ended refresh token end
their sign-in token, so they do not push out the tokens an agent still uses.

Five wrong passwords from one address shut the sign-in of that name from that address for 15 minutes; the
owner signs in from another address. An admin cannot save the own row without a project: MCP refuses a token
without a project. An admin whose projects are all gone (a project left `ki.projects.toml`), or who has
none, still signs in to the admin pages (Users, Settings, Usage, Rebuild) and can fix the row: the plugin
answers an empty grant for an admin, ki-http lets it into the admin pages and refuses it on MCP. A member
without a project stays out. The admin right comes from the plugin's role or from `KI_ADMINS` matched on
the stable login fields only (`uname`, `username`, `id`, `uid`).

**An access plugin.** The users above are a plugin, and so can be a system of your own: a `plugin.py` with
`login(body, core)` and `permissions(token, projects, core)` answers the two webhooks inside the server,
with no webhook service; `body["ip"]` is the client address. Put `ACCESS = True` in its `plugin.py`: the
Settings page reads that line without loading the plugin (without the line, only a `plugin.py` that defines
both functions itself counts). It may bring its own tabs to the admin pages.
The contract is in `bin/plugins.py`. One server has one access plugin: the first by name answers, and the
server logs a warning when more are on. The Settings page does not switch an access plugin off and does
not switch on a second one: after a restart nobody could sign in to undo it. The plugin the server
started with is protected by its name, whatever its source looks like. Do it on the server
(`ki addon off <name>`, `ki addon on <name>`: only the switch, nothing is downloaded), then restart. Without an access plugin and without
`KI_PERMISSION_URL`, or with `KI_PERMISSION_URL` on the server's own `/local/permissions` and no access
plugin, ki-http does not start and says how to switch the plugin back on. The admin pages show the access
plugin the server started with until the next restart.

**Admin pages (`/admin`).** They are part of the core, not an add-on. For the users named in `KI_ADMINS` (comma-separated) or in `<data>/admins.txt`
(one per line), matched against the `uname`, `username`, `id` or `uid` the permission webhook
returns, or for the admins an access plugin names (`contrib/users`); nobody else gets more than a 404. The
display `name` never makes an admin: a system that lets a person choose the own name must not let that
person become one. Give the webhook a `uname` (or `id`) and name that in `KI_ADMINS`. Without a login
webhook (`KI_LOGIN_URL`) there is no sign-in and the pages are a 404; `KI_OAUTH=off` does not remove them.
Sign-in goes through the login webhook with its second factor, then
an HttpOnly, SameSite=Strict session cookie and a CSRF token on every form. The session ends after 15
minutes without a request (`KI_ADMIN_SESSION_IDLE`) and after 8 hours in any case; an agent is not affected. Every request checks
the token of the session again (cached `KI_AUTH_CACHE_SECONDS`): a removed token or a new password ends the
session, and an admin who lost the right keeps only the pages of a member. The **Tools** page runs any
tool by hand: you type the arguments as JSON and see the text an agent would get, how the call ended and its
`_meta`. The call runs as you, with your projects, and is counted in Usage and in the audit events. Pages: status
(version, graph, the last builds, warm helpers, a rebuild button: it runs `ki-refresh --force` and says
"A build is already running" when another build holds the lock, exit code 75), index (charts: graph make-up,
storage per index, documents and embedded chunks per project, build times, answer time per tool,
calls per day), usage, sign-in clients (revoke one) and settings. Plain HTML and server-drawn SVG; the only
script is the one of a password link (above), allowed by its hash.
An `addons.json` of an older version that still names `admin` keeps working: the name is ignored.

**Settings (`/admin/settings`).** Admins only; a member gets 403. Two parts:

- **Add-ons.** Every core add-on and every installed plugin, with a switch that writes `<data>/addons.json`
  (atomically). Most switches take effect at once, also those of plugins. `fast-routes` takes effect after a restart;
  the access plugin (for example `users`) is chosen when the server starts, and only the command line switches it. A switched-on add-on that lacks a
  piece says so where a cheap check can tell: `code-mode` without Node or its sandbox packages, `scip` without
  any SCIP indexer on the `PATH`. With `KI_ADDONS` set, the switches are read-only.
  A list of switches that cannot be read (a damaged `addons.json`, a database that is down) is not "all off": a
  running server keeps the last list it read. With an access plugin installed, `ki-http` does not start without a
  list, and no server answers a tool call before it has read one.
- **Settings.** Each setting of `bin/settings.py` with its value, default and description, and a control. The
  value goes to `<config>/settings.json` and takes effect without a restart. A value set by its env variable
  (for example `KI_CONTRACTS`) is shown as locked.

Each change goes to the server log and, with the add-on `audit` on, to the Audit tab, with the admin's name. `audit` and `metrics` are paid add-ons for company use ([licenses](licenses.md)).

**What stays on your server.** The call logs (usage) and the `audit` add-on stay on your server and are never sent to us. They hold the arguments of the queries that people and agents sent, so read them as you would read any log of what your team asked.

**How long, and one person's data.** The setting `retention_days` (`KI_RETENTION_DAYS`, default 90, `0` = forever)
decides how long the server keeps the tool calls, the audit events, the code reading alerts and the used OAuth
refresh tokens; `retention_args_days` (`KI_RETENTION_ARGS_DAYS`) blanks the arguments earlier and keeps the counts.
A line under the settings table of the Settings page says what is kept and for how long.
`ki privacy export --user <name>` prints what the server holds about one person as JSON; `ki privacy erase --user <name>` deletes it (GDPR
Articles 15 and 17). Details: [retention and erasure](privacy-retention.md).

**The Audit tab and the SIEM export (`audit` add-on).** The tab lists the sign-ins and admin actions (the last
100) and the tool calls with user, projects, argument, time and result (the last 200), with filters by user, tool
and errors. With `KI_AUDIT_SINKS` set, the add-on also streams each event and each tool call as one JSON line to a
SIEM: `syslog` (RFC 5424 over UDP, TCP or TLS, `KI_AUDIT_SYSLOG`), `http` (POST batches with an `Authorization`
header to `KI_AUDIT_HTTP_URL`; formats for Splunk HEC and Elastic `_bulk`) or `stdout` (for a Docker log
driver). A receiver that is slow or down never blocks or fails a tool call: each sink has a bounded queue
(`KI_AUDIT_QUEUE`, 10000), a full queue drops the record and counts it. The counters (sent, dropped, rejected,
errors, queued) are on the Audit tab and, with the `metrics` add-on, on `/metrics` as
`ki_audit_export_records_total{sink,result}`, `ki_audit_export_errors_total{sink}` and
`ki_audit_export_queue{sink}`. A record looks like this:

```json
{"ts": "2026-12-03T10:15:02.123Z", "kind": "call", "host": "ki-1", "service": "knowledge-index",
 "version": "0.18.0", "store": "usage", "user": "ann", "tool": "search", "projects": "api,web",
 "ok": true, "seconds": 0.21, "arg": "payout job"}
```

An event has `action` and `detail` in place of `tool`, `projects`, `ok`, `seconds` and `arg`. The full field list,
the syslog line and the receiver settings: [SIEM export](privacy-retention.md#siem-export).

**Who sees the contracts.** The setting `contracts` (env `KI_CONTRACTS`, or the Settings page) decides it
for a caller limited to some projects. A local session (`ki-api`, `ki-mcp`) sees everything either way.

| | `all` | `own` (default) |
|---|---|---|
| `contracts_search` | every route, its action, middleware and every call site | the routes of allowed projects in full, with the call sites of allowed projects only. A route of a hidden project shows only when an allowed project calls it, as the bare endpoint (method and URI): no name, action, middleware, file or project. Its words match that endpoint only |
| `connections` | every connection | a row whose contract doc belongs to an allowed project, as it is; any other row only when one end is an allowed project, the other end shown as `(hidden)`, without the summary and path of a hidden doc. An unknown or hidden service name lists only the services the caller sees |
| contract docs (`search`, `docs_get`) | the contract docs of every project: the `*.md` files directly in `contracts/`, not its README or sub-folders. The build copies only these files into a qmd collection per project, `<collection>_contracts-<project>`, out of qmd's default search; a limited caller reads the other projects there, and their doc collections stay closed as a whole (qmd normalises file names, so no path rule could open them safely) | the contract docs of allowed projects only |
| graph tools | a node of another project stays when an `http_request` edge links it to an allowed node (`KI_CONTRACT_EDGES=0` drops it) | no node of another project |
| `problems` | the problems of allowed projects; a message may name the other service an allowed project calls | the problems of allowed projects; another project the caller may not see is written as `(hidden)` |

The default is `own` since 0.21.0; before, it was `all`. A server whose projects all belong to one team can
switch back to `all` on the Settings page or with `KI_CONTRACTS=all`.

`KI_CONTRACT_EDGES=0` still works: under `all` it hides the graph edges to other projects but keeps
`contracts_search`, `connections` and the contract docs open. `own` closes all four.

**What hidden documents still influence.** `search` shows a limited caller no name, path or text of a hidden document.
The order of the caller's own results can still depend on it. `search` weighs a word by how rare it is, and it counts
over the whole index, hidden documents and hidden code included. So the same question can order the same visible
documents another way after a hidden project changed. The scores that would show this (`explain: true`) are left out
for a limited caller. Someone who asks the same questions for a long time could still guess that a word became more
common in the part they cannot see. If that is too much for two groups, give each group a server with an index of its
own.

**Settings and Feedback.** The Settings page switches add-ons, holds the License box for the paid add-ons
([licenses](licenses.md)) and edits the run-time settings. The Feedback page sends a message to the author:
the server posts the text, an optional contact and the KI version, nothing else (no code, no queries).
`KI_FEEDBACK_URL=off` hides it.

**Browser sign-in (MCP OAuth).** With `KI_LOGIN_URL` set, an MCP client signs in
by itself: a 401 points it to `/.well-known/oauth-protected-resource`, it registers (dynamic client
registration), opens `/authorize` in the browser, the person types the user name, password and
code, and the client receives an access token of this server (`kbo_…`) that stands for the login
webhook's token and ends after `KI_OAUTH_TOKEN_TTL` (PKCE S256, loopback redirect URIs only, in their
plain form: no user part, no backslash; refresh while the login webhook's token lives). Revoking a client
on the admin page ends its access tokens at once. `bin/oauth.py` has the details and the limits. The cookies of the pages get `Secure` when `X-Forwarded-Proto` or `KI_PUBLIC_URL` says https. A request with `Transfer-Encoding` gets `400`: a proxy must send a `Content-Length`. Behind a proxy, pass `X-Forwarded-Proto`, `X-Forwarded-Host` and the stripped path as
`X-Forwarded-Prefix`; the discovery documents are also served at the host root
(`/.well-known/oauth-authorization-server/<prefix>`), see `examples/server/`.

**Browser sign-in with several server processes (Postgres).** With `KI_DATABASE_URL` set, the clients and
tokens are rows of `oauth_clients` and `oauth_tokens`, and several `ki-http` processes can share them. The
rows decide, not the memory of a process:

- A refresh takes the row of its token with a lease of its own, asks the permission webhook, and then
  swaps the row for the new pair in one transaction. That transaction also checks that the client row
  still exists. So a refresh token works once over all processes, and a reuse is found also when the
  first use was on another process. A second call that meets the lease waits up to 15 seconds. A lease
  of a process that stopped ends after the same 15 seconds.
- A revoke and the end of a sign-in after a reuse delete the rows in one transaction. A new pair, the
  end of a sign-in and a revoke first lock the row of the client. So they never interleave for one
  client: a pair in the making either ends with its sign-in or finds the sign-in ended. The limit of
  tokens per client is counted under the same lock.
- One upstream token can stand behind several clients and sign-ins: the users plugin gives a token back
  unchanged when a person types it as the password. So every change of one sign-in (`tid`) first takes
  a database lock of that sign-in: a new pair, the end of a sign-in, the sealing of an old row and the
  claim of a pending logout. A new browser sign-in (a code) with a token whose sign-in ended starts it
  again: the old used refresh tokens of that token then read as unknown and stay refused.
- A client keeps at most `KI_OAUTH_TOKENS_PER_CLIENT` tokens, refreshes in progress included. When the
  only old tokens are refreshes in progress, a new pair answers `503` and the client tries again.
- When the last row of a sign-in goes, the same transaction writes a pending upstream logout (table
  `oauth_logouts`). Any process claims the row with a lease of 60 seconds in a short transaction, ends
  the token in the users plugin after the commit, and deletes the row only when the plugin answered
  without an error. A failure releases the lease; when even that cannot be written, the lease runs out
  and another process takes the row. A failed logout, an outage or a stopped process loses nothing; a
  logout may run twice.
  Known limit: a new sign-in with the same token can come between the claim and the logout. That sign-in
  then ends too, and the person signs in again. It fails closed.
- A registration counts the clients in the database under a lock of its own, so `KI_OAUTH_MAX_CLIENTS`
  holds over all processes.
- A process answers an access token from its memory for at most 5 seconds (`PG_RECHECK` in
  `bin/oauth.py`), then reads its row again. It reads the client list again after the same time. A revoke
  on one process therefore ends the tokens on the other processes within 5 seconds.
- A process never inserts a client row again that another process deleted: it writes a known client
  with `UPDATE` only.
- The database round trips of these checks run outside the lock of the process. A slow database slows
  the calls that wait for it, not every call.
- While the database does not answer, a refresh and a new sign-in get `503`. An access token still
  works only when this process checked it against the database less than 5 minutes ago
  (`PG_OUTAGE_GRACE` = 300 seconds in `bin/oauth.py`). A failed read does not count as a check. So a
  revoke that this process could not see holds at most 5 minutes during an outage.

Codes of the sign-in page and sign-ins in progress stay in the memory of one process. Send the browser
sign-in of one person to one process (a sticky session), or run one process. The same holds for the
sessions of the admin pages and for the paging cursors of the tools. Single sign-on is the exception: its
sign-ins in progress live in the database (`state_kv`), so the provider's callback may reach any process.
The Helm chart does this with one ingress annotation; [Kubernetes](kubernetes.md#several-replicas) lists everything that stays in one process.

`GET /healthz` answers `200 {"ok": true}` without a token, for the health check of a load balancer or of
Kubernetes. It asks no webhook and no database.

Around it:

- **`bin/ki-refresh`** — the `refresh` service of the stack runs it once a minute: it runs `ki update` when an
  indexed checkout has a new HEAD. `KI_REFRESH_WAIT_LOCK=<file>` makes it wait while your deploy holds that lock. One build runs at a
  time (`<data>/logs/update.lock`): `ki-refresh --force` during a build exits with code 75 and `busy`.
- **`bin/ki-login`** — the terminal alternative to the browser sign-in: logs a developer in to *your*
  API, keeps the token in `~/.claude/ki/token` and registers the server once in Claude Code's user scope
  with a `headersHelper` (`--add-to-claude`). No default addresses: `--env-file`, or `KI_LOGIN_URL`,
  `KI_URL` and `KI_HOOK_HEADERS`.
- **`examples/server/`** — an nginx vhost, and a systemd unit and a crontab for a server without the compose
  stack, with `ki.example.com` placeholders. Behind the stack, only the nginx vhost applies.

## Access from the git host

Off by default. With `KI_HOST_ACCESS=on`, a project that `ki sync` lists from a code host (a `[[source]]` block,
[configuration](configuration.md#projects-from-a-code-host-source)) opens to the people who may read its
repository on that host. A person who loses access on the host loses the project in the KI at the next run.
It works with the KI's own users (`contrib/users`); a permission webhook of your own decides by itself.

**What a run does.** For every synced project, `bin/host_access.py` asks the host who may read the repository
and keeps the answer in a snapshot (`<data>/host-access.json`, or a row of `state_kv` in Postgres mode):

| Host | Asked | Who counts |
|---|---|---|
| GitHub | `/repos/{path}`, then `/repos/{path}/collaborators?affiliation=all`; `internal`: also `/orgs/{org}/members` | every collaborator with read access: direct, outside, through a team, org owners. Logins only: GitHub gives no verified e-mail there |
| GitLab | `/projects/{path}`, then `/projects/{path}/members/all` | members with Reporter or more (Guests cannot read the code), state `active`, also through a parent group or an invited group. The `email` field when the host shows it to the token |
| Bitbucket Cloud | `/repositories/{ws}/{slug}`, then `/workspaces/{ws}/permissions/repositories/{slug}` | users with read, write or admin; their account id and UUID are logins. Never the nickname: it can change, and two accounts can share one |
| Bitbucket Data Center | `/projects/{key}/repos/{slug}`, then the user and group permissions of the repository and of its project, and the members of those groups (`/admin/groups/more-members`) | every user and group member named there, if active. `emailAddress` |
| Gitea, Forgejo | `/repos/{path}`, then its collaborators, its owner, `/repos/{path}/teams` and each team's members | the collaborators, the owner, and the members of the teams that may read the code: an owner or admin team, or a team whose `repo.code` unit is read or more. A team with issues only does not count. The `email` field only with `KI_HOST_ACCESS_EMAILS=gitea` |

A public repository is open to every KI account. `internal` counts as private on GitLab and Gitea (members
only); on GitHub it opens to the members of the organisation. A repository the host answers 404 for (deleted,
renamed, or the token lost access to it) gives nobody access. The visibility is read on each run, not taken
from the last `ki sync`.

**When it runs.** After each `ki sync`; on the `ki-refresh` tick once `KI_HOST_ACCESS_INTERVAL` seconds (900)
passed since the last run; with `ki host-access`; and with the "Sync now" button on the Users tab. One run at a time: a file lock, and in
Postgres mode a lock in the database, so two replicas never write over each other's answer. `ki
host-access show` prints the snapshot: one line per project. ki-http keeps a permission answer for
`KI_AUTH_CACHE_SECONDS` (60), so a change shows within a minute after the run.

**Who is who.** A KI user name is an e-mail. It matches a host identity in two ways:

- by e-mail, when the host gives an address it has verified: GitLab and Bitbucket Data Center by default
  (`KI_HOST_ACCESS_EMAILS`). A Gitea may run without mail confirmation, so its addresses do not count unless
  you name it. GitHub gives none.
- by a host login an admin sets. `github:octocat`, `gitlab:ann` and `bitbucket:<account id>` name an
  account on github.com, gitlab.com and bitbucket.org only. Any other host needs `<host name>:<login>`
  (`git.example.com:ann`): the `ann` of a self-hosted GitLab may be another person than `ann` on gitlab.com.
  When the source URL has a port that is not the default one, the port is part of the host. Two instances on
  one host name and other ports have their own accounts. Write such a host in square brackets:
  `[git.example.com:8443]:ann` (the older `git.example.com:8443:ann` works too). The brackets are needed in
  two cases: a port after github.com, gitlab.com or bitbucket.org (`[gitlab.com:8443]:ann`), and a host whose
  name is `github`, `gitlab`, `bitbucket` or `gitea` (`[gitlab:8443]:ann`, `[gitlab]:ann`). Without brackets
  `gitlab:ann` always means gitlab.com, never a host called `gitlab`. A form like `gitlab.com:8443:ann` is
  refused with a hint, because no GitHub, GitLab or Gitea login has a colon.
  Gitea has no public service, so a Gitea login is always `<host name>:<login>`. On Bitbucket Cloud the login
  is the account id (`bitbucket:557058:…`) or the UUID (`bitbucket:{…}`), never the nickname; the part after
  `bitbucket:` is the login, colons and all. On the Users tab it is the "host logins" field of the row
  (several, split by spaces). On the command line:

  ```bash
  python3 contrib/users/plugin.py add ann@example.com --projects local --github octocat --gitlab ann
  python3 contrib/users/plugin.py logins ann@example.com --github octocat   # replace them; none = remove
  python3 contrib/users/plugin.py logins ann@example.com --bitbucket 557058:aa --host '[gitlab:8443]:ann'
  ```

  Quote a bracketed login in the shell. The value of `--bitbucket` is always the account id, even with a
  colon in it.

**Hand grants and host grants together** (`KI_HOST_ACCESS_MODE`):

| Mode | A user may see |
|---|---|
| `union` (default) | the projects an admin gave by hand, plus the projects the host gives. "all" stays all |
| `host-only` | a synced project only when the admin's grant includes it **and** the host gives it; a project that is not synced (a hand-written `[[project]]`) by the admin's grant alone. "all" then means "every project the host gives, and every hand-written one". A project is synced when the snapshot or `<data>/synced-projects.json` names it, so a project that `ki sync` just listed stays closed until a run asks its host. When that list cannot be read, every project needs a host grant. When the file does not exist, `ki sync` never listed a project; the names in the snapshot still count as synced |

**When the host fails.** A project whose host does not answer (an outage, a rate limit longer than
`KI_HOST_ACCESS_MAX_WAIT`, a refused token) keeps its last good answer. When that answer is older than
`KI_HOST_ACCESS_STALE_HOURS` (24), the project gives no host grant at all, and the Users tab shows it in red.
Hand grants stay (under `host-only` a synced project needs a host grant, so it closes). A short rate limit
is waited out: the run sleeps for `Retry-After`, or until `X-RateLimit-Reset`, and asks again.

**The Users tab** (with host access on) shows the mode, when the hosts were last asked, the projects of the
last run that failed, a red notice for stale projects, and a "Sync now" button. Each row shows the projects
the person gets from the host and the host logins field.

**The audit log.** A run that changes something sends one event per project to the plugins that listen
(`on_event`, e.g. the `audit` add-on): user `host-access`, action `host access`, detail
`api: +github:bob -github:carol`, `api: gone from the host …` or `api: stale …`. A member is compared whole:
the host, every login and the e-mail (`git.example.com:ann/ann2<ann@example.com>`). So a new e-mail address of
a member, or a project that moved to another host with the same logins, is an event too.

**Tokens.** The run uses the token of the source (`KI_GITHUB_TOKEN` and the others, or `token_env`). Listing
who may read a repository needs more than listing repositories:

| Host | Token needs |
|---|---|
| GitHub | listing collaborators: push access to the repository (classic token `repo`; fine-grained: Metadata read, and an account with write access). `internal` repositories: `read:org` (fine-grained: organisation Members read) |
| GitLab | `read_api`. The `email` of members shows only to an administrator (self-managed) or for enterprise users to a group owner |
| Bitbucket Cloud | a workspace admin's token that may read workspace permissions (Atlassian names the scope differently per token type; check its page) |
| Bitbucket Data Center | project admin on the project, to read the permission lists; reading group members may need a system admin on some versions |
| Gitea, Forgejo | `read:repository` and `read:organization`; the token's user must see the repository's teams (an organisation owner or a team with admin rights) |

Without the rights, the host answers 403 or 404 and the project fails or reads as gone: nobody gets it from
the host. Check the scopes against the host's own documentation; they change between versions.

**Not counted.** Bitbucket Data Center's project default permission ("all licensed users"). GitHub
Enterprise members outside the organisation of an `internal` repository. **Counted although they may not read
the code:** the members of a Gitea team that has the repository but not its code unit.

## Source code access

Project grants decide **what** a user sees. Three switches decide **how much of the source** leaves the server
(`bin/code_guard.py`). A local server, with one developer and their own checkout, is never limited.

| Switch | Where | What it does |
|---|---|---|
| No source code | the "No source code" box on the Users tab; `contrib/users/plugin.py add sam --no-source`; `"source": false` in a permission webhook answer; `KI_NO_SOURCE=1` for the whole server | no `code_read`, no `code_grep`, no function bodies in `search`. `search` still shows one line of code under each match, the line where the symbol is declared. Names, signatures, paths with line numbers, the graph, the routes, the map and the docs still answer too: about 0.81 of the answers a user with the code gets |
| `code_lines_per_day` | Settings page, env `KI_CODE_LINES_PER_DAY` (off by default) | lines of code one user may get per day through `code_read`, `code_grep` and function bodies; over it they are refused until 00:00 UTC |
| `code_files_alert_per_hour` | Settings page, env `KI_CODE_FILES_ALERT` (200 by default) | when one user opens more different code files in one hour: a line in the server log, in `logs/code-alerts.log` and on the Settings page |

A user without source access does see single lines: a declaration can hold a default value or a constant, and many
searches collect many such lines. The daily quota does not count them. Documents are not source code here: a code
block in a Markdown file shows as it is.

These are brakes, not a wall: a user allowed to read a project can read it slowly. They make "copy it all in an
hour" impossible or visible. Everything an agent reads also goes to its model provider.

## Review context on pull requests

`review_context` takes a unified diff (or a list of files with lines) and answers what a reviewer asks
every time: the changed classes and methods, what depends on them in every project (frontend modules
first, they are the surprises), the HTTP routes that go through them and the frontend files that call
those routes, the docs that name the changed code and the NOTE/WHY comments next to it
(`bin/review.py`). The graph is undirected, so each dependency edge is oriented by the file it was
written in (the caller's file).

An agent or a CI job passes `git diff origin/master...HEAD` and gets the answer as text.

## Contracts between services

Three tools answer what the graph answers badly — they read indexes `ki update` builds next to the
graph (`bin/contracts.py`):

- **`contracts_search`** — an API route with its controller action, middleware, the frontend files
  that call it, and the contract docs that name it. Words match all of them (`POST v2/users`).
- **`connections`** — the service map: who talks to whom, over what, and why. Built from contract docs,
  one file per connection in `<project docs>/contracts/<from>-<to>.md` with front matter `from`, `to`,
  `protocol`, `summary`, plus one generated HTTP line per frontend→API pair the code shows.
- **`problems`** — the gaps: a project without contract docs, a contract doc with incomplete front
  matter, a connection the code shows but no doc describes, a frontend call to a route that does not
  exist. Check it before finishing work on a project.

A checkout of the KI itself may hold `docs/contracts/` too (the KI's own connections); it is indexed
as project `ki` (`KI_SELF_DOCS_NAME`).

## How the projects connect

`bin/link_http.py` reads each Laravel app's route table (read from its route files, or
`php artisan route:list --json` with `KI_ROUTES=artisan`) and matches the
frontend's API call sites against it, injecting `http_request` edges. It recognizes the common
shapes — dotted clients (`api.<verb>('<path>')`), common client objects with a path argument
(`axios.get('/x')`, `this.$http.post(...)`, `http.get('x/y')`), ofetch/fetch wrappers where the verb
sits in an options object (`$api(...)`, `apiFetch(...)`, and a raw `fetch(\`${API_BASE}/…\`)`) — and
tolerates the frontend omitting a base prefix that the base URL supplies (e.g. Laravel's `api/`). This
is what makes `graphify path` traverse from a Vue/React file to the controller that serves its request.

The call site is resolved in the calling project only (`--from <project>`), so two frontends with the
same file path do not swap their calls. The controller is found by its namespace path, matched against
the file path from the end: `Acme\Sw\Http\Controllers\VehicleController` matches
`packages/sw/src/Http/Controllers/VehicleController.php`. At least the part from `Http/` on must match,
and two files with an equal best match give no edge.
