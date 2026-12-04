# Specivo Speech

A self-hosted speech-to-text HTTP service: batch transcription of audio and video files
and realtime recognition of short phrases, on a CPU or a GPU, with the models running on
your own hardware.

**Status: under construction.** The code is being restructured from an earlier private
service. Interfaces, configuration and the database schema will change without notice
before the first release. Do not run it in production yet.

## Documentation

https://specivo.io/docs/specivo-speech/: getting started, the integrator and operator guides,
the architecture, the security model and the API reference. The source is in [docs/](docs/).

## Models

No weights ship with the service. The model catalogue, how to install models
(`specivo-speech models install`), routing rules and every model's licence and attribution are
in [MODELS.md](MODELS.md).

## Development

Python 3.13 and [uv](https://docs.astral.sh/uv/).

```sh
make install       # server, CPU engines and dev tools into .venv
make test-db-up    # PostgreSQL for the tests on localhost:5455
make test          # the test suite (ML libraries are mocked)
make lint          # ruff, ty, import-linter
```

## Licence

Apache License 2.0, see [LICENSE](LICENSE).
