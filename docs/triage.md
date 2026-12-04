# Triage: errors and tickets without the code

The paid add-on `triage` (BSL 1.1, `addons/triage/`) answers two everyday questions of people and agents who
have no checkout of the code: a support person, a bug-triage agent, a contractor.

- **"Where did this error happen?"** `triage_error` takes a stack trace, an error text, a Sentry event, or a
  Sentry issue id or URL.
- **"What does this ticket touch?"** `triage_ticket` takes the text of a Jira or GitHub issue, or a Jira key.

Both read only what the KI already has: the code graph and the contract index (routes, their controllers and the
frontend code that calls them). They keep no new index and store nothing.

## Switch it on

```
ki addon install <package>/addons/triage     # in Docker: ki addon install /opt/ki/addons/triage
```

Then restart the KI server. Like every paid add-on it needs a license key or a personal-use declaration
([licenses](licenses.md)). It is installed like `co-change` and `api-breaking`, not switched by name: it brings
tools of its own, not a hook into a core tool.

## `triage_error`

Arguments: `text` (the trace, the error text or the JSON of a Sentry event) or `sentry` (an issue id or an
issue URL), and `limit` (routes listed, default 8).

It reads stack traces of PHP, Python, JavaScript and TypeScript (Chrome/Node and Firefox/Safari formats), Java
and Kotlin, C#, Go, Rust and Ruby, and Laravel log entries. Frames of libraries and of the runtime (`vendor/`,
`node_modules/`, `site-packages/`, the JDK, `System.*`, Rust `std`) are counted and skipped. At most 400 frames
are read, the ones nearest to the error: a Python traceback prints the failing frame last, so of a longer one
the last 400 are kept.

The answer, from the frame where the error was raised outwards:

```
Error: RuntimeException: stock is negative
Frames: 3 (2 mapped to the graph, 0 of your code not in the index, 1 of libraries or the runtime)

## Where it ran (innermost first; the first line is where it failed)
1. api:OrderService.run()  app/Services/OrderService.php:L8  <- /var/www/api/app/Services/OrderService.php:12  [file and line]
   domain: Orders
2. api:OrderController.store()  app/Http/OrderController.php:L20  <- /var/www/api/app/Http/OrderController.php:22 (calls OrderService.run)  [file and line]

## HTTP routes that lead there (2)
- POST /orders  -> OrderController@store  (the handler itself)
  called from: web src/orders.ts:L4
- GET /orders  -> OrderController@index  (OrderController.index() -> OrderController.store())
  called from: no frontend call site found

Next: graph_explain symbol="api:OrderService.run()"; graph_affected symbol="api:OrderService.run()"
```

