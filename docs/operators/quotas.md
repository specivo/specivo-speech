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
| `storage_gb` | `TENANT_STORAGE_GB` | 0 | Stored files and the expected outputs of open jobs, in GB (10^9 bytes) | 413 `too_large` |

A key can also carry a rate limit of its own:
`specivo-speech keys create ... --requests-per-minute 60`, changed with
`specivo-speech keys limit PREFIX --requests-per-minute N|none`. A request then has to pass both
the key's and the tenant's limit.

## Request rate limits

Each API and realtime process keeps a token bucket per limited key and per limited tenant: up to
N requests at once, refilled at N per minute. Every answer to a limited key or tenant carries
`RateLimit-Policy` and `RateLimit`, and a refusal carries `Retry-After`. Rate limits are off by
default.

**The limit is per process.** The buckets live in each process's memory (at most the 10,000 most
recently used) and are never shared, so N API replicas behind a load balancer allow up to N times
the limit, and each realtime worker counts its own requests on top. A restart empties the buckets.
Rate limits protect a process from bursts; with several replicas, either

- divide the limit by the number of replicas (`60` for a key on three replicas becomes `20`). This
  fits a balancer that spreads requests evenly; a client that sticks to one replica gets only its
  share; or
- limit requests at the reverse proxy, which sees all of them, and leave these limits as a
  backstop.

