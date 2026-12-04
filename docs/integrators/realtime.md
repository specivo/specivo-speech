# Realtime recognition

For short audio, such as a voice command or a dictated phrase, the realtime worker answers in
one synchronous call instead of a job. It is a separate process from the API, with one model
loaded and kept warm (`REALTIME_MODEL`, `gigaam-v4-ctc` by default, which recognises Russian),
so a short request never waits behind a long file.

It stores nothing: the body is read into memory with a size cap, decoded through ffmpeg pipes,
recognised and dropped. No audio and no text is written to disk, to the database or to the logs.

## Request

```sh
export REALTIME_URL=http://localhost:8038   # the realtime worker of the local stack
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -H "Content-Type: audio/wav" \
  --data-binary @phrase.wav \
  "$REALTIME_URL/api/v1/recognize?words=true"
```

- The key needs the `recognize` scope (or `admin`).
- The body is the audio itself, with an audio content type (`audio/wav`, `audio/mpeg`,
  `audio/ogg`, `audio/opus`, `audio/flac` and their common aliases), or `multipart/form-data`
  with the audio as the `file` part. Anything else answers `415 unsupported_media_type`.

| Query parameter | Values | Default |
|---|---|---|
| `model` | A model this worker pins | The first pinned model |
| `language` | A language the model covers | The model's language, when it has only one |
| `words` | `true` adds word times | `false` |
| `text` | `both`, `punctuated`, `raw` | `both` |

## Response

```json
{
  "request_id": "0193b2f5-77aa-7c10-9f2e-41d3b6a8c901",
  "model": "gigaam-v4-ctc",
  "language": "ru",
  "audio": {"duration_ms": 2140, "sample_rate": 16000, "channels": 1, "resampled": false},
  "no_speech": false,
  "text": "...",
  "text_raw": "...",
  "timings_ms": {"decode": 18, "wait": 0, "inference": 96, "total": 121},
  "words": [{"w": "...", "start_ms": 120, "end_ms": 480, "conf": null}]
}
```

Audio quieter than the silence threshold answers at once with `no_speech: true` and empty text.

## Limits and errors

| Limit | Setting | Default |
|---|---|---|
| Body size | `RECOGNIZE_MAX_BYTES` | 2 MB |
| Audio length | `RECOGNIZE_MAX_SECONDS` | 45 s |
| Answer within | `RECOGNIZE_DEADLINE_SECONDS`, `RECOGNIZE_LONG_DEADLINE_SECONDS` above one model window | 8 s, 20 s |
| Waiting requests | `RECOGNIZE_MAX_WAITING`, for at most `RECOGNIZE_WAIT_SECONDS` | 2, 2 s |

One recognition runs at a time per model. Errors have the body
`{"error": {"code", "message"}, "request_id"}`:

| Status | Code | Meaning |
|---|---|---|
| 400 | `bad_audio` | The body could not be decoded as audio |
| 401, 403 | `unauthorized`, `address_not_allowed`, `forbidden` | The key, its networks, or the `recognize` scope |
| 409 | `model_not_loaded` | A known model that this worker does not pin |
| 413 | `too_large` | Body or audio above the limits |
| 415 | `unsupported_media_type` | Not an audio content type or multipart |
| 422 | `invalid_params` | For example a language the model does not cover |
| 503 | `not_ready`, `busy` | The model is still loading, or the recogniser is busy: retry after `Retry-After` |
| 500 | `internal` | An unexpected error; the `X-Request-Id` finds it in the logs |
| 504 | `deadline_exceeded` | No result within the deadline |

`GET /api/v1/recognize/health` answers `{"status": "ok"}` once the model is warm (no key
needed), and `GET /api/v1/recognize/status` shows the pinned models and the waiting requests
(scope `recognize`).

The realtime routes are served by the realtime worker, not by the API, so they are not part of
`/v1` and its OpenAPI document.

## What's next

- [Using the API](index.md): batch transcription of longer files.
- [Deployment profiles](../operators/deployment-profiles.md): running the realtime worker.
