"""The limit of webhook `test` and `redeliver` calls, one bucket per tenant. Added in 0.4.0.

Every API process counts in the tenant's row, so ``WEBHOOK_SENDS_PER_MINUTE`` holds for the
deployment. The row keeps one time: when the bucket is full again. A send moves it on by a
minute divided by the limit; a send that would move it past a minute from now is refused.
There is nothing to expire, and a changed limit applies to the bucket as it is.

``take`` runs in the transaction that queues the delivery. The row's lock makes a tenant's
sends run one after the other (it ends with the transaction, so it holds through a
transaction pooler; SQLite has one writer at a time anyway), and a send that ends without a
delivery rolls back, which leaves the bucket as it was.

A bucket is never more than a minute behind, so a time further ahead means that the
database's clock went back. ``take`` then cuts it to a minute and stores that, also for a
send it refuses: the caller commits a refusal, or the tenant would wait for the whole step.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Connection, select, update

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import clock
from specivo_speech.store.repos._rows import upsert_insert
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import webhook_send_buckets
from specivo_speech.store.types import utcnow

_B = webhook_send_buckets
_MICROSECOND = timedelta(microseconds=1)
_SECOND = 1_000_000
WINDOW = 60 * _SECOND


@dataclass(frozen=True, slots=True)
class Bucket:
    """A bucket of ``per_minute`` sends, ``behind`` microseconds before it is full. Whole
    microseconds, so no send is lost or won to rounding."""

    per_minute: int
    behind: int

    @property
    def one(self) -> int:
        """How long one send takes to come back."""
        return WINDOW // self.per_minute

    @property
    def _room(self) -> int:
        """What it still holds: exactly ``per_minute`` sends when full (a minute, less the
        microseconds that ``one`` leaves out)."""
        return self.one * self.per_minute - self.behind

    @property
    def left(self) -> int:
        """The sends it has now."""
        return max(0, self._room) // self.one

    @property
    def full_in_secs(self) -> int:
        return _whole_secs(self.behind)

    @property
    def wait_secs(self) -> int:
        """Whole seconds until it has a send (at least 1)."""
        return max(1, _whole_secs(self.one - self._room))

    def after_one(self) -> Bucket:
        return Bucket(self.per_minute, self.behind + self.one)


def _whole_secs(microseconds: int) -> int:
    return -(-microseconds // _SECOND)


def _behind(full_at: datetime, now: datetime) -> int:
    return max(0, (full_at - now) // _MICROSECOND)


@tenant_scoped
def take(conn: Connection, tenant: TenantContext, per_minute: int) -> Bucket:
    """Take one send; returns the bucket as it was before. Without one left (``left`` 0)
    nothing is taken, and the caller commits all the same."""
    new = upsert_insert(conn)(_B).values(tenant_id=tenant.tenant_id, full_at=utcnow())
    conn.execute(new.on_conflict_do_nothing(index_elements=["tenant_id"]))
    mine = _B.c.tenant_id == tenant.tenant_id
    full_at = conn.execute(select(_B.c.full_at).where(mine).with_for_update()).scalar_one()
    now = clock.wall(conn)  # after the wait for the lock, so never before the last send's
    bucket = Bucket(per_minute, min(_behind(full_at, now), WINDOW))
    after = bucket.after_one() if bucket.left else bucket
    stands = now + after.behind * _MICROSECOND
    if bucket.left or stands < full_at:
        conn.execute(update(_B).where(mine).values(full_at=stands))
    return bucket
