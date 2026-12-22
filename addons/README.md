# Knowledge Index add-ons

The add-ons in this folder are not under the core's AGPL-3.0. They are under the Business Source License 1.1
(`LICENSE` here, licensor SIA Mariman): free for personal and non-commercial use; use in a company's work needs a
commercial license, issued to one named company or person, per seat. Each version turns into AGPL-3.0-or-later
four years after its release.

- `scip`: precise `calls`, `references` and `implements` edges from SCIP indexes, at each `ki update`.
- `audit`: the Audit tab of the admin pages: sign-ins, admin actions, every tool call with user and argument; their
  export to a SIEM (syslog, HTTP, stdout; `docs/privacy-retention.md`).
- `metrics`: `GET /metrics` for Prometheus, Grafana or PMM.
- `datadict`: the meaning of each table from `datadict/<project>.toml`, in `search`, `graph_explain`, `problems`.
- `fast-routes`: `graph_routes` on rustworkx, 2-3x faster.
- `co-change`: files that change together, from git history (`co_change`, `co_change_gaps`).
- `api-breaking`: response and request fields and routes a backend diff removes that a frontend still uses.
- `review`: `ki-review`, the review context of a branch as a pull-request comment.
- `docs-cards`: an index card per document, filled once at build time by the owner's model from
  `cards/<project>.toml` (fields and a checklist, each value with its line and a quote checked against the text),
  and `docs_filter`, which lists every document whose card matches a filter. It keeps quotes of the documents;
  Postgres only. Examples: `docs-cards/examples/`.
- `triage`: a stack trace, error text or Sentry issue (`triage_error`) and a ticket text or Jira key
  (`triage_ticket`) mapped onto methods, routes, controllers, tables and frontend screens, for people and agents
  without the code (`docs/triage.md`).

The first five and `docs-cards` ship with the KI: the core finds them here (`bin/plugins.py`, SHIPPED) and switches them by name,
`ki addon install <name>` or the Settings page of `/admin`. The core keeps only generic hooks that they fill: a
build step on the graph, extra lines in an answer, an HTTP route, an admin tab, an audit event listener, an engine
for `graph_routes` (the list is in `bin/plugins.py`). Switch `co-change`, `api-breaking` or `triage` on with
`ki addon install /opt/ki/addons/<name>`, then restart the KI server.

## License check

A paid add-on says `BSL = True` in its `plugin.py`. It switches on, and loads, only with a valid license key that
covers it (env `KI_LICENSE`, or `ki license set <key>`, or the License box on the Settings page), or with a
declaration of personal, non-commercial use (`ki license personal "<name>"`, or `KI_LICENSE_PERSONAL`). Without
either, `ki addon on` and the Settings switch refuse and say what to do, and an add-on that is on does not load:
the server or the command says why in one line. An expired key keeps the add-ons that are on running, shows a red
notice in `/admin` and refuses to switch on a new one. The key is checked offline (Ed25519), nothing is sent
anywhere. `review` is a command-line tool, not a plugin, and is not switched by the server. Keys and prices
(EUR 15 per seat per month, or EUR 150 per seat per year; a free 30-day trial key): https://knowledge-index.sereda.lv/pricing.
Details: `docs/licenses.md`.
