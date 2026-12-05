# Specivo Speech

Specivo Speech is a self-hosted speech-to-text HTTP service: batch transcription of audio and
video files, and realtime recognition of short phrases, on a CPU or a GPU, with the models
running on your own hardware. No audio leaves your deployment.

- **Batch transcription.** Upload a file, create a job, follow it, read the transcript as JSON
  with word times and speakers, or as WebVTT, SubRip or plain text.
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
  other's data.
- **Built to run unattended:** jobs survive restarts and deploys, a hostile media file is
  contained in a sandbox, and every release is gated by a vulnerability scan and ships signed
  SBOMs.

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

0.3.0 is the current release. Since 0.1.0, the first release, the `/v1` API and the transcript format only grow:
fields, endpoints and values are added, never removed or renamed, and the database schema
changes only through new migrations ([Upgrading](upgrading.md)). Deployment, configuration and
the compose examples may still change between releases. No container images are published: you
build them from a release tag.

Specivo Speech is licensed under the Apache License 2.0. Model weights are not part of the
project; each model has its own licence, listed in
[`MODELS.md`](https://github.com/specivo/specivo-speech/blob/main/MODELS.md).

## New in 0.2.0

Webhooks, conversion and edit jobs, retention with deletion receipts and tenant purges, the
housekeeper process, language detection with per-language routing, the model pool, and
realtime recognition on `/v1/recognize` with several pinned models. The release asks operators
for some steps: read [Upgrading to 0.2.0](upgrading.md#upgrading-to-020) first, and the
[changelog](https://github.com/specivo/specivo-speech/blob/main/CHANGELOG.md) for the full list.

## What's next

- [Getting started](getting-started.md)
- [Architecture overview](architecture/index.md)
