"""``specivo-speech doctor``: each check's pass and fail paths, and the exit codes."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.cli import doctor as cli
from specivo_speech.doctor import Result, Status, config, database, host, media

# Also run through PgBouncer (make test-pgbouncer).
pytestmark = pytest.mark.pgbouncer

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


@pytest.fixture
def mounted_socket(tmp_path: Path):
    """A listening socket in ``<dir>/run`` (AF_UNIX paths are short), and how to say what is
    mounted: ``mounts(*points, root=<file system of />)`` writes the mountinfo in ``tmp_path``."""
    import shutil
    import socket
    import tempfile

    top = Path(tempfile.mkdtemp(prefix="sp", dir="/tmp"))
    (top / "run").mkdir()
    (tmp_path / "self").mkdir()

    def mounts(*points: object, root: str = "overlay") -> None:
        lines = [f"30 29 0:50 / / rw,relatime master:1 - {root} {root} rw"]
        lines += [f"36 35 98:0 / {point} rw - ext3 /dev/root rw" for point in points]
        (tmp_path / "self" / "mountinfo").write_text("\n".join(lines) + "\n")

    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(top / "run" / "s.sock"))
        yield top, mounts
    finally:
        server.close()
        shutil.rmtree(top)


def _as_user(monkeypatch, uid: int) -> None:
    monkeypatch.setattr(host.os, "geteuid", lambda: uid)


def test_mounted_sockets(tmp_path: Path, monkeypatch, mounted_socket) -> None:
    top, mounts = mounted_socket
    mounts(top / "run" / "s.sock")
    assert host.mounted_sockets(tmp_path).status is FAIL
    mounts()
    assert host.mounted_sockets(tmp_path).status is PASS
    # Inside a mounted directory (/var/run, the host's root), not itself a mount.
    mounts(top)
    (top / "link").symlink_to(top / "run")
    assert host.mounted_sockets(tmp_path).status is PASS  # the process's own socket
    _as_user(monkeypatch, os.geteuid() + 1)
    result = host.mounted_sockets(tmp_path)
    assert result.status is FAIL and "1 mounted directories" in result.detail
    monkeypatch.setattr(host, "_RUNTIME_MOUNTS", (str(top),))
    assert host.mounted_sockets(tmp_path).status is PASS
    assert host.mounted_sockets(tmp_path / "none").status is SKIP


def test_the_nvidia_drivers_sockets_are_no_failure(tmp_path: Path, monkeypatch, mounted_socket) -> None:
    """The NVIDIA container runtime mounts its daemon's socket into every container with a card."""
    top, mounts = mounted_socket
    driver = top / "run" / "s.sock"
    monkeypatch.setattr(host, "_RUNTIME_SOCKETS", frozenset({str(driver)}))
    mounts(driver)
    assert host.mounted_sockets(tmp_path).status is PASS
    (top / "other").symlink_to(driver)  # another path to a socket still counts
    mounts(driver, top / "other")
    assert host.mounted_sockets(tmp_path).status is FAIL


def test_a_plain_hosts_own_sockets_are_no_failure(tmp_path: Path, monkeypatch, mounted_socket) -> None:
    top, mounts = mounted_socket
    _as_user(monkeypatch, os.geteuid() + 1)
    mounts(top, root="ext4")
    result = host.mounted_sockets(tmp_path)
    assert result.status is SKIP and "not in a container" in result.detail
    mounts(top, "/etc/hostname", root="btrfs")  # a container whose root is no overlay
    assert host.mounted_sockets(tmp_path).status is FAIL


def test_a_search_for_sockets_that_stopped_early_says_so(tmp_path: Path, monkeypatch, mounted_socket) -> None:
    top, mounts = mounted_socket
    mounts(top)
    for n in range(5):
        (top / f"file-{n}").touch()
    monkeypatch.setattr(host, "_SOCKET_ENTRIES", 3)
    result = host.mounted_sockets(tmp_path)
    assert result.status is WARN and "among the first 3" in result.detail


