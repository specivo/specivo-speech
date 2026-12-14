"""Tenant isolation: marking, the statement guard, the database's own refusal, the matrix.

Three layers, each tested on its own:

1. Every public repository function is marked ``@tenant_scoped`` or ``@cross_tenant``.
2. The guard refuses statements on tenant tables that are not confined to the context
   tenant, raw SQL inside repositories, and inserts for another tenant.
3. Composite foreign keys make the database refuse a row of one tenant that points at
   a row of another.

The matrix calls every tenant-scoped read and write with tenant B on tenant A's ids:
nothing is found and nothing changes.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from datetime import UTC, datetime
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import Connection, Engine, delete, insert, select, text, update
from sqlalchemy.exc import IntegrityError

from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store import guard
from specivo_speech.store.engine import abegin, async_engine, begin
from specivo_speech.store.repos import (
    audit,
    claiming,
    clock,
    consumption,
    deletions,
    expiry,
    files,
    idempotency,
    job_events,
    jobs,
    keys,
    outbox,
    parking,
    purges,
    recognize_calls,
    tenants,
    transcripts,
    url_fetches,
    usage,
    vendor_credentials,
    webhook_deliveries,
    webhook_endpoints,
    webhook_sends,
    workers,
)
from specivo_speech.store.repos._rows import identity
from specivo_speech.store.scope import cross_tenant, scope_of, tenant_scoped
from specivo_speech.store.tables import TENANT_TABLES, api_keys
from specivo_speech.store.tables import files as files_table
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.store.tables import transcripts as transcripts_table
from tests import helpers
from tests.conftest import Tenant
from tests.databases import ON_SQLITE

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

REPOSITORIES: tuple[ModuleType, ...] = (
    audit,
    claiming,
    clock,
    consumption,
    deletions,
    expiry,
    files,
    idempotency,
    job_events,
    jobs,
    keys,
    outbox,
    parking,
    purges,
    recognize_calls,
    tenants,
    transcripts,
    url_fetches,
    usage,
    vendor_credentials,
    webhook_deliveries,
    webhook_endpoints,
    webhook_sends,
    workers,
)


def _public_functions(module: ModuleType) -> list[tuple[str, object]]:
    return [
        (name, fn)
        for name, fn in vars(module).items()
        if inspect.isfunction(fn) and not name.startswith("_") and getattr(fn, "__module__", "") == module.__name__
    ]


# ---------------------------------------------------------------------------
# 1. Marking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("module", REPOSITORIES, ids=lambda m: m.__name__.rsplit(".", 1)[-1])
def test_every_repository_function_is_marked(module: ModuleType) -> None:
    unmarked = [name for name, fn in _public_functions(module) if scope_of(fn) is None]  # ty: ignore[invalid-argument-type]
    assert unmarked == []


def test_tenant_scoped_needs_the_tenant_second() -> None:
    with pytest.raises(TypeError, match="takes \\(conn, tenant"):

        @tenant_scoped
        def wrong(conn: Connection, job_id: uuid.UUID) -> None: ...


def test_tenant_scoped_refuses_anything_but_a_tenant_context(north: Tenant) -> None:
    with begin() as conn, pytest.raises(TypeError, match="TenantContext"):
        files.get(conn, north.id, uuid.uuid4())  # ty: ignore[invalid-argument-type]


def test_a_tenant_context_holds_a_uuid() -> None:
    with pytest.raises(TypeError):
        TenantContext("north")  # ty: ignore[invalid-argument-type]


def test_begin_refuses_a_bare_id(north: Tenant) -> None:
    with pytest.raises(TypeError), begin(north.id):  # ty: ignore[invalid-argument-type]
        pass


# ---------------------------------------------------------------------------
# 2. The guard
# ---------------------------------------------------------------------------


@tenant_scoped
def _run(conn: Connection, tenant: TenantContext, stmt: object) -> object:
    return conn.execute(stmt)  # ty: ignore[no-matching-overload]


def _refused(tenant: TenantContext, stmt: object, match: str) -> None:
    with begin() as conn, pytest.raises(guard.TenantGuardError, match=match):
        _run(conn, tenant, stmt)


def test_select_without_a_tenant_filter_is_refused(north: Tenant) -> None:
    _refused(north.context, select(jobs_table.c.id), "without a filter")


def test_select_filtered_on_another_tenant_is_refused(north: Tenant, south: Tenant) -> None:
    _refused(north.context, select(jobs_table.c.id).where(jobs_table.c.tenant_id == south.id), "without a filter")


def test_a_filter_under_or_does_not_count(north: Tenant) -> None:
    from sqlalchemy import or_

    stmt = select(jobs_table.c.id).where(or_(jobs_table.c.tenant_id == north.id, jobs_table.c.priority > 0))
    _refused(north.context, stmt, "without a filter")


def test_a_join_passes_through_tenant_equality(north: Tenant) -> None:
    stmt = (
        select(jobs_table.c.id)
        .join(files_table, files_table.c.tenant_id == jobs_table.c.tenant_id)
        .where(files_table.c.tenant_id == north.id)
    )
    with begin() as conn:
        _run(conn, north.context, stmt)


def test_a_join_on_ids_only_is_refused(north: Tenant) -> None:
    stmt = (
        select(jobs_table.c.id)
        .join(files_table, files_table.c.id == jobs_table.c.input_file_id)
        .where(jobs_table.c.tenant_id == north.id)
    )
    _refused(north.context, stmt, "files")


def test_a_subquery_is_checked_too(north: Tenant) -> None:
    inner = select(files_table.c.id).scalar_subquery()
    stmt = select(jobs_table.c.id).where(jobs_table.c.tenant_id == north.id, jobs_table.c.input_file_id == inner)
    _refused(north.context, stmt, "files")


def test_update_and_delete_need_the_filter(north: Tenant, south: Tenant) -> None:
    _refused(north.context, update(jobs_table).values(priority=1), "Update")
    _refused(north.context, delete(jobs_table).where(jobs_table.c.tenant_id == south.id), "Delete")


@pytest.mark.pg_only  # DELETE .. USING
def test_update_from_and_delete_using_another_table_need_its_filter(north: Tenant) -> None:
    """The extra FROM tables of UPDATE .. FROM and DELETE .. USING are checked too."""
    joined = (jobs_table.c.tenant_id == north.id, jobs_table.c.input_file_id == files_table.c.id)
    _refused(north.context, update(jobs_table).where(*joined).values(priority=1), "Update on files")
    _refused(north.context, delete(jobs_table).where(*joined), "Delete on files")
    # a value taken from another table brings that table in as well
    stmt = update(jobs_table).where(jobs_table.c.tenant_id == north.id).values(client_ref=files_table.c.filename)
    _refused(north.context, stmt, "Update on files")
    linked = (*joined, files_table.c.tenant_id == jobs_table.c.tenant_id)
    with begin() as conn:
        _run(conn, north.context, update(jobs_table).where(*linked).values(priority=1))
        _run(conn, north.context, delete(jobs_table).where(*linked))


def test_an_update_never_moves_a_row_to_another_tenant(north: Tenant, south: Tenant) -> None:
    stmt = update(jobs_table).where(jobs_table.c.tenant_id == north.id).values(tenant_id=south.id)
    _refused(north.context, stmt, "sets tenant_id")
    _refused(
        north.context,
        update(jobs_table).where(jobs_table.c.tenant_id == north.id).values(tenant_id=north.id),
        "sets tenant_id",
    )

    @cross_tenant
    def move(conn: Connection) -> None:
        conn.execute(update(jobs_table).values(tenant_id=south.id))

    with begin() as conn, pytest.raises(guard.TenantGuardError, match="sets tenant_id"):
        move(conn)


def test_a_tenant_scoped_function_reads_only_its_own_tenant_row(north: Tenant, south: Tenant) -> None:
    from specivo_speech.store.tables import tenants as tenants_table

    _refused(north.context, select(tenants_table.c.name), "tenants")
    _refused(north.context, select(tenants_table.c.name).where(tenants_table.c.id == south.id), "tenants")
    stmt = select(jobs_table.c.id).join(tenants_table, tenants_table.c.id == jobs_table.c.tenant_id)
    _refused(north.context, stmt.where(jobs_table.c.tenant_id == south.id), "without a filter")
    with begin() as conn:
        own = _run(conn, north.context, select(tenants_table.c.name).where(tenants_table.c.id == north.id))
        assert own.all() == [("north",)]  # ty: ignore[missing-attribute]
        _run(conn, north.context, stmt.where(jobs_table.c.tenant_id == north.id))


def test_a_transaction_opened_for_a_tenant_refuses_another_tenants_call(north: Tenant, south: Tenant) -> None:
    from specivo_speech.store.scope import TenantMismatch

    with begin(north.context) as conn:
        jobs.list_recent(conn, north.context)
        with pytest.raises(TenantMismatch):
            jobs.list_recent(conn, south.context)
    with begin() as conn:  # no tenant given: no check
        jobs.list_recent(conn, south.context)


async def test_the_transaction_tenant_reaches_run_sync(north: Tenant, south: Tenant) -> None:
    from specivo_speech.store.scope import TenantMismatch

    async with abegin(north.context) as conn:
        await conn.run_sync(jobs.list_recent, north.context)
        with pytest.raises(TenantMismatch):
            await conn.run_sync(jobs.list_recent, south.context)


def test_insert_must_carry_the_context_tenant(north: Tenant, south: Tenant) -> None:
    row = {**identity(new_id()), "name": "x", "prefix": "ssk_xxxxxxxx", "key_hash": "0" * 64, "scopes": []}
    _refused(north.context, insert(api_keys).values(tenant_id=south.id, **row), "another tenant")
    _refused(north.context, insert(api_keys).values(**row), "without tenant_id")


def test_raw_sql_inside_a_repository_is_refused(north: Tenant) -> None:
    _refused(north.context, text("SELECT 1"), "raw SQL")


def test_driver_sql_inside_a_repository_is_refused(north: Tenant) -> None:
    @tenant_scoped
    def driver_sql(conn: Connection, tenant: TenantContext) -> None:
        conn.exec_driver_sql("SELECT 1")

    with begin() as conn, pytest.raises(guard.TenantGuardError, match="driver-level"):
        driver_sql(conn, north.context)


def test_tenant_tables_outside_a_repository_are_refused(db: Engine) -> None:
    with begin() as conn, pytest.raises(guard.TenantGuardError, match="outside a repository"):
        conn.execute(select(jobs_table.c.id))


def test_cross_tenant_functions_pass(north: Tenant) -> None:
    @cross_tenant
    def count(conn: Connection) -> int:
        return len(conn.execute(select(jobs_table.c.id)).all())

    with begin() as conn:
        assert count(conn) == 0


def test_every_tenant_table_is_marked() -> None:
    names = {t.name for t in TENANT_TABLES}
    assert names == {
        "api_keys",
        "files",
        "jobs",
        "job_events",
        "transcripts",
        "usage_records",
        "outbox_events",
        "idempotency_keys",
        "webhook_endpoints",
        "webhook_deliveries",
        "webhook_send_buckets",
        "deletion_receipts",
        "recognize_calls",
        "url_fetches",
        "vendor_credentials",
    }
    assert all(t.info.get("tenant_scoped") for t in TENANT_TABLES)


async def test_the_guard_works_through_run_sync(north: Tenant, south: Tenant) -> None:
    """The scope is a context variable: it must reach the greenlet that runs the statement."""
    async with abegin(north.context) as conn:
        assert await conn.run_sync(files.get, north.context, uuid.uuid4()) is None
        with pytest.raises(guard.TenantGuardError):
            stmt = select(jobs_table.c.id).where(jobs_table.c.tenant_id == south.id)
            await conn.run_sync(_run, north.context, stmt)


async def test_concurrent_tasks_keep_their_own_scope(north: Tenant, south: Tenant) -> None:
    helpers_rows = []
    for tenant in (north, south):
        with begin() as conn:
            helpers_rows.append(_file(conn, tenant))

    async def read(tenant: Tenant, file_id: uuid.UUID) -> uuid.UUID | None:
        async with async_engine().connect() as conn:
            await asyncio.sleep(0)
            row = await conn.run_sync(files.get, tenant.context, file_id)
        return row.tenant_id if row else None

    found = await asyncio.gather(*(read(t, f.id) for t, f in zip((north, south), helpers_rows, strict=True)))
    assert found == [north.id, south.id]


# ---------------------------------------------------------------------------
# 3. The database refuses cross-tenant references
# ---------------------------------------------------------------------------


def _file(conn: Connection, tenant: Tenant):
    file_id = new_id()
    return files.create(
        conn, tenant.context, files.NewFile(id=file_id, blob_key=f"k/{file_id}", size=1, sha256="0" * 64)
    )


def _job(conn: Connection, tenant: Tenant, input_file_id: uuid.UUID | None = None, key_id: uuid.UUID | None = None):
    return jobs.create(
        conn,
        tenant.context,
        jobs.NewJob(id=new_id(), request={}, input_file_id=input_file_id, key_id=key_id, trace_parent=None),
    )


# SQLite does not name the foreign key that failed.
_FOREIGN_KEY = "FOREIGN KEY constraint failed" if ON_SQLITE else "fk_jobs_tenant_id"


@pytest.mark.parametrize("column", ["input_file_id", "key_id"])
def test_a_job_cannot_point_at_another_tenants_row(north: Tenant, south: Tenant, column: str) -> None:
    with begin() as conn:
        target = (
            _file(conn, south).id
            if column == "input_file_id"
            else keys.create(conn, south.context, name="k", scopes=["read"])[0].id
        )
    with guard.unguarded(), pytest.raises(IntegrityError, match=_FOREIGN_KEY), begin() as conn:
        conn.execute(
            insert(jobs_table).values(
                **identity(new_id()), tenant_id=north.id, type="transcription", request={}, **{column: target}
            )
        )


def test_a_transcript_cannot_point_at_another_tenants_job(north: Tenant, south: Tenant) -> None:
    with begin() as conn:
        job = _job(conn, south)
    values = {**identity(new_id()), "tenant_id": north.id, "job_id": job.id, "blob_key": "k", "bytes": 1, "sha256": "0"}
    with guard.unguarded(), pytest.raises(IntegrityError), begin() as conn:
        conn.execute(insert(transcripts_table).values(format_version=1, **values))


def test_a_tenant_with_data_cannot_be_deleted(north: Tenant) -> None:
    from specivo_speech.store.tables import tenants as tenants_table

    with begin() as conn:
        _file(conn, north)
    with guard.unguarded(), pytest.raises(IntegrityError), begin() as conn:
        conn.execute(delete(tenants_table).where(tenants_table.c.id == north.id))


# ---------------------------------------------------------------------------
# The matrix: tenant B on tenant A's ids
# ---------------------------------------------------------------------------


@pytest.fixture
def north_data(north: Tenant, test_settings) -> dict[str, Any]:
    with begin() as conn:
        file = _file(conn, north)
        copy_id = new_id()
        files.create_derived(
            conn,
            north.context,
            files.NewDerivedFile(
                id=copy_id,
                derived_from_id=file.id,
                role="recognition",
                blob_key=f"k/{copy_id}",
                size=1,
                sha256="0" * 64,
                media={"duration_ms": 1500},
            ),
        )
        key, _ = keys.create(conn, north.context, name="k", scopes=["batch"])
        gone = _file(conn, north)
        receipt = deletions.delete_files(conn, north.context, [gone.id], deletions.Asked("api", key_id=key.id))
        job = _job(conn, north, file.id, key.id)
        job_events.add(conn, north.context, job.id, "created")
    claimed = helpers.claim()
    transcript_id = helpers.succeed(claimed, helpers.store_of(test_settings))
    with begin() as conn:
        _job(conn, north)
    running = helpers.claim()
    with begin() as conn:
        _job(conn, north)
    helpers.fail(helpers.claim())
    failed = [j for j in _all_jobs(north) if j.status == "failed"][0]
    with begin() as conn:
        idempotency.claim(conn, north.context, IDEM, idempotency.NewClaim("h", IDEM_TOKEN, 60, 600))
        endpoint = webhook_endpoints.create(
            conn,
            north.context,
            webhook_endpoints.NewEndpoint(new_id(), "https://example.com/hook", None, ["job.succeeded"], "v1.k.s"),
        )
        event = outbox.pending(conn)[0]
        delivery = webhook_deliveries.add(
            conn,
            north.context,
            webhook_deliveries.NewDelivery(endpoint.id, event.id, "job.succeeded", job.id, "{}"),
        )
        claimed = webhook_deliveries.claim_due(conn, webhook_deliveries.ClaimLimits(10, 4, 60, 8))
        pending = files.create_pending(conn, north.context, files.NewPendingFile(id=new_id()))
        url_fetches.add(conn, north.context, pending.id, "sealed", "media.example.com")
        fetching = url_fetches.claim_due(conn, 10, 60, 3)
        credential = vendor_credentials.put(
            conn,
            north.context,
            vendor_credentials.NewCredential(new_id(), "example-cloud", "https://api.example.com/v1", "sealed"),
        )
        call_id = new_id()
        recognize_calls.reserve(conn, north.context, call_id, 1000, 600)
    return {
        "call": call_id,
        "credential": credential.id,
        "pending": pending.id,
        "fetch_lease": fetching[0].lease_token,
        "endpoint": endpoint.id,
        "delivery": delivery.id,
        "lease": claimed[0].lease_token,
        "event": event.id,
        "file": file.id,
        "key": key.id,
        "job": job.id,
        "transcript": transcript_id,
        "running": running.id,
        "failed": failed.id,
        "file_key": file.blob_key,
        "receipt": receipt.receipt_id,
        "gone": gone.id,
        "transcript_key": _transcript_key(north, transcript_id),
    }


IDEM = idempotency.KeyRef("files.create", "north-key-1")
IDEM_TOKEN = uuid.UUID("00000000-0000-4000-8000-000000000001")


def _transcript_key(tenant: Tenant, transcript_id: uuid.UUID) -> str:
    with begin() as conn:
        row = transcripts.get(conn, tenant.context, transcript_id)
    assert row is not None
    return row.blob_key


def _all_jobs(tenant: Tenant):
    with begin() as conn:
        return jobs.list_recent(conn, tenant.context)


# (function, how to call it with tenant ``t`` on north's ids ``d``, what "nothing" looks like)
MATRIX = {
    "files.get": (lambda c, t, d: files.get(c, t, d["file"]), None),
    "files.mark_deleted": (lambda c, t, d: files.mark_deleted(c, t, d["file"]), False),
    "files.delete": (lambda c, t, d: files.delete(c, t, d["file"]), False),
    "files.live_blob_keys": (lambda c, t, d: files.live_blob_keys(c, t, [d["file"]]), set()),
    "files.is_stored": (lambda c, t, d: files.is_stored(c, t, d["file"], d["file_key"]), False),
    "files.set_media": (lambda c, t, d: files.set_media(c, t, d["file"], {"duration_ms": 1}), False),
    "files.recognition_copy": (lambda c, t, d: files.recognition_copy(c, t, d["file"]), None),
    "files.derived_copies": (lambda c, t, d: files.derived_copies(c, t, [d["file"]]), []),
    "files.cascade": (lambda c, t, d: files.cascade(c, t, [d["file"]]), []),
    "deletions.delete_files": (
        lambda c, t, d: deletions.delete_files(c, t, [d["file"]], deletions.Asked("api")).receipt_id,
        None,
    ),
    "deletions.get": (lambda c, t, d: deletions.get(c, t, d["receipt"]), None),
    "deletions.delete_transcripts": (
        lambda c, t, d: deletions.delete_transcripts(c, t, [d["transcript"]], deletions.Asked("api")).receipt_id,
        None,
    ),
    "files.last_use": (lambda c, t, d: files.last_use(c, t, d["file"]), None),
    "files.expiring": (lambda c, t, d: files.expiring(c, t, 10 * 365 * 86400, 10), []),
    "files.mark_expiry_noticed": (
        lambda c, t, d: files.mark_expiry_noticed(c, t, d["file"], datetime(2100, 1, 1, tzinfo=UTC)),
        False,
    ),
    "files.extend_expiry": (
        lambda c, t, d: files.extend_expiry(c, t, d["file"], datetime(2100, 1, 1, tzinfo=UTC)),
        False,
    ),
    "files.delete_tombstones": (lambda c, t, d: files.delete_tombstones(c, t, [d["gone"]]), []),
    "expiry.delete_expired_jobs": (lambda c, t, d: expiry.delete_expired_jobs(c, t, [d["job"], d["failed"]]), []),
    "transcripts.mark_deleted": (lambda c, t, d: transcripts.mark_deleted(c, t, [d["transcript"]], by="api"), []),
    "purges.stop_jobs": (lambda c, t, d: purges.stop_jobs(c, t), 0),
    # Reads only the caller's own rows (south has its keys): run under the guard.
    "purges.has_data": (lambda c, t, d: isinstance(purges.has_data(c, t), bool), True),
    "purges.delete_data": (lambda c, t, d: purges.delete_data(c, t)["files"], 0),
    "deletions.complete": (lambda c, t, d: deletions.complete(c, t, d["receipt"], 0), False),
    "jobs.get": (lambda c, t, d: jobs.get(c, t, d["job"]), None),
    "jobs.list_recent": (lambda c, t, d: jobs.list_recent(c, t), []),
    "jobs.webhook_endpoints_of": (lambda c, t, d: jobs.webhook_endpoints_of(c, t, [d["job"]]), {}),
    "jobs.delete": (lambda c, t, d: jobs.delete(c, t, d["job"]), False),
    "jobs.retry": (lambda c, t, d: jobs.retry(c, t, d["failed"]), None),
    "jobs.set_stage": (lambda c, t, d: jobs.set_stage(c, t, d["running"], worker_id=helpers.WORKER, stage="x"), False),
    "jobs.set_stages": (
        lambda c, t, d: jobs.set_stages(
            c, t, d["running"], worker_id=helpers.WORKER, update_=jobs.StagesUpdate([], None, None)
        ),
        False,
    ),
    "jobs.set_progress": (
        lambda c, t, d: jobs.set_progress(c, t, d["running"], worker_id=helpers.WORKER, progress=0.5),
        False,
    ),
    "jobs.extend_lease": (
        lambda c, t, d: bool(jobs.extend_lease(c, t, d["running"], worker_id=helpers.WORKER, lease_secs=60)),
        False,
    ),
    "jobs.get_many": (lambda c, t, d: jobs.get_many(c, t, [d["job"], d["running"]]), []),
    "jobs.scan": (lambda c, t, d: jobs.scan(c, t, jobs.ScanBounds(), 100), []),
    "jobs.reads_file": (lambda c, t, d: jobs.reads_file(c, t, d["file"]), False),
    "jobs.producer": (lambda c, t, d: jobs.producer(c, t, d["file"], d["file"]), None),
    "jobs.timeline_files": (lambda c, t, d: jobs.timeline_files(c, t, d["transcript"], d["job"]), ()),
    "jobs.cancel": (lambda c, t, d: jobs.cancel(c, t, d["running"]), None),
    "jobs.end_cancelled": (lambda c, t, d: jobs.end_cancelled(c, t, d["running"], worker_id=helpers.WORKER), False),
    "jobs.set_warnings": (lambda c, t, d: jobs.set_warnings(c, t, d["job"], [{"code": "x", "message": "x"}]), None),
    "files.scan": (lambda c, t, d: files.scan(c, t, before=None, client_ref=None, budget=100), []),
    "files.get_many": (lambda c, t, d: files.get_many(c, t, [d["file"]]), []),
    "job_events.page_for_job": (lambda c, t, d: job_events.page_for_job(c, t, d["job"], after_id=None, limit=10), []),
    "idempotency.get": (lambda c, t, d: idempotency.get(c, t, IDEM), None),
    "idempotency.is_held": (lambda c, t, d: idempotency.is_held(c, t, IDEM), False),
    "idempotency.extend_lock": (
        lambda c, t, d: idempotency.extend_lock(c, t, IDEM, lock_token=IDEM_TOKEN, lock_secs=60),
        False,
    ),
    "idempotency.complete": (
        lambda c, t, d: idempotency.complete(
            c, t, IDEM, lock_token=IDEM_TOKEN, created=idempotency.Created("file", d["file"], 201, "h")
        ),
        False,
    ),
    "idempotency.release": (lambda c, t, d: idempotency.release(c, t, IDEM, lock_token=IDEM_TOKEN), False),
    "jobs.succeed": (lambda c, t, d: jobs.succeed(c, t, d["running"], worker_id=helpers.WORKER, result={}), False),
    "jobs.record_failure": (
        lambda c, t, d: jobs.record_failure(
            c, t, d["running"], worker_id=helpers.WORKER, failure=jobs.Failure({}, True, lambda _: 0)
        ),
        None,
    ),
    "jobs.hand_back": (lambda c, t, d: jobs.hand_back(c, t, d["running"], worker_id=helpers.WORKER), None),
    "jobs.hand_over": (
        lambda c, t, d: jobs.hand_over(c, t, d["running"], worker_id=helpers.WORKER, pool="media"),
        None,
    ),
    "jobs.recover_lease": (
        lambda c, t, d: jobs.recover_lease(c, t, d["running"], max_lease_losses=3, error={}),
        None,
    ),
    "job_events.list_for_job": (lambda c, t, d: job_events.list_for_job(c, t, d["job"]), []),
    "transcripts.get": (lambda c, t, d: transcripts.get(c, t, d["transcript"]), None),
    "transcripts.source_of_edit": (lambda c, t, d: transcripts.source_of_edit(c, t, d["transcript"]), None),
    "transcripts.blob_keys": (lambda c, t, d: transcripts.blob_keys(c, t, [d["transcript"]]), set()),
    "transcripts.expiries": (lambda c, t, d: transcripts.expiries(c, t, [d["transcript"]]), {}),
    "transcripts.is_stored": (
        lambda c, t, d: transcripts.is_stored(c, t, d["transcript"], d["transcript_key"]),
        False,
    ),
    "jobs.unfinished_ids": (lambda c, t, d: jobs.unfinished_ids(c, t, [d["running"], d["failed"]]), set()),
    "keys.list_for_tenant": (lambda c, t, d: keys.list_for_tenant(c, t), []),
    "jobs.set_audio_ms": (
        lambda c, t, d: jobs.set_audio_ms(c, t, d["running"], worker_id=helpers.WORKER, audio_ms=1),
        False,
    ),
    "usage.sums": (
        lambda c, t, d: usage.sums(c, t, datetime(2000, 1, 1, tzinfo=UTC), datetime(2100, 1, 1, tzinfo=UTC), ["kind"]),
        [],
    ),
    "consumption.open_jobs": (lambda c, t, d: consumption.open_jobs(c, t), consumption.OpenJobs()),
    "consumption.used_audio_ms": (lambda c, t, d: consumption.used_audio_ms(c, t, "month"), 0),
    "consumption.recognized_audio": (
        lambda c, t, d: consumption.recognized_audio(c, t),
        consumption.Recognized(0, 0),
    ),
    "consumption.recent_pace": (lambda c, t, d: consumption.recent_pace(c, t), None),
    "recognize_calls.settle": (lambda c, t, d: recognize_calls.settle(c, t, d["call"]), 0),
    "consumption.storage": (lambda c, t, d: consumption.storage(c, t), consumption.Storage(0, 0)),
    "recognize_calls.lock": (lambda c, t, d: recognize_calls.lock(c, t, 1), None),
    "jobs.set_reserved_bytes": (
        lambda c, t, d: jobs.set_reserved_bytes(c, t, d["running"], worker_id=helpers.WORKER, reserved_bytes=1),
        False,
    ),
    "tenants.get_own": (lambda c, t, d: tenants.get_own(c, t).name, "south"),  # ty: ignore[missing-union-attribute]
    "outbox.take": (lambda c, t, d: outbox.take(c, t, d["event"]), None),
    "outbox.mark_dispatched": (lambda c, t, d: outbox.mark_dispatched(c, t, d["event"]), False),
    "webhook_endpoints.clear_default": (lambda c, t, d: webhook_endpoints.clear_default(c, t), 0),
    "webhook_endpoints.revoke_previous_secret": (
        lambda c, t, d: webhook_endpoints.revoke_previous_secret(c, t, d["endpoint"]),
        None,
    ),
    "webhook_endpoints.get": (lambda c, t, d: webhook_endpoints.get(c, t, d["endpoint"]), None),
    "webhook_endpoints.list_for_tenant": (lambda c, t, d: webhook_endpoints.list_for_tenant(c, t), []),
    "webhook_endpoints.count": (lambda c, t, d: webhook_endpoints.count(c, t), 0),
    "webhook_endpoints.update_fields": (
        lambda c, t, d: webhook_endpoints.update_fields(c, t, d["endpoint"], {"url": "https://example.org/x"}),
        None,
    ),
    "webhook_endpoints.delete_endpoint": (
        lambda c, t, d: webhook_endpoints.delete_endpoint(c, t, d["endpoint"]),
        False,
    ),
    "webhook_endpoints.rotate_secret": (
        lambda c, t, d: webhook_endpoints.rotate_secret(
            c, t, d["endpoint"], webhook_endpoints.Rotation("v1.k.new", "v1.k.old", 60)
        ),
        None,
    ),
    "webhook_endpoints.targets": (
        lambda c, t, d: webhook_endpoints.targets(c, t, "job.succeeded", datetime.now(UTC)),
        [],
    ),
    "webhook_endpoints.record_health": (
        lambda c, t, d: webhook_endpoints.record_health(c, t, d["endpoint"], ok=False, disable_after_secs=0).disabled,
        False,
    ),
    "webhook_deliveries.get": (lambda c, t, d: webhook_deliveries.get(c, t, d["delivery"]), None),
    "webhook_deliveries.page": (
        lambda c, t, d: webhook_deliveries.page(c, t, webhook_deliveries.DeliveryFilter(), before=None, limit=10),
        [],
    ),
    "webhook_deliveries.finish": (
        lambda c, t, d: webhook_deliveries.finish(
            c,
            t,
            d["delivery"],
            lease_token=d["lease"],
            outcome=webhook_deliveries.Outcome(True, 200, None, None),
        ),
        False,
    ),
    "files.mark_fetched": (
        lambda c, t, d: files.mark_fetched(c, t, d["pending"], files.StoredContent("k/x", 1, "0" * 64)),
        False,
    ),
    "files.mark_failed": (lambda c, t, d: files.mark_failed(c, t, d["pending"]), False),
    "url_fetches.states": (lambda c, t, d: url_fetches.states(c, t, [d["pending"]]), {}),
    "url_fetches.close_for_files": (lambda c, t, d: url_fetches.close_for_files(c, t, [d["pending"]]), 0),
    "url_fetches.lease_state": (
        lambda c, t, d: url_fetches.lease_state(c, t, d["pending"], d["fetch_lease"]),
        url_fetches.GONE,
    ),
    "vendor_credentials.get_for_vendor": (
        lambda c, t, d: vendor_credentials.get_for_vendor(c, t, "example-cloud"),
        None,
    ),
    "vendor_credentials.list_own": (lambda c, t, d: vendor_credentials.list_own(c, t), []),
    "vendor_credentials.delete_own": (lambda c, t, d: vendor_credentials.delete_own(c, t, d["credential"]), None),
    "vendor_credentials.of_scope": (
        lambda c, t, d: vendor_credentials.of_scope(c, t, "example-cloud", "tenant", sealed=True),
        None,
    ),
    "vendor_credentials.by_vendor": (lambda c, t, d: vendor_credentials.by_vendor(c, t, own=True), {}),
    "keys.remote_still_allowed": (lambda c, t, d: keys.remote_still_allowed(c, t, d["key"]), False),
    "usage.remote_calls": (lambda c, t, d: usage.remote_calls(c, t, d["job"]), []),
    "audit.clear_addresses": (lambda c, t, d: audit.clear_addresses(c, t), 0),
    "audit.record_tool_killed": (lambda c, t, d: audit.record_tool_killed(c, t, d["running"], "cpu"), False),
    "url_fetches.finish": (
        lambda c, t, d: url_fetches.finish(
            c, t, d["pending"], lease_token=d["fetch_lease"], outcome=url_fetches.Outcome("timeout", None, None)
        ),
        False,
    ),
}

# Tenant-scoped functions that only add rows of the caller's own tenant.
WRITERS = {
    "files.create",
    "files.create_derived",
    "files.create_pending",
    "jobs.create",
    "job_events.add",
    "transcripts.create",
    "usage.add",
    "recognize_calls.reserve",
    "outbox.add",
    "outbox.write",
    "keys.create",
    "keys.adopt",
    "keys.touch_last_used",
    "idempotency.claim",
    "webhook_endpoints.create",
    "webhook_deliveries.add",
    "webhook_sends.take",
    "deletions.record_jobs",
    "deletions.announce_jobs",
    "deletions.record_purge",
    "url_fetches.add",
    "vendor_credentials.put",
}


def test_the_matrix_covers_every_tenant_scoped_function() -> None:
    scoped = {
        f"{m.__name__.rsplit('.', 1)[-1]}.{name}"
        for m in REPOSITORIES
        for name, fn in _public_functions(m)
        if scope_of(fn) == "tenant"  # ty: ignore[invalid-argument-type]
    }
    assert scoped == set(MATRIX) | WRITERS


@pytest.mark.parametrize("name", sorted(MATRIX))
def test_another_tenant_finds_and_changes_nothing(name: str, north_data, south: Tenant) -> None:
    call, nothing = MATRIX[name]
    with begin() as conn:
        assert call(conn, south.context, north_data) == nothing


def test_and_north_still_has_everything(north: Tenant, north_data, south: Tenant) -> None:
    for name in sorted(MATRIX):
        with begin() as conn:
            MATRIX[name][0](conn, south.context, north_data)
    with begin() as conn:
        assert files.get(conn, north.context, north_data["file"]) is not None
        assert files.get(conn, north.context, north_data["gone"]) is not None
        assert files.recognition_copy(conn, north.context, north_data["file"]) is not None
        job = jobs.get(conn, north.context, north_data["job"])
        assert job is not None and job.status == "succeeded"
        assert jobs.get(conn, north.context, north_data["failed"]) is not None
        transcript = transcripts.get(conn, north.context, north_data["transcript"])
        assert transcript is not None and transcript.deleted_at is None
        expected = {north_data["transcript"]: transcript.expires_at} if transcript.expires_at else {}
        assert transcripts.expiries(conn, north.context, [north_data["transcript"]]) == expected
        assert files.is_stored(conn, north.context, north_data["file"], north_data["file_key"])
        assert transcripts.blob_keys(conn, north.context, [north_data["transcript"]]) == {north_data["transcript_key"]}
        assert jobs.unfinished_ids(conn, north.context, [north_data["running"]]) == {north_data["running"]}
        assert len(job_events.list_for_job(conn, north.context, north_data["job"])) >= 2
        running = jobs.get(conn, north.context, north_data["running"])
        assert running is not None and (running.status, running.stage) == ("running", None)
        assert not running.cancel_requested and not job.warnings
        held = idempotency.get(conn, north.context, IDEM)
        assert held is not None and (held.state, held.lock_token) == ("in_progress", IDEM_TOKEN)
        endpoint = webhook_endpoints.get(conn, north.context, north_data["endpoint"])
        assert endpoint is not None and endpoint.url == "https://example.com/hook" and endpoint.secret == "v1.k.s"
        assert endpoint.enabled and endpoint.failing_since is None and endpoint.previous_secret is None
        delivery = webhook_deliveries.get(conn, north.context, north_data["delivery"])
        assert delivery is not None and (delivery.status, delivery.attempts) == ("pending", 1)
        assert outbox.take(conn, north.context, north_data["event"]) is not None
        credential = vendor_credentials.get_for_vendor(conn, north.context, "example-cloud")
        assert credential is not None and credential.id == north_data["credential"]


def test_touch_last_used_of_another_tenants_key_changes_nothing(north_data, south: Tenant) -> None:
    with begin() as conn:
        keys.touch_last_used(conn, south.context, north_data["key"])
    with guard.unguarded(), begin() as conn:
        assert conn.execute(select(api_keys.c.last_used_at)).scalar_one() is None
