"""The housekeeper's fetch-by-URL loop: claim due fetches, fetch, store, record. Added in 0.4.0.

Every ``URL_FETCH_POLL_SECS`` (and as soon as a fetch ends), due fetches are claimed with a
lease (``store.repos.url_fetches``), which counts the attempt, at most ``URL_FETCH_CONCURRENCY`` in flight in this
housekeeper, and each runs in a thread:

1. the sealed URL is opened (``SPEECH_SECRET_KEY``);
2. a tenant already at its storage quota fails at once (``quota_exceeded``);
3. ``urlfetch.download.fetch`` gets the body (the tenant's allow-list, the fetch's own egress
   rules: ``URL_FETCH_ALLOW_CIDRS``, ``URL_FETCH_ALLOW_HTTP_LOOPBACK``; ``URL_FETCH_MAX_BYTES``
   and the tenant's remaining storage, whichever is smaller: a longer body ends
   ``quota_exceeded`` or ``too_large``; ``URL_FETCH_TIMEOUT_SECS``,
   ``URL_FETCH_READ_TIMEOUT_SECS``) straight into the blob store, under a key of this attempt
   alone (``blob.keys.file_content`` with the lease's token);
4. in one transaction of the tenant, with the file and its fetch locked: if the attempt
   still holds the fetch, the storage quota with the real size (the tenant's row locked, as
   the API's storage check does), the attempt recorded, the file ``ready`` (this attempt's
   key, size, SHA-256) or, after a final failure, ``failed``; a file deleted meanwhile ends
   ``file_gone``. A transient failure (``timeout``, ``connection_failed``, ``unresolvable``,
   a 5xx or 429 answer) is tried again after ``RETRY_DELAYS`` until
   ``URL_FETCH_MAX_ATTEMPTS`` attempts were made.

An attempt that never reports (the housekeeper died, or was stopped) keeps its lease; when it
runs out the next attempt follows, or, with all of them used, the fetch and its file fail
(``interrupted``). Such an attempt may still be running when the next one starts (only the
source has a deadline, not the blob store), which is why each writes under its own key.

Stored content that no file took (a failure after the body was stored, a file deleted or
purged meanwhile, a lease that ran out) is removed at once, by the attempt that stored it and
only its own; what a dead one left goes with the blob sweep. The loop runs only when ``URL_FETCH_ENABLED`` and
``SPEECH_SECRET_KEY`` are set. Logs carry file and tenant ids, attempt numbers and error
codes; never the URL, its host or its query.
"""

from __future__ import annotations

import logging
import threading
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import Connection

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobStore, StoredBlob, TooLarge
from specivo_speech.core import metrics, quotas, url_prefixes
from specivo_speech.core.release import release_version
from specivo_speech.core.secrets import SecretBox, SecretUnavailable, secret_box
from specivo_speech.core.tenant import TenantContext
from specivo_speech.net import egress
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import consumption, files, tenants, url_fetches
from specivo_speech.store.repos.url_fetches import Claimed, Outcome
from specivo_speech.urlfetch import download, sealing

log = logging.getLogger("housekeeper.url_fetch")

# Seconds before attempt 2, 3, ... (the last value repeats).
RETRY_DELAYS = (60.0, 300.0, 900.0, 1800.0)
# The lease of an attempt: its timeout plus room to record the outcome.
_LEASE_MARGIN_SECS = 60.0
GB = 1_000_000_000

INTERRUPTED = url_fetches.INTERRUPTED
QUOTA_EXCEEDED = "quota_exceeded"
# ``speech_url_fetches_total{result}``.
FETCHED = "fetched"
RETRY = "retry"
FAILED = "failed"


def prime_metrics() -> None:
    metrics.prime(metrics.URL_FETCHES, [(FETCHED,), (RETRY,), (FAILED,)])


@dataclass(frozen=True, slots=True)
class FetchConfig:
    box: SecretBox | None
    policy: egress.EgressPolicy
    prefixes: tuple[str, ...]
    inherit: bool
    limits: download.Limits
    max_attempts: int
    concurrency: int
    poll_secs: float
    # The deployment's quota defaults (``quotas.limit`` reads ``tenant_storage_gb``).
    quota_defaults: Any

    http_loopback: bool = False

    @classmethod
    def from_settings(cls, settings: Any) -> FetchConfig:
        current, previous = settings.secret_keys()
        return cls(
            box=secret_box(current, previous),
            policy=fetch_policy(settings),
            prefixes=tuple(settings.url_fetch_prefixes),
            inherit=settings.url_fetch_tenant_default == "inherit",
            limits=download.Limits(
                max_bytes=settings.url_fetch_max_bytes,
                timeout_secs=settings.url_fetch_timeout_secs,
                read_timeout_secs=settings.url_fetch_read_timeout_secs,
            ),
            max_attempts=settings.url_fetch_max_attempts,
            concurrency=settings.url_fetch_concurrency,
            poll_secs=settings.url_fetch_poll_secs,
            quota_defaults=settings,
            http_loopback=settings.url_fetch_allow_http_loopback,
        )

    @property
    def lease_secs(self) -> float:
        return self.limits.timeout_secs + _LEASE_MARGIN_SECS

    def retry_in(self, attempt: int) -> float | None:
        """The wait after failed attempt number ``attempt`` (from 1); None: give up."""
        if attempt >= self.max_attempts:
            return None
        return RETRY_DELAYS[min(attempt, len(RETRY_DELAYS)) - 1]


