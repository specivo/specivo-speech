"""core.settings: names, defaults, empty values, flags and the database password rule."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import Field

from specivo_speech.core.settings import (
    BlobSettings,
    BlobSweepSettings,
    ConfigurationError,
    DaemonSettings,
    DatabaseSettings,
    EngineSettings,
    HousekeeperSettings,
    MediaSettings,
    ProxySettings,
    QueueSettings,
    RealtimeSettings,
    Settings,
    get_realtime_settings,
    get_settings,
)

_ALL_CLASSES = (
    DatabaseSettings,
    BlobSettings,
    BlobSweepSettings,
    ProxySettings,
    Settings,
    RealtimeSettings,
    EngineSettings,
    QueueSettings,
    MediaSettings,
    DaemonSettings,
    HousekeeperSettings,
)

_DAEMON_VARS = (
    "DEVICE",
    "COMPUTE_TYPE",
    "DIARIZE_DEVICE",
    "MODEL_IDLE_UNLOAD_SECS",
    "IDLE_EXIT_AFTER_SECS",
    "WORKER_MEMORY_BUDGET_MB",
    "WORKER_GPU_MEMORY_BUDGET_MB",
    "WARM_MODELS",
    "ALIGNERS_KEPT",
    "CLAIM_AFFINITY_MAX_SKIP_SECS",
    "CLAIM_AFFINITY_WINDOW",
    "MODELS_READ_ONLY",
    "MODELS_OVERLAY_DIR",
    "ROUTING_RULES",
    "MIGRATE_ON_START",
    "WORKER_POOLS",
    "JOB_LEASE_SECS",
    "JOB_HEARTBEAT_SECS",
    "JOB_SWEEP_SECS",
    "MAX_LEASE_LOSSES",
    "MAX_FILE_RETRIES",
    "RETRY_BACKOFF_SECS",
    "RETRY_BACKOFF_MAX_SECS",
    "RETRY_BACKOFF_JITTER",
    "WORKER_SHUTDOWN_GRACE_SECS",
    "QUEUE_LISTEN",
    "QUEUE_POLL_SECS",
    "HF_TOKEN",
    "WHISPER_THREADS",
    "TORCH_NUM_THREADS",
    "GIGAAM_BATCH_SIZE",
)

_DIR_VARS = (
    "BLOB_STORE",
    "BLOB_LOCAL_DIR",
    "SCRATCH_DIR",
    "S3_BUCKET",
    "S3_ENDPOINT_URL",
    "S3_REGION",
    "S3_ADDRESSING_STYLE",
    "S3_ACCESS_KEY_ID",
    "S3_SECRET_ACCESS_KEY",
    "S3_KEY_PREFIX",
    "S3_PART_SIZE_MB",
    "S3_CA_BUNDLE",
    "BLOB_SWEEP_SECS",
    "BLOB_ORPHAN_GRACE_SECS",
    "BLOB_SWEEP_BATCH",
    "BLOB_SWEEP_MAX_SECS",
    "MAX_CONCURRENT_UPLOADS",
    "BLOB_IO_THREADS",
    "UPLOADS_DIR",
    "TRANSCRIPTS_DIR",
)
_PROXY_VARS = ("ROOT_PATH", "PROXY_HEADERS", "FORWARDED_ALLOW_IPS")
_DATABASE_VARS = (
    "DATABASE_URL",
    "DATABASE_USER",
    "DATABASE_PASSWORD",
    "DATABASE_PASSWORD_FILE",
    "DATABASE_POOLER",
    "MIGRATION_DATABASE_URL",
    "WORKER_DB_POOL_SIZE",
    "WORKER_DB_POOL_MAX_OVERFLOW",
    "WORKER_DB_POOL_TIMEOUT_SECS",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """No settings variables from the test run or the developer's shell; fresh caches."""
    for name in (*_DAEMON_VARS, "ENVIRONMENT", "HOST", "PORT", "MODEL"):
        monkeypatch.delenv(name, raising=False)
    for name in ("REALTIME_HOST", "REALTIME_PORT", "REALTIME_MODEL"):
        monkeypatch.delenv(name, raising=False)
    for name in _DATABASE_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://db.example.test/speech")
    for name in (*_DIR_VARS, *_PROXY_VARS):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    get_realtime_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()
    get_realtime_settings.cache_clear()


# --- defaults ------------------------------------------------------------------


