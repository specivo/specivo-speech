# Specivo Speech

Specivo Speech is a self-hosted speech-to-text HTTP service: batch transcription of audio and
video files, and realtime recognition of short phrases, on a CPU or a GPU, with the models
running on your own hardware. No audio leaves your deployment.

- **Batch transcription.** Upload a file, create a job, follow it, read the transcript as JSON
  with word times and speakers, or as WebVTT, SubRip or plain text.
- **Realtime recognition** of short audio in one synchronous call, with a model kept warm.
- **Models you choose.** A catalogue of pinned models (Whisper, GigaAM, wav2vec2 aligners for
  41 languages, pyannote diarization), installed and verified by one command, routed per
  language and quality tier.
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

0.2.0 is the current release. Since 0.1.0, the first release, the `/v1` API and the transcript format only grow:
fields, endpoints and values are added, never removed or renamed, and the database schema
changes only through new migrations ([Upgrading](upgrading.md)). Deployment, configuration and
the compose examples may still change between releases. No container images are published: you
build them from a release tag.

Specivo Speech is licensed under the Apache License 2.0. Model weights are not part of the
project; each model has its own licence, listed in
[`MODELS.md`](https://github.com/specivo/specivo-speech/blob/main/MODELS.md).

## What's next

- [Getting started](getting-started.md)
- [Architecture overview](architecture/index.md)
