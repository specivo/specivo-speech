"""The audit log: who changed what (added in 0.3.0).

One append-only row per audited action (``Action``), written in the transaction of the
change it records, so a change and its row commit together. A row holds ids, the
actor, the client address and request id of an API call, and ``details``: per action an
allow-list of keys whose values are numbers, booleans, short id-like strings, or lists
and flat maps of those (``AuditEntry`` refuses anything else). Never transcript text,
file names, URLs, client references, metadata, or tenant and key names (a purge scrubs
the tenant's name; its audit rows must not keep it).

Writers: the CLI (key, tenant, retention, migration and grant changes), the API (webhook
endpoint changes, deletions, failed-key throttling, reads of the audit log) and the
housekeeper (automatic disabling of webhook endpoints, retention runs, purges), the batch
daemon (audio sent to a vendor, media tools killed for passing a limit). The database adds
``id``, ``at`` and ``db_role`` (the service roles may not set them), and on PostgreSQL refuses
the actor kind ``cli`` from any role but the schema owner (migration ``0015_audit_hardening``).
SQLite has no roles: whoever opens the file writes what it likes. Every row is also logged
(logger ``audit``), a copy outside the database.

Reading is deployment-wide (``GET /v1/admin/audit-log``, scope ``operator``;
``specivo-speech audit list``). Rows go only through ``audit_log_expire`` (migration
``0007_audit_log``; on SQLite ``expire`` does the same itself), after
``audit_settings.retention_days``, set by the schema owner (``set_retention``). A row never
changes, but for one thing: the purge of a tenant clears the client addresses in its rows
(``clear_addresses``).
"""

from __future__ import annotations

import enum
import ipaddress
import logging
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Connection, delete, func, insert, select, update

from specivo_speech.core.audit_actors import ACTOR_KINDS, SYSTEM
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import clock
from specivo_speech.store.repos._rows import all_rows
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import audit_log, audit_settings, jobs, tenants

log = logging.getLogger("audit")

MIN_RETENTION_DAYS = 30  # as ``audit_settings`` and ``audit_log_expire`` have it
_MAX_EXPIRE_BATCH = 10_000
# ``media.tool_killed`` rows of one tenant in an hour, as ``audit_media_tool_killed`` has it.
TOOL_KILLED_PER_HOUR = 10


class Action(enum.StrEnum):
    KEY_CREATED = "key.created"
    KEY_REVOKED = "key.revoked"
    KEY_LIMIT_CHANGED = "key.limit_changed"
    TENANT_CREATED = "tenant.created"
    TENANT_SUSPENDED = "tenant.suspended"
    TENANT_ACTIVATED = "tenant.activated"
    TENANT_SETTINGS_CHANGED = "tenant.settings_changed"
    TENANT_PURGE_REQUESTED = "tenant.purge_requested"
    TENANT_PURGED = "tenant.purged"
    WEBHOOK_ENDPOINT_CREATED = "webhook_endpoint.created"
    WEBHOOK_ENDPOINT_UPDATED = "webhook_endpoint.updated"
    WEBHOOK_ENDPOINT_DELETED = "webhook_endpoint.deleted"
    WEBHOOK_ENDPOINT_SECRET_ROTATED = "webhook_endpoint.secret_rotated"
    WEBHOOK_ENDPOINT_AUTO_DISABLED = "webhook_endpoint.auto_disabled"
    WEBHOOK_ENDPOINT_PREVIOUS_SECRET_REVOKED = "webhook_endpoint.previous_secret_revoked"
    FILE_DELETED = "file.deleted"
    TRANSCRIPT_DELETED = "transcript.deleted"
    JOB_DELETED = "job.deleted"
    AUTH_THROTTLED = "auth.throttled"
    AUTH_THROTTLE_SUPPRESSED = "auth.throttle_suppressed"
    AUDIT_LOG_READ = "audit_log.read"
    AUDIT_LOG_EXPIRED = "audit_log.expired"
    AUDIT_ADDRESSES_CLEARED = "audit_log.addresses_cleared"
    AUDIT_RETENTION_CHANGED = "audit_log.retention_changed"
    RETENTION_RUN = "retention.run"
    SCHEMA_MIGRATED = "schema.migrated"
    ROLES_GRANTED = "roles.granted"
    # Remote engines (added in 0.4.0).
    KEY_REMOTE_CHANGED = "key.remote_changed"
    VENDOR_CREDENTIAL_CREATED = "vendor_credential.created"
    VENDOR_CREDENTIAL_DELETED = "vendor_credential.deleted"
    REMOTE_DISPATCHED = "remote.dispatched"
    MEDIA_TOOL_KILLED = "media.tool_killed"


