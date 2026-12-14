"""The tenant statement guard: every statement on tenant data stays inside one tenant.

``install(engine)`` adds a ``before_execute`` listener that inspects each statement
before it reaches the database. The test suite installs it on every engine, so a query
that forgets its tenant fails in whatever test exercises it (repository, API or daemon
test), not only in a test written for it.

Rules, by the scope of the running repository function (``store.scope``):

- Inside a ``@tenant_scoped`` function (scope = a ``TenantContext``):
  - ``SELECT``, ``UPDATE``, ``DELETE``: every table marked ``tenant_scoped`` in a FROM
    list, as the target or in the extra FROM tables of an UPDATE or DELETE needs a
    top-level ``AND`` conjunct ``tbl.tenant_id = <bound value>`` whose value is the
    context's tenant, in the WHERE clause or a JOIN's ON clause. A joined table also
    passes through ``a.tenant_id = b.tenant_id`` when ``b`` passes. Each nested SELECT
    (subquery) is checked on its own. The ``tenants`` table counts too, with its key
    ``id`` in place of ``tenant_id`` (``info={"tenant_key": "id"}``): a tenant-scoped
    function reads only its own tenant's row.
  - ``INSERT`` into a tenant table must carry ``tenant_id`` equal to the context's
    tenant (in its values or in every parameter set).
- Inside any repository function: raw SQL (``text()``, ``exec_driver_sql``) fails, and
  so does an ``UPDATE`` of a tenant table that sets ``tenant_id`` (a row never moves to
  another tenant, also not in a ``@cross_tenant`` function).
- Inside a ``@cross_tenant`` function: no further checks.
- Outside any repository function: a statement on a tenant table fails (data access
  goes through repositories), unless the code runs in ``unguarded()`` (test set-up).
  Raw SQL is allowed there (migrations, ``TRUNCATE`` in tests).

Session state (every statement, outside ``unguarded()``): nothing may depend on the server
session, which a transaction pooler (PgBouncer) hands to other clients between
transactions. ``SET`` without ``LOCAL`` (``SET TRANSACTION`` is fine), ``SET ROLE`` and
``SET SESSION AUTHORIZATION`` (also with ``LOCAL``), ``RESET``, ``DISCARD``, ``LISTEN``
(``store.notify`` listens on a raw driver connection that never passes here), temporary
tables, ``WITH HOLD`` cursors and the session advisory locks (``pg_advisory_lock``,
``pg_try_advisory_lock`` and their ``_shared`` forms, ``pg_advisory_unlock``) fail. A
transaction-local setting is ``SET LOCAL`` or ``set_config(name, value, true)``; a lock for
a transaction is ``pg_advisory_xact_lock``; a lock across transactions is a lease row
(``store.leases``).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from sqlalchemy import Delete, Engine, Insert, Select, Update, event
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql import util as sql_util
from sqlalchemy.sql.base import _from_objects
from sqlalchemy.sql.elements import (
    BinaryExpression,
    BindParameter,
    BooleanClauseList,
    ClauseElement,
    ColumnClause,
    TextClause,
)
from sqlalchemy.sql.selectable import Alias, Join

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store import sqlite
from specivo_speech.store.scope import CROSS_TENANT, current_scope


class TenantGuardError(AssertionError):
    """A statement would touch tenant data without being confined to its tenant."""


_unguarded: ContextVar[bool] = ContextVar("specivo_speech_store_unguarded", default=False)


@contextmanager
def unguarded() -> Generator[None]:
    """Let statements outside repositories through (test set-up and inspection only)."""
    token = _unguarded.set(True)
    try:
        yield
    finally:
        _unguarded.reset(token)


_LISTENERS = (("before_execute", "_before_execute"), ("before_cursor_execute", "_before_cursor_execute"))


def install(engine: Engine) -> None:
    """Check every statement ``engine`` executes (idempotent)."""
    for name, fn in _LISTENERS:
        if not event.contains(engine, name, globals()[fn]):
            event.listen(engine, name, globals()[fn])


def uninstall(engine: Engine) -> None:
    for name, fn in _LISTENERS:
        if event.contains(engine, name, globals()[fn]):
            event.remove(engine, name, globals()[fn])


def _before_cursor_execute(conn: Any, cursor: Any, statement: Any, *rest: Any) -> None:
    if statement == sqlite.BEGIN:
        return  # ``store.sqlite`` begins every transaction, a repository's first statement too
    # ``exec_driver_sql`` skips ``before_execute``: catch it here (no compiled statement).
    context = rest[1] if len(rest) > 1 else None  # (parameters, context, executemany)
    if current_scope() is not None and getattr(context, "compiled", None) is None:
        raise TenantGuardError("driver-level SQL inside a repository function")
    if not _unguarded.get():
        check_session_safe(str(statement))


class SessionStateError(AssertionError):
    """A statement would leave state in the server session (unsafe behind a pooler)."""


# What a statement must not do: (pattern, why). Matched case-insensitively on the SQL text.
_SESSION_STATE = (
    (re.compile(r"^\s*SET\s+(?:SESSION\s+|LOCAL\s+)?(?:ROLE|SESSION\s+AUTHORIZATION)\b", re.I), "SET ROLE"),
    (re.compile(r"^\s*SET\s+(?!LOCAL\b|TRANSACTION\b)", re.I), "a session SET (use SET LOCAL or set_config)"),
    (re.compile(r"^\s*(?:RESET|DISCARD)\b", re.I), "RESET or DISCARD"),
    (re.compile(r"^\s*(?:UN)?LISTEN\b", re.I), "LISTEN outside store.notify"),
    (re.compile(r"\bCREATE\s+(?:GLOBAL\s+|LOCAL\s+)?TEMP(?:ORARY)?\s+TABLE\b", re.I), "a temporary table"),
    (re.compile(r"\bDECLARE\b.*\bWITH\s+HOLD\b", re.I | re.S), "a WITH HOLD cursor"),
    (
        re.compile(r"\bpg_(?:try_)?advisory_(?:lock|unlock)(?:_shared|_all)?\s*\(", re.I),
        "a session advisory lock (use pg_advisory_xact_lock or store.leases)",
    ),
)


def check_session_safe(statement: str) -> None:
    """Raise ``SessionStateError`` when ``statement`` would leave state in the session."""
    for pattern, what in _SESSION_STATE:
        if pattern.search(statement):
            raise SessionStateError(f"{what}: unsafe behind a transaction pooler: {statement[:120]!r}")


def _before_execute(
    conn: Any, clauseelement: Any, multiparams: Any, params: Any, execution_options: Any, *rest: Any
) -> None:
    scope = current_scope()
    if isinstance(clauseelement, (str, TextClause)):
        if scope is not None:
            raise TenantGuardError("raw SQL inside a repository function")
        return
    param_sets = _param_sets(multiparams, params)
    if scope is CROSS_TENANT:
        _check_no_tenant_move(clauseelement, param_sets)
        return
    tenant = scope if isinstance(scope, TenantContext) else None
    if tenant is None and _unguarded.get():
        return
    check_statement(clauseelement, tenant, param_sets, conn.dialect)


def _param_sets(multiparams: Any, params: Any) -> list[Mapping[str, Any]]:
    sets: list[Mapping[str, Any]] = []
    for item in multiparams or ():
        if isinstance(item, Mapping):
            sets.append(item)
        elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
            sets.extend(p for p in item if isinstance(p, Mapping))
    if isinstance(params, Mapping) and params:
        sets.append(params)
    return sets


# ---------------------------------------------------------------------------
# Statement checks
# ---------------------------------------------------------------------------


def check_statement(
    stmt: Any, tenant: TenantContext | None, param_sets: list[Mapping[str, Any]], dialect: Any = None
) -> None:
    """Raise ``TenantGuardError`` when ``stmt`` is not confined to ``tenant``.

    ``tenant`` None means "outside any repository function": then no tenant table may
    appear at all.
    """
    if isinstance(stmt, Insert):
        _check_insert(stmt, tenant, param_sets, dialect)
    if isinstance(stmt, (Update, Delete)):
        _check_no_tenant_move(stmt, param_sets)
        _check_dml(stmt, tenant)
    for element in visitors.iterate(stmt):
        if isinstance(element, Select):
            _check_select(element, tenant)


def _check_dml(stmt: Update | Delete, tenant: TenantContext | None) -> None:
    """The target and the extra FROM tables (``UPDATE .. FROM``, ``DELETE .. USING``)."""
    leaves: list[Any] = []
    conjuncts = _conjuncts(stmt.whereclause)
    for from_ in _dml_froms(stmt):
        _flatten(from_, leaves, conjuncts)
    _check_froms(leaves, conjuncts, tenant, type(stmt).__name__)


def _dml_froms(stmt: Update | Delete) -> list[Any]:
    """The target plus every table the WHERE clause or the SET values bring in.

    The same set SQLAlchemy renders as ``UPDATE .. FROM`` / ``DELETE .. USING``
    (``DMLState._make_extra_froms``).
    """
    tables = list(sql_util.tables_from_leftmost(stmt.table))
    froms: list[Any] = list(tables)
    seen: set[Any] = set(tables)
    consider = list(stmt._where_criteria)
    values = getattr(stmt, "_values", None) or {}
    consider += [v for v in values.values() if isinstance(v, ClauseElement)]
    for crit in consider:
        for item in _from_objects(crit):
            if not seen.intersection(item._cloned_set):
                froms.append(item)
            seen.update(item._cloned_set)
    return froms


def _check_no_tenant_move(stmt: Any, param_sets: list[Mapping[str, Any]]) -> None:
    """Refuse an UPDATE of a tenant table whose SET list contains ``tenant_id``."""
    if not isinstance(stmt, Update) or not _is_tenant_table(stmt.table):
        return
    keys = list(stmt._values or {}) + [k for k, _ in (stmt._ordered_values or ())]
    keys += [k for p in param_sets for k in p]
    if any(getattr(k, "key", k) == "tenant_id" for k in keys):
        raise TenantGuardError(f"UPDATE of {_name(stmt.table)} sets tenant_id")


def _base(from_: Any) -> Any:
    return from_.element if isinstance(from_, Alias) else from_


def _is_tenant_table(from_: Any) -> bool:
    info = getattr(_base(from_), "info", None)
    return bool(info and info.get("tenant_scoped"))


def _tenant_key(from_: Any) -> str | None:
    """The column naming a row's tenant: ``tenant_id``, or ``id`` of ``tenants``."""
    info = getattr(_base(from_), "info", None) or {}
    if info.get("tenant_scoped"):
        return "tenant_id"
    return info.get("tenant_key")