def test_roots_own_sockets_count(tmp_path: Path, monkeypatch) -> None:
    """The Docker socket belongs to root, so a process that runs as root may not pass it over."""
    from types import SimpleNamespace

    def entry(uid: int):
        info = SimpleNamespace(st_mode=stat.S_IFSOCK | 0o660, st_uid=uid)
        return SimpleNamespace(stat=lambda follow_symlinks: info)

    _as_user(monkeypatch, 0)
    assert host._is_foreign_socket(entry(0)) and host._is_foreign_socket(entry(10005))
    _as_user(monkeypatch, 10005)
    assert host._is_foreign_socket(entry(0)) and not host._is_foreign_socket(entry(10005))


def test_upload_spool(tmp_path: Path, monkeypatch) -> None:
    assert host.upload_spool(tmp_path, 1).status is PASS
    assert "TMPDIR is not set" in host.upload_spool(None, 1).detail
    result = host.upload_spool(tmp_path, 2**62)
    assert result.status is WARN and "MAX_UPLOAD_BYTES" in result.detail
    result = host.upload_spool(tmp_path / "none", 1)
    assert result.status is FAIL and str(tmp_path) not in result.detail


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


def test_an_inference_worker_is_warned_of_models_too_large_for_it(monkeypatch, environ, tmp_path: Path) -> None:
    from specivo_speech.core.settings import DaemonSettings

    monkeypatch.setattr(
        "specivo_speech.registry.installed.loadable_ids", lambda cat, models_dir, devices: ["whisper-base"]
    )

    def checked(process: str = "daemon", **env: Any) -> list[Result]:
        return cli.model_checks(process, DaemonSettings(DEVICE="cpu", WORKER_MEMORY_BUDGET_MB="2937", **env))

    environ.setenv("MODELS_DIR", str(tmp_path))
    (found,) = checked()
    assert (found.name, found.status) == ("model_budget", WARN)
    assert "whisper-base is installed but does not fit" in found.detail and "WHISPER_BATCH_SIZE" in found.detail
    assert [r.status for r in checked(WHISPER_BATCH_SIZE="4")] == [PASS]
    assert [r.status for r in checked(WARM_MODELS="no-such-model")] == [FAIL]
    (warm,) = checked(WARM_MODELS="whisper-base")
    assert warm.status is FAIL and "does not fit" in warm.detail
    (absent,) = checked(WARM_MODELS="whisper-small")
    assert absent.status is FAIL and "whisper-small cannot be loaded" in absent.detail
    assert [r.status for r in checked("local")] == [WARN]
    environ.setenv("MODELS_DIR", str(tmp_path / "missing"))
    assert [r.status for r in checked()] == [FAIL]
    assert checked("media", WORKER_POOLS="media") == [] == checked(WORKER_POOLS="media")
    assert cli.model_checks("api", object()) == []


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
    assert result.detail == "cannot connect: OperationalError (Exception, sqlalchemy e3q8)"


def test_a_bad_setting_exits_2_without_a_traceback(environ, capsys) -> None:
    environ.setenv("DATABASE_URL", "postgresql://db.example.test:not-a-port/speech")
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


@pytest.mark.parametrize(
    ("process", "pools", "role"),
    [
        ("api", (), "api"),
        ("daemon", ("inference",), "worker"),
        ("daemon", ("inference", "media"), "worker"),
        ("daemon", ("media",), "media"),
        ("media", ("media",), "media"),
        ("media", ("inference", "media"), "worker"),
    ],
)
def test_a_daemons_role_follows_its_pools(process: str, pools: tuple[str, ...], role: str) -> None:
    assert database.role_of(process, pools) == role


def test_the_exit_codes() -> None:
    ok, warn, fail = Result("a", PASS, ""), Result("b", WARN, ""), Result("c", FAIL, "")
    strict_skip, skip = Result("d", SKIP, "", strict=True), Result("e", SKIP, "")
    assert cli.exit_code([ok, warn, skip, strict_skip], strict=False) == 0
    assert cli.exit_code([ok, warn], strict=True) == 1
    assert cli.exit_code([ok, strict_skip], strict=True) == 1
    assert cli.exit_code([ok, skip], strict=True) == 0
    assert cli.exit_code([ok, fail], strict=False) == 1


