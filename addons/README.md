# Knowledge Index add-ons

The add-ons in this folder are not under the core's AGPL-3.0. They are under the Business Source License 1.1
(`LICENSE` here): free for personal and non-commercial use; use in a company's work needs a commercial license,
issued to one named company or person. Each version turns into AGPL-3.0-or-later four years after its release.

- `co-change`: files that change together, from git history (`co_change`, `co_change_gaps`).
- `api-breaking`: response and request fields and routes a backend diff removes that a frontend still uses.
- `review`: `ki-review`, the review context of a branch as a pull-request comment.

Switch one on in `/admin` (Settings) or with `ki addon install /opt/ki/addons/<name>`, then restart the KI server.

## License check

A paid add-on says `BSL = True` in its `plugin.py`. It switches on, and loads at start, only with a valid license
key that covers it (env `KI_LICENSE`, or `ki license set <key>`, or the License box on the Settings page), or with a
declaration of personal, non-commercial use (`ki license personal "<name>"`). Without either, `ki addon on` and the
Settings switch refuse and say what to do. An expired key keeps the add-ons that are on running, shows a red notice
in `/admin` and refuses to switch on a new one. The key is checked offline (Ed25519), nothing is sent anywhere.
`review` is a command-line tool, not a plugin, and is not switched by the server. Keys and prices:
https://knowledge-index.sereda.lv/pricing. Details: `docs/licenses.md`.
