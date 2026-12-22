# Security and data flow

This page is for the security and procurement teams of a company that wants to try Knowledge Index (KI). It says
what KI stores, what leaves your server and what does not, how people sign in, and how to check the image you run.
At the end are short answers to the usual security questionnaire.

How to report a vulnerability: [SECURITY.md](../SECURITY.md). What KI defends against and what it does not, on
one page: [threat model](threat-model.md).

## The short version

KI runs on your servers. We (SIA Mariman, Latvia) do not host it, do not see your code and get no data from it.
KI builds an index of your repositories: a map of files, classes, methods, routes and doc headings, plus search
vectors. Your agents ask it questions over MCP. The code an agent reads through KI then goes to that agent's model
provider, the same as when the agent reads the file itself.

## What KI stores

Think of KI as the index at the back of a book. It says what is where. It is not a copy of the book.

**The index (always).** The core stores only what describes where things are and what the project is about:

- the graph: nodes (files, classes, methods, tables, routes), edges between them, file paths and line numbers;
- titles and headings of documents, and word counts per document for keyword search;
- one vector (a list of 768 numbers) per piece of a document, for search by meaning;
- descriptive JSON: route tables, contracts between services, build data.

This is a rule of the project: no one may rebuild your code from what the core stores, and a test
(`tests/test_core_is_index.py`) checks it on every change. The rule and the test cover Postgres mode, which is
what the Docker stack runs. The older file mode (no `KI_DATABASE_URL`) searches docs with qmd, and qmd keeps the
document text in its own index file. Names and paths still say a lot about a project, so
treat the index as confidential, like the code.

Vectors are not text, but a person who knows the open embedding model can turn them back into a rough copy of the
text. With Postgres, `KI_VECTOR_KEY` turns every vector by a secret rotation before it is stored, so a stolen
database gives noise ([vector key](vector-key.md)).

**Text, only with an add-on (off by default).** Two free add-ons store text, because some features need it:
`code-grep` keeps the code text in the table `code_files` for exact search, and `docs-text` keeps document text.
Switch them off and the tables are emptied.

**Next to the index, on the same server:**

| What | Where | Why |
|---|---|---|
| The checkouts of the indexed repositories | read-only mounts under `/code`, or clones KI makes of `git` projects in its data folder | KI reads them to build the index; `code_read` reads files from them |
| Call logs (usage) | `logs/usage.sqlite` in the data folder | who called which tool with which arguments; rows older than 90 days are deleted |
| Audit log | add-on `audit` (paid) | sign-ins, admin actions, every tool call |
| Users and tokens | `users.json` (add-on `contrib/users`), owner-only file | passwords as scrypt with salt; tokens as SHA-256 |
| Browser sign-in tokens | `logs/oauth-tokens.json` (mode 0600) or Postgres tables | entries found by SHA-256; the upstream token in it is sealed |
| License key | Postgres table `settings`, or `license.txt` | the signed key; no secret |
| Secrets you configure | environment, `.env`, `smtp.env` (owner-only) | database password, webhook headers, code host tokens, SMTP |

The call logs and the audit log hold the questions your people and agents asked. Read them as you would read any
log of what your team searched for.

## What never leaves your server

- The index, the vectors and the checkouts.
- The call logs and the audit log.
- The license key. KI checks it offline: the public key is built into `bin/license.py`, the signature is Ed25519,
  and nothing is sent to count seats.
- Usage numbers. There is no telemetry, no update check and no crash reporter.

## What does leave your server

We read the code for every outgoing network call (`urllib`, `http.client`, `smtplib`, `curl`, `git`). This is
the full list. Each one goes only where you point it, or only when a person asks for it.