# The keys ``details`` may carry, per action.
DETAIL_KEYS: dict[Action, frozenset[str]] = {
    Action.KEY_CREATED: frozenset(
        {"prefix", "scopes", "operator", "expires_in_days", "requests_per_minute", "remote_allowed"}
    ),
    Action.KEY_REVOKED: frozenset({"prefix"}),
    Action.KEY_LIMIT_CHANGED: frozenset({"prefix", "requests_per_minute"}),
    Action.TENANT_CREATED: frozenset({"default_language"}),
    Action.TENANT_SUSPENDED: frozenset(),
    Action.TENANT_ACTIVATED: frozenset(),
    Action.TENANT_SETTINGS_CHANGED: frozenset(
        {
            "quotas",
            "retention",
            "egress_allow_cidrs",
            "url_fetch_prefixes",
            "remote_vendors",
            "remote_regions",
            "remote_own_credentials",
        }
    ),
    Action.TENANT_PURGE_REQUESTED: frozenset(),
    Action.TENANT_PURGED: frozenset({"receipt_id", "counts", "blobs"}),
    Action.WEBHOOK_ENDPOINT_CREATED: frozenset({"events", "enabled", "default"}),
    Action.WEBHOOK_ENDPOINT_UPDATED: frozenset({"fields", "enabled", "default"}),
    Action.WEBHOOK_ENDPOINT_DELETED: frozenset(),
    Action.WEBHOOK_ENDPOINT_SECRET_ROTATED: frozenset({"previous_revoked"}),
    Action.WEBHOOK_ENDPOINT_PREVIOUS_SECRET_REVOKED: frozenset(),
    Action.WEBHOOK_ENDPOINT_AUTO_DISABLED: frozenset({"failing_days"}),
    Action.FILE_DELETED: frozenset({"receipt_id", "files"}),
    Action.TRANSCRIPT_DELETED: frozenset({"receipt_id"}),
    Action.JOB_DELETED: frozenset({"receipt_id", "files"}),
    Action.AUTH_THROTTLED: frozenset({"wait_secs"}),
    Action.AUTH_THROTTLE_SUPPRESSED: frozenset({"rows"}),
    Action.AUDIT_LOG_READ: frozenset({"tenant_id", "action", "limit", "rows"}),
    Action.AUDIT_LOG_EXPIRED: frozenset({"rows", "retention_days"}),
    Action.AUDIT_ADDRESSES_CLEARED: frozenset({"rows"}),
    Action.AUDIT_RETENTION_CHANGED: frozenset({"retention_days"}),
    Action.RETENTION_RUN: frozenset(
        {
            "files",
            "transcripts",
            "jobs",
            "tombstones",
            "receipts",
            "idempotency_keys",
            "webhook_deliveries",
            "url_fetches_expired",
            "usage_records",
            "tenants_purged",
            "blobs_removed",
            "errors",
        }
    ),
    Action.SCHEMA_MIGRATED: frozenset({"from_revision", "to_revision"}),
    Action.ROLES_GRANTED: frozenset({"roles", "created", "passwords_set"}),
    Action.KEY_REMOTE_CHANGED: frozenset({"prefix", "remote_allowed"}),
    Action.VENDOR_CREDENTIAL_CREATED: frozenset({"vendor", "scope", "region", "endpoint_host", "replaced"}),
    Action.VENDOR_CREDENTIAL_DELETED: frozenset({"vendor", "scope"}),
    # Every time audio leaves the deployment: which job and file, to which vendor, host and
    # region, under which credential; how many chunks and milliseconds. Never the audio.
    Action.REMOTE_DISPATCHED: frozenset(
        {
            "job_id",
            "file_id",
            "vendor",
            "endpoint_host",
            "region",
            "model",
            "credential_id",
            "credential_scope",
            "chunks",
            "audio_ms",
        }
    ),
    Action.MEDIA_TOOL_KILLED: frozenset({"limit"}),
}

# A string value in ``details``: an id, a code, a name of a setting or scope; nothing a
# client wrote (those never match: no spaces, at most 64 characters).
_TOKEN = re.compile(r"^[A-Za-z0-9_.:@/+-]{1,64}$")
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_MAX_LIST = 64
_SCALARS = (bool, int, float)


class InvalidAuditEntry(ValueError):
    """An entry whose details break the allow-list (a bug, never input)."""