def test_the_command_prints_one_line_per_check_and_no_secret(db, environ, capsys, monkeypatch) -> None:
    from tests.conftest import database_env

    for name, value in database_env().items():
        environ.setenv(name, value)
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


# --- the connection: URL, TLS, pooler, LISTEN, budget, migration path, leases, timeouts ------


@pytest.mark.parametrize(
    ("url", "migration", "pooler", "status"),
    [
        ("postgresql://db.example.test/speech", None, "none", PASS),
        ("postgresql://db.example.test/speech", "postgresql://direct.example.test/speech", "transaction", PASS),
        (None, None, "none", FAIL),
        ("postgresql://u:p@db.example.test/speech", None, "none", FAIL),
        ("sqlite:///speech.db", None, "none", FAIL),
        ("postgresql://db.example.test/speech", "mysql://x/y", "none", FAIL),
        ("postgresql://db.example.test/speech?options=-c%20x%3D1", None, "none", PASS),
        ("postgresql://db.example.test/speech?options=-c%20x%3D1", None, "transaction", WARN),
    ],
)
def test_db_url(url, migration, pooler: str, status: Status) -> None:
    result = config.db_url(url, migration, pooler)
    assert result.status is status
    assert "p@" not in result.detail and "example.test" not in result.detail


def _address(url: str):
    from specivo_speech.core.settings_database import parse_database_url

    return parse_database_url(url)


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("postgresql://postgres:5432/speech", PASS),
        ("postgresql://pgbouncer:6432/speech", PASS),
        ("postgresql://127.0.0.1:5455/speech", PASS),
        ("postgresql:///speech?host=/run/postgresql", PASS),
        ("postgresql://db.example.test/speech?sslmode=verify-full", PASS),
        ("postgresql://db.example.test/speech?sslmode=verify-ca", WARN),
        ("postgresql://db.example.test/speech?sslmode=require", WARN),
        ("postgresql://db.example.test/speech", WARN),
        ("postgresql://192.0.2.10/speech?sslmode=disable", WARN),
        # libpq connects to the query's host/hostaddr, not the URL's: every one must be local.
        ("postgresql:///speech?host=db.remote.example", WARN),
        ("postgresql://postgres/speech?host=db.remote.example", WARN),
        ("postgresql://postgres/speech?hostaddr=192.0.2.10", WARN),
        ("postgresql://postgres/speech?host=postgres,db.remote.example", WARN),
        ("postgresql://db.remote.example/speech?host=/run/postgresql", PASS),
        ("postgresql://db.remote.example/speech?host=127.0.0.1,::1", PASS),
    ],
)
def test_db_tls(url: str, status: Status) -> None:
    result = database.tls(_address(url), True, "none")
    assert result.status is status
    assert "example.test" not in result.detail


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("postgresql://db.example.test/speech?sslmode=require", FAIL),
        ("postgresql://db.example.test/speech", FAIL),
        ("postgresql:///speech?host=db.remote.example", FAIL),
        ("postgresql://db.example.test/speech?sslmode=disable", WARN),  # said explicitly
        ("postgresql://postgres/speech", PASS),
    ],
)
def test_db_tls_fails_without_tls_to_a_remote_host(url: str, status: Status) -> None:
    assert database.tls(_address(url), False, "none").status is status


@pytest.mark.parametrize(
    ("pooler", "ssl", "address", "status"),
    [
        ("none", False, "192.0.2.10", None),
        ("transaction", True, "192.0.2.10", PASS),
        ("transaction", False, None, PASS),
        ("transaction", False, "127.0.0.1", PASS),
        ("session", False, "192.0.2.10", WARN),
    ],
)
def test_db_server_tls(pooler: str, ssl: bool, address, status) -> None:
    result = database.server_tls(pooler, ssl, address)
    assert (result.status if result else None) is status


