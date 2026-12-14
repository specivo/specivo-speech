"""The ``specivo-speech`` command: one entry point for every process.

    specivo-speech api [--host H] [--port P] [--reload] [--no-access-log] [PROXY FLAGS]
    specivo-speech daemon
    specivo-speech housekeeper
    specivo-speech realtime [PROXY FLAGS]
    specivo-speech local [--data-dir DIR] [--port PORT] | --rotate-key
    specivo-speech migrate [--status | --to REV]
    specivo-speech tenants create NAME
    specivo-speech keys create --tenant NAME --name LABEL --scopes recognize
    specivo-speech models list | install MODEL_ID... | verify [MODEL_ID...]
    specivo-speech remote credentials add|list|remove | tenant NAME | key PREFIX on|off | show NAME
    specivo-speech retention backfill [--dry-run]
    specivo-speech audit list [--tenant ID] [--action A] [--limit N] | retention [DAYS]
    specivo-speech roles list | sql | grant [--create] [--rotate]
    specivo-speech doctor [--process P] [--data-dir DIR] [--json] [--strict]

Every subcommand has its own argument parser: ``--help`` prints its usage and exits
before any process starts or any database connection is made, and an unknown argument
is refused with exit code 2. Each subcommand imports its process lazily, so the base
install (no server, no ML libraries) can still print the help.

PROXY FLAGS (both HTTP servers): --root-path PATH, --[no-]proxy-headers,
--forwarded-allow-ips IPS; left out, ROOT_PATH, PROXY_HEADERS and FORWARDED_ALLOW_IPS
apply.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from specivo_speech.core.settings import Settings

USAGE = """usage: specivo-speech COMMAND [ARGS...]

commands:
  api           run the HTTP API (uvicorn)
  daemon        run the batch transcription daemon
  housekeeper   run the housekeeper (webhook delivery, retention and blob sweeps, purges)
  realtime      run the realtime recognize worker
  local         run the whole service in one process for this computer alone (SQLite)
  migrate       apply database schema migrations (--status shows the revision)
  tenants       manage tenants
  keys          manage the API keys of tenants
  models        list, install and verify models in the models directory (MODELS_DIR)
  remote        remote engines: vendor credentials, tenant and key policy
  retention     date rows stored before 0.2.0 (backfill; --dry-run first)
  audit         read the audit log, set how long it is kept
  roles         the database roles of the processes (grant, list, sql)
  doctor        check this process's deployment against the hardening checklist