def _scalar(value: Any) -> bool:
    if value is None or isinstance(value, _SCALARS):
        return True
    return isinstance(value, str) and bool(_TOKEN.match(value))


def _clean(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if _scalar(value):
        return value
    if isinstance(value, (list, tuple)) and len(value) <= _MAX_LIST:
        items = [str(v) if isinstance(v, uuid.UUID) else v for v in value]
        if all(_scalar(v) for v in items):
            return items
    if isinstance(value, Mapping) and len(value) <= _MAX_LIST:
        if all(isinstance(k, str) and _NAME.match(k) and _scalar(v) for k, v in value.items()):
            return dict(value)
    raise InvalidAuditEntry("an audit detail holds something other than ids, numbers and setting names")


def _address(ip: str | None) -> str | None:
    if not ip:
        return None
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        return None  # not an address (a test client, a Unix socket): not recorded


@dataclass(frozen=True)
class AuditEntry:
    action: Action
    actor_kind: str
    tenant_id: uuid.UUID | None = None
    actor_key_id: uuid.UUID | None = None
    target_kind: str | None = None
    target_id: str | None = None
    ip: str | None = None
    request_id: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)

    def checked_details(self) -> dict[str, Any]:
        allowed = DETAIL_KEYS[Action(self.action)]
        unknown = set(self.details) - allowed
        if unknown:
            raise InvalidAuditEntry(f"details of {self.action} may not carry {sorted(unknown)}")
        return {k: _clean(v) for k, v in self.details.items()}

    def values(self) -> dict[str, Any]:
        if self.actor_kind not in ACTOR_KINDS:
            raise InvalidAuditEntry(f"unknown actor kind {self.actor_kind!r}")
        if self.target_id is not None and not _TOKEN.match(self.target_id):
            raise InvalidAuditEntry("an audit target is an id")
        return {
            "tenant_id": self.tenant_id,
            "actor_kind": self.actor_kind,
            "actor_key_id": self.actor_key_id,
            "action": str(self.action),
            "target_kind": self.target_kind,
            "target_id": self.target_id,
            "ip": _address(self.ip),
            "request_id": (self.request_id or None) and self.request_id[:128],
            "details": self.checked_details(),
        }


@cross_tenant
def record(conn: Connection, entry: AuditEntry) -> None:
    """Write ``entry`` in the caller's transaction, and log it."""
    values = entry.values()
    # Inline: no RETURNING of the generated id (only the API's role may read the log).
    conn.execute(insert(audit_log).inline().values(**values))
    _log_copy(values)


def _log_copy(values: Mapping[str, Any]) -> None:
    log.info(
        "audit action=%s actor=%s key=%s tenant=%s target=%s:%s request_id=%s",
        values["action"],
        values["actor_kind"],
        values["actor_key_id"] or "-",
        values["tenant_id"] or "-",
        values["target_kind"] or "-",
        values["target_id"] or "-",
        values["request_id"] or "-",
    )


@dataclass(frozen=True)
class AuditRow:
    id: int
    at: datetime
    db_role: str
    tenant_id: uuid.UUID | None
    actor_kind: str
    actor_key_id: uuid.UUID | None
    action: str
    target_kind: str | None
    target_id: str | None
    ip: str | None
    request_id: str | None
    details: dict[str, Any]


@dataclass(frozen=True)
class AuditFilter:
    tenant_id: uuid.UUID | None = None
    action: str | None = None
    since: datetime | None = None
    until: datetime | None = None
    before_id: int | None = None


@cross_tenant
def page(conn: Connection, where: AuditFilter, limit: int) -> list[AuditRow]:
    """Rows newest first (by id), at most ``limit``."""
    t = audit_log
    stmt = select(*t.c).order_by(t.c.id.desc()).limit(limit)
    conditions = [
        (where.tenant_id, lambda v: t.c.tenant_id == v),
        (where.action, lambda v: t.c.action == v),
        (where.since, lambda v: t.c.at >= v),
        (where.until, lambda v: t.c.at < v),
        (where.before_id, lambda v: t.c.id < v),
    ]
    for value, condition in conditions:
        if value is not None:
            stmt = stmt.where(condition(value))
    return all_rows(conn, stmt, AuditRow)


@cross_tenant
def retention_days(conn: Connection) -> int | None:
    """``audit_settings.retention_days`` (schema owner only); None when the row is missing."""
    return conn.execute(select(audit_settings.c.retention_days).where(audit_settings.c.id == 1)).scalar_one_or_none()


