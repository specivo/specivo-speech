# Webhooks

Added in 0.2.0. Instead of polling a job until it ends, register an endpoint and the service
POSTs an event to it when the job succeeds, fails or is cancelled. Since 0.3.0 it also tells you
when retention is about to delete a file, and when a file or a job record was deleted, and since
0.4.0 when a transcript was. Each request is signed, so your receiver can check that it came from
this deployment and was not replayed.

Webhooks tell you **that** something happened; they carry no content. Fetch the transcript with
your own key, as after polling.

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
  "default": false,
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
endpoints by default (`409 webhook_endpoint_limit`). A deployment that has not set its secret key,
or has webhooks turned off, answers `503 webhooks_unavailable`.

`POST /v1/webhook-endpoints` takes no `Idempotency-Key`: the secret is shown once, so a replay
could not show it again. If a create times out, list the endpoints and delete the one you do not
use.

| Method and path | Purpose |
|---|---|
| `POST /v1/webhook-endpoints` | Register; `201` with the secret. `"default": true` makes it the tenant's [default endpoint](#which-endpoint-gets-an-event) (added in 0.3.0) |
| `GET /v1/webhook-endpoints` | Every endpoint of the tenant, newest first (`{"data": [...]}`) |
| `GET /v1/webhook-endpoints/{id}` | One endpoint (never its secret) |
| `PATCH /v1/webhook-endpoints/{id}` | Change `url` (checked again), `events`, `description` (`null` clears it), `enabled`, or `default` (`true` or `false`; `null` is refused with `422`; added in 0.3.0) |
| `DELETE /v1/webhook-endpoints/{id}` | Delete it with its delivery log; pending deliveries are not sent |
| `POST /v1/webhook-endpoints/{id}/rotate-secret` | A new secret, shown once; the old one keeps signing for 24 hours, unless the body is `{"revoke_previous": true}` (added in 0.3.0) |
| `POST /v1/webhook-endpoints/{id}/revoke-previous-secret` | Added in 0.3.0. The replaced secret stops signing now; `200` with the endpoint |
| `POST /v1/webhook-endpoints/{id}/test` | Queue a `ping` event; `202` with its delivery. [Limited](#limits-on-test-and-redeliver) per tenant |
| `GET /v1/webhook-deliveries` | The delivery log, newest first; filters `job_id`, `file_id` (added in 0.3.0), `transcript_id` (added in 0.4.0), `endpoint_id`, `status`. More than one of the first three answers `400 bad_request` |
| `GET /v1/webhook-deliveries/{id}` | One delivery |
| `POST /v1/webhook-deliveries/{id}/redeliver` | Send a finished delivery again; `202` with the new delivery. [Limited](#limits-on-test-and-redeliver) per tenant |

An id of another tenant answers `404`, the same as an unknown one.

## Events

| Event | When |
|---|---|
| `job.succeeded` | The job reached `succeeded` (possibly with `warnings`) |
| `job.failed` | The job reached `failed` after its last attempt |
| `job.cancelled` | The job was cancelled (on request, or when a running job stopped at a safe point) |
| `job.deleted` | Added in 0.3.0. A job record was deleted, by `DELETE /v1/jobs/{id}` or by retention |
| `file.expiring` | Added in 0.3.0. Retention will delete a file soon (24 hours before, by default) |
| `file.deleted` | Added in 0.3.0. A file's content was deleted |
| `transcript.deleted` | Added in 0.4.0. A transcript's content was deleted |
| `ping` | `POST /v1/webhook-endpoints/{id}/test`; sent whatever the endpoint's `events` |

An endpoint receives the events listed in its `events` that happen after it was registered
(never older ones), while it is enabled. There is no "all events": a type you did not list, a new
one too, is not sent. More event types will be added inside `/v1`; a receiver should answer `2xx` to a type it does not know and ignore it.

## Which endpoint gets an event

Added in 0.3.0. With one endpoint nothing changes. A tenant with several can send each job's
events to one endpoint, and choose a default.

- **A job that names an endpoint.** `POST /v1/transcriptions` (JSON and multipart),
  `POST /v1/conversions` and `POST /v1/edits` take an optional `webhook_endpoint_id`. The job
  shows it in `webhook_endpoint_id` (`null` when it named none). Its events go to that endpoint
  alone, if it is enabled and subscribes to the event's type; otherwise nothing is sent. That
  holds for events written after the job was deleted too, and when the endpoint is deleted later,
  the job's events go nowhere.
- **Otherwise, the default endpoint**, when the tenant has one that subscribes to the type, takes
  the event alone. While the default is disabled, nothing is sent.
- **Otherwise**, the event goes to every enabled endpoint that subscribes to its type, as in
  0.2.0.

A tenant has at most one default: making an endpoint the default makes the previous one an
ordinary endpoint. Existing endpoints are not the default, so routing stays "every subscribed
endpoint" until you set one.

The id must be one of the tenant's own endpoints (a disabled one may be named); another answers
`422 invalid_params` on `webhook_endpoint_id`. It is checked before the tenant's quotas, and in a
multipart transcription before the upload is stored.

Naming an endpoint needs only the job's own scope, not `webhooks`: a key that may submit jobs can
send their events to any endpoint of its own tenant whose id it knows, and to no other. It cannot
list, read or change endpoints, and another tenant's id is refused like an unknown one.

`file.deleted` caused by a job (its source retention, an edit's `delete_source`, or
`DELETE /v1/jobs/{id}` of its outputs) follows that job's routing, and `transcript.deleted` always
follows the routing of the transcript's job. Other file events have no job and follow the default,
then every subscribed endpoint.

```mermaid
flowchart TD
    E[Event] --> N{Job names an endpoint?}
    N -- yes --> J{Enabled and subscribed?}
    J -- yes --> S1[Send to it alone]
    J -- no --> X[Send nothing]
    N -- no --> D{Default endpoint subscribes to the type?}
    D -- yes --> DE{Default enabled?}
    DE -- yes --> S2[Send to the default alone]
    DE -- no --> X
    D -- no --> A[Send to every enabled endpoint subscribed to the type]
```

## Retention events

Added in 0.3.0. These events carry ids, times, a cause and a receipt id, never a file name,
`client_ref`, metadata or content. Times are UTC with milliseconds and `Z`.

| Event | `data` |
|---|---|
| `job.deleted` | `{"job": {"id", "cause", "deleted_at", "receipt_id"}}`. `cause` is `api` (`DELETE /v1/jobs/{id}`) or `expiry` |
| `file.deleted` | `{"file": {"id", "cause", "deleted_at", "receipt_id"}}`. `cause` is the [deletion receipt's](retention.md#receipts): `api`, `delete_source`, `retention` (a job's source retention), `job_delete` or `expiry` |
| `transcript.deleted` | Added in 0.4.0. `{"transcript": {"id", "cause", "deleted_at", "receipt_id", "job_id"}}`. `cause` is `api` (`DELETE /v1/transcripts/{id}`), `job_delete` (`DELETE /v1/jobs/{id}` of its job), `delete_source` (an edit with `delete_source` that re-timed it) or `expiry` |
| `file.expiring` | `{"file": {"id", "expires_at"}}` |

```json
{
  "type": "file.deleted",
  "id": "0193b310-4c5d-7e6f-8a9b-0c1d2e3f4a5b",
  "timestamp": "2026-12-06T09:20:12.031Z",
  "created_at": "2026-12-06T09:20:12.031Z",
  "data": {
    "file": {
      "id": "0193b2ef-77a1-7b2c-9d3e-4f5a6b7c8d9e",
      "cause": "retention",
      "deleted_at": "2026-12-06T09:20:12.031Z",
      "receipt_id": "0193b310-4c5d-7e6f-8a9b-0c1d2e3f4a60"
    }
  }
}
```

- `file.expiring` is sent once per expiry time, by default 24 hours before the file's
  `expires_at` (the deployment's `WEBHOOK_FILE_EXPIRING_HOURS`), to tenants with an enabled
  endpoint that subscribes to it. Subscribing is the opt-in. A file with no expiry is never
  announced. When a file's expiry moves later (it was used again), a new notice comes for the new
  time, so a notice can come for a file that retention then keeps longer.
- A file can go without the notice (added in 0.4.0): send `notify_before_expiry` `false` with
  `POST /v1/files`, as a form field of an upload or in the JSON of a fetch by URL. The file shows it,
  and its other events are sent as usual. Files that jobs make, and the upload inside a multipart
  `POST /v1/transcriptions`, always have the notice.
- A job whose source retention deletes its input (`retention.source: delete_on_success`) sends
  `file.deleted` with cause `retention` after its `job.succeeded`.
- `DELETE /v1/jobs/{id}` sends what went with the job first: `file.deleted` for each output file
  or `transcript.deleted` for the transcript (cause `job_delete`), then `job.deleted`. A transcript
  is announced once: one deleted earlier is not announced again with its job. Deleting a file
  leaves the transcripts made from it, so it sends no `transcript.deleted`. An edit with
  `delete_source` and `retime_transcript_id` deletes that transcript and sends one.
- The internal recognition copy of an upload is never announced, and a tenant purge sends no
  event.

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
      "result": {
        "transcript_id": "0193b2f4-8d3a-7c21-9a55-3f0c6e1d2a10",
        "transcript_expires_at": "2027-01-04T09:20:11.390Z"
      },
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
  failed job, `result.transcript_id` of a succeeded transcription and, added in 0.3.0,
  `result.transcript_expires_at` (when retention deletes the transcript; `null` when it is kept
  until deleted), `result.output_file_ids` and `result.time_map` of a succeeded
  [conversion](conversions.md) or [edit](edits.md) (with an edit's `result.source_deleted` and
  `result.deletion_receipt`, added in 0.2.0, and `result.retimed_transcript_id`, added in 0.4.0), the job's `webhook_endpoint_id` (added in 0.3.0),
  your `client_ref` and `metadata`.
- After a [suspension](#answer-retries-and-the-delivery-log) the event is handed over when the
  tenant is active again, so the job is shown as it is then, not as it was when it ended: its
  `result.transcript_id` can name a transcript that is gone meanwhile (`410`), and
  `result.transcript_expires_at` is then `null` as well.
- A job deleted before its event was queued is sent as `{"id": ..., "status": ...}` only.
- A `ping` carries `"data": {"endpoint_id": "..."}`.
- The [retention events](#retention-events) carry the `data` shown there.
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
- **While your tenant is suspended** nothing is sent. Pending deliveries and new events wait,
  no attempt is counted, and the time does not count towards turning an endpoint off. Once the
  tenant is active again they are sent, however long they waited (an attempt already under way at
  the suspension is finished).
- **Redirects are not followed**: a `3xx` is a failed attempt. Register the final URL.
- **Retries** after a failed attempt (any other status, a timeout, a refused connection, a TLS
  error): after 10 s, 1 min, 5 min, 30 min, 2 h, 6 h and 12 h, then the delivery is `failed`.
  That is 8 attempts over about 21 hours. A deployment may set another schedule. An attempt that
  the service itself cut off counts too, though not against your endpoint; the next one follows
  within a minute, or the delivery is `failed` (`internal_error`) when it was the last.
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
| `attempts` | Attempts started so far, a running one included |
| `next_attempt_at` | While pending: when the next attempt is due |
| `last_status_code` | The HTTP status of the last attempt, if it got one |
| `last_error` | Why the last attempt failed: `http_status`, `timeout`, `connection_failed`, `tls_failed`, `address_not_allowed`, `scheme_not_allowed`, `unresolvable`, `invalid_url`, `secret_unavailable` and `internal_error` (the deployment's fault: not counted against the endpoint) |
| `last_response` | The first 200 characters of the last answer's body |
| `event_id` | The `webhook-id` |
| `event_type` | The event's type |
| `job_id` | The job of a `job.*` event; `null` for other events (since 0.3.0) |
| `file_id` | Added in 0.3.0. The file of a `file.*` event; `null` for other events |
| `transcript_id` | Added in 0.4.0. The transcript of a `transcript.*` event; `null` for other events |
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

## Limits on test and redeliver

Added in 0.3.0. `test` and `redeliver` make the deployment call your receiver at once, so they
share one bucket per tenant: 10 calls per minute by default (the deployment's
`WEBHOOK_SENDS_PER_MINUTE`, counted over all its API processes; `0` turns it off). Beyond it the
answer is `429 rate_limited` with `Retry-After`. The bucket shows as `webhook_sends` in the `RateLimit` and
`RateLimit-Policy` headers ([Rate limits and quotas](limits.md#the-ratelimit-headers)), next to
the key's and the tenant's own limits, which apply as well. Only a call that queues a
delivery counts: one refused with `404` or `409` leaves the bucket as it was.

## Rotate the secret

```sh
curl -s -X POST -H "Authorization: Bearer $SPEECH_KEY" \
  "$SPEECH_URL/v1/webhook-endpoints/ENDPOINT_ID/rotate-secret"
```

The answer carries the new secret, once. For the next 24 hours (`previous_secret_expires_at`)
every request carries two signatures, one per secret, so you can switch the receiver over
without missing an event. A second rotation within those 24 hours drops the oldest secret.

When the old secret leaked, end the overlap (added in 0.3.0):

- rotate with the body `{"revoke_previous": true}`: the old secret, and any earlier one, stops
  signing from the next attempt;
- or, after a normal rotation, `POST /v1/webhook-endpoints/{id}/revoke-previous-secret`: the
  same, without a new secret. It answers `200` with the endpoint (never a secret);
  `previous_secret_expires_at` becomes `null`. Without a previous secret it changes nothing and
  still answers `200`.

An attempt already in flight (at most the deployment's `WEBHOOK_TIMEOUT_SECS`, 10 seconds by
default) may still carry the old signature. The rotate body is optional; an empty body behaves
as before, an unknown field answers `422 invalid_params` (field code `unknown_field`), and a body that is not JSON answers
`400 bad_request`.

## What's next

- [Following a job](polling.md): status, history, cancel and retry.
- [Errors](errors.md): the error codes of these routes.
