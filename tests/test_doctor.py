"""``specivo-speech doctor``: each check's pass and fail paths, and the exit codes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from specivo_speech.cli import doctor as cli
from specivo_speech.doctor import Result, Status, config, database, host, media

PASS, WARN, FAIL, SKIP = Status.PASS, Status.WARN, Status.FAIL, Status.SKIP


@pytest.mark.parametrize(
    ("proxy", "value", "status"),
    [
        (False, "*", PASS),
        (True, "*", FAIL),
        (True, "127.0.0.1, 0.0.0.0/0", FAIL),
        (True, "::/0", FAIL),
        (True, "203.0.113.0/24", PASS),  # documentation range: not global
        (True, "0.0.0.0/1", FAIL),  # half of the IPv4 space
        (True, "128.0.0.0/1,10.0.0.0/8", FAIL),
        (True, "2000::/8", WARN),  # public, though not that wide
        (True, "not-an-address", WARN),
        (True, "127.0.0.1", PASS),
        (True, "10.0.0.0/8,172.16.0.0/12", PASS),
    ],
)
def test_forwarded_allow_ips(proxy: bool, value: str, status: Status) -> None:
    assert config.forwarded_allow_ips(proxy, value).status is status


@pytest.mark.parametrize(
    ("cidrs", "status"), [((), PASS), (("10.1.0.0/16",), WARN), (("0.0.0.0/0",), FAIL), (("::/0",), FAIL)]
)
def test_egress_allow_cidrs(cidrs, status: Status) -> None:
    assert config.egress_allow_cidrs(cidrs).status is status


def test_the_other_settings_checks() -> None:
    assert config.environment("development").status is WARN
    assert config.environment("production").status is PASS
    assert config.secret_key(False).status is WARN and config.secret_key(True).status is PASS
    assert config.api_docs(True).status is WARN and config.api_docs(False).status is PASS
    assert config.migrate_on_start(False, False).status is PASS
    assert config.migrate_on_start(True, False).status is FAIL
    assert config.migrate_on_start(True, True).status is WARN


def _status_file(tmp_path: Path, **fields: str) -> dict[str, str]:
    (tmp_path / "self").mkdir(exist_ok=True)
    (tmp_path / "self" / "status").write_text("".join(f"{k}:\t{v}\n" for k, v in fields.items()))
    return host.status_fields(tmp_path)


def test_the_process_checks(tmp_path: Path) -> None:
    assert host.user(0).status is FAIL and host.user(10005).status is PASS
    hardened = _status_file(tmp_path, NoNewPrivs="1", CapEff="0" * 16, CapBnd="0" * 16, Seccomp="2")
    assert [c(hardened).status for c in (host.no_new_privs, host.capabilities, host.seccomp_profile)] == [PASS] * 3
    loose = _status_file(tmp_path, NoNewPrivs="0", CapEff="0" * 16, CapBnd="00000000a80425fb", Seccomp="0")
    assert [c(loose).status for c in (host.no_new_privs, host.capabilities, host.seccomp_profile)] == [WARN] * 3
    root_like = _status_file(tmp_path, CapEff="00000000a80425fb", CapBnd="00000000a80425fb")
    assert host.capabilities(root_like).status is FAIL
    assert [c({}).status for c in (host.no_new_privs, host.capabilities, host.seccomp_profile)] == [SKIP] * 3


def _net(tmp_path: Path, routes: str) -> Path:
    (tmp_path / "net").mkdir(exist_ok=True)
    header = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
    (tmp_path / "net" / "route").write_text(header + routes)
    (tmp_path / "net" / "dev").write_text("Inter-|\n face |\n    lo: 0 0\n  eth0: 0 0\n")
    return tmp_path


def test_network_reach(tmp_path: Path) -> None:
    internal = _net(tmp_path, "eth0\t0010A8C0\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n")
    assert host.network_reach("media", internal).status is PASS
    routed = _net(tmp_path, "eth0\t00000000\t0100A8C0\t0003\t0\t0\t0\t00000000\t0\t0\t0\n")
    result = host.network_reach("media", routed)
    assert result.status is WARN and "eth0" in result.detail
    assert host.network_reach("api", routed).status is PASS
    assert host.network_reach("media", tmp_path / "none").status is SKIP


def test_mounted_sockets(tmp_path: Path) -> None:
    import shutil
    import socket
    import tempfile

    short = Path(tempfile.mkdtemp(prefix="sp", dir="/tmp"))  # AF_UNIX paths are short
    sock_path = short / "s.sock"
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(sock_path))
        (tmp_path / "self").mkdir()
        line = "36 35 98:0 / {} rw - ext3 /dev/root rw\n"
        (tmp_path / "self" / "mountinfo").write_text(line.format("/") + line.format(sock_path))
        assert host.mounted_sockets(tmp_path).status is FAIL
        (tmp_path / "self" / "mountinfo").write_text(line.format("/"))
        assert host.mounted_sockets(tmp_path).status is PASS
    finally:
        server.close()
        shutil.rmtree(short)
    assert host.mounted_sockets(tmp_path / "none").status is SKIP


def test_world_writable(tmp_path: Path) -> None:
    assert host.world_writable(None).status is SKIP
    assert host.world_writable(str(tmp_path / "none")).status is SKIP
    tmp_path.chmod(0o750)
    assert host.world_writable(str(tmp_path)).status is PASS
    tmp_path.chmod(0o777)
    assert host.world_writable(str(tmp_path)).status is FAIL
    tmp_path.chmod(0o700)


def test_the_media_checks(monkeypatch) -> None:
    from specivo_speech.media import sandbox, tool_version

    assert media.sandbox_mode("required").status is PASS
    assert media.sandbox_mode("best_effort").status is WARN
    assert media.sandbox_mode("off").status is FAIL
    monkeypatch.setattr(media, "_LINUX", True)
    assert media.landlock("required", 6).status is PASS
    assert media.landlock("required", 5).status is WARN
    assert media.landlock("required", 3).status is FAIL
    assert media.landlock("best_effort", 0).status is WARN
    monkeypatch.setattr(sandbox, "self_test", lambda: sandbox.SelfTest(False, "refused"))
    assert media.seccomp_filter("required").status is FAIL
    assert media.seccomp_filter("best_effort").status is WARN
    monkeypatch.setattr(sandbox, "self_test", lambda: sandbox.SelfTest(True, "ok"))
    assert media.seccomp_filter("required").status is PASS
    for version, status in (((7, 1), PASS), ((8, 0), PASS), ((6, 1), WARN), (None, WARN)):
        monkeypatch.setattr(tool_version, "ffmpeg_version", lambda v=version: v)
        assert media.ffmpeg_version().status is status
    monkeypatch.setattr(tool_version, "ffmpeg_version", lambda: (_ for _ in ()).throw(FileNotFoundError()))
    assert media.ffmpeg_version().status is FAIL
    monkeypatch.setattr(media, "_LINUX", False)
    assert media.landlock("required").status is SKIP and media.landlock("required").strict


def test_the_database_checks_without_a_connection() -> None:
    owner = database.Connected("transcribe", False, True, False)
    assert database.schema("0006_job_trace", "0007_audit_log").status is FAIL
    assert database.schema("0007_audit_log", "0007_audit_log").status is PASS
    assert database.owner(owner).status is PASS
    assert database.owner(database.Connected("x", False, True, True)).status is WARN
    assert database.unreachable(OSError()).status is FAIL
    assert database.broken(ValueError("x")).status is FAIL


def test_a_broken_database_check_is_named_and_the_rest_still_runs(monkeypatch) -> None:
    from sqlalchemy.exc import OperationalError

    def boom(process: str, s: object) -> list[Result]:
        raise RuntimeError("drift query failed")

    monkeypatch.setattr(cli, "_database_checks", boom)
    [result] = cli.database_checks("api", object())
    assert result.status is FAIL and "drift query failed" in result.detail and "connect" not in result.detail

    def down(process: str, s: object) -> list[Result]:
        raise OperationalError("SELECT 1", {}, Exception("refused"))

    monkeypatch.setattr(cli, "_database_checks", down)
    [result] = cli.database_checks("api", object())
    assert "cannot connect" in result.detail


def test_a_bad_setting_exits_2_without_a_traceback(environ, capsys) -> None:
    environ.setenv("POSTGRES_PORT", "not-a-port")
    assert cli.main(["--process", "api", "--no-database"]) == 2
    assert "error:" in capsys.readouterr().err


def test_the_database_role_checks(db, store_engines) -> None:
    from specivo_speech.store import guard

    with guard.unguarded(), store_engines.connect() as conn:
        me = database.who(conn)
        assert me is not None and me.superuser  # the test database's own user
        assert database.role(conn, "api", me, "speech_").status is FAIL
        owner = database.Connected(me.user, False, True, False)
        assert database.role(conn, "api", owner, "speech_").status is WARN
        other = database.Connected("someone", False, False, False)
        assert database.role(conn, "api", other, "speech_").status is WARN


def test_the_exit_codes() -> None:
    ok, warn, fail = Result("a", PASS, ""), Result("b", WARN, ""), Result("c", FAIL, "")
    strict_skip, skip = Result("d", SKIP, "", strict=True), Result("e", SKIP, "")
    assert cli.exit_code([ok, warn, skip, strict_skip], strict=False) == 0
    assert cli.exit_code([ok, warn], strict=True) == 1
    assert cli.exit_code([ok, strict_skip], strict=True) == 1
    assert cli.exit_code([ok, skip], strict=True) == 0
    assert cli.exit_code([ok, fail], strict=False) == 1


def test_the_command_prints_one_line_per_check_and_no_secret(db, environ, capsys, monkeypatch) -> None:
    from tests.conftest import TEST_PG_PORT

    environ.setenv("POSTGRES_PORT", str(TEST_PG_PORT))
    environ.setenv("POSTGRES_PASSWORD", "devpassword")
    environ.setenv("ENVIRONMENT", "development")
    environ.setenv("FORWARDED_ALLOW_IPS", "*")
    code = cli.main(["--process", "api", "--json"])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    checks = {line["check"]: line["status"] for line in lines}
    assert code == 1 and checks["forwarded_allow_ips"] == "fail" and checks["environment"] == "warn"
    assert {"user", "schema", "db_role", "schema_owner"} <= set(checks)
    assert "devpassword" not in json.dumps(lines)
    with pytest.raises(SystemExit) as exit_info:
        cli.parser().parse_args(["--process", "nope"])
    assert exit_info.value.code == 2
