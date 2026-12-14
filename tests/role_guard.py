"""The role guard: every statement a process runs is within its database role's grants.

Installed on every engine of the test suite (``conftest.store_engines``), like the tenant
guard. For each statement it works out

- **which process runs it**, from the call stack (across the greenlet of an async
  connection's ``run_sync``): the innermost frame of the package outside ``store/`` and
  ``core/`` decides (``PROCESS_OF``). Code shared by processes names all of them, and the
  statement must be within the grants of each. Statements that tests or the CLI (the
  schema owner) run are not checked;
- **which privileges it needs** (``needs``): SELECT on every table it reads; INSERT,
  UPDATE (per column) or DELETE on its target; UPDATE on at least one column of every
  table it locks (``FOR UPDATE``/``FOR SHARE``: PostgreSQL asks for that); EXECUTE on
  the owner's functions (``store.roles.EXECUTE``);

and fails the test (``RoleGuardError``) when the role of ``store.roles.MATRIX`` lacks one.
So the whole suite shows the matrix is enough for what the processes do, and a query that
needs more fails the test that runs it. ``tests/test_db_roles.py`` shows the other side:
PostgreSQL refuses what the matrix leaves out.

``SPEECH_ROLE_GUARD_RECORD=<file>`` records the needs instead (JSON lines), to derive a
matrix.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import greenlet
from sqlalchemy import Engine, Select, event
from sqlalchemy.sql import util as sql_util
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import TextClause

from specivo_speech.store import roles
from specivo_speech.store.tables import metadata

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "specivo_speech"
_FUNCTIONS = sorted({function for granted in roles.EXECUTE.values() for function in granted})
_TABLES = {t.name for t in metadata.sorted_tables} | {"alembic_version"}

MEDIA_JOBS = ("media_job", "conversion_job", "edit_job", "media_steps")
INFERENCE_JOBS = ("transcribe_job", "inference", "remote_job")
AUTH = ("api/auth.py", "api/v1/security.py", "api/rate_limit.py")


class RoleGuardError(AssertionError):
    """A process ran a statement its database role may not."""


def process_of(relative: str) -> tuple[str, ...] | None:
    """The roles a module's statements must fit (all of them), or None: not a process
    module (keep looking outward)."""
    top = relative.split("/", 1)[0]
    if relative in AUTH:
        return ("api", "realtime")
    if top == "api":
        return ("api",)
    if top == "realtime":
        return ("realtime",)
    if top in ("housekeeper", "webhooks") or relative == "blob/sweep.py":
        return ("housekeeper",)
    if top == "workers":
        name = Path(relative).stem
        if name in MEDIA_JOBS:
            return ("media", "worker")
        if name in INFERENCE_JOBS:
            return ("worker",)
        return ("media", "worker")
    if top == "queue":
        return ("media", "worker")
    if top == "cli":
        return ()  # the schema owner
    return None


def _frames() -> Any:
    frame = sys._getframe(2)
    current = greenlet.getcurrent()
    while True:
        while frame is not None:
            yield frame
            frame = frame.f_back
        current = current.parent
        if current is None:
            return
        frame = current.gr_frame


def roles_of_caller() -> tuple[str, ...]:
    package = str(PACKAGE) + os.sep
    for frame in _frames():
        filename = frame.f_code.co_filename
        if filename == __file__:
            continue
        if not filename.startswith(package):
            if os.sep + "tests" + os.sep in filename:
                return ()  # a test's own statement
            continue
        relative = filename[len(package) :].replace(os.sep, "/")
        found = process_of(relative)
        if found is not None:
            return found
    return ()


_INSERT = re.compile(r"^\s*INSERT INTO (\w+) \(([^)]*)\)", re.S)
_UPDATE = re.compile(r"^\s*UPDATE (\w+) SET (.*?)(?: FROM | WHERE | RETURNING |$)", re.S)
_SET_COLUMN = re.compile(r"(?:^|, )(\w+)=")
_DELETE = re.compile(r"^\s*DELETE FROM (\w+)", re.S)
_TEXT_TABLES = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE)\s+(\w+)", re.I)
_LOCK = re.compile(r"\bFOR (?:NO KEY )?(?:UPDATE|SHARE)|\bFOR KEY SHARE", re.I)


class _Needs(dict):
    def add(self, table: str, privilege: str) -> None:
        if table in _TABLES or table in _FUNCTIONS:
            self.setdefault(table, set()).add(privilege)


def _reads(found: _Needs, sql: str, statement: Any) -> None:
    """SELECT on every table named; LOCK on every table a ``FOR UPDATE`` locks."""
    if statement is None or isinstance(statement, TextClause):
        for table in _TEXT_TABLES.findall(sql):
            found.add(table, "SELECT")
        return
    for table in sql_util.find_tables(statement, include_aliases=True, include_crud=True):
        name = getattr(table, "name", None)
        if name:
            found.add(name, "SELECT")
    for element in visitors.iterate(statement):
        if isinstance(element, Select) and element._for_update_arg is not None:
            of = element._for_update_arg.of
            for table in sql_util.find_tables(of[0]) if of else sql_util.find_tables(element):
                found.add(table.name, "LOCK")


def _insert(found: _Needs, sql: str, table: str, columns: str) -> None:
    found.setdefault(table, set()).discard("SELECT")
    for column in columns.split(","):
        found.add(table, f"INSERT({column.strip()})")
    if " RETURNING " in sql or " ON CONFLICT " in sql or re.search(r"\bSELECT\b", sql):
        found.add(table, "SELECT")
    if "DO UPDATE SET" in sql:
        for column in _SET_COLUMN.findall(sql.split("DO UPDATE SET", 1)[1]):
            found.add(table, f"UPDATE({column})")


def needs(sql: str, compiled_statement: Any) -> dict[str, set[str]]:
    """table -> privileges: ``SELECT``, ``INSERT(col)``, ``UPDATE(col)``, ``DELETE``,
    ``LOCK`` (UPDATE on some column), ``EXECUTE`` (on one of the owner's functions)."""
    found = _Needs()
    _reads(found, sql, compiled_statement)
    if (m := _INSERT.match(sql)) is not None:
        _insert(found, sql, m.group(1), m.group(2))
    elif (m := _UPDATE.match(sql)) is not None:
        for column in _SET_COLUMN.findall(m.group(2)):
            found.add(m.group(1), f"UPDATE({column})")
    elif (m := _DELETE.match(sql)) is not None:
        found.add(m.group(1), "DELETE")
    for function in _FUNCTIONS:
        if f"{function}(" in sql:
            found.add(function, "EXECUTE")
    if _LOCK.search(sql) is None:
        for privileges in found.values():
            privileges.discard("LOCK")
    return dict(found)


def missing(role: str, wanted: dict[str, set[str]]) -> list[str]:
    gaps = []
    for table, privileges in wanted.items():
        for privilege in privileges:
            if not roles.allows(role, table, privilege):
                gaps.append(f"{privilege} on {table}")
    return sorted(gaps)


_RECORD = os.environ.get("SPEECH_ROLE_GUARD_RECORD")


def _before_cursor_execute(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: Any) -> None:
    wanted_roles = roles_of_caller()
    if not wanted_roles:
        return
    compiled = getattr(context, "compiled", None)
    wanted = needs(statement, getattr(compiled, "statement", None))
    if not wanted:
        return
    if _RECORD:
        with open(_RECORD, "a") as out:
            for role in wanted_roles:
                out.write(json.dumps({"role": role, "needs": {k: sorted(v) for k, v in wanted.items()}}) + "\n")
        return
    for role in wanted_roles:
        gaps = missing(role, wanted)
        if gaps:
            raise RoleGuardError(
                f"the {role} process runs a statement its role ({roles.role_name('speech_', role)}) may not: "
                f"{', '.join(gaps)}\n{statement[:400]}"
            )


def install(engine: Engine) -> None:
    if not event.contains(engine, "before_cursor_execute", _before_cursor_execute):
        event.listen(engine, "before_cursor_execute", _before_cursor_execute)
