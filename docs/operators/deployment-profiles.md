# Deployment profiles

The repository ships compose examples in `deploy/`. They are starting points to adapt, not an
installer, and they will change in later releases. How the processes are placed in each, with
diagrams, is on the architecture page [Deployment profiles](../architecture/deployment.md).

| Example | For | Database | Realtime |
|---|---|---|---|
| `deploy/local` | Development on your machine (`make dev-up`) | Its own PostgreSQL container | Optional profile |
| `deploy/cpu-server` | One always-on server shared with other services | An existing PostgreSQL server | Yes |
| `deploy/gpu-vm` | One GPU machine running the whole stack | Its own PostgreSQL container | No |

## Images

No images are published. Build them from a release tag as shown on
[Installation](installation.md#building-the-images). Since 0.2.0 the default `cpu` build carries
every CPU engine (Whisper, GigaAM, the aligners, pyannote, Silero VAD) and runs every process,
which is what the `cpu-server` and `local` examples need. Which image runs what:

| Service | `cpu-server` | `local` | `gpu-vm` |
|---|---|---|---|
| API | `cpu` | `api` | `api` |
| Realtime worker | `cpu` | `cpu` | none |
| Inference daemon | `cpu` | `cpu` | `cuda` |
| Media worker | `cpu` | `api` | `api` |
| Housekeeper | `cpu` | `api` | `api` |
| `models` (one-off) | `cpu` | `cpu` | `cuda` |

A `cpu` image built with `--build-arg CPU_ENGINE_EXTRA=gigaam` carries only GigaAM: it is
smaller and runs a realtime worker that pins only `gigaam-v4-ctc`, but no batch job (every job
needs voice activity detection) and no Whisper model.

The `local` and `gpu-vm` examples build the images themselves (`docker compose build`). The
`cpu-server` example uses one image for every service, `${SPECIVO_SPEECH_IMAGE}:${IMAGE_TAG}`
(`specivo/specivo-speech` by default), so tag the `cpu` build accordingly and set `IMAGE_TAG` in
`.env`: for the image `specivo/specivo-speech:0.1.0-cpu`, `IMAGE_TAG=0.1.0-cpu`.

## Every profile

1. **Configuration.** How settings reach the processes differs by example:
    - `cpu-server` passes a `.env` file next to the compose file into every container
      (`env_file`). Copy `.env.example` from the repository root to it and set at least
      `POSTGRES_PASSWORD` and `IMAGE_TAG`. The services that load models set `DEVICE: cpu` in
      the compose file, so a `DEVICE` in `.env` does not move them to a GPU.
    - `gpu-vm` reads `.env` only to fill the `${...}` values in the compose file
      (`POSTGRES_PASSWORD`, `HF_TOKEN`, `ROUTING_RULES`, `MAX_UPLOAD_BYTES`, `MODELS_HOST_DIR`,
      `DEVICE`, `COMPUTE_TYPE`). Any other setting, such as `S3_*` or `MAX_FILE_RETRIES`, goes
      into the `environment:` of each service that needs it.
    - `local` needs no `.env`: it runs with `ENVIRONMENT=development` and the development
      password.

    A setting with a value the process cannot accept stops it at start with
    `specivo-speech: invalid settings`, one line per variable, and exit code 2: check
    `docker compose logs` of a service that keeps restarting.
2. **Models directory.** Create the host directory (`MODELS_HOST_DIR`, `./models` next to the
   compose file by default), owned by uid 10005 or root and not writable by group or others:

    ```sh
    sudo mkdir -p models && sudo chown -R 10005:10005 models && sudo chmod -R go-w models
    ```

3. **Install models** with the one-off `models` service, the only service that mounts the
   directory writable (see [Models](models.md)):

    ```sh
    docker compose run --rm models install whisper-small wav2vec2-base-960h-en
    docker compose run --rm models verify
    ```

    In `cpu-server` also install the realtime worker's pinned models, `gigaam-v4-ctc` by default
    (`REALTIME_MODELS`); its health check (`/readyz`) fails until they are there.

4. **Start** the stack: `docker compose up -d`. The API migrates the database at start.
5. **Make keys** (see [Tenants and keys](tenants-and-keys.md); the service is `speech-api` in the
   `cpu-server` example):

    ```sh
    docker compose exec api specivo-speech keys create --tenant main --create-tenant \
      --name uploader --scopes batch
    ```

6. **Check** `GET /readyz`, then `GET /v1/capabilities` with the new key: it lists the models the
   workers registered.

Install the same models on every inference worker: the API routes only to models that every
live inference worker has.

## CPU server

`deploy/cpu-server/compose.yml` runs `speech-api`, `speech-realtime`, `speech-daemon`
(inference), `speech-media` (media) and `speech-housekeeper` (webhooks and retention, added in
0.2.0) from the `cpu` image, next to the host's other services:

- **Networks.** It uses three external networks you create once: `db_net` (reaches your
  PostgreSQL), `speech_net` (where clients call `http://speech-api:8000` and
  `http://speech-realtime:8000`; no port is published), and the media worker's own internal
  network, `MEDIA_DB_NETWORK` (`speech_media_db` by default), that holds only the database:

    ```sh
    docker network create --internal speech_media_db
    docker network connect speech_media_db <postgres or pooler container>
    ```

  Set `POSTGRES_HOST` to a name the database has on that network. Since 0.2.0 the inference
  daemon shares that internal network with the media worker (no way out), and only
  `speech-housekeeper` is on the project's `default` network, its way out to webhook
  receivers.
- **Resources.** Hard memory limits (swap equal to memory), a raised out-of-memory score, and a
  low CPU weight for the batch daemon, so realtime requests and the host's other services keep
  priority. Adjust the `cpus` and `mem_limit` values to your server; see the memory sizing below.
- **Blobs** are the named volume `blobs`. For S3-compatible storage set `BLOB_STORE=s3` and the
  `S3_*` settings in `.env` and drop the `blobs` mounts; the media worker then also needs the S3
  endpoint on its network.
- **Transaction pooler:** set `QUEUE_LISTEN=false` when PostgreSQL is reached through PgBouncer
  in transaction mode.

### Memory sizing

Each worker counts the catalogue's `memory_mb` of its loaded models (the "Memory (estimate)"
column of `MODELS.md`, or `GET /v1/capabilities`) against a budget, and does not register a
model larger than its budget, so nothing is routed to it; a request that no worker can serve is
refused at submit with `422 model_unavailable`. Size each worker for the models it runs:

