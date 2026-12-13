# A job's life

This page follows one transcription from the upload to the transcript, and then a conversion: which process does what,
and what each step writes. The client side of the same flow is in
[Using the API](../integrators/index.md).

## The sequence

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant A as API
    participant DB as PostgreSQL
    participant B as Blob store
    participant M as Media worker
    participant I as Inference worker

    C->>A: POST /v1/files (media, Idempotency-Key)
    A->>B: store the upload under t/<tenant>/files/<id>/content
    A->>DB: insert the files row (role source)
    A-->>C: 201 file
    C->>A: POST /v1/transcriptions {file_id, language, ...}
    A->>DB: read live workers and their installed models
    A->>A: plan: a model for every stage, or 422 now
    A->>DB: insert the job (pool media, plan), NOTIFY speech_jobs_media
    A-->>C: 202 job queued, Location /v1/jobs/{id}
    M->>DB: claim (FOR UPDATE SKIP LOCKED), lease starts
    M->>B: copy the upload into the job's scratch directory
    M->>M: ffprobe and ffmpeg in the sandbox: 16 kHz mono FLAC
    M->>B: store the recognition copy (a derived file)
    M->>DB: probe on the upload, derived file row, job to the planned inference pool, NOTIFY speech_jobs_<pool>
    I->>DB: claim, lease starts
    I->>B: materialise the recognition audio
    loop each planned stage
        I->>I: run the stage (vad, language_id, recognition, alignment, diarization)
        I->>B: write the stage checkpoint
        I->>DB: record the stage, progress
    end
    I->>B: store the transcript (zstd JSON)
    I->>DB: transcript row, job succeeded, outbox job.succeeded
    I->>B: delete the checkpoints
    Note over C,I: the housekeeper sends job.succeeded to the tenant's webhooks
    loop until a final status, or the webhook arrives
        C->>A: GET /v1/jobs/{id}
        A-->>C: status, stage, progress
    end
    C->>A: GET /v1/jobs/{id}/transcript
    A->>B: read the transcript
    A-->>C: JSON, or VTT, SRT, text
```

## Step by step

**1. Upload.** `POST /v1/files` streams the body into the blob store. Limits apply before
and while the body is read: `Content-Length` above `MAX_UPLOAD_BYTES` (2 GB by default) plus 1 MiB for the form is a
413 before a byte is read, at most `MAX_CONCURRENT_UPLOADS` uploads run at once per process and
`MAX_CONCURRENT_UPLOADS_PER_TENANT` per tenant (503 `busy` above that), and a body that arrives
slower than `UPLOAD_MIN_BYTES_PER_SEC` after a grace period is cut off with 408. The blob is
stored first, then the row is committed. A client can also upload and submit in one call:
`POST /v1/transcriptions` as `multipart/form-data` with the media and an `options` part.

**2. Submit and plan.** `POST /v1/transcriptions` checks the request as it will run. The
tenant's default language is filled in, and the planner picks the model of every stage from
the models that every live worker of an inference pool has installed, and with several pools
(`INFERENCE_POOLS`, added in 0.4.0) the pool that fits best. Whatever cannot run is refused here
with 422 (`unsupported_language`, `model_unavailable`, `alignment_unavailable`,
`diarization_unavailable`), or 503 `not_ready` when no inference worker that could run it is running. A job is
never queued only to fail later for a reason known at submit. The plan is stored on the job and
the worker runs it as it is. See [Model routing](model-routing.md).

**Admission.** *Added in 0.3.0.* Before a job is inserted, the request passes the key check and
the tenant's limits, in this order:

```mermaid
flowchart TD
  R["Request with a Bearer key"] --> T{"too many failed key lookups<br/>from this address?"}
  T -->|"yes"| E1["429 rate_limited<br/>(the database is not asked)"]
  T -->|"no"| K{"key valid?"}
  K -->|"no"| E2["401 unauthorized"]
  K -->|"yes"| N{"client address allowed for the key?"}
  N -->|"no"| E3["403 address_not_allowed"]
  N -->|"yes"| L{"key or tenant over its<br/>requests per minute?"}
  L -->|"yes"| E4["429 rate_limited"]
  L -->|"no"| S{"scope allows the route?"}
  S -->|"no"| E5["403 insufficient_scope"]
  S -->|"yes"| I{"Idempotency-Key seen before?"}
  I -->|"yes"| RP["replay the first answer<br/>(never refused)"]
  I -->|"no"| P["check the request's fields (422)"]
  P --> X["lock the tenant's row, count its queue and usage"]
  X --> A{"the job alone larger<br/>than an audio limit?"}
  A -->|"yes"| E8["413 too_large"]
  A -->|"no"| Q{"queued jobs or audio,<br/>or the pool's queued audio, over a limit?"}
  Q -->|"yes"| E6["429 queue_full"]
  Q -->|"no"| D{"daily or monthly audio over its quota?"}
  D -->|"yes"| E7["429 quota_exceeded"]
  D -->|"no"| L2{"can a pool run it (the plan)?"}
  L2 -->|"no"| E9["422, or 503 not_ready"]
  L2 -->|"yes"| J["insert the job, NOTIFY"]
