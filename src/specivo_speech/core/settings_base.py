"""The base of every settings class (``core.settings``) and its error.

A value that does not validate becomes a ``ConfigurationError`` that names the variables
and says what is wrong. Pydantic's own input is left out (it may be a secret), and so is the
original error (``from None``: its text carries the input), so no traceback or log line
can show a secret either. The command prints it and exits with code 2 (``cli.main``), as
for every other setting that stops a start.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from pydantic import BeforeValidator, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError

from specivo_speech.core.error_text import OwnMessage

# The configuration of every settings class: .env read, unknown variables ignored, an
# empty variable counts as unset.
COMMON_CONFIG = SettingsConfigDict(
    env_file=".env",
    env_file_encoding="utf-8",
    extra="ignore",
    env_ignore_empty=True,
)

_FALSE = ("0", "false", "no", "off")


def _env_flag(value: Any) -> Any:
    """The daemon's flag rule: anything but 0/false/no/off (any case) is true."""
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE
    return value


# A boolean read with the daemon's lenient rule (see ``_env_flag``).
EnvFlag = Annotated[bool, BeforeValidator(_env_flag)]

_INVALID = "invalid settings (environment or .env):"


# The .env every settings class reads instead of the one in the working directory (None: that one).
_env_file: Path | None = None


def read_env_file(path: Path | None) -> None:
    """From now on read ``path`` (it need not exist) as the ``.env`` of this process: the local
    profile's is in its data directory, whatever directory it is started in."""
    global _env_file
    _env_file = path


class ConfigurationError(OwnMessage, RuntimeError):
    """A setting makes it unsafe or impossible to start the process."""


class SettingsBase(BaseSettings):
    """Base of every settings class: an invalid value is a ``ConfigurationError``."""

    def __init__(self, /, **values: Any) -> None:
        if _env_file is not None:
            values.setdefault("_env_file", _env_file)
        try:
            super().__init__(**values)
        except ValidationError as exc:
            raise ConfigurationError(describe(exc)) from None
        except SettingsError as exc:
            raise ConfigurationError(f"{_INVALID} {exc}") from None


def describe(exc: ValidationError) -> str:
    """One line per error: the variable and what is wrong, without the value."""
    lines = []
    for error in exc.errors(include_input=False, include_url=False):
        message = error["msg"].removeprefix("Value error, ")
        where = ".".join(str(part) for part in error["loc"])
        lines.append(f"  {message}" if not where or message.startswith(where) else f"  {where}: {message}")
    return "\n".join([_INVALID, *lines])
