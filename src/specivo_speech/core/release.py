"""The release this code is: the installed package's version."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version


def release_version() -> str:
    """The package's version (``0.0.0`` when it is not installed, e.g. run from a source tree)."""
    try:
        return version("specivo-speech")
    except PackageNotFoundError:
        return "0.0.0"
