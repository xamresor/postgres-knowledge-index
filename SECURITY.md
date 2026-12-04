# Security policy

Knowledge Index (KI) runs on your own servers. This file says which versions get security fixes and how to
report a vulnerability. How data moves, what is stored and the short answers to a security questionnaire are in
[docs/security.md](docs/security.md).

## Supported versions

KI is at `0.x`. Security fixes go into the latest minor release only. Upgrade to it to get a fix.

| Version | Security fixes |
|---|---|
| 0.18.x (latest) | yes |
| older than 0.18 | no |

The Docker image `ghcr.io/xamresor/postgres-knowledge-index` gets the fix in the next tagged release. The
`:latest` tag follows `main` and may get it earlier.

## Report a vulnerability

Please do not open a public issue for a vulnerability.

1. **GitHub private vulnerability reporting.** Open the repository's
   [Security tab](https://github.com/xamresor/postgres-knowledge-index/security) and choose
   "Report a vulnerability". Only the maintainers see the report.
   <!-- TODO(owner): switch on "Private vulnerability reporting" in the repository settings
        (Settings -> Code security). On 2026-12-03 it was off, so this button does not show yet. -->
2. **E-mail.** TODO(owner): a security contact address will be added here. Until then, use option 1.

Please include:

- the KI version (`ki --version`, or the status page of `/admin`) and how it runs (Docker, local install);
- what an attacker needs (network access, a user token, an admin session) and what they get;
- steps to reproduce, or a proof of concept;
- whether you want to be named in the release notes.

## What happens next

These are goals, not promises. KI is maintained by a small team (SIA Mariman, Latvia).

| Step | Goal |
|---|---|
| We confirm we got the report | within 3 working days |
| First assessment (do we agree, how severe) | within 10 working days |
| A fix for a high or critical issue | within 30 days |
| Public advisory | when the fix is released, or after 90 days, whichever comes first, unless we agree otherwise with you |

We publish a fixed issue as a GitHub security advisory and in [CHANGELOG.md](CHANGELOG.md), with a CVE where
one fits. There is no bug bounty.

## Scope

In scope: the code in this repository (the core, `contrib/`, `addons/`) and the Docker image built from it.

Out of scope, please report to them: graphify, qmd, Postgres, pgvector and the other third-party tools KI uses;
your own login and permission webhooks; and the sites `knowledge-index.sereda.lv` and `admin.sereda.lv` only as
far as a problem is not in this code (for those, the e-mail above, once it is there).
