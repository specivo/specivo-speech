# syntax=docker/dockerfile:1.7
#
# One image definition, three targets:
#
#   api   the HTTP API alone: no ML libraries          docker build --target api  .
#   cpu   API, realtime worker and batch daemon with CPU torch (GigaAM by default)
#                                                      docker build --target cpu  .
#   cuda  the batch daemon with CUDA torch (cu128 wheels carry the CUDA libraries;
#         the host needs the NVIDIA container toolkit) docker build --target cuda .
#
# The process is chosen by the command: `specivo-speech api | realtime | daemon |
# migrate | keys | fetch-models`. No model weights are downloaded at build time and no
# token is a build argument: run `specivo-speech fetch-models` against the cache
# volume, or let the engine download on first load.

ARG PYTHON_IMAGE=python:3.13-slim
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.10.4

FROM ${UV_IMAGE} AS uv

# ---------------------------------------------------------------------------
# Build stages: resolve the locked dependencies into /opt/venv, then the project.
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS build-base
COPY --from=uv /uv /uvx /usr/local/bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never
# git: gigaam is installed from a pinned commit. build-essential: sdists without wheels.
RUN apt-get update && apt-get install -y --no-install-recommends git build-essential \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src

FROM build-base AS build-api
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --frozen --no-install-project --extra server
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --extra server

FROM build-base AS build-cpu
# The engine extra of the CPU image: gigaam (small) or daemon-cpu (WhisperX, pyannote,
# faster-whisper and GigaAM on CPU torch).
ARG CPU_ENGINE_EXTRA=gigaam
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --frozen --no-install-project --extra server --extra "${CPU_ENGINE_EXTRA}"
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --extra server --extra "${CPU_ENGINE_EXTRA}"

FROM build-base AS build-cuda
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --frozen --no-install-project --extra daemon
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --extra daemon

# ---------------------------------------------------------------------------
# Runtime base: ffmpeg, curl for health checks, a non-root user, data directories.
# Named volumes mounted on /data/* and /home/app/.cache inherit the ownership.
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
# upgrade: Debian security fixes published since the base image was built.
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10005 app \
    && useradd -u 10005 -g 10005 -d /home/app -m app \
    && mkdir -p /data/uploads /data/transcripts /data/samples \
        /home/app/.cache/gigaam /home/app/.cache/huggingface \
    && chown -R 10005:10005 /data /home/app
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HOME=/home/app \
    UPLOADS_DIR=/data/uploads \
    TRANSCRIPTS_DIR=/data/transcripts \
    SAMPLES_DIR=/data/samples
WORKDIR /home/app
EXPOSE 8000

FROM runtime AS api
COPY --from=build-api /opt/venv /opt/venv
USER 10005:10005
CMD ["specivo-speech", "api"]

FROM runtime AS cuda
COPY --from=build-cuda /opt/venv /opt/venv
ENV DEVICE=cuda \
    COMPUTE_TYPE=float16
USER 10005:10005
CMD ["specivo-speech", "daemon"]

# Last, so a plain `docker build .` gives the CPU image.
FROM runtime AS cpu
COPY --from=build-cpu /opt/venv /opt/venv
ENV DEVICE=cpu \
    COMPUTE_TYPE=int8
USER 10005:10005
CMD ["specivo-speech", "api", "--no-access-log"]
