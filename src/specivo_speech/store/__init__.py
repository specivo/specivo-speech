"""The data layer: schema, repositories, engines and migrations.

- ``tables``: the schema (SQLAlchemy Core); ``types``: portable column types and "now".
- ``repos``: the only code that reads or writes tables. Each function takes a
  connection; functions on tenant data take a ``TenantContext`` second
  (``scope.tenant_scoped``), the few deliberate exceptions are ``scope.cross_tenant``.
- ``engine``: engines and the ``begin()`` / ``abegin()`` transactions.
- ``guard``: the statement guard that keeps every statement inside its tenant.
- ``migrate``: Alembic, migrate on start, ``specivo-speech migrate``.

Importing this package imports nothing heavy; import the submodules you need.
"""
