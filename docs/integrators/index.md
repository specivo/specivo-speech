# Using the API

Specivo Speech is an HTTP API. A client uploads media, creates a transcription job, follows the
job until it ends, and reads the transcript. Short audio can instead be recognised in one
synchronous call to the [realtime worker](realtime.md). Added in 0.2.0: a
[conversion job](conversions.md) turns a file into checked audio for playback, recognition or
the archive; an [edit job](edits.md) silences, beeps or cuts time ranges and proves the result;
[webhooks](webhooks.md) tell you when a job ends; and everything you store expires on a
[schedule](retention.md) you can shorten or delete early, with a receipt.

Added in 0.3.0: a deployment can limit request rates and set quotas per tenant, and tells you
your limits and usage ([Rate limits and quotas](limits.md)); a job can name the webhook endpoint
that receives its events, and webhooks also report retention ([Webhooks](webhooks.md)); an
edit's time map can be read back to the original upload over a chain of conversions and edits,
and redaction can name transcript segments ([Edits](edits.md)).

The examples use `curl`, with the API's base URL in `SPEECH_URL` and a key with the `batch`
scope in `SPEECH_KEY` (see [Authentication](authentication.md)):

```sh
export SPEECH_URL=http://localhost:8037
export SPEECH_KEY=ssk_...
```

On a computer that other people use too, keep the key out of curl's arguments
([Authentication](authentication.md)).

## 1. Check what the deployment can do

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/capabilities"
```

The answer lists the models the running workers can use, every language with the recognisers
and aligners that cover it, whether diarization is available, the upload limit, and (added in
0.3.0) which conversion presets the media workers can write (`conversion_presets`), since 0.4.0 also which
other formats (`conversion_formats`). A request
that this deployment cannot serve is refused when you submit it, so this call is optional, but
it lets you show users the right choices.

## 2. Upload the media

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -H "Idempotency-Key: upload-$(uuidgen)" \
  -F file=@meeting.m4a \
  "$SPEECH_URL/v1/files"
```

The answer is `201` with the file resource; keep its `id`. Any audio or video container that
ffmpeg reads with an audio stream works. The file is probed by a worker when a job first uses
it, not at upload. When the file already lies on a server, the deployment may download it for you:
send its URL instead of its bytes ([Fetch by URL](fetch-by-url.md), added in 0.4.0).

## 3. Create a transcription job

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: job-$(uuidgen)" \
  -d '{"file_id": "FILE_ID", "language": "en", "diarization": "preferred"}' \
  "$SPEECH_URL/v1/transcriptions"
```

The answer is `202` with the job (`status: queued`) and its `Location`, `/v1/jobs/{id}`. The
main options:

| Field | Values | Default |
|---|---|---|
| `language` | `auto` or a code such as `en`, `th` | The tenant's default language, else `auto` |
| `language_candidates` | Candidate languages detection may answer with (added in 0.2.0) | None |
| `code_switching` | `off`, `segments`: detect and route every chunk on its own (added in 0.2.0) | `off` |
| `tier` | `fast`, `balanced`, `accurate` | `balanced` |
| `models` | Pins per stage: `recognition`, `alignment`, `diarization` | None: the planner chooses |
| `word_timings` | `required`, `preferred`, `off` | `preferred` |
| `diarization` | `required`, `preferred`, `off` | `preferred` |
| `priority` | 0 to 9, up to the tenant's maximum (`422 priority_not_allowed` above it) | 5 |
| `retention` | `source`: `keep` or `delete_on_success`; `transcript_days`: how long the transcript is kept (added in 0.2.0, see [Retention](retention.md)) | `{"source": "keep"}`, the tenant's period |
| `webhook_endpoint_id` | The webhook endpoint that receives this job's events (added in 0.3.0, see [Webhooks](webhooks.md#which-endpoint-gets-an-event)) | The tenant's default, else every subscribed endpoint |
| `processing` | `any`: a remote engine may run the recognition when the deployment, your tenant and your key all allow its vendor; `local`: no audio leaves the deployment (added in 0.4.0) | `any` (local only unless remote engines are set up for you) |
| `client_ref`, `metadata` | Your own reference and JSON, returned unchanged | None |

Everything that cannot run on this deployment is refused here with `422` (for example
`unsupported_language`, `language_detection_unavailable`, `model_unavailable`), so a queued job never fails later for a reason
known now. A stage that is `preferred` is done when the worker pool that runs the job has a model for
it; on a deployment with several pools that depends on the pool the job is planned for (`plan.pool`,
added in 0.4.0), and the tier counts more than a preferred stage. Ask for `required` when you need
it. Unknown fields are refused too. Since 0.3.0 a submit can also be refused for the
tenant's limits: `429 queue_full`, `429 quota_exceeded` or `413 too_large` (see
[Rate limits and quotas](limits.md)).

**One call instead of two.** Send `multipart/form-data` to `POST /v1/transcriptions` with the
media as `file` and the options as a JSON part `options`:

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -F file=@meeting.m4a \
  -F 'options={"language": "en"};type=application/json' \
  "$SPEECH_URL/v1/transcriptions"
```

