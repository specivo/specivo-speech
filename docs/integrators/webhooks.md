# Webhooks

Added in 0.2.0. Instead of polling a job until it ends, register an endpoint and the service
POSTs an event to it when the job succeeds, fails or is cancelled. Each request is signed, so
your receiver can check that it came from this deployment and was not replayed.

Webhooks tell you **that** a job ended; they carry no content. Fetch the transcript with your
own key, as after polling.

## Register an endpoint

Webhook endpoints need a key with the `webhooks` scope (or `admin`). Keys with only `batch` or
`read` cannot see or change them.

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/hooks/speech", "events": ["job.succeeded", "job.failed", "job.cancelled"], "description": "Transcripts"}' \
  "$SPEECH_URL/v1/webhook-endpoints"
```

The answer is `201` with the endpoint and its signing secret:

```json
{
  "id": "0193b2f0-1c2d-7e3f-8a4b-5c6d7e8f9a0b",
  "url": "https://example.com/hooks/speech",
  "description": "Transcripts",
  "events": ["job.succeeded", "job.failed", "job.cancelled"],
  "enabled": true,
  "disabled_reason": null,
  "previous_secret_expires_at": null,
  "failing_since": null,
  "created_at": "2026-12-05T09:14:25.120Z",
  "updated_at": "2026-12-05T09:14:25.120Z",
  "secret": "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSwI9sCJpXfHzA="
}
```

**The secret is shown only in this answer** (and after a rotation). Store it with your
receiver's configuration. The service keeps it encrypted and never returns it again.

Rules for the URL, checked now and again before every delivery:

- `https` only. A deployment can allow plain `http` to a receiver on its own machine
  (`WEBHOOK_ALLOW_HTTP_LOOPBACK`), for local development.
- Every address the host resolves to must be public. Private, loopback, link-local, carrier-grade
  NAT and multicast addresses are refused unless the deployment allows the network
  (`EGRESS_ALLOW_CIDRS`); cloud metadata addresses are always refused.
- No user name or password, no fragment, port 1 to 65535, at most 2048 characters; path and
  query in ASCII (percent-encode other characters).

A refused URL answers `422 invalid_params` with a field error on `url`. A tenant has at most 20
endpoints by default (`409 webhook_endpoint_limit`). A deployment that has not set its secret key
answers `503 webhooks_unavailable`.

`POST /v1/webhook-endpoints` takes no `Idempotency-Key`: the secret is shown once, so a replay
could not show it again. If a create times out, list the endpoints and delete the one you do not
use.

| Method and path | Purpose |
|---|---|
| `POST /v1/webhook-endpoints` | Register; `201` with the secret |
| `GET /v1/webhook-endpoints` | Every endpoint of the tenant, newest first (`{"data": [...]}`) |
| `GET /v1/webhook-endpoints/{id}` | One endpoint (never its secret) |
| `PATCH /v1/webhook-endpoints/{id}` | Change `url` (checked again), `events`, `description` (`null` clears it), or `enabled` |
| `DELETE /v1/webhook-endpoints/{id}` | Delete it with its delivery log; pending deliveries are not sent |
| `POST /v1/webhook-endpoints/{id}/rotate-secret` | A new secret, shown once; the old one keeps signing for 24 hours |
| `POST /v1/webhook-endpoints/{id}/test` | Queue a `ping` event; `202` with its delivery |
| `GET /v1/webhook-deliveries` | The delivery log, newest first; filters `job_id`, `endpoint_id`, `status` |
| `GET /v1/webhook-deliveries/{id}` | One delivery |
| `POST /v1/webhook-deliveries/{id}/redeliver` | Send a finished delivery again; `202` with the new delivery |

An id of another tenant answers `404`, the same as an unknown one.

## Events

| Event | When |
|---|---|
| `job.succeeded` | The job reached `succeeded` (possibly with `warnings`) |
| `job.failed` | The job reached `failed` after its last attempt |
| `job.cancelled` | The job was cancelled (on request, or when a running job stopped at a safe point) |
| `ping` | `POST /v1/webhook-endpoints/{id}/test`; sent whatever the endpoint's `events` |

An endpoint receives the events listed in its `events` that happen after it was registered
(never older ones), while it is enabled. More event types will be added inside
`/v1`; a receiver should answer `2xx` to a type it does not know and ignore it.

## The request

`POST` to the endpoint's URL with `Content-Type: application/json`, a `User-Agent` of
`specivo-speech-webhooks/<version>`, no cookies and no credentials, and three headers from the
[Standard Webhooks](https://www.standardwebhooks.com/) specification:

| Header | Value |
|---|---|
| `webhook-id` | The event's id. The same on every retry and on a redelivery: deduplicate by it |
| `webhook-timestamp` | Unix seconds when this attempt was signed |
| `webhook-signature` | `v1,<base64 signature>`; two of them, separated by a space, for 24 hours after a rotation |

The body:

```json
{
  "type": "job.succeeded",
  "id": "0193b300-aaaa-7bbb-8ccc-0123456789ab",
  "timestamp": "2026-12-05T09:20:11.482Z",
  "created_at": "2026-12-05T09:20:11.482Z",
  "data": {
    "job": {
      "id": "0193b2f1-02aa-7e0f-b1c4-77d2a9f0c3e8",
      "type": "transcription",
      "status": "succeeded",
      "result": {"transcript_id": "0193b2f4-8d3a-7c21-9a55-3f0c6e1d2a10"},
      "client_ref": "upload-4821",
      "metadata": {"purpose": "weekly sync"},
      "warnings": [],
      "...": "every other field of the job"
    }
  }
}
```

- `id` equals `webhook-id`; `timestamp` and `created_at` are when the event happened (the job
  ended), in UTC.
- `data.job` is the job exactly as `GET /v1/jobs/{id}` renders it, at the moment the event was
  handed to the delivery queue (a second or two after the job ended): `status`, `error` of a
  failed job, `result.transcript_id` of a succeeded transcription (`result.output_file_ids` and
  `result.time_map` of a succeeded [conversion](conversions.md) or [edit](edits.md), with an
  edit's `result.source_deleted` and `result.deletion_receipt`, added in 0.2.0), your
  `client_ref` and `metadata`.
- A job deleted before its event was queued is sent as `{"id": ..., "status": ...}` only.
- A `ping` carries `"data": {"endpoint_id": "..."}`.
- No transcript text, no audio, no links. A leaked URL or a logged body reveals no speech.

## Verify the signature

Check the signature over the **raw** body bytes, before parsing them, then the timestamp:

1. Take the secret without its `whsec_` prefix and base64-decode it.
2. Compute `HMAC-SHA256(key, "{webhook-id}.{webhook-timestamp}.{raw body}")` and base64-encode it.
3. Accept when `v1,<that value>` equals one of the space-separated entries of
   `webhook-signature` (compare in constant time).
4. Refuse a `webhook-timestamp` more than 5 minutes from your clock.
5. Remember the `webhook-id` values you have handled for a few days and ignore repeats.

In Python, with the standard library only:

```python
import base64, hashlib, hmac, time


