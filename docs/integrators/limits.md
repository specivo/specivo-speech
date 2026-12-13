# Rate limits and quotas

Added in 0.3.0. A deployment can limit how fast a key or a tenant sends requests, how much work a
tenant may queue, and how much audio and storage it may use. This page shows what a client sees:
the answers, the headers and how to read its own limits and usage. Operators set the limits
([Quotas and limits](../operators/quotas.md)).

Out of the box only these limits are on: at most 1000 queued jobs per tenant, a throttle of
failed key lookups, 10 webhook test and redeliver calls per tenant and minute, and the highest
job priority a tenant may ask for (5). Everything else is off until the operator sets it.

## Which answer for which limit

| Answer | When | Retry |
|---|---|---|
| `429 rate_limited` | The key's or the tenant's requests per minute are used up, or too many invalid keys came from your address | After `Retry-After` |
| `429 queue_full` | A submit would pass the tenant's queued jobs or queued audio, or the deployment's queued audio for the pool | After `Retry-After`: 5 seconds to 15 minutes |
| `429 quota_exceeded` | A submit would pass the tenant's audio of the UTC day or month; a recognize call that does not fit in its seconds of the UTC day | After `Retry-After`: the seconds until the next UTC day or month; a few seconds when only your recognize calls in progress are in the way |
| `413 too_large` with `details.quota` | The job alone is more than an audio limit allows, or an upload, conversion or edit would pass the tenant's storage | No, unless `retryable` is true: then only the expected outputs of your open conversions and edits are in the way, and it fits when they have ended |

A `429` is worth retrying; a `413` only when its `retryable` is true (no `Retry-After`: retry when one
of your conversions or edits has ended). The error body's `details` names the limit:

```json
{
  "error": {
    "code": "queue_full",
    "message": "The queue is full (max_queued_jobs); retry later.",
    "retryable": true,
    "details": {"quota": "max_queued_jobs", "limit": 200, "used": 200, "unit": "jobs"},
    "fields": null
  },
  "request_id": "0193b2f1-6c1e-7f3a-9d1b-2a4c8e5f7b90"
}
```

`unit` is `jobs`, `hours`, `seconds` or `gb` (10^9 bytes). The deployment's ceiling for the whole
pool (`quota: pool_max_queued_hours`) has no `used`, because that number counts other tenants'
jobs.

`Retry-After` of `queue_full` is how long your own queue needs to make room at the pace of your last
hour, between 5 seconds and 15 minutes; with too little history it is a fixed value (60 seconds by
default).

## Request rate limits

The operator can give a key its own requests per minute, and a tenant a limit for all its keys
together. Each is a token bucket: up to N requests at once, refilled at N per minute. A request
takes a token from every bucket that applies; when one is empty the answer is `429 rate_limited`
with `Retry-After`, the seconds until a token is back.

The buckets are kept in each API process (and in each realtime worker) and are not shared. Behind
several API replicas a client may get up to that many times the limit, and the headers of two
answers may come from different replicas: follow `Retry-After`, and do not count on the extra.

A key refused by its own limit may wait up to 5 seconds for a change of its limit to count, and
may get this `429` instead of `401` for that long after it was revoked or has expired.

### The RateLimit headers

Every answer to a key or tenant that has a limit carries the IETF `RateLimit-Policy` and
`RateLimit` headers, on success and on error answers alike:

```
RateLimit-Policy: "key";q=60;w=60, "tenant";q=600;w=60
RateLimit: "key";r=59;t=1, "tenant";r=599;t=1
```

- `RateLimit-Policy` lists each bucket: `q` requests per window of `w` seconds.
- `RateLimit` gives each bucket's state now: `r` requests left, `t` seconds until it is full
  again.
