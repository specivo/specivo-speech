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

log = logging.getLogger(__name__)


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="specivo-speech migrate", description="Apply database schema migrations.")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--status", action="store_true", help="show the database's revision and the newest one")
    group.add_argument("--to", metavar="REV", help="upgrade or downgrade to REV ('base' empties the schema)")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    from specivo_speech.core.error_text import safe_error
    from specivo_speech.core.logs import MessagelessFormatter

    handler = logging.StreamHandler()
    handler.setFormatter(MessagelessFormatter("%(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("alembic.runtime.plugins").setLevel(logging.WARNING)
    from specivo_speech.core.settings import load_database_settings

    load_database_settings().require_database_password()
    from specivo_speech.store import engine, migrate

    # The schema owner's command: every statement (the audit row too) over the migration path.
    engine.configure(sync=engine.make_migration_engine())

    try:
        if args.status:
            print(f"current: {migrate.current_revision() or '-'}\nhead:    {migrate.head_revision()}")
            return 0
        before = migrate.current_revision()
        if args.to:
            migrate.move_to(args.to)
        else:
            migrate.run_migrations()
    except migrate.MigrationError as exc:
        logging.getLogger("migrate").error("%s", safe_error(exc))
        return 1
    after = migrate.current_revision()
    if after is not None and after != before and after == migrate.head_revision():
        try:
            _record(before, after)
        except Exception:  # the schema is migrated: the missing row must not say otherwise
            log.exception("The schema is migrated, but its audit row could not be written")
    print(f"Schema at {after or 'base'}.")
    return 0


def _record(before: str | None, after: str) -> None:
    """An audit row for the upgrade (the audit log exists from ``0007_audit_log`` on)."""
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import audit

    with begin() as conn:
        audit.record(
            conn,
            audit.AuditEntry(
                audit.Action.SCHEMA_MIGRATED, "cli", details={"from_revision": before or "base", "to_revision": after}
            ),
        )
