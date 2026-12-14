# Fetch by URL

Added in 0.4.0. Instead of sending the bytes of a file, you can give the service a URL, and it
downloads the file itself. Use it when the recording already lies on a server of yours or in
object storage. It is off unless the operator turned it on, and it fetches only from addresses the
operator has listed ([the operator's side](../operators/fetch-by-url.md)).

## Create a file from a URL

Send JSON to `POST /v1/files` (scope `batch`), instead of `multipart/form-data`:

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: fetch-$(uuidgen)" \
  -d '{"url": "https://media.example.com/in/team-a/meeting-0412.m4a", "filename": "meeting.m4a"}' \
  "$SPEECH_URL/v1/files"
```

| Field | Meaning |
|---|---|
| `url` | Required. An `https` URL of at most 2048 characters that the deployment and your tenant allow |
| `filename` | A name to show. It is not used to fetch or to store the file |
| `client_ref`, `metadata` | Your own reference and JSON, returned unchanged |
| `ttl_seconds` | Delete the file this many seconds after the create (at least 60). The count starts with your request, not when the download ends |
| `notify_before_expiry` | `false` for no [`file.expiring` webhook](webhooks.md#retention-events) about this file |

The answer is `201` at once, before anything was downloaded. The file is `pending`, and its
`fetch` object shows the download (an excerpt):

```json
{
  "id": "0193b2f1-6c1e-7f3a-9d1b-2a4c8e5f7b90",
  "status": "pending",
  "fetch": {"status": "pending", "host": "media.example.com", "attempts": 0, "error": null}
}
```

Only the host is ever shown. The URL itself is stored encrypted until the fetch ends and is never
returned or logged, so a pre-signed URL with a token in its query is safe to send. Make such a URL
valid for long enough: an attempt may wait in a queue, and a retry comes up to 30 minutes after the
one before it.

## Wait until it is ready

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant H as Housekeeper
    participant S as Your server
    C->>A: POST /v1/files {url}
    A-->>C: 201, status pending
    H->>S: GET the URL
    S-->>H: 200 and the file
    loop until status is ready or failed
        C->>A: GET /v1/files/{id}
        A-->>C: status
    end
    C->>A: POST /v1/transcriptions {file_id}
```

Poll `GET /v1/files/{id}`; the end of a fetch sends no webhook.

| `status` of the file | `fetch.status` | Meaning |
|---|---|---|
| `pending` | `pending` | Waiting or downloading. After a failed attempt that is tried again, `fetch.error` shows that failure |
| `ready` | `succeeded` | The file is stored. Use it like an upload |
| `failed` | `failed` | The fetch failed for good; `fetch.error` says why |

A job on a file that is still `pending` is refused with `409 file_not_ready` and `Retry-After`; on a
failed one with `409 file_failed`. To try again after a failure, create a new file, with a new
`Idempotency-Key`. `fetch` is null for a file you uploaded and for outputs of jobs.

Deleting a pending file (`DELETE /v1/files/{id}`) also ends its fetch.

## What your server must answer

- **`200` with the file as the body.** No other status is accepted.
- **No compression.** The request says `Accept-Encoding: identity`; a body with another content
  encoding is refused.
- **At most 3 redirects.** Each target must be on the same allow-lists as the URL itself. A link
  that redirects to a download host works only when the operator listed that host too.
- **A complete body.** A connection that ends early is a failed attempt, and the next attempt starts
  from the beginning.
- **No login.** The request carries no cookies and no credentials, and a URL with a user name or
  password is refused. Use a pre-signed URL.

The URL must point at the media file. Web pages, playlists and links to video sites are not
understood: what the URL returns is stored as the file, and a job on it then fails with
`unsupported_input`.

## Errors

At the create:

| Answer | When |
|---|---|
| `422 url_not_allowed` | `details.reason`: `disabled` (the deployment does not fetch URLs), `invalid_url`, `scheme_not_allowed`, or `not_on_allow_list` (the URL is outside what the deployment or your tenant may fetch) |
| `422 invalid_params` | A field is missing, unknown or out of range |
| `413 too_large` with `details.quota: "storage_gb"` | Your tenant's storage is full already |
| `409 idempotency_key_reused` | The same `Idempotency-Key` with another URL or other fields |
| `503 url_fetch_unavailable` | The deployment has no secret key to protect the URL with. Tell the operator |

Later, in `fetch.error` (`code`, `message`, and `http_status` when your server answered with one):

| Code | Meaning | Tried again |
|---|---|---|
| `timeout`, `connection_failed`, `unresolvable` | The server was too slow, could not be reached, or its name did not resolve | Yes |
| `http_status` | A status other than `200` | `429` and `5xx` only |
| `internal_error` | A failure on the service's side | Yes |
| `bad_response` | An answer that cannot be used, such as a compressed body | No |
| `too_many_redirects`, `url_not_allowed`, `scheme_not_allowed`, `invalid_url` | A redirect went too far or to a place that is not allowed, or the URL is no longer on the lists | No |
| `address_not_allowed` | The host has an address the deployment does not fetch from | No |
| `tls_failed` | The certificate could not be verified | No |
| `too_large`, `quota_exceeded` | The file is larger than the deployment fetches, or does not fit in your tenant's storage | No |
| `expired`, `interrupted` | The fetch took longer than the deployment allows, or its last attempt was cut off by a restart | No |
| `secret_unavailable` | The stored URL could not be opened (the deployment's key changed) | No |
| `file_gone` | The file was deleted or expired first | No |

By default there are 3 attempts, the second after 1 minute and the third 5 minutes after that. New
codes may appear; treat an unknown one as a failure.

## What's next

- [Using the API](index.md): create a job on the file.
- [Retention](retention.md): how long the file is kept.
- [Errors](errors.md)
