# Remote engines

Added in 0.4.0. A remote engine is a recogniser that runs at a vendor's speech API instead of
on this deployment's workers. It is off by default: with the defaults no audio ever leaves the
deployment, and turning it on takes a deliberate step at every level below.

## The four levels

Audio goes to a vendor only when every level allows that vendor. Each level can only narrow
what the level above allows.

| Level | Where | Default | What it does |
|---|---|---|---|
| Deployment | `REMOTE_ENGINES_ENABLED` (API and inference daemons) | `false` | The master switch. Off: no worker registers a remote model, and the API shows and plans none |
| Tenant | `specivo-speech remote tenant NAME --vendors ... [--regions ...]` | no vendor | The vendors (and, optionally, the vendor regions) the tenant allows |
| API key | `specivo-speech remote key PREFIX on`, or `keys create --allow-remote` | off | Whether requests made with this key may use a remote engine at all |
| Request | `processing` of `POST /v1/transcriptions` | `any` | `local` keeps this request on the deployment; `any` allows what the levels above allow |

A vendor also needs a credential: the tenant's own, else the deployment's.

The API checks the levels when a transcription is submitted: a remote model that any level
refuses is hidden from `GET /v1/capabilities` and `GET /v1/models` for that key, and the planner
never chooses it. A request that pins it gets `422 policy_forbids_remote` with
`error.details.level` (`deployment`, `tenant`, `region`, `key`, `request` or `credential`). The
key's permission is fixed in the job at submit. The inference worker checks the deployment
switch, the tenant's lists and the credential again right before it sends any audio. If one of
them no longer allows the vendor, the job fails with `policy_forbids_remote`, or with
`remote_unavailable` when the credential is missing or cannot be opened. Nothing is sent in
either case.

Remote models never detect the language: a request with `language: auto` uses a local
detector, and a pinned remote recogniser with `auto` needs a local detector too.

## Adding a remote model

No remote model is built in. Add one to the catalogue overlay (`MODELS_OVERLAY_DIR`, see
[Models](models.md)) on the API and on every inference daemon:

```yaml
models:
  - id: example-cloud-stt-1
    label: Example cloud speech-to-text
    kind: recognizer
    location: remote
    vendor: example-cloud          # the key the tenant lists and credentials use
    adapter: remote-audio-transcriptions
    languages: [en, th]
    tier: balanced
    capabilities:
      word_timings: none           # native: the vendor returns word times
      punctuation: true
      language_detection: false
      max_chunk_ms: 600000         # longest audio per call (default 10 minutes)
    licence:
      terms_url: https://example.com/terms
    options:
      vendor_model: example-model  # sent as `model`
      path: /audio/transcriptions  # appended to the credential's endpoint (default)
      price_per_minute: 0.006      # for the cost estimate when the vendor reports none
      currency: USD
      max_bytes: 26214400          # largest upload per call (default 25 MiB)
      regions: [eu-west, us-east]  # regions the vendor offers (shown to operators)
      retention_note: "Deletes audio after processing; see its terms."
```

A remote entry names a `vendor` (lower-case letters, digits and `-`, 1 to 40) and a `remote-...`
adapter, is a recogniser, and has no `devices`, `artifacts` or `gated`. The daemon logs and skips
an entry its adapter cannot run (for example one without `options.vendor_model`).

The generic adapter, `remote-audio-transcriptions`, speaks the common multipart shape of
speech-to-text APIs: `POST <endpoint><path>` with `Authorization: Bearer <secret>`, the fields
`file` (FLAC, 16 kHz mono), `model`, `response_format=verbose_json`, the chunk's `language`
when known, and `timestamp_granularities[]` when the entry has native word timings. It reads
`text`, `segments` (`start`, `end`, `text`), `words`, `language`, `duration` and, when the vendor
reports it, `usage.cost` with `usage.currency`.

## Credentials

```sh
# the deployment's credential (any tenant that allows the vendor uses it, unless it has its own)
printf '%s\n' "$VENDOR_KEY" | specivo-speech remote credentials add \
    --vendor example-cloud --endpoint https://api.example.com/v1 [--region eu-west] [--label LABEL]
# a tenant's own credential (it wins over the deployment's)
specivo-speech remote credentials add --vendor example-cloud --endpoint https://api.example.com/v1 \
    --tenant NAME --secret-env VENDOR_KEY
specivo-speech remote credentials list [--tenant NAME]
specivo-speech remote credentials remove --vendor example-cloud [--tenant NAME]
```

