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
  `insufficient_scope`, `details.max_priority` on `priority_not_allowed`, and since 0.3.0
  `{quota, limit, used, unit}` on the quota and queue answers ([Rate limits and
  quotas](limits.md)), `details.max_bytes` on a transcript too large to render and
  `details.preset` on `preset_unavailable` (since 0.4.0 `custom` for a format of your own, with
  `details.codec` and `details.container`; and `details.channels` for an edit with `channels: split`
  that a running media worker of an older release does not know).
- `fields` lists invalid fields: where (`body`, `query`, `header`, `path`, `form`), which field,
  and a short `code`: `missing`, `unknown_field`, `invalid_type`, `invalid_value`, `too_short`,
  `too_long`, `out_of_range`, `invalid_json`.
- `request_id` matches the `X-Request-Id` header. Quote it when you report a problem; the
  operator finds the request in the logs by it.

## By status

| Status | Codes | Retry |
|---|---|---|
| 400 | `bad_request`: unparsable JSON or multipart, a bad cursor, both `job_id` and `file_id` on the webhook delivery list (added in 0.3.0); `bad_audio` (recognize, added in 0.2.0): the body is not decodable audio | No |
| 401 | `unauthorized`: no key, or unknown, revoked, expired, or of a suspended tenant | No |
| 403 | `insufficient_scope`, `address_not_allowed`, `forbidden`, `policy_forbids_remote` (added in 0.4.0: `POST /v1/vendor-credentials` when your tenant may not use credentials of its own, `details.level: tenant`, or your key may not use remote engines, `details.level: key`) | No |
| 404 | `not_found`: unknown id, or another tenant's | No |
| 405 | `method_not_allowed` | No |
| 408 | `request_timeout`: an upload arrived too slowly; the connection is closed | Yes |
| 409 | `idempotency_key_reused`, `idempotency_key_in_progress`, `job_not_cancellable`, `job_not_retryable`, `job_active`, `file_in_use`, `file_not_ready`, `file_deleted`, `file_failed`, `transcript_not_ready`, `transcript_unavailable`, `webhook_endpoint_limit`, `webhook_endpoint_disabled`, `webhook_delivery_pending` (webhooks, added in 0.2.0), `model_not_loaded` (recognize, added in 0.2.0: a known model the realtime worker does not pin) | Only with `Retry-After` |
| 410 | `transcript_expired`: the transcript was deleted by retention; `transcript_deleted`: it was deleted with `DELETE /v1/transcripts/{id}` (both added in 0.2.0, see [Retention](retention.md)) | No |
| 413 | `too_large`: body, file or transcript rendering above the deployment's limit (`details.max_bytes` for a transcript; a JSON body is at most 64 KiB); added in 0.3.0, with `details.quota`: a job whose audio alone passes an audio quota, a recognize call longer than the whole quota of the day (`recognize_seconds_per_day`), or a tenant's storage quota (`storage_gb`) | No; for `storage_gb` when `retryable` is true: only open conversions and edits are in the way, retry when they have ended |
| 415 | `unsupported_media_type` | No |
| 422 | `invalid_params` (with `fields`), `unsupported_language`, `language_detection_unavailable` (added in 0.2.0), `model_unavailable`, `alignment_unavailable`, `diarization_unavailable`, `priority_not_allowed`, `invalid_ranges` (edits, added in 0.2.0), `preset_unavailable` (conversions and edits, added in 0.3.0: the media workers' ffmpeg lacks the encoder or muxer of the preset or, since 0.4.0, of the `format`; `details.preset`), `policy_forbids_remote` (added in 0.4.0: a pinned remote model the processing policy does not allow; `details.stage`, `details.model`, `details.vendor`, `details.level`: `deployment`, `request`, `key`, `tenant`, `credential` or `region`), `url_not_allowed` (added in 0.4.0: a [fetch by URL](fetch-by-url.md) the deployment or your tenant does not allow; `details.reason`) | No |
| 429 | Added in 0.3.0. `rate_limited`: the key's or tenant's requests per minute, the webhook `test`/`redeliver` limit, or too many failed keys from your address; `queue_full`: the tenant's or the pool's queue limits (`Retry-After` follows the pace of the tenant's own jobs, 5 seconds to 15 minutes); `quota_exceeded`: the tenant's audio of the UTC day or month, or its recognize seconds of the UTC day (`Retry-After` until the next UTC day or month; about a call's deadline when only recognize calls in progress are in the way). See [Rate limits and quotas](limits.md) | Yes, after `Retry-After` |
| 500 | `internal_error` | Yes |
| 503 | `not_ready` (no inference worker, or none of those that have the models the request needs; the database unavailable; recognize: the pinned models are loading), `busy` (too many uploads or renderings at once; no free database connection within the pool's wait; recognize: the model's waiting room is full, or too many calls of a tenant with a daily quota at the same moment), `webhooks_unavailable` (added in 0.2.0: the deployment has no secret key for webhooks, or webhooks are turned off), `remote_engines_unavailable` (added in 0.4.0: vendor credentials cannot be stored without the deployment's secret key), `url_fetch_unavailable` (added in 0.4.0: a URL cannot be accepted without the deployment's secret key) | Yes, after `Retry-After` |
| 504 | `deadline_exceeded` (recognize, added in 0.2.0): no result within the deadline | Yes |

Added in 0.4.0: a deployment can run its models in several worker pools, and one pool runs a whole
job. `unsupported_language`, `language_detection_unavailable`, `model_unavailable`,
`alignment_unavailable` and `diarization_unavailable` then carry `details.reason: no_single_pool`
when everything the request needs is installed, but not in one pool, for example a pinned recogniser
in one and the required diarizer in another. Change the pins, or ask for less (`preferred` instead of
`required`); `GET /v1/capabilities` lists the pools of each model (`models[].pools`).

`invalid_language` and `format_unavailable` are reserved codes, not raised in this release.

A [fetch by URL](fetch-by-url.md#errors) that fails later shows its own codes in `fetch.error` of the
file.

## Job errors

A failed job is a successful `GET`: the job has `status: failed` and an `error` object of its
own, `{code, message, stage, retryable}`, with a fixed message per code. The underlying
exception is written only to the server log.

| Code | Meaning | Retry the job |
|---|---|---|
| `source_missing` | The input file was deleted before the job ran | No |
| `transcript_missing` | Added in 0.4.0. The transcript an [edit](edits.md#the-outputs-transcript) was to re-time (`retime_transcript_id`) was deleted or expired before the job ended | No |
| `retime_failed` | Added in 0.4.0. That transcript could not be read, is larger than 32 MB of JSON, or is on another file's timeline | No |
| `unsupported_input` | The media cannot be decoded, or crashed the decoder | No |
| `format_not_allowed` | A container or codec outside the whitelist | No |
| `no_audio_stream` | No audio in the file | No |
| `too_many_streams` | More streams than the deployment allows | No |
| `duration_too_long` | Longer than the deployment allows | No |
| `file_too_large` | Larger than the deployment allows | No |
| `media_limit_exceeded` | Probing or converting hit a time or memory limit | Maybe, on a less busy deployment |
| `media_check_failed`, `media_failed` | The media step failed | Per `retryable` |
| `stream_not_found`, `clip_out_of_range`, `too_many_channels` | A [conversion](conversions.md) or an [edit](edits.md) asked for a stream, clip or split the file does not have (added in 0.2.0) | No |
| `preset_unavailable` | Added in 0.3.0. The media worker's ffmpeg lacks the encoder or the muxer of the conversion's or edit's preset or format | No |
| `quota_exceeded` | Added in 0.3.0. Transcriptions: once probed, the recording's real length took the tenant past its daily or monthly audio quota, or, when it is longer than it counted at submit, past the audio it may have queued. Conversions and edits, since 0.4.0: the outputs expected once the input was probed do not fit in the storage quota; nothing was written ([Rate limits and quotas](limits.md#admission-at-submit)) | Later, with `POST /v1/jobs/{id}/retry` |
| `range_out_of_bounds`, `range_too_short`, `beep_too_high` | An [edit's](edits.md) range starts after the end of the recording, is too short to verify in the output's codec, or its beep is above the output's band (added in 0.2.0) | No |
| `handover_limit` | The job moved between worker pools too often | Report it |
| `model_not_installed` | A worker lacks a model the plan needs | After the operator installs it |
| `no_speech` | No speech was found | No |
| `policy_forbids_remote` | Added in 0.4.0. The processing policy no longer allowed the remote engine while the job ran (the deployment, the tenant, its regions or the key changed after the submit, or the vendor credential it was using was removed or replaced); nothing more was sent from then on | No |
| `remote_unavailable` | Added in 0.4.0. The remote engine could not be used: the worker does not offer it, the vendor credential chosen at submit was removed or now has another endpoint, it does not open, or its endpoint's address was refused; nothing was sent | After the operator fixes it; with the credential gone, submit the file again |
| `remote_refused` | Added in 0.4.0. The remote engine's vendor refused the request or answered something that is not a transcription | Per `retryable` |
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
`source_in_use` (added in 0.2.0), and `text_not_trimmed` (added in 0.4.0, with `segments` and
`segment_ids`: the segments of its transcript whose text was kept whole and may hold what a range
removed).

## What's next

- [Following a job](polling.md)
- [API reference](../api-reference.md): the errors of each operation.
