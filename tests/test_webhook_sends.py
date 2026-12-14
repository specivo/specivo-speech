"""The limit of webhook `test` and `redeliver` (``WEBHOOK_SENDS_PER_MINUTE``): one bucket per
tenant in the database, whichever API process answers, and nothing taken by a call that
queues no delivery."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select, update

from specivo_speech.api import rate_limit
from specivo_speech.api.main import app
from specivo_speech.core import metrics
from specivo_speech.core.ids import new_id
from specivo_speech.core.settings import get_settings
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import clock, purges, tenants, webhook_endpoints, webhook_sends
from specivo_speech.store.repos import webhook_deliveries as webhook_deliveries_repo
from specivo_speech.store.repos.webhook_sends import Bucket
from specivo_speech.store.tables import webhook_deliveries, webhook_send_buckets
from specivo_speech.webhooks import dispatch
from tests import v1
from tests.conftest import Tenant, auth_headers, other_headers
from tests.webhooks_kit import config, local_settings, register, set_endpoint

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

RECEIVER = "http://127.0.0.1:9/hooks"  # loopback is allowed in these settings; nothing listens


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path)


def _limit(tmp_path: Any, per_minute: int) -> None:
    app.dependency_overrides[get_settings] = lambda: local_settings(tmp_path, webhook_sends_per_minute=per_minute)


async def _test(client: AsyncClient, endpoint_id: str, headers: dict[str, str] | None = None) -> Response:
    return await client.post(f"/v1/webhook-endpoints/{endpoint_id}/test", headers=headers or auth_headers())


async def _redeliver(client: AsyncClient, delivery_id: str) -> Response:
    return await client.post(f"/v1/webhook-deliveries/{delivery_id}/redeliver", headers=auth_headers())


def _count(table: Any) -> int:
    with guard.unguarded(), begin() as conn:
        return conn.execute(select(func.count()).select_from(table)).scalar_one()


def _later(tenant: Tenant, secs: float) -> None:
    """Let ``secs`` pass for the tenant's bucket."""
    with guard.unguarded(), begin() as conn:
        mine = webhook_send_buckets.c.tenant_id == tenant.id
        full_at = conn.execute(select(webhook_send_buckets.c.full_at).where(mine)).scalar_one()
        conn.execute(update(webhook_send_buckets).where(mine).values(full_at=full_at - timedelta(seconds=secs)))


# -- the limit of test and redeliver ----------------------------------------------------


async def test_test_and_redeliver_share_a_tighter_limit(client, tmp_path):
    app.dependency_overrides[get_settings] = lambda: local_settings(tmp_path, webhook_sends_per_minute=2)
    endpoint = await register(client, RECEIVER)
    first = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    assert first.status_code == 202
    assert '"webhook_sends";q=2;w=60' in first.headers["ratelimit-policy"]
    assert '"webhook_sends";r=1' in first.headers["ratelimit"]
    dispatch.deliver_due(config(schedule=()))  # nothing listens: the ping fails for good
    redelivered = await client.post(f"/v1/webhook-deliveries/{first.json()['id']}/redeliver", headers=auth_headers())
    assert redelivered.status_code == 202
    third = await client.post(f"/v1/webhook-endpoints/{endpoint['id']}/test", headers=auth_headers())
    assert v1.error(third, 429)["code"] == "rate_limited"
    assert int(third.headers["retry-after"]) >= 1 and '"webhook_sends";r=0' in third.headers["ratelimit"]
    # the other routes are not limited by it
    assert (await client.get("/v1/webhook-endpoints", headers=auth_headers())).status_code == 200


async def test_the_limit_is_per_tenant_and_can_be_off(client, tmp_path):
    app.dependency_overrides[get_settings] = lambda: local_settings(tmp_path, webhook_sends_per_minute=1)
    mine = await register(client, RECEIVER)
    theirs = await register(client, RECEIVER, headers=other_headers())
    assert (await client.post(f"/v1/webhook-endpoints/{mine['id']}/test", headers=auth_headers())).status_code == 202
    resp = await client.post(f"/v1/webhook-endpoints/{theirs['id']}/test", headers=other_headers())
    assert resp.status_code == 202
    app.dependency_overrides[get_settings] = lambda: local_settings(tmp_path, webhook_sends_per_minute=0)
    for _ in range(3):
        resp = await client.post(f"/v1/webhook-endpoints/{mine['id']}/test", headers=auth_headers())
        assert resp.status_code == 202 and "webhook_sends" not in resp.headers.get("ratelimit-policy", "")