```

- The failed-key throttle and the rate limits are token buckets in each API (and realtime)
  process's memory: with several replicas a client gets up to that many times the limit. A key
  its own limit refused in the last 5 seconds is refused again without the lookup while its bucket
  is empty (added in 0.4.0).
- Admission runs in the transaction that inserts the job, with the tenant's row locked
  (`FOR NO KEY UPDATE`; locks are taken tenant, then file, then job), so one tenant's
  submissions are counted one after the other. The pool ceiling (`POOL_MAX_QUEUED_HOURS`) counts
  every tenant's queued audio, refuses only a tenant that has its
  [fair share](../operators/quotas.md#the-pool-ceiling-and-fair-shares) queued already, and is
  soft across tenants. A tenant found suspended under the lock gets `401`.
- A request that a queue limit refuses is never planned, and one that cannot run is told so last. With
  several inference pools the ceiling (`POOL_MAX_QUEUED_HOURS`) is checked for the pool the job is
  planned for, so the plan is made then. A request that cannot run has no such pool: it gets its 422
  where a single full pool would answer 429. An upload that
  submits in one call is checked against the limits before its body is read; with several pools the
  inference pool's ceiling only after it.
- A job's audio is its input's probed duration. An input not yet probed counts with the
  length in its header (WAV, AIFF, FLAC) or as its size at `ADMISSION_AUDIO_KBPS` (128 kbit/s), at most `MEDIA_MAX_DURATION_SECS`; the estimate is stored
  as `jobs.audio_ms` and replaced by the media worker's probe. Daily and monthly audio is the
  usage records since the UTC day or month began plus the `audio_ms` of every queued and running
  job.
- An upload, a conversion and an edit are also checked against the tenant's `storage_gb`. A
  conversion or an edit stores the expected size of its outputs on the job
  (`jobs.reserved_bytes`), which counts as stored while the job is open. The media worker puts the
  estimate of its own probe in its place before it writes anything; a job whose outputs no longer
  fit fails with `quota_exceeded`. A
  retry (`POST /v1/jobs/{id}/retry`) is admitted again like a new job.

The limits and their settings are on [Quotas and limits](../operators/quotas.md); the answers a
client sees are in [Errors](../integrators/errors.md).

**Trace context.** *Added in 0.3.0.* A `traceparent` header on the request that creates a job is
stored on the job (`jobs.trace_parent`), so the workers' spans join the request's trace even
hours later, when tracing is on ([Monitoring](../operators/monitoring.md)).

**3. The media pool prepares the audio.** The job starts in the `media` pool. A media worker
claims it, copies the upload into a scratch directory of the job's own, probes it and converts
it to the recognition format (16 kHz mono FLAC) with ffmpeg running in the
[media sandbox](../security/media-sandbox.md). It stores the result as a derived file (role
`recognition`, `derived_from` the upload) and, in one transaction, writes the probe on the
upload's row, adds the events `prepared` and `handed_over`, and moves the job to the
inference pool of its plan with `status=queued`. Since 0.3.0 the probe also replaces the job's
estimated `audio_ms` with the real duration, and the worker checks the tenant's daily and
monthly audio quotas again with it: a job that no longer fits fails with the permanent code
`quota_exceeded` (it can be retried later). That update is conditional on the worker still holding
the claim, and it wakes that pool.

A second job on the same upload finds the recognition copy and starts in its inference pool
directly. An inference worker that claims a job without a recognition copy hands it back to
`media` without spending an attempt; a job that moves between pools more than four times fails
with `handover_limit`.

**4. The inference pool runs the stages.** An inference worker claims the job, materialises
the FLAC (a scratch copy when the store is S3) and runs the planned stages in order: voice
activity, language identification (when the language is not given), recognition, alignment,
diarization. After each stage it writes a checkpoint blob and
records the stage on the job. A later attempt of the same job restores finished stages from
their checkpoints instead of running them again. See [The stage pipeline](pipeline.md).

**5. The transcript.** The worker assembles the segments into the
[transcript document](../integrators/transcript-format.md), stores it as zstd-compressed
canonical JSON at `t/<tenant>/transcripts/<id>.json.zst`, and in one transaction inserts the
transcript row, marks the job `succeeded`, adds the `succeeded` event and writes the
`job.succeeded` outbox event. The transcript and the job record get their expiry from the
periods stored on the job at submit. The checkpoints are deleted. When the job's request asked
for `retention.source=delete_on_success`, the source file and its recognition copy are deleted
after the job succeeded, with a receipt of cause `retention`.

**6. Reading the result.** The client follows the job at its `Location` until it reaches a
final status, or waits for its [webhook](../integrators/webhooks.md), then reads
`GET /v1/jobs/{id}/transcript` (or `GET /v1/transcripts/{id}`). The
full JSON is streamed as stored; views (a time range, without words) and the VTT, SRT and text
exports are rendered on request in a bounded thread pool and cached. See
[Following a job](../integrators/polling.md).

## A conversion job

*Added in 0.2.0.* A conversion (`POST /v1/conversions`, see
[Conversions](../integrators/conversions.md)) is a job of type `conversion` that stays in the
`media` pool from start to end; no inference worker ever sees it.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant DB as PostgreSQL
    participant B as Blob store
    participant M as Media worker

    C->>A: POST /v1/conversions {file_id, preset, ...}
    A->>A: check the options (and the file's probe, when it has one), or 422 now
    A->>DB: insert the job (type conversion, pool media, request.conversion), NOTIFY speech_jobs_media
    A-->>C: 202 job queued
    M->>DB: claim, lease starts, stage converting
    M->>B: copy the input into the job's scratch directory
    M->>M: probe, then ffmpeg per output in the sandbox, then probe, decode and check each output
    M->>B: store the outputs
    M->>DB: job succeeded with result, output file rows (role converted), probe on the input, usage, outbox job.succeeded
```

