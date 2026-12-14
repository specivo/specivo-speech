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
and `gpu-vm`, plus, since 0.3.0, `deploy/gpu-vm/compose.pool.yml` for a GPU machine that joins
an always-on deployment as a remote pool. They are examples to adapt, not a supported installer, and the project publishes
no container images: you build them from a release tag. How to run each profile is in
[Deployment profiles](../operators/deployment-profiles.md) of the operator guide; this page
shows how the processes are placed.

In each of `local`, `cpu-server` and `gpu-vm`, `compose.yml` holds the services and no
database; overlays add one. `compose.postgres.yml` runs a bundled PostgreSQL on internal
networks of the project, and `compose.pgbouncer.yml` puts PgBouncer in front of the bundled
server or your own. Without an overlay, `DATABASE_URL` names your own server, reached over
external networks. `COMPOSE_FILE` in `.env` picks the files
([The database](../operators/database.md)).

```mermaid
flowchart LR
  subgraph svc["compose.yml"]
    S["api, realtime, housekeeper, migrate"]
    D["daemon, media"]
  end
  subgraph bouncer["compose.pgbouncer.yml (optional)"]
    B["pgbouncer :6432"]
  end
  subgraph bundled["compose.postgres.yml, or your own server"]
    PG[("PostgreSQL")]
  end
  S -->|"db_net"| B
  D -->|"daemon_db, media_db"| B
  B -->|"db_net, TLS to another host"| PG
  S -.->|"migrate: direct"| PG
```

Without PgBouncer the services connect to PostgreSQL directly over the same networks.

## Local development

`deploy/local/compose.yml` with `compose.postgres.yml`, started by `make dev-up`: PostgreSQL,
the API and the housekeeper,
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
    MG["speech-migrate<br/>(one-off: migrate, roles grant)"]
  end
  MG --> DB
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
- **PostgreSQL** is an existing server by default; `compose.postgres.yml` bundles one, and
  `compose.pgbouncer.yml` adds PgBouncer. A direct connection, a session pooler and a
  transaction pooler all work; behind a pooler `DATABASE_POOLER` names its mode, and in
  transaction mode the daemons poll for new jobs instead of LISTEN.
- **Database roles** (added in 0.3.0). The one-off `speech-migrate` service runs `migrate` and
  `roles grant --create` as the schema owner before the others start; every other service
  connects as its own role with `MIGRATE_ON_START=false`. The services share one `env_file`, so
  each blanks the passwords it must not hold, and since 0.3.0 the webhook secret key too: only
  the API and the housekeeper get `SPEECH_SECRET_KEY`.
- **Health checks** (added in 0.3.0). Every service sets `METRICS_PORT=9400` (not published);
  the daemons, the media worker and the housekeeper are checked on its `/healthz`, the API and
  the realtime worker on their service port.
- **Metrics networks** (added in 0.4.0). Every service with a probe port also joins an internal
  network of its own, `speech_metrics_<service>`, that only it and Prometheus join; Prometheus
  joins those instead of the database networks, and the media worker shares no network with
  another service but the inference daemon's database network (left out of the diagram).

## GPU machine

`deploy/gpu-vm/compose.yml` with `compose.postgres.yml`: one rented GPU machine that runs the
whole stack, its own PostgreSQL included. It needs the NVIDIA container toolkit.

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

- The API publishes one port (`HTTP_PORT`, 8000 by default) on `127.0.0.1` (`HTTP_BIND`); put TLS
  in front of it.
- The media worker and the inference daemon reach only PostgreSQL, each over an `internal`
  network. The housekeeper is the only service that reaches out (webhooks, and fetches by URL when
  they are on).
- No realtime worker in this profile.
- The queue lives on the machine: while it is switched off, nothing is accepted.
- A one-off `migrate` service (added in 0.3.0) migrates and creates the process roles; the
  daemon has no capabilities, `no-new-privileges` and no restart policy.

