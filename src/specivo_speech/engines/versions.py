"""The installed version of an adapter's library, for its ``AdapterInfo``."""

from __future__ import annotations

from functools import cache
from importlib.metadata import PackageNotFoundError, version


@cache
def library_version(distribution: str) -> str | None:
    """The version of an installed distribution (``faster-whisper``), None when absent."""
    try:
        return version(distribution)
    except PackageNotFoundError:
        return None
