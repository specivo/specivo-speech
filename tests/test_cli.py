"""The specivo-speech command: dispatch, help and errors."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from specivo_speech.cli import main as cli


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