def test_idle_exit_setting(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("IDLE_EXIT_AFTER_SECS", "900")
    assert DaemonSettings().idle_exit_after_secs == 900
    clean_env.setenv("IDLE_EXIT_AFTER_SECS", "-1")
    with pytest.raises(ConfigurationError):
        DaemonSettings()


def test_daemon_defaults(clean_env: pytest.MonkeyPatch) -> None:
    s = DaemonSettings()
    assert (s.device, s.compute_type, s.diarize_device) == ("cuda", "float16", None)
    assert s.models_read_only is True, "workers only read MODELS_DIR"
    assert s.models_overlay_dir is None
    assert s.model_idle_unload_secs == 0.0
    assert s.idle_exit_after_secs == 0.0, "a worker never exits for idleness unless asked"
    assert (s.worker_memory_budget_mb, s.worker_gpu_memory_budget_mb, s.warm_model_ids(), s.aligners_kept) == (
        0,
        0,
        (),
        2,
    )
    assert (s.claim_affinity_max_skip_secs, s.claim_affinity_window) == (120, 32)
    assert s.migrate_on_start is True
    assert (s.pools(), s.job_lease_secs, s.job_heartbeat_secs, s.job_sweep_secs) == (("inference", "media"), 90, 30, 15)
    assert s.max_lease_losses == 3
    assert not hasattr(s, "max_file_retries"), "the API fixes a job's attempts at submit"
    assert (s.retry_backoff_secs, s.retry_backoff_max_secs, s.retry_backoff_jitter) == (60, 1800, 0.2)
    assert (s.worker_shutdown_grace_secs, s.queue_listen, s.queue_poll_secs) == (30, None, 5)
    assert (s.listens(), s.database_pooler) == (True, "none")
    assert s.worker_pool_options() == {"pool_size": 2, "max_overflow": 4, "pool_timeout": 10.0}
    assert (s.hf_token, s.whisper_threads, s.torch_num_threads, s.gigaam_batch_size) == (None, 8, None, None)
    assert s.environment == "production"
    assert s.database_password.get_secret_value() == "" and s.database_user is None


@pytest.mark.parametrize("variable", ["API_KEY", "WEB_UI_ENABLED", "MACHINE_CONTROL_ENABLED", "SAMPLES_DIR"])
def test_removed_settings_are_not_read(clean_env: pytest.MonkeyPatch, variable: str) -> None:
    clean_env.setenv(variable, "1")
    for cls in _ALL_CLASSES:
        assert variable not in {f.alias for f in cls.model_fields.values()}
        assert not any(variable.lower() == name for name in cls.model_fields)


# --- names -----------------------------------------------------------------------


def test_settings_are_found_by_variable_name_only(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("HOST", "192.0.2.10")
    clean_env.setenv("PORT", "9999")
    clean_env.setenv("MODEL", "whisper-large-v3")
    s = RealtimeSettings()
    assert (s.host, s.port, s.model) == ("0.0.0.0", 8000, "gigaam-v4-ctc")

    clean_env.setenv("REALTIME_HOST", "127.0.0.1")
    clean_env.setenv("REALTIME_PORT", "8100")
    clean_env.setenv("REALTIME_MODEL", "whisper-large-v3")
    s = RealtimeSettings()
    assert (s.host, s.port, s.model) == ("127.0.0.1", 8100, "whisper-large-v3")


def test_field_names_are_not_accepted_as_arguments(clean_env: pytest.MonkeyPatch) -> None:
    assert RealtimeSettings(port=9999).port == 8000
    assert RealtimeSettings(REALTIME_PORT=9999).port == 9999


# --- empty values ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("cls", "variable", "attribute", "default"),
    [
        (DatabaseSettings, "DATABASE_POOLER", "database_pooler", "none"),
        (DatabaseSettings, "DATABASE_USER", "database_user", None),
        (DatabaseSettings, "MIGRATION_DATABASE_URL", "migration_database_url_value", None),
        (Settings, "MAX_UPLOAD_BYTES", "max_upload_bytes", 2 * 1024**3),
        (RealtimeSettings, "REALTIME_PORT", "port", 8000),
        (RealtimeSettings, "RECOGNIZE_MAX_SECONDS", "max_seconds", 45.0),
        (EngineSettings, "TORCH_NUM_THREADS", "torch_num_threads", None),
        (EngineSettings, "WHISPER_THREADS", "whisper_threads", 8),
        (DaemonSettings, "MODELS_READ_ONLY", "models_read_only", True),
        (DaemonSettings, "JOB_LEASE_SECS", "job_lease_secs", 90),
    ],
)
def test_an_empty_variable_counts_as_unset(clean_env, cls, variable, attribute, default) -> None:
    clean_env.setenv(variable, "")
    assert getattr(cls(), attribute) == default


def test_every_class_ignores_empty_variables() -> None:
    assert all(cls.model_config.get("env_ignore_empty") is True for cls in _ALL_CLASSES)


# --- flags -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0", False),
        ("false", False),
        ("FALSE", False),
        ("no", False),
        ("off", False),
        (" Off ", False),
        ("1", True),
        ("true", True),
        ("yes", True),
        ("on", True),
        ("anything", True),
    ],
)
def test_daemon_flags_are_true_unless_0_false_no_off(clean_env, raw: str, expected: bool) -> None:
    clean_env.setenv("MODELS_READ_ONLY", raw)
    clean_env.setenv("MIGRATE_ON_START", raw)
    s = DaemonSettings()
    assert (s.models_read_only, s.migrate_on_start) == (expected, expected)