The finishing transaction writes the job's result first, conditional on the claim, so a worker
that lost the job writes nothing; the outputs' blobs are removed again when the transaction
fails. A check that fails, or any refusal, fails the job with a fixed code and keeps no output.
`DELETE /v1/jobs/{id}` deletes the outputs with the job; the input stays.

## An edit job

*Added in 0.2.0.* An edit (`POST /v1/edits`, see [Edits](../integrators/edits.md)) is a job of
type `edit` that also stays in the `media` pool.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant DB as PostgreSQL
    participant B as Blob store
    participant M as Media worker

    C->>A: POST /v1/edits {file_id, operations, ...}
    A->>A: check the ranges (and the file's probe, when it has one), or 422 now
    A->>DB: insert the job (type edit, pool media, request.edit), NOTIFY speech_jobs_media
    A-->>C: 202 job queued
    M->>DB: claim, lease starts, stage editing
    M->>B: copy the input into the job's scratch directory
    M->>M: ffmpeg decodes the stream to raw PCM and the worker edits the samples
    M->>M: ffmpeg encodes from raw PCM, then probe, decode and measure the output
    M->>B: store the output
    M->>DB: one transaction: job succeeded with result, output file row (role edited), probe on the input, usage, outbox job.succeeded, with retime_transcript_id the new transcript, and with delete_source the tombstones and their receipt
    M->>B: with delete_source: remove the deleted files' blobs
    M->>DB: complete the receipt (how many went, when)
```

The edit itself never reaches ffmpeg: no filter graph is built from the request. ffmpeg only
decodes to raw PCM and encodes from it; the ranges are applied in Python on the decoded samples
(`media/edit_audio.py`). With `delete_source`, the files are marked deleted in the finishing
transaction and their blobs removed right after it commits, as every deletion does: a blob that
cannot be removed belongs to no live file, and the blob sweep removes it. A failed commit
therefore never leaves a live file without its content.

**Operations by transcript segment** (added in 0.3.0). An operation may name a transcript and
its segment ids instead of a range. The API reads those segments' times at submit (the
transcript must be on the edited file's timeline) and stores the resulting ranges on the job,
with the segment ids as given and never their text; the media worker sees only ranges. Ranges
count from the first decoded sample of the audio stream, the timeline the transcripts use.

**The output's transcript** (added in 0.4.0). With `retime_transcript_id` the media worker carries a
transcript of the input onto the output's timeline (`workers/edit_transcript.py`,
`transcript/retime.py`). The submit checks the transcript's row and its timeline, which it takes
from the job that made it, so no document is parsed there. The worker checks the row before the
tools start, parses the document once after them (up to `TRANSCRIPT_RENDER_MAX_MB`), and checks
and locks the row again in the finishing transaction, which stores the output and the new
transcript together: a transcript deleted in between fails the job, and neither row nor blob
stays. The new document is built field by field, not copied and cleaned, so a field nobody
decided on is dropped. The old transcript is never changed; with `delete_source` it becomes a
tombstone in the same transaction as the source.

**Time maps across a chain** (added in 0.3.0). Every conversion and edit stores the map of its
output's time to its input's time on its job record (`result.time_map`).
`GET /v1/edits/{id}/time-map?relative_to=<file>` composes them: from the edit's input it walks
back through the succeeded jobs that wrote each `converted` or `edited` file, at most 32 steps,
and composes their maps in order. Recognition copies are not part of a chain. Since the maps come
from job records, a chain survives the deletion of its files, but ends where a job record is
gone.

```mermaid
flowchart RL
  O["edit output"] -->|"map of edit 2"| E1["edited file"]
  E1 -->|"map of edit 1"| C["converted file"]
  C -->|"map of the conversion"| U["upload<br/>(relative_to)"]
```

## After the job: webhooks and expiry

*Added in 0.2.0.* What happens after a job ends is the housekeeper's work, never a worker's. The
outbox event the job wrote in its last transaction becomes one delivery per subscribed endpoint,
and the data the job left behind is deleted when its time comes.

```mermaid
sequenceDiagram
    participant DB as PostgreSQL
    participant H as Housekeeper
    participant W as Tenant's receiver
    participant B as Blob store

    H->>DB: fan out outbox events: one delivery per subscribed endpoint
    H->>W: signed POST {type, data.job} (egress checked)
    W-->>H: 2xx, or a failure: retried on the schedule
    H->>DB: record the attempt
    Note over H,DB: every HOUSEKEEPER_SWEEP_SECS
    H->>DB: expired files, transcripts, job records: tombstone or delete, write a receipt (cause expiry)
    H->>B: remove their blobs
```

- **Webhooks:** at least once, signed, retried for about 21 hours; see
  [The queue](queue.md#webhook-delivery) and [Webhooks](../integrators/webhooks.md).
- **Expiry:** the upload goes a set time after its last job, outputs and the transcript a set
  time after they were made (the transcript leaves a tombstone that answers `410`), and the job
  record once its own period has passed and its transcript is gone. See
  [Retention and deletion](../operators/retention.md).

## When something goes wrong

| What happens | Where it is handled | Result |
|---|---|---|
| A stage hits a transient error (out of memory, a timeout) | The stage runner, in place | Up to 3 tries in all (2 retries) with backoff; out of memory halves the batch in use, down to 1 |
| The job fails with a transient error | The queue | Back to `queued` with `attempts + 1` and a backoff (60 s doubling, at most 30 min), up to `max_attempts` |
| The file is unreadable, has no audio, or is too long | The media worker | `failed` at once with a permanent code (`unsupported_input`, `no_audio_stream`, `duration_too_long`, ...) |
| The worker gets SIGTERM (a deploy, a restart) | The worker | The job is handed back: `queued` again, no attempt spent |
| The worker dies or loses the database | The lease sweep in another daemon | Back to `queued` with `lease_losses + 1`; at 3 the job fails with `worker_crashed` |
| The client cancels | The API, then the worker at its next safe point | `cancelled` |
| A preferred stage (alignment, diarization) cannot run | The stage runner | The job still succeeds, with a warning |

The states and counters are on [The queue](queue.md).

## What's next

- [The queue](queue.md): the states, leases and hand-back in detail.
- [The stage pipeline](pipeline.md): what runs inside the inference worker.
