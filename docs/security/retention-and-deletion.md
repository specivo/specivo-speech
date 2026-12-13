# Retention and deletion

Added in 0.2.0. Recordings and transcripts are the most sensitive data a deployment holds, so the
safest copy is one that no longer exists. This page describes, as a security property, how long
the service keeps data, what a deletion removes, how a whole tenant is removed, and what is
left for the operator. The operator's settings and commands are on
[Retention and deletion](../operators/retention.md); what clients see is on
[Retention](../integrators/retention.md).

## Data expires by default

Every upload, conversion or edit output, transcript and job record gets an expiry when it is
stored, from periods the operator sets (`RETENTION_*`) and may raise or lower per tenant, up to
a cap. The defaults are short: an upload goes 24 hours after its last job, outputs after 7
days, transcripts after 30 days, job records after 90 days. A client can set two of them per
request, up to the cap: an upload's `ttl_seconds` and a transcription's
`retention.transcript_days`. Output and job-record periods change only through the operator's
per-tenant values.

- **The periods are fixed at submit.** A job stores the periods it was submitted with
  (`request.expiry`), so a later change of the settings does not lengthen what is already
  stored.
- **A file a job still reads is never deleted under it.** Its expiry is postponed until the job
  ends; the job's input is safe from the sweep.
- **The housekeeper deletes on time.** Its retention sweep runs every `HOUSEKEEPER_SWEEP_SECS`
  (300 s), so nothing outlives its expiry by much more than one interval while a housekeeper
  runs. Without a housekeeper nothing expires: watch for it in `GET /v1/admin/status`.
- **Data from before 0.2.0** has no expiry until the operator runs
  `specivo-speech retention backfill`
  ([Dating data from before 0.2.0](../operators/retention.md#dating-data-from-before-020)).

## What a deletion removes

Every deletion, by a client, by a job or by the housekeeper, goes through one code path
(`store.repos.deletions`) and follows the same rules:

```mermaid
flowchart LR
  D["Delete request,<br/>delete_source, expiry, purge"] --> T["One transaction:<br/>rows become tombstones<br/>or are deleted, receipt written"]
  T -->|"after the commit"| BL["Remove the blobs"]
  BL --> RC["Complete the receipt<br/>(blobs removed)"]
  BL -. "a blob that could not be removed" .-> SW["Blob sweep removes it later<br/>(no live row points at it)"]
```

- **The row is the truth.** Rows change first, in one transaction; blobs are removed after the
  commit. A failed commit never leaves a live file without its content, and a blob whose removal
  failed belongs to no live row, so the blob sweep removes it after `BLOB_ORPHAN_GRACE_SECS`.
- **Everything that holds the audio goes with it.** Deleting an upload deletes its recognition
  copy and its conversions (and theirs). An edit's `delete_source` deletes the source and every
  file made from it, except the edit's own output; with `retime_transcript_id` (added in 0.4.0)
  also the transcript the edit re-timed, on the same receipt. A delete that a queued or running job would
  lose its input to is refused (`409 file_in_use`), and an edit whose source is still read
  deletes nothing and reports `source_in_use`.
- **Tombstones keep no client data.** A deleted file stays as a row with `status: deleted`,
  but its `filename`, `client_ref`, `metadata` and `sha256` are cleared (the 0.2.0 migration cleared
  them on files deleted earlier, too). An expired or deleted transcript loses its content and
  answers `410 transcript_expired` or `410 transcript_deleted` until its job record goes.
- **A tenant can only delete its own data.** Deletes are tenant-scoped like every other
  operation: another tenant's id answers 404.

## Receipts: the audit trail of deletions

Each deletion writes one row to `deletion_receipts`. A receipt records the cause (`api`,
`job_delete`, `delete_source`, `retention`, `expiry` or `purge`), the key or job that asked, the
ids of the files, transcripts and job records that went, counts per table for a purge, how many
blobs were to be removed and how many were, and when. It never holds content, file names,
client references or metadata, so keeping it does not keep the data it describes.

A client gets the receipt's id in the `Deletion-Receipt` header of a `204` delete, and reads it
with `GET /v1/deletion-receipts/{id}` (its own tenant only). Receipts expire too, after
`RETENTION_RECEIPT_DAYS` (365 days). There is no other audit table.

## Removing a tenant

`specivo-speech tenants purge NAME --yes` removes a tenant and everything it stored:

1. The tenant is marked `deleting`: its keys stop working at once, and its queued jobs are no
   longer claimed.
2. The housekeeper cancels the queued jobs, asks running ones to stop and waits for them, and
   deletes every blob under the tenant's prefix.
3. In one transaction it deletes every row of the tenant (files, transcripts, jobs and their
   events, webhook endpoints and deliveries, outbox events, idempotency records, receipts and
   keys), writes one `purge` receipt with the counts, and turns the tenant into a tombstone with
   its name and settings cleared.
4. It deletes the blob prefix again, then checks the tenant on every sweep for anything a request
   already in flight stored afterwards, until one check has run 24 hours after the purge.

The tenant's `usage_records` are kept: they hold counts and durations for billing, no content.
They are deleted after `RETENTION_USAGE_MONTHS` (13 whole months), like every tenant's.
A purge cannot be undone.

## What deletion cannot reach

The service deletes what it stores; it cannot reach copies elsewhere. The operator must:

- **use an unversioned S3 bucket**, or a lifecycle rule that expires noncurrent versions and
  aborts incomplete multipart uploads after a short time. A versioned bucket keeps every deleted
  object readable to anyone with access to the bucket;
- **expire backups** of the database and the blob store on a schedule that matches the retention
  periods: a backup keeps what it holds;
- **encrypt the blob store and the database at rest**, since a deleted block may stay on the
  storage device.

Copies a client downloaded, and webhook payloads a receiver logged (job resources without
transcript text or audio), are beyond the service.

## What's next

- [Retention and deletion](../operators/retention.md) in the operator guide: settings, the
  housekeeper, the backfill.
- [Outbound requests](egress.md): the housekeeper's other job.
- [Supply chain](supply-chain.md)
