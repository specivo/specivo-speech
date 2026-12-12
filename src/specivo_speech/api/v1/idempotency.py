"""``Idempotency-Key`` on the creates (``POST /v1/files``, ``POST /v1/transcriptions``).

A key is the tenant's, per operation, for ``IDEMPOTENCY_TTL_SECS`` (24 hours). Steps of a
create that carries one:

1. **Before the body is read**, the key is looked up: a key held by a request still
   running answers ``409 idempotency_key_in_progress`` at once (``Retry-After``,
   ``Connection: close``), so a retry of a large upload is not received twice.
2. The key is **claimed** (``in_progress``, a random lock token, a lock of
   ``IDEMPOTENCY_LOCK_SECS``) before the work starts; the lock is renewed every
   ``IDEMPOTENCY_LOCK_RENEW_SECS`` while the request runs (an upload streams). A JSON
   request is parsed and validated first; a multipart upload claims before its body is
   received and fingerprints it afterwards.
3. The resource is inserted and the key **completed** in one transaction, conditional
   on the lock token. When the key is no longer ours (the lock ran out and another
   request took it over), the transaction rolls back and the request answers as a
   second request would.
4. Any failure (a 4xx or a 5xx) **releases** the key, only while it is still ours and in
   progress: a later retry starts afresh. Only a 2xx is remembered.

A completed key answers a request with the same fingerprint (route, fields, content
size and SHA-256) with the first response's status and the resource **as it is now**
(``Idempotency-Replayed: true``); a file deleted since renders ``deleted``, a deleted
job gives 404. Nothing of the response body is stored. A different request with the
same key: ``409 idempotency_key_reused``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import idempotency as repo
from specivo_speech.store.repos.idempotency import Created, IdempotencyRow, KeyRef, NewClaim

log = logging.getLogger("api.idempotency")

# The fingerprint of a claim made before the body is read; replaced when it completes.
PENDING_HASH = "pending"


class Superseded(Exception):
    """The key was taken over while this request ran: answer as a second request."""

    def __init__(self, request_hash: str) -> None:
        super().__init__("idempotency key taken over")
        self.request_hash = request_hash


def fingerprint(operation: str, payload: Mapping[str, Any]) -> str:
    """Hex SHA-256 of the operation and the request's validated fields (and content facts)."""
    text = json.dumps({"operation": operation, **payload}, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def in_progress(*, close: bool = False) -> ApiError:
    headers = {"Retry-After": "1"}
    if close:
        headers["Connection"] = "close"
    return ApiError(
        409,
        ErrorCode.IDEMPOTENCY_KEY_IN_PROGRESS,
        "A request with this Idempotency-Key is still running; retry later.",
        retryable=True,
        headers=headers,
    )


def _reused() -> ApiError:
    return ApiError(
        409,
        ErrorCode.IDEMPOTENCY_KEY_REUSED,
        "This Idempotency-Key was used for a different request; use a new key.",
    )


@dataclass
class IdempotentCreate:
    """One create's use of its key; inert when the request carries none."""

    tenant: TenantContext
    operation: str
    key: str | None
    settings: Settings
    token: uuid.UUID | None = None

    @property
    def ref(self) -> KeyRef:
        assert self.key is not None
        return KeyRef(self.operation, self.key)

    async def precheck(self) -> None:
        """Step 1: a key held by a running request answers 409 before the body is read."""
        if self.key is None:
            return
        async with abegin(self.tenant) as conn:
            held = await conn.run_sync(repo.is_held, self.tenant, self.ref)
        if held:
            raise in_progress(close=True)

    async def claim(self, request_hash: str) -> IdempotencyRow | None:
        """Step 2: None when the key is ours now (or there is none); else the row of the
        request that holds it, for ``judge``."""
        if self.key is None:
            return None
        token = uuid.uuid4()
        new = NewClaim(
            request_hash=request_hash,
            lock_token=token,
            lock_secs=self.settings.idempotency_lock_secs,
            ttl_secs=self.settings.idempotency_ttl_secs,
        )
        outcome = await self._claim_once(new) or await self._claim_once(new)
        if outcome is None:  # deleted twice while claiming: as busy as a held key
            raise in_progress(close=True)
        if outcome.claimed:
            self.token = token
            return None
        return outcome.row

    async def _claim_once(self, new: NewClaim) -> repo.Claim | None:
        """One claim; None when the row vanished in between (the sweep deleted it)."""
        try:
            async with abegin(self.tenant) as conn:
                return await conn.run_sync(repo.claim, self.tenant, self.ref, new)
        except LookupError:
            return None

    async def current(self) -> IdempotencyRow | None:
        async with abegin(self.tenant) as conn:
            return await conn.run_sync(repo.get, self.tenant, self.ref)

    def complete(self, conn: Connection, created: Created) -> None:
        """Step 3, inside the creating transaction (``run_sync``): raises ``Superseded``
        when the key is no longer ours, which rolls the transaction back."""
        if self.token is None:
            return
        if not repo.complete(conn, self.tenant, self.ref, lock_token=self.token, created=created):
            raise Superseded(created.request_hash)

    async def release(self) -> None:
        """Step 4: free the key after a failure (only while ours and in progress)."""
        if self.token is None:
            return
        token, self.token = self.token, None
        try:
            async with abegin(self.tenant) as conn:
                await conn.run_sync(repo.release, self.tenant, self.ref, lock_token=token)
        except Exception as exc:
            # The lock runs out and a retry takes the key over.
            log.warning("Could not release an idempotency key: %s", safe_error(exc))

    @contextlib.asynccontextmanager
    async def renewing(self) -> AsyncGenerator[None]:
        """Renew the lock while the block runs (an upload may take longer than the lock)."""
        if self.token is None:
            yield
            return
        task = asyncio.create_task(self._renew(self.token))
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _renew(self, token: uuid.UUID) -> None:
        while True:
            await asyncio.sleep(self.settings.idempotency_lock_renew_secs)
            try:
                async with abegin(self.tenant) as conn:
                    ours = await conn.run_sync(
                        repo.extend_lock,
                        self.tenant,
                        self.ref,
                        lock_token=token,
                        lock_secs=self.settings.idempotency_lock_secs,
                    )
            except Exception as exc:
                log.warning("Could not renew an idempotency lock: %s", safe_error(exc))
                continue
            if not ours:
                return  # taken over: completing will fail and the request answers as a second one


def judge(row: IdempotencyRow, request_hash: str) -> IdempotencyRow:
    """The row of another request: its completed result to replay, or a 409."""
    if row.state != "completed":
        raise in_progress()
    if row.request_hash != request_hash:
        raise _reused()
    return row
