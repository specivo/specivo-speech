# Realtime recognition

For short audio, such as a voice command or a dictated phrase, the realtime worker answers in
one synchronous call instead of a job. It is a separate process from the API, with its models
loaded and kept warm, so a short request never waits behind a long file.

It stores nothing: the body is read into memory with a size cap, decoded through ffmpeg pipes,
recognised and dropped. No audio and no text is written to disk, to the database or to the logs.
The database gets only a usage record of each answered call (see [Usage](#usage)).

*Added in 0.2.0:* the route is `POST /v1/recognize`, part of `/v1` and its OpenAPI document,
with the `/v1` key check and error body; a worker can pin several models. The 0.1.0 routes under
`/api/v1/recognize` still work and are deprecated (see [Deprecated routes](#deprecated-routes)).

## Request

```sh
export REALTIME_URL=http://localhost:8038   # the realtime worker of the local stack
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -H "Content-Type: audio/wav" \
  --data-binary @phrase.wav \
  "$REALTIME_URL/v1/recognize?language=th"
```

The realtime worker serves this route, not the API process. Behind one reverse proxy, route
`/v1/recognize` to the realtime worker and the rest of `/v1` to the API. The worker checks
a key's networks (`allowed_cidrs`, `local_only`) against the client address, so give it the
same `FORWARDED_ALLOW_IPS` as the API (the proxy's address) and have the proxy overwrite
`X-Forwarded-For`; otherwise every request seems to come from the proxy.

- The key needs the `recognize` scope (or `admin`). The checks run as on every `/v1` route: the
  key (401 `unauthorized`), its networks (403 `address_not_allowed`), its rate limits (403
  `forbidden`: this release refuses a key that carries them), the scope (403
  `insufficient_scope` with `details.required_scope`).
- The body is the audio itself, with an audio content type (`audio/wav`, `audio/mpeg`,
  `audio/ogg`, `audio/opus`, `audio/flac` and their common aliases), or `multipart/form-data`
  with the audio as the `file` part. Anything else answers `415 unsupported_media_type`.

| Query parameter | Values | Default |
|---|---|---|
| `model` | A model this worker pins | The pinned model that covers `language`, else the first pinned model |
| `language` | A language code (`th`, `en`, `pt-BR`), or `auto` | Detected by a model that detects the language; a model of one language uses that one. Send it when you know it: detection is an extra pass (about 200 ms with `whisper-base` on a CPU) |
| `words` | `true` adds word times | `false` |
| `text` | `both`, `punctuated`, `raw` | `both` |

Unknown query parameters are refused (`422 invalid_params`, listed in `error.fields`).

### Which model answers

A worker pins one or more models (`REALTIME_MODELS`; *added in 0.2.0*). For each request:

1. With `model`: that model. A model allowed on this path that this worker does not pin answers
   `409 model_not_loaded`, and `details.pinned` lists the pinned ones. An unknown model, or one
   not allowed on this path, answers `422 model_unavailable`.
2. Without `model`: the first pinned model that covers `language`; with `language=auto`, the
   first pinned model that detects the language; without a language, the first pinned model.
3. A language the chosen model does not cover (or no pinned model covers) answers
   `422 unsupported_language` with `details.supported`.

Models allowed on this path have the capability `recognize` in the catalogue: `gigaam-v4-ctc`
(Russian, word times, punctuated and plain text), `whisper-base` and `whisper-small`
(multilingual, language detection, punctuated text only, no word times).

## Response

```json
{
  "request_id": "0193b2f5-77aa-7c10-9f2e-41d3b6a8c901",
  "model": "whisper-small",
  "language": "th",
  "audio": {"duration_ms": 2140, "sample_rate": 16000, "channels": 1, "resampled": false},
  "no_speech": false,
  "text": "...",
  "text_raw": null,
  "words": null,
  "timings_ms": {"decode": 18, "wait": 0, "inference": 96, "total": 121}
}
```

- `language`: as requested, the model's only language, or the one it detected; `und` for silence
  sent to a model that detects the language without a `language`.
- `text_raw` is `null` with `text=punctuated`, and when the model has no plain form (Whisper).
- `words` is `null` without `words=true`, and when the model gives no word times (Whisper). With
  them each word is `{"w", "start_ms", "end_ms", "conf"}` (`conf` is `null` for now).

Audio quieter than the silence threshold answers at once with `no_speech: true` and empty text.

## Limits and errors

| Limit | Setting | Default |
|---|---|---|
| Body size | `RECOGNIZE_MAX_BYTES` | 2 MB |
| Audio length | `RECOGNIZE_MAX_SECONDS` | 45 s |
| Answer within | `RECOGNIZE_DEADLINE_SECONDS`, `RECOGNIZE_LONG_DEADLINE_SECONDS` above one model window | 8 s, 20 s |
| Waiting requests | `RECOGNIZE_MAX_WAITING`, for at most `RECOGNIZE_WAIT_SECONDS` | 2, 2 s |
| Body arrives within | The deadline above | 8 s |
| Bodies read at once | Fixed | 16; then `503 busy` |

One recognition runs at a time per pinned model; two pinned models recognise in parallel and
share the worker's CPUs, so size the worker for all of them (CPUs, and memory: the catalogue's
`memory_mb` of every pinned model together). The waiting room is shared by every tenant; there
is no per-tenant share in this release, so one busy client can fill it (`503 busy` for the
others).
Errors have the `/v1` body ([Errors](errors.md)):
`{"error": {"code", "message", "retryable", "details", "fields"}, "request_id"}`.

| Status | Code | Meaning |
|---|---|---|
| 400 | `bad_audio` | The body could not be decoded as audio |
| 401 | `unauthorized` | No key, or not a usable one |
| 408 | `request_timeout` | The body did not arrive within the deadline (retryable); the connection is closed |
| 403 | `address_not_allowed`, `forbidden`, `insufficient_scope` | The key's networks, its rate limits, or the `recognize` scope |
| 409 | `model_not_loaded` | A known model that this worker does not pin |
| 413 | `too_large` | Body or audio above the limits |
| 415 | `unsupported_media_type` | Not an audio content type or multipart |
| 422 | `invalid_params`, `unsupported_language`, `model_unavailable` | A bad parameter, a language no pinned model covers, an unknown model |
| 503 | `not_ready`, `busy` | The models are still loading, or the model is busy: retry after `Retry-After` |
| 500 | `internal_error` | An unexpected error; the `X-Request-Id` finds it in the logs |
| 504 | `deadline_exceeded` | No result within the deadline (retryable) |

## Health

| Path | Key | Answer |
|---|---|---|
| `GET /healthz` | None | `{"status": "ok"}`: the process answers |
| `GET /readyz` | None | `{"status": "ready"}` once every pinned model is loaded and warmed up and the database answers; before that `503 not_ready` with `Retry-After` |

*Added in 0.2.0.* Point load balancers and health checks at `/readyz`.

## Usage

*Added in 0.2.0.* Each answered call (status 200, silence included) writes one usage record for
the key's tenant: `kind` `recognize`, the key, the model, the audio length (`audio_ms`), the
model's compute time (`compute_ms`, 0 for silence) and the device. No text, no audio. The record
is written after the answer is sent, so it adds no latency.

A call answered `504 deadline_exceeded` writes one record too. The model was already running when
the deadline passed, and it keeps the model until it ends (only windows not yet started are
skipped), so the call used compute like an answered one. Its record is written when the
recognition really ends, with `compute_ms` the time it really ran (longer than the deadline), and
it looks like the record of an answered call. It is written also when that recognition ends in
an error, since the model ran. A worker stopped before then writes none.

Calls refused before the model write none: 401, 403, 408, 413, 415, 422, `400 bad_audio`, and
`503` (`busy`, `not_ready`).

## Deprecated routes

*Deprecated in 0.2.0.* The 0.1.0 routes still work, with their 0.1.0 answers, and are removed in
0.3.0. They send no `Sunset` header; this page and the upgrade notes are the announcement:

| 0.1.0 route | Use instead |
|---|---|
| `POST /api/v1/recognize` | `POST /v1/recognize` |
| `GET /api/v1/recognize/health` | `GET /readyz` |
| `GET /api/v1/recognize/status` (scope `recognize`) | No successor yet; operators read the worker's log. Since 0.2.0 only a key with the `operator` scope sees `waiting`, `idle_secs` and `load_error` (others get `0`, `0`, `null`): they are the worker's, shared by every tenant |

Their answers carry `Deprecation` (RFC 9745) and, where there is one, `Link: <successor>;
rel="successor-version"`. They keep the 0.1.0 body `{"error": {"code", "message"},
"request_id"}` and codes: `forbidden` (not `insufficient_scope`) for a missing scope, `internal`
(not `internal_error`), and `invalid_params` for a model or language the worker cannot serve
(not `model_unavailable` or `unsupported_language`). Unknown query parameters are ignored there,
as in 0.1.0. They write usage records like the new route. To move a client:

- change the path to `/v1/recognize`;
- switch on `insufficient_scope`, `internal_error`, `model_unavailable` and
  `unsupported_language` where it switched on the 0.1.0 codes;
- send only the documented query parameters;
- expect `words: null` when words were not asked for (0.1.0 left the field out), and
  `text_raw: null` from a model without a plain form.

## What's next

- [Using the API](index.md): batch transcription of longer files.
- [Deployment profiles](../operators/deployment-profiles.md): running the realtime worker.
