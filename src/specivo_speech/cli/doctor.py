"""``specivo-speech doctor``: check this process's deployment against the hardening
checklist (added in 0.3.0). Run it in the process's own container, with its settings:

    docker compose run --rm --no-deps api specivo-speech doctor --process api
    specivo-speech doctor --process media --json --strict

Checks (each ``pass``, ``warn``, ``fail`` or ``skip``):

- settings: ``forwarded_allow_ips`` (API and realtime), ``environment``, ``secret_key`` and
  ``egress_allow_cidrs`` (API, housekeeper), ``api_docs`` (API), ``migrate_on_start``;
- the process: ``user`` (not root), ``no_new_privs``, ``capabilities``,
  ``seccomp_profile`` (the container's), ``read_only_root``, ``mounted_sockets``
  (mounted themselves or inside a mounted directory),
  ``network_reach`` (interfaces, default route; a media daemon should have none),
  ``scratch_dir`` (daemons: not world-writable), ``upload_spool`` (the API's ``TMPDIR``);
- the media tools (daemon, media, realtime): ``sandbox_mode``, ``landlock`` (the kernel's
  ABI), ``seccomp_filter`` (the launcher's self-test), ``ffmpeg_version`` (7.1 or later);
- the models (a daemon of an inference pool, local): ``model_budget`` (each installed model fits
  the memory budget);
- the database: ``database`` (reachable), ``schema`` (at this version's head), ``db_role``
  (not a superuser or the schema owner; the process's role, for a daemon the one its
  ``WORKER_POOLS`` need, with exactly the rights of ``store.roles``), ``schema_owner`` (not a superuser),
  ``inference_pools`` (the API: each pool of ``INFERENCE_POOLS`` has a worker, and no worker another);
- the connection: ``db_url`` (PostgreSQL, no credentials, no ``options`` behind a pooler),
  ``db_tls`` (``verify-full`` to anything but a local or bundled host), ``db_pooler``
  (``DATABASE_POOLER`` against the transaction pooling a probe detects), ``queue_listen``
  (daemon, media: a notification arrives, or the worker polls), ``db_connections`` (the
  process's pool against the server's free connections and the role's limit),
  ``db_migration_path`` (``MIGRATION_DATABASE_URL`` direct and the owner's),
  ``service_leases`` (housekeeper: who holds each run lease), ``db_role_timeouts``
  (``idle_in_transaction_session_timeout`` set for the role);
- the local profile (``--process local [--data-dir DIR]``): ``data_dir``, ``api_key_file``,
  ``secret_key_file``, ``database_file`` and ``data_files`` (open to their owner only), besides ``user`` and
  the media tools;
- on SQLite (the local profile) instead of the database and connection checks: ``schema``,
  ``sqlite_version``, ``sqlite_journal`` (write-ahead log), ``sqlite_foreign_keys``
  (enforced, none broken) and ``sqlite_integrity`` (``PRAGMA quick_check``).

Exit code 0 when nothing failed, 1 when a check failed (with ``--strict`` also a warning,
or a skipped sandbox check), 2 for a usage or settings error. Nothing printed holds a
secret, a connection string or a host name.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from specivo_speech.core.pools import MEDIA, kind_of
from specivo_speech.doctor import PROCESSES, Result, Status

_MEDIA_PROCESSES = ("daemon", "media", "realtime", "local")
_SYMBOLS = {Status.PASS: "ok  ", Status.WARN: "WARN", Status.FAIL: "FAIL", Status.SKIP: "skip"}


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="specivo-speech doctor",
        description="Check this process's deployment against the hardening checklist. Run it in the "
        "process's container, with its settings.",
    )
    ap.add_argument("--process", choices=PROCESSES, default="api", help="the process to check (default: api)")
    ap.add_argument(
        "--data-dir", type=Path, default=None, help="--process local: its data directory, if not the default"
    )
    ap.add_argument("--json", action="store_true", help="one JSON object per check")
    ap.add_argument("--strict", action="store_true", help="a warning, or a skipped sandbox check, fails too")
    ap.add_argument("--no-database", action="store_true", help="skip the database checks")
    return ap


def _settings(process: str) -> Any:
    from specivo_speech.core import settings

    if process == "api":
        return settings.Settings()
    if process == "realtime":
        return settings.RealtimeSettings()
    if process == "housekeeper":
        return settings.HousekeeperSettings()
    return settings.DaemonSettings()


def _pools(process: str, s: Any) -> tuple[str, ...]:
    """A daemon's ``WORKER_POOLS``; nothing for any other process."""
    return s.pools() if process in ("daemon", "media") else ()


