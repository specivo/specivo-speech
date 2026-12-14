"""Request rate limits (per key and tenant, with the IETF headers) and the throttle of
failed key lookups per client address."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import Engine, event, update

from specivo_speech.api import proxy_hint, rate_limit
from specivo_speech.core import keys
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import keys as key_repo
from specivo_speech.store.repos import tenants
from specivo_speech.store.tables import api_keys
from tests.conftest import TEST_API_KEY, Tenant, auth_headers, other_headers, store_key
from tests.v1 import error


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class TestBuckets:
    def test_a_burst_then_the_refill(self) -> None:
        clock = FakeClock()
        buckets = rate_limit.Buckets(clock)
        limits = [rate_limit.Limit("key", "k", 2)]
        assert buckets.check(limits).allowed and buckets.check(limits).allowed
        refused = buckets.check(limits)
        assert not refused.allowed and refused.retry_after == 30  # one token per 30 seconds
        assert refused.headers["Retry-After"] == "30"
        clock.now += 30
        assert buckets.check(limits).allowed

    def test_one_empty_bucket_takes_nothing_from_the_others(self) -> None:
        clock = FakeClock()
        buckets = rate_limit.Buckets(clock)
        key, tenant = rate_limit.Limit("key", "k", 1), rate_limit.Limit("tenant", "t", 10)
        assert buckets.check([key, tenant]).allowed
        refused = buckets.check([key, tenant])
        assert not refused.allowed
        assert refused.headers["RateLimit"] == '"key";r=0;t=60, "tenant";r=9;t=6'
        assert refused.headers["RateLimit-Policy"] == '"key";q=1;w=60, "tenant";q=10;w=60'

    def test_a_changed_limit_starts_a_new_bucket(self) -> None:
        buckets = rate_limit.Buckets(FakeClock())
        assert buckets.check([rate_limit.Limit("key", "k", 1)]).allowed
        assert buckets.check([rate_limit.Limit("key", "k", 5)]).allowed

    def test_the_table_is_bounded(self) -> None:
        table: rate_limit.Table[str, int] = rate_limit.Table(max_entries=2)
        table.put("a", 1)
        table.put("b", 2)
        table.get("a")
        table.put("c", 3)
        assert (table.get("a"), table.get("b"), table.get("c"), len(table)) == (1, None, 3, 2)

    def test_still_refused_answers_as_check_and_changes_nothing(self) -> None:
        clock = FakeClock()
        buckets = rate_limit.Buckets(clock)
        key, tenant = rate_limit.Limit("key", "k", 1), rate_limit.Limit("tenant", "t", 10)
        assert buckets.still_refused([key, tenant], "key") is None  # no bucket yet, and none made
        assert len(buckets._table) == 0
        buckets.check([key, tenant])
        assert buckets.still_refused([key, tenant], "key") == buckets.check([key, tenant])
        assert buckets.still_refused([key, tenant], "tenant") is None  # the key's bucket refuses, not the tenant's
        # an outdated size of a bucket is left to ``check``, which would start a new one
        assert buckets.still_refused([key, rate_limit.Limit("tenant", "t", 5)], "key") is None
        assert buckets.check([rate_limit.Limit("tenant", "t", 10)]).headers["RateLimit"] == '"tenant";r=8;t=12'
        clock.now += 60
        assert buckets.still_refused([key, tenant], "key") is None
        assert buckets.check([key, tenant]).allowed  # the token was not taken

    @pytest.mark.parametrize(
        ("limits", "expected"),
        [
            (None, 0),
            ({}, 0),
            ({"requests_per_minute": 60}, 60),
            ({"requests_per_minute": "60"}, 0),
            ({"requests_per_minute": True}, 0),
            ({"requests_per_minute": 0}, 0),
            ({"requests_per_minute": -5}, 0),
        ],
    )
    def test_a_keys_own_limit(self, limits, expected: int) -> None:
        assert rate_limit.key_per_minute(limits) == expected


BUDGET = rate_limit.Budget(30, 3)


def _try(address: str | None, key_hash: str = "h", prefix: str = "ssk_aaaaaaaa") -> rate_limit.Attempt:
    return rate_limit.Attempt(address, key_hash, prefix)


class TestAuthThrottle:
    def test_an_address_past_its_failures_waits(self) -> None:
        clock = FakeClock()
        throttle = rate_limit.AuthThrottle(clock)
        for _ in range(3):
            assert throttle.refused(_try("198.51.100.7"), BUDGET) is None
            throttle.failed(_try("198.51.100.7"), BUDGET)
        assert throttle.refused(_try("198.51.100.7"), BUDGET) == 2
        assert throttle.refused(_try("198.51.100.8"), BUDGET) is None  # another address
        clock.now += 2
        assert throttle.refused(_try("198.51.100.7"), BUDGET) is None

    def test_failures_beyond_an_empty_bucket_do_not_lengthen_the_wait(self) -> None:
        throttle = rate_limit.AuthThrottle(FakeClock())
        for _ in range(50):
            throttle.failed(_try("198.51.100.7"), BUDGET)
        assert throttle.refused(_try("198.51.100.7"), BUDGET) == 2

    def test_another_prefix_from_the_same_address_keeps_its_budget(self) -> None:
        throttle = rate_limit.AuthThrottle(FakeClock())
        for _ in range(3):
            throttle.failed(_try("198.51.100.7", prefix="ssk_attacker"), BUDGET)
        assert throttle.refused(_try("198.51.100.7", prefix="ssk_attacker"), BUDGET) is not None
        assert throttle.refused(_try("198.51.100.7", prefix="ssk_customer"), BUDGET) is None

    def test_the_address_backstop_across_prefixes(self) -> None:
        throttle = rate_limit.AuthThrottle(FakeClock())
        for n in range(3 * rate_limit.ADDRESS_FACTOR):
            throttle.failed(_try("198.51.100.7", prefix=f"ssk_{n:08d}"), BUDGET)
        assert throttle.refused(_try("198.51.100.7", prefix="ssk_customer"), BUDGET) is not None

    def test_a_key_that_authenticated_lately_passes(self) -> None:
        clock = FakeClock()
        throttle = rate_limit.AuthThrottle(clock)
        throttle.succeeded("good-hash")
        for _ in range(3):
            throttle.failed(_try("198.51.100.7", "bad-hash"), BUDGET)
        assert throttle.refused(_try("198.51.100.7", "good-hash"), BUDGET) is None
        assert throttle.refused(_try("198.51.100.7", "other-hash"), BUDGET) is not None
        clock.now += 23 * 3600  # a nightly client
        for _ in range(3):
            throttle.failed(_try("198.51.100.7", "bad-hash"), BUDGET)
        assert throttle.refused(_try("198.51.100.7", "good-hash"), BUDGET) is None
        clock.now += 3600 + 1
        for _ in range(3):
            throttle.failed(_try("198.51.100.7", "bad-hash"), BUDGET)
        assert throttle.refused(_try("198.51.100.7", "good-hash"), BUDGET) is not None  # no longer known

    def test_a_revoked_key_loses_its_pass(self) -> None:
        throttle = rate_limit.AuthThrottle(FakeClock())
        throttle.succeeded("revoked")
        for _ in range(3):
            throttle.failed(_try("198.51.100.7", "revoked"), BUDGET)
        assert throttle.refused(_try("198.51.100.7", "revoked"), BUDGET) is not None

    def test_ipv6_counts_by_its_64(self) -> None:
        throttle = rate_limit.AuthThrottle(FakeClock())
        for host in ("2001:db8:1:2::1", "2001:db8:1:2::2", "2001:db8:1:2:ffff::9"):
            throttle.failed(_try(host), BUDGET)
        assert throttle.refused(_try("2001:db8:1:2::77"), BUDGET) is not None
        assert throttle.refused(_try("2001:db8:1:3::1"), BUDGET) is None

    @pytest.mark.parametrize(
        ("address", "expected"),
        [
            ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
            ("198.51.100.7", "198.51.100.7"),
            (None, "unknown"),
            ("", "unknown"),
            ("x" * 5000, "unknown"),  # a spoofed header never becomes a key of its own
        ],
    )
    def test_address_keys(self, address, expected: str) -> None:
        assert rate_limit.address_key(address) == expected

    def test_off(self) -> None:
        throttle = rate_limit.AuthThrottle(FakeClock())
        off = rate_limit.Budget(0, 3)
        for _ in range(100):
            throttle.failed(_try("198.51.100.7"), off)
        assert throttle.refused(_try("198.51.100.7"), off) is None


def _limit_key(tenant: Tenant, per_minute: int) -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(
            update(api_keys)
            .where(api_keys.c.tenant_id == tenant.id)
            .values(rate_limits={"requests_per_minute": per_minute})
        )


class TestOverHttp:
    async def test_a_key_past_its_limit_gets_429_with_the_headers(self, client: AsyncClient, north: Tenant) -> None:
        _limit_key(north, 2)
        first = await client.get("/v1/models", headers=auth_headers())
        assert first.status_code == 200
        assert first.headers["RateLimit-Policy"] == '"key";q=2;w=60'
        assert first.headers["RateLimit"] == '"key";r=1;t=30'
        assert (await client.get("/v1/models", headers=auth_headers())).status_code == 200
        resp = await client.get("/v1/models", headers=auth_headers())
        found = error(resp, 429)
        assert found["code"] == "rate_limited" and found["retryable"] is True
        assert resp.headers["Retry-After"] == "30"
        assert resp.headers["RateLimit"] == '"key";r=0;t=60'
        assert (await client.get("/v1/models", headers=other_headers())).status_code == 200  # another tenant

    async def test_errors_carry_the_headers_too(self, client: AsyncClient, north: Tenant) -> None:
        _limit_key(north, 5)
        resp = await client.get("/v1/jobs/not-an-id", headers=auth_headers())
        assert resp.status_code in (404, 422)
        assert resp.headers["RateLimit-Policy"] == '"key";q=5;w=60'

    async def test_an_unlimited_key_has_no_headers(self, client: AsyncClient) -> None:
        resp = await client.get("/v1/models", headers=auth_headers())
        assert "RateLimit" not in resp.headers and "RateLimit-Policy" not in resp.headers

    async def test_the_tenants_limit_counts_all_its_keys(self, client: AsyncClient, north: Tenant) -> None:
        with begin() as conn:
            tenants.set_quota(conn, north.id, "requests_per_minute", 2)
        store_key(north, "ssk_test_second_key_of_north_000000000000", ["read"], name="second")
        second = {"Authorization": "Bearer ssk_test_second_key_of_north_000000000000"}
        assert (await client.get("/v1/models", headers=auth_headers())).status_code == 200
        assert (await client.get("/v1/models", headers=second)).status_code == 200
        resp = await client.get("/v1/models", headers=auth_headers())
        assert error(resp, 429)["code"] == "rate_limited"
        assert resp.headers["RateLimit-Policy"] == '"tenant";q=2;w=60'

    async def test_the_tenant_default_from_the_settings(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "tenant_requests_per_minute", 1)
        assert (await client.get("/v1/models", headers=auth_headers())).status_code == 200
        assert error(await client.get("/v1/models", headers=auth_headers()), 429)["code"] == "rate_limited"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """One clock for the buckets and the keys refused lately."""
    fake = FakeClock()
    monkeypatch.setattr(rate_limit.BUCKETS, "_clock", fake)
    monkeypatch.setattr(rate_limit.REFUSED_KEYS, "_clock", fake)
    return fake


@pytest.fixture
def statements() -> Iterator[list[str]]:
    """Every SQL statement any engine ran, in order."""
    seen: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        seen.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    yield seen
    event.remove(Engine, "before_cursor_execute", record)


async def _get(client: AsyncClient, headers: dict[str, str] | None = None) -> Response:
    return await client.get("/v1/models", headers=headers or auth_headers())


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _refused(client: AsyncClient, north: Tenant) -> Response:
    """The key of ``auth_headers()``, limited to one request a minute, refused after a lookup."""
    _limit_key(north, 1)
    assert (await _get(client)).status_code == 200
    resp = await _get(client)
    assert resp.status_code == 429
    return resp


@pytest.mark.both_dialects
class TestRefusedWithoutALookup:
    async def test_the_same_answer_without_a_query(
        self, client: AsyncClient, north: Tenant, clock: FakeClock, statements: list[str]
    ) -> None:
        with begin() as conn:
            tenants.set_quota(conn, north.id, "requests_per_minute", 10)
        after_lookup = await _refused(client, north)
        statements.clear()
        again = await _get(client)
        assert statements == []
        assert (again.status_code, again.headers["Retry-After"]) == (429, "60")
        for name in ("Retry-After", "RateLimit", "RateLimit-Policy"):
            assert again.headers[name] == after_lookup.headers[name]
        assert error(again, 429) == error(after_lookup, 429)

    async def test_served_again_as_soon_as_a_token_is_back(
        self, client: AsyncClient, north: Tenant, clock: FakeClock
    ) -> None:
        await _refused(client, north)
        _limit_key(north, 60)
        clock.now += rate_limit.RECHECK_SECS
        for _ in range(60):
            assert (await _get(client)).status_code == 200
        assert (await _get(client)).status_code == 429
        assert (await _get(client)).status_code == 429
        clock.now += 1  # one token, well within the time a refusal is remembered
        assert (await _get(client)).status_code == 200

    async def test_wrong_keys_never_refuse_the_real_one(
        self, client: AsyncClient, north: Tenant, clock: FakeClock, test_settings, monkeypatch
    ) -> None:
        """Wrong keys with the real key's prefix: no refusal, no token, no memory."""
        monkeypatch.setattr(test_settings, "auth_failures_per_minute", 0)  # each one reaches the lookup
        _limit_key(north, 2)
        assert (await _get(client)).status_code == 200
        tracked = len(rate_limit.BUCKETS._table)
        wrong = [f"{keys.key_prefix(TEST_API_KEY)}_wrong_{n}" for n in range(30)]
        wrong += [keys.generate_key() for _ in range(30)]
        for token in wrong:
            assert error(await _get(client, _bearer(token)), 401)["code"] == "unauthorized"
        assert (len(rate_limit.BUCKETS._table), len(rate_limit.REFUSED_KEYS)) == (tracked, 0)
        resp = await _get(client)
        assert (resp.status_code, resp.headers["RateLimit"]) == (200, '"key";r=0;t=60')

    async def test_a_flood_of_wrong_keys_does_not_free_a_refused_one(
        self, client: AsyncClient, north: Tenant, clock: FakeClock, test_settings, monkeypatch, statements: list[str]
    ) -> None:
        monkeypatch.setattr(test_settings, "auth_failures_per_minute", 0)
        monkeypatch.setattr(rate_limit.BUCKETS._table, "_max", 2)
        monkeypatch.setattr(rate_limit.REFUSED_KEYS._table, "_max", 2)
        await _refused(client, north)
        for _ in range(20):
            assert (await _get(client, _bearer(keys.generate_key()))).status_code == 401
        statements.clear()
        assert (await _get(client)).status_code == 429
        assert statements == []
        # A wrong key with the refused one's prefix gets the answer of any wrong key.
        assert (await _get(client, _bearer(keys.key_prefix(TEST_API_KEY) + "_wrong"))).status_code == 401

    @pytest.mark.parametrize("how", ["revoked", "expired", "suspended"])
    async def test_a_key_that_stopped_is_401_at_once_or_within_the_recheck(
        self, client: AsyncClient, north: Tenant, clock: FakeClock, how: str
    ) -> None:
        def stop() -> None:
            with guard.unguarded(), begin() as conn:
                if how == "revoked":
                    key_repo.revoke_by_prefix(conn, keys.key_prefix(TEST_API_KEY))
                elif how == "expired":
                    past = datetime.now(UTC) - timedelta(seconds=1)
                    conn.execute(update(api_keys).where(api_keys.c.tenant_id == north.id).values(expires_at=past))
                else:
                    tenants.set_status(conn, north.id, "suspended")

        await _refused(client, north)
        stop()
        assert (await _get(client)).status_code == 429  # its bucket is empty, no lookup
        clock.now += 5  # the time the docs state
        assert (await _get(client)).status_code == 401  # long before the bucket refills
        assert len(rate_limit.REFUSED_KEYS) == 0

    async def test_a_key_not_refused_stops_on_the_next_request(
        self, client: AsyncClient, north: Tenant, clock: FakeClock
    ) -> None:
        _limit_key(north, 1)
        assert (await _get(client)).status_code == 200  # the bucket is empty now, but nothing was refused
        with guard.unguarded(), begin() as conn:
            key_repo.revoke_by_prefix(conn, keys.key_prefix(TEST_API_KEY))
        assert (await _get(client)).status_code == 401

    async def test_refusals_do_not_put_off_the_next_lookup(
        self, client: AsyncClient, north: Tenant, clock: FakeClock, statements: list[str]
    ) -> None:
        await _refused(client, north)
        statements.clear()
        for _ in range(10):
            clock.now += rate_limit.RECHECK_SECS / 4
            assert (await _get(client)).status_code == 429
        assert len([s for s in statements if "key_hash" in s]) == 2  # in two and a half rechecks

    async def test_a_changed_limit_counts_within_the_recheck(
        self, client: AsyncClient, north: Tenant, clock: FakeClock
    ) -> None:
        await _refused(client, north)
        _limit_key(north, 30)
        clock.now += rate_limit.RECHECK_SECS
        resp = await _get(client)
        assert (resp.status_code, resp.headers["RateLimit-Policy"]) == (200, '"key";q=30;w=60')

    async def test_another_address_learns_nothing_new(
        self, client: AsyncClient, north: Tenant, clock: FakeClock
    ) -> None:
        """Outside the key's networks the answer stays 403, also while the key is refused."""
        from specivo_speech.api.main import app

        with guard.unguarded(), begin() as conn:
            conn.execute(update(api_keys).where(api_keys.c.tenant_id == north.id).values(allowed_cidrs=["127.0.0.0/8"]))
        await _refused(client, north)
        transport = ASGITransport(app=app, client=("192.0.2.10", 40000))
        async with AsyncClient(transport=transport, base_url="http://test") as other:
            resp = await _get(other)
        assert error(resp, 403)["code"] == "address_not_allowed"
        assert "RateLimit" not in resp.headers

    async def test_the_tenants_bucket_counts_after_the_lookup(
        self, client: AsyncClient, north: Tenant, clock: FakeClock, statements: list[str]
    ) -> None:
        with begin() as conn:
            tenants.set_quota(conn, north.id, "requests_per_minute", 1)
        assert (await _get(client)).status_code == 200
        for _ in range(2):
            statements.clear()
            resp = await _get(client)
            assert (resp.status_code, resp.headers["RateLimit-Policy"]) == (429, '"tenant";q=1;w=60')
            assert len(statements) == 1

    async def test_the_key_itself_is_not_kept(self, client: AsyncClient, north: Tenant, clock: FakeClock) -> None:
        await _refused(client, north)
        assert list(rate_limit.REFUSED_KEYS._table._items) == [keys.hash_key(TEST_API_KEY)]
        assert TEST_API_KEY not in repr(rate_limit.REFUSED_KEYS._table._items)


