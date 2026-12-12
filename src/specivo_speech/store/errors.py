"""Reading the errors of the database drivers: which rule a refused statement broke."""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError


def unique_violation(exc: IntegrityError, constraint: str, *columns: str) -> bool:
    """Whether ``exc`` is a duplicate under the unique ``constraint``. PostgreSQL names the
    constraint, SQLite its columns (``table.column``, in the constraint's order)."""
    message = str(exc.orig)
    return constraint in message or f"UNIQUE constraint failed: {', '.join(columns)}" in message
