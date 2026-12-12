"""The audit log: who may write ``cli``, addresses of a purged tenant, killed media tools.

Revision ID: 0015_audit_hardening
Revises: 0014_usage_sums_index

PostgreSQL:

- The trigger ``audit_log_actor`` (``BEFORE INSERT`` on ``audit_log``): a row of the actor
  kind ``cli`` (an operator's command) is written by the table's owner only; any other role
  gets ``insufficient_privilege``. Existing rows are not looked at again.
- ``audit_log_clear_addresses(tenant uuid)``, ``SECURITY DEFINER``: sets ``ip`` to null in the
  rows of one tenant, only while that tenant is being purged or has been; returns how many
  rows it changed. The only change of an audit row a service can cause. The housekeeper's role
  may set a tenant's status, so the condition alone does not bind it: a call that changed rows
  writes an ``audit_log.addresses_cleared`` row (tenant, count, the calling role) itself.
- ``audit_media_tool_killed(tenant uuid, job uuid, reason text)``, ``SECURITY DEFINER``:
  writes one ``media.tool_killed`` row for a running job of the tenant, at most 10 an hour
  for a tenant; returns whether it wrote one. The media worker's role has no other way into
  the audit log.

Both functions have a fixed ``search_path``; ``EXECUTE`` is revoked from ``PUBLIC`` and granted
by ``store.roles``. SQLite has neither roles nor stored functions: the repository does the same
steps there (``store.repos.audit``), and nothing limits who writes ``cli`` (one process, one
user).

Both dialects: the addresses in the rows of tenants purged before this revision are cleared.
The downgrade drops the trigger and the functions; cleared addresses do not come back.
"""

from __future__ import annotations

from alembic import op

revision = "0015_audit_hardening"
down_revision = "0014_usage_sums_index"
branch_labels = None
depends_on = None

ACTOR_FUNCTION = """
CREATE FUNCTION audit_log_check_actor() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NEW.actor_kind = 'cli' AND NOT (
        SELECT pg_has_role(current_user, c.relowner, 'USAGE') FROM pg_class c WHERE c.oid = TG_RELID
    ) THEN
        RAISE EXCEPTION 'permission denied: only the schema owner writes audit rows of the kind cli'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END
$$
"""

ACTOR_TRIGGER = """
CREATE TRIGGER audit_log_actor BEFORE INSERT ON audit_log
FOR EACH ROW EXECUTE FUNCTION audit_log_check_actor()
"""

CLEAR_FUNCTION = """
CREATE FUNCTION audit_log_clear_addresses(tenant uuid) RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    changed integer;
BEGIN
    UPDATE public.audit_log a SET ip = NULL
    WHERE a.tenant_id = tenant AND a.ip IS NOT NULL
      AND EXISTS (SELECT 1 FROM public.tenants t WHERE t.id = tenant AND t.status IN ('deleting', 'deleted'));
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed > 0 THEN
        INSERT INTO public.audit_log (db_role, tenant_id, actor_kind, action, target_kind, target_id, details)
        VALUES (session_user, tenant, 'system', 'audit_log.addresses_cleared', 'tenant', tenant::text,
                jsonb_build_object('rows', changed));
    END IF;
    RETURN changed;
END
$$
"""

TOOL_KILLED_FUNCTION = """
CREATE FUNCTION audit_media_tool_killed(tenant uuid, job uuid, reason text) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF reason IS NULL OR reason NOT IN ('cpu', 'memory', 'output', 'timeout') THEN
        RAISE EXCEPTION 'unknown reason' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.jobs j WHERE j.tenant_id = tenant AND j.id = job AND j.status = 'running') THEN
        RETURN false;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('audit_media_tool_killed:' || tenant::text, 0));
    IF (
        SELECT count(*) FROM public.audit_log a
        WHERE a.at > now() - interval '1 hour' AND a.tenant_id = tenant AND a.action = 'media.tool_killed'
    ) >= 10 THEN
        RETURN false;
    END IF;
    INSERT INTO public.audit_log (db_role, tenant_id, actor_kind, action, target_kind, target_id, details)
    VALUES (session_user, tenant, 'system', 'media.tool_killed', 'job', job::text, jsonb_build_object('limit', reason));
    RETURN true;
END
$$
"""

FUNCTIONS = {
    "audit_log_check_actor()": ACTOR_FUNCTION,
    "audit_log_clear_addresses(uuid)": CLEAR_FUNCTION,
    "audit_media_tool_killed(uuid, uuid, text)": TOOL_KILLED_FUNCTION,
}


def upgrade() -> None:
    op.execute(
        "UPDATE audit_log SET ip = NULL WHERE ip IS NOT NULL "
        "AND tenant_id IN (SELECT id FROM tenants WHERE status = 'deleted')"
    )
    if op.get_bind().dialect.name != "postgresql":
        return
    for signature, body in FUNCTIONS.items():
        op.execute(body)
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    op.execute(ACTOR_TRIGGER)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP TRIGGER audit_log_actor ON audit_log")
    for signature in FUNCTIONS:
        op.execute(f"DROP FUNCTION {signature}")
