"""The tenant statement guard: every statement on tenant data stays inside one tenant.

``install(engine)`` adds a ``before_execute`` listener that inspects each statement
before it reaches the database. The test suite installs it on every engine, so a query
that forgets its tenant fails in whatever test exercises it (repository, API or daemon
test), not only in a test written for it.

Rules, by the scope of the running repository function (``store.scope``):

- Inside a ``@tenant_scoped`` function (scope = a ``TenantContext``):
  - ``SELECT``, ``UPDATE``, ``DELETE``: every table marked ``tenant_scoped`` in a FROM
    list or as the target needs a top-level ``AND`` conjunct ``tbl.tenant_id = <bound
    value>`` whose value is the context's tenant, in the WHERE clause or a JOIN's ON
    clause. A joined table also passes through ``a.tenant_id = b.tenant_id`` when ``b``
    passes. Each nested SELECT (subquery) is checked on its own.
  - ``INSERT`` into a tenant table must carry ``tenant_id`` equal to the context's
    tenant (in its values or in every parameter set).
- Inside any repository function: raw SQL (``text()``, ``exec_driver_sql``) fails.
- Inside a ``@cross_tenant`` function: no further checks.
- Outside any repository function: a statement on a tenant table fails (data access
  goes through repositories), unless the code runs in ``unguarded()`` (test set-up).
  Raw SQL is allowed there (migrations, ``TRUNCATE`` in tests).
"""

from __future__ import annotations

import uuid
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from sqlalchemy import Delete, Engine, Insert, Select, Update, event
from sqlalchemy.sql import operators, visitors
from sqlalchemy.sql.elements import BinaryExpression, BindParameter, BooleanClauseList, ColumnClause, TextClause
from sqlalchemy.sql.selectable import Alias, FromClause, Join

from specivo_speech.core.tenant import TenantContext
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
    # ``exec_driver_sql`` skips ``before_execute``: catch it here (no compiled statement).
    context = rest[1] if len(rest) > 1 else None  # (parameters, context, executemany)
    if current_scope() is not None and getattr(context, "compiled", None) is None:
        raise TenantGuardError("driver-level SQL inside a repository function")


def _before_execute(
    conn: Any, clauseelement: Any, multiparams: Any, params: Any, execution_options: Any, *rest: Any
) -> None:
    scope = current_scope()
    if isinstance(clauseelement, (str, TextClause)):
        if scope is not None:
            raise TenantGuardError("raw SQL inside a repository function")
        return
    if scope is CROSS_TENANT:
        return
    tenant = scope if isinstance(scope, TenantContext) else None
    if tenant is None and _unguarded.get():
        return
    check_statement(clauseelement, tenant, _param_sets(multiparams, params), conn.dialect)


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
        target = stmt.table
        if isinstance(target, FromClause):
            _check_froms([target], _conjuncts(stmt.whereclause), tenant, type(stmt).__name__)
    for element in visitors.iterate(stmt):
        if isinstance(element, Select):
            _check_select(element, tenant)


def _is_tenant_table(from_: Any) -> bool:
    base = from_.element if isinstance(from_, Alias) else from_
    info = getattr(base, "info", None)
    return bool(info and info.get("tenant_scoped"))


def _name(from_: Any) -> str:
    return str(getattr(from_, "name", from_))


def _check_insert(
    stmt: Insert, tenant: TenantContext | None, param_sets: list[Mapping[str, Any]], dialect: Any
) -> None:
    if not _is_tenant_table(stmt.table):
        return
    if tenant is None:
        raise TenantGuardError(f"INSERT into {_name(stmt.table)} outside a repository function")
    values: list[Any] = []
    compiled = stmt.compile(dialect=dialect).params
    if "tenant_id" in compiled and compiled["tenant_id"] is not None:
        values.append(compiled["tenant_id"])
    values += [p["tenant_id"] for p in param_sets if "tenant_id" in p]
    if not values:
        raise TenantGuardError(f"INSERT into {_name(stmt.table)} without tenant_id")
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
    """The leaf whose ``tenant_id`` column ``expr`` is, or None."""
    if isinstance(expr, ColumnClause) and expr.name == "tenant_id":
        for leaf in leaves:
            if expr.table is leaf:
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
    scoped = [leaf for leaf in leaves if _is_tenant_table(leaf)]
    if not scoped:
        return
    if tenant is None:
        raise TenantGuardError(f"{what} on {_name(scoped[0])} outside a repository function")
    passing = _passing(leaves, conjuncts, tenant.tenant_id)
    for leaf in scoped:
        if id(leaf) not in passing:
            raise TenantGuardError(f"{what} on {_name(leaf)} without a filter on the context tenant")