`specivo-speech COMMAND --help` describes a command.
"""

_SETTINGS_HINT = "Settings come from the environment and .env (see .env.example)."


def _parser(name: str, description: str) -> argparse.ArgumentParser:
    return argparse.ArgumentParser(prog=f"specivo-speech {name}", description=f"{description} {_SETTINGS_HINT}")


def _add_proxy_flags(parser: argparse.ArgumentParser) -> None:
    """Reverse-proxy flags of both HTTP servers; left out, the settings apply."""
    group = parser.add_argument_group("behind a reverse proxy")
    group.add_argument(
        "--root-path",
        default=None,
        help="path prefix the proxy serves this server under, e.g. /speech (default: ROOT_PATH, empty)",
    )
    group.add_argument(
        "--proxy-headers",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="trust X-Forwarded-For/-Proto from --forwarded-allow-ips (default: PROXY_HEADERS, on)",
    )
    group.add_argument(
        "--forwarded-allow-ips",
        default=None,
        help="comma-separated addresses whose forwarded headers are trusted, or '*' "
        "(default: FORWARDED_ALLOW_IPS, 127.0.0.1)",
    )


def proxy_overrides(args: argparse.Namespace) -> dict[str, Any]:
    """The proxy flags as given (None: not given), for ``ProxySettings.uvicorn_proxy_options``."""
    return {
        "root_path": args.root_path,
        "proxy_headers": args.proxy_headers,
        "forwarded_allow_ips": args.forwarded_allow_ips,
    }


def api_parser() -> argparse.ArgumentParser:
    """Flags of ``specivo-speech api``."""
    parser = _parser("api", "Run the HTTP API.")
    parser.add_argument("--host", default="0.0.0.0", help="address to listen on (default: %(default)s)")
    parser.add_argument("--port", type=int, default=8000, help="port to listen on (default: %(default)s)")
    parser.add_argument("--reload", action="store_true", help="reload on code changes (development)")
    parser.add_argument(
        "--access-log",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="log each request (method, path without the query string, status); default: off",
    )
    _add_proxy_flags(parser)
    return parser


def realtime_parser() -> argparse.ArgumentParser:
    """Flags of ``specivo-speech realtime`` (host and port come from the settings)."""
    parser = _parser("realtime", "Run the realtime recognize worker (host and port: REALTIME_HOST, REALTIME_PORT).")
    _add_proxy_flags(parser)
    return parser


def api_options(args: argparse.Namespace, settings: Settings) -> dict[str, Any]:
    """``uvicorn.run`` keyword arguments of the API: the flags given, else the settings."""
    from specivo_speech.core.server_logs import uvicorn_log_config

    return {
        "host": args.host,
        "port": args.port,
        "reload": args.reload,
        "access_log": args.access_log,
        "log_config": uvicorn_log_config(settings, reload=args.reload),
        **settings.uvicorn_proxy_options(**proxy_overrides(args)),
    }


def _api(argv: Sequence[str]) -> int:
    args = api_parser().parse_args(list(argv))
    import uvicorn

    from specivo_speech.core import logs, spool
    from specivo_speech.core.settings import get_settings

    settings = get_settings()
    logs.configure("api", settings)  # the rest of it (metrics, tracing) with the app
    settings.require_database_password()
    spool.use_directory(settings.upload_spool_dir)
    uvicorn.run("specivo_speech.api.main:app", **api_options(args, settings))
    return 0


def _daemon(argv: Sequence[str]) -> int:
    _parser("daemon", "Run the batch transcription daemon until SIGTERM or SIGINT.").parse_args(list(argv))
    from specivo_speech.workers.daemon_main import main

    main()
    return 0


def _housekeeper(argv: Sequence[str]) -> int:
    _parser(
        "housekeeper", "Run the housekeeper (webhook delivery, retention and blob sweeps, purges) until SIGTERM."
    ).parse_args(list(argv))
    from specivo_speech.housekeeper.main import main

    main()
    return 0


def _realtime(argv: Sequence[str]) -> int:
    args = realtime_parser().parse_args(list(argv))
    from specivo_speech.realtime.__main__ import main

    main(proxy_overrides(args))
    return 0


def _local(argv: Sequence[str]) -> int:
    from specivo_speech.cli.local import main

    return main(list(argv))


def _migrate(argv: Sequence[str]) -> int:
    from specivo_speech.cli.migrate import main

    return main(list(argv))


def _tenants(argv: Sequence[str]) -> int:
    from specivo_speech.cli.keys import tenants_main

    return tenants_main(list(argv))


def _keys(argv: Sequence[str]) -> int:
    from specivo_speech.cli.keys import keys_main

    return keys_main(list(argv))


def _models(argv: Sequence[str]) -> int:
    from specivo_speech.cli.models import main

    return main(list(argv))


def _remote(argv: Sequence[str]) -> int:
    from specivo_speech.cli.remote import main

    return main(list(argv))


def _retention(argv: Sequence[str]) -> int:
    from specivo_speech.cli.retention import main

    return main(list(argv))


def _audit(argv: Sequence[str]) -> int:
    from specivo_speech.cli.audit import main

    return main(list(argv))


def _roles(argv: Sequence[str]) -> int:
    from specivo_speech.cli.roles import main

    return main(list(argv))


def _doctor(argv: Sequence[str]) -> int:
    from specivo_speech.cli.doctor import main

    return main(list(argv))


COMMANDS: dict[str, Callable[[Sequence[str]], int]] = {
    "api": _api,
    "daemon": _daemon,
    "housekeeper": _housekeeper,
    "realtime": _realtime,
    "local": _local,
    "migrate": _migrate,
    "tenants": _tenants,
    "keys": _keys,
    "models": _models,
    "remote": _remote,
    "retention": _retention,
    "audit": _audit,
    "roles": _roles,
    "doctor": _doctor,
}


# The commands an operator runs as the schema owner (``retention`` also works as the housekeeper).
OWNER_COMMANDS = frozenset({"migrate", "tenants", "keys", "remote", "retention", "audit", "roles"})


# What the owner itself may lack for them.
OWNER_NEEDS = {
    "migrate": "The owner needs CREATE on the database and its schema.",
    "roles": "The owner needs CREATEROLE for `roles grant --create` and `--rotate`.",
}


def _owner_hint(command: str, error: Exception) -> str | None:
    """One line for an owner's command whose role lacks a right; None for any other error."""
    from specivo_speech.store.errors import missing_privilege

    denied = missing_privilege(error) if command in OWNER_COMMANDS else None
    if denied is None:
        return None
    needs = f" {OWNER_NEEDS[command]}" if command in OWNER_NEEDS else ""
    return (
        f"specivo-speech {command}: {denied}. This command runs as the schema owner: in the compose examples in the "
        "service that migrates the database (`migrate`; `speech-migrate` in cpu-server), for example "
        f"`docker compose run --rm --no-deps migrate specivo-speech {command} ...`.{needs}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(USAGE, end="")
        return 0 if args else 2
    command = COMMANDS.get(args[0])
    if command is None:
        print(f"specivo-speech: unknown command {args[0]!r}\n\n{USAGE}", end="", file=sys.stderr)
        return 2
    from specivo_speech.core.settings import ConfigurationError

    try:
        return command(args[1:])
    except ConfigurationError as exc:
        print(f"specivo-speech: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        hint = _owner_hint(args[0], exc)
        if hint is None:
            raise
        print(hint, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
