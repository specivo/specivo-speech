"""``specivo-speech local``: the whole service in one process for one person's computer.

    specivo-speech local [--data-dir DIR] [--port PORT]
    specivo-speech local --rotate-key [--data-dir DIR]
    specivo-speech local [--data-dir DIR] remote ...     # `specivo-speech remote` on that directory

It needs the extras ``server`` and ``local`` and those of the engines, ffmpeg, and nothing
else: no database server, no containers. The API and ``POST /v1/recognize`` answer on
http://127.0.0.1:PORT to the key in ``DIR/api-key``; batch jobs run in the same process.
Exit codes: 0 stopped by a signal, 1 it could not serve (a worker failed), 2 a
setting, the data directory or the port is refused.
"""

from __future__ import annotations

import argparse
from importlib.util import find_spec
from pathlib import Path

HOST = "127.0.0.1"


def _loopback(value: str) -> str:
    if value != HOST:
        raise argparse.ArgumentTypeError(
            f"the local profile serves this computer only ({HOST}); run the server processes for a network"
        )
    return value


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="specivo-speech local",
        description="Run the whole service in one process for this computer alone: API, recognize, workers and "
        "housekeeper on a SQLite database. Settings come from the environment and .env (see .env.example).",
    )
    ap.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="where everything is kept: database, files, models, the API key "
        "(default: $XDG_DATA_HOME/specivo-speech, else ~/.local/share/specivo-speech)",
    )
    ap.add_argument("--host", type=_loopback, default=HOST, help="only %(default)s is accepted")
    ap.add_argument("--port", type=int, default=8000, help="port to listen on (default: %(default)s)")
    ap.add_argument(
        "--rotate-key",
        action="store_true",
        help="replace the API key in DIR/api-key, revoke the old one and exit (stop the service first)",
    )
    ap.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        metavar="remote ...",
        help="run `specivo-speech remote ...` (credentials and policy of remote engines) on DIR's database instead",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = parser()
    args = ap.parse_args(argv)
    if args.command and args.command[0] != "remote":
        ap.error(f"unrecognized arguments: {' '.join(args.command)}")
    from specivo_speech.core.settings_base import ConfigurationError

    if any(find_spec(module) is None for module in ("uvicorn", "aiosqlite")):
        raise ConfigurationError("the local profile needs the extras `server` and `local`")
    from specivo_speech.local import process

    if args.command:
        from specivo_speech.cli import remote

        process.attach(args.data_dir)
        return remote.main(args.command[1:])
    if args.rotate_key:
        print(f"New API key in {process.rotate_key(args.data_dir)}; the old one no longer works.")
        return 0
    return process.run(args.data_dir, args.port)
