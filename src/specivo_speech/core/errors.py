"""Errors that tell the worker a file cannot succeed on another attempt."""

from __future__ import annotations

from specivo_speech.core.error_text import OwnMessage


class PermanentFileError(Exception):
    """Retrying the file cannot help: the input or the request itself is wrong.

    The worker marks such a file ``failed`` at once instead of scheduling a retry.
    Everything else (out of memory, a lost database connection, a model that could
    not be loaded) is treated as transient and retried with backoff.
    """


class SourceMissing(PermanentFileError):
    """The uploaded file is no longer on disk."""


class UnsupportedInput(PermanentFileError):
    """The uploaded file (or its recognition audio) could not be read."""


class ToolKilled(RuntimeError):
    """A media tool was killed from outside (the kernel's out-of-memory killer, an
    operator): worth one more attempt. Its ``retry_scheduled`` event says so
    (``cause: tool_killed``), so a second kill in a row fails the job."""


class InvalidJobRequest(PermanentFileError):
    """The job's stored request cannot be run (written by another release, or edited)."""


class TranscriptMissing(PermanentFileError):
    """The transcript an edit carries onto its output was deleted since the submit. Added in
    0.4.0, like ``RetimeFailed``."""


class RetimeFailed(OwnMessage, PermanentFileError):
    """The transcript cannot be carried onto the edit's output: unreadable, larger than this
    worker reads, or on another file's timeline. The message never quotes it."""


class FileInUse(Exception):  # noqa: N818 (an outcome, not a failure)
    """A file to delete, or one that would go with it, is read by a queued or running job."""


class ScratchFull(OwnMessage, RuntimeError):
    """Not enough room in the scratch directory for this file now (retried later)."""


class HandOverLimit(PermanentFileError):
    """The job moved between worker pools too often (``core.pools.MAX_HANDOVERS``)."""


# Why the media worker refused an input or its own output: the job's error code and the
# fixed message a client sees. The tool's own output never reaches the client.
MEDIA_REFUSALS: dict[str, str] = {
    "unsupported_input": "The uploaded file could not be read as audio or video.",
    "format_not_allowed": "The file's container is not accepted (playlists and reference formats never are).",
    "no_audio_stream": "The file has no audio stream.",
    "too_many_streams": "The file has more streams than accepted.",
    "duration_too_long": "The recording is longer than this deployment accepts.",
    "file_too_large": "The file is larger than this deployment processes.",
    "media_limit_exceeded": "Reading the file took more time or resources than allowed.",
    "media_check_failed": "The converted or edited audio did not pass its checks (the file may be truncated).",
    # Added in 0.2.0 with conversions.
    "stream_not_found": "The file has no audio stream with the requested index.",
    "clip_out_of_range": "The requested clip starts after the end of the recording.",
    "too_many_channels": "The audio stream has more channels than a split accepts.",
    # Added in 0.2.0 with edits.
    "range_out_of_bounds": "An edit range starts after the end of the recording.",
    "range_too_short": "An edit range is too short to verify in the output's format.",
    "beep_too_high": "The beep's frequency is too high for the output's sample rate.",
    # Added in 0.3.0: the probed duration takes the tenant past its batch audio quota, or (since
    # 0.4.0) the outputs it lets expect past its storage quota.
    "quota_exceeded": "The recording's real length takes this tenant past its audio or storage quota; "
    "retry when it allows.",
    # Added in 0.3.0: the deployment's ffmpeg lacks the encoder or the muxer of the preset or, since
    # 0.4.0, the custom format (not the file's fault).
    "preset_unavailable": "This deployment cannot write the requested preset or format (its ffmpeg lacks the "
    "encoder or the container format).",
    # Not a refusal: the media stage failed (a tool killed twice, or no attempt left).
    "media_failed": "Preparing the media failed.",
}
MEDIA_FAILED = ("media_failed", MEDIA_REFUSALS["media_failed"])


def more_than_its_size(kbps: float) -> str:
    """The message of a ``media_check_failed`` whose reason is the bound on how much audio a
    file is believed to hold (``media.policy.MediaPolicy.budget_secs``). Added in 0.4.0."""
    return (
        "The file claims or holds more audio than a file of its size can at the lowest bit rate "
        f"accepted for its codec ({kbps:g} kbit/s on average)."
    )


class MediaRefused(OwnMessage, PermanentFileError):
    """The media worker refused the file: ``code`` is one of ``MEDIA_REFUSALS``; ``detail`` is
    made of fixed words and numbers (it is logged)."""

    def __init__(
        self,
        code: str,
        detail: str = "",
        *,
        crashed: bool = False,
        limit: str | None = None,
        message: str | None = None,
    ) -> None:
        if code not in MEDIA_REFUSALS:
            raise ValueError(f"unknown media refusal code: {code}")
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        # What the client is told; like ``detail``, fixed words and numbers of our own.
        self.message = message or MEDIA_REFUSALS[code]
        # The tool died of a signal on the file (a decoder bug the file may exploit).
        self.crashed = crashed
        # The limit a tool was killed for passing (``media.runner.LIMIT_REASONS``), if it was.
        self.limit = limit
