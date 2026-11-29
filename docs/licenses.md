# Licenses and add-ons

The core of Knowledge Index is free software (AGPL-3.0-or-later). Three add-ons in `addons/` are paid for company
use, under the Business Source License 1.1 (`addons/LICENSE`):

- `co-change`: files that change together, from git history.
- `api-breaking`: fields and routes a backend diff removes that a frontend still uses.
- `review`: the `ki-review` command.

All other add-ons (`code-mode`, `tool-multicall`, `code-grep`, `docs-text`, `fast-routes`, `metrics`, `audit`,
`scip`, `datadict`) are part of the free AGPL core and need no key.

Payment is not open yet.

## Who needs a key

- **Personal and non-commercial use is free.** Say so once: `ki license personal "Your Name"`, or the button on the
  Settings page. This is a statement by you; nothing checks it.
- **Work in a company needs a paid key** for one named holder. One add-on costs EUR 20 a year, all add-ons EUR 50 a
  year, VAT not included. Keys and prices: [pricing](pricing.md).
- **What you buy is a permission** to use the add-ons in that holder's work for one year. A full refund is possible
  within 14 days. [Terms](terms.md), [refund policy](refunds.md), [privacy](privacy.md).

## Use a key

Paste it on the Settings page of `/admin` (License box), or run `ki license set <key>`, or set `KI_LICENSE`
(it wins over a stored key). `ki license show` prints the holder, the add-ons and the expiry date.

The key is a line `KI1.<payload>.<signature>`. The server checks the signature offline with the public key built
into `bin/license.py`. Nothing is sent anywhere. A key is valid until its expiry date, and covers either every
add-on or the ones it lists.

Stored where the server keeps its settings: the `settings` table with Postgres (`license`, `license_personal`),
else `license.txt` in the data folder.

## What happens without a key

- `ki addon on <name>` and the Settings switch refuse, and say what to do.
- An add-on that is already on does not load at start, and the server writes one line to its log.
- After a key **expires**, add-ons that are on keep running, `/admin` shows a red notice and
  `ki addon list` says `[license expired]`, but a new add-on cannot be switched on until you renew. Running on
  does not extend the licence: after expiry, stop the use that needs it or renew.
- A version whose BSL Change Date has passed is under AGPL-3.0-or-later and needs no key.

## Feedback

The Feedback page of `/admin` sends a message to the author. The server posts the text, an optional contact and the
KI version to `https://admin.sereda.lv/ki/feedback`, nothing else: no code, no queries. Set `KI_FEEDBACK_URL` to
another address, or to `off` to hide the page. See [configuration](configuration.md).
