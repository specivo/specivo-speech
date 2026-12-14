# The queue

Jobs are rows of the `jobs` table in PostgreSQL. There is no message broker: the row already
has to exist for status, history and results, and the workload is a few claims per second at
most. This page describes the states, how a worker claims and holds a job, and every way a job
goes back to the queue.

## States

```mermaid
stateDiagram-v2
    [*] --> queued: submit
    queued --> running: claim, lease starts
    running --> running: heartbeat extends the lease
    running --> queued: handed over to the next pool (media to inference)
    running --> queued: hand-back on SIGTERM, no attempt spent
    running --> queued: lease expired, lease_losses + 1
    running --> queued: transient failure, attempts + 1, run_after = backoff
    running --> succeeded: result stored (transcript or outputs)
    running --> failed: permanent error, attempts exhausted, or MAX_LEASE_LOSSES reached
    running --> cancelled: cancel seen at the next safe point
    queued --> cancelled: cancel
    failed --> queued: POST /v1/jobs/{id}/retry
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
```

`queued`, `running`, `succeeded`, `failed` and `cancelled` are the only statuses; the set is
closed for all of `/v1`. While a job runs, `stage` says which step it is in (`preparing`, then
the stage names) and `progress` goes from 0 to 1.

## Claim

A daemon claims from the pools in `WORKER_POOLS`. A claim is one short transaction:

1. Select the best claimable job of the pool with `FOR UPDATE SKIP LOCKED`. Two workers never
   get the same row and never wait for each other.
2. Set `status=running`, `claimed_by=<worker id>` and `lease_expires_at=now + JOB_LEASE_SECS`.

A job is **claimable** when it is `queued` in the pool, its `run_after` has passed, its tenant
is active, and its tenant runs fewer jobs in that pool than its running limit. The worker id is
a random id per process start, registered in the `workers` table; no host name or process id is
involved. Ids are UUID v7, so `id` order is age order. A worker with several pools looks at each
pool's head and claims from the best one first.

### Order: priority with ageing

Added in 0.3.0. Jobs are taken in the order of their **effective priority** (high first), then
`run_after` (the time the job became claimable), then `id`. The effective priority is the job's
`priority` (0 to 9) plus one for every `PRIORITY_AGING_MINUTES` (30) it has been claimable, at
most 9. A low priority is delayed, never stuck behind a stream of higher ones. `0` turns ageing
off, and the order is then the plain `priority DESC, run_after, id` of 0.1.0 and 0.2.0. Times are
read on the database's clock. The `claimed` event records `wait_ms`, the wait from `run_after` to
the claim.

### The running limit

Added in 0.3.0. A tenant runs at most `max_running_jobs` jobs at once in one pool: its own quota
(`tenants set NAME --quota max_running_jobs=N`), else the deployment's `TENANT_MAX_RUNNING_JOBS`
(0, no limit). The tenants at their limit are read once per claim, from the running jobs only;
the queue read then skips their jobs row by row. The limit is soft: claims of one tenant at the
same moment each see the count before the others, and may pass it by the number of such claims.

### Tenant turns in the media pool

Added in 0.3.0. On a media pool of one worker that runs one job at a time, the running limit
never triggers (between two jobs the tenant runs none), and ageing does not reorder jobs of the
same priority. So one tenant's queue of conversions would keep every other tenant's media work,
a transcription's prepare stage included, waiting behind it. Each worker therefore remembers the
last `CLAIM_TENANT_TURNS` (8; 0 turns it off; at most 64) tenants it served in the `media` pool.
When the pool's best job belongs to one of them, the claim reads the best job of the other
tenants and takes it when its effective priority is at least as high. The most recently served
tenant is skipped longest, so waiting tenants are served round robin within a priority. The
memory is per worker and is lost on a restart; several media workers do not share it. The
`inference` pool keeps its order and its affinity.

```mermaid
flowchart TD
  S["Claim in pool P"] --> L["Read the tenants at their running limit in P<br/>(running jobs only)"]
  L --> H["Best claimable job: effective priority,<br/>then run_after, then id<br/>(skips those tenants and inactive ones)"]
  H --> T{"pool is media and the job's tenant<br/>is among the last CLAIM_TENANT_TURNS served?"}
  T -->|"no"| A{"inference pool with models loaded?"}
  T -->|"yes"| O["Best job of the other tenants"]
  O --> Q{"its effective priority at least as high?"}
  Q -->|"yes"| C["Claim that job"]
  Q -->|"no"| C2["Claim the head"]
  A -->|"yes"| F["Affinity: best match among the head's<br/>priority in CLAIM_AFFINITY_WINDOW"]
  A -->|"no"| C2
  F --> C
```