def test_routing_rules_are_yaml(clean_env) -> None:
    clean_env.setenv("ROUTING_RULES", "[{language: th, tier: accurate, use: whisper-th-large-v3-combined}, {use: x}]")
    rules = Settings().routing_rules
    assert rules[0].language == ("th",) and rules[0].tier == "accurate"
    assert rules[0].use == "whisper-th-large-v3-combined"
    assert (rules[1].language, rules[1].tier) == (None, None)


@pytest.mark.parametrize(
    "raw", ["{use: x}", "[{language: th}]", "[{use: x, speakers: 2}]", "[{use: x, tier: best}]", "[unclosed"]
)
def test_invalid_routing_rules_are_refused(clean_env, raw: str) -> None:
    clean_env.setenv("ROUTING_RULES", raw)
    with pytest.raises(ConfigurationError):
        Settings()


# --- database password rule --------------------------------------------------------


def _local_profile_passwords() -> list[str]:
    """Every default password of deploy/local."""
    text = (Path(__file__).parents[1] / "deploy" / "local" / "compose.yml").read_text()
    return sorted(set(re.findall(r"PASSWORD\w*:-([^}]+)\}", text)))


@pytest.mark.parametrize("password", [None, "", *_local_profile_passwords()])
@pytest.mark.parametrize("cls", [DatabaseSettings, Settings, DaemonSettings, HousekeeperSettings, RealtimeSettings])
def test_outside_development_a_real_password_is_required(clean_env, cls, password: str | None) -> None:
    clean_env.setenv("ENVIRONMENT", "production")
    if password is not None:
        clean_env.setenv("DATABASE_PASSWORD", password)
    with pytest.raises(ConfigurationError, match="DATABASE_PASSWORD"):
        cls().require_database_password()


@pytest.mark.parametrize("password", ["a-real-secret", "dev-api-password-7Qx", "my-dev-api-password"])
def test_a_real_password_is_accepted(clean_env: pytest.MonkeyPatch, password: str) -> None:
    clean_env.setenv("ENVIRONMENT", "production")
    clean_env.setenv("DATABASE_PASSWORD", password)
    DatabaseSettings().require_database_password()


@pytest.mark.parametrize("password", [None, *_local_profile_passwords()])
def test_development_accepts_the_development_password(clean_env, password: str | None) -> None:
    clean_env.setenv("ENVIRONMENT", "development")
    if password is not None:
        clean_env.setenv("DATABASE_PASSWORD", password)
    DatabaseSettings().require_database_password()


def test_daemon_main_refuses_to_start_without_a_password(clean_env: pytest.MonkeyPatch) -> None:
    from specivo_speech.workers import daemon_main

    clean_env.setenv("ENVIRONMENT", "production")
    with pytest.raises(ConfigurationError, match="DATABASE_PASSWORD"):
        daemon_main.main()


@pytest.mark.parametrize("argv", [["migrate"], ["migrate", "--status"], ["keys", "list"], ["realtime"]])
def test_commands_refuse_to_start_without_a_password(clean_env, capsys, argv: list[str]) -> None:
    from specivo_speech.cli.main import main

    clean_env.setenv("ENVIRONMENT", "production")
    assert main(argv) == 2
    assert "DATABASE_PASSWORD" in capsys.readouterr().err


def test_api_command_refuses_to_start_without_a_password(clean_env, capsys, monkeypatch) -> None:
    import uvicorn

    from specivo_speech.cli.main import main

    started: list[str] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: started.append("run"))
    clean_env.setenv("ENVIRONMENT", "production")
    assert main(["api"]) == 2
    assert started == []
    assert "DATABASE_PASSWORD" in capsys.readouterr().err


# --- invalid values: a configuration error, exit code 2 ---------------------------