The secret is read from standard input (one line) or from the variable `--secret-env` names,
never from an argument. A tenant admin can also manage the tenant's own credentials with
`POST`, `GET` and `DELETE /v1/vendor-credentials` (scope `admin`). The secret is write-only: it is
sealed with `SPEECH_SECRET_KEY` (AES-256-GCM, bound to the credential's row) and is never
returned, logged, put in a job, an error or an audit row. Without `SPEECH_SECRET_KEY` the API
answers `503 remote_engines_unavailable` and the command refuses. Adding a credential for a
vendor that already has one replaces it.

The endpoint must be `https`, and every address its host resolves to must be public. This is
checked when the credential is stored and again before every call. A deployment credential
may also reach the networks of `REMOTE_ENGINES_ALLOW_CIDRS` (a self-hosted server on your own
network) and, with `REMOTE_ENGINES_ALLOW_HTTP_LOOPBACK`, plain `http` on loopback. A tenant's
credential never may. Cloud metadata addresses are always refused, as for webhooks
([Outbound requests](../security/egress.md)).

## Turning it on

1. Set `REMOTE_ENGINES_ENABLED=true` (and `SPEECH_SECRET_KEY`) on the API and the inference
   daemons, add the model to the overlay on both, and restart them. Each inference daemon then
   registers the remote model, and the inference daemons make outbound calls to the vendor.
2. Add a credential (`specivo-speech remote credentials add ...`).
3. Allow the vendor for the tenant: `specivo-speech remote tenant NAME --vendors example-cloud`
   (`--regions eu-west` to also require the credential's region; `--vendors none` and
   `--regions any` undo).
4. Allow the key: `specivo-speech remote key PREFIX on` (`off` to take it back).
5. `specivo-speech remote show NAME` shows the tenant's levels and the credentials it can use.

## What is sent, and what is recorded

Only the prepared recognition audio leaves, cut into chunks and encoded again as FLAC, with the
chunk's language when it is known. The original upload, its name and tags, the client's
reference and metadata, and every tenant, key, job or file id stay on the deployment.

- **Audit log:** before the first audio of a stage leaves, one `remote.dispatched` row: the job,
  the vendor, the endpoint's host, the region, the model, the credential's id and scope
  (`tenant` or `deployment`), the number of chunks and the milliseconds. Credential changes
  write `vendor_credential.created` and `vendor_credential.deleted`; `remote key` writes
  `key.remote_changed`; `remote tenant` writes `tenant.settings_changed` with `remote_vendors`
  and `remote_regions`.
- **Usage:** one record per call, kind `remote_call`, with `location: remote`, the vendor, the
  billed milliseconds, the bytes sent, the cost in millionths of the currency (the vendor's
  figure, else an estimate from `price_per_minute`, `cost_estimated`) and the vendor's request
  id. The job's own `transcription` record is written as before; `remote_call` records do not
  count again against the audio quotas.
- **The job:** `result.remote_usage` sums the calls per vendor and model (calls, audio, cost).
  `request.transcription.processing` shows the request's choice.
- **The transcript:** the recognition stage says `location: remote`, the `vendor` and the
  `region` (no device); every other stage says `location: local`.

## Failures

| Code | When |
|---|---|
| `policy_forbids_remote` | 422 at submit for a pinned remote model a level refuses; a job fails with it when a level refuses at dispatch |
| `remote_unavailable` | The job's worker runs no remote models, the credential is gone or does not open, or the endpoint's address is refused |
| `remote_refused` | The vendor answered 4xx (other than 408, 425, 429), an answer that is not a transcription, or one too large (`REMOTE_MAX_RESPONSE_BYTES`) |

A 408, 425, 429 or 5xx answer, a timeout or a broken connection is retried in place (with the
vendor's `Retry-After`), then by the job's own retries.

## Not yet

There is no fallback to a local model when a vendor fails, no circuit breaker, no daily quota
of remote audio, no remote engines on the realtime path and no remote language detection.
