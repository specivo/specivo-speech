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

No images are published yet. Build them from a release tag:

```sh
git clone https://github.com/specivo/specivo-speech.git
cd specivo-speech
git checkout v0.1.0
docker build --target api  -t specivo/specivo-speech:0.1.0-api  .
docker build --target cpu --build-arg CPU_ENGINE_EXTRA=daemon-cpu \
  -t specivo/specivo-speech:0.1.0-cpu .
docker build --target cuda -t specivo/specivo-speech:0.1.0-cuda .   # GPU only
```

Without the build argument the `cpu` image carries only GigaAM: enough for the realtime worker
and Russian recognition, but Whisper, the aligners, diarization and voice activity detection
never load on it, and jobs that need them are refused at submit. Build it with
`CPU_ENGINE_EXTRA=daemon-cpu` whenever it runs an inference daemon or the `models` service, as
in `cpu-server`. The `local` example already does. The `cuda` image carries the batch engines
for the GPU (Whisper, aligners, pyannote) but no GigaAM and no HTTP server, so it runs only
inference daemons.

The `local` and `gpu-vm` examples build the images themselves (`docker compose build`). The
`cpu-server` example uses one image for every service, `${SPECIVO_SPEECH_IMAGE}:${IMAGE_TAG}`
(`specivo/specivo-speech` by default), so tag the `cpu` build accordingly and set `IMAGE_TAG` in
`.env`.

## Every profile

1. **Configuration.** How settings reach the processes differs by example:
    - `cpu-server` passes a `.env` file next to the compose file into every container
      (`env_file`). Copy `.env.example` from the repository root to it, set at least
      `POSTGRES_PASSWORD`, and set `DEVICE=cpu`: `.env.example` sets `DEVICE=cuda`, and the
      realtime worker would otherwise try to load its model on a GPU.
    - `gpu-vm` reads `.env` only to fill the `${...}` values in the compose file
      (`POSTGRES_PASSWORD`, `HF_TOKEN`, `ROUTING_RULES`, `MAX_UPLOAD_BYTES`, `MODELS_HOST_DIR`,
      `DEVICE`, `COMPUTE_TYPE`). Any other setting, such as `S3_*` or `MAX_FILE_RETRIES`, goes
      into the `environment:` of each service that needs it.
    - `local` needs no `.env`: it runs with `ENVIRONMENT=development` and the development
      password.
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

    In `cpu-server` also install the realtime worker's model, `gigaam-v4-ctc` by default
    (`REALTIME_MODEL`); its health check fails until it is there.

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
(inference) and `speech-media` (media) from the `cpu` image, next to the host's other services:

- **Networks.** It uses three external networks you create once: `db_net` (reaches your
  PostgreSQL), `speech_net` (where clients call `http://speech-api:8000` and
  `http://speech-realtime:8000`; no port is published), and the media worker's own internal
  network, `MEDIA_DB_NETWORK` (`speech_media_db` by default), that holds only the database:

    ```sh
    docker network create --internal speech_media_db
    docker network connect speech_media_db <postgres or pooler container>
    ```

  Set `POSTGRES_HOST` to a name the database has on that network.
- **Resources.** Hard memory limits (swap equal to memory), a raised out-of-memory score, and a
  low CPU weight for the batch daemon, so realtime requests and the host's other services keep
  priority. Adjust the `cpus` and `mem_limit` values to your server.
- **Blobs** are the named volume `blobs`. For S3-compatible storage set `BLOB_STORE=s3` and the
  `S3_*` settings in `.env` and drop the `blobs` mounts; the media worker then also needs the S3
  endpoint on its network.
- **Transaction pooler:** set `QUEUE_LISTEN=false` when PostgreSQL is reached through PgBouncer
  in transaction mode.

## GPU machine

`deploy/gpu-vm/compose.yml` runs PostgreSQL, the API, a CUDA inference daemon and a media worker
on one machine. It needs the NVIDIA container toolkit.

- The API publishes `HTTP_PORT` (8000 by default). Put TLS in front of it.
- Install models with `--device cuda` so converted models get the GPU quantization.
- Gated models such as `pyannote-community-1` need their terms accepted on the model hub and a
  token for the install command only:
  `docker compose run --rm -e HF_TOKEN models install pyannote-community-1 --accept-terms pyannote-community-1`.
- Blobs are a named volume; for daemons on several hosts use S3-compatible storage.

## Local development

`make dev-up` starts `deploy/local/compose.yml` as the compose project `specivo-speech-dev`:
PostgreSQL on `127.0.0.1:5454`, the API on `127.0.0.1:8037`, and with
`PROFILES="--profile realtime --profile daemon"` the realtime worker on `127.0.0.1:8038`, an
inference daemon and a media worker. `make dev-key` makes a development key. See
[Getting started](../getting-started.md).

## Upgrading

Until the first releases settle, read the `CHANGELOG.md` of the new release before you upgrade.
The usual order: build the new images, stop the daemons (they hand their jobs back), migrate
(`specivo-speech migrate`, or let the API do it at start), start the API, then the workers.
Workers reporting an older version show in `GET /v1/admin/status`.

## What's next

- [Models](models.md)
- [Tenants and keys](tenants-and-keys.md)
- [The media sandbox](../security/media-sandbox.md): the kernel and container settings the media
  worker needs.