async def test_a_send_comes_back_after_its_share_of_the_minute(client, tmp_path, north: Tenant):
    _limit(tmp_path, 2)
    endpoint = await register(client, RECEIVER)
    assert [(await _test(client, endpoint["id"])).status_code for _ in range(3)] == [202, 202, 429]
    _later(north, 31)  # a send takes 30 s to come back
    assert [(await _test(client, endpoint["id"])).status_code for _ in range(2)] == [202, 429]


async def test_the_headers_follow_the_bucket(client, tmp_path):
    _limit(tmp_path, 3)
    endpoint = await register(client, RECEIVER)
    answers = [await _test(client, endpoint["id"]) for _ in range(4)]
    assert all(a.headers["ratelimit-policy"] == '"webhook_sends";q=3;w=60' for a in answers)
    shown = [a.headers["ratelimit"].split(";") for a in answers]
    assert [s[:2] for s in shown] == [['"webhook_sends"', f"r={r}"] for r in (2, 1, 0, 0)]
    full_in = [int(s[2].removeprefix("t=")) for s in shown]
    assert 15 <= full_in[0] <= 20 < full_in[1] <= 40 < full_in[2] <= 60 and full_in[3] <= 60
    assert 1 <= int(answers[3].headers["retry-after"]) <= 20


async def test_it_is_shown_next_to_the_keys_own_limit(client, tmp_path, north: Tenant):
    from specivo_speech.store.tables import api_keys

    endpoint = await register(client, RECEIVER)
    with guard.unguarded(), begin() as conn:
        conn.execute(
            update(api_keys).where(api_keys.c.tenant_id == north.id).values(rate_limits={"requests_per_minute": 50})
        )
    _limit(tmp_path, 1)
    for status, left in ((202, 49), (429, 48)):
        resp = await _test(client, endpoint["id"])
        assert resp.status_code == status
        assert resp.headers["ratelimit-policy"] == '"key";q=50;w=60, "webhook_sends";q=1;w=60'
        assert (
            resp.headers["ratelimit"].startswith(f'"key";r={left};')
            and '"webhook_sends";r=0' in resp.headers["ratelimit"]
        )


async def test_a_changed_limit_applies_to_the_bucket_as_it_is(client, tmp_path, north: Tenant):
    endpoint = await register(client, RECEIVER)
    _limit(tmp_path, 1)
    assert [(await _test(client, endpoint["id"])).status_code for _ in range(2)] == [202, 429]
    _limit(tmp_path, 60)  # one a second from here on, none at once
    refused = await _test(client, endpoint["id"])
    assert refused.status_code == 429 and refused.headers["retry-after"] == "1"
    assert refused.headers["ratelimit-policy"].endswith("q=60;w=60")
    _later(north, 1)
    assert (await _test(client, endpoint["id"])).status_code == 202


async def test_a_limit_turned_off_and_on_again_finds_the_bucket_as_it_was(client, tmp_path, north: Tenant):
    endpoint = await register(client, RECEIVER)
    _limit(tmp_path, 1)
    assert [(await _test(client, endpoint["id"])).status_code for _ in range(2)] == [202, 429]
    _limit(tmp_path, 0)
    assert [(await _test(client, endpoint["id"])).status_code for _ in range(3)] == [202] * 3
    _limit(tmp_path, 1)  # what went out meanwhile is not counted
    assert (await _test(client, endpoint["id"])).status_code == 429
    _later(north, 60)
    assert (await _test(client, endpoint["id"])).status_code == 202


# -- across processes --------------------------------------------------------------------


async def test_another_api_process_counts_in_the_same_bucket(client, tmp_path):
    """Nothing of the count is in the process: forgetting all of it changes nothing."""
    _limit(tmp_path, 1)
    endpoint = await register(client, RECEIVER)
    assert (await _test(client, endpoint["id"])).status_code == 202
    rate_limit.clear()
    assert (await _test(client, endpoint["id"])).status_code == 429


@pytest.mark.parametrize("round_", range(3))
async def test_a_burst_sends_exactly_as_many_as_the_limit(client, tmp_path, round_):
    _limit(tmp_path, 4)
    endpoint = await register(client, RECEIVER)
    answers = await asyncio.gather(*(_test(client, endpoint["id"]) for _ in range(12)))
    assert sorted(a.status_code for a in answers) == [202] * 4 + [429] * 8
    assert _count(webhook_deliveries) == 4
    assert sorted(a.headers["ratelimit"].split(";")[1] for a in answers if a.status_code == 202) == [
        "r=0",
        "r=1",
        "r=2",
        "r=3",
    ]