def fetch_policy(settings: Any) -> egress.EgressPolicy:
    """The egress rules of a fetch: public addresses and ``URL_FETCH_ALLOW_CIDRS`` only (not
    the webhooks' ``EGRESS_ALLOW_CIDRS``, not a tenant's webhook allowance); plain http only
    with ``URL_FETCH_ALLOW_HTTP_LOOPBACK``."""
    return egress.EgressPolicy(
        allow=egress.parse_networks(settings.url_fetch_allow_cidrs),
        http_loopback=bool(settings.url_fetch_allow_http_loopback),
    )


def max_age_secs(settings: Any) -> float:
    """How long a fetch may stay pending before the retention sweep fails it:
    ``URL_FETCH_MAX_AGE_SECS``, at least the longest the configured attempts can take (each
    attempt's lease plus the longest retry wait, and an hour for a slow loop)."""
    attempts = settings.url_fetch_max_attempts
    longest = attempts * (settings.url_fetch_timeout_secs + _LEASE_MARGIN_SECS + max(RETRY_DELAYS)) + 3600
    return max(float(settings.url_fetch_max_age_secs), longest)


def claim(config: FetchConfig, batch: int) -> list[Claimed]:
    """Claim due fetches; those with no attempt left are closed first."""
    if batch <= 0:
        return []
    with begin() as conn:
        spent = url_fetches.close_spent(conn, config.max_attempts, batch)
        claimed = url_fetches.claim_due(conn, batch, config.lease_secs, config.max_attempts)
    for fetch in spent:
        metrics.URL_FETCHES.labels(FAILED).inc()
        _log_final_failure(fetch.id, fetch.attempts, fetch.last_error)
    return claimed


def _log_final_failure(file_id: uuid.UUID, attempts: int, error: str | None) -> None:
    log.warning("Fetch of file %s failed for good after %d attempts (%s)", file_id, attempts, error)


# -- one attempt ----------------------------------------------------------------------


def _quota_left(conn: Connection, tenant: TenantContext, held: Any, config: FetchConfig) -> int | None:
    """Bytes the tenant may still store under its ``storage_gb`` (None: no quota)."""
    limit_gb = quotas.limit(held, quotas.STORAGE_GB, config.quota_defaults)
    if not limit_gb:
        return None
    return max(0, int(limit_gb * GB) - consumption.storage(conn, tenant).total)


def _failure(
    config: FetchConfig, claimed: Claimed, code: str, *, transient: bool, status: int | None = None
) -> Outcome:
    retry_in = config.retry_in(claimed.attempt) if transient else None
    return Outcome(error=code, status_code=status, retry_in=retry_in)


def _allowed(config: FetchConfig, claimed: Claimed) -> download.Allowed:
    allow = url_prefixes.allow_list(
        config.prefixes, config.inherit, claimed.tenant_policy, http_loopback=config.http_loopback
    )
    return lambda t: allow.allows(t.scheme, t.host, t.port, t.path)


@dataclass(frozen=True, slots=True)
class _Start:
    url: str
    quota_left: int | None  # bytes the tenant may still store; None: no quota


def _content_key(claimed: Claimed) -> str:
    """Where this attempt, and no other, stores the content."""
    return blob_keys.file_content(TenantContext(claimed.tenant_id), claimed.id, claimed.lease_token)


def _download(
    config: FetchConfig, claimed: Claimed, start: _Start, store: BlobStore, stop: download.Stop
) -> StoredBlob:
    tenant = TenantContext(claimed.tenant_id)
    blobs = store.for_tenant(tenant)
    key = _content_key(claimed)
    limits = replace(config.limits, quota_bytes=start.quota_left)
    rules = download.Rules(
        allowed=_allowed(config, claimed),
        policy=config.policy,
        limits=limits,
        user_agent=f"specivo-speech-fetch/{release_version()}",
    )
    return download.fetch(start.url, rules, lambda body: blobs.put(key, body, max_bytes=limits.sink_bytes), stop)


def _never() -> bool:
    return False


