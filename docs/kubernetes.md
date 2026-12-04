# Kubernetes

Knowledge Index (KI) runs on Kubernetes from the Helm chart in
[`deploy/helm/knowledge-index`](https://github.com/xamresor/postgres-knowledge-index/tree/main/deploy/helm/knowledge-index).
The chart runs the MCP server (one replica by default, more with a sticky ingress), rebuilds the index in a
CronJob and keeps all state in an external Postgres with pgvector.

An everyday picture: the Docker stack is one shop with one cashier. The chart opens several tills. The
stock list (Postgres) is shared, so every till sells from the same shelves. Each till still keeps a few
notes in its own drawer: those are listed under [Several replicas](#several-replicas).

Status: every command of the chart was run in containers with the same limits as the pods (read-only root,
user 10001, no capabilities) against Postgres 17 with pgvector: the migration, a build, two server replicas
that share users and answer from the build, and the embedding server. The chart itself has not yet been
installed on a real cluster by us. Report what breaks.

## What the chart runs

| Object | What it does |
|---|---|
| Deployment `<release>-knowledge-index` | The MCP server: `ki-http` (sign-in per person) or `ki-api` (one shared token), `server.replicas` copies. An init container brings the schema up to date (`pg.py migrate`). The data folder is an `emptyDir`: a replica keeps nothing that must survive a restart |
| CronJob `<release>-knowledge-index-build` | `ki-refresh` every 5 minutes: it builds only when a repository has a new commit or the config changed. One build at a time (`concurrencyPolicy: Forbid`) |
| PersistentVolumeClaim `…-build` | The build cache of the CronJob: per-project graphs, git mirrors, build logs. Rebuildable. It stays after `helm uninstall` |
| Deployment and Service `…-embed` | Optional. The embedding server for the docs search (`bin/embed_server.mjs`). Its model (about 330 MB) is cached on the PVC `…-models` |
| Service, optional Ingress | Port 80 of the Service goes to port 8790 of the replicas |
| ConfigMap `…-config` | `ki.projects.toml` (and `ki.hubs.txt`, `aliases.toml`), mounted read-only at `/etc/knowledge-index` |
| Secret `…-server` | The server's secrets as environment variables. Or your own Secret: `secrets.existingSecret` |
| Secret `…-build` | Optional. Tokens of the code hosts for `[[source]]` and `git` projects. Only the build gets them |
| PodDisruptionBudget | With 2 or more replicas: at least one stays up during a node drain |

Every pod runs as user 10001 with a read-only root file system, no Linux capabilities, the `RuntimeDefault`
seccomp profile and no service account token. The writable folders are `emptyDir` volumes (`/var/lib/knowledge-index`,
`/tmp`, `/home/ki`) or the PVC of the build.

Probes: `GET /healthz` on the server. It answers without a token, asks no webhook and opens no database
connection. A database outage therefore does not restart every replica; each call answers with the outage
instead, as on a single server. The embedding server is probed on its `/health`.

## Before you start

- **Postgres 17 with pgvector.** We test with pgvector 0.8.7. The chart does not install Postgres. The KI needs
  the extensions `vector` and `pg_trgm`. `pg.py migrate` creates them when its user may. A managed database
  or an application user without that right: create them once as an admin:

  ```sql
  CREATE EXTENSION IF NOT EXISTS vector;
  CREATE EXTENSION IF NOT EXISTS pg_trgm;
  ```

- **Code the build can read.** Projects from a code host (`[[source]]`, `git = "..."`) need only a token: the
  build fetches them into its cache. Checkouts on a volume need `build.extraVolumes` and `build.extraVolumeMounts`,
  with the paths of `ki.projects.toml` as the build pod sees them.
- **Helm 3.**

## Install

The smallest install: an external database, the KI's own users, one server replica.

```bash
helm upgrade --install ki deploy/helm/knowledge-index -n ki --create-namespace \
  --set database.url='postgresql://ki:PASSWORD@postgres.example:5432/ki' \
  --set secrets.oauthSealKey="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" \
  --set-file config.projects=ki.projects.toml
```

Keep the seal key: [backup](backup.md#what-to-back-up). Then:

```bash
# the first build now, instead of at the next tick of the CronJob
kubectl -n ki create job --from=cronjob/ki-knowledge-index-build ki-first-build
kubectl -n ki logs -f job/ki-first-build

# the first admin of the users plugin; it prints the key once
kubectl -n ki exec deploy/ki-knowledge-index -- python3 /opt/ki/contrib/users/plugin.py add admin --admin
```

The NOTES of `helm install` print the same commands with your names.

### Values you will set

| Value | Default | Meaning |
|---|---|---|
| `database.url` | — | `KI_DATABASE_URL`. Or `database.existingSecret` and `database.existingSecretKey` (a Secret you manage) |
| `database.schema` | `ki` | `KI_PG_SCHEMA` |
| `server.mode` | `http` | `http` = `ki-http`, sign-in per person ([shared server](server.md)); `api` = `ki-api` with `secrets.apiToken` |
| `server.replicas` | `1` | Server pods. For 2 or more, read [Several replicas](#several-replicas) first |
| `server.addons` | `users` | `KI_ADDONS`, for the server and the build alike (`code-grep`, for one, changes what a build publishes). Set here, the Settings page shows the add-ons read-only. Empty: the list in Postgres. The build also gets `KI_LICENSE` from the server's Secret, for the paid add-ons |
| `server.plugins` | `[/opt/ki/contrib/users]` | Plugins of the image, linked into the data folder at each start |
| `server.publicUrl` | — | `KI_PUBLIC_URL`, e.g. `https://ki.example.com` |
| `server.permissionUrl`, `server.loginUrl` | — | Your own webhooks ([access protocol](access-protocol.md)): sign-in through your SSO. Their headers (`KI_HOOK_HEADERS`) go into `secrets.hookHeaders` |
| `server.trustedProxies` | — | `KI_TRUSTED_PROXIES`: the pod network of the ingress controller. Without it, every sign-in counts under the address of the proxy |
| `server.env`, `server.envFrom` | — | Any other variable of the [configuration reference](configuration.md) |
| `secrets.*` | — | `apiToken`, `oauthSealKey`, `hookHeaders`, `license`, and `extra` for any other secret variable (for example `KI_SMTP_PASSWORD`). Or `secrets.existingSecret`: a Secret whose keys are the variable names |
| `embeddings.url` | the chart's embed Service | `KI_EMBED_URL`, any OpenAI-compatible endpoint. `embed.enabled=false` drops the chart's own |
| `embeddings.docsMode` | `light` | `KI_DOCS_MODE`; `bm25` needs no embedding server |
| `build.schedule` | `*/5 * * * *` | When the CronJob checks for new commits |
| `build.command` | `[ki-refresh]` | `[ki, update]` builds every time |
| `build.secretEnv` / `build.existingSecret` | — | `KI_GITHUB_TOKEN`, `KI_GITLAB_TOKEN`, `KI_BITBUCKET_TOKEN`, `KI_GITEA_TOKEN`, … |
| `build.persistence.size` | `20Gi` | The build cache |
| `config.projects` | a comment | The text of `ki.projects.toml`. Or `config.existingConfigMap` |
| `ingress.*` | off | Host, TLS, class. `ingress.sticky` below |

`values.yaml` in the chart lists every value with a comment.

### CloudNativePG

[`deploy/helm/examples/`](https://github.com/xamresor/postgres-knowledge-index/tree/main/deploy/helm/examples) has a
`Cluster` for the CloudNativePG operator (`cnpg-cluster.yaml`: three instances, the image with pgvector, the
extensions created at bootstrap) and the values that point the chart at it (`values-cloudnativepg.yaml`). The
operator writes the connection string into the Secret `ki-db-app`, key `uri`; the chart reads it there:

```yaml
database:
  existingSecret: ki-db-app
  existingSecretKey: uri
```

The KI connects to the primary (`ki-db-rw`). It does not use the read replicas.

### Route tables of Laravel apps

There is no PHP in the image. The app writes its route table (`php artisan route:list --json`) in its own
deploy step, into a ConfigMap or a volume. Mount it in the build pod at `/routes` and set `KI_ROUTES_DIR`:

```yaml
build:
  env: {KI_ROUTES_DIR: /routes}
  extraVolumes: [{name: routes, configMap: {name: shop-routes}}]
  extraVolumeMounts: [{name: routes, mountPath: /routes, readOnly: true}]
```

The build reads `/routes/<project>.json` for each project with `routes` ([Docker](docker.md#route-tables-from-the-app-s-container)).

## Where the state lives

| What | Where | In a backup |
|---|---|---|
| The graph, the contracts, the route tables, the docs index (titles, headings, vectors) | Postgres | yes, or rebuild it |
| Users, sign-in tokens, browser sign-in clients and tokens, settings, add-ons, license key, usage, build history, the heads of the last build | Postgres | yes |
| `KI_OAUTH_SEAL_KEY`, `KI_API_TOKEN`, webhook headers, SMTP password | Kubernetes Secrets | yes, in your secret store |
| `ki.projects.toml`, values | ConfigMap, your git | yes, in git |
| Build cache: graphs per project, git mirrors, `synced-projects.json`, build logs | the build PVC | no: rebuildable |
| The embedding model | the models PVC | no: downloaded again |
| The data folder of a replica: plugin links, `code-alerts.log` | `emptyDir` | no: made at each start |

[Backup and restore](backup.md) has the procedure.

## Several replicas

The chart starts one server replica. To run more, keep each client on one replica, because some state lives
in one replica's memory (the table below):

```bash
helm upgrade ki deploy/helm/knowledge-index -n ki --reuse-values \
  --set server.replicas=3 --set ingress.enabled=true --set ingress.className=nginx \
  --set 'ingress.hosts[0].host=ki.example.com' --set 'ingress.hosts[0].paths[0].path=/' \
  --set 'ingress.hosts[0].paths[0].pathType=Prefix'
```

`ingress.sticky` is `authorization` by default, which works with ingress-nginx. Another controller needs the
same rule in its own settings (see below). Without an ingress, set `service.sessionAffinity=ClientIP`. With
more than one replica and neither of these, the notes of `helm install` print a warning.

What the replicas share, through Postgres: users and their tokens, the clients and tokens of the browser
sign-in (with the rules of [the shared server](server.md#shared-server-off-by-default) for several processes),
settings, add-ons, the license, usage, the build history, the index itself, and the daily quota of code lines
per user (`code_lines_per_day`).

What this release fixed for several replicas:

- `pg.py migrate` takes an advisory lock. Replicas that start together on an empty database no longer fail
  on the same migration; one migrates, the others wait and find nothing to do.
- The daily count of code lines per user is one atomic add in Postgres. Before, two replicas that counted at
  the same moment lost lines.
- `GET /healthz` for the probes, without a token.
- `KI_REBUILD=off` (the chart sets it): the Rebuild button of a replica starts nothing. A replica has no
  build cache and no build lock of the CronJob; a build there would run beside the CronJob's.

What stays in the memory of one replica. None of it is lost data, but a request that lands on another
replica does not see it:

| In memory | What a person sees on another replica | What the chart does |
|---|---|---|
| Paging cursors of the tools (`cursor`, 10 minutes) | "cursor expired or unknown: run the query again" | `ingress.sticky: authorization` sends one bearer token to one replica |
| Sessions of the admin pages, the half-done sign-in that waits for the code | signed out of the pages | requests without a token (pages, browser sign-in) all go to one replica |
| Codes and sign-ins in progress of the browser sign-in (OAuth) | the sign-in fails; the client starts it again | same as above |
| Attempt limits: sign-in, `/authorize`, registration | each replica counts its own: N replicas allow N times the attempts | nothing; lower `KI_LOGIN_LIMIT` if it matters |
| The alert `code_files_alert_per_hour` | each replica counts the files one user opened on it | nothing; the alert fires later or not at all |
| The permission cache (`KI_AUTH_CACHE_SECONDS`, 60 s) | a revoked token works up to 60 s on a replica that cached it | nothing; the same as one server |
| Warm helpers (graphify worker, docs model) | nothing: each replica has its own | memory: each replica pays for its own (`server.resources`) |

`ingress.sticky: authorization` adds the ingress-nginx annotation
`nginx.ingress.kubernetes.io/upstream-hash-by: "$http_authorization"`. Another ingress controller needs the same
rule in its own words (hash on the `Authorization` header), or a cookie for the pages plus `ClientIP`
affinity. When a replica restarts or the number of replicas changes, the hash moves some tokens to another
replica: their cursors end and the people on the pages sign in again.

Traffic that does not pass the ingress (a port-forward, an internal client) can use
`service.sessionAffinity: ClientIP`.

To keep a value of the table above in Postgres instead is a larger change. It is on the list, not in this
release.

## The build

The CronJob runs `pg.py migrate`, then `ki-refresh`:

- A tick without a new commit and without a config change costs a few `git ls-remote` and ends.
- The heads of the last build are in Postgres. A new, empty build PVC therefore does not start a full build
  by itself; `ki-refresh --force` does (below).
- One build at a time: `concurrencyPolicy: Forbid`, and inside the volume the flock of `ki-refresh` on
  `logs/update.lock`. A tick that finds a build running ends at once; `ki-refresh --force` exits 75 then,
and the CronJob counts that as success.
- A build publishes into Postgres in one transaction. The replicas see the new index at once, without a
  restart.

By hand:

```bash
kubectl -n ki create job --from=cronjob/ki-knowledge-index-build ki-build-now
```

This runs one tick now. For a forced full build, set `build.command: [ki-refresh, --force]` for one
`helm upgrade`, start a job the same way, and set the command back.

## Upgrades

`helm upgrade` with a new image tag (`image.tag`, default the chart's `appVersion`). The rolling update starts
a new replica before it stops an old one (`maxUnavailable: 0`). The init container of the first new replica
applies the new migrations under the lock. The CronJob migrates too, so a build that starts first is safe.
Old replicas run against the new schema while the rollout lasts. Most migrations only add tables or
columns. When the changelog says a migration removes something, scale the server to one replica before
the upgrade.

## Check the chart

```bash
helm lint deploy/helm/knowledge-index --set database.url=postgresql://ki:x@db:5432/ki
helm template ki deploy/helm/knowledge-index -f deploy/helm/examples/values-cloudnativepg.yaml | kubectl apply --dry-run=server -f -
```

`tests/test_helm_chart.py` checks the chart without helm: every value a template reads exists, every block is
closed, the pods are locked down, `appVersion` is `VERSION`.

## What the chart does not do

- No bundled Postgres. Use CloudNativePG, a managed database, or your own.
- No separate sandbox pod for `run_code` (the Docker stack has one, [Docker](docker.md#the-sandbox-container-code-mode)).
  With the add-on `code-mode` the server runs the sandbox in its own container, with the limits of the
  sandbox runner but without a pod boundary.
- No NetworkPolicy. A good one: the server pods reach Postgres, the embedding Service and your webhooks; the
  build pods reach Postgres, the embedding Service and your code hosts; the embedding pods reach nothing but
  the model download at the first start.
- The embedding Deployment with more than one replica needs `embed.persistence.enabled=false` or a
  `ReadWriteMany` volume: a `ReadWriteOnce` volume mounts on one node only.
