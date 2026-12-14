# The GPU machine

Added in 0.3.0. Two ways to run the CUDA inference daemon, and how to let a machine that you
start on demand switch itself off when there is no work. Both need the NVIDIA container toolkit
on the host and the `cuda` image (`docker compose build`).

| | Standalone | Remote pool |
|---|---|---|
| Compose file | `deploy/gpu-vm/compose.yml`, usually with `compose.postgres.yml` | `deploy/gpu-vm/compose.pool.yml` |
| Runs | PostgreSQL, API, GPU daemon, media worker, housekeeper | the GPU daemon only |
| Database | the bundled container, or your own server | the always-on deployment's, over a private link |
| Blobs | a folder or S3 | S3-compatible storage, required |
| When the machine is off | the queue is unreachable too | the queue stays up; jobs wait |

Use the remote pool when a CPU server is on all the time: clients keep talking to it, a job
that needs the GPU waits in the queue, and the GPU machine joins when it is started.

## Remote pool

The always-on deployment (for example `deploy/cpu-server`) keeps the API, the database, the media
worker, the housekeeper and the blob store. It must provide:

- **PostgreSQL, or its PgBouncer, reachable from the GPU machine** over a private link: a VPN,
  a private network or a tunnel. The compose file asks for TLS by default
  (`PGSSLMODE=verify-full`, `PGSSLROOTCERT=system`: the system's certificate authorities; a
  parameter in `DATABASE_URL` wins); set `PGSSLROOTCERT` to the path of a mounted file for a
  private authority, or `PGSSLMODE=disable` on a link that is private and already encrypted.
  Through the always-on side's PgBouncer, turn on its client TLS
  (`PGBOUNCER_CLIENT_TLS_SSLMODE=require` with a key and certificate), publish its port on a
  private address only, and set `DATABASE_POOLER` here to its pool mode
  ([A remote GPU pool](database.md#a-remote-gpu-pool)).
- **The `speech_worker` role** (`DB_ROLE_PREFIX`) with its password. The always-on side's
  `migrate` service makes it ([Database roles](../security/database-roles.md)). The GPU machine
  gets that one password, `SPEECH_DB_PASSWORD_WORKER`, and never the schema owner's or another
  role's.
- **S3-compatible object storage**, the same bucket on both sides. A local blob directory cannot
  be shared by two hosts ([Blob storage](blob-storage.md)). On the always-on side set
  `BLOB_STORE=s3` and drop the `blobs` mounts.
- **The models of its pool installed.** The API routes a job only to models that every live
  worker of a pool has. With [a pool of its own](#a-pool-of-its-own) the GPU machine has its own
  set; while it shares one pool with other inference workers, install the same models on all.

On the GPU machine, in `deploy/gpu-vm/`, create `.env` with at least:

```
DATABASE_URL=postgresql://db.example.test:5432/speech   # the always-on database, over the private link
#DATABASE_POOLER=transaction         # through PgBouncer: its pool mode
SPEECH_DB_PASSWORD_WORKER=...
S3_BUCKET=speech-blobs
S3_ENDPOINT_URL=https://s3.example.test
S3_ACCESS_KEY_ID=...
S3_SECRET_ACCESS_KEY=...
SPEECH_DATA_DIR=/srv/speech          # models live in $SPEECH_DATA_DIR/models
#DAEMON_WORKER_POOLS=gpu             # next to a CPU daemon: see "A pool of its own"
IDLE_EXIT_AFTER_SECS=900             # see below; 0 never exits
```

The pool has no webhook key and no way out, so `REMOTE_ENGINES_ENABLED` is pinned to `false` in its
compose file: remote engines run on the always-on server, not here.

This machine registers none of the remote models. In a pool of its own that changes nothing for the
workers of the other pools: their remote models stay available. Inside one pool the limit holds:
while this machine is live in a pool it shares with workers that have remote engines on, the API
stops offering that pool's remote models, since routing offers only what every live worker of the
pool has, and requests for them are refused until this machine stops.

Then install models and start:

```sh
sudo mkdir -p /srv/speech/models && sudo chown -R 10005:10005 /srv/speech/models
docker compose -f compose.pool.yml build
docker compose -f compose.pool.yml run --rm models install whisper-large-v3 silero-vad-v6 --device cuda
docker compose -f compose.pool.yml up -d
```

The daemon registers in `workers`; `GET /v1/admin/status` on the API shows it with its version.

Without further settings every inference worker, CPU or GPU, claims from the one `inference` pool.
That fits a GPU machine that is the only inference worker. Next to a CPU daemon either may take any
job, so give each a pool of its own.

## A pool of its own

Added in 0.4.0. With two inference pools the API decides at submit which of them runs a job. The
compose files need no edit; set this in the two `.env` files:

```
# The always-on side (deploy/cpu-server)
DAEMON_WORKER_POOLS=cpu
INFERENCE_POOLS=gpu:on_demand,cpu

# The GPU machine (deploy/gpu-vm/compose.pool.yml)
DAEMON_WORKER_POOLS=gpu
```

`DAEMON_WORKER_POOLS` is what the compose examples call the inference daemon's `WORKER_POOLS`
(default `inference`); outside compose set `WORKER_POOLS=gpu`. The names are yours.
`INFERENCE_POOLS` is read by the API and the housekeeper.

How a job gets its pool:

- One worker runs every stage of a job, so each pool is judged on its own: the models that every
  live worker **of that pool** has. The two sides may have different models installed.
- Among the pools that can run the request these decide, in this order: a pinned model or a
  [routing rule](models.md#choosing-models-routing-rules), the nearest tier, a local recogniser before
  a remote one, the pool where fewer `preferred` stages (word timings, diarization) are missing, and
  the order in `INFERENCE_POOLS`. With large models on the GPU and small ones on the CPU,
  `tier: accurate` goes to the GPU and `tier: fast` to the CPU; what both could run equally well
  goes to the first pool. A CPU pool without a diarizer still takes `tier: fast` jobs that only
  prefer speakers: install the aligners and the diarizer in both pools, or let clients require them.
- The job keeps its pool (`plan.pool` in `GET /v1/jobs/{id}`). It is not moved when the other pool
  is idle, and a retry runs in the same pool.

`:on_demand` marks a pool whose machine is started when work waits. While none of its workers is
alive, the API plans with the models its last worker had; the job is accepted and waits in the
queue. Start the machine once after you set this up, and again after you change its models, so that
the API knows them. The record of each pool's last worker is kept however long the machine stays
off (`WORKER_ROWS_KEEP_DAYS` does not delete it).

A pool without the flag is never chosen while it has no live worker, for example while the CPU daemon
restarts. What the other pool can run goes there meanwhile, so a `tier: fast` job may be planned for
the GPU and wait for it (a routing rule does not prevent that, since a rule whose model is away is
passed over; a request that pins a model only the CPU pool has is never sent to the GPU). What only the missing pool could run is
answered `503 not_ready`, and the client retries. Remove a pool that is gone for good from
`INFERENCE_POOLS`: as long as it is named, requests for its models get that 503 for ever, not a 422
that says they cannot run.

`GET /v1/capabilities` shows an on-demand pool without a worker as `available: on_demand` with
`workers: 0`, and leaves a missing pool without the flag out;
`specivo-speech doctor` in the API's container checks the two sides against each other
([`inference_pools`](doctor.md#checks)).

**A pool that does not come back.** Jobs queued for a pool stay queued until a worker claims from it.
When the GPU machine is gone for good, let another worker serve its pool too, for example
`DAEMON_WORKER_POOLS=cpu,gpu` on the CPU server (that worker needs the models those jobs were
planned with; a job whose model is missing fails), and take `gpu` out of `INFERENCE_POOLS` so that no
new job is planned for it. While that worker serves both pools, a `gpu` job is planned on the models
every live worker of `gpu` has, its own too. Helping out does not change what the API knows of a GPU
machine that is off: the last worker that served `gpu` alone counts before one that served it next
to another pool. The same holds for jobs still queued in `inference` when you rename the
pools: keep `inference` among the pools of one daemon (`DAEMON_WORKER_POOLS=cpu,inference`) until
they are done.

## Standalone

`deploy/gpu-vm/compose.yml` runs everything on the one machine; with
`COMPOSE_FILE=compose.yml:compose.postgres.yml` in `.env` it runs PostgreSQL there too
([The database](database.md)). It is the simplest setup, and the right one when the machine is on all the time. When it is switched off the
API is gone with it, so clients must be able to start it.

## Idle exit

`IDLE_EXIT_AFTER_SECS` (default `0`, never) makes the inference or media daemon exit with `IDLE_EXIT_CODE` (default `0`; `99` in the GPU profiles, and it must be 0 or 3 to 124: 1 and 2 are taken, 125 and up too). Only that exit carries the code: a stop, a redeploy or a failure never does. The exit happens
after that many seconds without a job. The count starts when the daemon starts and again at the
end of each job. The daemon stops as on SIGTERM (its row in `workers` is marked stopped). The
`gpu-vm` and pool compose files give the GPU daemon no restart policy (`restart: "no"`), so the
exit leaves the container stopped. Only the GPU daemon takes the idle exit: the media worker of
every profile and the `cpu-server` daemon pin `IDLE_EXIT_AFTER_SECS` to `0` in their compose files,
and `cpu-server` restarts its services with `restart: unless-stopped`.

The service never powers a host off and has no endpoint for it. What an idle exit means for the
machine is decided by a unit on the host. `deploy/gpu-vm/systemd/` holds an example:

| File | What it does |
|---|---|
| `speech-gpu.service` | Starts the daemon through `run-gpu-daemon.sh` and follows it. Ends successfully on an idle exit; a manual `systemctl stop`, or a failure, is not one |
| `run-gpu-daemon.sh` | `docker compose up -d daemon`, waits for the container, and marks an idle exit with `/run/speech-gpu-idle`: the container exits with its `IDLE_EXIT_CODE` (set to 99 in `compose.pool.yml`), which the script reads from the container itself. A stop, a redeploy or a failure never has that code, so it never leaves the marker |
| `speech-gpu-idle.service` | Runs after an idle exit only, and powers the machine off as its example. Check your provider's billing first: some bill a powered-off machine until it is deleted. If yours does, the action deletes the machine through the provider's API or CLI, with the models kept on a separate volume or in a snapshot. Replace its `ExecStart` for your provider (stop or delete the instance through its CLI, scale a group to zero, or only log) |

The units are for `compose.pool.yml`; with the standalone file the whole stack would stop with the
daemon. A crash restarts the unit up to three times in an hour (`Restart=on-failure`,
`StartLimitIntervalSec=3600`), then it fails: add an `OnFailure=` unit that alerts or stops the machine if an idle billed machine is a
risk for you. Install them as the comments in `speech-gpu.service` say, then `systemctl enable speech-gpu.service`.
Check what happens with `IDLE_EXIT_AFTER_SECS=60` and the `poweroff` line commented out (the
action only logs), before you rely on it: the marker file `/run/speech-gpu-idle` must appear after
an idle exit and not after `systemctl stop`.

Starting the machine when work arrives is the job of a scaler outside the service. It can read
`speech_jobs_queued{pool="inference"}` (with a pool of its own, `pool="gpu"`) from the housekeeper's probe port (`METRICS_PORT`;
`deploy/observability/targets/` lists the scrape targets) or the queue per pool from
`GET /v1/admin/status`, and start the machine through the provider. A job queued for a pool without
a live worker waits. A new one is accepted only while its models are known: with `:on_demand`
([above](#a-pool-of-its-own)), or while another worker of the pool is alive; else the answer is
`503 not_ready`.

## Memory on the GPU machine

The CUDA budget is `WORKER_GPU_MEMORY_BUDGET_MB` (0: 90 % of the card). A model that is unloaded,
after `MODEL_IDLE_UNLOAD_SECS` or to make room for another, gives its memory on the card back. What
stays until the daemon ends is the CUDA context of the process and its libraries, about 0.5 to
0.8 GB: `nvidia-smi` shows it although no model is loaded.

What fits 90 % of a card, calculated from the catalogue's figures, with the default Whisper batch
of 16 and float16:

| Card | A recogniser alone | Loaded together with a large aligner and the speaker model |
|---|---|---|
| 8 GB | `whisper-large-v3-turbo` and smaller | `whisper-base` |
| 12 GB | the same; the two large-v3 models with `WHISPER_BATCH_SIZE=12` | `whisper-small` |
| 16 GB | all | `whisper-large-v3-turbo` and smaller |
| 20 GB and more | all | all |

A job may ask for more than fits together: the daemon then unloads one model to load the next, which
costs loading time in every job. A smaller `WHISPER_BATCH_SIZE` needs less memory to decode.

## What's next

- [The data directory](data-directory.md)
- [Deployment profiles](deployment-profiles.md)
- [Hardening checklist](hardening.md)