def _refusal(claimed: Claimed, config: FetchConfig) -> _Start | Outcome:
    """The opened URL and the tenant's room, or why the attempt cannot start: no secret
    key, a URL that does not open, a tenant already at its storage quota."""
    try:
        if config.box is None:
            raise SecretUnavailable("SPEECH_SECRET_KEY is not set")
        url = sealing.unseal(config.box, claimed.sealed_url, claimed.tenant_id, claimed.id)
    except SecretUnavailable:
        return _failure(config, claimed, "secret_unavailable", transient=False)
    tenant = TenantContext(claimed.tenant_id)
    with begin(tenant) as conn:
        left = _quota_left(conn, tenant, claimed.tenant_quotas, config)
    if left is not None and left < 1:
        return _failure(config, claimed, QUOTA_EXCEEDED, transient=False)
    return _Start(url, left)


def attempt(
    claimed: Claimed, config: FetchConfig, store: BlobStore, stop: download.Stop = _never
) -> tuple[Outcome, StoredBlob | None]:
    """Fetch the claimed URL into the blob store; the outcome and what was stored."""
    start = _refusal(claimed, config)
    if isinstance(start, Outcome):
        return start, None
    try:
        return Outcome(), _download(config, claimed, start, store, stop)
    except download.FetchFailed as exc:
        return _failure(config, claimed, exc.code, transient=exc.transient, status=exc.status), None
    except TooLarge:
        # The sink's limit is the smaller of URL_FETCH_MAX_BYTES and the quota's room.
        over_quota = start.quota_left is not None and start.quota_left < config.limits.max_bytes
        return _failure(config, claimed, QUOTA_EXCEEDED if over_quota else "too_large", transient=False), None
    except Exception as exc:  # the blob store, most likely: try again later
        log.warning("Fetch of file %s failed unexpectedly: %s", claimed.id, type(exc).__name__)
        _discard(claimed, store)  # the store may have kept the content and only its answer was lost
        return _failure(config, claimed, "internal_error", transient=True), None


# -- the outcome ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Recorded:
    outcome: Outcome
    state: str  # ``url_fetches.lease_state``: HELD when this attempt's outcome was recorded
    kept: bool  # the stored content became the file's


def _over_quota(conn: Connection, claimed: Claimed, config: FetchConfig, size: int) -> bool:
    tenant = TenantContext(claimed.tenant_id)
    own = tenants.get_own(conn, tenant, lock=True)
    left = _quota_left(conn, tenant, own.quotas if own else None, config)
    return left is not None and size > left


def _write(
    conn: Connection, claimed: Claimed, outcome: Outcome, stored: StoredBlob | None, config: FetchConfig
) -> Recorded:
    """Record the outcome if this attempt still holds the fetch: the file ``ready`` (its
    content checked against the quota under the tenant's lock), or ``failed`` after a final
    failure; a file no longer pending turns success into ``file_gone``."""
    tenant = TenantContext(claimed.tenant_id)
    if outcome.ok:  # tenant, then file: the order every submit locks in
        tenants.get_own(conn, tenant, lock=True)
    state = url_fetches.lease_state(conn, tenant, claimed.id, claimed.lease_token)
    if state != url_fetches.HELD:
        return Recorded(outcome, state, kept=False)
    if outcome.ok and stored is not None and _over_quota(conn, claimed, config, stored.size):
        outcome = _failure(config, claimed, QUOTA_EXCEEDED, transient=False)
    kept = False
    if outcome.ok and stored is not None:
        content = files.StoredContent(_content_key(claimed), stored.size, stored.sha256)
        kept = files.mark_fetched(conn, tenant, claimed.id, content)
        if not kept:
            outcome = Outcome(error=url_fetches.FILE_GONE)
    elif outcome.final:
        files.mark_failed(conn, tenant, claimed.id)
    url_fetches.finish(conn, tenant, claimed.id, lease_token=claimed.lease_token, outcome=outcome)
    return Recorded(outcome, url_fetches.HELD, kept=kept)


def _discard(claimed: Claimed, store: BlobStore) -> None:
    """Remove what this attempt stored (never another attempt's: each has its own key)."""
    removed = store.for_tenant(TenantContext(claimed.tenant_id)).remove([_content_key(claimed)])
    if not removed:
        log.warning("Fetch of file %s: stored content left for the blob sweep", claimed.id)


def _log(claimed: Claimed, outcome: Outcome) -> None:
    if outcome.ok:
        log.info("Fetched file %s (attempt %d)", claimed.id, claimed.attempt)
    elif outcome.retry_in is None:
        _log_final_failure(claimed.id, claimed.attempt, outcome.error)
    else:
        log.info(
            "Fetch of file %s attempt %d failed (%s); next in %.0fs",
            claimed.id,
            claimed.attempt,
            outcome.error,
            outcome.retry_in,
        )


