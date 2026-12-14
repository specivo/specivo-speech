# Hardening checklist

Added in 0.3.0. One list for a deployment you run for others, each item tied to the setting that
does it, the compose files that already do it, and the `specivo-speech doctor` check that tells
you whether it holds. Run the doctor in every container after each deployment and upgrade:

```sh
docker compose exec speech-api specivo-speech doctor --process api --strict
docker compose exec speech-media specivo-speech doctor --process media --strict
```

`doctor` exits 1 on a failure, and with `--strict` on a warning too. See
[The doctor command](doctor.md) for every check and exit code. The compose examples under
`deploy/` pass the checks of their container section; the items marked "yours" depend on your host
and network and are what the doctor catches when you change an example.

## The container

| Item | How the examples do it | Doctor check |
|---|---|---|
| Not root | The images run as uid 10005 | `user` |
| No new privileges | `security_opt: no-new-privileges:true` on every service | `no_new_privs` |
| No capabilities | `cap_drop: [ALL]` on every service | `capabilities` |
| Docker's default seccomp profile or stricter | Docker's default; never `seccomp:unconfined` | `seccomp_profile` |
| Read-only root | `read_only: true` on every service, each with a small private `/tmp`; uploads and job inputs go to scratch volumes ([Scratch space](blob-storage.md#scratch-space)). Only the GPU daemons (`gpu-vm`) keep a writable root: a read-only one is not tested with the NVIDIA runtime | `read_only_root` |
| No sockets mounted in | Never mount `docker.sock`, the PostgreSQL socket directory, or a directory that holds one (`/var/run`, the host's root) | `mounted_sockets` |
| Hard limits | `mem_limit` with `memswap_limit` equal, `cpus`, `pids_limit`, a raised OOM score (cpu-server) | none |
| A scratch folder only the worker can use | `SCRATCH_DIR` on a volume, mode `0700` | `scratch_dir` |

## The network

| Item | How the examples do it | Doctor check |
|---|---|---|
| The media worker reaches the database and nothing else | An internal network that holds only the database (and the S3 endpoint); its metrics network holds only it and Prometheus, never another service (it can read Prometheus's query API: keep the admin and lifecycle APIs off) | `network_reach` |
| Only the housekeeper has a way out | The `default` network is its alone; the daemons sit on internal networks | `egress_allow_cidrs` |
| TLS in front of the API and the realtime worker | Yours: a reverse proxy | none |
| The proxy's address is the only one trusted for `X-Forwarded-For` | `FORWARDED_ALLOW_IPS` set to it, never `*` | `forwarded_allow_ips` |
| The probe port (`METRICS_PORT`, 9400) is never published | No `ports:` entry for it; Prometheus joins each service's own internal metrics network (`metrics_<service>`), never a database network | none |
| TLS to PostgreSQL off the private network | `sslmode=verify-full` in `DATABASE_URL` (or libpq's `PGSSLMODE`, `verify-full` by default in `compose.pool.yml`); `PGBOUNCER_SERVER_TLS_SSLMODE=verify-full` for PgBouncer's link to a server on another host ([TLS](database.md#tls)) | `db_tls`, `db_server_tls`, `db_migration_tls` |
| TLS to the object store off the private network | An `https` endpoint | none |

## The media worker

| Item | Setting | Doctor check |
|---|---|---|
| Kernel 6.7 or later (6.12 for signal scoping) | host | `landlock` |
| Landlock and the seccomp filter required | `MEDIA_SANDBOX=required` (the default) | `sandbox_mode`, `landlock`, `seccomp_filter` |
| ffmpeg 7.1 or later | the image's | `ffmpeg_version` |
| Its own process, apart from the models | `WORKER_POOLS=media` and `WORKER_POOLS=inference` | none |

## The database

| Item | How | Doctor check |
|---|---|---|
| A role per process with data rights only | The one-off `migrate` / `speech-migrate` service runs `roles grant --create`; every other service uses its own role (`DB_ROLE_PREFIX`, `SPEECH_DB_PASSWORD_<ROLE>`) | `db_role` |
| The schema is current | `migrate` at every `up` | `schema` |
| Services never migrate | `MIGRATE_ON_START=false` | `migrate_on_start` |
| The tables' owner is not a superuser | The bundled PostgreSQL creates one on a new data directory ([The bundled server](database.md#the-bundled-server)); on your own server, a role with `LOGIN` and `CREATEROLE` that owns the database | `schema_owner` |
| Secrets are not shared | cpu-server blanks each secret, and its `_FILE` setting, in every service that does not hold it | `db_role` |
| No credentials in the database URL | `DATABASE_URL` without user or password (refused); the password in `DATABASE_PASSWORD` or a `DATABASE_PASSWORD_FILE` not readable by others | `db_url` |
| Stuck transactions end | `ALTER ROLE ... SET idle_in_transaction_session_timeout` for each role | `db_role_timeouts` |
| Behind a pooler: the mode declared, migrations direct | `DATABASE_POOLER`, `MIGRATION_DATABASE_URL` ([Poolers](database.md#poolers)) | `db_pooler`, `queue_listen`, `db_migration_path` |
| The pools fit the server | Pool sizes within `max_connections` or the pooler's limits ([Connection budget](database.md#connection-budget)) | `db_connections` |
| PgBouncer holds no password in clear | SCRAM verifiers in its `auth_file` from `roles grant --pgbouncer-userlist`, or `auth_query` ([PgBouncer authentication](database.md#pgbouncer-authentication)) | none |

In the cpu-server example one `.env` reaches every container, so each service blanks the secrets
it must not hold, and the `_FILE` setting of each (the `x-no-*` anchors of the compose file). Keep the owner's `DATABASE_PASSWORD` out of `.env`
where you can, and export it only for the `speech-migrate` run.

Every secret can come from a file instead of a variable, for example a compose secret:
[Secrets from files](settings.md#secrets-from-files).

## Configuration

| Item | Setting | Doctor check |
|---|---|---|
| Production mode | `ENVIRONMENT=production` (the default) | `environment` |
| Webhook secrets sealed | `SPEECH_SECRET_KEY` on the API and the housekeeper | `secret_key` |
| No interactive API docs | `API_DOCS_ENABLED=false` (the default is `true`) | `api_docs` |
| Models and overlay owned by the operator | uid 10005 or root, no group or other write | checked at start |
| Retention decided before data arrives | `RETENTION_*` | none |

## Data on the host

If you set [`SPEECH_DATA_DIR`](data-directory.md), the folder is as sensitive as the blob store:
recordings and transcripts sit in `blobs` as files. Give it to uid 10005 with no group or other
access (`chmod 0700` on the data directory itself is fine: the containers reach it as 10005),
encrypt the disk, and back it up as you would the database. `models` must not be writable by
group or others, or the workers refuse to start.

## What's next

- [Production checklist](production.md)
- [The doctor command](doctor.md)
- [The data directory](data-directory.md)