def test_connections_at_once_take_each_send_once(north: Tenant, south: Tenant):
    taken: list[bool] = []
    start = threading.Barrier(8)

    def run() -> None:
        start.wait()
        for _ in range(3):
            with begin(north.context) as conn:
                taken.append(webhook_sends.take(conn, north.context, 5).left > 0)

    threads = [threading.Thread(target=run) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(taken) == 24 and taken.count(True) == 5
    with begin(south.context) as conn:
        assert webhook_sends.take(conn, south.context, 5).left == 5  # its own bucket


_PROCESS = """
import sys, uuid
from specivo_speech.core import settings_database
if sys.argv[2] == "sqlite":
    settings_database.accept_sqlite()
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import webhook_sends
tenant = TenantContext(uuid.UUID(sys.argv[1]))
sys.stdin.readline()
taken = 0
for _ in range(6):
    with begin(tenant) as conn:
        taken += webhook_sends.take(conn, tenant, 2).left > 0
print(taken)
"""


def test_two_processes_share_the_limit(north: Tenant, db):
    command = [sys.executable, "-c", _PROCESS, str(north.id), db.dialect.name]
    processes = [
        subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)  # noqa: S603
        for _ in range(2)
    ]
    found = []
    for process in processes:
        assert process.stdin is not None
        process.stdin.write("go\n")
        process.stdin.flush()
    for process in processes:
        out, _ = process.communicate(timeout=60)
        assert process.returncode == 0
        found.append(int(out))
    assert sum(found) == 2, found


# -- a call that sends nothing takes nothing ---------------------------------------------


async def _left(client: AsyncClient, endpoint_id: str) -> int:
    """The sends left, as the next call that takes one shows them (with its own)."""
    resp = await _test(client, endpoint_id)
    return int(resp.headers["ratelimit"].split(";")[1].removeprefix("r=")) + (resp.status_code == 202)


async def test_an_unknown_endpoint_or_delivery_takes_nothing(client, tmp_path):
    _limit(tmp_path, 2)
    mine = await register(client, RECEIVER)
    theirs = await register(client, RECEIVER, headers=other_headers())
    for resp in (
        await _test(client, str(uuid.uuid4())),
        await _test(client, theirs["id"]),  # another tenant's
        await _redeliver(client, str(uuid.uuid4())),
    ):
        v1.error(resp, 404)
        assert '"webhook_sends";r=2;t=0' in resp.headers["ratelimit"]
    assert _count(webhook_send_buckets) == 0
    assert await _left(client, mine["id"]) == 2


async def test_a_disabled_endpoint_takes_nothing(client, tmp_path):
    _limit(tmp_path, 2)
    endpoint = await register(client, RECEIVER)
    delivery = (await _test(client, endpoint["id"])).json()
    dispatch.deliver_due(config(schedule=()))  # it fails for good, so it may be sent again
    set_endpoint(endpoint["id"], enabled=False, disabled_reason="api")
    for resp in (await _test(client, endpoint["id"]), await _redeliver(client, delivery["id"])):
        assert v1.error(resp, 409)["code"] == "webhook_endpoint_disabled"
        assert '"webhook_sends";r=1' in resp.headers["ratelimit"]
    set_endpoint(endpoint["id"], enabled=True, disabled_reason=None)
    assert await _left(client, endpoint["id"]) == 1


async def test_a_delivery_still_pending_takes_nothing(client, tmp_path):
    _limit(tmp_path, 2)
    endpoint = await register(client, RECEIVER)
    delivery = (await _test(client, endpoint["id"])).json()
    resp = await _redeliver(client, delivery["id"])
    assert v1.error(resp, 409)["code"] == "webhook_delivery_pending"
    assert '"webhook_sends";r=1' in resp.headers["ratelimit"]
    assert await _left(client, endpoint["id"]) == 1


async def test_a_malformed_id_takes_nothing(client, tmp_path):
    _limit(tmp_path, 1)
    endpoint = await register(client, RECEIVER)
    v1.error(await _test(client, "not-an-id"), 422)
    assert await _left(client, endpoint["id"]) == 1


async def test_a_failure_while_queueing_takes_nothing(client, tmp_path, monkeypatch):
    from specivo_speech.api.v1.services import webhooks

    _limit(tmp_path, 1)
    endpoint = await register(client, RECEIVER)

    def broken(*args: Any) -> None:
        raise RuntimeError("the insert failed")

    with monkeypatch.context() as patched:
        patched.setattr(webhooks.webhook_deliveries, "add", broken)
        with pytest.raises(RuntimeError):
            await _test(client, endpoint["id"])
    assert await _left(client, endpoint["id"]) == 1


