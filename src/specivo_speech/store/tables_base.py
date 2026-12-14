"""What every table module of the schema shares: the one ``MetaData`` and its naming
convention, the tenant marker and the column helpers. The rules are in ``store.tables``."""

from __future__ import annotations

from sqlalchemy import Column, ForeignKey, MetaData, Uuid

from specivo_speech.store.types import UTCDateTime, utcnow

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

metadata = MetaData(naming_convention=NAMING_CONVENTION)

TENANT = {"tenant_scoped": True}


def check_in(column: str, values: tuple[str, ...]) -> str:
    listed = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({listed})"


def uuid_column(name: str, *, nullable: bool = True, primary_key: bool = False) -> Column:
    return Column(name, Uuid(as_uuid=True), nullable=nullable and not primary_key, primary_key=primary_key)


def created_at_column() -> Column:
    # No default: the repositories set it (the id's time; see the "Time" rule of ``store.tables``), so
    # an insert that forgets it fails instead of taking the database clock.
    return Column("created_at", UTCDateTime(), nullable=False)


def updated_at_column() -> Column:
    return Column("updated_at", UTCDateTime(), nullable=False, server_default=utcnow())


def tenant_fk() -> Column:
    return Column("tenant_id", Uuid(as_uuid=True), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False)
