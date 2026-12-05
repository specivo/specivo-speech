# Quotas and limits

Added in 0.3.0. One deployment can serve several tenants. The limits on this page keep one
tenant from taking the service away from the others: request rates, the size of its queue, the
audio it may send per day and month, the storage it may hold, and its share of the workers.
Clients see them as `429` and `413` answers with `Retry-After` and the IETF `RateLimit`
headers ([Rate limits and quotas](../integrators/limits.md)).

## Defaults and a tenant's own values

Every quota has a deployment default, a `TENANT_*` setting
([Settings](settings.md#quotas-and-limits)), and a tenant may hold its own value:

```sh
specivo-speech tenants set acme --quota max_queued_jobs=200 --quota audio_hours_per_day=24
specivo-speech tenants set acme --quota audio_hours_per_day=default   # back to the default
specivo-speech tenants quotas acme                                    # the tenant's own values
```

A tenant's own value wins over the default, also when it is higher. `0` means no limit
(except `max_priority`, where 0 is the lowest priority).

| Quota | Default setting | Default | What it limits | When it refuses |
|---|---|---|---|---|
| `max_priority` | none | 5 | The highest priority a job may ask for (0 to 9) | 422 `priority_not_allowed` |
| `requests_per_minute` | `TENANT_REQUESTS_PER_MINUTE` | 0 | Requests of all the tenant's keys together | 429 `rate_limited` |
| `max_queued_jobs` | `TENANT_MAX_QUEUED_JOBS` | 1000 | Jobs queued at once | 429 `queue_full` |
| `max_queued_audio_hours` | `TENANT_MAX_QUEUED_AUDIO_HOURS` | 0 | Audio of the queued jobs | 429 `queue_full` |
| `max_running_jobs` | `TENANT_MAX_RUNNING_JOBS` | 0 | Jobs running at once in each pool | The claim skips the tenant |
| `audio_hours_per_day` | `TENANT_AUDIO_HOURS_PER_DAY` | 0 | Batch audio per UTC day | 429 `quota_exceeded` |
| `audio_hours_per_month` | `TENANT_AUDIO_HOURS_PER_MONTH` | 0 | Batch audio per UTC calendar month | 429 `quota_exceeded` |
| `recognize_seconds_per_day` | `TENANT_RECOGNIZE_SECONDS_PER_DAY` | 0 | Audio of `POST /v1/recognize` per UTC day | 429 `quota_exceeded` |
| `storage_gb` | `TENANT_STORAGE_GB` | 0 | Stored files, in GB (10^9 bytes) | 413 `too_large` |

A key can also carry a rate limit of its own:
`specivo-speech keys create ... --requests-per-minute 60`, changed with
`specivo-speech keys limit PREFIX --requests-per-minute N|none`. A request then has to pass both
the key's and the tenant's limit.

## Request rate limits

Each API and realtime process keeps a token bucket per limited key and per limited tenant: up to
N requests at once, refilled at N per minute. The buckets live in the process's memory (at most
the 10,000 most recently used), so with several replicas a client gets up to replicas × N. Every
answer to a limited key or tenant carries `RateLimit-Policy` and `RateLimit`, and a refusal
carries `Retry-After`. Rate limits are off by default.

`POST /v1/webhook-endpoints/{id}/test` and `POST /v1/webhook-deliveries/{id}/redeliver` have a
tighter bucket of their own, because they make the deployment call out at once:
`WEBHOOK_SENDS_PER_MINUTE` (default 10) per tenant and API process.

## The throttle of failed keys

A request with an `ssk_` token costs a database lookup, so failed lookups are throttled before
the database is asked, and the throttle is on by default:

- per client address and key prefix: `AUTH_FAILURE_BURST` (10) at once, refilled at
  `AUTH_FAILURES_PER_MINUTE` (30); per address over all prefixes, ten times that;
- IPv6 addresses count by /64; a missing or non-IP address shares one bucket;
- a token that does not look like a key gets `401` and is never counted;
- a key that authenticated in the last 10 minutes passes the throttle, so clients behind a
  shared proxy keep working; it loses that pass on its first failed lookup.

Beyond it the answer is `429 rate_limited`. Refusals are written to the
[audit log](../security/audit-log.md) as `auth.throttled`, at most one row per address and
minute and 30 rows a minute per process (the rest are counted in `auth.throttle_suppressed`). Behind a reverse proxy, list the proxy in `FORWARDED_ALLOW_IPS`: otherwise every client
has the proxy's address and shares one bucket.

## Admission at submit

A new transcription, conversion or edit, and `POST /v1/jobs/{id}/retry`, are admitted with the
tenant's row locked, so two requests at the same moment cannot both pass a limit. An idempotent
replay is answered before admission and never refused.

- **Queue limits** (`max_queued_jobs`, `max_queued_audio_hours`, and `POOL_MAX_QUEUED_HOURS` for
  all tenants of a pool together): `429 queue_full` with `Retry-After` from
  `QUEUE_FULL_RETRY_AFTER_SECS` (60).
- **Batch audio per day and month**: the usage records of every kind but `recognize` since the
  UTC day or month began, plus the audio of the tenant's open (queued and running) jobs.
  `429 quota_exceeded` with `Retry-After` until the next UTC day or month.
- **A job larger than a limit on its own** gets `413 too_large` with `details.quota`, no
  `Retry-After`: waiting never helps.
- **Storage**: uploads and conversion and edit outputs that are not deleted count, the internal
  recognition copies do not. An upload is checked before its body is read and again with its
  real size; conversions and edits are refused while the tenant is at its quota.

Before the media worker has probed a file, its audio counts as its size at
`ADMISSION_AUDIO_KBPS` (128 kbit/s), capped at `MEDIA_MAX_DURATION_SECS`. When the media
worker prepares a transcription's input, its probe gives the real length, which replaces the
estimate, and the day and month quotas are checked again; a transcription that no longer fits
fails with the job error `quota_exceeded`, and can be retried later. Conversions and edits are
not checked again after submit.

## Sharing the workers

The queue orders jobs by effective priority, and three rules keep one tenant from holding the
workers ([The queue](../architecture/queue.md)):

- **Ageing.** A claimable job's priority counts one higher for every `PRIORITY_AGING_MINUTES`
  (30) it has waited, up to 9. Low priorities are delayed, never stuck. `0` turns it off.
- **Running limit.** A tenant at `max_running_jobs` in a pool is skipped by the claim. Soft:
  claims at the same moment may pass it.
- **Tenant turns, media pool only.** A media worker remembers the last `CLAIM_TENANT_TURNS` (8)
  tenants it served, and another tenant's job of the same effective priority goes first. With
  one media worker the running limit never applies (between two jobs the tenant runs none), so
  turns are what keep one tenant's conversions from holding back another tenant's uploads. The
  memory is per worker and lost on restart.

The realtime worker shares each pinned model's waiting room between tenants in the same spirit
([Realtime recognition](../integrators/realtime.md)).

## Usage

```sh
specivo-speech tenants usage acme --from 2026-11-01 --to 2026-12-01 --group-by day,kind
```

sums the tenant's usage records (audio and compute milliseconds per kind and model), in UTC.
A client reads its own tenant's figures with `GET /v1/usage` and `GET /v1/quotas`.

## Limits of the limits

- Buckets are per process, not shared between replicas.
- The pool ceiling across tenants, the running limit and the recognize quota for calls in flight
  are soft.
- Output storage is not reserved at submit: a tenant just under `storage_gb` can still create
  outputs, up to `MEDIA_MAX_OUTPUT_BYTES` per job.
- One tenant can fill `POOL_MAX_QUEUED_HOURS` unless `TENANT_MAX_QUEUED_AUDIO_HOURS` is set
  below it.
- A rate-limited request still costs its key lookup.
- `Retry-After` of `queue_full` is fixed, not based on throughput.

## What's next

- [Tenants and keys](tenants-and-keys.md)
- [Settings](settings.md#quotas-and-limits)
- [Monitoring](monitoring.md)
