# Specivo Speech

Specivo Speech is a self-hosted speech-to-text HTTP service: batch transcription of audio and
video files, and realtime recognition of short phrases, on a CPU or a GPU, with the models
running on your own hardware. No audio leaves your deployment unless you turn on a remote engine
yourself.

- **Batch transcription.** Upload a file, create a job, follow it, read the transcript as JSON
  with word times and speakers, or as WebVTT, SubRip or plain text.
- **Upload or fetch.** Send the file, or give a URL from a list the operator allows.
- **Languages detected and routed.** A file in an unknown language, or one that switches
  language, is identified and each language goes to its own recogniser and aligner.
- **Realtime recognition** of short audio in one synchronous call (`POST /v1/recognize`), with
  several models kept warm.
- **Conversions and edits.** Verified copies for playback, recognition or the archive; edits
  that silence, beep or cut time ranges, check the result and return a time map.
- **Webhooks** when a job ends, signed (Standard Webhooks), retried and sent only to public
  addresses unless the operator allows a network.
- **Retention by default.** Uploads, outputs, transcripts and job records expire; every
  deletion leaves a receipt, and a tenant can be purged with everything it stored.
- **Models you choose.** A catalogue of pinned models (Whisper, GigaAM, wav2vec2 aligners for
  41 languages, pyannote diarization), installed and verified by one command, routed per
  language and quality tier, and kept loaded within a memory budget.
- **Tenants and scoped keys**, so one deployment can serve several systems that never see each
  other's data, with quotas, rate limits and fair turns so that none of them crowds out the
  others.
- **Observable:** Prometheus metrics and probes for every process, JSON logs, optional
  OpenTelemetry traces, and an audit log of operator and security actions. None of them carry
  speech or transcript text.
- **Built to run unattended:** jobs survive restarts and deploys, a hostile media file is
  contained in a sandbox, each process connects to the database with only the rights it needs,
  and every release is gated by a vulnerability scan and ships signed SBOMs.

The service is an API with no web interface. Its readers are developers: the docs explain how
it works inside as much as how to call it.

## Where to start

| You want to | Read |
|---|---|
| Try it on your machine | [Getting started](getting-started.md) |
| Call it from your application | [Using the API](integrators/index.md), then the [API reference](api-reference.md) |
| Run it for others | [Installation](operators/installation.md), [Deployment profiles](operators/deployment-profiles.md) and the [Production checklist](operators/production.md) |
| Upgrade a deployment | [Upgrading](upgrading.md) |
| Understand how it works | [Architecture overview](architecture/index.md) |
| Assess it | [Security model](security/index.md) |

## Status

0.4.0 is the current release. Since 0.1.0, the first release, the `/v1` API and the transcript format only grow:
fields, endpoints and values are added, never removed or renamed, and the database schema
changes only through new migrations ([Upgrading](upgrading.md)). Deployment, configuration and
the compose examples may still change between releases. No container images are published: you
build them from a release tag.

