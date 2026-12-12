# syntax=docker/dockerfile:1.7
#
# One image definition, three targets:
#
#   api   the HTTP API and the media worker: no ML libraries   docker build --target api  .
#   cpu   API, realtime worker and batch daemon with CPU torch: every engine (Whisper,
#         GigaAM, the aligners, pyannote, Silero VAD)  docker build --target cpu  .
#         A smaller realtime-only image (GigaAM, no Whisper and no voice activity, so
#         no batch job): --build-arg CPU_ENGINE_EXTRA=gigaam
#   cuda  the batch daemon with CUDA torch (cu128 wheels carry the CUDA libraries;
#         the host needs the NVIDIA container toolkit) docker build --target cuda .
#
# The process is chosen by the command: `specivo-speech api | realtime | daemon |
# migrate | keys | models`. No model weights are downloaded at build time and no token
# is a build argument. Weights live outside the image and the container, in the models
# directory MODELS_DIR=/models: a host directory bind-mounted there (compose:
# MODELS_HOST_DIR), owned by uid 10005. Install them with `specivo-speech models install
# MODEL_ID...` (the only process that writes it); workers read it (MODELS_READ_ONLY=true
# by default, a :ro mount) and never download.

# Base images pinned by digest (multi-platform index), so a rebuild gets the same
# bytes. To update: `docker buildx imagetools inspect <image:tag>` and copy the
# top-level Digest; keep the tag in the comment. The uv version matches `version:` of
# setup-uv in .github/workflows/ci.yml.
# python:3.13-slim
ARG PYTHON_IMAGE=python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
# ghcr.io/astral-sh/uv:0.10.4
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.10.4@sha256:4cac394b6b72846f8a85a7a0e577c6d61d4e17fe2ccee65d9451a8b3c9efb4ac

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
    uv sync --frozen --no-install-project --extra server --extra s3 --extra otel --extra media
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --extra server --extra s3 --extra otel --extra media

FROM build-base AS build-cpu
# The engine extra of the CPU image: daemon-cpu (the default: WhisperX, pyannote,
# faster-whisper with Silero VAD, and GigaAM on CPU torch; runs every process and every
# CPU model) or gigaam (GigaAM alone: the realtime worker with gigaam-v4-ctc, no batch
# job, since every job needs voice activity detection).
ARG CPU_ENGINE_EXTRA=daemon-cpu
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --frozen --no-install-project --extra server --extra s3 --extra otel --extra "${CPU_ENGINE_EXTRA}"
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --extra server --extra s3 --extra otel --extra "${CPU_ENGINE_EXTRA}"

FROM build-base AS build-cuda
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --frozen --no-install-project --extra daemon --extra s3 --extra otel
COPY pyproject.toml uv.lock README.md LICENSE NOTICE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --extra daemon --extra s3 --extra otel

# ---------------------------------------------------------------------------
# Runtime base: ffmpeg, curl for health checks, a non-root user, data directories.
# Named volumes mounted on /data/* inherit the ownership; /data/scratch (mode 0700) is
# the media worker's scratch volume, /data/pgbouncer (0700) the volume that migrate writes
# PgBouncer's auth_file into (compose.pgbouncer.yml). /models is the mount point of the models
# directory: a bind mount keeps the host directory's own ownership, so the host
# directory must belong to uid 10005 (the processes check it at start).
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
# upgrade: Debian security fixes published since the base image was built.
# pip: the base image's own pip is not used at run time (the venv comes from the build
# stage, without pip) and vendors msgpack, urllib3 and pkg_resources (setuptools) versions
# that trail their fixes; it is removed so the image ships no Python packages outside
# /opt/venv. A new base image without pip makes this step fail: drop it then.
RUN python -m pip uninstall -y --no-input pip \
    && apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10005 app \
    && useradd -u 10005 -g 10005 -d /home/app -m app \
    && mkdir -p /data/blobs /data/scratch /data/pgbouncer /models \
    && chown -R 10005:10005 /data /home/app /models \
    && chmod 0700 /data/scratch /data/pgbouncer
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HOME=/home/app \
    MPLCONFIGDIR=/tmp/matplotlib \
    BLOB_LOCAL_DIR=/data/blobs \
    MODELS_DIR=/models
WORKDIR /home/app
EXPOSE 8000

FROM runtime AS api
COPY --from=build-api /opt/venv /opt/venv
# The project's licence, notices and the third-party list (with ffmpeg's terms); after the
# venv, so a change to them does not copy the venv layer again.
COPY LICENSE NOTICE THIRD-PARTY-NOTICES.md MODELS.md /usr/share/doc/specivo-speech/
USER 10005:10005
# No image-level probe in any target: the process is chosen by the command, and each
# image runs more than one kind (this one also runs the media daemon, which has no HTTP
# port), so a fixed probe would mark some of them unhealthy. Each compose service sets
# the probe of its own process: GET /healthz for the API, /readyz for the realtime
# worker, none for the daemons.
HEALTHCHECK NONE
CMD ["specivo-speech", "api"]

FROM runtime AS cuda
COPY --from=build-cuda /opt/venv /opt/venv
# Licence and notices: see the api target.
COPY LICENSE NOTICE THIRD-PARTY-NOTICES.md MODELS.md /usr/share/doc/specivo-speech/
ENV DEVICE=cuda \
    COMPUTE_TYPE=float16
USER 10005:10005
# No image-level probe (see the api target).
HEALTHCHECK NONE
CMD ["specivo-speech", "daemon"]

# Last, so a plain `docker build .` gives the CPU image.
FROM runtime AS cpu
COPY --from=build-cpu /opt/venv /opt/venv
# Licence and notices: see the api target.
COPY LICENSE NOTICE THIRD-PARTY-NOTICES.md MODELS.md /usr/share/doc/specivo-speech/
# glibc's allocator: at most two arenas and a low trim threshold, so the freed memory of
# an unloaded model goes back to the system instead of staying in per-thread arenas (the
# container's memory limit counts it). Override in the compose environment to tune.
ENV DEVICE=cpu \
    COMPUTE_TYPE=int8 \
    MALLOC_ARENA_MAX=2 \
    MALLOC_TRIM_THRESHOLD_=131072
USER 10005:10005
# No image-level probe (see the api target).
HEALTHCHECK NONE
CMD ["specivo-speech", "api"]