async def test_without_a_send_left_the_answer_is_429_whatever_the_id(client, tmp_path):
    """The limit comes before the lookup, and a refusal does not move the bucket on."""
    _limit(tmp_path, 1)
    endpoint = await register(client, RECEIVER)
    assert (await _test(client, endpoint["id"])).status_code == 202
    before = metrics.RATE_LIMIT_REFUSALS.labels("webhook_sends")._value.get()
    waits = [int((await _test(client, str(uuid.uuid4()))).headers["retry-after"]) for _ in range(3)]
    assert all(50 <= w <= 60 for w in waits)
    assert metrics.RATE_LIMIT_REFUSALS.labels("webhook_sends")._value.get() == before + 3


# -- the arithmetic ----------------------------------------------------------------------


@pytest.mark.parametrize("per_minute", [1, 2, 3, 7, 10, 59, 61, 99_999, 100_000])
def test_a_full_bucket_holds_the_limit_and_no_more(per_minute):
    bucket = Bucket(per_minute, 0)
    assert (bucket.left, bucket.full_in_secs) == (per_minute, 0)
    for left in range(per_minute - 1, max(-1, per_minute - 50), -1):
        bucket = bucket.after_one()
        assert bucket.left == left
    empty = Bucket(per_minute, bucket.one * per_minute)
    assert empty.left == 0 and 1 <= empty.wait_secs <= 60
    assert Bucket(per_minute, empty.behind - bucket.one).left == 1


async def test_a_clock_that_went_back_costs_a_minute_at_most(client, tmp_path, north: Tenant):
    """The bucket's time is then far ahead. The refused call stores the cut, so the next ones
    do not start the minute again."""
    _limit(tmp_path, 10)
    endpoint = await register(client, RECEIVER)
    with guard.unguarded(), begin() as conn:
        ahead = clock.now(conn) + timedelta(hours=1)
        conn.execute(webhook_send_buckets.insert().values(tenant_id=north.id, full_at=ahead))
    refused = await _test(client, endpoint["id"])
    assert refused.status_code == 429 and int(refused.headers["retry-after"]) <= 6
    assert '"webhook_sends";r=0;t=60' in refused.headers["ratelimit"]
    _later(north, 6.5)
    assert [(await _test(client, endpoint["id"])).status_code for _ in range(2)] == [202, 429]


def test_a_transaction_that_began_before_the_last_send_counts_it_once(north: Tenant, db):
    """On PostgreSQL its "now" is its start, before the send it waited for: measured from
    there, the bucket would look emptier than it is and the last send would be refused."""
    if db.dialect.name == "sqlite":
        pytest.skip("one writer at a time: the second transaction starts after the first")
    with begin(north.context) as waiting:
        clock.now(waiting)  # the transaction has begun
        time.sleep(0.05)
        with begin(north.context) as first:
            assert webhook_sends.take(first, north.context, 2).left == 2
        assert webhook_sends.take(waiting, north.context, 2).left == 1


def test_a_send_moves_the_bucket_on_from_where_it_stands(north: Tenant):
    with guard.unguarded(), begin() as conn:
        ahead = clock.now(conn) + timedelta(seconds=3)
        conn.execute(webhook_send_buckets.insert().values(tenant_id=north.id, full_at=ahead))
    with begin(north.context) as conn:
        assert webhook_sends.take(conn, north.context, 60).left == 57
    with guard.unguarded(), begin() as conn:
        assert conn.execute(select(webhook_send_buckets.c.full_at)).scalar_one() == ahead + timedelta(seconds=1)


@pytest.mark.pg_only  # row locks
def test_a_send_and_a_purge_of_its_tenant_do_not_deadlock(north: Tenant):
    """A request already past its key check when the purge starts: it holds the bucket and its
    delivery needs the endpoint, so the purge must ask for the bucket before the endpoint."""
    with begin(north.context) as conn:
        new = webhook_endpoints.NewEndpoint(new_id(), RECEIVER, None, ["job.succeeded"], "v1.k.s")
        endpoint = webhook_endpoints.create(conn, north.context, new)
        webhook_sends.take(conn, north.context, 10)
    with begin() as conn:
        assert tenants.mark_deleting(conn, north.id)

    def purge() -> dict[str, int]:
        with begin(north.context) as conn:
            assert tenants.lock_deleting(conn, north.id)
            return purges.delete_data(conn, north.context)

    with ThreadPoolExecutor(1) as pool:
        with begin(north.context) as conn:
            webhook_sends.take(conn, north.context, 10)
            purged = pool.submit(purge)
            assert not wait([purged], timeout=0.5).done  # it waits for the send
            delivery = webhook_deliveries_repo.NewDelivery(endpoint.id, new_id(), "ping", None, "{}")
            webhook_deliveries_repo.add(conn, north.context, delivery)
        counts = purged.result(timeout=20)
    assert (counts["webhook_send_buckets"], counts["webhook_deliveries"]) == (1, 1)