def config_checks(process: str, s: Any) -> list[Result]:
    from specivo_speech.doctor import config

    results = [config.environment(s.environment if hasattr(s, "environment") else "production")]
    database = _database_settings(process, s)
    if hasattr(database, "database_url_value"):
        results.append(
            config.db_url(database.database_url_value, database.migration_database_url_value, database.database_pooler)
        )
    if process in ("api", "realtime"):
        results.append(config.forwarded_allow_ips(s.proxy_headers, s.forwarded_allow_ips))
    if process in ("api", "housekeeper"):
        results.append(config.secret_key(s.speech_secret_key is not None))
        results.append(config.egress_allow_cidrs(list(s.egress_allow_cidrs)))
    if process == "api":
        results.append(config.api_docs(s.api_docs_enabled))
    return results


def host_checks(process: str, s: Any) -> list[Result]:
    from specivo_speech.doctor import host

    fields = host.status_fields()
    results = [
        host.user(),
        host.no_new_privs(fields),
        host.capabilities(fields),
        host.seccomp_profile(fields),
        host.read_only_root(),
        host.mounted_sockets(),
        host.network_reach("media" if _pools(process, s) == (MEDIA,) else process),
    ]
    if process == "api":
        results.append(host.upload_spool(s.upload_spool_dir, s.max_upload_bytes))
    if process in ("daemon", "media"):
        results.append(host.world_writable(getattr(s, "scratch_dir", None)))
    return results


def media_checks(process: str, s: Any) -> list[Result]:
    from specivo_speech.doctor import media

    if process not in _MEDIA_PROCESSES:
        return []
    mode = str(s.media_sandbox)
    sandbox_mode = media.sandbox_mode(mode)
    if process == "local" and mode == "off" and not sys.platform.startswith("linux"):
        from specivo_speech.doctor import local

        sandbox_mode = local.sandbox_off()
    return [sandbox_mode, media.landlock(mode), media.seccomp_filter(mode), media.ffmpeg_version()]


def model_checks(process: str, s: Any) -> list[Result]:
    from specivo_speech.doctor import models

    if process != "local" and all(kind_of(pool) == MEDIA for pool in _pools(process, s)):
        return []  # no worker of an inference pool
    return [models.check(s)]


def database_checks(process: str, s: Any) -> list[Result]:
    from sqlalchemy.exc import OperationalError

    from specivo_speech.doctor import database

    try:
        return _database_checks(process, s)
    except OperationalError as exc:
        return [database.unreachable(exc)]
    except Exception as exc:  # a check that broke: report it, run the other groups
        return [database.broken(exc)]


def _database_checks(process: str, s: Any) -> list[Result]:
    from specivo_speech.core.settings_security import RoleSettings
    from specivo_speech.doctor import config, database
    from specivo_speech.store import migrate
    from specivo_speech.store.engine import begin, sync_engine

    if sync_engine().dialect.name == "sqlite":
        return _sqlite_checks()
    with begin() as conn:
        me = database.who(conn)
        if me is None:  # no alembic_version: never migrated
            return [database.schema(None, migrate.head_revision())]
        wanted = database.role_of(process, _pools(process, s))
        role = database.role(conn, wanted, me, RoleSettings().db_role_prefix)
    current = migrate.current_revision(migration=False)
    results = [database.schema(current, migrate.head_revision()), role, database.owner(me)]
    if process == "api":
        results.append(_inference_pools(s))
    if hasattr(s, "migrate_on_start"):
        results.append(config.migrate_on_start(s.migrate_on_start, me.owns_schema or me.superuser))
    return results + connection_checks(process, _database_settings(process, s), pool=s)


def _inference_pools(s: Any) -> Result:
    """In a transaction of its own: a role that may not read the workers fails this check only
    (the role check names the missing right)."""
    from specivo_speech.doctor import pools
    from specivo_speech.store.engine import begin

    try:
        with begin() as conn:
            return pools.check(conn, s.planned_pools())
    except Exception as exc:
        return pools.unreadable(exc)


def _sqlite_checks() -> list[Result]:
    """The local profile's database file: no roles, TLS, pooler or connection budget there."""
    from specivo_speech.doctor import database, sqlite
    from specivo_speech.store import migrate
    from specivo_speech.store.engine import sync_engine

    # no transaction: the checks read the whole file, and the service may be writing
    with sync_engine().connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        results = sqlite.checks(conn)
    return [database.schema(migrate.current_revision(sync_engine()), migrate.head_revision()), *results]


def _database_settings(process: str, s: Any) -> Any:
    """The settings that hold the database's (the realtime worker connects with the API's)."""
    if process == "realtime":
        from specivo_speech.core.settings import get_settings

        return get_settings()
    return s


# The pool settings of each process's engine: (size, overflow) attribute names.
_POOLS = {
    "api": ("api_db_pool_size", "api_db_pool_max_overflow"),
    "realtime": ("realtime_db_pool_size", "realtime_db_pool_max_overflow"),
}
_WORKER_POOL = ("worker_db_pool_size", "worker_db_pool_max_overflow")


