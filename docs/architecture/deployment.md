# Deployment profiles

One codebase and one `Dockerfile` serve every profile. The `Dockerfile` has three targets,
all running as the non-root user with uid 10005:

| Target | Carries | Used for |
|---|---|---|
| `api` | The server, ffmpeg and the S3 client, no ML libraries | The API and the media worker |
| `cpu` | The server, ffmpeg and every CPU engine (Whisper, GigaAM, the aligners, pyannote, Silero VAD). With `--build-arg CPU_ENGINE_EXTRA=gigaam`, GigaAM alone: realtime only, no batch job | Any process: the realtime worker, CPU inference daemons, `models install` |
| `cuda` | ffmpeg and the batch engines with CUDA torch (Whisper, aligners, pyannote); no GigaAM, no HTTP server | GPU inference daemons, `models install` |

No image carries model weights. Models live in one host directory, mounted at `/models`
(read only for the workers), and are installed with `specivo-speech models install`.

The repository ships three compose examples in `deploy/`: `local` (development), `cpu-server`
and `gpu-vm`. They are examples to adapt, not a supported installer, and the project publishes
no container images: you build them from a release tag. How to run each profile is in
[Deployment profiles](../operators/deployment-profiles.md) of the operator guide; this page
shows how the processes are placed.

## Local development

`deploy/local/compose.yml`, started by `make dev-up`: PostgreSQL, the API and the housekeeper,
and on request the realtime worker (`--profile realtime`) and an inference daemon and a media
worker (`--profile daemon`). Every port is bound to `127.0.0.1` only.

## CPU server

`deploy/cpu-server/compose.yml`: one always-on server, shared with other services, with an
existing PostgreSQL server reached over an external network.

```mermaid
flowchart LR
  subgraph speech_net["network speech_net (external)"]
    CL["Clients on the same host"]
  end
  subgraph host["CPU server"]
    A["speech-api<br/>(cpu image)"]
    R["speech-realtime<br/>(pinned models)"]
    I["speech-daemon<br/>WORKER_POOLS=inference<br/>low CPU weight"]
    M["speech-media<br/>WORKER_POOLS=media<br/>ffmpeg only"]
    H["speech-housekeeper<br/>webhooks, retention"]
    MO["models<br/>(one-off, profile tools)"]
  end
  CL --> A
  CL --> R
  A --> DB[("PostgreSQL<br/>network db_net")]
  R --> DB
  I --> DBM
  M --> DBM[("PostgreSQL<br/>network speech_media_db<br/>(database only)")]
  H --> DB
  H -->|"internet: webhook receivers"| WH["Receivers"]
  A --- BL[("blobs volume<br/>or S3")]
  I --- BL
  M --- BL
  H --- BL
  I --- MD[("models dir :ro")]
  R --- MD
  MO -->|"writes"| MD
  MO -->|"internet: model hub"| NET["Model hub"]
```

- **No published ports.** Clients join the external network `speech_net` and call
  `http://speech-api:8000` and `http://speech-realtime:8000`.
- **Two daemons.** `speech-daemon` runs only the inference pool and never starts ffmpeg;
  `speech-media` runs only the media pool and loads no model. The media worker is on a network
  that holds only the database (`MEDIA_DB_NETWORK`, `speech_media_db` by default, created by the
  operator), so a file that took over a media tool cannot reach anything else.
- **The housekeeper** (added in 0.2.0) delivers webhooks and deletes what has expired. It is the
  only service with a way out (`default`); `speech-daemon` shares the media worker's internal
  database network.
- **One image.** Every service runs the `cpu` image; the ones that load models (the realtime
  worker, the daemon, `models`) set `DEVICE: cpu` themselves, whatever the shared `.env` says.
- **Limits.** Hard memory limits with swap equal to memory, a raised out-of-memory score, no
  capabilities, `no-new-privileges`, and the batch daemon at a low CPU weight, so realtime
  requests and the host's other services keep their latency while a long file runs. The
  daemon's limit and its `WORKER_MEMORY_BUDGET_MB` are sized for `whisper-small` with the VAD
  and an aligner ([Memory sizing](../operators/deployment-profiles.md#memory-sizing)).
- **Models.** The one-off `models` service is the only one that mounts the models directory
  writable and the only one meant to reach the internet. Keep `db_net` and `speech_net`
  without an outside route if the other services should stay offline.
- **Blobs** are a named volume shared by the API, both daemons and the housekeeper, or
  S3-compatible storage.
- **PostgreSQL** is an existing server. A direct connection and a transaction pooler both work;
  behind a transaction pooler set `QUEUE_LISTEN=false`.

## GPU machine

`deploy/gpu-vm/compose.yml`: one rented GPU machine that runs the whole stack, its own
PostgreSQL included. It needs the NVIDIA container toolkit.

```mermaid
flowchart LR
  CL["Clients"] -->|"HTTP_PORT"| A["api<br/>(api image)"]
  subgraph vm["GPU machine"]
    A
    I["daemon<br/>(cuda image)<br/>WORKER_POOLS=inference"]
    M["media<br/>(api image)<br/>WORKER_POOLS=media"]
    H["housekeeper<br/>(api image)"]
    PG[("postgres")]
    MO["models<br/>(one-off, cuda image)"]
  end
  A --> PG
  I -->|"internal network daemon_db"| PG
  M -->|"internal network media_db"| PG
  H --> PG
  H -->|"webhook receivers"| WH["Receivers"]
  A --- BL[("blobs volume")]
  I --- BL
  M --- BL
  I --- MD[("models dir :ro")]
  MO -->|"writes"| MD
```

- The API publishes one port (`HTTP_PORT`, 8000 by default); put TLS in front of it.
- The media worker and the inference daemon reach only PostgreSQL, each over an `internal`
  network. The housekeeper is the only service that reaches out (webhooks).
- No realtime worker in this profile.
- The queue lives on the machine: while it is switched off, nothing is accepted.

## Scaling out

The processes already scale past one machine, because they coordinate only through PostgreSQL
and the blob store:

- More API processes: stateless, behind a load balancer.
- More daemons: each claims with `FOR UPDATE SKIP LOCKED`; add media daemons per core and one
  inference daemon per GPU. Install the same models on every inference worker: a model only some
  workers have is not routed to.
- Daemons on more than one host need S3-compatible blob storage (`BLOB_STORE=s3`), since
  workers on several hosts cannot share a local directory safely.
- Rolling restarts are safe: a daemon that receives SIGTERM hands its job back without spending
  an attempt.
- Webhook delivery and the retention sweeps (added in 0.2.0) run in the housekeeper. One is
  enough; more share deliveries through the database and take turns at the sweeps. Only the
  housekeeper needs outbound internet access.

A deployment that runs several tenants migrates the schema as a separate step with the schema
owner's role (`specivo-speech migrate`) and runs the services with `MIGRATE_ON_START=false` and
a database role with data rights only.

## What is not built yet

Not part of the current release: a single-user local profile without PostgreSQL, a GPU worker
that exits when idle so the machine can be switched off, separate GPU and CPU pools on one
deployment, a reference multi-node setup, and published images.

## What's next

- [Deployment profiles](../operators/deployment-profiles.md): the commands to run each one.
- [The media sandbox](../security/media-sandbox.md): what the media worker's limits protect.