Use the [quotas checked in the database](#which-limits-hold-across-processes) for what must hold
whatever the number of processes.

**A refused key costs no query.** *Added in 0.4.0.* Once a key was refused by its own limit, its
next requests get the same `429` without a key lookup while its bucket is empty. The key is looked
up again at least every 5 seconds, so a revoked or expired key, or one of a suspended tenant, may
get `429` instead of `401` for that long, and a raised limit may take that long to count; a key
that is not being refused sees any of these on its next request. A key refused only by its
tenant's limit is looked up each time.

`POST /v1/webhook-endpoints/{id}/test` and `POST /v1/webhook-deliveries/{id}/redeliver` have a
tighter bucket of their own, because they make the deployment call out at once:
`WEBHOOK_SENDS_PER_MINUTE` (default 10) per tenant, for all API processes together. The bucket is a
row of the tenant in the database, taken in the transaction that queues the delivery, so a call
that ends without one (`404`, `409`) takes nothing. If the database's clock goes back, a
tenant waits a minute at most. `0` turns it off, and nothing is written.

### Which limits hold across processes

| Limit | Across processes |
|---|---|
| A key's and a tenant's requests per minute, the [throttle of failed keys](#the-throttle-of-failed-keys) | Per process: up to the number of processes times the limit |
| `max_queued_jobs`, `max_queued_audio_hours`, `audio_hours_per_day`, `audio_hours_per_month`, `storage_gb` | Exact when a request is admitted: checked in the database with the tenant's row locked. Audio and outputs not probed yet count with an [estimate](#admission-at-submit) |
| `WEBHOOK_SENDS_PER_MINUTE` | Exact: one bucket per tenant in the database |
| `recognize_seconds_per_day` | Exact: reserved in the database before the model runs, [calls in flight](#recognize-calls-in-flight) of every realtime process included |
| `max_running_jobs`, `POOL_MAX_QUEUED_HOURS` | Counted in the database over all processes, but soft: claims or submits at the same moment may pass them, and [fair shares](#the-pool-ceiling-and-fair-shares) may take a pool above its ceiling |

## The throttle of failed keys

A request with an `ssk_` token costs a database lookup, so failed lookups are throttled before
the database is asked, and the throttle is on by default:

- per client address and key prefix: `AUTH_FAILURE_BURST` (10) at once, refilled at
  `AUTH_FAILURES_PER_MINUTE` (30); per address over all prefixes, ten times that;
- IPv6 addresses count by /64; a missing or non-IP address shares one bucket;
- a token that does not look like a key gets `401` and is never counted;
- a key that authenticated in the last 24 hours passes the throttle, so clients behind a
  shared proxy keep working; it is still looked up every time, and loses that pass on its first
  failed lookup. The pass lives in the process's memory: a new key, a key idle for longer, and
  every key after a restart can be held back while someone at the same address sends wrong keys.

Beyond it the answer is `429 rate_limited`. Refusals are written to the
[audit log](../security/audit-log.md) as `auth.throttled`, at most one row per address and
minute and 30 rows a minute per process (the rest are counted in `auth.throttle_suppressed`).

Behind a reverse proxy, list the proxy in `FORWARDED_ALLOW_IPS`: otherwise every client has the
proxy's address and shares one bucket, and anyone's wrong keys can hold back valid ones. When the
throttle refuses a request that carries `X-Forwarded-For` from an address not listed there, the
process logs a warning that says so, at most once an hour; the `auth.throttled` rows show the address. A
client that reaches the service directly and sends the header itself causes the same warning.

## Admission at submit

A new transcription, conversion or edit, and `POST /v1/jobs/{id}/retry`, are admitted with the
tenant's row locked, so two requests at the same moment cannot both pass a limit. An idempotent
replay is answered before admission and never refused.

- **Queue limits** (`max_queued_jobs`, `max_queued_audio_hours`, and `POOL_MAX_QUEUED_HOURS` for
  all tenants of a pool together, [below](#the-pool-ceiling-and-fair-shares)): `429 queue_full`
  with a [`Retry-After`](#retry-after-of-queue_full).
- **Batch audio per day and month**: the usage records of every kind but `recognize` since the
  UTC day or month began, plus the audio of the tenant's open (queued and running) jobs.
  `429 quota_exceeded` with `Retry-After` until the next UTC day or month.
- **A job larger than a limit on its own** gets `413 too_large` with `details.quota`, no
  `Retry-After`: waiting never helps.
- **Storage**: uploads and conversion and edit outputs that are not deleted count, the internal
  recognition copies do not. Queued and running conversions and edits count with the
  [expected size of their outputs](#storage-reserved-for-outputs). An upload is checked before its
  body is read and again with its real size; a conversion or an edit is refused when its expected
  outputs do not fit. The refusal is retryable when they would fit without the reservations of
  other open jobs, and says so; when stored files are in the way, only deleting some helps.
- **A tenant suspended meanwhile** gets `401`, as its keys do.

Before the media worker has probed a file, its audio counts with the length that the header of a
WAV, AIFF or FLAC file tells, and any other file as its size at `ADMISSION_AUDIO_KBPS` (128 kbit/s);
both are capped at `MEDIA_MAX_DURATION_SECS`. A header of compressed audio in a WAV (MP3, ADPCM, GSM)
counts only with a sample rate, channels and a bit rate that the codec has, else the size does.

When the media worker takes a job, its probe gives the real length, which replaces the estimate in
every limit from then on, whatever the header said. For a transcription the day and month quotas are
checked again, also when the file's recognition audio exists already and nothing is probed: several
jobs on one file are counted one by one. `max_queued_audio_hours` is checked again for a transcription
that is longer than its submit counted (by more than 200 ms and 0.5 %, which an encoder may add):
otherwise a file of low bit rate or with an untrue header could put any number of hours in the queue.
A job whose length did not grow is never refused there, also when others filled the queue while it was
prepared. One that no longer fits fails with the job error `quota_exceeded`. It keeps its real length,
so a retry is refused right away, with no work done, until there is room. For a conversion or an edit it checks the
[storage](#storage-reserved-for-outputs) again the same way, not the audio quotas.
`max_queued_jobs` and the pool ceiling (`POOL_MAX_QUEUED_HOURS`) are checked at submit only: the
ceiling is shared, and the job of one tenant must not fail for what others queued.

### Storage reserved for outputs

A conversion or an edit reserves the expected size of its outputs when it is queued, and keeps the
reservation while it is queued or running. When it succeeds, the real size of its files takes the
reservation's place in the same transaction. When it fails, is cancelled or is deleted, the
reservation ends with it; a retry reserves again and may be refused. There is no counter that could
drift: the sum is read from the open jobs.

The expected size is the output's length (the clip's, when the request names one; an edit's cuts are
not subtracted) times what its format takes per second:

| Output | Per channel and hour |
|---|---|
| `playback` (Opus, 32 kbit/s) | 18 MB: the bit rate plus a quarter |
| `playback-aac` (64 kbit/s) | 36 MB: the bit rate plus a quarter |
| `recognition` (FLAC, 16 kHz, mono) | 115 MB: the uncompressed samples |
| `archive` (FLAC at the source's rate) | 346 MB at 48 kHz from a 16-bit source, 518 MB from any other: the uncompressed samples |
| A [format of your own](../integrators/conversions.md#a-format-of-your-own) (added in 0.4.0) | Its bit rate plus a quarter; FLAC as `archive`; WAV 346 MB at 48 kHz: the uncompressed samples |

Real FLAC of speech is about half of that. An archive of a lossless source (PCM, FLAC, ALAC) is never
counted much larger than the source: the uncompressed samples or the source's size plus 15 percent,
whichever is less (with `split` of a FLAC or ALAC source, that much per channel).

Length, channels, sample rate and codec come from the file's probe. Before the first job probed the
file, the API reads them from its first 64 KB when it is WAV, AIFF or FLAC, recognised by content,
whatever the client called it. What such a header declares about the length is not trusted beyond what
the file's size allows. Any other file nobody probed counts as 48 kHz stereo of 16 bits, as long as
its size says at `ADMISSION_AUDIO_KBPS`; an edit that keeps the format of such a file counts as large
as the file (twice that with `channels: split`). That is only a guess, so it refuses nothing while the tenant has room left: the job
reserves what there is, at most.

The media worker then replaces the reservation with the estimate of its own probe, before it writes
anything. When the outputs need more than was reserved and no longer fit, the job fails with the job
error `quota_exceeded`. The file keeps its probe, so the next request for it is refused at once. A job
that needs no more than it reserved is never refused here, also when the quota was lowered meanwhile.

The estimate is on the high side: a tenant close to its quota may be refused a job that would just have
fitted, and the difference is free again when the job ends. Outputs that turn out larger all the same
are kept and count with their real size; `MEDIA_MAX_OUTPUT_BYTES` bounds one job.

### The pool ceiling and fair shares

`POOL_MAX_QUEUED_HOURS` limits the audio that waits in one pool. While there is room under it, any
tenant may use that room, so a tenant alone (and a single-user installation) has the whole ceiling.
When the pool is full, only tenants that already have their **fair share** queued are refused. The
share is the ceiling divided by the number of tenants with jobs waiting in the pool, the asking one
included. A tenant below its share gets in above the ceiling, and so does one job of a tenant with
nothing queued, whatever its length. So no tenant can keep the others out.

With a ceiling of 100 hours: tenant A alone queues 100 hours. B comes and may queue 50; A gets
`queue_full` until its own queue is below 50 hours or the pool has room again.

What waits can therefore pass the ceiling. With `n` tenants that fill their share one after the
other it is at most the ceiling × (1 + 1/2 + ... + 1/n), plus one job each: 1.5 times the ceiling
for two tenants, 2.9 times for ten. Set `TENANT_MAX_QUEUED_AUDIO_HOURS` as well for a hard limit per
tenant. The jobs of suspended tenants do not count.

The point at which a tenant is refused tells it roughly how many tenants have jobs waiting in the
pool (never which, nor how much). Leave the ceiling off where that must not be known.

### Retry-After of queue_full

The time the tenant needs to make room, at its own pace: the batch jobs it finished in the last hour
(their number for `max_queued_jobs`, the length of their inputs for the audio limits) over the time
since the first of them. For the pool's ceiling only jobs that ended in that pool count:
conversions and edits for `media`, the transcriptions that ran in it for an inference pool. Room means at most an empty queue
of its own. The answer is at least 5 seconds and at most 15 minutes. With fewer than two such jobs in
the last hour it is `QUEUE_FULL_RETRY_AFTER_SECS` (60). Other tenants matter only through the size of
the fair share.

### Recognize calls in flight

For a tenant with `recognize_seconds_per_day`, a call counts from the moment its length is known,
before the model runs, in every realtime process: it adds a row of `recognize_calls`, which its
usage record replaces. The reservations of one tenant run one after the other, so the quota is never
passed and as many calls get in as fit. What a refused call is told:

- the recorded audio of the day leaves no room for it: `429 quota_exceeded`, `Retry-After` until the
  next UTC day;
- only calls in progress are in the way: `429 quota_exceeded`, `Retry-After` of the call's deadline
  (`RECOGNIZE_DEADLINE_SECONDS`), by when they are recorded or gone;
- the call is longer than the whole quota: `413 too_large`;
- the tenant has so many calls at once that the reservation waits more than 2 seconds, or half of the
  call's time left: `503 busy`.

A call that ends without a usage record (`503 busy`, an error, a client that went away) gives its audio
back. A killed process leaves its rows behind: they stop counting 60 seconds after the call's
deadline, and the housekeeper deletes them. Without the quota the call makes no extra query.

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
Silence written into a gap of the recording counts as audio, for transcriptions, conversions and
edits alike: the output, or the audio that is recognised, holds it.
A client reads its own tenant's figures with `GET /v1/usage` and `GET /v1/quotas`. Records are kept
for `RETENTION_USAGE_MONTHS` (13) whole months before the current one
([Usage records](retention.md#usage-records)).

## Limits of the limits

- Request rate limits are per process, not shared between replicas: up to N times the limit on N
  replicas ([Request rate limits](#request-rate-limits)).
- The running limit and the pool ceiling are soft: tenants submitting at the same moment do not see
  each other's jobs, and fair shares may take the pool above its ceiling.
- The storage reserved for outputs is an estimate: outputs larger than it are kept.
- A request refused by the tenant's rate limit alone still costs its key lookup.

## What's next

- [Tenants and keys](tenants-and-keys.md)
- [Settings](settings.md#quotas-and-limits)
- [Monitoring](monitoring.md)