def test_an_invalid_value_is_a_configuration_error_naming_the_variable(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DATABASE_POOLER", "not-a-pooler-s3cr3t")
    clean_env.setenv("MEDIA_MAX_STREAMS", "0")
    with pytest.raises(ConfigurationError) as caught:
        DaemonSettings()
    message = str(caught.value)
    assert message.startswith("invalid settings (environment or .env):")
    assert "DATABASE_POOLER:" in message and "MEDIA_MAX_STREAMS:" in message
    assert "s3cr3t" not in message, "values are never shown (one may be a secret)"


def test_a_secret_is_not_kept_in_the_error_chain(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("SPEECH_SECRET_KEY", "shortS3CRETvalue")
    with pytest.raises(ConfigurationError, match="SPEECH_SECRET_KEY") as caught:
        Settings()
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert "shortS3CRETvalue" not in str(caught.value)


def test_tenants_set_reports_an_invalid_retention_setting(clean_env: pytest.MonkeyPatch) -> None:
    from specivo_speech.cli import keys

    clean_env.setenv("RETENTION_TRANSCRIPT_DAYS", "abc")
    with pytest.raises(ConfigurationError, match="RETENTION_TRANSCRIPT_DAYS"):
        keys._retention_values({"transcript_days": "5"})


def test_a_validator_message_is_not_repeated_after_the_variable(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("WORKER_POOLS", "Not A Pool")
    with pytest.raises(ConfigurationError) as caught:
        DaemonSettings()
    assert "WORKER_POOLS: WORKER_POOLS" not in str(caught.value)
    assert "\n  WORKER_POOLS: " in str(caught.value)


def test_a_value_the_source_cannot_parse_is_a_configuration_error(clean_env: pytest.MonkeyPatch) -> None:
    from specivo_speech.core import settings as module
    from specivo_speech.core.settings_base import SettingsBase

    class WithList(SettingsBase):
        model_config = module._COMMON
        numbers: list[int] = Field(default_factory=list, alias="SPEECH_TEST_NUMBERS")

    clean_env.setenv("SPEECH_TEST_NUMBERS", "[1,")
    with pytest.raises(ConfigurationError, match="SPEECH_TEST_NUMBERS|numbers"):
        WithList()


# Every command loads its settings first: DATABASE_POOLER is read by every command but
# `models`, WHISPER_THREADS by `models` (and the daemon). Nothing may start: the servers
# and the daemon would block the test.
@pytest.mark.parametrize(
    "argv",
    [
        ["api"],
        ["daemon"],
        ["realtime"],
        ["housekeeper"],
        ["migrate"],
        ["migrate", "--status"],
        ["tenants", "list"],
        ["keys", "list"],
        ["models", "list"],
        ["models", "install", "whisper-base", "--device", "cpu"],
    ],
)
def test_every_command_ends_an_invalid_value_with_exit_2(clean_env, capsys, monkeypatch, argv: list[str]) -> None:
    import uvicorn

    from specivo_speech.cli.main import main

    started: list[str] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: started.append("run"))
    clean_env.setenv("ENVIRONMENT", "development")
    clean_env.setenv("DATABASE_POOLER", "five-four-three-two")
    clean_env.setenv("WHISPER_THREADS", "many")
    assert main(argv) == 2
    err = capsys.readouterr().err
    assert err.startswith("specivo-speech: invalid settings (environment or .env):")
    assert "DATABASE_POOLER" in err or "WHISPER_THREADS" in err
    assert "Traceback" not in err
    assert started == []


def test_the_process_exits_2_without_a_traceback(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import subprocess
    import sys

    env = {**os.environ, "ENVIRONMENT": "development", "DATABASE_POOLER": "five-four-three-two"}
    done = subprocess.run(
        [sys.executable, "-m", "specivo_speech.cli.main", "migrate", "--status"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 2, done.stderr
    assert "DATABASE_POOLER" in done.stderr and "Traceback" not in done.stderr


# --- .env ----------------------------------------------------------------------------


def test_env_file_is_read_when_given(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("DATABASE_PASSWORD=from-file\nDEVICE=cpu\nJOB_LEASE_SECS=\nREALTIME_PORT=8200\n")
    daemon = DaemonSettings(_env_file=env_file)
    assert (daemon.database_password.get_secret_value(), daemon.device, daemon.job_lease_secs) == (
        "from-file",
        "cpu",
        90,
    )
    assert RealtimeSettings(_env_file=env_file).port == 8200


def test_environment_variables_win_over_the_env_file(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("DEVICE=cpu\n")
    clean_env.setenv("DEVICE", "cuda")
    assert DaemonSettings(_env_file=env_file).device == "cuda"


def test_tests_never_read_a_dotenv_in_the_working_directory(clean_env, tmp_path, monkeypatch) -> None:
    (tmp_path / ".env").write_text("DEVICE=cpu\nMAX_UPLOAD_BYTES=1024\n")
    monkeypatch.chdir(tmp_path)
    assert DaemonSettings().device == "cuda"
    assert Settings().max_upload_bytes == 2 * 1024**3


# --- secrets ---------------------------------------------------------------------------

# A password with every character that breaks a hand-built URL or libpq string.
_AWKWARD_PASSWORD = "p ss@w/rd:50%x"
_TOKEN = "hf_synthetic-token-for-tests"


@pytest.mark.parametrize("cls", _ALL_CLASSES)
def test_repr_and_str_never_show_a_secret(clean_env: pytest.MonkeyPatch, cls) -> None:
    clean_env.setenv("DATABASE_PASSWORD", _AWKWARD_PASSWORD)
    clean_env.setenv("HF_TOKEN", _TOKEN)
    settings = cls()
    for shown in (repr(settings), str(settings)):
        assert _AWKWARD_PASSWORD not in shown
        assert _TOKEN not in shown
        assert "postgresql" not in shown  # no connection string among the fields


def test_secret_values_stay_readable(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DATABASE_PASSWORD", _AWKWARD_PASSWORD)
    clean_env.setenv("HF_TOKEN", _TOKEN)
    settings = DaemonSettings()
    assert settings.database_password.get_secret_value() == _AWKWARD_PASSWORD
    assert settings.hf_token_value() == _TOKEN


def test_hf_token_unset_is_none(clean_env: pytest.MonkeyPatch) -> None:
    assert EngineSettings().hf_token_value() is None


@pytest.mark.parametrize("url", ["http://hub.example.test", "ftp://hub.example.test", "hub.example.test"])
def test_the_hub_the_token_goes_to_is_https(clean_env: pytest.MonkeyPatch, url: str) -> None:
    clean_env.setenv("HF_ENDPOINT", url)
    with pytest.raises(ConfigurationError, match="an https URL"):
        EngineSettings()


def test_a_local_hub_mirror_may_be_http(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("HF_ENDPOINT", "http://localhost:8080/")
    assert EngineSettings().hf_endpoint == "http://localhost:8080"


# --- connection parameters ---------------------------------------------------------------


def test_database_url_keeps_every_part_intact(clean_env: pytest.MonkeyPatch) -> None:
    from sqlalchemy import make_url

    clean_env.setenv("DATABASE_PASSWORD", _AWKWARD_PASSWORD)
    clean_env.setenv("DATABASE_USER", "speech user")
    clean_env.setenv("DATABASE_URL", "postgres://db.example.test:6543/speech%2Fdb?sslmode=verify-full")
    url = Settings().database_url
    parsed = make_url(url.render_as_string(hide_password=False))
    for candidate in (url, parsed):
        assert candidate.drivername == "postgresql+psycopg"
        assert (candidate.username, candidate.password) == ("speech user", _AWKWARD_PASSWORD)
        assert (candidate.host, candidate.port, candidate.database) == ("db.example.test", 6543, "speech/db")
        assert dict(candidate.query) == {"sslmode": "verify-full"}
    assert _AWKWARD_PASSWORD not in str(url) and _AWKWARD_PASSWORD not in repr(url)


def test_psycopg_params_are_gone() -> None:
    """One driver, one URL: no separate keyword arguments for a second driver."""
    assert not hasattr(DatabaseSettings, "psycopg_params")


# --- blob store ----------------------------------------------------------------------------


def test_api_daemon_and_housekeeper_read_the_same_blob_variables(clean_env: pytest.MonkeyPatch) -> None:
    for settings in (Settings(), DaemonSettings(), HousekeeperSettings()):
        assert (settings.blob_store, settings.blob_local_dir) == ("local", "/data/blobs")
    clean_env.setenv("BLOB_LOCAL_DIR", "/srv/speech/blobs")
    for settings in (Settings(), DaemonSettings(), HousekeeperSettings()):
        assert settings.blob_local_dir == "/srv/speech/blobs"


def test_only_the_housekeeper_reads_the_blob_sweep(clean_env: pytest.MonkeyPatch) -> None:
    settings = HousekeeperSettings()
    assert (settings.blob_sweep_secs, settings.blob_orphan_grace_secs, settings.blob_sweep_batch) == (3600, 86400, 1000)
    assert settings.blob_sweep_max_secs == 300
    for other in (Settings(), DaemonSettings()):
        assert not hasattr(other, "blob_sweep_secs") and not hasattr(other, "blob_orphan_grace_secs")


def test_api_blob_io_settings(clean_env: pytest.MonkeyPatch) -> None:
    settings = Settings()
    assert (settings.max_concurrent_uploads, settings.blob_io_threads) == (8, 16)
    clean_env.setenv("MAX_CONCURRENT_UPLOADS", "0")
    with pytest.raises(ConfigurationError, match="MAX_CONCURRENT_UPLOADS"):
        Settings()


def test_the_scratch_base(clean_env: pytest.MonkeyPatch) -> None:
    import tempfile

    assert DaemonSettings().scratch_base().startswith(tempfile.gettempdir())
    clean_env.setenv("SCRATCH_DIR", "/srv/speech/scratch")
    clean_env.setenv("BLOB_STORE", "s3")
    clean_env.setenv("S3_BUCKET", "speech-blobs")
    settings = DaemonSettings()
    assert settings.scratch_base() == "/srv/speech/scratch"


def test_the_old_directory_variables_are_not_read(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("UPLOADS_DIR", "/srv/old/uploads")
    clean_env.setenv("TRANSCRIPTS_DIR", "/srv/old/transcripts")
    assert Settings().blob_local_dir == "/data/blobs"
    assert not hasattr(Settings(), "uploads_dir")


def test_s3_settings(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("BLOB_STORE", "s3")
    clean_env.setenv("S3_BUCKET", "speech-blobs")
    clean_env.setenv("S3_ENDPOINT_URL", "https://s3.example.test")
    clean_env.setenv("S3_ACCESS_KEY_ID", "example-key-id")
    clean_env.setenv("S3_SECRET_ACCESS_KEY", "example-secret-value")
    clean_env.setenv("S3_KEY_PREFIX", "speech/")
    settings = BlobSettings()
    assert settings.s3_addressing_style == "path" and settings.s3_part_size_mb == 16
    assert settings.s3_secret_access_key is not None
    assert settings.s3_secret_access_key.get_secret_value() == "example-secret-value"
    assert "example-secret-value" not in repr(settings) and "example-key-id" not in repr(settings)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"BLOB_STORE": "s3"}, "S3_BUCKET"),
        ({"BLOB_STORE": "s3", "S3_BUCKET": "b", "S3_ACCESS_KEY_ID": "k"}, "S3_SECRET_ACCESS_KEY"),
        ({"S3_KEY_PREFIX": "speech"}, "S3_KEY_PREFIX"),
        ({"S3_KEY_PREFIX": "../speech/"}, "S3_KEY_PREFIX"),
        ({"S3_PART_SIZE_MB": "4"}, "S3_PART_SIZE_MB"),
        ({"BLOB_STORE": "nfs"}, "BLOB_STORE"),
    ],
)
def test_bad_blob_settings_are_refused(clean_env: pytest.MonkeyPatch, env: dict[str, str], message: str) -> None:
    for name, value in env.items():
        clean_env.setenv(name, value)
    with pytest.raises(ConfigurationError, match=message):
        BlobSettings()


@pytest.mark.parametrize(
    ("name", "value"),
    [("BLOB_ORPHAN_GRACE_SECS", "3599"), ("BLOB_SWEEP_MAX_SECS", "0"), ("BLOB_SWEEP_BATCH", "0")],
)
def test_bad_blob_sweep_settings_are_refused(clean_env: pytest.MonkeyPatch, name: str, value: str) -> None:
    clean_env.setenv(name, value)
    with pytest.raises(ConfigurationError, match=name):
        BlobSweepSettings()


# --- settings a process does not use: the daemons ignore the housekeeper's ---------------------

# An invalid value of each setting the housekeeper (and partly the API) reads but no daemon
# does: the webhook secret key, the egress rules, webhook delivery, the blob sweep.
# (WEBHOOK_ALLOW_HTTP_LOOPBACK and WEBHOOK_DELIVERY_ENABLED are flags: every value is valid.)
_HOUSEKEEPER_ONLY_INVALID = {
    "SPEECH_SECRET_KEY": "too-short",
    "EGRESS_ALLOW_CIDRS": "not-a-network",
    "EGRESS_TENANT_DEFAULT": "everything",
    "WEBHOOK_FILE_EXPIRING_HOURS": "-1",
    "WEBHOOK_TIMEOUT_SECS": "0",
    "WEBHOOK_RETRY_SCHEDULE": "soon",
    "WEBHOOK_CONCURRENCY": "0",
    "WEBHOOK_MAX_IN_FLIGHT_PER_ENDPOINT": "0",
    "WEBHOOK_POLL_SECS": "0",
    "WEBHOOK_DISABLE_AFTER_DAYS": "0",
    "WEBHOOK_DELIVERIES_KEEP_DAYS": "0",
    "BLOB_SWEEP_SECS": "-1",
    "BLOB_ORPHAN_GRACE_SECS": "60",
    "BLOB_SWEEP_BATCH": "0",
    "BLOB_SWEEP_MAX_SECS": "0",
    "URL_FETCH_PREFIXES": "ftp://media.example.com/in/",
    "URL_FETCH_TENANT_DEFAULT": "everything",
    "URL_FETCH_MAX_ATTEMPTS": "0",
    "URL_FETCH_TIMEOUT_SECS": "0",
    "URL_FETCH_ALLOW_CIDRS": "not-a-network",
    "URL_FETCH_MAX_AGE_SECS": "60",
}


# The API's own: the job settings (it plans a job and fixes its attempts) and the limits of
# webhook endpoints.
_API_ONLY_INVALID = {
    "ROUTING_RULES": "[unclosed",
    "MAX_FILE_RETRIES": "-1",
    "WEBHOOK_MAX_ENDPOINTS_PER_TENANT": "0",
    "WEBHOOK_SENDS_PER_MINUTE": "-1",
}
# Delivery: the housekeeper's alone.
_DELIVERY_INVALID = {k: v for k, v in _HOUSEKEEPER_ONLY_INVALID.items() if k.startswith("WEBHOOK_")}


@pytest.mark.parametrize(("name", "value"), sorted({**_HOUSEKEEPER_ONLY_INVALID, **_API_ONLY_INVALID}.items()))
def test_a_daemon_starts_with_an_invalid_setting_it_does_not_read(
    clean_env: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """A daemon neither reads nor checks the webhook, egress, blob sweep and job routing
    settings (since 0.3.0), so a value only the housekeeper or the API would refuse does not
    stop it."""
    from specivo_speech.cli import doctor
    from specivo_speech.core.settings import load_daemon_settings

    clean_env.setenv(name, value)
    settings = load_daemon_settings()
    assert settings.job_lease_secs == 90
    assert not hasattr(settings, name.lower()), f"{name} is not a daemon setting"
    assert isinstance(doctor._settings("media"), DaemonSettings)


@pytest.mark.parametrize(("name", "value"), sorted(_HOUSEKEEPER_ONLY_INVALID.items()))
def test_the_housekeeper_refuses_an_invalid_value(clean_env: pytest.MonkeyPatch, name: str, value: str) -> None:
    clean_env.setenv(name, value)
    with pytest.raises(ConfigurationError, match=name):
        HousekeeperSettings()


@pytest.mark.parametrize(
    ("name", "value"),
    sorted({**_API_ONLY_INVALID, "SPEECH_SECRET_KEY": "too-short", "EGRESS_ALLOW_CIDRS": "not-a-network"}.items()),
)
def test_the_api_refuses_an_invalid_value(clean_env: pytest.MonkeyPatch, name: str, value: str) -> None:
    clean_env.setenv(name, value)
    with pytest.raises(ConfigurationError, match=name):
        Settings()


def test_webhook_delivery_is_checked_by_the_housekeeper_alone(clean_env: pytest.MonkeyPatch) -> None:
    assert len(_DELIVERY_INVALID) == 8
    for name, value in _DELIVERY_INVALID.items():
        clean_env.setenv(name, value)
        assert not hasattr(Settings(), name.lower()), name


def test_the_housekeeper_ignores_the_apis_webhook_limits(clean_env: pytest.MonkeyPatch) -> None:
    for name, value in _API_ONLY_INVALID.items():
        clean_env.setenv(name, value)
        assert not hasattr(HousekeeperSettings(), name.lower()), name


# --- the realtime worker: the database and the limits of a key, nothing else of the API's -----

_NOT_REALTIME_INVALID = {
    **_HOUSEKEEPER_ONLY_INVALID,
    **_API_ONLY_INVALID,
    "RETENTION_JOB_DAYS": "-1",
    "BLOB_STORE": "tape",
    "API_DB_POOL_SIZE": "0",
    "INFERENCE_POOLS": "No Pool",
    "TENANT_MAX_QUEUED_JOBS": "-1",
    "IDEMPOTENCY_TTL_SECS": "1",
}


@pytest.mark.parametrize(("name", "value"), sorted(_NOT_REALTIME_INVALID.items()))
def test_the_realtime_worker_starts_with_an_invalid_setting_it_does_not_read(
    clean_env: pytest.MonkeyPatch, name: str, value: str
) -> None:
    from specivo_speech.cli import doctor

    clean_env.setenv(name, value)
    assert not hasattr(RealtimeSettings(), name.lower())
    assert isinstance(doctor._settings("realtime"), RealtimeSettings)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DATABASE_URL", "mysql://db.example.test/speech"),
        ("DATABASE_POOLER", "sometimes"),
        ("MIGRATE_ON_START", "perhaps"),
        ("TENANT_REQUESTS_PER_MINUTE", "-1"),
        ("TENANT_RECOGNIZE_SECONDS_PER_DAY", "-1"),
        ("AUTH_FAILURES_PER_MINUTE", "-1"),
        ("AUTH_FAILURE_BURST", "0"),
        ("REALTIME_DB_POOL_SIZE", "0"),
        ("MEDIA_SANDBOX", "maybe"),
    ],
)
def test_the_realtime_worker_refuses_a_bad_value_it_uses(clean_env: pytest.MonkeyPatch, name: str, value: str) -> None:
    clean_env.setenv(name, value)
    with pytest.raises(ConfigurationError, match=name):
        RealtimeSettings()


def test_the_daemons_hold_no_webhook_secret(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("SPEECH_SECRET_KEY", "a-valid-key-of-at-least-32-characters-0001")
    assert not hasattr(DaemonSettings(), "speech_secret_key")
    assert "speech_secret_key" not in DaemonSettings.model_fields
    assert HousekeeperSettings().speech_secret_key is not None


# --- reverse proxy -------------------------------------------------------------------------


@pytest.mark.parametrize("cls", [Settings, RealtimeSettings])
def test_proxy_settings_default_to_uvicorn_defaults(clean_env: pytest.MonkeyPatch, cls) -> None:
    s = cls()
    assert (s.root_path, s.proxy_headers, s.forwarded_allow_ips) == ("", True, "127.0.0.1")


def test_both_servers_read_the_same_proxy_variables(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("ROOT_PATH", "/speech")
    clean_env.setenv("PROXY_HEADERS", "false")
    clean_env.setenv("FORWARDED_ALLOW_IPS", "192.0.2.1,198.51.100.0/24")
    for s in (Settings(), RealtimeSettings()):
        assert s.uvicorn_proxy_options() == {
            "root_path": "/speech",
            "proxy_headers": False,
            "forwarded_allow_ips": "192.0.2.1,198.51.100.0/24",
        }


@pytest.mark.parametrize("variable", ["API_ROOT_PATH", "API_PROXY_HEADERS", "API_FORWARDED_ALLOW_IPS"])
def test_prefixed_proxy_names_are_not_read(clean_env: pytest.MonkeyPatch, variable: str) -> None:
    clean_env.setenv(variable, "0")
    defaults = {"root_path": "", "proxy_headers": True, "forwarded_allow_ips": "127.0.0.1"}
    assert Settings().uvicorn_proxy_options() == defaults


# --- the queue -----------------------------------------------------------------------


def test_worker_pools_are_a_clean_list(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("WORKER_POOLS", " media, inference ,media")
    assert DaemonSettings().pools() == ("media", "inference")


@pytest.mark.parametrize("pools", [",", "GPU", "media-1", "a" * 41, "inference;drop"])
def test_bad_pool_names_are_refused(clean_env: pytest.MonkeyPatch, pools: str) -> None:
    clean_env.setenv("WORKER_POOLS", pools)
    with pytest.raises(ConfigurationError, match="WORKER_POOLS"):
        DaemonSettings()


def test_the_heartbeat_fits_twice_into_the_lease(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("JOB_LEASE_SECS", "40")
    clean_env.setenv("JOB_HEARTBEAT_SECS", "21")
    with pytest.raises(ConfigurationError, match="JOB_HEARTBEAT_SECS"):
        DaemonSettings()
    clean_env.setenv("JOB_HEARTBEAT_SECS", "20")
    assert DaemonSettings().job_heartbeat_secs == 20


def test_queue_listen_can_be_turned_off(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("QUEUE_LISTEN", "false")
    assert DaemonSettings().listens() is False


@pytest.mark.parametrize(
    ("pooler", "listen", "expected"),
    [
        ("none", None, True),
        ("session", None, True),
        ("transaction", None, False),
        ("transaction", "false", False),
        ("none", "false", False),
        ("session", "true", True),
    ],
)
def test_queue_listen_follows_the_pooler(clean_env, pooler: str, listen: str | None, expected: bool) -> None:
    clean_env.setenv("DATABASE_POOLER", pooler)
    if listen is not None:
        clean_env.setenv("QUEUE_LISTEN", listen)
    assert DaemonSettings().listens() is expected


def test_queue_listen_true_behind_a_transaction_pooler_is_refused(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DATABASE_POOLER", "transaction")
    clean_env.setenv("QUEUE_LISTEN", "true")
    with pytest.raises(ConfigurationError, match="QUEUE_LISTEN=true cannot work with DATABASE_POOLER=transaction"):
        DaemonSettings()


def test_media_limits_have_safe_defaults_and_bounds(clean_env: pytest.MonkeyPatch) -> None:
    s = DaemonSettings()
    assert (s.media_max_duration_secs, s.media_max_streams, s.media_probe_timeout_secs) == (21600, 16, 30)
    assert (s.media_tool_memory_mb, s.media_threads) == (1024, 2)
    clean_env.setenv("MEDIA_MAX_STREAMS", "0")
    with pytest.raises(ConfigurationError, match="MEDIA_MAX_STREAMS"):
        DaemonSettings()


@pytest.mark.parametrize("value", ["0", "-1", "257"])
def test_gigaam_batch_size_is_1_to_256(clean_env, value: str) -> None:
    clean_env.setenv("GIGAAM_BATCH_SIZE", value)
    with pytest.raises(ConfigurationError, match="GIGAAM_BATCH_SIZE"):
        EngineSettings()
