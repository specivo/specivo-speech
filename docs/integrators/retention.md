# Retention

Added in 0.2.0. Everything the service stores for you has an expiry. When the expiry passes,
the service deletes it, and a deletion receipt records what went. This page lists what expires
and when, how you choose a period, and what you get when you read something that is gone.

## What expires

| What | Kept | Field that shows it |
|---|---|---|
| An upload (`POST /v1/files`, or the file of a multipart `POST /v1/transcriptions`) | The tenant's source period (24 hours unless the operator set another) after its last job ended. Each new job of the file starts the count again | `expires_at` of the file |
| An upload with `ttl_seconds` | Exactly `ttl_seconds` after the upload, whether jobs used it or not | `expires_at` of the file |
| A conversion's or an edit's output file | The job's `request.expiry.output_days` (7 days unless set otherwise) after it was made | `expires_at` of the file |
| Recognition audio (`role: recognition`) | As long as the file it was made from | `expires_at` is null |
| A transcript | The job's `request.expiry.transcript_days` (30 days unless set otherwise) after it was stored | `result.transcript_expires_at` of the job (added in 0.3.0; null once the transcript is gone; a past time: expired, deletion pending) |
| A job's record | The job's `request.expiry.job_days` (90 days unless set otherwise) after it ended, and never before its transcript is gone | `expires_at` of the job |

A null `expires_at` (or `transcript_expires_at` while the transcript is still there) means the
item is kept until it is deleted. Files and jobs created before 0.2.0 have no expiry, and neither
have the jobs submitted before it (their `request.expiry` is absent), nor their transcripts and
outputs.

The operator sets the defaults, and can give your tenant longer or shorter periods up to the
deployment's cap ([Retention and deletion](../operators/retention.md)). Deletion runs a few
minutes after the expiry at most. An item whose expiry has passed may still be readable until
then, so do not rely on it after `expires_at`.

A file whose expiry passes while one of your queued or running jobs reads it is kept until that
job ends. A file with a fixed expiry (`ttl_seconds`, or a conversion's or an edit's output)
whose expiry has passed takes no new job and no download (`409 file_deleted`), even before it
is deleted.

## Choosing a period per request

- **`ttl_seconds`** (a form field of `POST /v1/files`): delete the upload this many seconds after
  the upload, at least 60. Use it for files you must not keep longer than a fixed time. For a
  [fetch by URL](fetch-by-url.md) it is a field of the JSON body, and the count starts with the
  request, not with the end of the download.

  ```sh
  curl -s -H "Authorization: Bearer $SPEECH_KEY" \
    -F file=@call.wav -F ttl_seconds=3600 \
    "$SPEECH_URL/v1/files"
  ```

- **`notify_before_expiry`** (`POST /v1/files`, added in 0.4.0): `false` for no
  [`file.expiring` webhook](webhooks.md#retention-events) about this file. It changes nothing about
  when the file is deleted.

- **`retention.transcript_days`** (`POST /v1/transcriptions`): keep this job's transcript this
  many days, from 1 up to the deployment's cap.

  ```json
  {"file_id": "FILE_ID", "retention": {"source": "keep", "transcript_days": 7}}
  ```

- **`retention.source: delete_on_success`** (transcriptions and conversions) deletes the input
  file as soon as the job succeeds. `keep`, the default, means this job does not delete the
  file, and the file's own expiry applies.

A value above the deployment's cap is refused with `422 invalid_params`, with the field
(`ttl_seconds` in the form, `retention.transcript_days` in the body) and the code
`out_of_range`.

The periods a job uses are fixed when it is submitted and shown in its `request.expiry`:

```json
"request": {
  "transcription": {"language": "en", "...": "..."},
  "expiry": {"transcript_days": 7, "output_days": 7, "job_days": 90}
}
```

## Deleting early

| Call | Deletes | Answer |
|---|---|---|
| `DELETE /v1/files/{id}` | The file's content, its recognition audio and its conversions | `204`, `Deletion-Receipt` header |
| `DELETE /v1/transcripts/{id}` | The transcript's content (added in 0.2.0). The job stays, with its `result.transcript_id` | `204`, `Deletion-Receipt` header |
| `DELETE /v1/jobs/{id}` | The job's record, its transcript and its output files | `204`, `Deletion-Receipt` header |

All three need the `batch` scope. Each answers after the content is removed. Deleting something
that is already deleted answers `204` again, without a receipt. An unknown id, or one of another
tenant, answers `404`.

## Reading what is gone

| Read | After expiry | After `DELETE` |
|---|---|---|
| `GET /v1/transcripts/{id}`, `GET /v1/jobs/{id}/transcript` | `410 transcript_expired` | `410 transcript_deleted` |
| `GET /v1/files/{id}` | `200`, `status: deleted` (the tombstone, without `filename`, `client_ref`, `metadata`, `sha256`) | The same |
| `GET /v1/files/{id}/content` | `409 file_deleted` | The same |
| `GET /v1/jobs/{id}` | `404` once the record has expired | `404` |

`410` is final: do not retry. A transcript's tombstone goes with its job's record. A deleted
file's tombstone goes once no job or other file refers to it and it is older than the
deployment's longest job retention (at least 7 days); a deployment without that cap keeps it.

## Receipts

Every deletion, whether by you or by expiry, writes a receipt. `GET /v1/deletion-receipts/{id}`
shows:

- `cause`: `api`, `delete_source`, `retention`, `job_delete`, `expiry` (the service, at an
  expiry) or `purge` (the operator deleted the tenant);
- the `file_ids`, `transcript_ids` and `job_ids` that went;
- the key or job that asked;
- `blobs` and `blobs_removed`;
- `deleted_at`, `completed_at`, and its own `expires_at`.

You get the id of a receipt from the `Deletion-Receipt` header of your delete. Since 0.3.0 the
`job.deleted` and `file.deleted` [webhook events](webhooks.md#retention-events) carry the
receipt's id and cause, for deletions by you and by expiry alike, and so does
`transcript.deleted` since 0.4.0. `file.expiring` comes before retention deletes a file. Tenant
purges are not announced.

An edit's `delete_source` with `retime_transcript_id` (added in 0.4.0) deletes the input and that
transcript on one receipt.
`DELETE /v1/jobs/{id}` writes a receipt of its own for the job's transcript (cause `job_delete`,
added in 0.4.0), next to the one its header names; `transcript.deleted` carries its id.

## What's next

- [Errors](errors.md): `410` and the other codes.
- [Edits](edits.md): `delete_source` and the receipt in an edit's result.
- [Webhooks](webhooks.md): be told when a job ends, before a file expires, and when one is deleted.
