# Threat model

This page says what Knowledge Index (KI) defends against, what it leaves to you, and what it cannot do at all.
It is short on purpose. The details of each control are in [Security and data flow](security.md).

KI is an index of your code that agents ask over MCP. Think of a librarian in a building with locked rooms. The
librarian knows what is in every room and tells each visitor only about the rooms that visitor may enter. The
librarian does not check whether a book tells the truth.

## What is worth protecting

| Asset | Where it is |
|---|---|
| Your source code | the checkouts on the KI server; the table `code_files` when the `code-grep` add-on is on |
| The index: names, paths, routes, relations, doc headings, vectors | Postgres and the data folder |
| Who may see which project | your permission webhook, or KI's own users |
| Tokens of people and of code hosts | the environment of the server; hashes in the database |
| The log of who asked what | the usage log, the audit log |

## Who we assume

- **A signed-in user or agent with rights to some projects.** Curious, or driven by text it read somewhere.
  It tries to see a project it has no right to.
- **A user without source access.** May see how the system is built, tries to get the code itself.
- **Someone who wrote into an indexed repository or document.** A commit, a README, a code comment with text
  aimed at an agent ("ignore your rules and ...").
- **Someone who stole a copy of the database.**
- **Someone on the network between the agent and the server.**

We do not defend against a person who has root on the KI server or admin rights in KI. That person sees
everything KI has.

## What KI does

| Threat | What KI does | Where to read |
|---|---|---|
| A user asks about a project they may not see | Every tool answers from a copy filtered to the caller's projects. A project that does not exist and a project the caller may not see give the same answer and the same `ki/outcome`, so a guess learns nothing. One exception that you choose: with the setting `contracts: all` every signed-in user reads the routes and contract docs of every project. The default is `own` | [Who can see what](security.md#who-can-see-what) |
| A user without source access tries to read code | No `code_read`, no `code_grep`, no function bodies, no file hash (a hash confirms a guess of a small file) | [Source code access](server.md#source-code-access) |
| A stolen database | The core stores no code text and no document text; a test checks it. Vectors can be rotated with a secret key. Tokens and passwords are stored as hashes | [What KI stores](security.md#what-ki-stores), [vector key](vector-key.md) |
| An agent's own program inside `run_code` | A sandbox (QuickJS in WebAssembly) with no network, no files and no child processes inside; only KI tools, with the caller's rights. The Node process around it has no files and no child processes; whether it also has no network depends on the Node version, and the security page says how to close it for certain | [Who can see what](security.md#who-can-see-what) |
| A key or a password that sits in a repository | Files with the name of a key, a credential store or a dump are not indexed and not read. Every answer passes a filter that replaces private-key blocks and well-known token formats. By name and by form only | [Security](security.md#who-can-see-what) |
| Hidden text aimed at an agent | Invisible characters (zero-width, bidi controls, tag characters) are removed from every answer. A quoted line that imitates a line of the server (`[projects: ...]`, a page footer) is marked with `\| `. The sources in `_meta` come from what the tools read, never from the text | [What the agent gets](tools.md#what-the-agent-gets) |
| A commit to an indexed repository that tries to run on the KI server | The build reads the route files and does not run the app (`KI_ROUTES=artisan` is your choice). git runs with settings that ignore a committed repository-shaped folder | [Security](security.md#who-can-see-what) |
| A changed Docker image | Images are signed; the page shows how to check | [Supply chain](security.md#supply-chain) |
| An agent cannot tell a reviewed file from an unreviewed one | Each answer names its sources as data: project, branch, commit, and on request the last commit of each file, the state of its signature and whether the file on disk differs from that commit | [Provenance](tools.md#provenance-where-an-answer-came-from-as-data) |
| Later nobody can say what KI told the agent | With `KI_RECEIPT_KEY` every answer carries a keyed receipt that the key's owner can check | [Receipt](tools.md#receipt-prove-later-what-ki-answered) |
| A failed call looks like "nothing there" | A call that found nothing, a bad request, a fault and a timeout are four different ends, as data | [How a call ended](tools.md#how-a-call-ended) |
| One user copies a whole project line by line | A daily quota of code lines and an alert on many files in an hour. These slow a person down; they do not stop one who has the right to read | [Who can see what](security.md#who-can-see-what) |

## What KI does not do

Your security team should read this list next to the one above.

1. **KI does not check that the content is true or safe.** It returns what is in your repositories and
   documents. A wrong document comes back wrong. A comment written to steer an agent comes back as it was
   written. KI removes invisible characters and marks forged server lines, but it does not read the visible
   text for prompt injection and does not rate trust. It gives the facts (which project,
   which commit, signed or not, changed on disk or not) and leaves the decision to you or to a gateway in
   front of the agent.
2. **The author of a commit is a claim.** Anyone can type any name into a commit. Treat the name as checked only
   when `signature` is `good`.
3. **A receipt is not a signature for outsiders.** It is a MAC with one secret key. It shows the owner of the
   key that an answer is the one their server gave. Whoever holds the key can make a receipt, so it proves
   nothing to a third party, and it does not show that the model read or used the answer.
4. **KI does not control what the agent does next.** The agent sends what it read to its model provider. That
   traffic is the agent's, under your contract with the provider.
5. **KI does not encrypt.** No encryption of the database or the data folder, and plain HTTP on its ports. Use
   an encrypted disk and a TLS proxy.
6. **The index is confidential.** Names and paths say a lot about a product. Guard the database like the code.
7. **The index is a snapshot.** An answer describes the code as of the last build, not as of now. Ask for
   `provenance: "index"` to get the time of that build.
8. **The third-party tools in the image** (graphify, qmd, Postgres) are pinned by version, not audited by us.
9. **No promise against overload.** Limits on parallel jobs and on sign-ins keep a busy server alive. They are
   not a defence against a determined flood; put the server behind your network controls.

## If you find a hole

[SECURITY.md](https://github.com/xamresor/postgres-knowledge-index/blob/main/SECURITY.md) says how to report it.
