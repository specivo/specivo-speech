"""The ``specivo-speech`` command: one entry point for every process.

    specivo-speech api [--host H] [--port P] [--reload] [--no-access-log]
    specivo-speech daemon
    specivo-speech realtime
    specivo-speech migrate [--status]
    specivo-speech keys create --name NAME --scopes recognize
    specivo-speech fetch-models [MODEL_ID ...]

Each subcommand imports its process lazily, so the base install (no server, no ML
libraries) can still print the help.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence

USAGE = """usage: specivo-speech COMMAND [ARGS...]

commands:
  api           run the HTTP API (uvicorn)
  daemon        run the batch transcription daemon
  realtime      run the realtime recognize worker
  migrate       apply database schema migrations (--status lists them)
  keys          manage API clients and keys
  fetch-models  download model weights into the engine cache
"""


def _api(argv: Sequence[str]) -> int:
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(prog="specivo-speech api", description="Run the HTTP API.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true", help="reload on code changes (development)")
    parser.add_argument("--no-access-log", action="store_true")
    args = parser.parse_args(list(argv))
    from specivo_speech.core.settings import get_settings

    get_settings().require_database_password()
    uvicorn.run(
        "specivo_speech.api.main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        access_log=not args.no_access_log,
    )
    return 0


def _daemon(argv: Sequence[str]) -> int:
    from specivo_speech.workers.daemon_main import main

    main()
    return 0


def _realtime(argv: Sequence[str]) -> int:
    from specivo_speech.realtime.__main__ import main

    main()
    return 0


def _migrate(argv: Sequence[str]) -> int:
    from specivo_speech.store.migrate import main

    return main(list(argv))


def _keys(argv: Sequence[str]) -> int:
    from specivo_speech.core.keys import main

    return main(list(argv))


def _fetch_models(argv: Sequence[str]) -> int:
    from specivo_speech.registry.fetch import main

    return main(list(argv))


COMMANDS: dict[str, Callable[[Sequence[str]], int]] = {
    "api": _api,
    "daemon": _daemon,
    "realtime": _realtime,
    "migrate": _migrate,
    "keys": _keys,
    "fetch-models": _fetch_models,
}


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


if __name__ == "__main__":
    sys.exit(main())