@pytest.mark.parametrize(
    ("url", "defaults", "status"),
    [
        ("postgresql://db.example.test/speech", {"sslmode": "verify-full"}, PASS),
        ("postgresql://db.example.test/speech?sslmode=require", {"sslmode": "verify-full"}, WARN),  # the URL wins
        ("postgresql://db.example.test/speech", {"sslmode": "disable"}, WARN),
        ("postgresql://db.example.test/speech", {}, WARN),
    ],
)
def test_db_tls_sees_libpqs_environment(url: str, defaults: dict[str, str], status: Status) -> None:
    assert database.tls(_address(url), True, "none", defaults).status is status


def test_tls_defaults_come_from_libpqs_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo_speech.core.settings import DatabaseSettings

    monkeypatch.setenv("PGSSLMODE", "verify-full")
    monkeypatch.setenv("PGSSLROOTCERT", "system")
    monkeypatch.setenv("PGSSLKEY", "")
    assert DatabaseSettings().tls_defaults() == {"sslmode": "verify-full", "sslrootcert": "system"}


def test_db_tls_checks_the_client_key(tmp_path: Path) -> None:
    key = tmp_path / "client.key"
    key.write_text("synthetic")
    key.chmod(0o644)
    url = f"postgresql://db.example.test/speech?sslmode=verify-full&sslkey={key}"
    assert database.tls(_address(url), True, "none").status is WARN
    key.chmod(0o600)
    assert database.tls(_address(url), True, "none").status is PASS
    missing = f"postgresql://db.example.test/speech?sslmode=verify-full&sslkey={tmp_path / 'missing'}"
    assert database.tls(_address(missing), True, "none").status is FAIL


@pytest.mark.parametrize(
    ("declared", "pids", "url_port", "server_port", "status"),
    [
        ("none", [10, 10, 10], 5432, 5432, PASS),
        ("none", [10, 11, 12], 5432, 5432, FAIL),
        ("session", [10, 11], 6432, 5432, FAIL),
        ("transaction", [10, 11], 6432, 5432, PASS),
        ("transaction", [10, 10], 6432, 5432, WARN),
        ("none", [10, 10], 6432, 5432, WARN),  # an intermediary on another port
        ("session", [10, 10], 6432, 5432, PASS),
        ("none", [10, 10], 5432, None, PASS),  # a Unix socket
    ],
)
def test_db_pooler(declared: str, pids: list[int], url_port, server_port, status: Status) -> None:
    assert database.pooler(declared, pids, url_port, server_port).status is status


@pytest.mark.parametrize(
    ("listens", "delivered", "status"), [(True, True, PASS), (True, False, FAIL), (False, None, PASS)]
)
def test_queue_listen(listens: bool, delivered, status: Status) -> None:
    result = database.queue_listen(listens, delivered, 5)
    assert result.status is status
    if status is FAIL:
        assert "DATABASE_POOLER=transaction" in result.detail


@pytest.mark.parametrize(
    ("need", "max_connections", "in_use", "role_limit", "status"),
    [
        (7, 100, 20, -1, PASS),
        (7, 30, 20, -1, PASS),  # 30 - 3 reserved - 20 in use = 7 free: fits exactly
        (8, 30, 20, -1, WARN),
        (7, 100, 20, 5, WARN),
        (5, 100, 20, 5, PASS),
    ],
)
def test_db_connections(need: int, max_connections: int, in_use: int, role_limit: int, status: Status) -> None:
    server = database.ServerConnections(max_connections, 3, in_use, role_limit)
    assert database.connections(need, server, "none").status is status


@pytest.mark.parametrize(
    ("configured", "migrate_on_start", "pooler", "pids", "owns", "status"),
    [
        (False, False, "none", None, None, PASS),
        (False, True, "transaction", None, None, WARN),
        (False, False, "transaction", None, None, PASS),
        (True, True, "transaction", [1, 1], True, PASS),
        (True, True, "transaction", [1, 2], True, FAIL),
        (True, True, "none", [1, 1], False, FAIL),
        (True, False, "none", [1, 1], False, PASS),
    ],
)
def test_db_migration_path(configured, migrate_on_start, pooler, pids, owns, status: Status) -> None:
    assert database.migration_path(configured, migrate_on_start, pooler, pids, owns).status is status