Every read keeps the index-ordered plan of the partial index on queued jobs (`ix_jobs_claim`:
`pool, priority DESC, run_after, id`, parked jobs left out): PostgreSQL reads the head of the queue in order and stops
at the first row it can lock (`Limit -> LockRows -> Index Scan`), never a join, a sort or a count
per queued row, so a claim stays fast however many jobs wait. With ageing, the claim reads the
head of each of the ten priorities (one index probe each), picks the best by effective priority
and claims it by id with `SKIP LOCKED`; when another worker took it meanwhile, it reads again. A
test checks this plan on a queue of 20 000 jobs.

**Affinity** (from 0.2.0). An inference worker that has models loaded first reads up to
`CLAIM_AFFINITY_WINDOW` (32) of the pool's best claimable jobs. Among those with the head's
priority, it claims the one whose plan uses the most of its loaded models (the recogniser counts
2, each aligner 1), the oldest of equals; when none scores above the head, it takes the head.
Priorities are never reordered, and once the head has been claimable for
`CLAIM_AFFINITY_MAX_SKIP_SECS` (120 s) it is taken as without affinity, so no job waits longer
than that beyond its turn. A job handed over from another pool counts as claimable from the
hand-over: the hand-over sets its `run_after` to that moment, so it also queues in the new pool
in hand-over order. If another worker takes the chosen job first, the claim takes the pool's
best job instead. The `media` pool has no affinity; `0` turns it off.

### Suspended tenants

`tenants suspend` parks the tenant's queued jobs in the same transaction: they stay `queued` with their priority, `run_after` and id, and get `parked_at`, which takes them out of
`ix_jobs_claim`, so a claim reads none of them however many there are. `tenants activate` clears it
and wakes the pools: the jobs are back in their earlier order, a backoff that has not ended still
runs. Their `run_after` moves on by the time they were parked, so ageing counts what a job waited before
and after, never the suspension: a backlog that returns does not overtake other tenants' higher
priorities. Both hold the tenant's row lock,
which every submit and retry takes first, so a job is either parked with the rest or refused with
`401`. A job that was running when its tenant was suspended runs on; if its worker gives it back
(a retry, a hand-back, the next stage in another pool), it is not parked, and the claim skips it by
its tenant's status until the tenant is active. Such a job (at most what was running) counts
the rest of the suspension as waiting; the pool ceiling and the longest-wait gauge leave it out
until then, and the activation wakes its pool as well.

## Lease and heartbeat

| Setting | Default | Meaning |
|---|---|---|
| `JOB_LEASE_SECS` | 90 | How long a claim holds without a heartbeat |
| `JOB_HEARTBEAT_SECS` | 30 | How often the worker extends the lease (at most half the lease) |
| `JOB_SWEEP_SECS` | 15 | How often each daemon looks for expired leases |
| `MAX_LEASE_LOSSES` | 3 | Lease losses after which a job fails with `worker_crashed` |

The job runs in a thread of its own, watched by a supervisor. The heartbeat runs on its own
database connection and extends the lease with an update that is conditional on `claimed_by`.
When the row is no longer the worker's (the lease expired and another worker took it, or the
job was deleted), the heartbeat stops and the job stops at its next safe point and drops its
result. The supervisor also treats a lease as lost when no heartbeat succeeded for a whole
lease, even if a heartbeat hangs.

Every write of a worker (progress, stage records, hand-over, the final result) is conditional
on `claimed_by`. Exactly-once is not promised: after a lease loss, the old worker may still be
working until it notices. Its writes then change nothing, because it no longer holds the
claim, and stage checkpoints go to keys that depend only on the job and the stage, so a stage
that ran twice leaves one checkpoint.

The heartbeat also brings news back: a cancel requested through the API is seen at the next
beat, and the job stops at its next safe point and ends `cancelled`.

## Every way back to `queued`

A running job returns to `queued` in exactly four ways, each counted separately:

