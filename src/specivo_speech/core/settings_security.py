"""Settings of the database roles (part of ``core.settings``). Added in 0.3.0.

- ``DB_ROLE_PREFIX`` (``speech_``): the names of the per-process roles
  (``speech_api``, ``speech_worker``, ``speech_media``, ``speech_realtime``,
  ``speech_housekeeper``; ``store.roles``). Roles are cluster-wide: two deployments on
  one PostgreSQL server need different prefixes.
- ``SPEECH_DB_PASSWORD_<ROLE>`` or ``SPEECH_DB_PASSWORD_<ROLE>_FILE`` (a file holding it,
  which wins; ``core.secret_files``): the password ``specivo-speech roles grant --create``
  gives a role it creates, or a role that exists with ``--rotate``. Read only by that command (the schema owner's); each
  service gets its own role's password as ``DATABASE_PASSWORD``.
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import Field, SecretStr, field_validator

from specivo_speech.core.secret_files import secret_value
from specivo_speech.core.settings_base import COMMON_CONFIG, SettingsBase

ROLE_PREFIX_DEFAULT = "speech_"
# Role names are cluster-wide identifiers: lower case, at most 31 characters of prefix.
ROLE_PREFIX_PATTERN = re.compile(r"^[a-z_][a-z0-9_]{0,30}$")


def check_prefix(prefix: str) -> str:
    if not ROLE_PREFIX_PATTERN.fullmatch(prefix):
        raise ValueError(
            "DB_ROLE_PREFIX must be lower-case letters, digits and _ (at most 31), not starting with a digit"
        )
    return prefix


class RoleSettings(SettingsBase):
    """The roles' prefix and the passwords ``roles grant`` sets."""

    model_config = COMMON_CONFIG

    db_role_prefix: str = Field(default=ROLE_PREFIX_DEFAULT, alias="DB_ROLE_PREFIX")
    speech_db_password_api: SecretStr | None = Field(default=None, alias="SPEECH_DB_PASSWORD_API")
    speech_db_password_api_file: Path | None = Field(default=None, alias="SPEECH_DB_PASSWORD_API_FILE")
    speech_db_password_worker: SecretStr | None = Field(default=None, alias="SPEECH_DB_PASSWORD_WORKER")
    speech_db_password_worker_file: Path | None = Field(default=None, alias="SPEECH_DB_PASSWORD_WORKER_FILE")
    speech_db_password_media: SecretStr | None = Field(default=None, alias="SPEECH_DB_PASSWORD_MEDIA")
    speech_db_password_media_file: Path | None = Field(default=None, alias="SPEECH_DB_PASSWORD_MEDIA_FILE")
    speech_db_password_realtime: SecretStr | None = Field(default=None, alias="SPEECH_DB_PASSWORD_REALTIME")
    speech_db_password_realtime_file: Path | None = Field(default=None, alias="SPEECH_DB_PASSWORD_REALTIME_FILE")
    speech_db_password_housekeeper: SecretStr | None = Field(default=None, alias="SPEECH_DB_PASSWORD_HOUSEKEEPER")
    speech_db_password_housekeeper_file: Path | None = Field(default=None, alias="SPEECH_DB_PASSWORD_HOUSEKEEPER_FILE")

    @field_validator("db_role_prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        return check_prefix(value)

    def role_password(self, role: str) -> str | None:
        """The password given for ``role`` (``api``, ``worker``, ...): the file's content,
        else the variable; None when neither is set. Read when asked, so a process that
        never asks needs none of the files."""
        field = f"speech_db_password_{role}"
        value = secret_value(field.upper(), getattr(self, field), getattr(self, f"{field}_file"))
        return (value.get_secret_value() or None) if value is not None else None
