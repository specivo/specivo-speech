"""Repositories: the only code that reads or writes the tables.

Plain synchronous functions on a SQLAlchemy ``Connection``; the caller owns the
transaction. Every public function is marked ``@tenant_scoped`` (takes the
``TenantContext`` second) or ``@cross_tenant`` (see ``store.scope``).
"""