- The names are `key`, `tenant`, and `webhook_sends` on the webhook `test` and `redeliver` calls
  ([Webhooks](webhooks.md#limits-on-test-and-redeliver)). `webhook_sends` is one bucket for the whole
  deployment, and a call that queues nothing takes nothing from it.

A key without any limit gets no such headers. They are not sent on `403 address_not_allowed` or on
the failed-key throttle's `429`.

### Order of the key checks

1. `429 rate_limited`: too many failed key lookups from your address (checked before the database
   is asked).
2. `401 unauthorized`: no key, or an unknown, revoked or expired one.
3. `403 address_not_allowed`: the key may not be used from your address.
4. `429 rate_limited`: the key's or the tenant's requests per minute.
5. `403 insufficient_scope`.

### Failed keys

A bearer token that looks like a key (`ssk_...`) but is not a usable one costs the deployment a
database lookup, so these are counted per client address: by default 10 at once, then 30 per
minute (the operator's `AUTH_FAILURE_BURST` and `AUTH_FAILURES_PER_MINUTE`). They are counted per
key prefix first, so a client sending a wrong key does not at once lock out other keys used from
the same address; ten times that across all prefixes is the backstop. IPv6 addresses count by
their /64. A missing token, or one that is not key-shaped, gets `401` and is never counted.

A key that authenticated in the last 10 minutes passes this throttle, so clients that share a
proxy address with someone sending bad keys keep working. It loses that pass on its first failed
lookup.

## Admission at submit

`POST /v1/transcriptions` (JSON and multipart), `POST /v1/conversions`, `POST /v1/edits` and
`POST /v1/jobs/{id}/retry` check the tenant's limits before they queue a job. A retried job is
admitted again, like a new one.

- **Queue limits:** the tenant's queued jobs (`max_queued_jobs`) and their audio
  (`max_queued_audio_hours`), and the deployment's queued audio per pool. Over them:
  `429 queue_full`. A full pool refuses only tenants that already have their fair share of it
  queued (its ceiling divided by the tenants waiting there).
- **Audio per UTC day and month** (`audio_hours_per_day`, `audio_hours_per_month`): the batch
  audio of finished jobs since the day or month began, plus every queued and running job. Over
  them: `429 quota_exceeded`.
- **A job larger than a limit by itself:** `413 too_large`.
- **Storage** (`storage_gb`): your uploads plus conversion and edit outputs that are not deleted,
  plus the expected outputs of your queued and running conversions and edits. An upload is checked
  before its body is read and again with its real size; a conversion or edit is refused when its
  expected outputs do not fit, and a retry of one is checked again. Over it: `413 too_large` with
  `details.quota: "storage_gb"`. `retryable: true` means that it would fit without your open jobs:
  wait for them, the expected size is on the high side and the real one replaces it when a job
  ends. Otherwise delete files to make room.

A job's audio is its probed duration. Before the media worker has probed the input, it counts as
the length in the file's header when it is WAV, AIFF or FLAC, and otherwise as the file's size at
128 kbit/s (the operator's `ADMISSION_AUDIO_KBPS`). When the media worker has prepared a transcription's
input, it checks the day and month quotas again with the real length, for every job on the file, and
`max_queued_audio_hours` for a job that is longer than it counted at submit. A job that no longer fits
fails with the job error `quota_exceeded` (not retried automatically). Retry it later with
`POST /v1/jobs/{id}/retry`: it counts with its real length from then on, so a retry is refused while
there is no room. A conversion or an edit whose outputs turn out, once
the input is probed, not to fit in the storage quota fails with the same code before anything is
written: delete files, then retry it.

An idempotent replay (the same `Idempotency-Key` and body) is answered before admission runs, so
it is never refused by a limit.

### Realtime recognition

`POST /v1/recognize` answers `429 quota_exceeded` when the call's audio no longer fits in
`recognize_seconds_per_day` for the UTC day. Calls still in progress count, and one that ends
without a result (`503 busy`) gives its audio back. `Retry-After` is therefore short (about one
call's deadline) when only calls in progress are in the way, and runs until the next UTC day when
the audio already recognized leaves no room. Very many calls at the same moment may get
`503 busy` instead. A recording longer than the whole quota gets
`413 too_large` with `details.quota`.

### Priorities

A job's `priority` above the tenant's `max_priority` answers `422 priority_not_allowed`, with
`details.max_priority`. In the queue, a job waiting long gains priority (ageing), so lower
priorities are not starved.

## Your limits: `GET /v1/quotas`

Scope `read`. The limits that apply to your tenant (its own quota or the deployment's default) and
what counts against them now. `null` means no limit.

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/quotas"
```

```json
{
  "limits": {
    "max_priority": 5,
    "requests_per_minute": null,
    "max_queued_jobs": 1000,
    "max_queued_audio_hours": null,
    "max_running_jobs": null,
    "audio_hours_per_day": 24.0,
    "audio_hours_per_month": null,
    "recognize_seconds_per_day": null,
    "storage_gb": null
  },
  "used": {
    "queued_jobs": 3,
    "queued_audio_hours": 1.25,
    "audio_hours_today": 6.5,
    "audio_hours_this_month": 41.0,
    "recognize_seconds_today": 0.0,
    "storage_gb": 2.317
  }
}
```

Open jobs count with their probed audio, or the estimate from their input's header or size until probed.
`max_running_jobs` does not refuse anything: more jobs than that simply wait in the queue.

## Your usage: `GET /v1/usage`

Scope `read`. Sums of your tenant's usage records. A record is written for every finished job
(`transcription`, `conversion`, `edit`: the audio of its result) and every answered
`POST /v1/recognize` (`recognize`). Failed and cancelled jobs write none.

| Query | Meaning |
|---|---|
| `from` | Inclusive start, RFC 3339 with an offset. Default: the start of the UTC month `to` is in |
| `to` | Exclusive end, RFC 3339 with an offset. Default: now |
| `group_by` | Comma list of `day`, `month`, `kind`, `model`. Default `kind`. `day` wins when both `day` and `month` are given |

At most 400 days per query. A bad range or group answers `422 invalid_params`.

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  "$SPEECH_URL/v1/usage?from=2026-12-01T00:00:00Z&group_by=day,kind"
```

```json
{
  "from": "2026-12-01T00:00:00Z",
  "to": "2026-12-05T10:00:00Z",
  "group_by": ["day", "kind"],
  "records_from": "2025-11-01T00:00:00Z",
  "data": [
    {"period_start": "2026-12-01T00:00:00Z", "kind": "transcription", "model_id": null,
     "records": 12, "audio_ms": 5400000, "compute_ms": 610000}
  ]
}
```

A field is `null` when the rows are not grouped by it (`model_id` is also `null` for media
jobs). `audio_ms` is the audio processed and `compute_ms` the processing time, both in
milliseconds. Silence that fills a gap in a recording counts: for conversions and edits because the
output holds it, for transcriptions because the recording's times include it.

`records_from` (added in 0.4.0) is the start of the period the deployment keeps usage records for: a
UTC month, by default 13 months before the current one. Older records may already be deleted. A
period before it is not an error, but its sums may be incomplete, or `data` empty. `null` means
that the deployment deletes no usage records by age.

Since 0.4.0 a job that ran on a remote engine also has `remote_call` records (one per call to
the vendor). Their audio is the job's own audio again, so `audio_ms` leaves it out unless the
sums are grouped by `kind`, where `remote_call` is a row of its own. Costs of remote calls are
not summed here yet: a job shows them in `result.remote_usage`.

## What's next

- [Errors](errors.md): every code and status.
- [Webhooks](webhooks.md): the send limit of `test` and `redeliver`.
- [Quotas and limits](../operators/quotas.md) and the [settings](../operators/settings.md#quotas-and-limits),
  for operators.
