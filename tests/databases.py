"""The database the tests run on: PostgreSQL (the default) or SQLite.

``SPEECH_TEST_DB=sqlite`` runs the tests marked ``both_dialects`` on a SQLite file in a
temporary directory, through the same fixtures: no server is needed. Tests marked ``pg_only``
are skipped there. What the fixtures do differently is here.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import Engine, text

SELECTOR = os.environ.get("SPEECH_TEST_DB", "postgresql")
if SELECTOR not in ("postgresql", "sqlite"):
    raise RuntimeError(f"SPEECH_TEST_DB must be postgresql or sqlite, not {SELECTOR!r}")
ON_SQLITE = SELECTOR == "sqlite"

_dir: Path | None = None


def use_sqlite() -> None:
    """Point this process at a new SQLite file (before any settings are read)."""
    global _dir
    from specivo_speech.core.settings_database import accept_sqlite

    accept_sqlite()
    _dir = Path(tempfile.mkdtemp(prefix="specivo-speech-tests-"))
    os.environ["DATABASE_URL"] = f"sqlite:///{_dir / 'speech.db'}"
    for name in ("DATABASE_USER", "DATABASE_PASSWORD", "MIGRATION_DATABASE_URL", "SPEECH_TEST_POOLER"):
        os.environ.pop(name, None)


def clean_up() -> None:
    if _dir is not None:
        shutil.rmtree(_dir, ignore_errors=True)


def drop_everything(eng: Engine) -> None:
    """An empty database, as before the first migration."""
    if eng.dialect.name == "postgresql":
        with eng.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        return
    _on_sqlite_without_foreign_keys(eng, "DROP TABLE", None)


def empty(eng: Engine, tables: Sequence[str]) -> None:
    """No rows in ``tables``; their identity keys start again."""
    if eng.dialect.name == "postgresql":
        with eng.begin() as conn:
            conn.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))
        return
    _on_sqlite_without_foreign_keys(eng, "DELETE FROM", tables)


def _on_sqlite_without_foreign_keys(eng: Engine, verb: str, tables: Sequence[str] | None) -> None:
    with eng.connect() as conn:
        raw = conn.connection.cursor()  # the pragma has no effect inside a transaction
        raw.execute("PRAGMA foreign_keys=OFF")
        try:
            with conn.begin():
                found = conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'")).scalars().all()
                for name in found if tables is None else tables:
                    conn.execute(text(f"{verb} {name}"))
        finally:
            raw.execute("PRAGMA foreign_keys=ON")
            raw.close()
