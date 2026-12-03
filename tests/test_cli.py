"""The specivo-speech command: dispatch, help and errors."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Sequence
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
    assert set(cli.COMMANDS) == {"api", "daemon", "realtime", "migrate", "keys", "fetch-models"}
    assert all(f"  {name}" in cli.USAGE for name in cli.COMMANDS)


@pytest.mark.parametrize(
    "argv",
    [["api", "--port", "8100"], ["daemon"], ["realtime"], ["migrate", "--status"], ["keys", "list"], ["fetch-models"]],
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
    from specivo_speech.store import migrate

    seen: list[list[str] | None] = []
    monkeypatch.setattr(migrate, "main", lambda argv=None: seen.append(argv) or 0)
    assert cli.main(["migrate", "--status"]) == 0
    assert seen == [["--status"]]


# --- per-subcommand parsers ----------------------------------------------------------

_SUBCOMMANDS = ["api", "daemon", "realtime", "migrate", "keys", "fetch-models"]


@pytest.mark.parametrize("argv", [[name, "--help"] for name in _SUBCOMMANDS] + [["keys", "create", "--help"]])
def test_subcommand_help_exits_0_without_a_database(argv: list[str], tmp_path) -> None:
    """In a fresh process with no usable database settings: help never gets that far."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "ENVIRONMENT": "production",  # no password: a process that started would exit 2
        "POSTGRES_HOST": "db.invalid",
    }
    done = subprocess.run(
        [sys.executable, "-m", "specivo_speech", *argv],
        cwd=tmp_path,  # no .env here
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith(f"usage: specivo-speech {' '.join(argv[:-1])}")


@pytest.mark.parametrize(
    "command", [[name] for name in _SUBCOMMANDS if name != "keys"] + [["keys", "list"]], ids=" ".join
)
def test_unknown_arguments_are_refused_with_exit_2(command: list[str], capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    started: list[str] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: started.append("api"))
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


# --- api: uvicorn options -------------------------------------------------------------


def _api_settings(**env: Any) -> Settings:
    return Settings(ENVIRONMENT="development", **env)


def test_api_options_default_to_the_settings() -> None:
    args = cli.api_parser().parse_args([])
    settings = _api_settings(API_ROOT_PATH="/speech", API_PROXY_HEADERS="false", API_FORWARDED_ALLOW_IPS="192.0.2.1")
    assert cli.uvicorn_options(args, settings) == {
        "host": "0.0.0.0",
        "port": 8000,
        "reload": False,
        "access_log": True,
        "root_path": "/speech",
        "proxy_headers": False,
        "forwarded_allow_ips": "192.0.2.1",
    }


def test_api_flags_win_over_the_settings() -> None:
    args = cli.api_parser().parse_args(
        [
            "--root-path",
            "/asr",
            "--proxy-headers",
            "--forwarded-allow-ips",
            "*",
            "--port",
            "8100",
            "--no-access-log",
        ]
    )
    settings = _api_settings(API_ROOT_PATH="/speech", API_PROXY_HEADERS="false")
    options = cli.uvicorn_options(args, settings)
    assert (options["root_path"], options["proxy_headers"], options["forwarded_allow_ips"]) == ("/asr", True, "*")
    assert (options["port"], options["access_log"]) == (8100, False)


def test_no_proxy_headers_flag_turns_them_off() -> None:
    args = cli.api_parser().parse_args(["--no-proxy-headers"])
    assert cli.uvicorn_options(args, _api_settings())["proxy_headers"] is False


def test_api_command_passes_the_options_to_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    from specivo_speech.core.settings import get_settings

    seen: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: seen.append((a, k)))
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("API_ROOT_PATH", "/speech")
    monkeypatch.setenv("API_FORWARDED_ALLOW_IPS", "198.51.100.7")
    get_settings.cache_clear()
    try:
        assert cli.main(["api", "--port", "8100"]) == 0
    finally:
        get_settings.cache_clear()
    [(args, kwargs)] = seen
    assert args == ("specivo_speech.api.main:app",)
    assert kwargs["port"] == 8100
    assert (kwargs["root_path"], kwargs["proxy_headers"], kwargs["forwarded_allow_ips"]) == (
        "/speech",
        True,
        "198.51.100.7",
    )
