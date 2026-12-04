# Backup and restore

What to keep so that a lost database, volume or cluster costs nothing but time, and how to bring it back.
It holds for the Docker stack ([Docker](docker.md)) and for Kubernetes ([Kubernetes](kubernetes.md)).

An everyday picture: the index is a library catalogue. The books (your repositories) live elsewhere, so a
lost catalogue can be written again from the shelves. The list of readers and their library cards cannot.
Back up the readers and the keys; the catalogue is a convenience that saves a rebuild.

## What to back up

| What | Where it lives | Why |
|---|---|---|
| The Postgres schema of the KI (`ki`, or `KI_PG_SCHEMA`) | Postgres | Users and their tokens (as SHA-256), the clients and tokens of the browser sign-in (sealed), settings, the add-ons that are on, the license key, usage, the build history and the heads of the last build. Also the index itself: graph, contracts, route tables, docs index. A restore serves at once, with no build |
| `KI_OAUTH_SEAL_KEY` | the environment: `.env`, a Kubernetes Secret | The second key of the seal of the browser sign-in tokens. Without the same key after a restore, every browser sign-in ends: people sign in again (their user tokens keep working). Keep it in your secret store, **not** next to the database dump: a dump without the key opens no token |
| `KI_API_TOKEN`, `KI_HOOK_HEADERS`, the SMTP password, code host tokens (`KI_GITHUB_TOKEN`, …), `KI_DB_PASSWORD` | the environment | The KI cannot make them again. Your secret store has them already, or should |
| `ki.projects.toml`, `ki.hubs.txt`, `aliases.toml`, the route tables you mount, the compose file or the Helm values | the config folder, your git | Which projects the KI reads and how it runs |
| Files in the data folder that the database does not hold: `smtp.env`, `ki-login.env`, `admins.txt` | `<data>` (Docker: the volume `ki-data`) | Only if you use them. In Kubernetes they are environment variables instead |

The state of the server is in Postgres since the Postgres backend. An install that ran before it kept the same
state in files of the data folder (`users.json`, `logs/oauth-tokens.json`, `logs/oauth-clients.json`,
`addons.json`, `settings.json`, `license.txt`, `logs/usage.sqlite`). `bin/pg_state.py import` copies them into
the database once ([configuration](configuration.md#the-shared-server-ki-http)). Back them up until that
import ran.

## What you can skip

All of this comes back by itself:

| What | Where | How it comes back |
|---|---|---|
| The build cache: graphs per project, git mirrors (`cache/`), `synced-projects.json`, `graphify-out/`, `map/`, `web/`, build logs | `<data>`, the build volume | A build. The index in Postgres stays valid meanwhile. The heads of the last build are in Postgres, so a new empty volume builds nothing until a repository changes; `ki update` (Docker) or a forced build job (Kubernetes) rebuilds everything at once |
| The embedding model | the volume `ki-models` / the models PVC | Downloaded at the first start of the embedding server (about 330 MB) |
| The data folder of a server replica in Kubernetes | `emptyDir` | Made at each start |

The index itself is rebuildable too: a database with only the state (no graph) gets its graph from the next
`ki update`. The dump of the whole schema is still the faster restore.

## How to back up

### pg_dump (a logical copy)

One file with the whole schema. Good for one server and for a nightly copy.

```bash
# Kubernetes, or any host with the Postgres client
pg_dump --format=custom --no-owner --schema=ki --file=ki-$(date +%F).dump "$KI_DATABASE_URL"

# the Docker stack
docker compose -f compose.postgres.yml exec -T db pg_dump -U ki --format=custom --no-owner --schema=ki ki > ki-$(date +%F).dump
```

The client must be the server's major version or newer (pg_dump 17 or 18 for Postgres 17). The dump does not stop
the KI: reads, writes and a running build go on (only a change of a table's structure, a migration, waits for
the dump to end). A build that publishes during the dump is in
the dump either whole or not at all (one transaction).

The extensions (`vector`, `pg_trgm`) live in the schema `public` and are not in a dump of `--schema=ki`. The
target database needs them; `pg.py migrate` creates them when its user may.

### pgBackRest or the operator (a physical copy with WAL)

For a team that needs a restore to a point in time, back up the whole Postgres cluster with WAL archiving:
[pgBackRest](https://pgbackrest.org), or the operator that runs the database. CloudNativePG does it with the
Barman Cloud plugin into S3, GCS or Azure; a restore is a new `Cluster` with `bootstrap.recovery`
([`deploy/helm/examples/cnpg-cluster.yaml`](https://github.com/xamresor/postgres-knowledge-index/tree/main/deploy/helm/examples)).
The KI needs nothing special for it: it is one database.

Keep a `pg_dump` beside it anyway. It is the copy you can restore into another server or a test schema.

## Restore

Tested by `make backup-test` (below) with the commands of steps 3 and 4.

1. **Stop the KI.** A running server or build connects, and a connect creates the schema when it is missing:
   a restore into that empty schema then collides.
   - Docker: `docker compose -f compose.postgres.yml stop ki refresh`
   - Kubernetes: `kubectl -n ki scale deploy/ki-knowledge-index --replicas=0` and
     `kubectl -n ki patch cronjob ki-knowledge-index-build -p '{"spec":{"suspend":true}}'`
2. **Have the extensions in the target database** (a new database or a new cluster):
   `CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pg_trgm;`
3. **Move the old schema away**, if there is one: `ALTER SCHEMA ki RENAME TO ki_broken;` (drop it after the
   check in step 7).
4. **Restore:**

   ```bash
   pg_restore --no-owner --exit-on-error --dbname="$KI_DATABASE_URL" ki-2026-12-03.dump
   ```

   The schema comes back under the name it had (`ki`). To serve it under another name, rename it after the
   restore and set `KI_PG_SCHEMA`.
5. **Put back the same secrets**, above all the same `KI_OAUTH_SEAL_KEY`.
6. **Start the KI.** The start applies the migrations that the dump lacks, so a dump of an older version
   is brought up to date (`pg.py migrate`). Docker: `docker compose -f compose.postgres.yml up -d`. Kubernetes:
   scale back up and set `suspend` to `false`.
7. **Check:** `curl http://<server>/healthz`; one tool call with a user token (for example `graph_explain` of a
   class you know); the status page of `/admin` (the last builds, the graph). A person signs in with the token
   they had.

## The test: `make backup-test`

`tests/test_pg_backup.py` runs this procedure against the database of `.env.pg`, in a schema of its own:

1. It publishes a small graph with contracts and adds server state: a user, a setting, a sign-in client, a
   counter, a build log line.
2. It asks five tools (`graph_explain`, `graph_affected`, `graph_path`, `contracts_search`, `repo_map`) and
   takes a fingerprint of every table: the row count, an md5 of the rows, the value of each sequence.
3. `pg_dump --format=custom --no-owner --schema=<schema>`.
4. It renames the schema away and checks that the tools now answer differently, so the last step cannot pass
   from a cache.
5. `pg_restore --no-owner --exit-on-error`, then the same five tools and the fingerprints: both must equal
   step 2.

```bash
set -a; . ./.env.pg; set +a
make backup-test
```

It needs `pg_dump` and `pg_restore` of the server's major version or newer (`KI_PG_DUMP`, `KI_PG_RESTORE`
name others) and graphify's interpreter. `make backup-test` fails when the test is skipped. The module is
part of `make test-all` too.
