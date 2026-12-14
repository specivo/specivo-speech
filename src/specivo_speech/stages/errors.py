"""What an adapter raises, and how the runner reads it.

- ``TransientStageError``: worth another try in place (a vendor's 429 or 5xx, a
  timeout). The runner retries the stage with backoff and jitter, honouring
  ``retry_after``. After the last try the job's own retry takes over, also for a
  ``preferred`` stage while the job has attempts left: an outage must not turn into a
  degraded transcript while a later attempt could still give the whole one. Only on the
  job's last attempt does a ``preferred`` stage end ``failed`` with a warning.
- ``ResourceExhausted`` (a ``TransientStageError``): out of device memory. The runner
  halves the batch in use (the one the error names) before the next try, down to 1.
- ``PermanentStageError``: no attempt can succeed (an unsupported language, no speech
  at all). The job fails at once with ``code``, unless the stage is ``preferred``.
- Anything else is an unexpected failure of the stage: not retried in place; the job's
  retry (``max_attempts``) decides, as before the stages existed. A ``preferred`` stage
  that fails so ends ``failed`` with a warning and the job goes on.

A ``required`` stage's failure reaches the worker as ``StageFailed`` (raised from the
adapter's error, which classifies the job's failure: ``queue.failures`` looks through it).
- ``StageStopped``: the worker asked the job to stop (lease lost, cancel, shutdown).
  The runner never retries it, never records it as a failure and never wraps it.
"""

from __future__ import annotations

from specivo_speech.core.errors import PermanentFileError

# The codes a permanent stage failure may carry, with the fixed message a client sees.
STAGE_FAILURES: dict[str, str] = {
    "unsupported_language": "No installed model covers the language of the recording.",
    "no_speech": "The recording has no speech.",
    "alignment_unavailable": "Word timings were required, but no aligner covers the language.",
    "diarization_unavailable": "Speaker separation was required, but no model can do it.",
    "stage_failed": "A required stage of the transcription failed.",
    # Remote engines (added in 0.4.0).
    "policy_forbids_remote": "The processing policy does not allow sending this audio to the remote engine.",
    "remote_unavailable": "The remote engine cannot be used: it is not offered here, the credential the job was "
    "submitted with is gone or does not open, or its endpoint is not reachable under the deployment's egress rules.",
    "remote_refused": "The remote engine refused the request.",
}


class StageStopped(Exception):  # noqa: N818 (an outcome, not an error)
    """The job stopped at a safe point because its worker asked it to."""


class TransientStageError(Exception):
    """A failure worth another try in place. ``retry_after``: seconds the remote side
    asked to wait (``Retry-After``), None for the runner's own backoff."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ResourceExhausted(TransientStageError):
    """Out of device memory: retried with half the batch size. ``batch_size``: the batch
    that ran out (chunks decoded at once), None when the work was not batched; the
    runner halves from it."""

    def __init__(self, message: str, *, batch_size: int | None = None) -> None:
        super().__init__(message)
        self.batch_size = batch_size


class PermanentStageError(PermanentFileError):
    """A failure no attempt can fix; ``code`` is one of ``STAGE_FAILURES``."""

    def __init__(self, code: str, detail: str = "") -> None:
        if code not in STAGE_FAILURES:
            raise ValueError(f"unknown stage failure code: {code}")
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


class StageFailed(Exception):
    """A required stage failed: ``stage`` names it, ``__cause__`` is what the adapter
    raised (the job's failure is classified by the cause)."""

    def __init__(self, stage: str, cause: BaseException) -> None:
        super().__init__(f"stage {stage} failed: {type(cause).__name__}")
        self.stage = stage
        self.cause = cause  # also raised ``from`` it


def root_cause(exc: BaseException) -> tuple[BaseException, str | None]:
    """The error that classifies a job's failure, and the stage it failed in."""
    if isinstance(exc, StageFailed):
        return exc.cause, exc.stage
    return exc, None