## GPU machine as a remote pool

Added in 0.3.0. `deploy/gpu-vm/compose.pool.yml` runs only the CUDA inference daemon (and the
one-off `models`). It joins an always-on deployment, for example `cpu-server`, that keeps the
API, the database, the media worker, the housekeeper and the blob store. Clients keep calling
the always-on side; a job waits in the queue until the GPU machine is up.

```mermaid
flowchart LR
  CL["Clients"] --> A
  subgraph always["Always-on deployment (cpu-server)"]
    A["API"]
    M["media worker"]
    H["housekeeper"]
    DB[("PostgreSQL")]
  end
  S3[("S3-compatible<br/>blob store")]
  subgraph gpu["GPU machine, started on demand"]
    G["daemon (cuda image)<br/>WORKER_POOLS=gpu<br/>role speech_worker"]
    GM[("models dir :ro")]
    U["host units: speech-gpu.service,<br/>speech-gpu-idle.service"]
  end
  A --> DB
  M --> DB
  H --> DB
  A --- S3
  M --- S3
  H --- S3
  G -->|"private link, TLS<br/>(verify-full)"| DB
  G --- S3
  G --- GM
  U -->|"starts, watches the exit"| G
```

- **The database** (or its PgBouncer) is reached over a private link (a VPN, a private network,
  a tunnel), with TLS by default: `PGSSLMODE=verify-full` and `PGSSLROOTCERT=system` unless
  `DATABASE_URL` says otherwise. The GPU machine holds one secret for it: the `speech_worker` role's password,
  never the schema owner's.
- **Blobs** must be S3-compatible storage (`BLOB_STORE=s3` is set by the file): two hosts cannot
  share a local directory.
