# Idempotency

Networks fail between a request and its answer. When a create times out, you do not know
whether the file was stored or the job queued. Both creates, `POST /v1/files` and
`POST /v1/transcriptions`, take an `Idempotency-Key` header that makes a retry safe:

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -H "Idempotency-Key: 7c0e1f52-upload-meeting-2026-12-04" \
  -F file=@meeting.m4a \
  "$SPEECH_URL/v1/files"
```

## Rules

- **Choose one key per intended create** and send the same key with every retry of it. A UUID
  you store with your own record works well. Keys are printable ASCII, 1 to 200 characters.
- Keys belong to your tenant and to one operation: the same key on `/v1/files` and on
  `/v1/transcriptions` are two different keys.
- A key is remembered for 24 hours (`IDEMPOTENCY_TTL_SECS` on the server).

| Situation | Answer |
|---|---|
| First request | Runs normally |
| Retry with the same key and the same request | The first response's status (`201` or `202`) with the resource **as it is now**, and `Idempotency-Replayed: true`. A file deleted since shows `status: deleted`; a deleted job answers `404` |
| Same key, different request (other fields, other file content) | `409 idempotency_key_reused` |
| Same key while the first request is still running | `409 idempotency_key_in_progress` with `Retry-After`, answered before the body is read, so a large upload is not sent twice |
| The first request failed (any 4xx or 5xx) | Nothing is remembered: the key is free, and a retry runs afresh |

"The same request" means the same route, the same fields and, for an upload, the same content
size and SHA-256 (for a [fetch by URL](fetch-by-url.md), the same URL).

## Retrying well

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    C->>A: POST /v1/transcriptions, Idempotency-Key K
    A--xC: connection lost after the job was queued
    C->>A: retry, same body, Idempotency-Key K
    A-->>C: 202, the same job as it is now, Idempotency-Replayed: true
```

- Retry on network errors, on `5xx`, on `408 request_timeout`, and on `409` and `503` answers
  that carry `Retry-After` (wait that long). Use the same key.
- Do not retry `4xx` answers other than these without changing the request: they fail the same
  way again.
- Without an `Idempotency-Key` a retried create may store a second file or queue a second job.

The other writes need no key: cancelling a job twice, retrying a failed job twice or deleting
twice gives a defined answer each time (see [Following a job](polling.md)).

## What's next

- [Errors](errors.md): which errors are retryable.
- [Following a job](polling.md)
