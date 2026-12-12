# Authentication

Every `/v1` call except `/v1/openapi.json` needs an API key, sent as a
bearer token:

```http
Authorization: Bearer ssk_...
```

Keys are made by the operator with `specivo-speech keys create` (see
[Tenants and keys](../operators/tenants-and-keys.md)) and printed once. The service stores only
a hash, so a lost key cannot be shown again: ask for a new one and have the old one revoked.

The examples of this guide put the key in curl's arguments (`-H "Authorization: Bearer
$SPEECH_KEY"`). On a computer that other people use too, do not: every user can see the arguments
of a running command. Hand curl the header on its standard input instead:

```sh
printf 'Authorization: Bearer %s\n' "$SPEECH_KEY" | curl -s -H @- "$SPEECH_URL/v1/capabilities"
```

## A key is a tenant

A key belongs to one tenant, and it sees only that tenant's files, jobs and transcripts. There
is no header or parameter that selects a tenant. An id of another tenant's resource answers
`404 not_found`, exactly like an id that does not exist.

## Scopes

Ask the operator for the narrowest key that does the job:

| Scope | Lets the key | Operations |
|---|---|---|
| `read` | Read | `GET` of files, file content, jobs, job events, transcripts, capabilities, models |
| `batch` | Submit and manage work; implies `read` | `POST /v1/files`, `POST /v1/transcriptions`, cancel, retry, `DELETE` of files and jobs |
| `recognize` | Use the realtime worker | `POST /v1/recognize` |
| `webhooks` | Manage webhook endpoints and read their delivery log (added in 0.2.0) | `/v1/webhook-endpoints`, `/v1/webhook-deliveries` |
| `admin` | Everything of its own tenant | All of the above |
| `operator` | The deployment's status, across tenants | `GET /v1/admin/status` |

Each operation in the [API reference](../api-reference.md) names its scope.

## How a request is checked

The checks run in this order, before the service looks anything up:

| Check | Failure |
|---|---|
| The key exists, is not revoked or expired, and its tenant is active | `401 unauthorized` |
| The client address is allowed for the key (keys restricted to networks or to loopback) | `403 address_not_allowed` |
| The key carries no rate limits (not supported yet) | `403 forbidden` |
| The key has the operation's scope | `403 insufficient_scope` |

A `401` or a `403` is never retryable with the same key.

## Keeping keys safe

- Keys are for servers. The API has no CORS headers, so a browser on another origin cannot call
  it; do not put a key in a web page or a mobile app.
- Use one key per client system, so one can be revoked without touching the others, and give
  each an expiry when the operator supports your rotation.
- A job keeps running after the key that submitted it expires or is revoked, with one
  exception (added in 0.4.0): a transcription that runs on a
  [remote engine](index.md) needs its key still valid, with remote engines still allowed, when
  the audio is sent. Otherwise the job fails with `policy_forbids_remote` and nothing more is
  sent. Rotate keys so that their expiry does not fall while their remote jobs wait in the
  queue.
- Call the API over HTTPS. The operator puts TLS in front of the service.
- The key's prefix (`ssk_` and the next 8 characters) is what appears in the operator's key list
  and the server logs; the rest never does.

## What's next

- [Idempotency](idempotency.md): retrying creates safely.
- [Errors](errors.md): every error code.
