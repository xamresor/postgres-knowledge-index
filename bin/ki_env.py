"""The old environment names still work: a `KB_X` that is set, with `KI_X` not set, becomes `KI_X`.

The product was called `kb`; its variables were `KB_*`. They are `KI_*` now. Importing this module
(first, before anything reads the environment) copies every old name to the new one, so the code reads
only `KI_*` and an existing install, with its `KB_*` in a unit file, `.env` or a shell, keeps working.
When both are set, `KI_*` wins. Child processes inherit the result.

To be removed with the old names in the next major version.
"""
from __future__ import annotations

import os


def apply(environ=None) -> None:
    env = os.environ if environ is None else environ
    for name in [n for n in env if n.startswith("KB_")]:
        new = "KI_" + name[3:]
        if new not in env:
            env[new] = env[name]


def pg_configured() -> bool:
    """KI_DATABASE_URL names a database: the server state and the index live in Postgres. The one test of it
    (`pg.configured` is this function); it is here because importing bin/pg.py loads psycopg."""
    return bool(os.environ.get("KI_DATABASE_URL", "").strip())


apply()
