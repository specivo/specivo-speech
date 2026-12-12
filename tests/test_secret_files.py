"""``<NAME>_FILE``: every secret setting can come from a file, by one set of rules
(``core.secret_files``). ``DATABASE_PASSWORD_FILE``, read per connection, is in
``test_database_settings.py``."""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr

from specivo_speech import core
from specivo_speech.core.secret_files import read_secret_file, secret_value
from specivo_speech.core.settings import BlobSettings, EngineSettings
from specivo_speech.core.settings_base import ConfigurationError, SettingsBase
from specivo_speech.core.settings_security import RoleSettings
from specivo_speech.core.settings_webhooks import SecretKeySettings

KEY = "a-long-enough-secret-key-for-a-test"


def _settings_classes(cls: type[SettingsBase] = SettingsBase) -> Iterator[type[SettingsBase]]:
    for info in pkgutil.iter_modules(core.__path__, "specivo_speech.core."):
        if ".settings" in info.name:
            importlib.import_module(info.name)
    for sub in cls.__subclasses__():
        yield sub
        yield from _settings_classes(sub)


def _file(tmp_path: Path, content: str | bytes, mode: int = 0o400) -> str:
    path = tmp_path / "secret"
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    path.chmod(mode)
    return str(path)


def test_every_secret_setting_has_a_file_variant() -> None:
    found = set()
    for cls in _settings_classes():
        for name, field in cls.model_fields.items():
            if "SecretStr" in str(field.annotation):
                found.add(field.alias)
                twin = cls.model_fields.get(f"{name}_file")
                assert twin is not None and twin.alias == f"{field.alias}_FILE", f"{cls.__name__}.{name}"
    assert {"DATABASE_PASSWORD", "HF_TOKEN", "S3_SECRET_ACCESS_KEY", "SPEECH_SECRET_KEY"} <= found


def test_the_file_wins_and_loses_its_line_break(tmp_path: Path) -> None:
    path = Path(_file(tmp_path, "from the file\r\n"))
    value = secret_value("HF_TOKEN", SecretStr("from-the-variable"), path)
    assert value is not None and value.get_secret_value() == "from the file"
    assert secret_value("HF_TOKEN", None, None) is None


@pytest.mark.parametrize(
    ("content", "mode", "message"),
    [
        ("a-real-secret", 0o444, "must not be readable by others"),
        ("a-real-secret", 0o620, "writable by anyone but its owner"),
        ("\n", 0o400, "HF_TOKEN_FILE is empty"),
        (b"a-real-secret\xff", 0o400, "not UTF-8"),
    ],
)
def test_a_file_that_breaks_the_rules_is_refused(tmp_path: Path, content, mode: int, message: str) -> None:
    with pytest.raises(ConfigurationError, match=message) as caught:
        secret_value("HF_TOKEN", None, Path(_file(tmp_path, content, mode)))
    assert "HF_TOKEN_FILE" in str(caught.value) and "a-real-secret" not in str(caught.value)


def test_a_missing_file_names_the_setting(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="HF_TOKEN_FILE cannot be read"):
        read_secret_file(tmp_path / "none", "HF_TOKEN_FILE")


def test_the_s3_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("BLOB_STORE", "s3"), ("S3_BUCKET", "b"), ("S3_ACCESS_KEY_ID", "example-id")):
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY_FILE", _file(tmp_path, "example-secret\n"))
    settings = BlobSettings()
    assert settings.s3_secret_access_key is not None
    assert settings.s3_secret_access_key.get_secret_value() == "example-secret"
    assert "example-secret" not in repr(settings)


def test_the_secret_key_and_the_previous_ones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPEECH_SECRET_KEY", "the-variable-loses-against-the-file")
    monkeypatch.setenv("SPEECH_SECRET_KEY_FILE", _file(tmp_path, KEY + "\n"))
    previous = tmp_path / "previous"
    previous.write_text(f"{KEY}-1,{KEY}-2\n")
    previous.chmod(0o400)
    monkeypatch.setenv("SPEECH_PREVIOUS_SECRET_KEYS_FILE", str(previous))
    assert SecretKeySettings().secret_keys() == (KEY, (f"{KEY}-1", f"{KEY}-2"))
    short = tmp_path / "short"
    short.write_text("short")
    short.chmod(0o400)
    monkeypatch.setenv("SPEECH_SECRET_KEY_FILE", str(short))
    with pytest.raises(ConfigurationError, match="SPEECH_SECRET_KEY must be at least"):
        SecretKeySettings()


def test_the_hub_token_and_the_role_passwords_are_read_when_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process that never asks starts without the file."""
    path = tmp_path / "later"
    monkeypatch.setenv("HF_TOKEN_FILE", str(path))
    monkeypatch.setenv("SPEECH_DB_PASSWORD_API_FILE", str(path))
    monkeypatch.setenv("SPEECH_DB_PASSWORD_API", "a-placeholder-in-the-env-file")
    engine, roles = EngineSettings(), RoleSettings()
    with pytest.raises(ConfigurationError, match="SPEECH_DB_PASSWORD_API_FILE cannot be read"):
        roles.role_password("api")
    path.write_text("example-value\n")
    path.chmod(0o400)
    assert engine.hf_token_value() == roles.role_password("api") == "example-value"
    assert roles.role_password("worker") is None