- **Where it ran.** Each frame's file is matched by the longest end of its path that the graph knows, so a
  deploy path (`/var/www/api/releases/42/app/...`) finds `app/...`. Its line goes to the last method or class
  that starts at or above it. When the frame names its function, the name is checked: in brackets the answer says
  whether file, line and name agree. A frame without a file (a C# release build, Java `Unknown Source`) is found by
  its class and method name. When two projects have the same path, the project whose name is a folder of the
  frame's path wins; else the answer says the path is in several projects.
- **HTTP routes.** The routes whose handler is a mapped method, or calls one within four steps, with the chain
  of calls and the frontend files that call each route. A handler with a namespace
  (`App\Http\Admin\OrderController@store`) matches only its own class: the class file's path must repeat at
  least the last namespace folder (`.../Admin/OrderController.php`). An `OrderController` of another namespace
  is not it, even when it is the only one indexed; such a route is left out.
- **Frontend code calling into this.** Frontend files with an HTTP edge to the mapped code that the route list
  did not already name.
- **Changes together** (only when the `co-change` add-on is on): the files that usually change in the same
  commit as the file where the error was raised. When co-change does not answer within 5 seconds, the section
  is left out and the rest of the answer comes back. When co-change fails, even with `sys.exit()`, the section
  says so and the rest of the answer comes back.
- **Who to ask** (only when known): the `owner` or `owners` of a graph node, else the `CODEOWNERS` file of the
  repository when the code is on the server's disk. The file is looked for as GitHub does: `.github/CODEOWNERS`,
  then `CODEOWNERS` in the root, then `docs/CODEOWNERS` (then `.gitlab/CODEOWNERS`). The last rule that matches
  wins, as on GitHub and GitLab.
  Without owners the section is left out.

## `triage_ticket`

Arguments: `text` (the ticket's title and text) or `jira` (an issue key or a URL with one, e.g. `SHOP-123`),
and `limit` (candidates per list, default 8).

The answer lists, ranked, the **endpoints**, **controllers**, **tables** and **frontend screens** the ticket
likely touches, and the code it names. Each line says why it is there:

```
## Endpoints
1. POST /orders  -> OrderController@store  [api]  score 10.69: path POST /api/orders; words order
2. GET /orders  -> OrderController@index  [api]  score 6.69: path POST /api/orders; words order

## Tables
1. orders  score 2.19: words order; used near OrderController
```

How the score is made:

- A URL or path in the ticket (`GET https://shop.example.com/api/orders/5512/items`) matches routes directly.
  Numbers and ids in it count as parameters; a missing `api/` or version prefix is allowed. This counts most.
- A code name written in the ticket (`OrderService`, `order_items`, `App\Models\Order`) counts next.
- The other words are compared with the words of each route (its path, name, controller and method) and of each
  table and frontend file. A rare word counts more than a common one. Plurals match (`orders`, `order`).
  Common ticket words (`error`, `click`, `page`, `user`) are left out.
- Controllers add up the scores of their routes. Every handler form counts (`Class@method`, `Class#method`,
  `Class::method`, `module.Class.method`), so the routes of one class add up to one entry. A route's handler is
  matched to its own class, by the same namespace rule as above: two `OrderController`s in different namespaces
  of one project stay two entries, named by their full class name, and a handler whose class is not indexed
  stays unresolved instead of borrowing a namesake.
  A table that sits within three graph steps of a top controller gets a small extra. Frontend screens are the callers of the top endpoints, then frontend files whose name
  holds the ticket's words.

It reads English words and code names. A ticket written in another language matches only through its paths
and code names: ask `search` then, which matches by meaning.

## Access and source code

- **Projects.** Both tools work on the caller's view of the graph, cut by the core's own filter
  (`bin/access.py`): a frame in a project the caller may not see is listed as "not in the index", the same
  answer as for code that was never indexed. Routes and their callers come from the caller's projects only.
- **No source code.** The answers hold names, files and line numbers, never code. The one place where code
  could appear is the source line Sentry sends with each frame (`context_line`). It is shown only when the caller
  may read the source (`bin/code_guard.py`: a user's `source: false` or `KI_NO_SOURCE=1` hide it), and the lines
  shown count against the user's daily code quota.

## Sentry and Jira

| Variable | What |
|---|---|
| `KI_SENTRY_URL` | the Sentry server, e.g. `https://sentry.io` |
| `KI_SENTRY_ORG` | the Sentry organization (slug) of a bare `sentry:<project>` entry in `KI_TRIAGE_PROJECTS` |
| `KI_SENTRY_TOKEN` | an auth token that may read events, sent as a bearer token |
| `KI_JIRA_URL` | the Jira server, e.g. `https://acme.atlassian.net` |
| `KI_JIRA_TOKEN` | `email:api-token` (Jira Cloud, basic auth) or a personal access token (Data Center, bearer) |
| `KI_TRIAGE_PROJECTS` | which KI projects hold the code of each Sentry project (organization and slug) and Jira project (key), e.g. `sentry:acme/shop-web=web,api; jira:SHOP=api` |

`triage_error` with `sentry` reads `<KI_SENTRY_URL>/api/0/issues/<id>/events/latest/`. `triage_ticket` with
`jira` reads `<KI_JIRA_URL>/rest/api/2/issue/<key>` (summary, description, components, labels). From an issue
URL only the id or key is taken: the request always goes to the configured server, never to the host in the URL,
and a redirect to another scheme, host or port is refused, so the token does not travel. The URLs must be
`https://`; `http://` is accepted only for a server on the same machine (`localhost`, `127.0.0.1`, `::1`), on
purpose: it lets you run Sentry or Jira locally for development, and the token does not leave the machine. A
Sentry or Jira lookup has 15 seconds in all, body included. For a limited caller the Sentry lookup asks several
organizations and then reads the event: all of these requests share the same 15 seconds. Without the variables, paste the text.

**Who may fetch which issue.** The server's token reads every issue of Sentry or Jira, but a caller may be
limited to some KI projects. So:

- A caller who sees every project (a local caller, or a grant of all projects) may fetch any issue.
- A limited caller may fetch only through `KI_TRIAGE_PROJECTS`. The KI first reads which project the issue
  belongs to. In Sentry it asks `/api/0/organizations/<org>/issues/<id>/` for each organization whose entries
  map to the caller's projects; Sentry answers 404 for an issue of another organization, and an answer that
  names another organization is not used. In Jira it reads the issue's `project` field. When the issue's
  project maps to none of the caller's projects, the answer is the same as for an issue that does not exist.
  When it does, the frames or the ticket words are matched only in the mapped projects the caller may see.
- A Sentry entry names the organization: `sentry:acme/shop-web=web`. The same project slug can exist in two
  organizations, and the token may read both. A bare `sentry:shop-web` means the organization in
  `KI_SENTRY_ORG`; without that variable it is an error.
- Without `KI_TRIAGE_PROJECTS`, a limited caller gets a message to paste the text instead. Pasted text always
  works: the caller already has it.

## How well it works

Measured on 2026-12-03 on the graph of a real KI (several PHP, TypeScript and Python projects).

- **Real log.** The Laravel log of one indexed API held 3620 error entries, but only one distinct place in the
  project's own code (the rest failed inside libraries and test runs). For that one, the first answer was the
  right method (1 of 1).
- **Traces built from real methods.** 200 methods drawn at random (PHP, Python, TypeScript; three samples of
  60, 60 and 80, which may overlap). For
  each, a line inside its body was read from the source file on disk and wrapped in a trace of its language
  with a deploy path, library frames and a caller frame. The first answer was the right method for 200 of 200,
  with and without the function name in the frame. Read this number with care: the graph was built from the same
  files, so it shows that the parsing and the mapping work, not how they do on code that changed since the last
  `ki update`. Two problems found on the way were fixed: Python docstrings, which the graph keeps as `symbol`
  nodes that start inside a method, took the frame's line; and a path that two projects share went to the
  wrong one.
- **Routes.** 91 of those 200 frames led to at least one HTTP route; the others ran in jobs, commands,
  models or helpers that no route reaches within four steps.
- **Tickets.** Not measured with a score. On two hand-written tickets about one indexed API, the endpoint the
  ticket was about came first.
