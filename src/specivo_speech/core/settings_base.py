"""The base of every settings class (``core.settings``) and its error.

A value that does not validate becomes a ``ConfigurationError`` that names the variables,
never their values (one may be a secret). The command prints it and exits with code 2
(``cli.main``), as for every other setting that stops a start, instead of a traceback.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from pydantic_settings import BaseSettings, SettingsError

_INVALID = "invalid settings (environment or .env):"


class ConfigurationError(RuntimeError):
    """A setting makes it unsafe or impossible to start the process."""


class SettingsBase(BaseSettings):
    """Base of every settings class: an invalid value is a ``ConfigurationError``."""

    def __init__(self, /, **values: Any) -> None:
        try:
            super().__init__(**values)
        except ValidationError as exc:
            raise ConfigurationError(describe(exc)) from exc
        except SettingsError as exc:
            raise ConfigurationError(f"{_INVALID} {exc}") from exc


def describe(exc: ValidationError) -> str:
    """One line per error: the variable and what is wrong, without the value."""
    lines = []
    for error in exc.errors(include_input=False, include_url=False):
        message = error["msg"].removeprefix("Value error, ")
        where = ".".join(str(part) for part in error["loc"])
        lines.append(f"  {message}" if not where or message.startswith(where) else f"  {where}: {message}")
    return "\n".join([_INVALID, *lines])
