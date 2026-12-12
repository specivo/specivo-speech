# The local profile

Added in 0.4.0. `specivo-speech local` runs the whole service in one process on your own
computer: the API with `POST /v1/recognize`, an inference worker, a media worker and the
housekeeper. It needs no database server and no containers: the data is a SQLite file and
folders in one directory. It is for one person, and it answers only on `127.0.0.1`.

For several users, a network or more than one machine, run the server processes instead
([Deployment profiles](deployment-profiles.md)).

## Start it

You need Linux or macOS, Python 3.13, [uv](https://docs.astral.sh/uv/) and ffmpeg on the `PATH`.
From a checkout:

```sh
uv sync --frozen --extra server --extra local --extra daemon-cpu
uv run specivo-speech models install whisper-small wav2vec2-base-960h-en
uv run specivo-speech local
```

When it is ready it prints its address and the path of the key file (never the key):

```
Specivo Speech: http://127.0.0.1:8000
API key: in /home/me/.local/share/specivo-speech/api-key
```

Use it with that key:

```sh
KEY=$(cat ~/.local/share/specivo-speech/api-key)
curl -s -H "Authorization: Bearer $KEY" -F file=@meeting.m4a \
  -F 'options={"language": "en"};type=application/json' http://127.0.0.1:8000/v1/transcriptions
curl -s -H "Authorization: Bearer $KEY" -H 'Content-Type: audio/wav' \
  --data-binary @phrase.wav 'http://127.0.0.1:8000/v1/recognize?language=en'
```

Ctrl+C or SIGTERM stops it: the running job gets `WORKER_SHUTDOWN_GRACE_SECS` to finish, else it
goes back to the queue and runs again at the next start. A second signal does not wait. A job cut
off by a crash or a power loss also runs again at the next start.

| Option | Default | |
|---|---|---|
| `--data-dir DIR` | `$XDG_DATA_HOME/specivo-speech`, else `~/.local/share/specivo-speech` | Where everything is kept |
| `--port PORT` | `8000` | The port to listen on |
| `--host HOST` | `127.0.0.1` | No other address is accepted |
| `--rotate-key` | | Replace the API key, revoke the old one and exit. Stop the service first |
| `remote ...` | | Run a [remote engines](#remote-engines) command on this data directory and exit |

It exits with code 0 after a signal, 1 when a worker or the server failed, and 2 when a setting,
the data directory or the port is refused.

## The data directory

| Path | What it is |
|---|---|
| `speech.db` (`speech.db-wal`, `speech.db-shm`) | The SQLite database: jobs, transcripts' records, usage, the audit log |
| `blobs/` | Uploaded files, transcripts and conversion results |
| `models/` | The installed models (unless `MODELS_DIR` names another directory) |
| `scratch/` | Temporary audio of the running jobs |
| `api-key` | The API key and a newline |
| `secret-key` | The key that seals secrets stored in the database (`SPEECH_SECRET_KEY`) |
| `lock` | Held by the running process: a second `specivo-speech local` on the same directory is refused |

The directory has mode `0700` and the files `0600`. The service refuses to start when the
directory, `api-key` or `secret-key` belongs to another user, is open to others, or (a file) is a symbolic
link, and says which `chmod` closes it. A directory that holds only models is closed
at the first start.

Keep it on a local disk: SQLite's write-ahead log does not work on a network file system.

With a directory of your own, `models install` needs to know it:
`MODELS_DIR=DIR/models specivo-speech models install ...`.

## The key

The first start makes the key and stores it in `api-key`. It belongs to the tenant `local`, has
every scope (`recognize`, `read`, `batch`, `webhooks`, `admin`, and `operator` for
`/v1/admin/status` and `/metrics`) and works only from this computer: a request that came through
a proxy (it has a forwarding header) is refused. There is no mode without a key, because any
program or user on the computer could otherwise read your transcripts.

The file decides which key works. It stays the same across restarts, and if you delete `speech.db` the
key is stored again in the new database. `specivo-speech local --rotate-key` writes a new one and
revokes the old one.

Do not delete `secret-key` while vendor credentials are stored: they cannot be opened without it.

## What is different from a server

| | In the local profile |
|---|---|
| `POST /v1/recognize` | On the same address as the rest of the API. It uses the same loaded models as the batch jobs |
| Webhooks | Off: creating an endpoint answers `503 webhooks_unavailable`. Poll `GET /v1/jobs/{id}` |
| Fetch by URL | Off |
| Metrics port | Off (`METRICS_PORT`); `GET /metrics` works with the key |
| Remote engines | Off by default ([below](#remote-engines)) |
| Quotas | None by default |
| Tenants, more keys, database roles | None: the commands `tenants`, `keys`, `roles` and `migrate` work on PostgreSQL only |
| Schema migrations | Applied at every start |
| Retention | As on a server ([Retention and deletion](retention.md)): by default a source is deleted after 24 hours and a transcript after 30 days |

### Recognize and the models

Without `REALTIME_MODELS`, recognize offers every installed model that has the capability
`recognize`. A model loads with its first call, which can take longer than the call's deadline
(`504 deadline_exceeded`; the model goes on loading, so retry). With `REALTIME_MODELS` the models
named there are the only ones; they load at start, are warmed up (until then `503 not_ready`)
and stay loaded. A model installed while the service runs is offered to recognize after a restart;
batch jobs use it at once. Without a suitable model recognize answers `503 not_ready`.

Batch jobs and recognize calls share the models and the memory budget
(`WORKER_MEMORY_BUDGET_MB`, by default 75 % of the computer's memory). A recognize call that
needs the same model as the running job waits for the batch in progress, not for the file. One that
needs another model loads it beside the job's; when there is no room it answers `503 busy`.

### Remote engines

Set `REMOTE_ENGINES_ENABLED=true` and follow [Remote engines](remote-engines.md#turning-it-on).
Put `local` (and `--data-dir DIR`, if you use one) before the `remote` commands; the tenant is
`local`, and the prefix is the first 12 characters of the key. The service may be running.

```sh
specivo-speech local remote credentials add --vendor example-cloud --endpoint https://api.example.com
specivo-speech local remote tenant local --vendors example-cloud
specivo-speech local remote key ssk_XXXXXXXX on
```

## Settings

Settings come from the environment and from `.env` in the working directory, as for every process
([Settings](settings.md)). The profile sets these itself, whatever they say:

`DATABASE_URL`, `MIGRATION_DATABASE_URL`, `DATABASE_POOLER`, `MIGRATE_ON_START`, `BLOB_STORE`,
`BLOB_LOCAL_DIR`, `SCRATCH_DIR`, `SPEECH_SECRET_KEY`, `WEBHOOKS_ENABLED`,
`WEBHOOK_DELIVERY_ENABLED`, `URL_FETCH_ENABLED`, `METRICS_PORT`, `IDLE_EXIT_AFTER_SECS`.

These have another default here, and your value wins:

| Setting | Default in the local profile |
|---|---|
| `DEVICE`, `COMPUTE_TYPE` | `cpu`, `int8` (on a CUDA card: `cuda`, `float16`, and the extra `daemon` instead of `daemon-cpu`) |
| `MODELS_DIR` | `models` in the data directory |
| `WORKER_DB_POOL_SIZE`, `WORKER_DB_POOL_MAX_OVERFLOW` | `4`, `12` |

`WORKER_POOLS`, `REALTIME_HOST`, `REALTIME_PORT` and the proxy settings have no effect. On a Linux
kernel below 6.7 set `MEDIA_SANDBOX=best_effort` ([Kernel](installation.md#kernel)).

## Back up

Stop the service and copy the data directory (`models/` and `scratch/` can be left out). While
it runs, copy the database with SQLite's own backup, then the files:

```sh
cd ~/.local/share/specivo-speech
sqlite3 speech.db ".backup '/backup/speech.db'"
cp -Rp blobs api-key secret-key /backup/
```

Never copy `speech.db` alone while the service runs: recent changes are still in
`speech.db-wal`. The backup holds your key and your transcripts: keep it as private as the
directory. To restore, put the files back in an empty directory with mode `0700`.

## Check it

```sh
uv run specivo-speech doctor --process local        # --data-dir DIR for another directory
```

It checks the permissions, the media tools and the database file, also while the service runs
([The doctor command](doctor.md)).

## Limits

- One process at a time, on one computer. There is no second worker to add.
- One batch transcription at a time, with a media job (conversion, edit) beside it.
- SQLite 3.35 or later, with one writer at a time; a write waits at most 10 seconds for another.
- The data does not move to a PostgreSQL deployment, and there is no downgrade of the schema
  below 0.4.0.

## What's next

- [Models](models.md)
- [Errors](../integrators/errors.md) and [Realtime recognition](../integrators/realtime.md)
- [Settings](settings.md)
