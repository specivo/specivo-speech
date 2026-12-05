# Specivo Speech

A self-hosted speech-to-text HTTP service: batch transcription of audio and video files
and realtime recognition of short phrases, on a CPU or a GPU, with the models running on
your own hardware.

- **Batch transcription** of uploaded files into JSON with word times and speakers, or WebVTT,
  SubRip and text; languages detected and routed per file or per stretch of speech.
- **Realtime recognition** of short audio (`POST /v1/recognize`) with several models kept warm.
- **Conversions and edits:** verified playback, recognition and archive copies; silence, beep or
  cut time ranges, with a time map.
- **Webhooks** signed with Standard Webhooks, and **retention** with deletion receipts and
  tenant purges.
- **Tenants and scoped keys**, a sandbox for media tools, a model pool within a memory budget,
  and a vulnerability-gated release with signed SBOMs.

**Status: 0.2.0.** Since 0.1.0, the first release, the `/v1` API and the transcript format only gain
fields, endpoints and values from here on. Deployment and configuration may still change
between releases. No container images are published: build them from a release tag.

## Documentation

https://specivo.io/docs/specivo-speech/: getting started, installation and upgrading, the
integrator and operator guides, the architecture, the security model and the API reference.
The source is in [docs/](docs/).

## Models

No weights ship with the service. The model catalogue, how to install models
(`specivo-speech models install`), routing rules and every model's licence and attribution are
in [MODELS.md](MODELS.md).

## Development

Python 3.13 and [uv](https://docs.astral.sh/uv/).

```sh
make install       # server, S3 client, CPU engines and dev tools into .venv
make test-db-up    # PostgreSQL for the tests on localhost:5455, S3 test server on :9455
make test          # the test suite (ML libraries are mocked)
make lint          # ruff, ty, import-linter, OpenAPI and transcript schema up to date
```

Contributor rules are in [AGENTS.md](AGENTS.md).

## Licence

Apache License 2.0, see [LICENSE](LICENSE).
