# Production checklist

What to settle before a deployment serves real traffic. Each item links to the page that
explains it. The reasons behind the rules are on [Security model](../security/index.md).

## Build from a tag and scan what you build

No images are published. Build them from a release tag, never from a branch:

```sh
git checkout v0.4.0
docker build --target cpu -t specivo/specivo-speech:0.4.0-cpu .
```

- **Check the release.** Each GitHub release carries signed CycloneDX SBOMs with build
  provenance from the release workflow at that tag. Verify them as shown on
  [Supply chain](../security/supply-chain.md#verifying-a-release); the release notes name the
  commit the tag points to, which should be the commit you checked out.
- **Scan your own build.** The release gate scans the `api` image and the default `cpu` image
  (every CPU engine, since 0.2.0). The `cuda` image, and a `cpu` image built with another
  `CPU_ENGINE_EXTRA`, are not gated by the release, so scan them yourself from the checkout,
  where Trivy reads the repository's `trivy.yaml` and `.trivyignore`:

    ```sh
    trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed \
      --exit-code 1 specivo/specivo-speech:0.4.0-cpu
    ```

    `make trivy-image TARGET=api` (or `cpu`, or `cuda`) builds one target with its default
    build arguments and runs the same gate. Every accepted finding is listed in `.trivyignore`
    with its reason and an expiry date.
- **Rebuild for security fixes.** The images run `apt-get upgrade` at build time. Rebuild
  without the cache (`docker build --no-cache ...`) to pick up Debian's fixes, ffmpeg's included.

## Configuration

- Set a real `DATABASE_PASSWORD` (or `DATABASE_PASSWORD_FILE`). Keep `ENVIRONMENT=production`
  (the default): it refuses the development password.
- Never put `HF_TOKEN` in a `.env` file the services share. Only `models install` of a gated model
  needs it: `docker compose run --rm -e HF_TOKEN models install ...`.
- Set `SPEECH_SECRET_KEY` (`openssl rand -base64 48`) on the API and the housekeeper, as a secret
  like `DATABASE_PASSWORD`. Keep a copy: without it the stored webhook secrets cannot be opened,
  and every endpoint's secret has to be rotated. Rotate it with `SPEECH_PREVIOUS_SECRET_KEYS`.
- Decide the retention periods (`RETENTION_*`) before clients store data: the defaults delete
  uploads 24 hours after their last job and transcripts after 30 days
  ([Retention and deletion](retention.md)).
- Decide the tenant quotas before several tenants share the deployment: by default a tenant may
  queue 1000 jobs and nothing else is limited ([Quotas and limits](quotas.md)). Behind a proxy,
  list it in `FORWARDED_ALLOW_IPS`, so the failed-key throttle sees each client's address.
- A deployment shared by several tenants: set `EGRESS_TENANT_DEFAULT=none` and give each tenant
  that needs a private webhook receiver its own allowance ([Outbound requests](../security/egress.md)).
- Keep [fetch by URL](fetch-by-url.md) off unless you need it. With it on, list narrow prefixes, and
  give each tenant its own instead of `URL_FETCH_TENANT_DEFAULT=inherit`.
- Settings: [Settings](settings.md).

## Database

- **Choose the topology**: your own PostgreSQL server or the bundled one, directly or behind
  PgBouncer ([The database](database.md)). `DATABASE_URL` holds no credentials; the password
  goes in `DATABASE_PASSWORD` or `DATABASE_PASSWORD_FILE`.
- **Migrations as a release step**, for a deployment shared by several tenants: run
  `specivo-speech migrate` with the schema owner's role, and run the services with
  `MIGRATE_ON_START=false` and a role that has only `SELECT`, `INSERT`, `UPDATE` and `DELETE`.
  A process started against an old schema then refuses to start.
- **A timeout for stuck transactions** on the services' role, so a stuck client cannot hold row
  locks or block vacuum:

    ```sql
    ALTER ROLE speech_api SET idle_in_transaction_session_timeout = '60s';
    ```

    and the same for `speech_worker`, `speech_media`, `speech_realtime` and
    `speech_housekeeper`. Behind a pooler this is the only way to set it: never `options=` in
    `DATABASE_URL`.
- **Behind a pooler**, set `DATABASE_POOLER` to its mode (`session` or `transaction`) and give
  migrations a direct route in `MIGRATION_DATABASE_URL`. In transaction mode the daemons poll
  for new jobs every `QUEUE_POLL_SECS`; `QUEUE_LISTEN=true` there stops them at start.
- **Fit the connection budget**: the pools of every process, plus one listener per daemon when
  LISTEN is on, must stay below `max_connections` (or the pooler's limits)
  ([Connection budget](database.md#connection-budget)).
- The services connect with a 10 s connect timeout and TCP keepalives. They set no statement
  timeout.
- Back up the database and the blob store together: the rows point at the blobs. With
  [`SPEECH_DATA_DIR`](data-directory.md) the blobs are one folder on the host.

## Network and TLS

- Put TLS in front of the API and the realtime worker, and use TLS to PostgreSQL and the object
  store when they are not on the same private network: `sslmode=verify-full` in
  `DATABASE_URL`, and `PGBOUNCER_SERVER_TLS_SSLMODE=verify-full` for PgBouncer's link to a
  database on another host ([TLS](database.md#tls)). `doctor` fails a connection to a remote
  host without TLS.
- Publish no port for the workers or the database.
- Set `FORWARDED_ALLOW_IPS` to the proxy's address, and make the proxy overwrite
  `X-Forwarded-For`, not append to it. Keys restricted to networks rely on that header.
- Give the proxy its own limits: a body size of at least `MAX_UPLOAD_BYTES` plus 1 MiB, and body
  and read timeouts long enough for large uploads (in nginx: `client_max_body_size`,
  `client_body_timeout`, `proxy_read_timeout`).
- The API sends no CORS headers. Add CORS at the proxy only if a browser client really needs it.
- See [Behind a reverse proxy](index.md#behind-a-reverse-proxy).

## The media worker

Uploaded files are untrusted. They are opened only by the media worker, and only under the
sandbox. Keep its container as locked down as the compose examples have it:

- **Kernel:** Linux 6.7 or later with Landlock (`MEDIA_SANDBOX=required`, the default); 6.12 or
  later for signal scoping. See [Installation](installation.md#kernel).
- **Its own process:** run the media pool in a daemon of its own (`WORKER_POOLS=media`) and the
  model daemons with `WORKER_POOLS=inference`, so ffmpeg never runs next to the models.
- **Container:** non-root, a read-only root file system, `cap_drop: ALL`,
  `no-new-privileges`, a low `pids_limit` (64), a memory limit with no extra swap.
- **Scratch:** a disk-backed volume for `SCRATCH_DIR`, not tmpfs, with room for
  `MEDIA_MAX_OUTPUT_BYTES` (an edit's decoded audio sits there); a small private `/tmp`.
- **Network:** one that holds only the database, or its pooler, and the S3 endpoint when you use
  S3. Landlock does not block UDP, Unix sockets with a path, or netlink, so nothing else may be
  reachable from there.
- **No sockets:** never mount the Docker socket, the PostgreSQL socket directory or any other
  socket into the media or realtime containers.
- See [The media sandbox](../security/media-sandbox.md).
- Each process connects as its own database role with data rights only, and the services run
  with `MIGRATE_ON_START=false` ([Database roles](../security/database-roles.md)).
- Run `specivo-speech doctor --process <name> --strict` in every container after a deployment
  or an upgrade ([The doctor command](doctor.md)); the audit log records operator and API
  changes ([The audit log](../security/audit-log.md)).

The [Hardening checklist](hardening.md) maps every item of this section, and the container and
network items, to the `doctor` check that verifies it.

## Operator-only directories

The models directory (`MODELS_DIR`) and the catalogue overlay (`MODELS_OVERLAY_DIR`) decide what
code-bearing files the workers load. Only the operator may be able to change them:

- every file and directory in them, and every directory above them, belongs to the service's
  account (uid 10005 in the images) or root;
- nothing is writable by group or others, except a directory above them with the sticky bit,
  such as `/tmp`;
- no symbolic link inside leads out of the directory.

The processes check this at start and refuse to start otherwise, naming the paths. Fix it with:

```sh
sudo chown -R 10005:10005 DIR   # or root:root for a directory the workers only read
sudo chmod -R go-w DIR
```

Mount the models directory read-only into the workers (`MODELS_READ_ONLY=true`, the default),
and writable only into the one-off `models` service. The check cannot see ACLs beyond the mode
bits or owners a network mount fakes; keep those in order yourself. See
[Models and the overlay](../security/models.md).

## Models and licences

- Install the same models on every inference worker of a pool; the API routes only to models every
  live worker of the pool has. Give workers with other models
  [a pool of their own](gpu-machine.md#a-pool-of-its-own).
- Models whose weights are non-commercial or have no clear licence install only with
  `--accept-licence MODEL_ID`. Read the licence first. See [Models](models.md#installing).

## Storage

- Encrypt the blob store at rest: the store's server-side encryption, or an encrypted volume.
  Blobs are recordings and transcripts.
- Use S3-compatible storage once daemons run on more than one host.
- Keep `BLOB_ORPHAN_GRACE_SECS` above your longest upload plus clock skew. See
  [Blob storage](blob-storage.md).
- Use an unversioned S3 bucket, or a lifecycle rule that expires noncurrent versions; expire
  backups on a schedule that matches the retention periods. A deletion cannot reach either
  ([Retention and deletion](retention.md#what-a-deletion-cannot-reach)).

## Keys

- Make one tenant per client system and give each key the narrowest scopes.
- Keep the operator's key (`--operator`) in a tenant of its own, away from client systems.
- See [Tenants and keys](tenants-and-keys.md).

## Containers and shutdown

- Give each daemon a stop grace period above `WORKER_SHUTDOWN_GRACE_SECS` plus
  `WORKER_FINISH_GRACE_SECS` plus about 10 s (50 s in the compose examples), so a deploy hands
  jobs back instead of killing them.
- Give each HTTP service its own health check: `GET /healthz` on the API,
  `GET /readyz` on the realtime worker (every pinned model warm). The images declare none. Since
  0.3.0 the daemons and the housekeeper can have one too, on the probe port (`METRICS_PORT`), as
  the compose examples do ([Monitoring](monitoring.md#the-probe-port)).
- Keep at least one daemon running at all times: lease recovery runs in the daemons.
- Run every container with a read-only root file system, as the compose examples do (all but the
  GPU daemons), and give the API a disk volume for uploads ([Uploads](blob-storage.md#uploads)).
  Each container also needs a small writable `/tmp`: the images
  point matplotlib's cache there (`MPLCONFIGDIR=/tmp/matplotlib`).
- Run a housekeeper (`specivo-speech housekeeper`): webhook delivery, expiry, tenant purges and
  the blob sweep run only there. Give only it a way out to webhook receivers (outbound `443`);
  keep the daemons on internal networks ([Outbound requests](../security/egress.md)). A stop
  grace period of 30 s is enough for it.

## Watch

- Scrape the probe ports with Prometheus and start from the example dashboard and alert rules in
  `deploy/observability/` ([Monitoring](monitoring.md)).
- `GET /readyz` for load balancers; `GET /v1/admin/status` with the operator's key for the queue
  per pool and the live workers. `expired_leases` that stays above zero means no daemon is
  running the lease sweep; a worker with an older `version` than the API means a mixed release.
  Alert on a housekeeper whose `state` is `error` (a retention run had a failure) or that is
  missing from the list: without it nothing expires and no webhook is delivered.
- The logs carry ids, sizes, timings and error codes, never audio, text or file names. Ask
  clients for the `request_id` of a failed answer.
- `No free database connection (request <id>)` (a WARNING of the API or the realtime worker)
  means a request waited the pool's whole wait for a connection and was answered `503 busy`. By
  default the API keeps 10 connections plus 20 overflow with a 10 s wait, the realtime worker
  2 plus 4 with a 3 s wait; since 0.3.0 these are settings
  ([Connection pools](settings.md#connection-pools)). Seen often, it means the database or its
  pooler is too slow or has too few connections for the load.

## What's next

- [Upgrading](../upgrading.md)
- [Security model](../security/index.md)
