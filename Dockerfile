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
    uv sync --frozen --no-install-project --extra server --extra s3
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --extra server --extra s3

FROM build-base AS build-cpu
# The engine extra of the CPU image: gigaam (small) or daemon-cpu (WhisperX, pyannote,
# faster-whisper and GigaAM on CPU torch).
ARG CPU_ENGINE_EXTRA=gigaam
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --frozen --no-install-project --extra server --extra s3 --extra "${CPU_ENGINE_EXTRA}"
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --extra server --extra s3 --extra "${CPU_ENGINE_EXTRA}"

FROM build-base AS build-cuda
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --frozen --no-install-project --extra daemon --extra s3
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-editable --extra daemon --extra s3

# ---------------------------------------------------------------------------
# Runtime base: ffmpeg, curl for health checks, a non-root user, data directories.
# Named volumes mounted on /data/* inherit the ownership; /data/scratch (mode 0700) is
# the media worker's scratch volume. /models is the mount point of the models
# directory: a bind mount keeps the host directory's own ownership, so the host
# directory must belong to uid 10005 (the processes check it at start).
# ---------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
# upgrade: Debian security fixes published since the base image was built.
# pip: the base image's own pip is not used at run time (the venv comes from the build
# stage, without pip) and carries vendored copies of msgpack, urllib3 and setuptools that
# trail their fixes; it is removed so the image ships no Python outside /opt/venv.
RUN python -m pip uninstall -y --no-input pip \
    && apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10005 app \
    && useradd -u 10005 -g 10005 -d /home/app -m app \
    && mkdir -p /data/blobs /data/scratch /models \
    && chown -R 10005:10005 /data /home/app /models \
    && chmod 0700 /data/scratch
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HOME=/home/app \
    BLOB_LOCAL_DIR=/data/blobs \
    MODELS_DIR=/models
WORKDIR /home/app
EXPOSE 8000

FROM runtime AS api
COPY --from=build-api /opt/venv /opt/venv
USER 10005:10005
# Liveness of the API process. A one-shot command (migrate, keys) exits before the first
# probe. An API started with another --port needs its own probe (compose healthcheck).
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["curl", "-fsS", "http://127.0.0.1:8000/healthz"]
CMD ["specivo-speech", "api"]

FROM runtime AS cuda
COPY --from=build-cuda /opt/venv /opt/venv
ENV DEVICE=cuda \
    COMPUTE_TYPE=float16
USER 10005:10005
# No image-level probe: this image runs the daemon (no HTTP port) or another process
# chosen by the command, and a fixed probe would mark the others unhealthy. Each compose
# service sets the probe of its own process.
HEALTHCHECK NONE
CMD ["specivo-speech", "daemon"]

# Last, so a plain `docker build .` gives the CPU image.
FROM runtime AS cpu
COPY --from=build-cpu /opt/venv /opt/venv
ENV DEVICE=cpu \
    COMPUTE_TYPE=int8
USER 10005:10005
# No image-level probe: the same image runs the API, the realtime worker (another health
# path) and the daemon (no HTTP port), so a fixed probe would mark some of them unhealthy.
# Each compose service sets the probe of its own process.
HEALTHCHECK NONE
CMD ["specivo-speech", "api"]
