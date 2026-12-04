"""``specivo-speech migrate``: apply, show or move the database schema revision.

    specivo-speech migrate              # upgrade to the newest revision
    specivo-speech migrate --status     # the database's revision and the newest one
    specivo-speech migrate --to REV     # upgrade or downgrade to REV ("base": empty)

The arguments are parsed before anything that needs the server extra is imported, so
``--help`` works on the base install.
"""

from __future__ import annotations

import argparse
import logging


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="specivo-speech migrate", description="Apply database schema migrations.")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true", help="show the database's revision and the newest one")
    group.add_argument("--to", metavar="REV", help="upgrade or downgrade to REV ('base' empties the schema)")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("alembic.runtime.plugins").setLevel(logging.WARNING)
    from specivo_speech.core.settings import load_database_settings

    load_database_settings().require_database_password()
    from specivo_speech.store import migrate

    try:
        if args.status:
            print(f"current: {migrate.current_revision() or '-'}\nhead:    {migrate.head_revision()}")
            return 0
        if args.to:
            migrate.move_to(args.to)
        else:
            migrate.run_migrations()
    except migrate.MigrationError as exc:
        logging.getLogger("migrate").error("%s", exc)
        return 1
    print(f"Schema at {migrate.current_revision() or 'base'}.")
    return 0