def _not_recorded(claimed: Claimed, done: Recorded, stored: StoredBlob | None, store: BlobStore) -> Outcome:
    """An attempt whose fetch was taken from it (closed, gone, or under another lease): what
    it stored is no file's and is removed."""
    if stored is not None:
        _discard(claimed, store)
    if done.state in (url_fetches.CLOSED, url_fetches.GONE):
        why = (
            "was deleted"
            if done.state == url_fetches.GONE
            else "was closed (file deleted, fetch expired or out of attempts)"
        )
        log.info("Fetch of file %s: the fetch %s meanwhile; nothing kept", claimed.id, why)
        return Outcome(error=url_fetches.FILE_GONE)
    log.warning("Fetch of file %s: the lease ran out before the outcome was recorded", claimed.id)
    return done.outcome


def record(
    claimed: Claimed, outcome: Outcome, stored: StoredBlob | None, config: FetchConfig, store: BlobStore
) -> Outcome:
    """Write the attempt's outcome (and the file's new state); remove stored content no
    file took. Returns the outcome as recorded (a storage quota or a deleted file may turn
    it into a failure)."""
    with begin(TenantContext(claimed.tenant_id)) as conn:
        done = _write(conn, claimed, outcome, stored, config)
    if done.state != url_fetches.HELD:
        return _not_recorded(claimed, done, stored, store)
    if stored is not None and not done.kept:
        _discard(claimed, store)
    result = FETCHED if done.outcome.ok else (FAILED if done.outcome.final else RETRY)
    metrics.URL_FETCHES.labels(result).inc()
    _log(claimed, done.outcome)
    return done.outcome


def run_one(claimed: Claimed, config: FetchConfig, store: BlobStore, stop: download.Stop = _never) -> Outcome | None:
    """One attempt, recorded; None when it was interrupted by a stop (nothing to record: the
    claim counted it, the lease runs out, and the next attempt follows if one is left)."""
    outcome, stored = attempt(claimed, config, store, stop)
    if outcome.error == INTERRUPTED:
        log.info("Fetch of file %s stopped in attempt %d", claimed.id, claimed.attempt)
        return None
    return record(claimed, outcome, stored, config, store)


def _run_logged(claimed: Claimed, config: FetchConfig, store: BlobStore, stop: download.Stop) -> Outcome | None:
    try:
        return run_one(claimed, config, store, stop)
    except Exception as exc:  # the lease runs out and the next attempt follows
        log.warning("Fetch of file %s could not be recorded: %s", claimed.id, type(exc).__name__)
        return None


def fetch_due(config: FetchConfig, store: BlobStore, batch: int = 10) -> list[Outcome | None]:
    """Claim due fetches and run them one after the other (tests, one-off runs)."""
    return [run_one(c, config, store) for c in claim(config, batch)]


# -- the loop -------------------------------------------------------------------------


class Fetcher:
    """Run claims and fetches in background threads until stopped."""

    def __init__(self, config: FetchConfig, store: BlobStore) -> None:
        self.config = config
        self.store = store
        self._stop = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=config.concurrency, thread_name_prefix="url-fetch")
        self._in_flight: set[Future[Outcome | None]] = set()
        self._thread = threading.Thread(target=self._run, name="url-fetch", daemon=True)

    def start(self) -> Fetcher:
        self._thread.start()
        return self

    def stop(self, timeout: float = 30.0) -> None:
        """Stop claiming; fetches in flight stop at their next read (each read waits at most
        ``URL_FETCH_READ_TIMEOUT_SECS``). Each counts as an attempt; the next one, if any is
        left, follows when the lease runs out."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)
        self._pool.shutdown(wait=False, cancel_futures=True)

    def run_once(self) -> None:
        self._in_flight = {f for f in self._in_flight if not f.done()}
        free = self.config.concurrency - len(self._in_flight)
        for claimed in claim(self.config, free):
            self._in_flight.add(self._pool.submit(_run_logged, claimed, self.config, self.store, self._stop.is_set))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:
                log.warning("Fetch housekeeping failed: %s", type(exc).__name__)
            if self._in_flight:
                wait(list(self._in_flight), timeout=self.config.poll_secs, return_when=FIRST_COMPLETED)
            else:
                self._stop.wait(self.config.poll_secs)


def fetch_config(settings: Any) -> FetchConfig | None:
    """The fetch loop's configuration, or None when it is off: URL_FETCH_ENABLED=false, or
    SPEECH_SECRET_KEY not set (no URL could be opened: the fetches wait instead)."""
    if not settings.url_fetch_enabled:
        return None
    config = FetchConfig.from_settings(settings)
    if config.box is None:
        log.warning("Fetch by URL is off: SPEECH_SECRET_KEY is not set")
        return None
    return config