def _name(from_: Any) -> str:
    return str(getattr(from_, "name", from_))


def _check_insert(
    stmt: Insert, tenant: TenantContext | None, param_sets: list[Mapping[str, Any]], dialect: Any
) -> None:
    key = _tenant_key(stmt.table)
    if key is None or (tenant is None and not _is_tenant_table(stmt.table)):
        return
    if tenant is None:
        raise TenantGuardError(f"INSERT into {_name(stmt.table)} outside a repository function")
    values: list[Any] = []
    compiled = stmt.compile(dialect=dialect).params
    if key in compiled and compiled[key] is not None:
        values.append(compiled[key])
    values += [p[key] for p in param_sets if key in p]
    if not values:
        raise TenantGuardError(f"INSERT into {_name(stmt.table)} without {key}")
    if any(v != tenant.tenant_id for v in values):
        raise TenantGuardError(f"INSERT into {_name(stmt.table)} for another tenant")


def _check_select(stmt: Select, tenant: TenantContext | None) -> None:
    leaves: list[Any] = []
    conjuncts = _conjuncts(stmt.whereclause)
    for from_ in stmt.get_final_froms():
        _flatten(from_, leaves, conjuncts)
    _check_froms(leaves, conjuncts, tenant, "SELECT")


def _flatten(from_: Any, leaves: list[Any], conjuncts: list[Any]) -> None:
    if isinstance(from_, Join):
        _flatten(from_.left, leaves, conjuncts)
        _flatten(from_.right, leaves, conjuncts)
        conjuncts.extend(_conjuncts(from_.onclause))
    else:
        leaves.append(from_)


