# The doctor command

Added in 0.3.0. `specivo-speech doctor` checks one process's deployment against the hardening
checklist, from inside the process's container and with its settings:

```
docker compose run --rm --no-deps api specivo-speech doctor --process api
docker compose run --rm --no-deps media specivo-speech doctor --process media --strict
```

`--process` is `api` (the default), `daemon`, `media`, `realtime`, `housekeeper` or `local`
([below](#the-local-profile)). `--json` prints
one object per check; `--no-database` skips the database checks. Nothing printed holds a secret,
a connection string or a host name.

## Checks

Each is `pass`, `warn`, `fail` or `skip` (not applicable here, e.g. not Linux).

| Check | Processes | Fails when | Warns when |
|---|---|---|---|
| `environment` | all | | `ENVIRONMENT=development` |
| `forwarded_allow_ips` | api, realtime | `*`, or a network wider than /8 (IPv6: /7), with `PROXY_HEADERS` on | a public network is trusted, or a value is not an address |
| `secret_key` | api, housekeeper | | `SPEECH_SECRET_KEY` unset |
| `egress_allow_cidrs` | api, housekeeper | every address allowed | internal networks allowed |
| `api_docs` | api | | `API_DOCS_ENABLED=true` |
| `user` | all | runs as root | |
| `no_new_privs` | all | | `no-new-privileges` not set |
| `capabilities` | all | effective capabilities | the bounding set is not empty |
| `seccomp_profile` | all | | the container runs without a seccomp filter |
| `read_only_root` | all | | the root file system is writable |
| `mounted_sockets` | all | a Unix socket is mounted in, or a mounted directory holds one (looked for three levels down; sockets of the process's own user do not count, unless it is root; nor do those of the NVIDIA driver's services, `/run/nvidia-persistenced/socket` and `/run/nvidia-fabricmanager/socket`, which come with the card) | a mounted directory has more than 20,000 entries and none of the first 20,000 is a socket. Skipped outside a container |
| `network_reach` | all (shows interfaces and the default route) | | a media worker has a default route |
| `scratch_dir` | daemon, media | `SCRATCH_DIR` is world-writable | |
| `upload_spool` | api | `TMPDIR` is not a directory the process may write to (the API would not start) | less free room than one upload of `MAX_UPLOAD_BYTES` |
| `sandbox_mode` | daemon, media, realtime | `MEDIA_SANDBOX=off` | `best_effort` |
| `landlock` | daemon, media, realtime | ABI below 4 with `required` | ABI below 6; below 4 with `best_effort` |
| `seccomp_filter` | daemon, media, realtime | the launcher's self-test fails, with `required` | it fails, with `best_effort` |
| `ffmpeg_version` | daemon, media, realtime | `ffmpeg -version` fails | older than 7.1, or no version. The version is read by running `ffmpeg -version` through the media runner and its sandbox, as every tool run |
| `model_budget` | a worker of an inference pool, local | the catalogue or the models directory cannot be read, or a model of `WARM_MODELS` cannot be loaded | Added in 0.4.0. An installed model does not fit the worker's memory budget, so no job can use it ([An installed model is not offered](models.md#an-installed-model-is-not-offered)). It counts as the worker does at start and loads no model |
| `database` | all | cannot connect | |
| `schema` | all | not at this version's head | |
| `db_role` | all | a superuser; the process's role lacks a right | the schema owner; another role than the process's (a daemon's follows `WORKER_POOLS`: `speech_media` for the media pool alone, else `speech_worker`); more rights than the matrix |
| `schema_owner` | all | | the tables' owner is a superuser |
| `inference_pools` | API (PostgreSQL) | the worker rows cannot be read | Added in 0.4.0. A pool of `INFERENCE_POOLS` has no live worker (one marked `on_demand`: never had a worker, so its models are unknown); a live worker claims from a pool `INFERENCE_POOLS` does not name. With the default setting and no inference worker at all it passes and says so |
| `migrate_on_start` | api, daemon, media, housekeeper | `true` with a data role | `true` with the owner |
| `db_url` | all | `DATABASE_URL` unset, not PostgreSQL, or holding credentials (also `MIGRATION_DATABASE_URL`) | `options=` in `DATABASE_URL` behind a pooler: PgBouncer refuses it unless `ignore_startup_parameters` or `track_extra_parameters` lists it; use `ALTER ROLE ... SET` |
| `db_tls` | all | TLS not in use to a remote host; the client key (`sslkey`) cannot be read | `sslmode=disable` to a remote host; `verify-ca`, or a weaker mode than `verify-full`; a client key readable by others. A Unix socket, loopback and the bundled hosts `postgres` and `pgbouncer` pass. Behind a pooler this is the link to the pooler |
| `db_pooler` | all | transaction pooling detected without `DATABASE_POOLER=transaction` | `DATABASE_POOLER=transaction` but the connection kept its server process; the probe got no second connection in 15 s (pool exhausted?); `DATABASE_POOLER=none` while the URL's port differs from the server's (a pooler, or a port mapping) |
| `db_server_tls` | all, behind a pooler | | the pooler reaches PostgreSQL without TLS on an address other than loopback: set `PGBOUNCER_SERVER_TLS_SSLMODE=verify-full` unless it is the bundled server |
| `queue_listen` | daemon, media | LISTEN is on but a notification did not arrive (set `DATABASE_POOLER=transaction`) | |
| `db_connections` | all | | the process's peak (pool size + overflow, + 1 listener) is above the server's free connections or the role's connection limit |
| `db_migration_path` | all | `MIGRATION_DATABASE_URL` goes through a transaction pooler; `MIGRATE_ON_START=true` but the role does not own the schema over it | migrations would run through a transaction pooler (`MIGRATE_ON_START=true`, no `MIGRATION_DATABASE_URL`) |
| `db_migration_tls` | all, with `MIGRATION_DATABASE_URL` | as `db_tls`, for that URL | as `db_tls` |
| `service_leases` | housekeeper | | a run lease ran out without being given back (a run crashed or overran its time). Passes with who holds each lease and until when |
| `db_role_timeouts` | all | | `idle_in_transaction_session_timeout` is 0 for the role |

The connection checks are explained on [The database](database.md#what-doctor-checks).

### The local profile

Added in 0.4.0. `specivo-speech doctor --process local [--data-dir DIR]` checks
[the local profile](local-profile.md) with checks of its own, besides `user`, `sandbox_mode`,
`landlock`, `seccomp_filter`, `ffmpeg_version`, `model_budget` and `schema` from the table. It changes nothing and
can run while the service does. On macOS, which has no sandbox for the media tools,
`sandbox_mode` is a warning here and not a failure
([what that means](local-profile.md#transcribe-only-files-you-trust)).

| Check | Fails when |
|---|---|
| `data_dir`, `api_key_file`, `secret_key_file`, `database_file` | missing, owned by another user, open to others, or a symbolic link |
| `data_files` (`blobs`, `scratch`, `.env`, the database's own files) | one that exists is owned by another user, open to others, or a symbolic link |
| `sqlite_version` | (shows the version of the SQLite library) |
| `sqlite_journal` | the database does not use the write-ahead log (the directory is on a network file system) |
| `sqlite_foreign_keys` | foreign keys are not enforced, or a reference is broken |
| `sqlite_integrity` | `PRAGMA quick_check` finds damage |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | no check failed |
| 1 | a check failed; with `--strict` also a warning, or a skipped `landlock` or `seccomp_filter` |
| 2 | a usage error, or settings that do not validate |

## What's next

- [Production checklist](production.md)
- [The media sandbox](../security/media-sandbox.md)
- [Database roles](../security/database-roles.md)
- [The database](database.md)