@cross_tenant
def set_retention(conn: Connection, days: int) -> None:
    """Keep audit rows ``days`` days (0: keep every row; else 30 to 36500). Schema owner
    only. LookupError when the settings row is missing (a schema before 0007)."""
    if days != 0 and not MIN_RETENTION_DAYS <= days <= 36500:
        raise ValueError("the audit log is kept 0 (for ever) or 30 to 36500 days")
    done = conn.execute(update(audit_settings).where(audit_settings.c.id == 1).values(retention_days=days))
    if done.rowcount != 1:
        raise LookupError("the audit settings row is missing: run `specivo-speech migrate`")


@cross_tenant
def expire(conn: Connection, batch: int) -> int:
    """Delete at most ``batch`` rows past the retention (the housekeeper); how many went.

    On PostgreSQL through the owner's function ``audit_log_expire``: no process role may
    delete audit rows itself. SQLite has neither roles nor functions: the same steps here."""
    if conn.dialect.name == "postgresql":
        return int(conn.execute(select(func.audit_log_expire(batch))).scalar_one())
    days = retention_days(conn)
    if not days:
        return 0
    days = max(days, MIN_RETENTION_DAYS)
    due = (
        select(audit_log.c.id)
        .where(audit_log.c.at < clock.now(conn) - timedelta(days=days))
        .order_by(audit_log.c.at)
        .limit(min(max(batch, 1), _MAX_EXPIRE_BATCH))
    )
    removed = conn.execute(delete(audit_log).where(audit_log.c.id.in_(due))).rowcount
    if removed:
        record(conn, AuditEntry(Action.AUDIT_LOG_EXPIRED, "system", details={"rows": removed, "retention_days": days}))
    return removed


@tenant_scoped
def clear_addresses(conn: Connection, tenant: TenantContext) -> int:
    """Clear the client addresses in the rows of a tenant that is being purged, or was; how
    many rows had one. Nothing for any other tenant. A call that changed rows leaves an
    ``audit_log.addresses_cleared`` row.

    On PostgreSQL through the owner's function ``audit_log_clear_addresses``: no process role
    may update audit rows itself. On SQLite the same steps here."""
    entry = AuditEntry(
        Action.AUDIT_ADDRESSES_CLEARED,
        SYSTEM,
        tenant_id=tenant.tenant_id,
        target_kind="tenant",
        target_id=str(tenant.tenant_id),
    )
    if conn.dialect.name == "postgresql":
        changed = int(conn.execute(select(func.audit_log_clear_addresses(tenant.tenant_id))).scalar_one())
        if changed:
            _log_copy(replace(entry, details={"rows": changed}).values())
        return changed
    purged = select(tenants.c.id).where(tenants.c.id == tenant.tenant_id, tenants.c.status.in_(("deleting", "deleted")))
    stmt = update(audit_log).where(
        audit_log.c.tenant_id == tenant.tenant_id, audit_log.c.ip.is_not(None), purged.exists()
    )
    changed = conn.execute(stmt.values(ip=None)).rowcount
    if changed:
        record(conn, replace(entry, details={"rows": changed}))
    return changed


@tenant_scoped
def record_tool_killed(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, limit: str) -> bool:
    """A ``media.tool_killed`` row for the tenant's running job: a media tool was killed for
    passing ``limit`` (``cpu``, ``memory``, ``output``, ``timeout``). False without a row when
    the tenant has ``TOOL_KILLED_PER_HOUR`` of the last hour already.

    On PostgreSQL through the owner's function ``audit_media_tool_killed``: the media worker,
    which reads clients' files, may write no other audit row. On SQLite the same steps here."""
    limit = str(limit)  # an enum's member otherwise
    entry = AuditEntry(
        Action.MEDIA_TOOL_KILLED,
        SYSTEM,
        tenant_id=tenant.tenant_id,
        target_kind="job",
        target_id=str(job_id),
        details={"limit": limit},
    )
    if conn.dialect.name == "postgresql":
        call = func.audit_media_tool_killed(tenant.tenant_id, job_id, limit)
        if written := bool(conn.execute(select(call)).scalar_one()):
            _log_copy(entry.values())
        return written
    running = select(jobs.c.id).where(
        jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == job_id, jobs.c.status == "running"
    )
    recent = select(func.count()).where(
        audit_log.c.tenant_id == tenant.tenant_id,
        audit_log.c.action == str(Action.MEDIA_TOOL_KILLED),
        audit_log.c.at > clock.now(conn) - timedelta(hours=1),
    )
    if conn.execute(running).first() is None or conn.execute(recent).scalar_one() >= TOOL_KILLED_PER_HOUR:
        return False
    record(conn, entry)
    return True