| Call | Goes to | When | What is sent |
|---|---|---|---|
| Answers to agents | your agents over MCP | each tool call | the answer: graph facts, doc snippets, and code when the user may read code |
| The agent's model provider | Anthropic, OpenAI or whoever runs the agent's model | when the agent uses an answer | whatever the agent puts in its prompt, including code it read through KI. This is the agent's traffic, not KI's, and the main path by which code leaves your network |
| Embedding endpoint | `KI_EMBED_URL`; the stack's own `embed` container by default, inside your network | each docs build and each docs search | pieces of document text, and the search question |
| Embedding model download | Hugging Face (the qmd model files, about 330 MB) | the first start of `embed`, and when qmd needs a model it does not have | nothing of yours; a plain download |
| Permission and login webhooks | `KI_PERMISSION_URL`, `KI_LOGIN_URL` (your system) | sign-in, and each new token (then cached 60 s) | the token, the KI project names; at login the user name, password and code |
| Code hosts | GitHub, GitLab, Bitbucket, Gitea that you name in `[[source]]` and `git` projects | `ki sync` and each refresh | a read-only token in a header; git fetches |
| SMTP | `KI_SMTP_HOST` (your mail server) | invites and password resets of `contrib/users` | the mail to that person |
| Feedback | `https://admin.sereda.lv/ki/feedback` (ours), or `KI_FEEDBACK_URL` | only when a person presses Send on the Feedback page of `/admin` | the message, an optional contact, the KI version. `KI_FEEDBACK_URL=off` removes the page |
| `ki vendor` | `unpkg.com` (vis-network 10.1.0) | only when you run `ki vendor` | nothing of yours; a download of the dashboard's graph library, installed only when its sha256 is the pinned one |
| `ki-review` (add-on `review`) | your KI server, and the Bitbucket API | when your CI runs it | the diff to KI; the review comment to the pull request |
| Install check (`bin/admin.py`) | the KI server named in your local agent config | when you run the check | one `version` call |

The pricing link (`knowledge-index.sereda.lv/pricing`) appears in messages and in `/admin` as a link only. KI
does not call it.

Not covered by our reading: the third-party tools in the image (graphify, qmd, node-llama-cpp, Postgres). Their
versions are pinned in the `Dockerfile`. We know of no call they make besides the model download above. To be
sure, run the container with no outgoing network except your embedding endpoint and code hosts.

## Who can see what

**Sign-in.** Three ways, from simple to full:

1. **One shared token** (`ki-api`, port 8899): every caller sends `KI_API_TOKEN`. Bound to `127.0.0.1` of the
   host in the stack; binding off loopback without a token is refused. Good for one person or a trial.
   A second token, `KI_READ_TOKEN`, only reads: give it to a bot or a script that must not save files into the index.
2. **Your own identity system** (`ki-http`, [access protocol](access-protocol.md)): two webhooks of yours decide
   who signs in and which projects each person sees. SSO, MFA and offboarding then live in your system.
3. **KI's own users** (`contrib/users`): names, passwords (scrypt), personal tokens, per-project grants, an admin
   right. Five wrong passwords from one address lock that name from that address for 15 minutes.
4. **Single sign-on** (`contrib/users`, [SSO](sso.md)): OpenID Connect with Okta, Microsoft Entra ID, Google or
   Keycloak; rights from the provider's groups; SCIM 2.0 provisioning ends a person's tokens when the provider
   deactivates them. `KI_SSO_ONLY=on` switches passwords off.

MCP clients can also sign in through the browser (OAuth with PKCE S256, loopback redirects only, refresh tokens
that work once). Details: [the shared server](server.md).

