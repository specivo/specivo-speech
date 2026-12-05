# Retention and deletion

Added in 0.2.0. Uploads, outputs, transcripts and job records are kept for a set time and then
deleted by the housekeeper. A deployment sets a default period for each kind of data and the
longest period a tenant may ask for. Every deletion leaves a receipt: what went, why, who asked,
and when.

## What is kept, and for how long

| Kind | Default | Longest (cap) | Counted from | Setting |
|---|---|---|---|---|
| An upload (`POST /v1/files`, or the file of a multipart transcription) | 24 hours | 720 hours (30 days) | The end of its last job; while no job has used it, the upload | `RETENTION_SOURCE_HOURS`, `RETENTION_SOURCE_MAX_HOURS` |
| A conversion's or an edit's output | 7 days | 90 days | When it was made | `RETENTION_OUTPUT_DAYS`, `RETENTION_OUTPUT_MAX_DAYS` |
| A transcript | 30 days | 365 days | When it was stored | `RETENTION_TRANSCRIPT_DAYS`, `RETENTION_TRANSCRIPT_MAX_DAYS` |
| A job's record (status, request, result, events; no content) | 90 days | 365 days | When the job ended | `RETENTION_JOB_DAYS`, `RETENTION_JOB_MAX_DAYS` |
| A deletion receipt | 365 days | | When it was written | `RETENTION_RECEIPT_DAYS` |

- A file's **recognition audio** (the copy the media worker prepares) has no period of its own:
  it goes with the file it was made from.
- An upload whose expiry passes while a queued or running job reads it waits for that job, and
  then for the upload period after the job ended.
- A job's record whose transcript is kept longer stays until the transcript goes.
- `0` means **kept until deleted**. A default of `0` needs a cap of `0`, and a cap of `0` means
  no cap. A default above its cap stops every process at start with a message naming the
  setting.
- Each job resolves its periods when it is submitted and stores them
  (`request.expiry` of the job). Changing a setting later changes what new jobs get, not what is
  stored already.

## Per tenant, per request

A tenant may have its own periods, set by the operator, up to the deployment's cap:

```sh
specivo-speech tenants set acme --transcript-days 180 --source-hours 72
specivo-speech tenants set acme --job-days default     # back to the deployment's default
```

The flags are `--source-hours`, `--output-days`, `--transcript-days` and `--job-days`. A value
above the cap is refused (exit code 1, with the cap in the message). `0` (kept until deleted) is
accepted only when that kind has no cap. If you lower a cap later, tenants with a longer value
get the new cap.

Clients can choose a period per request, also up to the cap:

- `ttl_seconds` on `POST /v1/files`: the upload is deleted that many seconds after the upload,
  whether jobs used it or not (60 seconds at least).
- `retention.transcript_days` on `POST /v1/transcriptions`.

A value above the cap is refused with `422 invalid_params`, code `out_of_range`. See
[Retention](../integrators/retention.md) for what clients see.

## The housekeeper

`specivo-speech housekeeper` is the process that deletes by time. Every compose example runs one
(`housekeeper`, or `speech-housekeeper` in `cpu-server`). It loads no model, runs no job, and
needs the database, the blob store (the `blobs` volume with `BLOB_STORE=local`) and a way out to
webhook receivers. It also delivers webhooks ([Outbound requests](../security/egress.md)).

Every `HOUSEKEEPER_SWEEP_SECS` (300 by default) its retention sweep does these steps in order.
Each step works through everything due, `HOUSEKEEPER_SWEEP_BATCH` rows at a time. A run stops
after `HOUSEKEEPER_SWEEP_MAX_SECS`, or at shutdown, between batches; anything left waits for
the next run. A row that cannot be deleted (an error) is logged, counted and skipped for the
rest of the run, and the others go on.

1. **Tenant purges** are carried out first (see below), so a tenant being deleted never waits
   behind a backlog of expiries.
2. **Files** whose expiry has passed are deleted with their recognition audio, and then their
   blobs.
3. **Transcripts** whose expiry has passed lose their content. The row stays as a tombstone, so
   reading the transcript answers `410 transcript_expired`.
4. **Job records** whose expiry has passed and whose transcript is gone are deleted, with
   their events and transcript tombstones (reading the job then answers 404).
5. **File tombstones** are removed once no job and no other file refers to them, and they are
   older than the longest job retention (`RETENTION_JOB_MAX_DAYS`, at least 7 days). With no
   cap on job records, file tombstones are kept.
6. **Receipts** older than `RETENTION_RECEIPT_DAYS` are deleted.
7. Expired **`Idempotency-Key` records** are deleted.
8. **Webhook deliveries** and outbox events older than `WEBHOOK_DELIVERIES_KEEP_DAYS` are
   deleted.

So nothing outlives its expiry by much more than one sweep interval, unless more is due than a
run deletes in `HOUSEKEEPER_SWEEP_MAX_SECS`; then the next runs catch up. The blob sweep (`BLOB_SWEEP_SECS`) also runs in the
housekeeper. It removes any blob that has no row, for example one whose removal failed during a
deletion, once it is `BLOB_ORPHAN_GRACE_SECS` old.

