# Installation

Specivo Speech runs as containers built from the repository, or natively from a checkout. No
images are published: you build them yourself from a release tag. This page lists what a
deployment needs and how to get the software onto it. How to lay the processes out is on
[Deployment profiles](deployment-profiles.md).

## Requirements

| What | Needed |
|---|---|
| Linux kernel | 6.7 or later, with Landlock in the kernel's LSM list, for the media sandbox (`MEDIA_SANDBOX=required`, the default). 6.12 or later for the full sandbox. Older kernels: see [Kernel](#kernel) |
| Docker | Docker Engine with Compose. The default seccomp profile is enough: it allows the Landlock system calls |
| PostgreSQL | Version 19, the version the examples and the tests use. A direct connection or a transaction pooler (PgBouncer in transaction mode) |
| Blob store | A directory shared by every process (one host), or an S3-compatible bucket |
| GPU (optional) | An NVIDIA GPU with the NVIDIA container toolkit, for the `cuda` image |
| Disk | The images (the `cpu` and `cuda` images carry torch and are several GB), the models you install (see [Models](models.md)), and room for uploads and transcripts |
| Memory | Depends on the models. The catalogue lists each model's minimum (`specivo-speech models list`); whisper-small needs about 2 GB, whisper-large-v3 about 10 GB |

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
git checkout v0.1.0
docker build --target api  -t specivo/specivo-speech:0.1.0-api  .
docker build --target cpu --build-arg CPU_ENGINE_EXTRA=daemon-cpu \
  -t specivo/specivo-speech:0.1.0-cpu .
docker build --target cuda -t specivo/specivo-speech:0.1.0-cuda .   # GPU hosts only
```

| Target | Contains | Runs |
|---|---|---|
| `api` | The API, ffmpeg, the S3 client | The API and media workers |
| `cpu` | The API, ffmpeg, the S3 client and CPU engines | Any process: API, realtime worker, CPU inference daemon, media worker, `models` |
| `cuda` | The batch engines on CUDA (Whisper, aligners, pyannote), ffmpeg | Inference daemons on a GPU. No GigaAM, no HTTP server |

The `cpu` target takes a build argument, `CPU_ENGINE_EXTRA`:

- `gigaam` (the default) carries only GigaAM. That is enough for the realtime worker and
  Russian recognition. Whisper, the aligners, diarization and voice activity detection never
  load on it, and jobs that need them are refused at submit.
- `daemon-cpu` carries WhisperX, faster-whisper, pyannote, Silero and GigaAM on CPU torch.
  Build with it whenever the image runs an inference daemon or the `models` service.

Every image runs as uid and gid 10005, listens on port 8000 and declares no Docker health check,
because each image runs more than one kind of process. The compose examples set a probe per
service instead: `GET /healthz` for the API and `GET /api/v1/recognize/health` for the realtime
worker. No model weights or tokens are in any image.

Before you run what you built, scan it as the release does; see
[Production checklist](production.md#build-from-a-tag-and-scan-what-you-build).

## Native install

For development, or a host without Docker. You need Python 3.13, [uv](https://docs.astral.sh/uv/)
and ffmpeg on the `PATH`:

```sh
git clone https://github.com/specivo/specivo-speech.git
cd specivo-speech
git checkout v0.1.0
uv sync --frozen --extra server --extra s3 --extra daemon-cpu
uv run specivo-speech --help
```

| Extra | Adds |
|---|---|
| `server` | The API, the database driver, migrations and the key commands |
| `s3` | The S3 client, needed with `BLOB_STORE=s3` |
| `daemon-cpu` | The engines on CPU torch |
| `daemon` | The engines on CUDA torch (instead of `daemon-cpu`) |
| `gigaam` | GigaAM only, on CPU torch |

Each process reads its settings from the environment and from a `.env` file in its working
directory. Copy `.env.example` to `.env` and set at least `POSTGRES_PASSWORD`,
`POSTGRES_HOST` and `BLOB_LOCAL_DIR` (or the S3 settings), then run each process:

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
| `realtime [proxy flags]` | The realtime worker (host and port from `REALTIME_HOST`, `REALTIME_PORT`) |
| `migrate [--status \| --to REV]` | Migrate the database schema |
| `tenants create \| list \| set \| suspend \| activate` | Manage tenants ([Tenants and keys](tenants-and-keys.md)) |
| `keys create \| list \| revoke` | Manage keys |
| `models list \| install \| verify` | Manage models ([Models](models.md)) |

The proxy flags are `--root-path`, `--proxy-headers` / `--no-proxy-headers` and
`--forwarded-allow-ips`. `specivo-speech COMMAND --help` prints a command's usage without
starting anything or connecting to the database. An unknown argument or a configuration error
exits with code 2.

## What's next

- [Deployment profiles](deployment-profiles.md)
- [Settings](settings.md)
- [Production checklist](production.md)