- **A pool of its own** (added in 0.4.0): with `WORKER_POOLS=gpu` here, `WORKER_POOLS=cpu` on the
  always-on daemon and `INFERENCE_POOLS=gpu:on_demand,cpu` on the API, the planner picks the pool of
  each job ([Pools](model-routing.md#pools)). While the machine is off its jobs are planned on the
  models it registered last. By default both daemons serve the one pool `inference`, and either
  may take any job.
- **Models**: a job is routed only to models every live worker of its pool has, so the GPU machine
  needs the same ones as the other workers of its pool, not as those of other pools.

### Idle exit

With `IDLE_EXIT_AFTER_SECS` set (default `0`, never), a daemon exits with `IDLE_EXIT_CODE` after
that many seconds without a job, counted from its start and from the end of each job, and marks
its worker row stopped as on SIGTERM. Only this exit uses that code (99 in the GPU profiles); a
stop signal, a redeploy or a failure exits as before (0, or the failure's own code). What the exit means for the machine is the host's decision: the
example units in `deploy/gpu-vm/systemd/` turn it into a shutdown.

```mermaid
sequenceDiagram
    participant S as speech-gpu.service
    participant D as daemon container
    participant I as speech-gpu-idle.service
    S->>D: compose up, then wait for the container
    Note over D: no job for IDLE_EXIT_AFTER_SECS
    D-->>S: exit code IDLE_EXIT_CODE
    S->>S: mark the idle exit (/run/speech-gpu-idle), exit 0 so the unit succeeds

    S->>I: OnSuccess, run only when the mark exists
    I->>I: the operator's action (poweroff in the example)
```

- A stop or a redeploy is not an idle exit: without the container's `IDLE_EXIT_CODE` (99 in the
  GPU profiles), the mark is not set and nothing powers off. A failure restarts the service (`Restart=on-failure`, 30 s
  apart, at most 3 starts in 15 minutes).
- The daemon itself never powers anything off, and the service has no endpoint that controls the
  host. Replace the action with what the provider needs (stopping the instance).
- Starting the machine when work waits is outside the service: a scaler can read
  `speech_jobs_queued` ([Monitoring](../operators/monitoring.md)) or `GET /v1/admin/status`.
- Do not set it where a restart policy brings the daemon back (`restart: unless-stopped` in
  `cpu-server`).

The steps are in [The GPU machine](../operators/gpu-machine.md).

## The data directory

Added in 0.3.0. `SPEECH_DATA_DIR` (compose only) puts the stored data in one host folder instead
of named volumes: `blobs` (mounted at `/data/blobs`), `models` (at `/models`) and, in `gpu-vm`
and `local`, PostgreSQL's data. The scratch space of the API, the CPU daemon and the media worker stays in named
volumes of their own. See
[The data directory](../operators/data-directory.md).

## The memory budget

A daemon's model budget (`WORKER_MEMORY_BUDGET_MB=0`) is 75 % of its memory limit. Since 0.3.0
the limit is the smallest over the process's own cgroup and its parents (read through
`/proc/self/cgroup`), so a daemon run natively under systemd's `MemoryMax=`, on its unit or a
slice above it, finds it as a container does. The start-up log line `Model memory budget` shows
what was found. See [Memory sizing](../operators/deployment-profiles.md#memory-sizing).

## Scaling out

The processes already scale past one machine, because they coordinate only through PostgreSQL
and the blob store:

- More API processes: stateless, behind a load balancer.
- More daemons: each claims with `FOR UPDATE SKIP LOCKED`; add media daemons per core and one
  inference daemon per GPU. Install the same models on every inference worker of a pool: a model only
  some of them have is not routed to. Workers on other hardware get a pool of their own
  (`INFERENCE_POOLS`).
- Daemons on more than one host need S3-compatible blob storage (`BLOB_STORE=s3`), since
  workers on several hosts cannot share a local directory safely.
- Rolling restarts are safe: a daemon that receives SIGTERM hands its job back without spending
  an attempt.
- Several media daemons each need a scratch volume of their own (`SCRATCH_DIR`): the room
  check before a copy is per daemon, not a reservation.
- Webhook delivery and the retention sweeps (added in 0.2.0) run in the housekeeper. One is
  enough; more share deliveries through the database and take turns at the sweeps (a run
  lease per sweep). Only the
  housekeeper needs outbound internet access.

Since 0.3.0 every example migrates as a separate step with the schema owner's role and runs the
services with `MIGRATE_ON_START=false`, each as its own database role
([Database roles](../security/database-roles.md)).

## One process on one computer

Added in 0.4.0. `specivo-speech local` runs the same parts in one process, for one person
([The local profile](../operators/local-profile.md)):

```mermaid
flowchart LR
  C["your programs"] -->|"127.0.0.1, API key"| A
  subgraph P["specivo-speech local"]
    A["API and /v1/recognize"]
    I["inference worker"]
    M["media worker"]
    H["housekeeper"]
    MP["one model pool"]
    A --- MP
    I --- MP
  end
  A --> D[("speech.db<br/>blobs/")]
  I --> D
  M --> D
  H --> D
```

- **SQLite** takes PostgreSQL's place. Every transaction takes the write lock when it begins, so
  the queue's claims need no row locks. The schema is the same, and the migrations after `0011`
  run on both databases.
- **Wake-ups** stay inside the process: the commit that queues a job wakes the worker.
- **One model pool** serves batch jobs and recognize calls. A call holds its model loaded while it
  runs and never unloads a model of the running job; on a model both use, the two take turns
  batch by batch.
- **Recovery at start.** The lock on the data directory proves that no other worker runs, so
  the jobs a crashed process left running go back to the queue at once, without waiting for their
  leases.

## What is not built yet

Not part of the current release: a scaler that starts a GPU machine when work waits, a reference
multi-node setup, and published images. The GPU compose files and the systemd units were
checked with `docker compose config` and by reading, not run on a GPU or systemd host.

## What's next

- [Deployment profiles](../operators/deployment-profiles.md): the commands to run each one.
- [The media sandbox](../security/media-sandbox.md): what the media worker's limits protect.