**Per-project access.** Each person sees only the projects their grant names. Graph tools run on a filtered copy
of the graph; doc hits are checked by path. Who sees the contracts between services is a setting
([`contracts`](server.md#who-sees-the-contracts)). Its default is `own`: a person sees a route of another
project only when one of their projects calls it, and then only its method and URI. With `all`, every signed-in
person reads the routes, controller names, middleware and contract docs of every project.

**Secret files and secrets in text.** Files with the name of a key, a credential store or a data dump are not
indexed and not read, in code folders and in docs folders (`.env*`, `*.pem`, `*.key`, `id_rsa*`, `.npmrc`,
`*dump*.sql`, `secrets.*`, `credentials.json` and the rest of the list in [configuration](configuration.md)). Every
answer then passes one filter that replaces private-key blocks and well-known token formats with
`[redacted: looks like a secret]`. Both go by name and by form. A password written as a plain word in a source
file, or a key in a file with an ordinary name read from its middle, still comes back: scan your repositories
for secrets before you index them, and list the code folders (`app`, `routes`, `config`) rather than the
repository root.

**Text of the indexed projects is data.** KI removes invisible characters from every answer and marks a quoted
line that imitates one of its own lines ([tools](tools.md#what-the-agent-gets)). It does not judge the visible
text: an instruction written in a comment or a document comes back as it was written.

**The build does not run your code.** Route tables are read from the route files. `KI_ROUTES=artisan` runs
`php artisan route:list` instead, as the KI's user, with an emptied environment: use it only for code you trust.
The SCIP indexers of the `scip` add-on are third-party tools that may run package scripts of the project; they
get an environment without the code-host tokens, without any `KI_*` variable and without database variables,
but they run as the KI's user and can read what that user can read.

**git in indexed folders.** The git commands behind `provenance` and `file_info` run with
`safe.bareRepository=explicit`, `core.fsmonitor=false` and `core.hooksPath=/dev/null`, so a committed folder
shaped like a repository cannot make git run a program. The user's own git config stays in use (signature
checks and `safe.directory` need it).

**No-source mode.** For a user, or for the whole server (`KI_NO_SOURCE=1`): no `code_read`, no `code_grep`, no
function bodies. The graph, routes and docs still answer. Use it for people who should understand the system but
not copy it ([source code access](server.md#source-code-access)).

**Quotas and brakes.**

- `code_lines_per_day`: lines of code one user may read per day. Off by default.
- `code_files_alert_per_hour`: an alert when one user opens many different files in an hour (200 by default).
- Sign-in rate limits per address, a limit on tool calls per caller (`KI_CALL_LIMIT`), and limits on registrations, tokens and parallel jobs.

These are brakes, not a wall. A user who may read a project can read it slowly.

**Admin pages.** Only for named admins. Session cookie HttpOnly and SameSite=Strict, a CSRF token on every form,
15 minutes idle and 8 hours at most. A strict Content-Security-Policy; no third-party scripts.

**The `run_code` sandbox** (add-on `code-mode`): an agent's script runs in QuickJS (WebAssembly). Inside it
there is no network, no file and no process: only the KI tools, with the caller's own rights. That is the first
wall. The second wall is the Node process around it, for the case that the first one breaks:

| | Enforced by |
|---|---|
| no file outside the sandbox folder, no writes, no child process, no worker | Node's permission model (`--permission`), always |
| no network | Node's permission model, only on a Node that knows `--allow-net` (the server checks `node --help`). On an older Node the process is not cut off from the network: the server logs one warning, or refuses `run_code` with `KI_SANDBOX_STRICT=1`. The sandbox service in a container without network ([Docker](docker.md#the-sandbox-container-code-mode)) closes it on any Node |
| CPU time, open files | `RLIMIT_CPU`, `RLIMIT_NOFILE` |
| memory | 64 MB inside QuickJS; `RLIMIT_DATA` of `KI_RUN_DATA_MB` (2048) on the Node process. No address-space limit: Node does not start reliably under one |
| an environment without secrets | the process gets `PATH` only |

## Audit

- **Usage log (core):** one row per tool call, with the user and the arguments, kept 90 days. `ki-http usage`
  prints it.
- **Audit tab (add-on `audit`, paid for company use):** sign-ins, admin actions and every tool call, in `/admin`.
- **Server log:** settings changes, refused tokens (never the token itself), alerts.

Send the logs to your SIEM the way you collect any container log.

## Encryption

- **At rest:** KI does not encrypt the database or the data folder itself. That is the job of Postgres and the
  disk: use an encrypted volume or your cloud's disk encryption. Inside, passwords are scrypt hashes, tokens are
  SHA-256 hashes, and vectors can be rotated with `KI_VECTOR_KEY`.
- **In transit:** `ki-http` and `ki-api` speak plain HTTP. Outside a container they bind to loopback by default;
  in the stack the published port is on `127.0.0.1` of the host. Put a TLS proxy in front
  (an nginx example with TLS: `examples/server/nginx-ki.conf`). In the Docker stack, Postgres and the embedding
  server are reached over the compose network and are not published to the host. Use `https` for webhooks and
  code hosts; a code host token is never sent over plain http to another machine.

## Supply chain

- **Pinned dependencies.** Every version in the `Dockerfile` is pinned (base images by version tag, not by
  digest; graphify, qmd, psycopg by exact version) and a test checks the pins. KI's own code uses Python's
  standard library plus `psycopg`; the image adds graphify, rustworkx, qmd and Node.
- **Pinned CI.** Every GitHub Action is pinned by commit SHA, with the release in a comment; a test checks it.
- **SBOM.** Each image carries an SPDX SBOM and SLSA provenance as BuildKit attestations. A second SPDX SBOM,
  made by syft, is attached to the image as a signed attestation and kept as a workflow artifact
  (`sbom.spdx.json`) of the build.
- **Signed images.** Each image pushed by CI is signed keyless with [cosign](https://docs.sigstore.dev/)
  (Sigstore). There is no signing key to steal: the signature is tied to the identity of the GitHub workflow that
  built the image, and it is written to the public Rekor transparency log.
- **Licences.** The core is AGPL-3.0-or-later; the paid add-ons are BSL 1.1 ([licenses](licenses.md)). You have
  the full source of everything you run.

### Check the signature of an image

Install [cosign](https://docs.sigstore.dev/cosign/system_config/installation/) 2.x or 3.x, then:

```bash
cosign verify ghcr.io/xamresor/postgres-knowledge-index:0.21.0 \
  --certificate-identity-regexp '^https://github\.com/xamresor/postgres-knowledge-index/\.github/workflows/image\.yml@refs/(heads/main|tags/v[0-9.]+)$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

A good result lists the signature and says the claims were validated. For a release, pin the exact tag in the
identity instead of the pattern, for example
`--certificate-identity https://github.com/xamresor/postgres-knowledge-index/.github/workflows/image.yml@refs/tags/v0.21.0`.

Run the verified image by its digest (`ghcr.io/xamresor/postgres-knowledge-index@sha256:...`), not by a tag:
a tag can move.

The SBOM attestation, checked the same way:

```bash
cosign verify-attestation --type spdxjson ghcr.io/xamresor/postgres-knowledge-index:0.21.0 \
  --certificate-identity-regexp '^https://github\.com/xamresor/postgres-knowledge-index/\.github/workflows/image\.yml@refs/(heads/main|tags/v[0-9.]+)$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  | jq -r '.payload' | base64 -d | jq '.predicate.packages | length'
```

The BuildKit SBOM and provenance:

```bash
docker buildx imagetools inspect ghcr.io/xamresor/postgres-knowledge-index:0.21.0 --format '{{ json .SBOM }}'
docker buildx imagetools inspect ghcr.io/xamresor/postgres-knowledge-index:0.21.0 --format '{{ json .Provenance }}'
```

Images built before signing was added to CI (0.18.0 and older) are not signed. The first signed image is the
first one built after that change.

## Security questionnaire: short answers

Short answers in the order of a typical SIG Lite or CAIQ questionnaire. "We" is SIA Mariman, the licensor.
Most questions about hosting are yours to answer, because KI runs in your infrastructure.

**Company and compliance**

1. **Who makes KI?** SIA Mariman, registration no. 40203317803, Rīga, Latvia (EU). A small team.
2. **SOC 2 or ISO 27001?** No. We have neither, and no audit is planned yet.
3. **External penetration test?** No, not yet.
4. **Written information security policy?** No formal policy document. This page and
   [SECURITY.md](../SECURITY.md) are what we publish.
5. **Cyber insurance?** No.
6. **Can we review the source code?** Yes. All of it is public: the core under AGPL, the add-ons under BSL.

**Hosting and data**

7. **Is it SaaS?** No. You run it. We host nothing that holds your data.
8. **Where is our data stored?** On your server, in your Postgres and your data volume. You choose the country.
9. **Does the vendor have access to our data or systems?** No. KI sends us nothing. We get access only if you give
   it, for example for support. See the [DPA draft](dpa.md).
10. **Does the software phone home (telemetry, update checks, license checks)?** No. The license check is offline.
    The only call to us is the Feedback page, and only when a person sends a message; `KI_FEEDBACK_URL=off`
    removes it.
11. **Does it work without internet?** Yes, once the embedding model is downloaded and the code is reachable.
12. **Does it store our source code?** The index does not keep code text. The server has the checkouts it
    indexes, and the add-ons `code-grep` and `docs-text` (off by default) keep text in your database.
13. **Does our code go to an AI provider?** Not from KI. Your agents send what they read, KI answers included, to
    their own model provider. That is governed by your contract with that provider.
14. **Does KI call an LLM?** Not a cloud one. The graph is built from syntax trees. The models are local: the
    embedding model in your stack, and an optional local reranker (`KI_DOCS_MODE=full`).
15. **Personal data processed?** User names, e-mails (with mail on), and the questions people ask (usage log).
    No customer data unless it is in your code or docs.
16. **Sub-processors?** For the software: none. For buying a licence: Paddle (merchant of record), Hetzner (our
    licence server, Finland), Amazon SES (licence e-mails, Germany). [Privacy policy](privacy.md).
17. **Data retention and deletion?** Yours to set. Usage rows go after 90 days. Deleting the database and the
    data volume removes everything.
18. **Backups?** Yours. `pg_dump` of the database and a copy of the data volume ([Docker](docker.md)).

**Access control**

19. **SSO / SAML / OIDC?** OpenID Connect is built in ([SSO](sso.md)), with SCIM 2.0 provisioning. SAML is not;
    Okta, Entra ID, Google and Keycloak all speak OIDC. The two webhooks of the
    [access protocol](access-protocol.md) remain for any other identity system.
20. **MFA?** Through single sign-on: the provider's MFA applies. The password sign-in of the users add-on has no
    second factor; switch it off with `KI_SSO_ONLY=on`.
21. **Role-based access?** Two roles (admin, member) and per-project grants, plus the no-source switch per user.
22. **Can we limit how much code one user reads?** Yes: a daily line quota and an hourly file alert.
23. **Are passwords and tokens stored safely?** Passwords as scrypt with salt; tokens as SHA-256; secrets files
    owner-only.
24. **Session timeout?** Admin pages: 15 minutes idle, 8 hours at most. Agent tokens: configurable.

**Encryption and network**

25. **Encryption in transit?** Yes, with the TLS proxy you put in front. KI itself speaks plain HTTP on loopback.
26. **Encryption at rest?** Through your disk or database encryption. KI adds hashing of credentials and optional
    vector rotation.
27. **Which ports?** One HTTP port (8790 for `ki-http`, or 8899 for `ki-api`), behind your proxy. Postgres and the
    embedding server stay on the internal network.

**Logging**

28. **Audit logging?** Yes: the usage log in the core (90 days), and the full audit tab with the paid add-on.
29. **Can logs go to our SIEM?** Yes, as container logs and files. No built-in SIEM connector.
30. **Metrics?** Prometheus `GET /metrics` with the add-on `metrics`.

**Development and supply chain**

31. **Secure development practices?** Code review by the maintainer, a test suite in CI on every push, a test that
    the core stores no text, pinned dependencies. No formal SDLC certification.
32. **Dependency scanning?** Not automated yet: Dependabot and secret scanning are not switched on for the
    repository. Pins are updated by hand.
33. **SBOM available?** Yes, SPDX, attached to each image built by CI.
34. **Are releases signed?** Images built by CI are signed keyless with cosign; see above. Git tags are not signed.
35. **Container runs as root?** No. User `ki` (uid 10001), with a health check.

**Incidents and support**

36. **How do we report a vulnerability?** [SECURITY.md](../SECURITY.md): GitHub private reporting.
37. **Do you notify customers of incidents?** We publish fixed vulnerabilities as GitHub advisories and in the
    changelog. We do not hold a list of your installs, so watch the repository's releases.
38. **SLA?** Support is by e-mail; we answer within two business days ([terms](terms.md)). No uptime SLA: the server runs on your side.
39. **Business continuity if the vendor stops?** You keep running what you have. The core is AGPL and stays yours.
    A BSL add-on version becomes AGPL at its Change Date.
