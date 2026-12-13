# Following a job

A transcription runs in the background. After `POST /v1/transcriptions` answers `202`, follow
the job at its `Location` (`/v1/jobs/{id}`) until it reaches a final status, or register a
[webhook](webhooks.md) (added in 0.2.0) and be told when it does.

| | Polling | Webhooks |
|---|---|---|
| Needs | A key with `read` | A key with `webhooks` to register, and a public HTTPS receiver |
| You learn of the end | At your next poll | Within seconds, signed |
| Progress (`stage`, `progress`) | Yes | No: only the end (`job.succeeded`, `job.failed`, `job.cancelled`) |
| When your side is down | Nothing is lost | Retried for about 21 hours, then visible in the delivery log and redeliverable |
| Behind a firewall | Works | The deployment must reach your receiver |

Both work together: a webhook receiver that missed an event can still read the job, and a
client can poll as a fallback when no event arrived after a while.

## Job status

| `status` | Meaning | Final |
|---|---|---|
| `queued` | Waiting for a worker; also after a hand-back or a retry with backoff | No |
| `running` | A worker holds it. `stage` and `progress` say how far it got | No |
| `succeeded` | The transcript is ready: `result.transcript_id`, and `result.transcript_expires_at` says until when | Yes |
| `failed` | `error.code` says why, `error.retryable` whether a retry may help | Yes |
| `cancelled` | Cancelled on request | Yes |

A job may go from `running` back to `queued` without failing: when it moves from the media
worker to the inference worker, when a worker shuts down, or after a transient error. That is
normal; keep polling. The set of statuses is closed for all of `/v1`.

While it runs:

- `stage` is `preparing` (the media worker probes and converts the upload), then `vad`,
  `recognition`, `alignment`, `diarization`; a [conversion](conversions.md) shows `converting`
  and an [edit](edits.md) `editing` (added in 0.2.0);
- `progress` goes from 0 to 1, weighted by stage, with recognition the largest share;
- `stages[]` lists each planned stage with its status, model, tries and duration;
- `attempt` and `max_attempts` count the tries of the whole job.

`warnings[]` on a succeeded job lists what a preferred stage could not do, for example
`alignment_unavailable` or `diarization_failed`.

`result.transcript_expires_at` (added in 0.3.0) is when retention deletes the transcript: the
time it was stored plus the job's `retention.transcript_days`, or the date the operator's
retention backfill gave it. Fetch the transcript before then; afterwards
`GET /v1/transcripts/{id}` answers `410 transcript_expired`. It is `null` when the transcript is
kept until deleted, or is already gone. An edit that made a transcript
(`result.retimed_transcript_id`, added in 0.4.0) shows its expiry there too. While an expired transcript waits for the sweep, it
shows a past time. See [Retention](retention.md).

## How often to poll

A sensible pattern: poll every 2 seconds for the first half minute, then back off to every 10 to
30 seconds, longer for long recordings. A one-hour recording takes minutes on a GPU and can take
longer on a CPU. Polling has no limit of its own, but keep it modest: every poll is a database
read, and a deployment may limit the requests of a key or a tenant per minute (`429
rate_limited`, see [Rate limits and quotas](limits.md)).

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    C->>A: POST /v1/transcriptions
    A-->>C: 202 queued, Location /v1/jobs/{id}
    loop until succeeded, failed or cancelled
        C->>A: GET /v1/jobs/{id}
        A-->>C: status, stage, progress
        C->>C: wait (2 s, growing to 30 s)
    end
    C->>A: GET /v1/jobs/{id}/transcript
    A-->>C: 200 transcript
```

`GET /v1/jobs/{id}/transcript` itself answers `409 transcript_not_ready` with `Retry-After`
while the job is queued or running, and `409 transcript_unavailable` when it failed or was
cancelled. A client can poll that URL directly, honouring `Retry-After`.

To find jobs again later, list them: `GET /v1/jobs` filters by status, `client_ref` and
creation time (`created_after`, `created_before`, with a time zone offset such as `Z` or
`+07:00`; without one the answer is `422 invalid_params`).

- Both bounds are exclusive and compare with the job's `created_at`, exactly, finer digits
  included: `created_before=2026-06-01T12:00:00.123Z` does not list a job created at
  `2026-06-01T12:00:00.123000Z`, while `created_before=2026-06-01T12:00:00.124Z` does.
- `created_at` of a job, a file or a transcript is the time inside its id (a UUID v7), in UTC
  and whole milliseconds. A job's is when the create request made it; a file's is when its upload
  began, not when it finished.

## History

`GET /v1/jobs/{id}/events` lists what happened to a job, oldest first: `created`, `claimed`,
`preparing`, `prepared`, `converting` (added in 0.2.0), `handed_over`, `stage_started`, `stage_finished`, `stage_retry`,
`stage_restored`, `retry_scheduled`, `handed_back`, `lease_lost`, `cancel_requested`,
`cancelled`, `retried`, `succeeded`, `failed`. Events carry ids, codes and timings, never
content. Since 0.3.0 the `claimed` event's `data` has `wait_ms`: how long the job waited in the
queue, from when it became claimable to the claim.

## Cancel

`POST /v1/jobs/{id}/cancel`:

- a queued job is cancelled at once: `200` with the job `cancelled`;
- a running job answers `202` with `cancel_requested: true`; the worker stops at its next safe
  point and the job ends `cancelled`. A job that is already storing its result may still end
  `succeeded`;
- a cancelled job answers `200` again; a finished one answers `409 job_not_cancellable`.

The input file is kept.

## Retry

`POST /v1/jobs/{id}/retry` puts a `failed` job back in the queue with the same request and fresh
attempts, starting from the first stage. It needs the input file to still exist; otherwise, or
for a job that did not fail, `409 job_not_retryable`.

Since 0.3.0 a retry is admitted like a new job: the tenant's queue limits and audio quotas apply,
so it can answer `429 queue_full`, `429 quota_exceeded` or `413 too_large`
([Rate limits and quotas](limits.md)).

Look at `error.retryable` first: a job that failed with `unsupported_input` or `no_speech` fails
the same way again.

## Delete

`DELETE /v1/jobs/{id}` deletes the job, its events and its transcript, and answers `204`. A
queued or running job answers `409 job_active`: cancel it first. Since 0.3.0 the answer always
carries a `Deletion-Receipt` header: when no output files went with the job, the receipt lists
the job itself. A `job.deleted` [webhook](webhooks.md#retention-events) follows, after
`transcript.deleted` when the transcript went with it (added in 0.4.0). The input file is a resource of
its own: delete it with `DELETE /v1/files/{id}`, or submit with
`"retention": {"source": "delete_on_success"}` to have it deleted when the job succeeds.

## What's next

- [Transcript format](transcript-format.md): what `GET /v1/jobs/{id}/transcript` returns.
- [Errors](errors.md): job error codes.
