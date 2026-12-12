"""The specivo-speech command: dispatch, help and errors."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from typing import Any

import pytest

from specivo_speech.cli import main as cli
from specivo_speech.core.settings import Settings


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Replace every subcommand with one that records its arguments."""
    calls: dict[str, list[str]] = {}

    def recorder(name: str):
        def run(argv: Sequence[str]) -> int:
            calls[name] = list(argv)
            return 0

        return run

    monkeypatch.setattr(cli, "COMMANDS", {name: recorder(name) for name in cli.COMMANDS})
    return calls


def test_every_documented_command_exists() -> None:
    assert set(cli.COMMANDS) == {
        "api",
        "daemon",
        "housekeeper",
        "realtime",
        "local",
        "migrate",
        "tenants",
        "keys",
        "models",
        "remote",
        "retention",
        "audit",
        "roles",
        "doctor",
    }
    assert all(f"  {name}" in cli.USAGE for name in cli.COMMANDS)


@pytest.mark.parametrize(
    "argv",
    [
        ["api", "--port", "8100"],
        ["daemon"],
        ["realtime"],
        ["migrate", "--status"],
        ["tenants", "list"],
        ["keys", "list"],
        ["models", "list"],
        ["retention", "backfill", "--dry-run"],
    ],
)
def test_dispatches_to_the_command_with_the_remaining_arguments(recorded, argv: list[str]) -> None:
    assert cli.main(argv) == 0
    assert recorded == {argv[0]: argv[1:]}


def test_returns_the_command_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(cli.COMMANDS, "migrate", lambda argv: 1)
    assert cli.main(["migrate"]) == 1


def test_unknown_command_exits_2(recorded, capsys) -> None:
    assert cli.main(["transcribe"]) == 2
    err = capsys.readouterr().err
    assert "unknown command 'transcribe'" in err and "usage:" in err
    assert recorded == {}


def test_no_arguments_prints_usage_and_exits_2(recorded, capsys) -> None:
    assert cli.main([]) == 2
    assert capsys.readouterr().out.startswith("usage: specivo-speech")
    assert recorded == {}


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_exits_0(capsys, flag: str) -> None:
    assert cli.main([flag]) == 0
    assert "commands:" in capsys.readouterr().out


def test_migrate_dispatch_reaches_the_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo_speech.cli import migrate

    seen: list[list[str] | None] = []
    monkeypatch.setattr(migrate, "main", lambda argv=None: seen.append(argv) or 0)
    assert cli.main(["migrate", "--status"]) == 0
    assert seen == [["--status"]]


# --- per-subcommand parsers ----------------------------------------------------------

_SUBCOMMANDS = [
    "api",
    "daemon",
    "realtime",
    "migrate",
    "tenants",
    "keys",
    "models",
    "remote",
    "retention",
    "audit",
    "roles",
    "doctor",
]

# Libraries of the extras: the base install has none of them. The wrapper makes them
# unimportable, so a subcommand whose --help imports one fails here.
_EXTRAS = ("psycopg", "sqlalchemy", "alembic", "fastapi", "uvicorn", "starlette", "torch", "gigaam", "whisperx")
_BASE_INSTALL = f"""
import sys

class _ExtrasBlocker:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {_EXTRAS!r}:
            raise ModuleNotFoundError(f"not in the base install: {{name}}", name=name)
        return None

sys.meta_path.insert(0, _ExtrasBlocker())
from specivo_speech.cli.main import main
sys.exit(main(sys.argv[1:]))
"""


