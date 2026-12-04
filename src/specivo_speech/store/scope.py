"""Marks on repository functions: whose data a function may touch.

Every public function in ``store/repos/`` carries one of two marks:

- ``@tenant_scoped``: its second argument is the ``TenantContext``. The decorator checks
  the type at run time and records the tenant in a context variable for the duration of
  the call; the statement guard (``store.guard``) then requires every statement the
  function runs to be confined to that tenant. When the transaction was opened for a
  tenant (``begin(tenant)``), the call must be for the same tenant: a unit of work
  never mixes tenants. This check runs in production too.
- ``@cross_tenant``: a deliberate exception (authentication by key hash, the queue's
  claim and lease sweep, deployment-wide counts, the tenants table itself). It records
  a marker instead of a tenant; the guard lets its statements through.

A test fails when a repository function has neither mark.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any, Final, cast

from specivo_speech.core.tenant import TenantContext


class _CrossTenant:
    """The scope of a ``@cross_tenant`` function."""

    def __repr__(self) -> str:
        return "CROSS_TENANT"


CROSS_TENANT: Final = _CrossTenant()

Scope = TenantContext | _CrossTenant

_scope: ContextVar[Scope | None] = ContextVar("specivo_speech_store_scope", default=None)
_transaction: ContextVar[TenantContext | None] = ContextVar("specivo_speech_store_transaction", default=None)


class TenantMismatch(AssertionError):
    """A tenant-scoped call inside a transaction opened for another tenant."""


SCOPE_ATTR = "__store_scope__"


def current_scope() -> Scope | None:
    """The scope of the repository function running now, or None outside of one."""
    return _scope.get()


@contextmanager
def _entered(scope: Scope) -> Generator[None]:
    token = _scope.set(scope)
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def transaction_tenant(tenant: TenantContext | None) -> Generator[None]:
    """Record the tenant a transaction was opened for (``store.engine.begin``)."""
    token = _transaction.set(tenant)
    try:
        yield
    finally:
        _transaction.reset(token)


def _name(fn: Callable[..., Any]) -> str:
    return getattr(fn, "__qualname__", repr(fn))


def tenant_scoped[F: Callable[..., Any]](fn: F) -> F:
    """Mark ``fn(conn, tenant: TenantContext, ...)`` as confined to one tenant."""
    params = list(inspect.signature(fn).parameters)
    if len(params) < 2 or params[1] != "tenant":
        raise TypeError(f"{_name(fn)}: a @tenant_scoped function takes (conn, tenant, ...)")

    @wraps(fn)
    def wrapper(conn: Any, tenant: Any, *args: Any, **kwargs: Any) -> Any:
        if not isinstance(tenant, TenantContext):
            raise TypeError(f"{_name(fn)}: tenant must be a TenantContext, not {type(tenant).__name__}")
        opened_for = _transaction.get()
        if opened_for is not None and opened_for != tenant:
            raise TenantMismatch(f"{_name(fn)}: called for another tenant than its transaction's")
        with _entered(tenant):
            return fn(conn, tenant, *args, **kwargs)

    setattr(wrapper, SCOPE_ATTR, "tenant")
    return cast(F, wrapper)


def cross_tenant[F: Callable[..., Any]](fn: F) -> F:
    """Mark ``fn`` as a deliberate cross-tenant access (see the module docstring)."""

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with _entered(CROSS_TENANT):
            return fn(*args, **kwargs)

    setattr(wrapper, SCOPE_ATTR, "cross")
    return cast(F, wrapper)


def scope_of(fn: Callable[..., Any]) -> str | None:
    """``"tenant"``, ``"cross"`` or None (unmarked)."""
    return getattr(fn, SCOPE_ATTR, None)
