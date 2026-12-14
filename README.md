# Specivo Speech

<p align="center">
  <a href="https://specivo.io/speech/"><img src="https://specivo.io/media/images/12/96/1296382d-62e9-4d96-a71c-df9cb438a0e6-og-card.jpg" alt="Specivo Speech: Your audio. Your models. Your infrastructure." width="820"></a>
</p>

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
- **Tenants and scoped keys** with quotas, rate limits and fair turns; an audit log and a
  database role per process; a sandbox for media tools, a model pool within a memory budget,
  and a vulnerability-gated release with signed SBOMs.
- **Monitoring:** Prometheus metrics and probes for every process, JSON logs and optional
  OpenTelemetry tracing, with an example Grafana dashboard.

It runs on its own and does not need [Specivo](https://github.com/specivo/specivo): any
application can use it through its HTTP API. Teams that also run Specivo can import its WebVTT,
SubRip or text output into a Specivo meeting. More on [specivo.io/speech](https://specivo.io/speech/).

**Status: early (0.x).** Since 0.1.0, the first release, the `/v1` API and the transcript format
only gain fields, endpoints and values. Deployment and configuration may still change between
releases. No container images are published: build them from a release tag.

## How a job flows

```mermaid
flowchart LR
  C[Client] -->|file + key| A[API: keys, quotas, rate limits]
  A --> Q[(PostgreSQL job queue)]
  Q --> M[Media worker: prepares audio]
  M --> Q
  Q --> I[Inference workers: CPU or GPU]
  I --> T[Transcript: JSON, WebVTT, SubRip, text]
  T -->|webhook or polling| C
```

The API checks the key and the tenant's quotas and queues the job in PostgreSQL. A media worker
probes and converts the file in a sandbox, and inference workers on a CPU or a GPU run the models.
The result reaches the client by a signed webhook or by polling. Each part scales on its own: add
inference workers, or a GPU machine that joins an always-on deployment.

## Quick start on a CPU

You need Docker with Compose, `make`, `curl`, 8 GB of memory, and about 5 GB of disk for the images
and two small models. The first build of the images takes a while.

```sh
git clone https://github.com/specivo/specivo-speech.git
cd specivo-speech
make dev-up PROFILES="--profile daemon"      # PostgreSQL, the API on localhost:8037, the workers

# Models are not bundled: install an English recogniser and its aligner (downloads ~0.9 GB).
docker compose -p specivo-speech-dev -f deploy/local/compose.yml \
  run --rm models install whisper-small wav2vec2-base-960h-en

make dev-key                                  # prints a development key once
export SPEECH_KEY=ssk_...                     # the key it printed
export SPEECH_URL=http://localhost:8037
```

Every port is bound to `127.0.0.1`. Stop the stack with `make dev-down`; the database and the
models are kept. [Getting started](docs/getting-started.md) walks through the same steps with
more detail.

## The API in ten lines

```sh
# Upload a file and start a transcription: 202 with the job (its "id").
curl -s -H "Authorization: Bearer $SPEECH_KEY" -F file=@meeting.m4a \
  -F 'options={"language": "en"};type=application/json' "$SPEECH_URL/v1/transcriptions"

# Poll until "status" is "succeeded" (or register a webhook instead).
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/jobs/JOB_ID"

# The transcript: JSON with words, times and speakers, or subtitles.
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/jobs/JOB_ID/transcript"
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/jobs/JOB_ID/transcript?format=srt"
```

On a computer that other people use too, keep the key out of curl's arguments
([Authentication](docs/integrators/authentication.md)).

The contract is the OpenAPI document [`schemas/openapi-v1.json`](schemas/openapi-v1.json); the
transcript and time-map formats have JSON Schemas in [`schemas/`](schemas/). Errors are one JSON
body with a stable `code`; creates take an `Idempotency-Key`.

## Models

No weights ship with the service: an operator installs the models a deployment needs with
`specivo-speech models install`, each pinned to a commit with the sha256 of every file.

| Model | Languages | Use | Weights licence |
|---|---|---|---|
| Whisper base, small, medium, large-v3-turbo, large-v3 | 99 to 100 | Recognition, language detection | MIT |
| Whisper large-v3, Thai fine-tune | Thai | Recognition | Apache-2.0 |
| GigaAM v4 CTC | Russian | Recognition, realtime | MIT |
| wav2vec2 aligners | 41 languages, one model each | Word timings | Various; several are non-commercial or unknown and install only with `--accept-licence` |
| pyannote community-1 | any | Speakers | CC-BY-4.0, gated on the hub |
| Silero VAD v6 | any | Voice activity | MIT (inside the faster-whisper package) |

The full catalogue, sizes and memory, routing rules and every model's licence and attribution
are in [MODELS.md](MODELS.md).

## Deployment profiles

The compose examples in [`deploy/`](deploy/) are starting points:

| Example | For |
|---|---|
| `deploy/local` | Development and trying it out on your machine (`make dev-up`) |
| `deploy/cpu-server` | One always-on server, with an existing PostgreSQL |
| `deploy/gpu-vm` | One GPU machine running the whole stack, or joining an always-on deployment as an inference worker |

For one person on one computer, `specivo-speech local` runs everything in one process on SQLite,
without Docker or a database server: [The local profile](docs/operators/local-profile.md).

Read [Deployment profiles](docs/operators/deployment-profiles.md), [Installation](docs/operators/installation.md)
(building the images from a release tag) and the [hardening checklist](docs/operators/hardening.md)
before running it for other people.

## Documentation

https://specivo.io/docs/specivo-speech/: getting started, installation and upgrading, the
integrator and operator guides, the architecture, the security model and the API reference.
The source is in [docs/](docs/).

## Development

Python 3.13 and [uv](https://docs.astral.sh/uv/).

```sh
make install       # server, S3 client, CPU engines and dev tools into .venv
make test-db-up    # PostgreSQL for the tests on localhost:5455, S3 test server on :9455
make test          # the test suite (ML libraries are mocked)
make lint          # ruff, ty, import-linter, generated files, supply chain, licences, /v1 compatibility
make test-db-down
```

How to contribute, including the DCO sign-off (`git commit -s`), is in
[CONTRIBUTING.md](CONTRIBUTING.md); the rules of the code base are in [AGENTS.md](AGENTS.md).
Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md). Report security
problems privately as described in [SECURITY.md](SECURITY.md).

## Licence

Apache License 2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE). Third-party components and
their licences, including the GPL ffmpeg build in the container images, are listed in
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).
