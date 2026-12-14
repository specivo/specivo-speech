# The local profile

Added in 0.4.0. `specivo-speech local` runs the whole service in one process on your own
computer: the API with `POST /v1/recognize`, an inference worker, a media worker and the
housekeeper. It needs no database server and no containers: the data is a SQLite file and
folders in one directory. It is for one person, and it answers only on `127.0.0.1`.

For several users, a network or more than one machine, run the server processes instead
([Deployment profiles](deployment-profiles.md)).

## Start it

You need Linux or macOS, Python 3.13, [uv](https://docs.astral.sh/uv/) and ffmpeg on the `PATH`.
It is tested with ffmpeg 7.1 and 8.1. With 8.0 (Ubuntu 26.04 has it) a short WebM recording can start 7 ms
later than it should, and clips over a change of the sample rate and edits with a gap of many minutes
can be refused.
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
speech() {  # curl with the key
  printf 'Authorization: Bearer %s\n' "$(cat ~/.local/share/specivo-speech/api-key)" | curl -s -H @- "$@"
}
speech -F file=@meeting.m4a -F 'options={"language": "en"};type=application/json' \
  http://127.0.0.1:8000/v1/transcriptions
speech -H 'Content-Type: audio/wav' --data-binary @phrase.wav \
  'http://127.0.0.1:8000/v1/recognize?language=en'
```

The function hands curl the key on its standard input, because every user of the computer can see
the arguments of a running command. The address must be `127.0.0.1` or `localhost`: a request
under any other host name is refused with 400, so a web page cannot reach the service through a
name of its own.

Ctrl+C or SIGTERM stops it: the running job gets `WORKER_SHUTDOWN_GRACE_SECS` to finish, else it
goes back to the queue and runs again at the next start. A second signal does not wait. A job cut
off by a crash or a power loss also runs again at the next start, and one that runs while the
computer sleeps goes on when it wakes up.

| Option | Default | |
|---|---|---|
| `--data-dir DIR` | `$XDG_DATA_HOME/specivo-speech`, else `~/.local/share/specivo-speech` | Where everything is kept |
| `--port PORT` | `8000` | The port to listen on |
| `--host HOST` | `127.0.0.1` | No other address is accepted |
| `--rotate-key` | | Replace the API key, revoke the old one and exit. Stop the service first |
| `remote ...` | | Run a [remote engines](#remote-engines) command on this data directory and exit |

It exits with code 0 after a signal, 1 when a worker or the server failed, and 2 when a setting,
the data directory, the database or the port is refused; it then says why in one line.

## Transcribe only files you trust

Audio and video files are opened by ffmpeg, and a file can be made to attack it. On Linux the
service runs ffmpeg in [a sandbox](../security/media-sandbox.md). **On macOS there is none:** a
hostile file that takes over ffmpeg has the rights of your account, with your files and your
network. The service says so in its log at every start. There, transcribe only files from people
you trust, and keep ffmpeg up to date (`brew upgrade ffmpeg`). The same holds on Linux with
`MEDIA_SANDBOX=off`, and in part with `best_effort`.

## The data directory

| Path | What it is |
|---|---|
| `speech.db` (`speech.db-wal`, `speech.db-shm`) | The SQLite database: jobs, transcripts' records, usage, the audit log |
| `blobs/` | Uploaded files, transcripts and conversion results |
| `models/` | The installed models (unless `MODELS_DIR` names another directory) |
| `scratch/` | Temporary audio of the running jobs |
| `api-key` | The API key and a newline |
| `secret-key` | The key that seals secrets stored in the database (`SPEECH_SECRET_KEY`) |
| `.env` | Your settings, if you need any (you make it, with mode `0600`) |
| `lock` | Held by the running process: a second `specivo-speech local` on the same directory is refused |

The directory has mode `0700` and the files `0600`. The service refuses to start when the
directory, or anything of the above except the models, is open to others, belongs to another user
or is a symbolic link, and says which `chmod` closes it. It closes a directory itself only when
that is empty or holds nothing but `models`.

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
(`504 deadline_exceeded`; the model goes on loading, so retry). The first load after an
installation is the slowest: it can take half a minute. With `REALTIME_MODELS` the models
named there are the only ones; they load at start, are warmed up (until then `503 not_ready`)
and stay loaded. A model installed while the service runs is offered to recognize after a restart;
batch jobs use it at once. Without a suitable model recognize answers `503 not_ready`.

Batch jobs and recognize calls share the models and the memory budget
(`WORKER_MEMORY_BUDGET_MB`, by default 75 % of the computer's memory). A recognize call that
needs the same model as the running job waits for the batch in progress, not for the file
(`WHISPER_BATCH_SIZE` chunks of up to 30 seconds of audio). One that
needs another model loads it beside the job's; when there is no room it answers `503 busy`.
`MODEL_IDLE_UNLOAD_SECS` unloads models only while no batch job runs.

### The Whisper batch size

`WHISPER_BATCH_SIZE` is the number of chunks (up to 30 seconds each) that Whisper decodes at
once. A recognize call waits for the batch in progress and has 8 seconds in all
(`RECOGNIZE_DEADLINE_SECONDS`). Measured on an Apple M4 Pro with whisper-small, calls with a
phrase of 3 seconds beside an 11-minute transcription:

| `WHISPER_BATCH_SIZE` | Median answer | Slowest | `504 deadline_exceeded` | Peak memory of the process |
|---|---|---|---|---|
| `1` (the default) | 3.8 s | 4.5 s | 0 of 26 | 1.6 GB |
| `2` | 5.5 s | 6.3 s | 0 of 14 | 2.1 GB |
| `4` | 8.0 s | 8.0 s | 5 of 8 | 2.3 GB |

With no job running the same call took 1 second. A slower computer takes longer: raise the
deadline if calls beside a job time out there. If you only transcribe files, try a
larger batch.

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

Settings come from the environment and from `.env` in the data directory
([Settings](settings.md) lists them). A `.env` in the directory you start the service in is not
read: it may belong to another project. The profile sets these itself, whatever they say:

`DATABASE_URL`, `MIGRATION_DATABASE_URL`, `DATABASE_POOLER`, `MIGRATE_ON_START`, `BLOB_STORE`,
`BLOB_LOCAL_DIR`, `SCRATCH_DIR`, `SPEECH_SECRET_KEY`, `WEBHOOKS_ENABLED`,
`WEBHOOK_DELIVERY_ENABLED`, `URL_FETCH_ENABLED`, `METRICS_PORT`, `IDLE_EXIT_AFTER_SECS`.

These have another default here, and your value wins:

| Setting | Default in the local profile |
|---|---|
| `DEVICE`, `COMPUTE_TYPE` | `cpu`, `int8` (on a CUDA card: `cuda`, `float16`, and the extra `daemon` instead of `daemon-cpu`) |
| `WHISPER_BATCH_SIZE` | `1`: how much audio a recognize call may have to wait for, and Whisper's memory ([below](#the-whisper-batch-size)) |
| `MODELS_DIR` | `models` in the data directory |
| `WORKER_DB_POOL_SIZE`, `WORKER_DB_POOL_MAX_OVERFLOW` | `4`, `12` |

`WORKER_POOLS`, `REALTIME_HOST`, `REALTIME_PORT` and the proxy settings have no effect. On a Linux
kernel below 6.7 set `MEDIA_SANDBOX=best_effort` ([Kernel](installation.md#kernel)).

## Back up

Stop the service and copy the data directory to a place that only you can read (`models/` and
`scratch/` can be left out). While it runs, copy the database with SQLite's own backup, then the
files:

```sh
umask 077
mkdir -m 700 ~/speech-backup        # a new directory
cd ~/.local/share/specivo-speech
sqlite3 speech.db ".backup '$HOME/speech-backup/speech.db'"
cp -Rp blobs api-key secret-key ~/speech-backup/
```

Never copy `speech.db` alone while the service runs: recent changes are still in
`speech.db-wal`. The backup holds your recordings, your transcripts and your key. With
`secret-key` next to the database, whoever has the copy can also open the vendor credentials
stored in it: keep `secret-key` somewhere else if the copy leaves your computer. To restore, put
the files back in an empty directory with mode `0700`.

## Check it

```sh
uv run specivo-speech doctor --process local        # --data-dir DIR for another directory
```

It checks the permissions, the media tools and the database file, also while the service runs
([The doctor command](doctor.md)). On macOS it warns that there is no sandbox.

## Limits

- One process at a time, on one computer. There is no second worker to add.
- One batch transcription at a time, with a media job (conversion, edit) beside it.
- SQLite 3.35 or later, with one writer at a time; a write waits at most 10 seconds for another (writes
  take milliseconds; reading never waits).
- The data does not move to a PostgreSQL deployment, and there is no downgrade of the schema
  below 0.4.0.

## What's next

- [Models](models.md)
- [Errors](../integrators/errors.md) and [Realtime recognition](../integrators/realtime.md)
- [Settings](settings.md)
