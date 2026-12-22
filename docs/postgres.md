# Postgres mode

Knowledge Index (KI) keeps its whole index in one Postgres database with the pgvector extension. This is the only
way the product runs. You do not install Postgres yourself: `docker/compose.postgres.yml` starts it as the
service `db` ([Docker](docker.md)).

An everyday picture: the index is a library catalogue. The first version kept it as a pile of files on one desk.
Postgres keeps it in a cabinet that several people can open at once.

## What lives in the database

- The code graph: nodes, edges, paths and line numbers, per build.
- The docs index: titles, headings and vectors, for search by meaning and by keyword.
- Server state: users, sign-in tokens, usage counts and the list of add-ons.

The core is an index only. It does not store code text or document text. The add-ons `code-grep` and `docs-text`
are the only way the database may hold that text, and they are off by default ([tools](tools.md)).

## Vectors: exact by default

There is no index on the vectors. A search compares the question with every chunk of the projects it covers, so the
answer is exact and a small project beside a large one is found. Measured on a laptop: about 0.1 s for 20,000 chunks.

For a much larger index you can add an HNSW index yourself:

```sql
CREATE INDEX doc_chunks_hnsw ON doc_chunks USING hnsw (embedding vector_cosine_ops);
```

Know what it does to a project filter. Postgres takes the nearest chunks of all projects from the index first and
applies the filter after that, so a small project can get few hits or none. When KI finds such an index, it sets
`hnsw.iterative_scan = relaxed_order` for its vector searches (pgvector 0.8 or newer): the scan goes on until the
filter let enough chunks through. It stops after `hnsw.max_scan_tuples` chunks (20,000), so in a larger index a small
project can still miss hits; raise that setting in Postgres. With an older pgvector, leave the index out.

## How it runs

The schema comes from numbered migrations in `bin/pg_migrations/`. The `ki` container applies them on every start
(`pg.py migrate`). A build writes a new version of the index, and readers keep seeing the last finished one until it
is ready. All data is in the `ki-pgdata` volume; back it up with `pg_dump` ([Backup and restore](backup.md)). Several
server processes, for example Kubernetes replicas, share one database ([Kubernetes](kubernetes.md)).

## Why Postgres, not files

Our measurement showed that plain files were faster for one person on one machine. The product ships Postgres
anyway, because a team needs one shared index with per-person access, and because one install path is easier to
support than two.

The file-based prototype is in its own repository:
[github.com/xamresor/knowledge-index](https://github.com/xamresor/knowledge-index).
