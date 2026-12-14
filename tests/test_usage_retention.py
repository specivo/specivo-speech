"""Usage records: the window they are kept for, the housekeeper's step that ends it, and what
the usage reports say about a period before it."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, insert, select, text

from specivo_speech.blob.local import LocalBlobStore
from specivo_speech.core import metrics
from specivo_speech.core.retention import usage_kept_from
from specivo_speech.core.settings import ConfigurationError, HousekeeperSettings, RetentionSettings
from specivo_speech.housekeeper.retention import RetentionReport, RetentionSweeper
from specivo_speech.store import guard
from specivo_speech.store.engine import begin, sync_engine
from specivo_speech.store.repos import consumption, tenants, usage
from specivo_speech.store.tables import usage_records
from tests import helpers
from tests.conftest import Tenant, auth_headers

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.delenv("RETENTION_USAGE_MONTHS", raising=False)
    return monkeypatch


@pytest.fixture
def small_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """The step's pages are as small as the sweeper's batch."""
    from specivo_speech.housekeeper import retention

    monkeypatch.setattr(retention, "MIN_USAGE_PAGE", 1)


def _kept_from(months: int) -> datetime:
    found = usage_kept_from(helpers.db_now(), months)
    assert found is not None
    return found


def _records(tenant: Tenant, *times: datetime, audio_ms: int = 1000, kind: str = "transcription") -> None:
    rows = [{"tenant_id": tenant.id, "kind": kind, "audio_ms": audio_ms, "at": at} for at in times]
    with guard.unguarded(), begin() as conn:
        conn.execute(insert(usage_records), rows)


def _times(tenant: Tenant) -> list[datetime]:
    with guard.unguarded(), begin() as conn:
        stmt = select(usage_records.c.at).where(usage_records.c.tenant_id == tenant.id).order_by(usage_records.c.id)
        return list(conn.execute(stmt).scalars())


def _count() -> int:
    with guard.unguarded(), begin() as conn:
        return conn.execute(select(func.count()).select_from(usage_records)).scalar_one()


def _sweeper(tmp_path: Any, months: int = 13, **options: Any) -> RetentionSweeper:
    limits = RetentionSettings(RETENTION_USAGE_MONTHS=months).retention_limits()
    return RetentionSweeper(LocalBlobStore(tmp_path), limits, **options)


def _sweep(tmp_path: Any, months: int = 13, **options: Any) -> RetentionReport:
    report = _sweeper(tmp_path, months, **options).run_once()
    assert report.failed_steps == [] and report.complete
    return report


class TestWindow:
    @pytest.mark.parametrize(
        ("now", "months", "expected"),
        [
            ("2026-12-12T10:00:00+00:00", 13, "2025-11-01T00:00:00+00:00"),
            ("2026-12-01T00:00:00+00:00", 1, "2026-11-01T00:00:00+00:00"),
            ("2027-01-31T23:59:59+00:00", 1, "2026-12-01T00:00:00+00:00"),
            ("2027-01-31T23:59:59+00:00", 12, "2026-01-01T00:00:00+00:00"),
            ("2027-01-01T06:00:00+07:00", 1, "2026-11-01T00:00:00+00:00"),  # Asia/Bangkok: still December in UTC
        ],
    )
    def test_it_starts_whole_months_before_the_current_one(self, now: str, months: int, expected: str) -> None:
        assert usage_kept_from(datetime.fromisoformat(now), months) == datetime.fromisoformat(expected)

    def test_the_setting(self, clean_env: pytest.MonkeyPatch) -> None:
        assert RetentionSettings().retention_limits().usage_months == 13
        clean_env.setenv("RETENTION_USAGE_MONTHS", "0")
        limits = RetentionSettings().retention_limits()
        assert limits.usage_months is None and usage_kept_from(datetime.now(UTC), None) is None
        clean_env.setenv("RETENTION_USAGE_MONTHS", "1")
        assert RetentionSettings().retention_limits().usage_months == 1

    @pytest.mark.parametrize("value", ["-1", "0.5", "1201", "13d"])
    def test_a_window_that_could_cut_the_current_month_is_refused(
        self, clean_env: pytest.MonkeyPatch, value: str
    ) -> None:
        clean_env.setenv("RETENTION_USAGE_MONTHS", value)
        with pytest.raises(ConfigurationError) as caught:
            HousekeeperSettings()
        assert "RETENTION_USAGE_MONTHS: a whole number of months" in str(caught.value)
        assert "the current UTC month" in str(caught.value)


class TestSweep:
    def test_old_records_of_every_tenant_go(
        self, north: Tenant, south: Tenant, tmp_path: Any, small_pages: None
    ) -> None:
        """In small pages, whatever the tenant's status; the first instant of the window stays."""
        start = _kept_from(13)
        old = [start - timedelta(days=90 - n) for n in range(5)] + [start - timedelta(microseconds=1)]
        for tenant in (north, south):
            _records(tenant, *old, start, helpers.db_now())
        with begin() as conn:
            tenants.set_status(conn, north.id, "suspended")
            tenants.mark_deleting(conn, south.id)
        counted = metrics.RETENTION_DELETED.labels("usage_records")
        before = counted._value.get()
        report = _sweep(tmp_path, batch=4)
        assert (report.tenants_purged, report.usage_records) == (1, 12)
        assert counted._value.get() - before == 12
        for tenant in (north, south):
            kept = _times(tenant)
            assert len(kept) == 2 and kept[0] == start
        assert _sweep(tmp_path, batch=4).usage_records == 0

    def test_the_run_is_audited(self, north: Tenant, tmp_path: Any) -> None:
        from tests.test_audit_log import audit_rows

        _records(north, _kept_from(13) - timedelta(days=1))
        _sweep(tmp_path)
        [row] = audit_rows("retention.run")
        assert row.details["usage_records"] == 1

    def test_the_shortest_window_keeps_what_the_quotas_sum(self, north: Tenant, tmp_path: Any) -> None:
        month = helpers.db_now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        _records(north, _kept_from(1) - timedelta(seconds=1), month - timedelta(seconds=1), month, helpers.db_now())

        def used() -> int:
            with begin(north.context) as conn:
                return consumption.used_audio_ms(conn, north.context, "month")

        assert used() == 2000
        assert _sweep(tmp_path, months=1).usage_records == 1
        assert used() == 2000 and _count() == 3

    def test_zero_keeps_them_for_ever(self, north: Tenant, tmp_path: Any) -> None:
        _records(north, datetime(2000, 1, 1, tzinfo=UTC))
        assert _sweep(tmp_path, months=0).usage_records == 0
        assert _count() == 1

    def test_records_out_of_order_do_not_hold_up_the_others(
        self, north: Tenant, tmp_path: Any, small_pages: None
    ) -> None:
        """A page with a few newer records in it (the clock was set back) is not the last."""
        now, old = helpers.db_now(), _kept_from(13) - timedelta(days=1)
        _records(north, now, now, old, old, now, old)
        assert _sweep(tmp_path, batch=3).usage_records == 3
        assert _times(north) == [now] * 3

    def test_a_small_batch_does_not_stop_at_a_few_newer_records(self, north: Tenant, tmp_path: Any) -> None:
        _records(north, *[helpers.db_now()] * 400, _kept_from(13) - timedelta(days=1))
        assert _sweep(tmp_path, batch=1).usage_records == 1

    @pytest.mark.parametrize("ahead", ["database", "process"])
    def test_one_clock_far_ahead_deletes_nothing_early(
        self, north: Tenant, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, ahead: str
    ) -> None:
        """The window goes by the earlier clock: 400 days ahead of it, neither the database's nor
        the process's clock deletes a record inside it."""
        from specivo_speech.housekeeper import retention

        days = 400
        now = helpers.db_now()
        early = now - timedelta(days=days) if ahead == "database" else now
        helpers.skew_app_clock(monkeypatch, retention, timedelta(days=-days if ahead == "database" else days))
        start = usage_kept_from(early, 13)
        assert start is not None
        _records(north, start - timedelta(seconds=1), start, now)
        assert _sweep(tmp_path).usage_records == 1
        assert _times(north)[0] == start

    def test_it_is_the_last_step(self, tmp_path: Any) -> None:
        assert [name for name, _ in _sweeper(tmp_path).steps()][-2:] == ["audit_log", "usage_records"]

    def test_two_housekeepers_at_once_delete_each_record_once(
        self, north: Tenant, tmp_path: Any, small_pages: None
    ) -> None:
        old = _kept_from(13) - timedelta(days=40)
        _records(north, *(old + timedelta(minutes=n) for n in range(200)), helpers.db_now())
        reports: list[RetentionReport] = []
        start = threading.Barrier(2)

        def run() -> None:
            start.wait()
            reports.append(_sweeper(tmp_path, batch=7).run_once())

        threads = [threading.Thread(target=run) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert [r.failed_steps for r in reports] == [[], []]
        assert sum(r.usage_records for r in reports) == 200 and _count() == 1

    def test_it_never_scans_the_table(self, north: Tenant, monkeypatch: pytest.MonkeyPatch) -> None:
        """Nothing due among 20 000 records, and a page that is: the primary key bounds both."""
        now = helpers.db_now()
        old = _kept_from(13) - timedelta(days=1)
        _records(north, *[old] * 50, *[now] * 20_000)
        with guard.unguarded(), begin() as conn:
            conn.execute(text("ANALYZE usage_records"))
        plans = _plans_of(lambda conn: usage.expire(conn, _far_past(), 0, 500))
        assert len(plans) == 1  # nothing due: one read, no DELETE
        plans += _plans_of(lambda conn: usage.expire(conn, now - timedelta(days=1), 0, 500))
        assert len(plans) == 3
        for plan in plans:
            assert "pk_usage_records" in plan or "USING INTEGER PRIMARY KEY" in plan, plan
            assert "Seq Scan on usage_records" not in plan, plan


@pytest.mark.parametrize("read", ["used_audio_ms", "recognized_audio"])
def test_the_quota_sums_read_the_index_only(north: Tenant, read: str) -> None:
    """The index holds all they read. (Whether PostgreSQL prefers it to a bitmap scan also
    depends on what was vacuumed, which a test cannot decide: that plan is switched off.)"""
    now, start = helpers.db_now(), _kept_from(6)
    for kind in ("transcription", "recognize"):
        _records(north, *(start + timedelta(minutes=n) for n in range(5000)), kind=kind)
        _records(north, *[now] * 100, kind=kind)
    if read == "used_audio_ms":
        [plan] = _plans_of(lambda conn: consumption.used_audio_ms(conn, north.context, "month"), north)
    else:
        [plan] = _plans_of(lambda conn: consumption.recognized_audio(conn, north.context), north)
    wanted = (
        "Index Only Scan using ix_usage_records_tenant_id_at_kind",
        "COVERING INDEX ix_usage_records_tenant_id_at_",
    )
    assert any(scan in plan for scan in wanted), plan


def _far_past() -> datetime:
    return datetime(2000, 1, 1, tzinfo=UTC)


def _plans_of(work: Any, tenant: Tenant | None = None) -> list[str]:
    """The plan of each statement ``work`` runs on ``usage_records``."""
    from sqlalchemy import event

    statements: list[tuple[str, Any]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
        statements.append((statement, parameters))

    engine = sync_engine()
    event.listen(engine, "before_cursor_execute", record)
    try:
        with begin(tenant.context if tenant else None) as conn:
            work(conn)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    explain = "EXPLAIN" if engine.dialect.name == "postgresql" else "EXPLAIN QUERY PLAN"
    with guard.unguarded(), begin() as conn:
        if tenant is not None and engine.dialect.name == "postgresql":
            conn.execute(text("SET LOCAL enable_bitmapscan = off"))
            conn.execute(text("SET LOCAL enable_seqscan = off"))
        return [
            "\n".join(str(row[-1]) for row in conn.exec_driver_sql(f"{explain} {sql}", parameters))
            for sql, parameters in statements
            if "usage_records" in sql
        ]


class TestReports:
    async def test_the_api_says_from_when_records_are_kept(self, client: AsyncClient, north: Tenant) -> None:
        _records(north, helpers.db_now())
        body = (await client.get("/v1/usage", headers=auth_headers())).json()
        assert datetime.fromisoformat(body["records_from"]) == _kept_from(13)
        assert body["data"][0]["records"] == 1
        params = {"from": "2020-01-01T00:00:00Z", "to": "2020-02-01T00:00:00Z"}
        resp = await client.get("/v1/usage", params=params, headers=auth_headers())
        assert resp.status_code == 200 and resp.json()["data"] == []
        assert resp.json()["records_from"] == body["records_from"]

    async def test_null_when_they_are_kept_for_ever(self, client: AsyncClient, test_settings: Any) -> None:
        test_settings.retention_usage_months = 0
        assert (await client.get("/v1/usage", headers=auth_headers())).json()["records_from"] is None

    def test_the_command_notes_a_period_before_the_window(
        self, north: Tenant, clean_env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from specivo_speech.cli.keys import tenants_main

        assert tenants_main(["usage", "north", "--from", "2020-01-01"]) == 0
        assert f"before {_kept_from(13):%Y-%m-%d} UTC may already be deleted" in capsys.readouterr().err
        assert tenants_main(["usage", "north"]) == 0
        assert capsys.readouterr().err == ""
        clean_env.setenv("RETENTION_USAGE_MONTHS", "0")
        assert tenants_main(["usage", "north", "--from", "2020-01-01"]) == 0
        assert capsys.readouterr().err == ""