- **`speech-daemon`.** One job uses its recogniser, Silero VAD (50 MB), with word timings the
  aligner of its language (`wav2vec2-base-960h-en`: 1000 MB), and with speakers
  `pyannote-community-1` (1500 MB). Set `WORKER_MEMORY_BUDGET_MB` to at least the recogniser
  plus what it is used with, and `mem_limit` (and `memswap_limit`) to the budget plus about
  1.5 GB for the process itself. The example sets `WORKER_MEMORY_BUDGET_MB: "8600"` and
  `mem_limit: 10g`, for `whisper-small` (7500 MB on a CPU) with the VAD and the English aligner.
  On a smaller server run `whisper-base` (1500 MB): a budget of `2600` and `mem_limit: 4g`.
  When the models do not all fit at once, the pool unloads one before it loads the next; the
  job still runs, but slower. With `0`, the budget is 75 % of `mem_limit`.
- **`speech-realtime`.** `REALTIME_MEMORY_BUDGET_MB` must hold every pinned model
  (`REALTIME_MODELS`) together, and `mem_limit` the budget plus the process. The example pins
  `gigaam-v4-ctc` in a budget of `2000` and `mem_limit: 2g`: its 1900 MB is a measured peak
  of the whole process, so little room is needed beyond it. A pinned model that does
  not fit keeps the worker not ready (`/readyz` 503) with a log line that says why.
- **Threads.** Keep `WHISPER_THREADS` at most the container's `cpus` (the example sets `2` on
  both workers); lower `WHISPER_BATCH_SIZE` to lower the decode peak.

The catalogue figures are estimates. Some are high (the CPU figure of `whisper-small` is a
measured decode peak), and some are low: the CPU figures of `whisper-medium` (5000 MB) and
`whisper-large-v3-turbo` (6000 MB) are unmeasured and below small's measured peak, so they fit
the example's budget but can exceed its `mem_limit`. Measure a model before you run it under a
tight limit. Once you have measured a model on your hardware, correct its figure in a catalogue
overlay (`MODELS_OVERLAY_DIR`, see
[Models](models.md#adding-or-changing-models-the-overlay)) instead of raising the limits.

## GPU machine

`deploy/gpu-vm/compose.yml` runs PostgreSQL, the API, a CUDA inference daemon, a media worker
and the housekeeper on one machine. It needs the NVIDIA container toolkit.

- The API publishes `HTTP_PORT` (8000 by default). Put TLS in front of it.
- Install models with `--device cuda` so converted models get the GPU quantization.
- Gated models such as `pyannote-community-1` need their terms accepted on the model hub and a
  token for the install command only:
  `docker compose run --rm -e HF_TOKEN models install pyannote-community-1 --accept-terms pyannote-community-1`.
- Blobs are a named volume; for daemons on several hosts use S3-compatible storage.

## Local development

`make dev-up` starts `deploy/local/compose.yml` as the compose project `specivo-speech-dev`:
PostgreSQL on `127.0.0.1:5454`, the API on `127.0.0.1:8037` and the housekeeper (since 0.2.0 in
every local stack, so data expires and webhooks are sent), and with
`PROFILES="--profile realtime --profile daemon"` the realtime worker on `127.0.0.1:8038` (with
the same `/readyz` health check as in `cpu-server`), an inference daemon and a media worker.
`make dev-key` makes a development key. See [Getting started](../getting-started.md).

## Upgrading

The order of an upgrade and what each release asks for are on [Upgrading](../upgrading.md).
Workers reporting an older version show in `GET /v1/admin/status`.

## What's next

- [Models](models.md)
- [Tenants and keys](tenants-and-keys.md)
- [Production checklist](production.md)
- [The media sandbox](../security/media-sandbox.md): the kernel and container settings the media
  worker needs.
