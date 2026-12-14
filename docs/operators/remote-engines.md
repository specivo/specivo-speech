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
| Tenant | `specivo-speech remote tenant NAME --vendors ... [--regions ...] [--own-credentials on]` | no vendor, own credentials off | The vendors (and, optionally, the regions) the tenant allows, and whether it may use vendor credentials of its own |
| API key | `specivo-speech remote key PREFIX on`, or `keys create --allow-remote` | off | Whether requests made with this key may use a remote engine at all |
| Request | `processing` of `POST /v1/transcriptions` | `any` | `local` keeps this request on the deployment; `any` allows what the levels above allow |

A vendor also needs a usable credential: the tenant's own (only with `--own-credentials on`),
else the deployment's.

**Where audio goes is yours to decide.** The catalogue entry of a remote model lists the
vendor's endpoints and the region of each (`options.endpoints`, below). A tenant's own
credential supplies only its secret: its endpoint must be one you list, and the region its
`--regions` are checked against is the listed endpoint's, never one the tenant declares. Your
deployment credential may use any endpoint the egress rules allow; when you do not list it, the
region is the one you give with `--region`.

The API checks the levels when a transcription is submitted: a remote model that any level
refuses is hidden from `GET /v1/capabilities` and `GET /v1/models` for that key, and the planner
never chooses it. A request that pins it gets `422 policy_forbids_remote` with
`error.details.level` (`deployment`, `request`, `key`, `tenant`, `credential` or `region`, in
the order they are checked). The key's permission is fixed in the job at submit, and so is the
credential of each vendor its plan uses: whose it is (the tenant's or the deployment's) and its
endpoint ([below](#which-credential-a-job-uses)).

The inference worker checks again when the job first uses the remote model (a job whose chunks
never reach it is not affected), before every stage run sends (every retry included), and every
8 chunks or 60 seconds of a long run: the deployment switch, the tenant's lists, the key (not
revoked or expired, `remote_allowed` still on, besides the permission fixed at submit), the
credential (the one fixed at submit; once the job has opened it, the same one still in force) and
its region, in the API's order. A change stops the job with `policy_forbids_remote` before the
next chunk leaves; a fixed credential that is gone when the job first needs it, or one that
cannot be opened, fails it with `remote_unavailable`.

This applies to the job's key and tenant too. A key that expires or is revoked (or loses
`remote_allowed`) while its job waits in the queue or runs, and a tenant suspended meanwhile,
fail the job's remote stage with `policy_forbids_remote` (level `key` or `tenant`), and no
more audio is sent. A local job is not affected. Give keys that submit remote work an expiry
with room for the queue, or rotate them before it.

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
      endpoints:                   # where tenants' own credentials may send, and the region
        - {url: "https://eu.api.example.com/v1", region: eu-west}
        - {url: "https://us.api.example.com/v1", region: us-east}
      path: /audio/transcriptions  # appended to the credential's endpoint (default)
      price_per_minute: 0.006      # for the cost estimate when the vendor reports none
      currency: USD
      max_bytes: 26214400          # largest upload per call (default 25 MiB; chunks are cut to fit)
      retention_note: "Deletes audio after processing; see its terms."
```

A remote entry names a `vendor` (lower-case letters, digits and `-`, 1 to 40) and a `remote-...`
adapter, is a recogniser, and has no `devices`, `artifacts` or `gated`; its `options.endpoints`,
when given, is a list of `{url, region}` (an `http(s)` base URL without query; a region of
lower-case letters, digits and `-`). The daemon logs and skips an entry its adapter cannot run
(for example one without `options.vendor_model`). Endpoints are compared with the scheme and
host in lower case and without a trailing `/`.

The generic adapter, `remote-audio-transcriptions`, speaks the common multipart shape of
speech-to-text APIs: `POST <endpoint><path>` with `Authorization: Bearer <secret>`, the fields
`file` (FLAC, 16 kHz mono), `model`, `response_format=verbose_json`, the chunk's `language`
when known, and `timestamp_granularities[]` when the entry has native word timings. It reads
`text`, `segments` (`start`, `end`, `text`), `words`, `language`, `duration` and, when the vendor
reports it, `usage.cost` with `usage.currency`. Answers with `NaN` or `Infinity`, numbers out
of range or nesting too deep are refused (`remote_refused`); a billed `duration` counts at most
1.1 times the chunk, and a vendor cost above 100 currency units per minute is ignored (the
estimate applies).

## Credentials

```sh
# the deployment's credential (any tenant that allows the vendor uses it, unless it has its own)
printf '%s\n' "$VENDOR_KEY" | specivo-speech remote credentials add \
    --vendor example-cloud --endpoint https://eu.api.example.com/v1 [--region eu-west] [--label LABEL]
