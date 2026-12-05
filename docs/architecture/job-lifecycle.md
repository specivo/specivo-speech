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
    M->>DB: probe on the upload, derived file row, job to pool inference, NOTIFY speech_jobs_inference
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
the models that every live inference worker has installed. Whatever cannot run is refused here
with 422 (`unsupported_language`, `model_unavailable`, `alignment_unavailable`,
`diarization_unavailable`), or 503 `not_ready` when no inference worker is running. A job is
never queued only to fail later for a reason known at submit. The plan is stored on the job and
the worker runs it as it is. See [Model routing](model-routing.md).

**3. The media pool prepares the audio.** The job starts in the `media` pool. A media worker
claims it, copies the upload into a scratch directory of the job's own, probes it and converts
it to the recognition format (16 kHz mono FLAC) with ffmpeg running in the
[media sandbox](../security/media-sandbox.md). It stores the result as a derived file (role
`recognition`, `derived_from` the upload) and, in one transaction, writes the probe on the
upload's row, adds the events `prepared` and `handed_over`, and moves the job to the
`inference` pool with `status=queued`. That update is conditional on the worker still holding
the claim, and it wakes the inference pool.

A second job on the same upload finds the recognition copy and starts in the `inference` pool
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
    M->>M: probe; ffmpeg per output in the sandbox; probe, decode and check each output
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
    M->>M: ffmpeg decodes the stream to raw PCM; the worker edits the samples
    M->>M: ffmpeg encodes from raw PCM; probe, decode and measure the output
    M->>B: store the output
    M->>DB: one transaction: job succeeded with result, output file row (role edited), probe on the input, usage, outbox job.succeeded; with delete_source the tombstones and their receipt
    M->>B: with delete_source: remove the deleted files' blobs
    M->>DB: complete the receipt (how many went, when)
```

The edit itself never reaches ffmpeg: no filter graph is built from the request. ffmpeg only
decodes to raw PCM and encodes from it; the ranges are applied in Python on the decoded samples
(`media/edit_audio.py`). With `delete_source`, the files are marked deleted in the finishing
transaction and their blobs removed right after it commits, as every deletion does: a blob that
cannot be removed belongs to no live file, and the blob sweep removes it. A failed commit
therefore never leaves a live file without its content.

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