## 4. Follow the job

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/jobs/JOB_ID"
```

Poll until `status` is `succeeded`, `failed` or `cancelled`, or register a [webhook](webhooks.md) to be told. While it runs, `stage` and
`progress` say how far it got. See [Following a job](polling.md) for intervals, cancelling and
retrying.

## 5. Read the transcript

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/jobs/JOB_ID/transcript"
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/jobs/JOB_ID/transcript?format=vtt"
```

The JSON document is described in [Transcript format](transcript-format.md). `format=vtt`,
`srt` and `txt` give subtitles and plain text.

## Conventions of `/v1`

- **Keys and scopes** decide what you can do and whose data you see: [Authentication](authentication.md).
- **Creates are safe to retry** with an `Idempotency-Key`: [Idempotency](idempotency.md).
- **Every error** has the same body and a stable `code`: [Errors](errors.md).
- **Unknown fields and query parameters are refused** with `422 invalid_params`, so an option is
  never silently ignored. Responses, on the other hand, may gain fields: ignore those you do not
  know.
- **Lists** (`GET /v1/files`, `GET /v1/jobs`, `GET /v1/jobs/{id}/events`) take `limit` (default
  50, at most 200) and `cursor`, and answer `{"data": [...], "next_cursor": ...}`: files and
  jobs newest first, a job's events oldest first (`after_id` reads on from the last one). A page may hold fewer items than `limit`, even none, while `next_cursor` is set: stop only when
  it is null.
- **Request ids:** every answer carries `X-Request-Id`, yours when you send one (1 to 128 of
  `A-Z a-z 0-9 . _ : -`). It appears in error bodies as `request_id` and on the server's log lines
  of the request.
- **Tracing:** a W3C `traceparent` header (version `00`, non-zero ids) is accepted on every
  request. Since 0.3.0 the one sent with a request that creates a job (`POST /v1/transcriptions`,
  `/v1/conversions`, `/v1/edits`) is stored on the job, so a deployment that traces sees the
  workers' spans in your trace. An invalid value is ignored.
- **Rate limits:** a deployment may limit requests per key or tenant; limited answers carry the
  `RateLimit` and `RateLimit-Policy` headers: [Rate limits and quotas](limits.md).
- **Compatibility:** inside `/v1`, fields, endpoints and values are only added. Enumerations
  that grow (job types, error and warning codes, stage names, event kinds) list their current
  values as `x-known-values` in the OpenAPI document; treat an unknown value as unknown, not as
  an error.

The complete contract is the [API reference](../api-reference.md), generated from
`schemas/openapi-v1.json` in the repository. A running API serves the same document at
`/v1/openapi.json` (no key needed; `API_DOCS_ENABLED=false` turns it off).

## What's next

- [Authentication](authentication.md)
- [Following a job](polling.md)
- [Webhooks](webhooks.md): be told when a job ends
- [Rate limits and quotas](limits.md): limits, `429` answers, your usage (added in 0.3.0)
- [Fetch by URL](fetch-by-url.md): create a file from a URL (added in 0.4.0)
- [Conversions](conversions.md): playback copies, recognition audio, archive copies (added in 0.2.0)
- [Retention](retention.md): how long uploads, outputs and transcripts are kept; deleting early (added in 0.2.0)
- [Edits](edits.md): silence, beep or cut time ranges, verified; time maps; deleting the source
  with a receipt (added in 0.2.0)
- [Languages](languages.md): detection, candidate lists, recordings that switch language
- [Transcript format](transcript-format.md)