| Way | Trigger | Counter | Spends an attempt | Limit |
|---|---|---|---|---|
| **Hand-over** | A stage finished and the next one belongs to another pool (media to inference) | `handovers + 1` | No | Fails with `handover_limit` past 4 moves |
| **Hand-back** | The worker got SIGTERM or SIGINT and the job could not finish in time | `handbacks + 1` | No | None: a deploy never fails a job |
| **Lease recovery** | The lease expired: the worker crashed, was killed for memory, or lost its host or database | `lease_losses + 1` | No | `MAX_LEASE_LOSSES` (3), then `failed` with `worker_crashed` |
| **Retry after a transient failure** | The job failed with an error that may pass | `attempts + 1`, `run_after` = backoff | Yes | `max_attempts` (`MAX_FILE_RETRIES` + 1, 3 by default), then `failed` |

When `cancel_requested` is set, each of these ends the job `cancelled` instead of queuing it
again.

### Hand-back on shutdown

On SIGTERM or SIGINT a daemon stops claiming at once. The running job then either:

- stops at its next safe point (before a model load, before recognition), or
- finishes within `WORKER_SHUTDOWN_GRACE_SECS` (30 s), with `WORKER_FINISH_GRACE_SECS` (10 s)
  more when it is already storing its result.

Otherwise the job is handed back: in one statement it becomes `queued`, the claim is cleared,
`handbacks` goes up by one, and `attempts` and `run_after` stay as they were. The job is free
for another worker at once, and finished stages are restored from their checkpoints, so a
hand-back repeats at most the stage in progress. A second signal hands back at once. The
compose examples give the daemon `stop_grace_period: 50s` for this. A model load or a transcription
step that has already started is left to finish; a running ffmpeg or ffprobe is killed.

### Lease recovery

Every daemon runs a lease recovery thread. Every `JOB_SWEEP_SECS` it finds running jobs whose
lease has expired (through an index on running jobs; lease and heartbeat columns are never
indexed, so their updates stay cheap) and recovers each in its own tenant's transaction, with
the lease checked again under the row lock. Recovery takes at most one lease. A job that loses
its lease `MAX_LEASE_LOSSES` times without ever failing cleanly most likely kills its worker
(memory), so it fails with `worker_crashed` instead of taking down the next worker.

### Retries and backoff

A transient failure sets `run_after` to a backoff: `RETRY_BACKOFF_SECS` (60 s), doubling up to
`RETRY_BACKOFF_MAX_SECS` (30 min), minus a random share of up to `RETRY_BACKOFF_JITTER` (0.2).
A delayed job is found by polling when its time comes. A permanent error (unreadable media, no
speech, a language no model covers) fails the job at once. `POST /v1/jobs/{id}/retry` puts a
failed job back with fresh counters and starts it from the first stage.

A failed job records `error = {code, message, stage, retryable}` with a fixed message per code;
the exception's own text goes only to the server log.

## Waking workers