def _run_base_install(argv: list[str], tmp_path) -> subprocess.CompletedProcess[str]:
    """``specivo-speech ARGV`` in a fresh process without the extras' libraries."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "ENVIRONMENT": "production",  # no password: a process that started would exit 2
        "DATABASE_URL": "postgresql://db.invalid/speech",
    }
    return subprocess.run(
        [sys.executable, "-c", _BASE_INSTALL, *argv],
        cwd=tmp_path,  # no .env here
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize("argv", [[name, "--help"] for name in _SUBCOMMANDS] + [["keys", "create", "--help"]])
def test_subcommand_help_works_on_the_base_install_without_a_database(argv: list[str], tmp_path) -> None:
    done = _run_base_install(argv, tmp_path)
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith(f"usage: specivo-speech {' '.join(argv[:-1])}")


def test_the_base_install_wrapper_blocks_the_extras(tmp_path) -> None:
    """Past --help, the key command needs the server extra: the wrapper must refuse it."""
    done = _run_base_install(["keys", "list"], tmp_path)
    assert done.returncode != 0
    assert "not in the base install:" in done.stderr


_NEEDS_A_SUBCOMMAND = ("keys", "tenants", "models", "remote", "retention", "audit", "roles")


@pytest.mark.parametrize(
    "command",
    [[name] for name in _SUBCOMMANDS if name not in _NEEDS_A_SUBCOMMAND]
    + [["keys", "list"], ["tenants", "list"], ["models", "list"], ["retention", "backfill"], ["remote", "show", "x"]]
    + [["audit", "list"], ["roles", "sql"]],
    ids=" ".join,
)
def test_unknown_arguments_are_refused_with_exit_2(command: list[str], capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    started: list[str] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: started.append("server"))
    with pytest.raises(SystemExit) as exited:
        cli.main([*command, "--no-such-flag"])
    assert exited.value.code == 2
    err = capsys.readouterr().err
    assert f"usage: specivo-speech {command[0]}" in err and "--no-such-flag" in err
    assert started == []


@pytest.mark.parametrize("name", ["daemon", "realtime"])
def test_daemon_and_realtime_take_no_positional_arguments(name: str) -> None:
    with pytest.raises(SystemExit) as exited:
        cli.main([name, "extra"])
    assert exited.value.code == 2


# --- reverse-proxy options of both servers ----------------------------------------------

_PROXY_VARS = ("ROOT_PATH", "PROXY_HEADERS", "FORWARDED_ALLOW_IPS")


def _settings(**env: Any) -> Settings:
    return Settings(ENVIRONMENT="development", **env)


def test_api_options_default_to_the_settings() -> None:
    args = cli.api_parser().parse_args([])
    settings = _settings(ROOT_PATH="/speech", PROXY_HEADERS="false", FORWARDED_ALLOW_IPS="192.0.2.1")
    assert cli.api_options(args, settings) == {
        "host": "0.0.0.0",
        "port": 8000,
        "reload": False,
        "access_log": False,
        "root_path": "/speech",
        "proxy_headers": False,
        "forwarded_allow_ips": "192.0.2.1",
    }


@pytest.mark.parametrize("parser", [cli.api_parser, cli.realtime_parser], ids=["api", "realtime"])
def test_proxy_flags_win_over_the_settings(parser) -> None:
    args = parser().parse_args(["--root-path", "/asr", "--proxy-headers", "--forwarded-allow-ips", "*"])
    settings = _settings(ROOT_PATH="/speech", PROXY_HEADERS="false")
    assert settings.uvicorn_proxy_options(**cli.proxy_overrides(args)) == {
        "root_path": "/asr",
        "proxy_headers": True,
        "forwarded_allow_ips": "*",
    }


@pytest.mark.parametrize("parser", [cli.api_parser, cli.realtime_parser], ids=["api", "realtime"])
def test_no_proxy_headers_flag_turns_them_off(parser) -> None:
    args = parser().parse_args(["--no-proxy-headers"])
    assert _settings().uvicorn_proxy_options(**cli.proxy_overrides(args))["proxy_headers"] is False


def test_api_flags_for_listening_and_logging() -> None:
    options = cli.api_options(cli.api_parser().parse_args(["--port", "8100", "--access-log"]), _settings())
    assert (options["port"], options["access_log"]) == (8100, True)


def test_the_access_log_drops_the_query_string() -> None:
    import logging

    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("192.0.2.7:5000", "GET", "/v1/jobs?client_ref=marker", "1.1", 200),
        None,
    )
    assert cli._NoQueryString().filter(record)
    assert "marker" not in record.getMessage()
    assert "/v1/jobs" in record.getMessage()


@pytest.fixture
def server_runs(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[tuple, dict]]]:
    """Record ``uvicorn.run`` calls; development environment, proxy settings from the test."""
    import uvicorn

    from specivo_speech.core import models_dir
    from specivo_speech.core.settings import get_settings

    seen: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: seen.append((a, k)))
    # The realtime worker prepares the models directory first (tests/test_models_dir.py).
    monkeypatch.setattr(models_dir, "prepare", lambda *a, **k: seen.append((("models_dir.prepare",), {})))
    monkeypatch.setenv("ENVIRONMENT", "development")
    for name in (*_PROXY_VARS, "REALTIME_HOST", "REALTIME_PORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ROOT_PATH", "/speech")
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "198.51.100.7")
    get_settings.cache_clear()
    yield seen
    get_settings.cache_clear()


def test_api_command_passes_the_proxy_options_to_uvicorn(server_runs) -> None:
    assert cli.main(["api", "--port", "8100", "--no-proxy-headers"]) == 0
    [(args, kwargs)] = server_runs
    assert args == ("specivo_speech.api.main:app",)
    assert kwargs["port"] == 8100
    assert (kwargs["root_path"], kwargs["proxy_headers"], kwargs["forwarded_allow_ips"]) == (
        "/speech",
        False,
        "198.51.100.7",
    )


def test_realtime_command_passes_the_proxy_options_to_uvicorn(server_runs) -> None:
    assert cli.main(["realtime", "--root-path", "/recognize"]) == 0
    prepared, (args, kwargs) = server_runs
    assert prepared[0] == ("models_dir.prepare",)
    assert args == ("specivo_speech.realtime.main:app",)
    assert (kwargs["host"], kwargs["port"], kwargs["workers"], kwargs["access_log"]) == ("0.0.0.0", 8000, 1, False)
    assert (kwargs["root_path"], kwargs["proxy_headers"], kwargs["forwarded_allow_ips"]) == (
        "/recognize",
        True,
        "198.51.100.7",
    )