def _conjuncts(clause: Any) -> list[Any]:
    """The top-level AND terms of ``clause``."""
    if clause is None:
        return []
    if isinstance(clause, BooleanClauseList) and clause.operator is operators.and_:
        out: list[Any] = []
        for term in clause.clauses:
            out.extend(_conjuncts(term))
        return out
    return [clause]


def _tenant_column_of(expr: Any, leaves: list[Any]) -> Any:
    """The leaf whose tenant column (``_tenant_key``) ``expr`` is, or None."""
    if isinstance(expr, ColumnClause):
        for leaf in leaves:
            if expr.table is leaf and expr.name == _tenant_key(leaf):
                return leaf
    return None


def _bound_value(expr: Any) -> Any:
    if isinstance(expr, BindParameter):
        return expr.effective_value
    return _NO_VALUE


_NO_VALUE = object()


def _equalities(conjuncts: list[Any]) -> list[tuple[Any, Any]]:
    return [(c.left, c.right) for c in conjuncts if isinstance(c, BinaryExpression) and c.operator is operators.eq]


def _passing(leaves: list[Any], conjuncts: list[Any], tenant_id: uuid.UUID) -> set[int]:
    """Ids of the leaves confined to ``tenant_id`` by the conjuncts."""
    pairs = _equalities(conjuncts)
    passing = {id(leaf) for leaf in _bound_to(leaves, pairs, tenant_id)}
    links = _tenant_links(leaves, pairs)
    changed = True
    while changed:
        reached = {id(x) for x, y in links if id(y) in passing} - passing
        passing |= reached
        changed = bool(reached)
    return passing


