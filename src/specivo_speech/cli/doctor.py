"""``specivo-speech doctor``: check this process's deployment against the hardening
checklist (added in 0.3.0). Run it in the process's own container, with its settings:

    docker compose run --rm --no-deps api specivo-speech doctor --process api
    specivo-speech doctor --process media --json --strict

Checks (each ``pass``, ``warn``, ``fail`` or ``skip``):

- settings: ``forwarded_allow_ips`` (API and realtime), ``environment``, ``secret_key`` and
  ``egress_allow_cidrs`` (API, housekeeper), ``api_docs`` (API), ``migrate_on_start``;
- the process: ``user`` (not root), ``no_new_privs``, ``capabilities``,
  ``seccomp_profile`` (the container's), ``read_only_root``, ``mounted_sockets``,
  ``network_reach`` (interfaces, default route; a media daemon should have none),
  ``scratch_dir`` (daemons: not world-writable);
- the media tools (daemon, media, realtime): ``sandbox_mode``, ``landlock`` (the kernel's
  ABI), ``seccomp_filter`` (the launcher's self-test), ``ffmpeg_version`` (7.1 or later);
- the database: ``database`` (reachable), ``schema`` (at this version's head), ``db_role``
  (not a superuser or the schema owner; the process's role with exactly the rights of
  ``store.roles``), ``schema_owner`` (not a superuser).

Exit code 0 when nothing failed, 1 when a check failed (with ``--strict`` also a warning,
or a skipped sandbox check), 2 for a usage or settings error. Nothing printed holds a
secret, a connection string or a host name.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from typing import Any

from specivo_speech.doctor import PROCESSES, Result, Status

_MEDIA_PROCESSES = ("daemon", "media", "realtime")
_SYMBOLS = {Status.PASS: "ok  ", Status.WARN: "WARN", Status.FAIL: "FAIL", Status.SKIP: "skip"}


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="specivo-speech doctor",
        description="Check this process's deployment against the hardening checklist. Run it in the "
        "process's container, with its settings.",
    )
    ap.add_argument("--process", choices=PROCESSES, default="api", help="the process to check (default: api)")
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


def config_checks(process: str, s: Any) -> list[Result]:
    from specivo_speech.doctor import config

    results = [config.environment(s.environment if hasattr(s, "environment") else "production")]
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
        host.network_reach(process),
    ]
    if process in ("daemon", "media"):
        results.append(host.world_writable(getattr(s, "scratch_dir", None)))
    return results


def media_checks(process: str, s: Any) -> list[Result]:
    from specivo_speech.doctor import media

    if process not in _MEDIA_PROCESSES:
        return []
    mode = str(s.media_sandbox)
    return [media.sandbox_mode(mode), media.landlock(mode), media.seccomp_filter(mode), media.ffmpeg_version()]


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
    from specivo_speech.store.engine import begin

    with begin() as conn:
        if conn.dialect.name != "postgresql":
            return [database.not_postgresql()]
        me = database.who(conn)
        if me is None:  # no alembic_version: never migrated
            return [database.schema(None, migrate.head_revision())]
        role = database.role(conn, process, me, RoleSettings().db_role_prefix)
    current = migrate.current_revision()
    results = [database.schema(current, migrate.head_revision()), role, database.owner(me)]
    if hasattr(s, "migrate_on_start"):
        results.append(config.migrate_on_start(s.migrate_on_start, me.owns_schema or me.superuser))
    return results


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
        s = _settings(args.process)
    except (ConfigurationError, ValidationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    groups: list[Callable[[str, Any], list[Result]]] = [config_checks, host_checks, media_checks]
    if not args.no_database:
        groups.append(database_checks)
    results = [r for group in groups for r in group(args.process, s)]
    _print(results, args.json)
    code = exit_code(results, args.strict)
    if not args.json:
        counts = {status: sum(r.status is status for r in results) for status in Status}
        print(f"\n{args.process}: " + ", ".join(f"{n} {status}" for status, n in counts.items()))
    return code
