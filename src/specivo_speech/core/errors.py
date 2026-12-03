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
