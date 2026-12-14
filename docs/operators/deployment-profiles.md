# Deployment profiles

The repository ships compose examples in `deploy/`. They are starting points to adapt, not an
installer, and they will change in later releases. How the processes are placed in each, with
diagrams, is on the architecture page [Deployment profiles](../architecture/deployment.md).

For one person on one computer no example is needed: `specivo-speech local` is the whole service
in one process, without a database server ([The local profile](local-profile.md)).

| Example | For | Database | Realtime |
|---|---|---|---|
| `deploy/local` | Development on your machine (`make dev-up`) | The bundled PostgreSQL (`make dev-up`), or your own | Optional profile |
| `deploy/cpu-server` | One always-on server shared with other services | An existing PostgreSQL server by default, or the bundled one | Yes |
| `deploy/gpu-vm` | One GPU machine running the whole stack | The bundled PostgreSQL, usually, or your own | No |
| `deploy/gpu-vm/compose.pool.yml` | A GPU machine that joins an always-on deployment as an inference worker | The always-on deployment's, over a private link | No |

In each of the three directories, `compose.yml` holds the services and no database.
`compose.postgres.yml` adds a bundled PostgreSQL and `compose.pgbouncer.yml` puts PgBouncer in
front of either; `COMPOSE_FILE` in `.env` picks them (default `compose.yml`: your own server,
named by `DATABASE_URL`). The topologies, the networks and the PgBouncer settings are on
[The database](database.md).

Every example takes `SPEECH_DATA_DIR`, one host folder for the stored data
([The data directory](data-directory.md)). The GPU machine, its remote-pool variant and the idle
exit are on [The GPU machine](gpu-machine.md); what to check on any of them is the
[Hardening checklist](hardening.md).

## Images

