"""Reading the errors of the database drivers: which rule a refused statement broke. Imports
nothing of SQLAlchemy: the command asks it about any error, also where that is not installed."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.exc import IntegrityError

# PostgreSQL's SQLSTATE ``insufficient_privilege``.
_INSUFFICIENT_PRIVILEGE = "42501"


def unique_violation(exc: IntegrityError, constraint: str, *columns: str) -> bool:
    """Whether ``exc`` is a duplicate under the unique ``constraint``. PostgreSQL names the
    constraint, SQLite its columns (``table.column``, in the constraint's order)."""
    message = str(exc.orig)
    return constraint in message or f"UNIQUE constraint failed: {', '.join(columns)}" in message


def missing_privilege(exc: BaseException) -> str | None:
    """PostgreSQL's own words ("permission denied for table api_keys") when ``exc`` is a
    statement the connected role has no right to; None for any other error."""
    original = getattr(exc, "orig", None)
    if getattr(original, "sqlstate", None) != _INSUFFICIENT_PRIVILEGE:
        return None
    said = getattr(getattr(original, "diag", None), "message_primary", None) or "insufficient privilege"
    return " ".join(said.split())