### Running it

- **One is enough.** A second one is safe. Each sweep holds a PostgreSQL advisory lock for its
  run, so only one housekeeper sweeps per interval. Behind a transaction pooler, which breaks
  session locks, both may sweep at once. Then each row is still deleted once, because every
  deletion checks the row again under a lock.
- **Without a housekeeper** jobs still run. Lease recovery stays in the daemons. But nothing
  expires, purges wait, and no webhook is delivered.
- **Health:** like the daemons, it registers a row in `workers` (`kind: housekeeper`) and keeps
  a heartbeat. `GET /v1/admin/status` lists it with the other workers. After a retention run in
  which anything failed (a step, a tenant, a row, a blob it could not remove: the blob store or
  the database unreachable) its `state` is `error`, and `idle` again after a run without
  failures: alert on a housekeeper in `error`.
- **SIGTERM** stops it gracefully: the sweeps stop between items, webhook attempts in flight
  finish (each within `WEBHOOK_TIMEOUT_SECS`), all at once, and it exits with code 0. A stop
  grace period of 30 s is enough with the default `WEBHOOK_TIMEOUT_SECS`.
- **A suspended tenant's** queued jobs keep their input files: a file a queued job reads is
  never deleted. Purge the tenant, or cancel its jobs, to let them go.
- **Database rights:** it deletes rows of every table that holds tenant data. The data-rights
  role of [Production](production.md) has those rights already.

| Setting | Default | Meaning |
|---|---|---|
| `HOUSEKEEPER_SWEEP_SECS` | `300` | How often the retention sweep runs |
| `HOUSEKEEPER_SWEEP_BATCH` | `500` | Rows per step and query (1 to 10000) |
| `HOUSEKEEPER_SWEEP_MAX_SECS` | `120` | Longest retention sweep run |

## Deleting a tenant

```sh
specivo-speech tenants purge acme --yes
```

This marks the tenant `deleting`. Its keys stop working at once, and its queued jobs are no
longer claimed. Then the housekeeper, at the start of its next sweep:

1. cancels the tenant's queued jobs and asks its running jobs to stop, and waits for them across
   sweeps;
2. deletes every blob under the tenant's prefix;
3. deletes every row of the tenant: webhook deliveries and endpoints, outbox events,
   idempotency keys, receipts, transcripts, job events, jobs, files and keys;
4. writes one receipt with cause `purge` that holds the number of rows deleted per table;
5. turns the tenant into a tombstone (`status: deleted`, name `deleted-<id>`, settings
   cleared), so the name can be used again;
6. deletes blobs once more, to catch anything stored while the rows were being deleted.

Steps 3 to 5 happen in one transaction. The tenant's `usage_records` are kept: they hold counts
and durations, no content, and you may need them for billing. The purge receipt is kept until
`RETENTION_RECEIPT_DAYS`.

A request that had passed its key check before the purge began (a long upload, say) may still
store a row after step 3. So every sweep looks at a purged tenant again and deletes anything
left, rows and blobs, with another `purge` receipt, until one such check has run 24 hours or
more after the purge. A housekeeper that was down meanwhile still makes that check.

## Receipts are the audit trail

Every deletion writes one row to `deletion_receipts`: by a client (`DELETE /v1/files/{id}`,
`DELETE /v1/transcripts/{id}`, `DELETE /v1/jobs/{id}`, an edit's `delete_source`, a job's
`retention.source: delete_on_success`), or by the housekeeper (cause `expiry` or `purge`). A
receipt lists the files, transcripts and job records that went, the key or job that asked, how
many blobs were to be removed and how many were, and when. A tenant reads its own receipts with
`GET /v1/deletion-receipts/{id}`, and the id comes in the `Deletion-Receipt` header of a delete.

A receipt never holds content, file names, client references or metadata.

## What a deletion cannot reach

- **Versioned S3 buckets** keep a noncurrent version of every object that is deleted or
  overwritten, so the content stays in the bucket. Use an unversioned bucket. If versioning is
  required, add a lifecycle rule that expires noncurrent versions after a short time (for
  example 1 day) and aborts incomplete multipart uploads.
- **Backups** of the database and of the blob store keep what they hold until they expire.
- **Copies** that a client downloaded, and blocks on the storage device, are beyond the service.

## Upgrading from earlier builds

Rows stored before 0.2.0 have no expiry and are kept until deleted. So are the transcripts,
outputs and records of jobs submitted before the upgrade, even when they finish after it: their
periods are fixed at submit, and they have none. Only data of uploads and jobs made after the
upgrade expires. To expire older data, delete it through the API, or purge the tenant. See
[Upgrading to 0.2.0](../upgrading.md#upgrading-to-020).

## What's next

- [Settings](settings.md#retention): every retention setting in one table.
- [Retention](../integrators/retention.md): what clients see.
- [Blob storage](blob-storage.md): the store and its orphan sweep.
