# Contributing

Thank you for helping. A short guide:

1. **Open an issue first** for anything larger than a small fix, so we agree on the change before you write it.
2. **Tests.** Run `make test` (`python3 -m unittest discover -s tests`); the Postgres tests run when
   `KI_DATABASE_URL` points to a Postgres with pgvector, and are skipped otherwise. A bug fix starts with a test that fails without it.
3. **The core is an index, nothing more (a hard rule since 2026-11-28).** The core may store only what
   describes where things are and what the project is about: the graph (nodes, edges, paths, line numbers),
   vectors, titles and headings, descriptive JSON. No one may rebuild the project from what the core stores.
   Anything that holds the text itself (code text, document text, word positions that rebuild a text) is an
   add-on, off by default. A change that makes the core keep text is a bug, not a feature; the test
   `tests/test_core_is_index.py` must stay green. When in doubt, it goes into an add-on.
4. **Sign the CLA once.** On your first pull request a check asks you to read the [Contributor License
   Agreement](CLA.md) and to sign it with a comment:

   > I have read and agree to the Knowledge Index on Postgres CLA version 1.2 dated 2026-11-30.

   Why: the core is AGPL and eight add-ons in `addons/` are licensed for company use under the Business Source License; the CLA lets the project keep
   doing both with your code. You keep the copyright. If you contribute as part of your job, check that your
   employer agrees (section 5 of the CLA). What is recorded when you sign: [PRIVACY.md](PRIVACY.md).
