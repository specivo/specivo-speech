"""Errors that tell the worker a file cannot succeed on another attempt."""

from __future__ import annotations


class PermanentFileError(Exception):
    """Retrying the file cannot help: the input or the request itself is wrong.

    The worker marks such a file ``failed`` at once instead of scheduling a retry.
    Everything else (out of memory, a lost database connection, a model that could
    not be loaded) is treated as transient and retried with backoff.
    """


class SourceMissing(PermanentFileError):
    """The uploaded file is no longer on disk."""


class UnsupportedInput(PermanentFileError):
    """ffmpeg could not read the uploaded file."""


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
    "media_check_failed": "The converted audio did not pass its checks (the file may be truncated).",
}


class MediaRefused(PermanentFileError):
    """The media worker refused the file: ``code`` is one of ``MEDIA_REFUSALS``."""

    def __init__(self, code: str, detail: str = "") -> None:
        if code not in MEDIA_REFUSALS:
            raise ValueError(f"unknown media refusal code: {code}")
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