def _bound_to(leaves: list[Any], pairs: list[tuple[Any, Any]], tenant_id: uuid.UUID) -> list[Any]:
    """Leaves with a conjunct ``leaf.tenant_id = <bind equal to tenant_id>``."""
    found = []
    for left, right in pairs:
        for col, other in ((left, right), (right, left)):
            leaf = _tenant_column_of(col, leaves)
            if leaf is not None and _bound_value(other) == tenant_id:
                found.append(leaf)
    return found


def _tenant_links(leaves: list[Any], pairs: list[tuple[Any, Any]]) -> list[tuple[Any, Any]]:
    """(a, b) for every conjunct ``a.tenant_id = b.tenant_id``, in both directions."""
    links = []
    for left, right in pairs:
        a, b = _tenant_column_of(left, leaves), _tenant_column_of(right, leaves)
        if a is not None and b is not None:
            links += [(a, b), (b, a)]
    return links


def _check_froms(leaves: list[Any], conjuncts: list[Any], tenant: TenantContext | None, what: str) -> None:
    if tenant is None:
        # Outside repositories: tenant data is refused; the tenants table is not.
        outside = [leaf for leaf in leaves if _is_tenant_table(leaf)]
        if outside:
            raise TenantGuardError(f"{what} on {_name(outside[0])} outside a repository function")
        return
    scoped = [leaf for leaf in leaves if _tenant_key(leaf) is not None]
    if not scoped:
        return
    passing = _passing(leaves, conjuncts, tenant.tenant_id)
    for leaf in scoped:
        if id(leaf) not in passing:
            raise TenantGuardError(f"{what} on {_name(leaf)} without a filter on the context tenant")
