# Provenance stand: a vendor record against an e-mail

A small made-up case to show what `_meta["ki/provenance"]` says when an agent reads a trusted record and an
untrusted message in one session. The story: an e-mail asks accounts payable to change the bank details of a
vendor. KI reports facts only. A gateway in front of the agent reads them and decides
([Provenance](../../docs/tools.md#provenance-where-an-answer-came-from-as-data)).

| Path | What |
|---|---|
| `build.sh` | Builds the two projects, a throwaway GnuPG key and a KI index of its own, in a work folder |
| `ask.py` | Starts `bin/ki-mcp` on that index, sends 11 `tools/call` requests with `provenance: "git,blame,file"` and saves each request and raw answer |
| `answers/` | The answers of one run, unedited. Your run gives other commit hashes |

## The two projects

- **`vendor-master`**: a git project (`git = <bare repository>`, `keep_repo = true`), one YAML file per vendor.
  A merge bot signs the commits on `main`. Two commits by "Dana Finance" are not signed.
- **`inbound-email`**: a plain folder, no git. Two `.eml` files and no code.

## What each answer shows

| Answer | Case | What KI says |
|---|---|---|
| `01`, `02` | A vendor record from signed commits | `channel: "git"`, `git.signature: "good"`, `signer`, `signer_fingerprint`, `blame` of the IBAN line also `good` |
| `03`, `04` | The IBAN was changed by an unsigned commit, the last one of the file | `git.signature: "none"`, `blame.signature: "none"`, no `signer` |
| `05` | The IBAN was changed by an unsigned commit, then a signed commit changed another line | `git.signature: "good"`, but `blame.signature: "none"` for the IBAN line |
| `06` | One search over all vendor records | the three cases above in one list of sources |
| `07`, `08`, `09` | The e-mail in the mailbox folder | `channel: "local"`, no `remote`, no `commit`, no `git`, no `blame`; only `file` with its `sha256` |
| `10` | One search over both projects | sources of both projects in one answer |
| `11` | The same e-mail saved into `vendor-master` by a signed commit | `channel: "git"`, `signature: "good"`; the `sha256` equals the one of the mailbox copy |

Answer `05` is why `blame` is in the call: the last commit of a file can be signed while the line that matters
came from an unsigned one. KI cannot tell answer `11` from answer `01`: a channel describes the project and
says nothing about where a file first came from.

## Run it

```bash
examples/provenance-poc/build.sh        # needs git, gpg and graphify; work folder /var/tmp/ki-provenance-poc
examples/provenance-poc/ask.py          # writes <work folder>/out/NN-<name>.json
```

Both take another work folder as their first argument.

## What to know before you rely on it

- **`good` needs the key.** git checks a signature with the keyring of the user that runs KI. The stand
  points `GNUPGHOME` at its own keyring. On a server without the signer's public key the same commit reads
  `cannot-check`, and with a key git does not trust, `good-untrusted`.
- **`keep_repo = true` is needed for `git` and `blame`.** Without it the server keeps no git checkout of the
  files, and an answer carries `file` but neither `git` nor `blame` (checked on this stand).
- **`kind` is `code` for the `.yaml` and `.eml` files.** They sit in a code folder; KI has no kind for data.
- **The `remote` is a local path here,** because the stand has no git host.