Specivo Speech is licensed under the Apache License 2.0. Model weights are not part of the
project; each model has its own licence, listed in
[`MODELS.md`](https://github.com/specivo/specivo-speech/blob/main/MODELS.md). The licences of
the bundled third-party software are in
[`NOTICE`](https://github.com/specivo/specivo-speech/blob/main/NOTICE) and
[`THIRD-PARTY-NOTICES.md`](https://github.com/specivo/specivo-speech/blob/main/THIRD-PARTY-NOTICES.md)
([Licences](development/licences.md)).

Contributions are welcome under the terms of
[`CONTRIBUTING.md`](https://github.com/specivo/specivo-speech/blob/main/CONTRIBUTING.md): every
commit carries a `Signed-off-by` line (DCO). Report a vulnerability privately as
[`SECURITY.md`](https://github.com/specivo/specivo-speech/blob/main/SECURITY.md) describes. The
project follows a
[code of conduct](https://github.com/specivo/specivo-speech/blob/main/CODE_OF_CONDUCT.md).

## New in 0.4.0

- **Fetch by URL:** create a file from a URL instead of an upload, from places the operator lists for
  the deployment and for each tenant ([Fetch by URL](integrators/fetch-by-url.md)).
- **Remote engines:** optional recognition at a vendor's speech API, off by default and allowed
  separately for the deployment, the tenant, the key and the request
  ([Remote engines](operators/remote-engines.md)).
- **The local profile:** `specivo-speech local` runs the whole service in one process on SQLite, for
  one person on one computer ([The local profile](operators/local-profile.md)).
- **Your own database:** any PostgreSQL 19 server or the bundled one, directly or behind PgBouncer,
  with TLS checks ([The database](operators/database.md)).
- **Inference pools:** a GPU machine and a CPU server can each have a pool, and every transcription is
  planned for the one that fits it best
  ([A pool of its own](operators/gpu-machine.md#a-pool-of-its-own)).
- **Conversions and edits:** custom output formats, one edited output per channel, and a transcript
  for the edited file made from the original's ([Conversions](integrators/conversions.md#a-format-of-your-own),
  [Edits](integrators/edits.md#the-outputs-transcript)).
- **One timeline:** transcripts, conversions and edits count from the moment a player shows as 0, and
  gaps count with their full length.
- **Quotas:** storage reserved for expected outputs, fair shares of a full pool, parked jobs and kept
  webhooks of a suspended tenant, and a `Retry-After` that follows the queue's pace
  ([Quotas and limits](operators/quotas.md)).
- **Retention:** usage records are deleted after 13 months by default
  ([Usage records](operators/retention.md#usage-records)); a `transcript.deleted` event; files that
  ask for no expiry notice.
- **Hardening:** every secret can come from a file, read-only containers for the API and the CPU
  workers, audit rows of operator commands that only the schema owner can write, and error log lines
  without messages ([Hardening checklist](operators/hardening.md)).
- **Observability:** a metrics network per service, series that start at 0, tracing in every image and
  a span per webhook attempt ([Monitoring](operators/monitoring.md)).
- **Measured memory** for models on CUDA cards ([Models](operators/models.md#the-catalogues-memory-figures)).

Clients need no change. Operators stop the service for the migration and replace the compose files:
read [Upgrading to 0.4.0](upgrading.md#upgrading-to-040) first, and the
[changelog](https://github.com/specivo/specivo-speech/blob/main/CHANGELOG.md) for the full list.

## New in 0.3.0

- **Quotas and fairness:** request rate limits per key and tenant with the IETF `RateLimit`
  headers, a throttle on failed key lookups, admission control at submit (queue size, daily and
  monthly audio, storage, realtime seconds), `GET /v1/usage` and `GET /v1/quotas`, priority
  ageing, a per-tenant running limit, tenant turns in the media pool, and a fair waiting room in
  the realtime worker ([Quotas and limits](operators/quotas.md)).
- **Observability:** Prometheus metrics, liveness and readiness probes on every process, JSON
  logs with request and job ids, optional OpenTelemetry tracing from the request through the
  workers, and an example Grafana dashboard with alert rules ([Monitoring](operators/monitoring.md)).
- **Hardening:** an [audit log](security/audit-log.md), a [database role per
  process](security/database-roles.md), a seccomp filter around the media tools, and the
  [`doctor` command](operators/doctor.md) with a [hardening checklist](operators/hardening.md).
- **Deployment:** one host folder for the stored data, a GPU machine that joins an always-on
  deployment as a remote pool and stops itself when idle ([The GPU machine](operators/gpu-machine.md)).
- **Webhooks:** a per-job endpoint, a tenant default endpoint, `job.deleted`, `file.deleted` and
  `file.expiring` events, immediate revocation of a rotated secret, and per-tenant egress
  allowances ([Webhooks](integrators/webhooks.md)).
- **Conversions and edits:** preset availability in `GET /v1/capabilities`, gaps filled with
  silence, redaction by transcript segment, and the composed time map of a chain of conversions
  and edits.
- **Realtime:** `GET /v1/recognize/status`; the 0.1.0 routes under `/api/v1/recognize` are
  removed.
- **Jobs** show when their transcript expires (`result.transcript_expires_at`).

Moving to 0.3.0 asks clients to use `/v1/recognize` and operators to set up the database
roles: read [Upgrading to 0.3.0](upgrading.md#upgrading-to-030) first, and the
[changelog](https://github.com/specivo/specivo-speech/blob/main/CHANGELOG.md) for the full list.

## New in 0.2.0

Webhooks, conversion and edit jobs, retention with deletion receipts and tenant purges, the
housekeeper process, language detection with per-language routing, the model pool, and
realtime recognition on `/v1/recognize` with several pinned models. The release asks operators
for some steps: read [Upgrading to 0.2.0](upgrading.md#upgrading-to-020) first, and the
[changelog](https://github.com/specivo/specivo-speech/blob/main/CHANGELOG.md) for the full list.

## What's next

- [Getting started](getting-started.md)
- [Architecture overview](architecture/index.md)
