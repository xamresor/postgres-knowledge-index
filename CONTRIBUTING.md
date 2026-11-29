# Contributing

Thank you for helping. A short guide:

1. **Open an issue first** for anything larger than a small fix, so we agree on the change before you write it.
2. **Tests.** Run `make test` (`python3 -m unittest discover -s tests`); the Postgres tests run when
   `KI_DATABASE_URL` points to a Postgres with pgvector, and are skipped otherwise. A bug fix starts with a test that fails without it.
3. **The core is an index only.** The core keeps the graph, the contracts and the vectors of the docs, never the
   text of the code. Anything that stores or returns code text goes into an add-on, off by default. Read
   `CLAUDE.md` before changing what the index stores.
4. **Sign the CLA once.** On your first pull request a check asks you to read the [Contributor License
   Agreement](CLA.md) and to sign it with a comment:

   > I have read and agree to the Knowledge Index on Postgres CLA version 1.0 dated 2026-11-29.

   Why: the core is AGPL and three add-ons (`co-change`, `api-breaking`, `review`) are licensed for company use under the Business Source License; the CLA lets the project keep
   doing both with your code. You keep the copyright. If you contribute as part of your job, check that your
   employer agrees (section 5 of the CLA). What is recorded when you sign: [PRIVACY.md](PRIVACY.md).