def connection_checks(process: str, s: Any, pool: Any = None) -> list[Result]:
    """TLS, the pooler, LISTEN, the connection budget, the migration path, the leases and
    the role's timeouts (``doctor.database``). ``pool`` holds the process's pool settings when
    they are not on ``s`` (the realtime worker's own pool, next to the API's database settings)."""
    from sqlalchemy.pool import NullPool

    from specivo_speech.doctor import database
    from specivo_speech.store.engine import begin, make_sync_engine

    address = s.address()
    probe = make_sync_engine(s, poolclass=NullPool)
    try:
        with probe.connect() as conn:
            url_port, server_port = database.ports(conn)
            in_use = database.ssl_in_use(conn)
            server_ssl, server_address = database.server_link(conn)
            server = database.server_connections(conn)
            timeout_ms = database.idle_in_transaction_ms(conn)
        first = database.backend_pids_within(probe)
        results = [
            database.tls(address, in_use, s.database_pooler, s.tls_defaults()),
            database.pooler(s.database_pooler, first, address.port or 5432, server_port if url_port else None),
        ]
        results += [r for r in [database.server_tls(s.database_pooler, server_ssl, server_address)] if r]
        listens = process in ("daemon", "media") and s.listens()
        if process in ("daemon", "media"):
            delivered = _delivered(probe) if listens else None
            results.append(database.queue_listen(listens, delivered, s.queue_poll_secs))
        size, overflow = _POOLS.get(process, _WORKER_POOL)
        sizes = s if pool is None else pool
        need = getattr(sizes, size) + getattr(sizes, overflow) + (1 if listens else 0)
        results.append(database.connections(need, server, s.database_pooler))
    finally:
        probe.dispose()
    results += _migration_path(s)
    if process == "housekeeper":
        from specivo_speech.store.repos import leases

        with begin() as conn:
            rows, now = leases.all_leases(conn), database.now(conn)
        results.append(database.leases(rows, now))
    results.append(database.role_timeouts(timeout_ms))
    return results


def _delivered(engine: Any) -> bool:
    from specivo_speech.store.notify import probe_delivery

    return probe_delivery(engine)


def _migration_path(s: Any) -> list[Result]:
    """Where migrations run, and the TLS of that route (``MIGRATION_DATABASE_URL``)."""
    from specivo_speech.doctor import database
    from specivo_speech.store import migrate
    from specivo_speech.store.engine import make_migration_engine

    migrate_on_start = bool(getattr(s, "migrate_on_start", False))
    if not s.has_migration_url:
        return [database.migration_path(False, migrate_on_start, s.database_pooler, None, None)]
    engine = make_migration_engine(s)
    try:
        first = database.backend_pids_within(engine)
        with engine.connect() as conn:
            owns = migrate.owns_schema(conn)
            in_use = database.ssl_in_use(conn)
    finally:
        engine.dispose()
    return [
        database.migration_path(True, migrate_on_start, s.database_pooler, first, owns),
        database.tls(s.migration_address(), in_use, "none", s.tls_defaults(), name="db_migration_tls"),
    ]


def _local_settings(data_dir: Path | None) -> Any:
    from specivo_speech.doctor import local
    from specivo_speech.local.datadir import DataDir

    return local.settings(DataDir.at(data_dir))


def _groups(args: argparse.Namespace) -> list[Callable[[str, Any], list[Result]]]:
    """The checks of the process. The local profile has its directory's in place of those of a
    server's settings and container; it has no file to check before its first start."""
    if args.process != "local":
        database = [] if args.no_database else [database_checks]
        return [config_checks, host_checks, media_checks, model_checks, *database]
    from specivo_speech.doctor import host, local
    from specivo_speech.local.datadir import DataDir

    data = DataDir.at(args.data_dir)
    database = [database_checks] if data.database.exists() and not args.no_database else []
    return [lambda *_: [host.user(), *local.checks(data)], media_checks, model_checks, *database]


def exit_code(results: list[Result], strict: bool) -> int:
    for r in results:
        if r.status is Status.FAIL:
            return 1
        if strict and (r.status is Status.WARN or (r.status is Status.SKIP and r.strict)):
            return 1
    return 0


def _print(results: list[Result], as_json: bool) -> None:
    for r in results:
        if as_json:
            print(json.dumps({"check": r.name, "status": str(r.status), "detail": r.detail}))
        else:
            print(f"{_SYMBOLS[r.status]}  {r.name:22} {r.detail}")


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    from pydantic import ValidationError

    from specivo_speech.core.settings_base import ConfigurationError

    try:
        s = _settings(args.process) if args.process != "local" else _local_settings(args.data_dir)
    except (ConfigurationError, ValidationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    groups = _groups(args)
    results = [r for group in groups for r in group(args.process, s)]
    _print(results, args.json)
    code = exit_code(results, args.strict)
    if not args.json:
        counts = {status: sum(r.status is status for r in results) for status in Status}
        print(f"\n{args.process}: " + ", ".join(f"{n} {status}" for status, n in counts.items()))
    return code
