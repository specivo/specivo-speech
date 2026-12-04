"""Worker pools: a job is claimed only by the workers of its ``pool``.

A transcription job starts in ``media`` (ffmpeg: probe and prepare the upload; no
model) and is handed over to ``inference`` (the model; no ffmpeg) once its recognition
audio exists. A job that already has recognition audio starts in ``inference``.
"""

from __future__ import annotations

MEDIA = "media"
INFERENCE = "inference"

# A job that moved between pools this often fails (``handover_limit``) instead of
# moving again: two workers handing it to each other forever is a bug, not progress.
MAX_HANDOVERS = 4

# The pools a worker claims from unless ``WORKER_POOLS`` says otherwise: both, so one
# daemon runs a job from upload to transcript.
DEFAULT_WORKER_POOLS = (INFERENCE, MEDIA)