def test_service_leases_lists_the_holders() -> None:
    from datetime import UTC, datetime, timedelta

    from specivo_speech.store.repos.leases import Lease

    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    rows = [
        Lease("blob_sweep", "holder-a", now, now + timedelta(minutes=5)),
        Lease("retention_sweep", "holder-b", now - timedelta(hours=1), now - timedelta(minutes=1)),
    ]
    rows[1] = Lease("retention_sweep", "holder-b", now - timedelta(hours=1), now - timedelta(hours=1))  # given back
    result = database.leases(rows, now)
    assert result.status is PASS
    assert "blob_sweep: holder-a until 2026-01-02 03:09:05Z" in result.detail
    assert "retention_sweep: free" in result.detail
    assert database.leases([], now).status is PASS


def test_service_leases_warns_on_a_lease_never_given_back() -> None:
    from datetime import UTC, datetime, timedelta

    from specivo_speech.store.repos.leases import Lease

    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    stale = Lease("retention_sweep", "holder-b", now - timedelta(hours=1), now - timedelta(minutes=1))
    result = database.leases([stale], now)
    assert result.status is WARN and "without giving it back" in result.detail


def test_the_pooler_probe_times_out() -> None:
    assert database.pooler("transaction", None, 6432, 5432).status is WARN


@pytest.mark.parametrize(("ms", "status"), [(0, WARN), (60_000, PASS)])
def test_db_role_timeouts(ms: int, status: Status) -> None:
    assert database.role_timeouts(ms).status is status


def test_the_connection_probes_against_the_test_database(db, store_engines) -> None:
    """The probes read the real server: no pooler on the direct test database."""
    from sqlalchemy.pool import NullPool

    from specivo_speech.store import guard
    from specivo_speech.store.engine import make_sync_engine
    from tests.conftest import TEST_POOLER, database_settings

    engine = make_sync_engine(database_settings(), poolclass=NullPool)
    try:
        with guard.unguarded():
            first, _ = database.backend_pids(engine)
            with engine.connect() as conn:
                server = database.server_connections(conn)
                assert server.max_connections > server.reserved >= 0 and server.in_use >= 1
                assert database.idle_in_transaction_ms(conn) >= 0
                tcp, port = database.ports(conn)
                assert port > 0 and tcp is not None
        assert (len(set(first)) > 1) is (TEST_POOLER == "transaction")
    finally:
        engine.dispose()


@pytest.mark.parametrize("process", ["daemon", "housekeeper", "api", "realtime"])
def test_the_connection_checks_of_each_process(db, environ, process: str) -> None:
    from specivo_speech.store import guard
    from tests.conftest import TEST_POOLER, database_env

    for name, value in database_env().items():
        environ.setenv(name, value)
    environ.setenv("ENVIRONMENT", "development")
    with guard.unguarded():
        s = cli._settings(process)
        results = {r.name: r for r in cli._database_checks(process, s)}
        configured = {r.name for r in cli.config_checks(process, s)}
    expected = {"db_tls", "db_pooler", "db_connections", "db_migration_path", "db_role_timeouts"}
    if process == "daemon":
        expected.add("queue_listen")
    if process == "housekeeper":
        expected.add("service_leases")
    if process == "api":
        expected.add("inference_pools")
    if TEST_POOLER:
        expected.add("db_server_tls")  # PgBouncer's own link to the test database
    assert expected <= set(results)
    assert "db_url" in configured, process
    assert results["db_pooler"].status is not FAIL
    if TEST_POOLER:
        # The test database runs with TLS on, and PgBouncer's server_tls_sslmode defaults to prefer.
        assert results["db_server_tls"].status is PASS, results["db_server_tls"].detail
    if process == "daemon":
        assert results["queue_listen"].status is PASS, results["queue_listen"].detail
    if TEST_POOLER != "transaction":
        assert "transaction pooling detected" not in results["db_pooler"].detail
