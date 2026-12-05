# Errors

Every error of `/v1` has the same body:

```json
{
  "error": {
    "code": "invalid_params",
    "message": "The request has invalid fields.",
    "retryable": false,
    "details": null,
    "fields": [
      {"location": "body", "field": "word_timings", "code": "invalid_value", "message": "..."}
    ]
  },
  "request_id": "0193b2f1-6c1e-7f3a-9d1b-2a4c8e5f7b90"
}
```

- **Switch on `error.code`**, never on `message`; messages may change. An unknown code is
  handled by its HTTP status.
- `retryable` says whether the same request may succeed later. When the answer carries
  `Retry-After`, wait that many seconds.
- `details` holds structured extras for some codes, for example `details.required_scope` on
  `insufficient_scope` and `details.max_priority` on `priority_not_allowed`.
- `fields` lists invalid fields: where (`body`, `query`, `header`, `path`, `form`), which field,
  and a short `code`: `missing`, `unknown_field`, `invalid_type`, `invalid_value`, `too_short`,
  `too_long`, `out_of_range`, `invalid_json`.
- `request_id` matches the `X-Request-Id` header. Quote it when you report a problem; the
  operator finds the request in the logs by it.

## By status

| Status | Codes | Retry |
|---|---|---|
| 400 | `bad_request`: unparsable JSON or multipart, a bad cursor; `bad_audio` (recognize, added in 0.2.0): the body is not decodable audio | No |
| 401 | `unauthorized`: no key, or unknown, revoked, expired, or of a suspended tenant | No |
| 403 | `insufficient_scope`, `address_not_allowed`, `forbidden` | No |
| 404 | `not_found`: unknown id, or another tenant's | No |
| 405 | `method_not_allowed` | No |
| 408 | `request_timeout`: an upload arrived too slowly; the connection is closed | Yes |
| 409 | `idempotency_key_reused`, `idempotency_key_in_progress`, `job_not_cancellable`, `job_not_retryable`, `job_active`, `file_in_use`, `file_not_ready`, `file_deleted`, `file_failed`, `transcript_not_ready`, `transcript_unavailable`, `webhook_endpoint_limit`, `webhook_endpoint_disabled`, `webhook_delivery_pending` (webhooks, added in 0.2.0), `model_not_loaded` (recognize, added in 0.2.0: a known model the realtime worker does not pin) | Only with `Retry-After` |
| 410 | `transcript_expired`: the transcript was deleted by retention; `transcript_deleted`: it was deleted with `DELETE /v1/transcripts/{id}` (both added in 0.2.0, see [Retention](retention.md)) | No |
| 413 | `too_large`: body, file or transcript rendering above the deployment's limit | No |
| 415 | `unsupported_media_type` | No |
| 422 | `invalid_params` (with `fields`), `unsupported_language`, `language_detection_unavailable` (added in 0.2.0), `model_unavailable`, `alignment_unavailable`, `diarization_unavailable`, `priority_not_allowed`, `invalid_ranges` (edits, added in 0.2.0) | No |
| 429 | `rate_limited`, `quota_exceeded`, `queue_full` (reserved; not raised in this release) | Yes, after `Retry-After` |
| 500 | `internal_error` | Yes |
| 503 | `not_ready` (no inference worker, the database unavailable; recognize: the pinned models are loading), `busy` (too many uploads or renderings at once; no free database connection within the pool's wait; recognize: the model's waiting room is full), `webhooks_unavailable` (added in 0.2.0: the deployment has no secret key for webhooks) | Yes, after `Retry-After` |
| 504 | `deadline_exceeded` (recognize, added in 0.2.0): no result within the deadline | Yes |

`invalid_language` and `format_unavailable` are reserved codes, not raised in this release.

## Job errors

A failed job is a successful `GET`: the job has `status: failed` and an `error` object of its
own, `{code, message, stage, retryable}`, with a fixed message per code. The underlying
exception is written only to the server log.

| Code | Meaning | Retry the job |
|---|---|---|
| `source_missing` | The input file was deleted before the job ran | No |
| `unsupported_input` | The media cannot be decoded, or crashed the decoder | No |
| `format_not_allowed` | A container or codec outside the whitelist | No |
| `no_audio_stream` | No audio in the file | No |
| `too_many_streams` | More streams than the deployment allows | No |
| `duration_too_long` | Longer than the deployment allows | No |
| `file_too_large` | Larger than the deployment allows | No |
| `media_limit_exceeded` | Probing or converting hit a time or memory limit | Maybe, on a less busy deployment |
| `media_check_failed`, `media_failed` | The media step failed | Per `retryable` |
| `stream_not_found`, `clip_out_of_range`, `too_many_channels` | A [conversion](conversions.md) asked for a stream, clip or split the file does not have (added in 0.2.0) | No |
| `range_out_of_bounds`, `range_too_short`, `beep_too_high` | An [edit's](edits.md) range starts after the end of the recording, is too short to verify in the output's codec, or its beep is above the output's band (added in 0.2.0) | No |
| `handover_limit` | The job moved between worker pools too often | Report it |
| `model_not_installed` | A worker lacks a model the plan needs | After the operator installs it |
| `no_speech` | No speech was found | No |
| `unsupported_language`, `alignment_unavailable`, `diarization_unavailable` | A required stage had no model when the job ran | After the operator installs one |
| `stage_failed`, `transcription_failed` | A stage failed | Per `retryable` |
| `worker_crashed` | The job made its worker die repeatedly (most likely memory) | Not as is |
| `invalid_request` | The stored request could not be run | No |

New codes may appear; treat an unknown code by `retryable`.

## Warnings

A job that succeeded can still carry `warnings[]` (on the job and in the transcript): a
preferred stage that could not run or failed, or what detection was unsure of. Codes:
`word_timings_unavailable` (with `language` and `segments`: a language of the job has no
aligner), `alignment_unavailable`, `alignment_failed`, `diarization_unavailable`,
`diarization_failed`, `punctuation_failed`, and added in 0.2.0 `language_id_failed`,
`language_uncertain`, `mixed_language_suspected` and `languages_merged` (with `languages`). See
[Languages](languages.md). An [edit](edits.md) may carry `range_clamped` (with `segments`) and
`source_in_use` (added in 0.2.0).

## What's next

- [Following a job](polling.md)
- [API reference](../api-reference.md): the errors of each operation.
