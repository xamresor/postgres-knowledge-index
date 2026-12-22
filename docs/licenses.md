# Licenses and add-ons

The core of Knowledge Index is free software (AGPL-3.0-or-later). Four add-ons are part of it, because a company
needs them to work with the KI: `code-grep`, `docs-text`, `code-mode` and `tool-multicall`. They are free for
anyone, companies too, and need no key.

Ten add-ons are optional. Their code is in `addons/`, under the Business Source License 1.1 (`addons/LICENSE`).
They are free for personal and non-commercial use; a company that uses them in its work needs a license:

- `scip`: precise calls, references and implements edges from SCIP indexes.
- `audit`: the Audit tab of the admin pages: sign-ins, admin actions, every tool call.
- `metrics`: `GET /metrics` for Prometheus, Grafana or PMM.
- `datadict`: the meaning of each table, from a file per project.
- `fast-routes`: `graph_routes` on a Rust core, 2-3x faster.
- `co-change`: files that change together, from git history.
- `api-breaking`: fields and routes a backend diff removes that a frontend still uses.
- `triage`: a stack trace, a Sentry issue or a ticket mapped to methods, routes and screens, without the code.
- `review`: the `ki-review` command.
- `docs-cards`: an index card per document, filled by your own model from your schema, with a filter over the
  cards and a pass over every document for a topic the schema does not name.

The licenses are given by SIA Mariman, registration no. 40203317803, Latgales iela 315-31, Rīga, Latvia. Payment
is not open yet.

## Who needs a key

- **Personal and non-commercial use is free.** Say so once: `ki license personal "Your Name"`, or the button on the
  Settings page, or `KI_LICENSE_PERSONAL="Your Name"` in the environment (for a setup configured only by
  environment, such as Docker). This is a statement by you; nothing checks it.
- **Work in a company needs a key** for one named holder (a company or a person). The price is EUR 15 per seat per month, or EUR 150 per seat per year when you pay for a year,
  VAT not included. A seat is one person who uses the KI in
  the holder's work, directly or through their agent. One license covers all paid add-ons, also the ones released
  while it runs. Keys and prices: [pricing](pricing.md).
- **It is a subscription, monthly or yearly.** It renews by itself each month or each year until you cancel. You can cancel any time; the key
  then works to the end of the paid period. You can add seats during the paid period: Paddle charges the difference.
- **A free trial key** covers all paid add-ons for 30 days, to try them in a company.
- **What you buy is a permission** to use the paid add-ons in that holder's work while the subscription runs. A full
  refund of the first payment is possible within 14 days. [Terms](terms.md), [refund policy](refunds.md),
  [privacy](privacy.md).

## Use a key

Paste it on the Settings page of `/admin` (License box), or run `ki license set <key>`, or set `KI_LICENSE`
(it wins over a stored key). `ki license show`, `ki addon list` and the License box show the holder, the add-ons,
the seats, whether it is a trial key, and the expiry date.

After each payment (the first one, each renewal, a change of the number of seats) you get a new key by email. Set
it the same way; it replaces the old one. A subscription key is valid to the end of the paid period plus 14 days
of grace. In the last 14 days of a key, `/admin` and `ki license show` say:
`the key ends on <date>: set the new key from the renewal email`.

The key is a line `KI1.<payload>.<signature>`. The server checks the signature offline with the public key built
into `bin/license.py`. Nothing is sent anywhere, also not to count seats. The payload names the holder, the
add-ons, the number of seats, the expiry date and, for a trial key, `trial`. A key without a number of seats
counts as unlimited.

Seats are not switched off by the KI. When the users store of the server (the users plugin) holds more active users
than the key has seats, `/admin` and `ki license show` say so in one line. Then add seats.

Stored where the server keeps its settings: the `settings` table with Postgres (`license`, `license_personal`),
else `license.txt` in the data folder.

## What happens without a key

- `ki addon on <name>` and the Settings switch refuse, and say what to do.
- An add-on that is already on does not load at start, and the server or the command writes one line: why, and
  what to do.
- After a key **expires**, add-ons that are on keep running, `/admin` shows a red notice and
  `ki addon list` says `[license expired]`, but a new add-on cannot be switched on until you renew. Running on
  does not extend the licence: after expiry, stop the use that needs it or renew.
- A version whose BSL Change Date has passed is under AGPL-3.0-or-later and needs no key.

## Upgrading from 0.16

`scip`, `audit`, `metrics`, `datadict` and `fast-routes` were free AGPL add-ons up to 0.16. From this version
their code is in `addons/` under the BSL. An install that has one of them on keeps it on:

- with a personal-use declaration it works as before;
- in a company without a key the add-on does not load, and the server or the command says so in one line. Take a
  trial key or a license, or switch the add-on off (`ki addon off <name>`). The old switch `KI_METRICS=on` now
  means "the `metrics` add-on is on", with the same rule.

## Feedback

The Feedback page of `/admin` sends a message to the author. The server posts the text, an optional contact and the
KI version to `https://admin.sereda.lv/ki/feedback`, nothing else: no code, no queries. Set `KI_FEEDBACK_URL` to
another address, or to `off` to hide the page. See [configuration](configuration.md).
