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
- **The same models installed** on the GPU machine and on every other inference worker: the API
  routes a job only to models every live inference worker has.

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
IDLE_EXIT_AFTER_SECS=900             # see below; 0 never exits
```

The pool has no webhook key and no way out, so `REMOTE_ENGINES_ENABLED` is pinned to `false` in its
compose file: remote engines run on the always-on server, not here.

Current behaviour, to plan for: while a pool machine with remote engines off is live, the API
stops offering remote models. Routing offers only the models that every live inference worker has
registered as loadable, and this machine registers none of the remote ones, so requests for them
are refused until the pool machine stops. The next branch changes this routing.

Then install models and start:

```sh
sudo mkdir -p /srv/speech/models && sudo chown -R 10005:10005 /srv/speech/models
docker compose -f compose.pool.yml build
docker compose -f compose.pool.yml run --rm models install whisper-large-v3 silero-vad-v6 --device cuda
docker compose -f compose.pool.yml up -d
```

The daemon registers in `workers`; `GET /v1/admin/status` on the API shows it with its version.

**Pools are not split by hardware in 0.3.0.** Every inference worker, CPU or GPU, claims from the
one `inference` pool, so a CPU daemon that is running may take a job before the GPU machine
does. To make the GPU the inference worker while it is up, stop the CPU server's `speech-daemon`
for that time, or run the GPU machine as the only inference worker. Separate `gpu` and `cpu`
pools are planned.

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
`speech_jobs_queued{pool="inference"}` from the housekeeper's probe port (`METRICS_PORT`;
`deploy/observability/targets/` lists the scrape targets) or the queue per pool from
`GET /v1/admin/status`, and start the machine through the provider. A job submitted while no
worker is alive waits in the queue; it is not refused.

## Memory on the GPU machine

The CUDA budget is `WORKER_GPU_MEMORY_BUDGET_MB` (0: 90 % of the card). Whether CTranslate2
releases a model's CUDA memory when the pool unloads it has not been checked on a card for this
release; if the card's memory does not go down after `MODEL_IDLE_UNLOAD_SECS`, restarting the
daemon frees it.

## What's next

- [The data directory](data-directory.md)
- [Deployment profiles](deployment-profiles.md)
- [Hardening checklist](hardening.md)