class TestFailedLookups:
    @pytest.fixture
    def tight(self, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "auth_failures_per_minute", 6)
        monkeypatch.setattr(test_settings, "auth_failure_burst", 2)

    async def test_an_address_sending_bad_keys_is_throttled(self, client: AsyncClient, tight: None) -> None:
        bad = {"Authorization": "Bearer ssk_not_a_key_at_all_000000000000000000"}
        for _ in range(2):
            assert error(await client.get("/v1/models", headers=bad), 401)["code"] == "unauthorized"
        resp = await client.get("/v1/models", headers=bad)
        assert error(resp, 429)["code"] == "rate_limited"
        assert resp.headers["Retry-After"] == "10"

    async def test_a_key_that_worked_lately_still_passes(self, client: AsyncClient, tight: None) -> None:
        assert (await client.get("/v1/models", headers=auth_headers())).status_code == 200
        bad = {"Authorization": "Bearer ssk_not_a_key_at_all_000000000000000000"}
        for _ in range(3):
            await client.get("/v1/models", headers=bad)
        assert (await client.get("/v1/models", headers=auth_headers())).status_code == 200
        assert error(await client.get("/v1/models", headers=bad), 429)["code"] == "rate_limited"
        # another key, never used here, has a budget of its own prefix
        assert (await client.get("/v1/models", headers=other_headers())).status_code == 200

    async def test_other_addresses_are_not_held_back(self, client: AsyncClient, tight: None, test_settings) -> None:
        from specivo_speech.api.main import app
        from specivo_speech.core.settings import get_settings

        bad = {"Authorization": "Bearer ssk_not_a_key_at_all_000000000000000000"}
        for _ in range(3):
            await client.get("/v1/models", headers=bad)
        app.dependency_overrides[get_settings] = lambda: test_settings
        transport = ASGITransport(app=app, client=("192.0.2.10", 40000))
        async with AsyncClient(transport=transport, base_url="http://test") as other:
            assert error(await other.get("/v1/models", headers=bad), 401)["code"] == "unauthorized"

    async def test_tokens_that_cost_no_lookup_are_not_counted(self, client: AsyncClient, tight: None) -> None:
        for _ in range(5):
            assert error(await client.get("/v1/models"), 401)["code"] == "unauthorized"
            wrong = {"Authorization": "Bearer not-a-key"}
            assert error(await client.get("/v1/models", headers=wrong), 401)["code"] == "unauthorized"
        bad = {"Authorization": "Bearer ssk_not_a_key_at_all_000000000000000000"}
        assert error(await client.get("/v1/models", headers=bad), 401)["code"] == "unauthorized"

    async def test_a_proxy_that_is_not_trusted_is_warned_of(
        self, client: AsyncClient, tight: None, caplog: pytest.LogCaptureFixture
    ) -> None:
        bad = {"Authorization": "Bearer ssk_not_a_key_at_all_000000000000000000", "X-Forwarded-For": "203.0.113.77"}
        warned = lambda: [r.getMessage() for r in caplog.records if r.name == "api.auth"]  # noqa: E731
        for _ in range(2):
            await client.get("/v1/models", headers=bad)
        assert warned() == []  # not throttled yet
        for _ in range(3):
            assert (await client.get("/v1/models", headers=bad)).status_code == 429
        (message,) = warned()
        assert "FORWARDED_ALLOW_IPS" in message
        assert "203.0.113.77" not in message and "ssk_" not in message

    @pytest.mark.parametrize("trusted", [True, False])
    async def test_the_warning_follows_uvicorns_decision(
        self, client: AsyncClient, tight: None, caplog: pytest.LogCaptureFixture, trusted: bool
    ) -> None:
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

        from specivo_speech.api.main import app

        proxied = ProxyHeadersMiddleware(app, "192.0.2.1" if trusted else "127.0.0.1")  # ty: ignore[invalid-argument-type]
        transport = ASGITransport(app=proxied, client=("192.0.2.1", 40000))  # ty: ignore[invalid-argument-type]
        bad = {"Authorization": "Bearer ssk_not_a_key_at_all_000000000000000000", "X-Forwarded-For": "203.0.113.77"}
        async with AsyncClient(transport=transport, base_url="http://test") as relayed:
            for _ in range(3):
                resp = await relayed.get("/v1/models", headers=bad)
        assert resp.status_code == 429
        assert any(r.name == "api.auth" for r in caplog.records) is not trusted

    def test_the_test_key_constant(self) -> None:
        assert TEST_API_KEY.startswith("ssk_")


def test_the_proxy_warning_comes_at_most_once_an_hour(caplog: pytest.LogCaptureFixture) -> None:
    clock = FakeClock()
    hint = proxy_hint.ProxyHint(clock)
    hint.throttled("192.0.2.1", [])  # no header: no proxy
    hint.throttled("203.0.113.7", ["203.0.113.7, 192.0.2.9"])  # taken from the header: the peer is trusted
    assert caplog.records == []
    for _ in range(3):
        hint.throttled("192.0.2.1", ["203.0.113.7"])
    assert len(caplog.records) == 1
    clock.now += proxy_hint.INTERVAL_SECS
    hint.throttled("192.0.2.1", ["203.0.113.7"])
    assert len(caplog.records) == 2
