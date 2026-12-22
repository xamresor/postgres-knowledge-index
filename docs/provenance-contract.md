# Provenance contract: `ki/provenance` version 1

> **Domain:** `provenance` · **Code:** `bin/ki_core.py` (`provenance`, `with_provenance`, `finish_result`) ·
> **Schema:** <https://knowledge-index.sereda.lv/schemas/ki-provenance-v1.schema.json>
> (`docs/public/schemas/ki-provenance-v1.schema.json`) ·
> **Tests:** `tests/test_provenance_contract.py`

A tool result of Knowledge Index (KI) carries `_meta["ki/provenance"]`: where the answer came from, as data.
This page says what a program may rely on in that field. It is written for a gateway or a firewall in front
of an AI agent that decides by rules, not by reading prose.

How to ask for the facts and what each tool reports is in [Tools: Provenance](tools.md#provenance-where-an-answer-came-from-as-data).
This page is the contract: where the two differ, this page wins and the other is a bug.

## Where the field is

```json
{"content": [{"type": "text", "text": "shop-api:app/Order.php:12: class Order"}],
 "isError": false,
 "_meta": {"ki/provenance": {"version": 1, "coverage": "complete",
                             "projects": [{"project": "shop-api", "channel": "git",
                                           "remote": "https://git.example.com/shop/api.git", "branch": "main",
                                           "commit": "1111111111111111111111111111111111111111"}],
                             "sources": [{"project": "shop-api", "path": "app/Order.php", "line": 12, "kind": "code"}]}}}
```

- It sits in `_meta` of the `CallToolResult` of `tools/call`, next to `ki/outcome` (how the call ended) and
  `ki/receipt` (a keyed receipt). It is not in `structuredContent`.
- No MCP client is documented to show `_meta` to the model. A gateway reads it on the wire. A call with the argument
  `provenance` also gets a short text block under its answer for the model; that block is not part of this
  contract.
- The key `ki/provenance` follows the MCP rule for `_meta` keys: an optional prefix of dot-separated labels
  and a slash, then a name. `ki` is a valid label (starts with a letter, ends with a letter or digit) and does
  not use the reserved `mcp` or `modelcontextprotocol` labels. `provenance` is a valid name.
- The field is absent when the answer names no project and no source, on an error answer (`isError: true`),
  and when building it failed: KI never fails an answer for its provenance. A later page without a kept
  report is the exception: it always carries the field, with `coverage: none`.

## Fields

Types are JSON types. "Always" means always present when `ki/provenance` is present. Absent and `null` differ:
only `sources[].project` and `sources[].line` are ever `null`; every other field is either there or absent.

| Field | Type | Present | Meaning |
|---|---|---|---|
| `version` | integer | always | `1`. Closed. Another number is another contract. |
| `coverage` | string | always | How far to rely on `sources`. Open: `complete`, `partial`, `code-sites`, `none`. See below. |
| `note` | string | with `coverage: none` | Plain text for a person. Not for rules. |
| `projects` | array | always | The projects the answer names, sorted by `project` (code point order), no duplicates. May be empty. |
| `projects[].project` | string | always | The project name as the server's config names it. |
| `projects[].channel` | string | when the server has a config block for the project | Open: `git` (the server clones a remote), `local` (folders on the server). Absent: KI knows the name only. |
| `projects[].remote` | string | with `channel: git` | The git remote without a login (`https://user:token@` is cut), query string or fragment (`?private_token=...` and `#...` are cut). Can be a path on the server or `git@host:repo`. |
| `projects[].branch` | string | with `channel: git`, when a branch is configured | The configured branch. Absent: the remote's default branch. |
| `projects[].commit` | string | when the last build recorded it | 40 to 64 lowercase hex. The commit the last good build indexed, not the commit of a file. A `local` project gets one only when its folder holds a file its repository tracks. |
| `sources` | array | always | The places the answer came from, at most 200. May be empty. See "Order and limits". |
| `sources[].project` | string or null | always | The project of the file. `null`: not known (several projects hold that path), or a doc of no project. |
| `sources[].path` | string | always | The path as the tools print it: inside the project for `code`, inside the docs for `doc`. |
| `sources[].line` | integer or null | always | The line the answer points at. For a range a tool read, its first line. `null`: the whole file. Read `0` as `null`. |
| `sources[].kind` | string | always | Open: `code` (a file in a code folder, also a data file such as `.yaml` or `.eml`), `doc` (a document of the docs index). |
| `sources[].collection` | string | with `kind: doc` and `project: null` | The docs collection of a doc of no project (the server's own docs). |
| `sources[].git` | object | with `provenance: git`, when the server holds a git checkout of the file | The last commit that changed the file, read at answer time. |
| `sources[].git.commit` | string | unless the file is `untracked` | 40 to 64 lowercase hex. |
| `sources[].git.date` | string | with `commit` | The author date, ISO 8601 with the author's offset: `2026-12-01T10:00:00+02:00`. Never `Z`. A claim, like the author. |
| `sources[].git.author` | string | with `commit`, for a caller with source access | The author name the commit claims. Unverified. Can be empty. |
| `sources[].git.author_email` | string | with `author` | The author e-mail the commit claims. Unverified. |
| `sources[].git.signature` | string | with `commit` | Closed: `good`, `good-untrusted`, `bad`, `expired`, `expired-key`, `revoked-key`, `cannot-check`, `none`. See below. |
| `sources[].git.signer` | string | with `good` and `good-untrusted`, for a caller with source access | Who signed, as git names it (a GnuPG user id, an SSH principal). Not unique. |
| `sources[].git.signer_fingerprint` | string | with `signer` | The key that signed (`%GF` of git): hex for GnuPG (the signing subkey when there is one), `SHA256:…` for SSH. Pin this. |
| `sources[].git.state` | string | when the file on disk is not its last commit | Open: `modified` (differs, staged or not), `untracked` (git never saw it; then `state` is the only field of `git`). Absent: as committed. |
| `sources[].blame` | object | with `provenance: blame`, for a source with a line the file has | The commit that last changed that line. |
| `sources[].blame.commit` | string | unless `committed` is there | As `git.commit`. |
| `sources[].blame.date` | string | usually with `commit` | As `git.date`. Absent when git gave no readable time. |
| `sources[].blame.author` | string | as `git.author` | As `git.author`. |
| `sources[].blame.author_email` | string | as `git.author_email` | As `git.author_email`. |
| `sources[].blame.signature` | string | with `commit` | As `git.signature`. |
| `sources[].blame.signer` | string | as `git.signer` | As `git.signer`. |
| `sources[].blame.signer_fingerprint` | string | as `git.signer_fingerprint` | As `git.signer_fingerprint`. |
| `sources[].blame.committed` | boolean | for a line in no commit yet | Always `false`; then it is the only field of `blame`. `blame` has no `state`. |
| `sources[].file` | object | with `provenance: file`, when the server holds the file | The file as the server holds it at answer time. |
| `sources[].file.size` | integer | always in `file` | Bytes. |
| `sources[].file.modified` | string | always in `file` | The file's modification time in UTC: `2026-12-01T08:00:00Z`. Whoever can write the file can set it. |
| `sources[].file.sha256` | string | for a file up to 8 MB, for a caller with source access | 64 lowercase hex: SHA-256 of the bytes on disk. |
| `sources_cut` | boolean | when there were more than 200 sources | Always `true`. The list is cut. |
| `files_cut` | boolean | when a limit left a source without its `git`, `blame` or `file` | Always `true`. Limits: 50 files, 30 blamed lines, 10 seconds an answer. |
| `index` | object | with `provenance: index`, and always with `file_info` | The index that answered. |
| `index.ki` | string | always in `index` | The KI version that answered. |
| `index.built` | string | when a good build is in the build history | `YYYY-MM-DD HH:MM:SS` in the local time of the build process, no zone. Do not compare it with the UTC times. |

`file_info` always answers as if the call asked `provenance: "all"`. Every other tool adds `git`, `blame`,
`file` and `index` only when the call asks for them. What the server does not have is left out, without an
error: a missing `git` can mean "not asked", "no checkout with history" (a git project without
`keep_repo = true`), "a hidden file" or "a limit" (`files_cut`).

### `coverage`

| Value | Meaning |
|---|---|
| `complete` | Every tool of the call reported what it read. Every source of the answer is in `sources`. |
| `partial` | Something in the answer was not reported (a plugin, an add-on tool, a search fallback). `sources` holds what was reported plus places read from the text, which can be quoted text. |
| `code-sites` | No report at all: only places read from the text. Only a direct library call of `ki_core.provenance` makes it; no KI server sends it. |
| `none` | A later page of a long answer whose cursor kept no report. `sources` is empty; `note` says why. |

### `signature`

`good`: git checked the signature with a key it trusts. `good-untrusted`: a valid signature by a key git does
not trust. `bad`: the signature does not match. `expired`: the signature expired. `expired-key`: the key
expired. `revoked-key`: the key was revoked. `cannot-check`: the commit is signed, but the server has no key to
check it with (also an SSH signature when the server has no list of allowed signers). `none`: the commit
carries no signature. Any state git adds later is sent as `cannot-check`, so this list stays closed.

### Order and limits

- `projects` is sorted by name. Every non-null `sources[].project` is in `projects`. A project the text only
  mentions as a word is not.
- `sources` has no order a consumer may rely on. Today it is the order the tools reported, then the order of
  the text. No two entries share `project`, `path`, `line` and `kind`. One file can appear several times
  with different lines.
- At most 200 sources (`sources_cut`). The text block for the model shows at most 30; `_meta` holds them all.
- Access: a caller gets the projects and sources of the projects it may see, and no other. A doc of no
  project goes only to a caller that may see every project.
- A caller without source access gets no `author`, `author_email`, `signer`, `signer_fingerprint` and no
  `sha256`. The commit, its date, `signature`, `state`, `committed`, `size` and `modified` stay.

## Stability rules

What `version: 1` promises:

- **No field is removed, renamed, retyped or given another meaning inside version 1.** That takes
  `version: 2`.
- **KI may add optional fields** at any level inside version 1. A consumer must ignore a field it does not
  know. The schema leaves every object open for this.
- **Closed enumerations** never change inside version 1: `version` (`1`), `signature`, `sources_cut`
  (`true`), `files_cut` (`true`), `blame.committed` (`false`).
- **Open enumerations** may get new values inside version 1: `coverage`, `channel`, `kind`, `state`. A
  consumer must treat an unknown value as the least trusted case: an unknown `coverage` as "the list is not
  the whole truth", an unknown `channel` or `kind` as untrusted, an unknown `state` as "the file is not the
  commit".
- A field that is absent today may be present tomorrow under the conditions this page names, and a new
  condition may make a field absent (a new limit, a new access rule). Rules must not assume a field is there
  unless this page says "always".
- Each new field or value is named on this page and in the schema first; a test fails otherwise.

**Two versions side by side (proposed, not built).** When version 2 comes, KI sends version 1 by default for
at least two minor releases and at least 90 days. A call asks for the new one with the argument
`provenance_version: 2`; a server owner can pin the default with the setting `KI_PROVENANCE_VERSION`. The
key stays `ki/provenance`; `version` says which one a result holds. CHANGELOG.md announces the end of a
version one release ahead.

## Rules for a consumer that fails closed

A ready checklist. Each line names the field and the value.

1. No `_meta`, or no `_meta["ki/provenance"]`: the answer is untrusted.
2. `version` other than `1`: you do not know this contract; untrusted.
3. `coverage` other than `complete`: `sources` is not the whole truth. With `partial` some entries may come
   from quoted text. With `none` nothing is listed: ask again without `cursor`.
4. `sources_cut: true`: the list is cut at 200; ask for less.
5. `files_cut: true`: some source lacks `git`, `blame` or `file`. Absent facts are "unknown", never "clean".
6. `sources[].project: null`: the place is not tied to one project; do not apply a per-project rule.
7. `projects[].channel` absent or not `git`: no remote, no review process is known.
8. `git.signature` other than `good`: `author` and `author_email` are claims. `good-untrusted` is a valid
   signature by a key nobody vouched for.
9. Pin `signer_fingerprint`, never `signer`: two keys can carry the same `signer` string. `good` without
   `signer_fingerprint` (a caller without source access) cannot be pinned: treat it as not verified.
10. `git.state` present (`modified`, `untracked`): the bytes on disk are not the commit. A `good` signature
    covers the commit, not the file you read.
11. `blame.committed: false`, or `blame.signature` other than `good`: the line that matters is not covered by a
    signature, even when `git.signature` of the file is `good`.
12. A later page (a call with `cursor`): its sources are those of the whole answer, not of that page. Pages
    of an answer made by an older server have `coverage: none`.
13. A source you expected and do not see may be in a project the caller may not see: the list is
    access-filtered, and "not there" looks the same as "not for you".
14. Pin a decision to `file.sha256`: an approval of one hash does not cover the file after it changes.

## What the contract does not say

- **No trust level.** KI reports facts. The reader decides.
- **Nothing about the content of a file.** A signed, committed file can still say anything.
- **`author` and `date` are not verified.** A commit carries whatever its writer typed.
- **Facts are read at answer time** from the server's checkout and stored nowhere. The same call later can
  give other facts.
- **The index can lag the code.** `projects[].commit` and `index.built` say how old the index is; the files
  behind `git` and `file` are read now.
- **A channel says nothing about where a file first came from.** A mail saved into a signed repository looks
  like any other signed file.

## Checking an answer was not changed in transit

With `KI_RECEIPT_KEY` set on the server, each result also carries `_meta["ki/receipt"]` with
`provenance_sha256` and an HMAC over the receipt ([Tools: Receipt](tools.md#receipt-prove-later-what-ki-answered)).
`bin/ki-receipt` checks a saved answer. To recompute `provenance_sha256` in another language:

1. Parse the JSON of `_meta["ki/provenance"]` into a value. Do not hash the bytes as received.
2. Write it in the canonical form:
   - objects: `{`, members joined by `,`, `}`; each member is the key string, `:`, the value;
     keys sorted by Unicode code point (all keys of version 1 are ASCII, so a byte sort gives the same order);
   - arrays: `[`, items joined by `,`, `]`, in their order;
   - no whitespace anywhere;
   - strings in double quotes; escape `"` as `\"`, `\` as `\\`, U+0008 as `\b`, U+000C as `\f`, U+000A as
     `\n`, U+000D as `\r`, U+0009 as `\t`, every other character below U+0020 as `\u00xx` with lowercase
     hex; every other character as itself (no `\u` escape for non-ASCII, `/`, U+007F or U+2028);
   - integers in plain decimal; `true`, `false`, `null`. Version 1 has no fractional numbers.
3. Encode the text as UTF-8 and take SHA-256, as lowercase hex.

In Python this is `json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)`.
The receipt's `mac` is HMAC-SHA256 with the server's key over the receipt without `mac`, in the same form.
A receipt convinces the holder of the key, not a third party.

## What a new tool must do to keep `coverage: complete`

A tool reports every file whose text or facts it puts into its answer, while it runs: call
`ki_core.note_source(project, path, line, kind="code")` for each code file (with `kind="doc"` and the
collection as `coll` for a document; `ki_core._note_doc(uri, line)` does it for a `qmd://` address and
`ki_core._note_hits(hits)` for a list of docs hits). Call `ki_core._ledger_gap()` when the answer holds text the
tool cannot attribute. Then add the tool's name to `ki_core.LEDGER_TOOLS`; a tool that answers from the index in
the row format of the graph tools may go into `ki_core.INDEX_TOOLS` and pass its answer through
`ki_core._note_index` instead. A tool in neither set makes every answer `partial`. A tool that runs work in
another thread runs it with `contextvars.copy_context().run`, or its reports are lost. Check it with a test
in `tests/test_provenance_ledger.py` and on a real index with `bench/provenance_eval.py`.

## Version history

| KI | Change to `ki/provenance` |
|---|---|
| 0.20.0 | Version 1 first sent: `version`, `coverage` (`complete`, `partial`, `code-sites`), `projects` (`project`, `channel`, `remote`, `branch`, `commit`), `sources` (`project`, `path`, `line`, `kind`), `sources_cut`; on request `git` (`commit`, `date`, `author`, `author_email`, `signature`, `signer`), `blame` (the same, or `committed`), `file` (`size`, `modified`, `sha256`), `index` (`ki`, `built`), `files_cut`. |
| 0.20.1 | `sources[].collection` for a doc of no project. |
| 0.20.2 | `git.state` (`modified`, `untracked`). |
| 0.21.0 | `coverage: none` and `note` for a later page without a kept report. |
| next release | `signer_fingerprint` in `git` and `blame`. `projects[].remote` also loses its query string and fragment. This page and the schema. |