def verify(secret: str, body: bytes, headers: dict[str, str], tolerance: int = 300) -> None:
    msg_id = headers["webhook-id"]
    timestamp = int(headers["webhook-timestamp"])
    if abs(time.time() - timestamp) > tolerance:
        raise ValueError("timestamp outside the tolerance")
    key = base64.b64decode(secret.removeprefix("whsec_"))
    signed = f"{msg_id}.{timestamp}.".encode() + body
    expected = "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    if not any(hmac.compare_digest(expected, sig) for sig in headers["webhook-signature"].split(" ")):
        raise ValueError("no matching signature")
```

The Standard Webhooks libraries (`standardwebhooks` for Python, JavaScript, Go, Java, Ruby, PHP,
Rust and others) verify the same headers: `Webhook(secret).verify(raw_body, headers)`.

## Answer, retries and the delivery log

- **Success** is any `2xx` answer within 10 seconds (the deployment's `WEBHOOK_TIMEOUT_SECS`).
  Answer quickly and do the work afterwards.
- **Fairness:** at most 4 requests are in flight to one endpoint at a time (the deployment's
  `WEBHOOK_MAX_IN_FLIGHT_PER_ENDPOINT`); a slow receiver delays its own events, not others'.
- **Redirects are not followed**: a `3xx` is a failed attempt. Register the final URL.
- **Retries** after a failed attempt (any other status, a timeout, a refused connection, a TLS
  error): after 10 s, 1 min, 5 min, 30 min, 2 h, 6 h and 12 h, then the delivery is `failed`.
  That is 8 attempts over about 21 hours. A deployment may set another schedule.
- **At least once, not ordered.** A retry or a redelivery can arrive after a later event.
  Deduplicate by `webhook-id`; the payload carries the job's `status`, so an event that arrives
  late is harmless.
- **An endpoint that only fails for 3 days is turned off** (the deployment's
  `WEBHOOK_DISABLE_AFTER_DAYS`) (`enabled: false`,
  `disabled_reason: failing`). Its pending deliveries wait. Turn it on again with
  `PATCH {"enabled": true}`; they are then sent. Changing the `url` starts a clean record. New events are not queued for an endpoint while
  it is off.

Each delivery is one event for one endpoint:

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/webhook-deliveries?job_id=JOB_ID"
```

| Field | Meaning |
|---|---|
| `status` | `pending` (an attempt is due or running), `succeeded`, `failed` |
| `attempts` | Attempts so far |
| `next_attempt_at` | While pending: when the next attempt is due |
| `last_status_code` | The HTTP status of the last attempt, if it got one |
| `last_error` | Why the last attempt failed: `http_status`, `timeout`, `connection_failed`, `tls_failed`, `address_not_allowed`, `scheme_not_allowed`, `unresolvable`, `invalid_url`, `secret_unavailable` and `internal_error` (the deployment's fault: not counted against the endpoint) |
| `last_response` | The first 200 characters of the last answer's body |
| `event_id` | The `webhook-id` |
| `redelivery_of` | The delivery this one sends again |

Deliveries are kept 30 days by default.

## Redeliver

```sh
curl -s -X POST -H "Authorization: Bearer $SPEECH_KEY" \
  "$SPEECH_URL/v1/webhook-deliveries/DELIVERY_ID/redeliver"
```

Makes a new delivery of the same event (the same `webhook-id` and body, a fresh signature and
timestamp) to the same endpoint, with a fresh retry schedule, and answers `202` with it. Only a
delivery that has ended (`succeeded` or `failed`) can be redelivered (`409
webhook_delivery_pending` otherwise), and only to an enabled endpoint (`409
webhook_endpoint_disabled`). Your receiver will see the `webhook-id` again: if it deduplicates,
let a redelivery you asked for through.

## Rotate the secret

```sh
curl -s -X POST -H "Authorization: Bearer $SPEECH_KEY" \
  "$SPEECH_URL/v1/webhook-endpoints/ENDPOINT_ID/rotate-secret"
```

The answer carries the new secret, once. For the next 24 hours (`previous_secret_expires_at`)
every request carries two signatures, one per secret, so you can switch the receiver over
without missing an event. A second rotation within those 24 hours drops the oldest secret.

## What's next

- [Following a job](polling.md): status, history, cancel and retry.
- [Errors](errors.md): the error codes of these routes.