No images are published. Build them from a release tag as shown on
[Installation](installation.md#building-the-images). Since 0.2.0 the default `cpu` build carries
every CPU engine (Whisper, GigaAM, the aligners, pyannote, Silero VAD) and runs every process,
which is what the `cpu-server` and `local` examples need. Which image runs what:

| Service | `cpu-server` | `local` | `gpu-vm` (and its pool file) |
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
`.env`: for the image `specivo/specivo-speech:0.3.0-cpu`, `IMAGE_TAG=0.3.0-cpu`.

## Every profile

1. **Configuration.** How settings reach the processes differs by example:
    - Every profile passes a `.env` file next to the compose file into every container
      (`env_file`; optional, the settings' defaults apply without it). The compose files need Docker
      Compose 2.24.4 or newer and are tested with 5.7.1. Each service is blanked
      of the secrets it does not hold, and a `*_FILE` setting goes with its secret (a service
      that holds the secret gets the file setting too; a file it names must be mounted into the
      container, see the override example in [Settings](settings.md)). The container's own values
      (ports, paths, its role) are set in the compose file. Copy `.env.example` from the repository root to it and set at least
      `COMPOSE_FILE`, `DATABASE_URL` (unless the bundled server serves it), `DATABASE_PASSWORD`,
      the five `SPEECH_DB_PASSWORD_<ROLE>` and `IMAGE_TAG`. In `local` and `cpu-server` the services that load models
      set `DEVICE: cpu` in the compose file, so a `DEVICE` in `.env` does not move them to a GPU;
      the GPU profiles use `cuda` unless `DEVICE` says otherwise.
    - What a profile interpolates. Docker Compose fills each `${NAME}` of the compose files from
      the shell first and then from `.env`. Only the names listed under each profile below are
      interpolated in that profile's files; a value exported in the shell reaches a container
      only for those names. Every other setting counts only from `.env`, which reaches every
      container through `env_file`, and a service that needs a setting sets it in its
      `environment:`. `DATABASE_URL`, `DATABASE_POOLER` and `DB_ROLE_PREFIX` are set explicitly
      in every service that uses the database, so the shell or `--env-file` reaches all of them.
    - `local` needs no `.env`: `make dev-up` runs it with the bundled PostgreSQL,
      `ENVIRONMENT=development` and the development passwords.

    <!-- tests/test_deploy_examples.py compares these lists with the compose files. -->
    The names each profile interpolates:

    <!-- interpolated: local -->
    `DAEMON_WORKER_POOLS`, `DATABASE_NAME`, `DATABASE_PASSWORD`, `DATABASE_POOLER`,
    `DATABASE_URL`, `DATABASE_USER`, `DB_ROLE_PREFIX`, `DEV_HTTP_PORT`, `DEV_POSTGRES_PORT`,
    `DEV_REALTIME_PORT`, `MODELS_HOST_DIR`, `PGBOUNCER_CLIENT_TLS_CERT_FILE`,
    `PGBOUNCER_CLIENT_TLS_KEY_FILE`, `PGBOUNCER_CLIENT_TLS_SSLMODE`, `PGBOUNCER_DB_HOST`,
    `PGBOUNCER_DB_PORT`, `PGBOUNCER_MAX_CLIENT_CONN`, `PGBOUNCER_POOL_MODE`,
    `PGBOUNCER_POOL_SIZE`, `PGBOUNCER_SERVER_TLS_CA_FILE`, `PGBOUNCER_SERVER_TLS_SSLMODE`,
    `SPECIVO_SPEECH_PG_IMAGE`, `SPEECH_DAEMON_DB_NETWORK`, `SPEECH_DATA_DIR`,
    `SPEECH_DB_NETWORK`, `SPEECH_DB_PASSWORD_API`, `SPEECH_DB_PASSWORD_HOUSEKEEPER`,
    `SPEECH_DB_PASSWORD_MEDIA`, `SPEECH_DB_PASSWORD_REALTIME`, `SPEECH_DB_PASSWORD_WORKER`,
    `SPEECH_MEDIA_DB_NETWORK`
    <!-- /interpolated -->

    <!-- interpolated: cpu-server -->
    `DAEMON_WORKER_POOLS`, `DATABASE_NAME`, `DATABASE_PASSWORD`, `DATABASE_USER`,
    `DB_ROLE_PREFIX`, `IMAGE_TAG`, `MEDIA_DB_NETWORK`, `MODELS_HOST_DIR`,
    `PGBOUNCER_CLIENT_TLS_CERT_FILE`, `PGBOUNCER_CLIENT_TLS_KEY_FILE`,
    `PGBOUNCER_CLIENT_TLS_SSLMODE`, `PGBOUNCER_DB_HOST`, `PGBOUNCER_DB_PORT`,
    `PGBOUNCER_MAX_CLIENT_CONN`, `PGBOUNCER_POOL_MODE`, `PGBOUNCER_POOL_SIZE`,
    `PGBOUNCER_SERVER_TLS_CA_FILE`, `PGBOUNCER_SERVER_TLS_SSLMODE`, `SPECIVO_SPEECH_IMAGE`,
    `SPECIVO_SPEECH_PG_IMAGE`, `SPEECH_DATA_DIR`, `SPEECH_DB_NETWORK`,
    `SPEECH_DB_PASSWORD_API`, `SPEECH_DB_PASSWORD_HOUSEKEEPER`, `SPEECH_DB_PASSWORD_MEDIA`,
    `SPEECH_DB_PASSWORD_REALTIME`, `SPEECH_DB_PASSWORD_WORKER`, `SPEECH_METRICS_NETWORKS`,
    `SPEECH_PREVIOUS_SECRET_KEYS`, `SPEECH_SECRET_KEY`
    <!-- /interpolated -->

    <!-- interpolated: gpu-vm -->
    `COMPUTE_TYPE`, `DAEMON_WORKER_POOLS`, `DATABASE_NAME`, `DATABASE_PASSWORD`,
    `DATABASE_POOLER`, `DATABASE_URL`, `DATABASE_USER`, `DB_ROLE_PREFIX`, `DEVICE`,
    `HTTP_BIND`, `HTTP_PORT`, `IDLE_EXIT_CODE`, `MIGRATION_DATABASE_URL`, `MODELS_HOST_DIR`,
    `PGBOUNCER_CLIENT_TLS_CERT_FILE`, `PGBOUNCER_CLIENT_TLS_KEY_FILE`,
    `PGBOUNCER_CLIENT_TLS_SSLMODE`, `PGBOUNCER_DB_HOST`, `PGBOUNCER_DB_PORT`,
    `PGBOUNCER_MAX_CLIENT_CONN`, `PGBOUNCER_POOL_MODE`, `PGBOUNCER_POOL_SIZE`,
    `PGBOUNCER_SERVER_TLS_CA_FILE`, `PGBOUNCER_SERVER_TLS_SSLMODE`, `SPECIVO_SPEECH_PG_IMAGE`,
    `SPEECH_DAEMON_DB_NETWORK`, `SPEECH_DATA_DIR`, `SPEECH_DB_NETWORK`,
    `SPEECH_DB_PASSWORD_API`, `SPEECH_DB_PASSWORD_HOUSEKEEPER`, `SPEECH_DB_PASSWORD_MEDIA`,
    `SPEECH_DB_PASSWORD_REALTIME`, `SPEECH_DB_PASSWORD_WORKER`, `SPEECH_MEDIA_DB_NETWORK`,
    `SPEECH_METRICS_NETWORKS`
    <!-- /interpolated -->

    <!-- interpolated: gpu-vm-pool -->
    `COMPUTE_TYPE`, `DAEMON_WORKER_POOLS`, `DATABASE_POOLER`, `DATABASE_URL`,
    `DB_ROLE_PREFIX`, `DEVICE`, `IDLE_EXIT_CODE`, `MODELS_HOST_DIR`, `PGSSLMODE`,
    `PGSSLROOTCERT`, `S3_ACCESS_KEY_ID`, `S3_BUCKET`, `S3_SECRET_ACCESS_KEY`,
    `SPEECH_DATA_DIR`, `SPEECH_DB_PASSWORD_WORKER`
    <!-- /interpolated -->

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

4. **Start** the stack: `docker compose up -d`. The one-off `migrate` service runs first, as
   the schema owner: it migrates the database and grants each process its role
   (`roles grant --create`; with `compose.pgbouncer.yml` it also writes PgBouncer's
   `auth_file`). The other services run with `MIGRATE_ON_START=false`.
5. **Make keys** (see [Tenants and keys](tenants-and-keys.md#where-to-run-the-commands)) in the
   schema owner's service, whose `DATABASE_PASSWORD` must be set for the run (in `.env` or
   exported); the API's role may not write keys or tenants. In `local` and `gpu-vm`:

    ```sh
    docker compose run --rm --no-deps migrate specivo-speech keys create --tenant main \
      --create-tenant --name uploader --scopes batch
    ```

    In `cpu-server`:

    ```sh
    docker compose run --rm --no-deps speech-migrate specivo-speech keys create --tenant main \
      --create-tenant --name uploader --scopes batch
    ```

6. **Check** `GET /readyz`, then `GET /v1/capabilities` with the new key: it lists the models the
   workers registered.

Install the same models on every inference worker of a pool: the API routes only to models that
every live worker of the pool has. `DAEMON_WORKER_POOLS` in `.env` names the pools of the profile's
inference daemon (default `inference`), and `INFERENCE_POOLS` the ones the API plans for
([A pool of its own](gpu-machine.md#a-pool-of-its-own)).

## CPU server

`deploy/cpu-server/compose.yml` runs `speech-api`, `speech-realtime`, `speech-daemon`
(inference), `speech-media` (media) and `speech-housekeeper` (webhooks and retention, added in
0.2.0) from the `cpu` image, next to the host's other services:

- **Networks.** With your own PostgreSQL (the default) it uses three external networks you
  create once: `db_net` (`SPEECH_DB_NETWORK`, `speech_db` by default; reaches your
  PostgreSQL), `speech_net` (where clients call `http://speech-api:8000` and
  `http://speech-realtime:8000`; no port is published), and the media worker's own internal
  network, `MEDIA_DB_NETWORK` (`speech_media_db` by default), that holds only the database:

    ```sh
    docker network create --internal speech_media_db
    docker network connect speech_media_db <postgres or pooler container>
    ```

  Set `DATABASE_URL` to a host name the database has on those networks. With
  `compose.postgres.yml` both database networks are internal networks of the project, and
  nothing needs to be created for them; with `compose.pgbouncer.yml` alone the media network is,
  and only PgBouncer reaches your server, over `db_net`. The inference
  daemon shares that internal network with the media worker (no way out), and only
  `speech-housekeeper` is on the project's `default` network, its way out to webhook
  receivers.
- **Metrics networks** (added in 0.4.0). Each service also gets an internal metrics network of
  its own (`speech_metrics_<service>`, created by `up`) that only it and Prometheus join.
- **Resources.** Hard memory limits (swap equal to memory), a raised out-of-memory score, and a
  low CPU weight for the batch daemon, so realtime requests and the host's other services keep
  priority. Adjust the `cpus` and `mem_limit` values to your server; see the memory sizing below.
  The sizes that go with them (`WHISPER_THREADS`, `TORCH_NUM_THREADS`, `WHISPER_BATCH_SIZE`,
  `REALTIME_MEMORY_BUDGET_MB`, `WORKER_MEMORY_BUDGET_MB`) are written in the cpu-server compose
  file, not read from `.env`: change them there, together with the limits.
- **Probes.** Every service sets `METRICS_PORT=9400` (never published) for Prometheus and its
  health check; `deploy/observability` scrapes those ports over each service's own metrics
  network ([Monitoring](monitoring.md#the-metrics-networks)).
- **Blobs** are the named volume `blobs`, or `$SPEECH_DATA_DIR/blobs` when you set
  [`SPEECH_DATA_DIR`](data-directory.md). For S3-compatible storage set `BLOB_STORE=s3` and the
  `S3_*` settings in `.env` and drop the `blobs` mounts; the media worker then also needs the S3
  endpoint on its network.
- **A pooler of your own:** set `DATABASE_POOLER` to its mode and `MIGRATION_DATABASE_URL` to a
  direct route for `migrate`. In transaction mode the daemons poll for new jobs every
  `QUEUE_POLL_SECS` instead of waiting for a notification
  ([Poolers](database.md#poolers)).

### Memory sizing

Each worker counts the catalogue's `memory_mb` of its loaded models (the "Memory (loaded +
decode)" column of `MODELS.md`, or `GET /v1/capabilities`) against a budget, and leaves room for
the `decode_mb` of the models the running job uses (the largest of them, not the sum). It does not
register a model whose `memory_mb` plus `decode_mb` is larger than its budget, so nothing is
routed to it; a request that no worker can serve is refused at submit with `422
model_unavailable`. Size each worker for the models it runs:

- **`speech-daemon`.** The budget is the loaded models of one job (its recogniser, Silero VAD
  50 MB, with word timings the aligner of its language, `wav2vec2-base-960h-en` 1150 MB, with
  speakers `pyannote-community-1` 150 MB) plus the largest decode memory among them, and
  `mem_limit` (and `memswap_limit`) the budget plus about 1.5 GB for the process itself. Whisper's
  decode memory follows `WHISPER_BATCH_SIZE` (the catalogue figure is for 16): the example sets
  `4`, which a CPU does not notice and which cuts whisper-small's decode from 8400 to 2100 MB. The
  example sets `WORKER_MEMORY_BUDGET_MB: "8600"` and `mem_limit: 10g`: `whisper-small` (1150),
  the VAD, the English aligner and pyannote hold 2500 MB, and pyannote's 5200 MB decode is the
  largest. For a smaller server, `whisper-base` with the VAD and the English aligner: a budget of
  `3200` and `mem_limit: 5g` (`7300` and `9g` when jobs ask for speakers). With speakers, at a batch of 4,
  `whisper-medium` needs `8500` and `mem_limit: 10g`, `whisper-large-v3-turbo` `8600` and `10g`,
  `whisper-large-v3` `9500` and `11g`; without speakers, `whisper-large-v3` needs `6700` and `8g`.
  When the models do not all fit at once, the pool unloads one before it loads the next; the job still runs, but slower. With `0`, the budget is 75 % of the memory limit (see below). That is too little on a small container: on a limit of 2560 MB it is 1920 MB, less than `gigaam-v4-ctc` needs (1450 loaded and 950 decode), so that worker does not register it at all. Set the budget yourself, as the example does, when you size a container for particular models.
- **`speech-realtime`.** `REALTIME_MEMORY_BUDGET_MB` must hold every pinned model
  (`REALTIME_MODELS`) together plus the largest `decode_mb` among them, and `mem_limit` the
  budget plus about 1 GB. The example pins `gigaam-v4-ctc` in a budget of `2400` (1450 loaded, 950
  decode) and `mem_limit: 3500m`; it decodes windows of at most 30 s, which need far less than the
  950 MB of a 20-minute file. A pinned Whisper model counts its decode for one window. A pinned
  model that does not fit keeps the worker not ready (`/readyz` 503) with a log line that says why.
- **Where the limit comes from.** With `0`, the daemon reads the memory limit of its own cgroup
  and of every cgroup above it, and takes the smallest: a container's `mem_limit`, and since
  0.3.0 also the `MemoryMax=` of a systemd unit running the daemon natively (found through
  `/proc/self/cgroup`) or of the slice above it. The start-up log says which: `75% of the
  container's limit (N MB)`. Without any limit it is 75 % of the machine's memory.
- **The allocator.** The `cpu` image sets `MALLOC_ARENA_MAX=2` and `MALLOC_TRIM_THRESHOLD_=131072`
  (since 0.3.0): glibc keeps freed memory in per-thread arenas by default, which the container's
  limit counts, so an unloaded model gave little memory back. Override both in the service's
  `environment:` to tune them. The figures below keep them: the settings hold about 240 MB less
  anonymous memory once the models are loaded and about 40 MB less after they are unloaded, and
  the runs agree more closely with each other.

  | Point (container cgroup, MB) | With the settings: anonymous / total | Without: anonymous / total |
  |---|---|---|
  | Before the first job (no model loaded) | 220 / 328 | 223 / 335 |
  | Right after the last model loaded (the job still running) | 873 / 1337 | 1117 / 1516 |
  | After the job (models still loaded) | 957 / 1288 | 997 / 1247 |
  | After unload (30 s without use) | 598 / 938 | 635 / 895 |

  After the unload the anonymous memory is lower with the settings, but the total is slightly
  higher (938 against 895 MB): the difference lies outside anonymous memory, in the rest of the
  container's cgroup memory (page cache and other non-anonymous memory).

  Measured on arm64 Linux in Docker Desktop (a VM of 6 vCPUs and 3.9 GB), with `whisper-base`
  (int8, CPU), `silero-vad-v6` and the English aligner `wav2vec2-base-960h-en`: one synthetic
  recording of 105 s with word timings, three runs of each setting. The daemon ran from the `cpu`
  image with `MODEL_IDLE_UNLOAD_SECS=30`, and its cgroup's `memory.current` (total, including the
  page cache of the model files) and the `anon` line of `memory.stat` (anonymous memory) were read
  at each point. "Without" starts the daemon with `env -u MALLOC_ARENA_MAX -u
  MALLOC_TRIM_THRESHOLD_`, so the process has neither variable. The figures are means of three
  runs; the total varies by a few hundred MB between runs, the anonymous memory by less.
- **Threads.** Keep `WHISPER_THREADS` and `TORCH_NUM_THREADS` at most the container's `cpus` (the
  example sets `2` on both workers). `TORCH_NUM_THREADS` limits every torch model of the process
  (GigaAM, the aligners, pyannote); without it they follow the host's cores, not the
  container's allowance.

The CPU figures are measured on an arm64 CPU (int8 CTranslate2, float32 torch); a Linux amd64
image differs a little, so keep the margin and watch the container's peak memory once. The CUDA
figures are measured on an H100, except for a few estimates
([Models](models.md#the-catalogues-memory-figures)). Once you have measured a model on your hardware, correct its figures in a
catalogue overlay (`MODELS_OVERLAY_DIR`, see
[Models](models.md#adding-or-changing-models-the-overlay); restate `memory_mb` and `decode_mb`
together) instead of raising the limits. How to measure:
[Measuring a model's memory](../development/measuring-model-memory.md).

## GPU machine

`deploy/gpu-vm/compose.yml` runs the API, a CUDA inference daemon, a media worker and the
housekeeper on one machine, usually with the bundled PostgreSQL
(`COMPOSE_FILE=compose.yml:compose.postgres.yml`). It needs the NVIDIA container toolkit.

- The API is published on `127.0.0.1`, port `HTTP_PORT` (8000 by default): only this machine
  reaches it, such as a reverse proxy with TLS that runs on the host. To reach it from elsewhere, set
  `HTTP_BIND` in `.env` to the address of one interface (a private network or a VPN), or to
  `0.0.0.0` for all of them. Docker publishes past the host's own firewall rules (`ufw`,
  `firewalld`), and the API speaks plain HTTP, so do not open it to the internet without TLS in
  front.
- Install models with `--device cuda` so converted models get the GPU quantization.
- Gated models such as `pyannote-community-1` need their terms accepted on the model hub and a
  token for the install command only:
  `docker compose run --rm -e HF_TOKEN models install pyannote-community-1 --accept-terms pyannote-community-1`.
- Blobs are a named volume, or `$SPEECH_DATA_DIR/blobs`; for daemons on several hosts use
  S3-compatible storage.
- `IDLE_EXIT_AFTER_SECS` makes the daemon exit when it has no work, for a machine you start on
  demand; `deploy/gpu-vm/compose.pool.yml` runs only the daemon against an always-on deployment.
  Both are described on [The GPU machine](gpu-machine.md).

## Local development

`make dev-up` starts `deploy/local/compose.yml` with `compose.postgres.yml` as the compose
project `specivo-speech-dev`:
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
