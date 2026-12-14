# Installation

Specivo Speech runs as containers built from the repository, or natively from a checkout. No
images are published: you build them yourself from a release tag. This page lists what a
deployment needs and how to get the software onto it. How to lay the processes out is on
[Deployment profiles](deployment-profiles.md). For one person on one computer, one process without
a database server is enough: [The local profile](local-profile.md).

## Requirements

| What | Needed |
|---|---|
| Linux kernel | 6.7 or later, with Landlock in the kernel's LSM list, for the media sandbox (`MEDIA_SANDBOX=required`, the default). 6.12 or later for the full sandbox. Older kernels: see [Kernel](#kernel) |
| Docker | Docker Engine with Compose. The default seccomp profile is enough: it allows the Landlock system calls |
| PostgreSQL | Version 19, the version the examples and the tests use: your own server or the bundled one of the compose examples, directly or behind a pooler in session or transaction mode ([The database](database.md)) |
| Blob store | A directory shared by every process (one host), or an S3-compatible bucket |
| GPU (optional) | An NVIDIA GPU with the NVIDIA container toolkit, for the `cuda` image |
| Disk | The images (the `cpu` and `cuda` images carry torch and are several GB), the models you install (see [Models](models.md)), and room for uploads and transcripts |
| Memory | Depends on the models: see the "Memory (loaded + decode)" column of [`MODELS.md`](https://github.com/specivo/specivo-speech/blob/main/MODELS.md), or `memory_mb` and `decode_mb` in `GET /v1/capabilities`. whisper-small needs about 1.5 GB of GPU memory loaded plus up to 2.6 GB to decode, or on a CPU about 1.2 GB loaded plus up to 8.4 GB to decode (2.1 GB with `WHISPER_BATCH_SIZE=4`); whisper-large-v3 about 2.9 GB loaded plus up to 10.2 GB to decode |

### Kernel

Check the kernel with `uname -r`. On a host below Linux 6.7 (for example Debian 12 or Ubuntu
22.04), a daemon with the `media` pool and the realtime worker refuse to start and say which
protections are missing. Either upgrade the kernel, or set `MEDIA_SANDBOX=best_effort` and
accept that the media tools then run with what the kernel offers. Between 6.7 and 6.12 the
processes start with a warning: a media tool could still send signals to other processes of the
service's user. See [The media sandbox](../security/media-sandbox.md).

## Building the images

Check out the release tag and build the three targets of the one `Dockerfile`:

```sh
git clone https://github.com/specivo/specivo-speech.git
cd specivo-speech
git checkout v0.4.0
docker build --target api  -t specivo/specivo-speech:0.4.0-api  .
docker build --target cpu  -t specivo/specivo-speech:0.4.0-cpu  .
docker build --target cuda -t specivo/specivo-speech:0.4.0-cuda .   # GPU hosts only
```

| Target | Contains | Runs |
|---|---|---|
| `api` | The API, ffmpeg, the S3 client | The API and media workers |
| `cpu` | The API, ffmpeg, the S3 client and CPU engines | Any process: API, realtime worker, CPU inference daemon, media worker, `models` |
| `cuda` | The batch engines on CUDA (Whisper, aligners, pyannote), ffmpeg, the S3 client | Inference daemons on a GPU, and `models`. No GigaAM, no HTTP server |

The `cpu` target takes a build argument, `CPU_ENGINE_EXTRA`:

- `daemon-cpu` (the default since 0.2.0) carries WhisperX, faster-whisper, pyannote, Silero
  VAD and GigaAM on CPU torch. The image runs every process and every model that runs on a
  CPU. Use it for inference daemons, the `models` service, and a realtime worker that pins a
  Whisper model.
- `gigaam` carries only GigaAM: a smaller image for a realtime worker that pins only
  `gigaam-v4-ctc`. It cannot run batch jobs: voice activity detection, which every job needs,
  comes with `daemon-cpu`, and so do Whisper, the aligners and diarization. While every
  inference worker lacks them, jobs are refused at submit with `422 model_unavailable`.
  Build it with `--build-arg CPU_ENGINE_EXTRA=gigaam`.

Every image runs as uid and gid 10005, listens on port 8000 and declares no Docker health check,
because each image runs more than one kind of process. Set a probe per service instead, as
the compose examples do: `GET /healthz` for the API and `GET /readyz` for the realtime
worker. No model weights or tokens are in any image.

Before you run what you built, scan it as the release does; see
[Production checklist](production.md#build-from-a-tag-and-scan-what-you-build).

## Native install

For development, or a host without Docker. You need Python 3.13, [uv](https://docs.astral.sh/uv/)
and ffmpeg on the `PATH`:

```sh
git clone https://github.com/specivo/specivo-speech.git
cd specivo-speech
git checkout v0.4.0
uv sync --frozen --extra server --extra s3 --extra daemon-cpu
uv run specivo-speech --help
```

| Extra | Adds |
|---|---|
| `server` | The API, the database driver, migrations and the key commands |
| `local` | The SQLite driver of the API, needed besides `server` by [the local profile](local-profile.md) |
| `s3` | The S3 client, needed with `BLOB_STORE=s3` |
| `daemon-cpu` | The engines on CPU torch |
| `daemon` | The engines on CUDA torch (instead of `daemon-cpu`) |
| `gigaam` | GigaAM only, on CPU torch |

Each process reads its settings from the environment and from a `.env` file in its working
directory. Copy `.env.example` to `.env` and set at least `DATABASE_URL` (for example
`postgresql://db.example.test:5432/speech?sslmode=verify-full&sslrootcert=system`, without
credentials), `DATABASE_USER`, `DATABASE_PASSWORD` and `BLOB_LOCAL_DIR` (or the S3 settings). On a host without a GPU also set
`DEVICE=cpu` and `COMPUTE_TYPE=int8`: the daemon's defaults are `cuda` and `float16`. Then run
each process:

```sh
uv run specivo-speech migrate
uv run specivo-speech api --host 127.0.0.1 --port 8000
uv run specivo-speech daemon
```

Natively, models go to `~/.local/share/specivo-speech/models` (or
`$XDG_DATA_HOME/specivo-speech/models`) unless `MODELS_DIR` says otherwise. The directory must
belong to the account the service runs as, with no group or other write; see
[Models](models.md#the-models-directory).

## The command

Every process is one command, `specivo-speech` (or `python -m specivo_speech`):

| Command | Does |
|---|---|
| `api [--host H] [--port P] [--access-log] [proxy flags]` | The HTTP API |
| `daemon` | A batch worker: the pools in `WORKER_POOLS` |
| `housekeeper` | Webhook delivery, the retention and blob sweeps, tenant purges (added in 0.2.0) |
| `realtime [proxy flags]` | The realtime worker (host and port from `REALTIME_HOST`, `REALTIME_PORT`) |
| `local [--data-dir DIR] [--port P] [--rotate-key]` | The whole service in one process for one computer ([The local profile](local-profile.md)); added in 0.4.0 |
| `migrate [--status \| --to REV]` | Migrate the database schema |
| `tenants create \| list \| set \| suspend \| activate \| purge` | Manage tenants ([Tenants and keys](tenants-and-keys.md)); `purge` added in 0.2.0 |
| `keys create \| list \| revoke` | Manage keys |
| `models list \| install \| verify` | Manage models ([Models](models.md)) |
| `retention backfill [--dry-run] [--batch N]` | Give data stored before 0.2.0 an expiry ([Retention and deletion](retention.md#dating-data-from-before-020)); added in 0.2.0 |

The proxy flags are `--root-path`, `--proxy-headers` / `--no-proxy-headers` and
`--forwarded-allow-ips`. `specivo-speech COMMAND --help` prints a command's usage without
starting anything or connecting to the database. A usage error exits with code 2, and so does a
configuration error: a setting with an invalid value (since 0.2.0; 0.1.0 printed a traceback and
exited with 1), or one the service checks itself (the database password, the models directory,
the overlay or the catalogue). An administration command run as a role without the rights it needs exits with code 1
and one line ([Where to run the commands](tenants-and-keys.md#where-to-run-the-commands)). Other start-up failures, such as a missing media sandbox, exit
with code 1.

## What's next

- [Deployment profiles](deployment-profiles.md)
- [The database](database.md)
- [Settings](settings.md)
- [Production checklist](production.md)