Whatever makes a job claimable now (a new job, a hand-over, a hand-back, a recovered lease, a
retry request, a failure without delay) runs `pg_notify('speech_jobs_<pool>', '')` in the same
transaction. Each daemon listens on a dedicated connection outside its connection pool and
claims after every notification and after every reconnect. It also polls every
`QUEUE_POLL_SECS` (5 s), which finds delayed retries and covers any missed notification. Behind
a transaction pooler such as PgBouncer in transaction mode (`DATABASE_POOLER=transaction`) a
LISTEN would land on whichever server connection ran it, so the daemons do not listen and only
poll; `QUEUE_LISTEN` follows `DATABASE_POOLER` unless set, and `QUEUE_LISTEN=true` is refused
there ([Poolers](../operators/database.md#poolers)).

## Events

Every transition adds a row to `job_events`, readable as `GET /v1/jobs/{id}/events`: `created`,
`claimed`, `preparing`, `prepared`, `handed_over`, `stage_started`, `stage_retry`,
`stage_finished`, `stage_restored`, `retry_scheduled`, `handed_back`, `lease_lost`,
`cancel_requested`, `cancelled`, `retried`, `succeeded`, `failed`. Events carry ids, codes and
timings, never content.

## Webhook delivery

Added in 0.2.0. The housekeeper (`specivo-speech housekeeper`) runs the webhook dispatcher, unless
`WEBHOOK_DELIVERY_ENABLED=false`; the daemons make no outbound requests. Several housekeepers may
run at once. The dispatcher reuses the queue's patterns:

```mermaid
flowchart LR
  J["Transaction that ends a job"] -->|"same commit"| O[("outbox_events")]
  O -->|"fan-out: row lock, SKIP LOCKED"| D[("webhook_deliveries<br/>one per endpoint<br/>the routing picks")]
  D -->|"claim due rows<br/>lease, per-endpoint cap"| S["send: egress check,<br/>signed POST"]
  S -->|"2xx"| OK["succeeded"]
  S -->|"else"| R{"retries left?"}
  R -->|"yes"| D
  R -->|"no"| F["failed"]
```

1. **Outbox.** The transaction that ends a job (`succeeded`, `failed` for good, `cancelled`)
   writes one `outbox_events` row, so an event exists exactly when the job's end is committed.
   Since 0.3.0 a deletion writes `job.deleted` or `file.deleted` (and since 0.4.0
   `transcript.deleted`) in its own transaction, and the retention sweep writes
   `file.expiring`. A job's events carry the endpoint the job named (`webhook_endpoint_id`), copied when the event is written, so they keep their routing even
   after the job is deleted.
2. **Fan-out.** Every `WEBHOOK_POLL_SECS` the dispatcher takes a batch of up to 100 undispatched
   events. The tenants take turns in it: the oldest event of each, then the second of each, so a
   tenant's long backlog fills only the places the others leave. After a full batch the next one
   follows at once, with a claim (step 3) in between. Each event is taken
   with `FOR UPDATE SKIP LOCKED`, renders the job as `GET /v1/jobs/{id}` would, inserts the
   deliveries, and marks the event dispatched, all in one transaction. Since 0.3.0 the
   endpoints are chosen in this order: the endpoint the job named, alone (nothing when it is
   disabled, deleted or not subscribed); else the tenant's default endpoint, alone, when it
   subscribes to the type (nothing while it is disabled); else every enabled endpoint of the
   tenant subscribed to the type. An endpoint never gets an event from before it was
   registered. Two housekeepers never fan the same event out twice
   (a unique index on tenant, endpoint and event backs this up).
3. **Claim.** Due deliveries (`next_attempt_at` passed) are claimed like jobs: the rows get a
   lease token and a lease of `WEBHOOK_TIMEOUT_SECS` plus 30 s, the attempt is counted, and the endpoint rows are
   locked while counting what is in flight, so no endpoint gets more than
   `WEBHOOK_MAX_IN_FLIGHT_PER_ENDPOINT` requests at once across all housekeepers. Only that many
   of each endpoint's due deliveries are looked at, so a backlog at one endpoint never hides
   the others, and one tenant gets at most half of a housekeeper's `WEBHOOK_CONCURRENCY`. A housekeeper that dies
   mid-request leaves a lease that runs out; the delivery is then claimed again, or closed as
   `failed` (`internal_error`, not counted against the endpoint) when that was its last attempt.
4. **Send.** The URL is checked again ([Outbound requests](../security/egress.md)), the body is
   signed with the endpoint's secret (two signatures during a rotation), and the request runs
   in a pool of `WEBHOOK_CONCURRENCY` threads.
5. **Record**, conditional on the lease token: `succeeded`, or the next attempt after
   `WEBHOOK_RETRY_SCHEDULE`, or `failed` when the schedule is used up. The endpoint's
   `failing_since` is set on the first failure after a success and cleared by any success;
   after `WEBHOOK_DISABLE_AFTER_DAYS` of failures only, the endpoint is turned off. Failures
   that are the deployment's fault (`secret_unavailable`, `internal_error`) use up retries but
   do not count against the endpoint.
6. **Prune.** The housekeeper's retention sweep deletes finished deliveries and dispatched
   outbox events older than `WEBHOOK_DELIVERIES_KEEP_DAYS` in batches. Pending deliveries (of an endpoint
   that is turned off) are kept until they end.

The event names, payloads and bodies are defined once, in `core/webhook_events.py`, for every
process that writes or sends one.

Delivery is at least once: a request that reached the receiver but whose answer was lost (a
timeout, a housekeeper killed) is sent again with the same `webhook-id`.

### Webhooks of a suspended tenant

The fan-out and the claim serve active tenants only. While a tenant is suspended its events stay
undispatched and its deliveries stay `pending` and due, with the attempts they had; they take no
place in the batches, so other tenants' webhooks are not delayed, also not by the backlog once it
comes back. An attempt already under way is
finished and recorded. `tenants activate` sends what waited, without an age limit: the sweep
deletes only finished deliveries and dispatched events, so these rows stay for as long as the
suspension lasts. A job's event is rendered at that moment, from the job as it is then. The
activation also clears `failing_since` of the
tenant's endpoints, so a run of failures from before the suspension does not turn an endpoint off
at its first failure afterwards. `speech_webhook_pending` leaves these deliveries out meanwhile, and
`speech_webhook_suspended` counts them and the events.

Retention runs on for a suspended tenant: files that expire meanwhile are announced with
`file.deleted` after the activation, but get no `file.expiring`.

A tenant being purged (`deleting`) is never served again: its events and deliveries are deleted
with it, and the purge itself sends none.

## The housekeeper

Added in 0.2.0. `specivo-speech housekeeper` is a process of its own for the work that is not a
job. It loads no model and claims no job. Its threads:

| Thread | Every | What it does |
|---|---|---|
| `retention-sweep` | `HOUSEKEEPER_SWEEP_SECS` (300 s) | Deletes expired files, transcripts, job records, old file tombstones, receipts, `Idempotency-Key` records, expired `recognize_calls`, old webhook deliveries, and carries out tenant purges ([Retention and deletion](../operators/retention.md)). Since 0.3.0 it also writes the `file.expiring` events (step `expiry_notices`) and, as its last step, expires the audit log ([The audit log](../security/audit-log.md)) |
| `blob-sweep` | `BLOB_SWEEP_SECS` (3600 s) | Removes blobs without a row ([Blob storage](../operators/blob-storage.md)) |
| `webhooks` | `WEBHOOK_POLL_SECS` (2 s) | The dispatcher above |
| `url-fetch` | `URL_FETCH_POLL_SECS` (5 s) | Added in 0.4.0, with `URL_FETCH_ENABLED`. Claims due rows of `url_fetches` with a lease and downloads each into a blob of its own attempt; the claim counts the attempt, and only the holder of the lease records the outcome ([Fetch by URL](../operators/fetch-by-url.md)) |
| heartbeat | 15 s | Keeps its `workers` row (`kind: housekeeper`) alive and, since 0.3.0, refreshes the deployment-wide queue gauges (`speech_jobs_queued`, `speech_queue_oldest_wait_seconds`, ...): only the housekeeper exports them, so a dashboard never sums the same queue from several processes ([Monitoring](../operators/monitoring.md)) |

Each sweep takes a run lease for its run (`store/leases.py`: rows `retention_sweep` and
`blob_sweep` of `service_leases`), so only one housekeeper sweeps per interval; a second one
skips. A lease is taken in one statement on the database's clock when it is free, expired or
already the taker's, and needs no session, so it holds through a pooler in either mode. It lasts
the run's time limit plus 60 s and is given back at the end (`expires_at` set to `acquired_at`);
a housekeeper that dies keeps it until it expires ([Run leases](../operators/database.md#run-leases)).
The retention sweep finds due rows across tenants through partial indexes on `expires_at`, then
deletes each tenant's rows in a transaction bound to that tenant and checks the expiry again
under the row lock, so two sweeps that overlap (a run that outlasted its lease) still delete
each row once. Every deletion
goes through `store.repos.deletions` and writes a receipt.

Since 0.3.0 every time decision that compares with a stored time uses the database's clock
(`now()` in the same transaction): file and key expiry, the keep-after-use window, the wait for a
file a job still reads, a key's `last_used_at` throttle and the purge's leftover check. A service
host whose clock drifts from the database's no longer shifts them. Two comparisons stay on other
clocks on purpose: the prunes that compare UUID v7 ids (webhook deliveries, outbox events,
receipts) use the clock of the process that wrote the id, and the blob sweep compares the blob
store's modification times, which `BLOB_ORPHAN_GRACE_SECS` covers.

The daemons keep only lease recovery and the pruning of old worker rows: a job whose worker died
is recovered by any live daemon, with or without a housekeeper.

## What is not built yet

Not part of the current release: a weighted fair share between tenants in the inference pools.

## What's next

- [The stage pipeline](pipeline.md): what a running inference job does, and its checkpoints.
- [Following a job](../integrators/polling.md): the same states seen from the client.
