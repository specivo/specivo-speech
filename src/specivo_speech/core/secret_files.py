"""Secrets read from files: the ``<NAME>_FILE`` variant every secret setting has.

One rule for all of them (``DATABASE_PASSWORD_FILE``, ``S3_SECRET_ACCESS_KEY_FILE``, ...): the
file wins over the variable ``<NAME>``, its trailing line break is dropped, and it must not
be readable by others, nor writable by anyone but its owner. A file that cannot be read, is
open to others or is empty stops the process (``ConfigurationError``, which names the setting
and never the content). A Docker or Kubernetes secret mounted with mode 0400 (or 0440 for a
group) fits.
"""

from __future__ import annotations

import stat
from pathlib import Path

from pydantic import SecretStr

from specivo_speech.core.settings_base import ConfigurationError


def read_secret_file(path: Path, variable: str) -> str:
    """The content of ``path`` (the value of ``variable``) without its trailing line break; never empty."""
    try:
        mode = path.stat().st_mode
        if mode & (stat.S_IROTH | stat.S_IWGRP | stat.S_IWOTH):
            raise ConfigurationError(
                f"{variable} must not be readable by others or writable by anyone but its owner "
                f"(mode {stat.S_IMODE(mode):04o}; e.g. chmod 0400, or 0440 for a group)"
            )
        content = path.read_text().rstrip("\r\n")
    except OSError as exc:
        raise ConfigurationError(f"{variable} cannot be read: {exc.strerror}") from None
    except UnicodeDecodeError:  # its text would quote the content
        raise ConfigurationError(f"{variable} is not UTF-8 text") from None
    if not content.strip():
        raise ConfigurationError(f"{variable} is empty")
    return content


def secret_value(name: str, value: SecretStr | None, path: Path | None) -> SecretStr | None:
    """The secret ``name``: the content of ``path`` (its ``<name>_FILE``) when that is set,
    else ``value``; None when neither is."""
    if path is None:
        return value
    return SecretStr(read_secret_file(path, f"{name}_FILE"))