# a tenant's own credential (used only with `remote tenant NAME --own-credentials on`; it then
# wins over the deployment's): a listed endpoint (default the first), no region of its own
specivo-speech remote credentials add --vendor example-cloud --tenant NAME \
    [--endpoint https://us.api.example.com/v1] --secret-env VENDOR_KEY
specivo-speech remote credentials list [--tenant NAME]
specivo-speech remote credentials remove --vendor example-cloud [--tenant NAME]
```

The secret is read from standard input (one line) or from the variable `--secret-env` names,
never from an argument. A tenant admin can also manage the tenant's own credentials with
`POST`, `GET` and `DELETE /v1/vendor-credentials` (scope `admin`), only when the tenant has
`--own-credentials on` and the admin's key itself has `remote_allowed` (else
`403 policy_forbids_remote`, `details.level` `tenant` or `key`); the endpoint is one you list
(`422` otherwise) and the answer shows its region. The secret is write-only: it is sealed with
a key derived from `SPEECH_SECRET_KEY` for vendor credentials alone (AES-256-GCM, bound to the
owner, the vendor and the endpoint, so a secret copied to another row, vendor or endpoint does
not open) and is never returned, logged, put in a job, an error or an audit row. The API's
database role cannot even read the sealed column; only the inference worker's can. Without
`SPEECH_SECRET_KEY` the API answers `503 remote_engines_unavailable` and the command refuses.
Adding a credential for a vendor that already has one replaces it in one statement (two at once
never fail); the replacement has a new id, so a running job that used the old one stops at its
next check.

### Which credential a job uses

The submit decides it: the tenant's own when it has one and may use it, else the deployment's.
The job never moves to the other one, nor to another endpoint, since that would be another
account, another bill or another place for the audio. What happens to the jobs still waiting
when credentials change:

| Change | Jobs waiting |
|---|---|
| Replaced, same endpoint (a rotated key) | Use the new one |
| Replaced, another endpoint | Fail with `remote_unavailable` |
| Removed, or own credentials switched off for the tenant (jobs that use its own) | Fail with `remote_unavailable` |
| The tenant adds its own | Jobs submitted before it keep the deployment's |

A retry of a failed job keeps the job's credential. To use another one, submit the file again.

The endpoint must be `https`, and every address its host resolves to must be public. This is
checked when the credential is stored and again before every call. A deployment credential
may also reach the networks of `REMOTE_ENGINES_ALLOW_CIDRS` (a self-hosted server on your own
network) and, with `REMOTE_ENGINES_ALLOW_HTTP_LOOPBACK`, plain `http` on loopback. A tenant's
credential never may. Cloud metadata addresses are always refused, as for webhooks
([Outbound requests](../security/egress.md)).

## Turning it on

1. Give the inference daemons a way out to the vendors, and only that: in the compose
   examples the daemon sits on internal networks only. `deploy/cpu-server/compose.remote-engines.yml`
   is an optional overlay that adds one network with a way out on a bridge named
   `speech-remote0` (`docker compose -f compose.yml -f compose.remote-engines.yml up -d`);
   allow only TCP 443 to your vendors' addresses from it in the host's firewall (the overlay's
   comments show `DOCKER-USER` rules). Elsewhere, do the same in your firewall for the
   inference daemons only.
2. Set `REMOTE_ENGINES_ENABLED=true` on the API and the inference daemons, and
   `SPEECH_SECRET_KEY` (with `SPEECH_PREVIOUS_SECRET_KEYS` during a rotation) on both (the
   overlay does it for the daemon); add the model to the catalogue overlay on both, and
   restart them. Each inference daemon then registers the remote model.
3. Add a credential (`specivo-speech remote credentials add ...`).
4. Allow the vendor for the tenant: `specivo-speech remote tenant NAME --vendors example-cloud`
   (`--regions eu-west` to also require the endpoint's region, `--own-credentials on` to let
   the tenant bring its own key; `--vendors none`, `--regions any` and `--own-credentials off`
   undo).
5. Allow the key: `specivo-speech remote key PREFIX on` (`off` to take it back; a running job
   notices at its next check).
6. `specivo-speech remote show NAME` shows the tenant's levels and the credentials it can use.

## What is sent, and what is recorded

Only the prepared recognition audio leaves, cut into chunks and encoded again as FLAC, with the
chunk's language when it is known. The original upload, its name and tags, the client's
reference and metadata, and every tenant, key, job or file id stay on the deployment.

- **Audit log:** before the first audio of each stage run leaves (each retry too), one
  `remote.dispatched` row: the job and its file, the vendor, the endpoint's host, the region,
  the model, the credential's id and scope (`tenant` or `deployment`), the number of chunks and
  the milliseconds. Credential changes write `vendor_credential.created` and
  `vendor_credential.deleted`; `remote key` writes `key.remote_changed`; `remote tenant` writes
  `tenant.settings_changed` with `remote_vendors`, `remote_regions` and
  `remote_own_credentials`.
- **Usage:** one record per call that sent audio, kind `remote_call`, with `location: remote`,
  the vendor, the billed milliseconds, the bytes sent, the cost in millionths of the currency
  (the vendor's figure, else an estimate from `price_per_minute`, `cost_estimated`) and the
  vendor's request id. A call that failed after its audio went out (a timeout or reset after
  the upload, an error answer, an answer that could not be read or was too large) is recorded
  too, with `call_failed`, the audio sent and no cost: the vendor may bill it. A call that
  never connected is not recorded. The job's own `transcription` record is written as before;
  `remote_call` records do not count again against the audio quotas, and `GET /v1/usage` leaves
  their audio out of `audio_ms` unless it is grouped by `kind` (where `remote_call` is its own
  row). `GET /v1/usage` does not sum costs yet.
- **The job:** `result.remote_usage` sums the calls per vendor and model over every attempt of
  the job (calls, failed calls, audio, cost of the calls that succeeded).
  `request.transcription.processing` shows the request's choice.
- **The transcript:** the recognition stage says `location: remote`, the `vendor` and the
  `region` (no device); every other stage says `location: local`.

## Failures

| Code | When |
|---|---|
| `policy_forbids_remote` | 422 at submit for a pinned remote model a level refuses (403 on `POST /v1/vendor-credentials`); a job fails with it when a level refuses at a check while it runs, or when the credential it had opened was removed or replaced |
| `remote_unavailable` | The job's worker runs no remote models, the credential fixed at submit is gone or now has another endpoint, it does not open (no or another `SPEECH_SECRET_KEY`), or the endpoint's address is refused |
| `remote_refused` | The vendor answered 4xx (other than 408, 425, 429), an answer that is not a transcription, or one too large (`REMOTE_MAX_RESPONSE_BYTES`) |

A 408, 425, 429 or 5xx answer, a timeout or a broken connection is retried in place (with the
vendor's `Retry-After`), then by the job's own retries.

## Not yet

There is no fallback to a local model when a vendor fails, no circuit breaker, no daily quota
of remote audio, no remote engines on the realtime path and no remote language detection. A job's own
retry runs an unfinished recognition stage again from its first chunk (the stage's retry in
place resends only the chunks still missing; a finished stage is restored from its checkpoint).
