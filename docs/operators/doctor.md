# The doctor command

Added in 0.3.0. `specivo-speech doctor` checks one process's deployment against the hardening
checklist, from inside the process's container and with its settings:

```
docker compose run --rm --no-deps api specivo-speech doctor --process api
docker compose run --rm --no-deps media specivo-speech doctor --process media --strict
```

`--process` is `api` (the default), `daemon`, `media`, `realtime` or `housekeeper`. `--json` prints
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
| `mounted_sockets` | all | a Unix socket is mounted in | |
| `network_reach` | all (shows interfaces and the default route) | | a media worker has a default route |
| `scratch_dir` | daemon, media | `SCRATCH_DIR` is world-writable | |
| `sandbox_mode` | daemon, media, realtime | `MEDIA_SANDBOX=off` | `best_effort` |
| `landlock` | daemon, media, realtime | ABI below 4 with `required` | ABI below 6; below 4 with `best_effort` |
| `seccomp_filter` | daemon, media, realtime | the launcher's self-test fails, with `required` | it fails, with `best_effort` |
| `ffmpeg_version` | daemon, media, realtime | `ffmpeg -version` fails | older than 7.1, or no version. The version is read by running `ffmpeg -version` through the media runner and its sandbox, as every tool run |
| `database` | all | cannot connect | |
| `schema` | all | not at this version's head | |
| `db_role` | all | a superuser; the process's role lacks a right | the schema owner; another role than the process's; more rights than the matrix |
| `schema_owner` | all | | the tables' owner is a superuser |
| `migrate_on_start` | api, daemon, media, housekeeper | `true` with a data role | `true` with the owner |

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
