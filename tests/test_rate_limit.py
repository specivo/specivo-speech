"""Request rate limits (per key and tenant, with the IETF headers) and the throttle of
failed key lookups per client address."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from specivo_speech.api import rate_limit
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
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
        clock.now += rate_limit.KNOWN_GOOD_SECS + 1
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

    def test_the_test_key_constant(self) -> None:
        assert TEST_API_KEY.startswith("ssk_")
