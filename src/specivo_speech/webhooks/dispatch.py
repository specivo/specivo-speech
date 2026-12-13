"""The housekeeper's webhook loop: outbox to deliveries, deliveries to receivers.

Every ``WEBHOOK_POLL_SECS`` (and as soon as an attempt finishes):

1. **Fan-out.** Undispatched outbox events are found across tenants; each is then taken
   in a transaction of its tenant (a row lock that skips one another housekeeper holds),
   one delivery is added per enabled endpoint subscribed to its type, with the body
   rendered once, and the event is marked dispatched in the same transaction. The tenants
   take turns in a batch (``outbox.pending``). After a full batch the next pass follows at
   once, with a claim and a look at the stop signal in between.
2. **Claim.** Due deliveries of enabled endpoints are claimed with a lease, at most
   ``WEBHOOK_CONCURRENCY`` in flight in this housekeeper and
   ``WEBHOOK_MAX_IN_FLIGHT_PER_ENDPOINT`` per endpoint over every housekeeper. The claim
   counts the attempt; a delivery whose last attempt never reported (a housekeeper that died)
   is closed as ``failed`` (``internal_error``) when its lease runs out.
3. **Attempt.** In a thread pool: sign, POST through ``egress.post`` (checked address,
   no redirects, ``WEBHOOK_TIMEOUT_SECS``), then record the outcome: a 2xx is
   ``succeeded``; anything else waits the next delay of ``WEBHOOK_RETRY_SCHEDULE``, and
   after the last one the delivery is ``failed``. An endpoint with nothing but failures
   for ``WEBHOOK_DISABLE_AFTER_DAYS`` is turned off (``failing``).

Deliveries and outbox events older than ``WEBHOOK_DELIVERIES_KEEP_DAYS`` are deleted by
the housekeeper's retention sweep (``prune``). Only the housekeeper runs this loop (since
0.2.0; the daemons never make outbound calls). Several housekeepers running it at once is
safe: the fan-out and the claim lock their rows, and
every outcome is written only by the holder of the delivery's lease.

Logs carry ids, attempt numbers, status and error codes; never a URL, body or secret. With
tracing on, each attempt is a ``webhook.delivery`` span in the trace of the event's job, under
the same rule; the receiver, a third party, gets no trace context.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection

from specivo_speech.core import metrics, tracing
from specivo_speech.core import webhook_events as events
from specivo_speech.core.ids import id_time
from specivo_speech.core.release import release_version
from specivo_speech.core.secrets import SecretBox, SecretUnavailable, secret_box
from specivo_speech.core.tenant import TenantContext
from specivo_speech.net import egress
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import audit, jobs, outbox, transcripts, webhook_deliveries, webhook_endpoints
from specivo_speech.store.repos.outbox import PendingEvent
from specivo_speech.store.repos.webhook_deliveries import Claimed, ClaimLimits, NewDelivery, Outcome
from specivo_speech.store.rows import JobRow, OutboxEventRow, WebhookEndpointRow
from specivo_speech.webhooks import signing

log = logging.getLogger("daemon.webhooks")

# The lease of an attempt: its timeout plus room to record the outcome.
_LEASE_MARGIN_SECS = 30.0
_FAN_OUT_BATCH = 100


@dataclass(frozen=True, slots=True)
class DeliveryConfig:
    box: SecretBox | None
    policy: egress.EgressPolicy
    timeout_secs: float
    schedule: tuple[float, ...]
    concurrency: int
    per_endpoint: int
    poll_secs: float
    disable_after_secs: float
    keep_secs: float

    @classmethod
    def from_settings(cls, settings: Any) -> DeliveryConfig:
        current, previous = settings.secret_keys()
        return cls(
            box=secret_box(current, previous),
            policy=egress.EgressPolicy.from_settings(settings),
            timeout_secs=settings.webhook_timeout_secs,
            schedule=tuple(settings.webhook_retry_schedule),
            concurrency=settings.webhook_concurrency,
            per_endpoint=settings.webhook_max_in_flight_per_endpoint,
            poll_secs=settings.webhook_poll_secs,
            disable_after_secs=settings.webhook_disable_after_days * 86400,
            keep_secs=settings.webhook_deliveries_keep_days * 86400,
        )

    def limits(self, batch: int, busy_tenants: Counter[uuid.UUID] | None = None) -> ClaimLimits:
        return ClaimLimits(
            batch=batch,
            per_endpoint=self.per_endpoint,
            lease_secs=self.timeout_secs + _LEASE_MARGIN_SECS,
            max_attempts=self.max_attempts,
            per_tenant=self.per_tenant,
            busy_tenants=busy_tenants or Counter(),
        )

    @property
    def per_tenant(self) -> int:
        """Attempts one tenant may have running in this housekeeper: half its slots (at least
        one), so one tenant's slow receivers never hold them all."""
        return max(1, self.concurrency // 2)

    @property
    def max_attempts(self) -> int:
        return len(self.schedule) + 1

    def retry_in(self, attempt: int) -> float | None:
        """The wait after failed attempt number ``attempt`` (from 1); None: give up."""
        return self.schedule[attempt - 1] if attempt < self.max_attempts else None


# Failed attempts that say nothing about the receiver.
_DEPLOYMENT_FAULTS = frozenset({"secret_unavailable", webhook_deliveries.INTERNAL_ERROR})


# -- 1. fan-out ---------------------------------------------------------------------


def _job_of(conn: Connection, tenant: TenantContext, event: OutboxEventRow) -> JobRow | None:
    """The job a job status event is about, as it is now (None: gone, or not such an event)."""
    if event.type not in events.JOB_STATUS_EVENTS or event.subject_id is None:
        return None
    return jobs.get(conn, tenant, event.subject_id)


def _rendered(conn: Connection, tenant: TenantContext, job: JobRow) -> dict[str, Any]:
    """The job as ``GET /v1/jobs/{id}`` answers it."""
    from specivo_speech.api.v1.render import job_resource, transcript_ids

    expiries = transcripts.expiries(conn, tenant, transcript_ids([job]))
    return job_resource(job, expiries).model_dump(mode="json")


def _body(conn: Connection, tenant: TenantContext, event: OutboxEventRow, job: JobRow | None) -> str:
    if event.type in events.JOB_STATUS_EVENTS and event.subject_id is not None:
        rendered = _rendered(conn, tenant, job) if job is not None else None
        return events.job_body(event.type, event.id, event.subject_id, rendered)
    return events.data_body(event.type, event.id, event.payload)


def _fan_out_one(found: PendingEvent) -> int:
    tenant = TenantContext(found.tenant_id)
    made = 0
    with begin(tenant) as conn:
        event = outbox.take(conn, tenant, found.id)
        if event is None:  # dispatched meanwhile, or another housekeeper has it
            return 0
        endpoints: list[WebhookEndpointRow] = []
        job: JobRow | None = None
        if event.type in events.SUBSCRIBABLE:
            job = _job_of(conn, tenant, event)
            # The job's own endpoint (as it is now, or as the writer knew it), else the default.
            named = event.endpoint_id or (job.webhook_endpoint_id if job is not None else None)
            endpoints = webhook_endpoints.targets(conn, tenant, event.type, id_time(event.id), named)
        if endpoints:
            body = _body(conn, tenant, event, job)
            for endpoint in endpoints:
                webhook_deliveries.add(
                    conn, tenant, NewDelivery(endpoint.id, event.id, event.type, event.subject_id, body)
                )
                made += 1
        outbox.mark_dispatched(conn, tenant, event.id)
    return made


@dataclass(frozen=True, slots=True)
class FanOut:
    made: int  # deliveries
    more: bool  # the batch was full and got somewhere: there may be more events now


def fan_out_batch(batch: int = _FAN_OUT_BATCH) -> FanOut:
    """One batch of the undispatched events."""
    with begin() as conn:
        found = outbox.pending(conn, batch)
    made = failed = 0
    for event in found:
        try:
            made += _fan_out_one(event)
        except Exception as exc:
            failed += 1
            log.warning("Could not fan out event %s: %s", event.id, type(exc).__name__)
    return FanOut(made, len(found) >= batch and failed < len(found))


def fan_out(batch: int = _FAN_OUT_BATCH) -> int:
    """One batch; returns the deliveries made."""
    return fan_out_batch(batch).made


# -- 2. and 3. claim and attempt ------------------------------------------------------


def claim(config: DeliveryConfig, batch: int, busy_tenants: Counter[uuid.UUID] | None = None) -> list[Claimed]:
    """Claim due deliveries; those with no attempt left are closed first."""
    with begin() as conn:
        spent = webhook_deliveries.close_spent(conn, config.max_attempts, batch)
        claimed = webhook_deliveries.claim_due(conn, config.limits(batch, busy_tenants))
    for delivery in spent:
        metrics.WEBHOOK_DELIVERIES.labels(FAILED).inc()
        _log_final_failure(delivery.id, delivery.attempts, delivery.last_error)
    return claimed


def _log_final_failure(delivery_id: uuid.UUID, attempts: int, error: str | None) -> None:
    log.warning("Webhook delivery %s failed for good after %d attempts (%s)", delivery_id, attempts, error)


def _secrets(claimed: Claimed, box: SecretBox | None) -> list[bytes]:
    if box is None:
        raise SecretUnavailable("SPEECH_SECRET_KEY is not set")
    keys = [signing.unseal(box, claimed.secret, claimed.tenant_id, claimed.endpoint_id)]
    if claimed.previous_secret is not None:
        try:
            keys.append(signing.unseal(box, claimed.previous_secret, claimed.tenant_id, claimed.endpoint_id))
        except SecretUnavailable:  # sealed under a key that is gone: the new secret signs alone
            log.warning("Webhook endpoint %s: its previous secret cannot be opened", claimed.endpoint_id)
    return keys


def _send(claimed: Claimed, config: DeliveryConfig) -> tuple[int | None, str | None, str | None]:
    """(status code, error code, answer excerpt) of one attempt."""
    try:
        keys = _secrets(claimed, config.box)
    except SecretUnavailable:
        return None, "secret_unavailable", None
    body = claimed.body.encode()
    headers = signing.headers(keys, str(claimed.event_id), int(time.time()), body)
    headers |= {"Content-Type": "application/json", "User-Agent": f"specivo-speech-webhooks/{release_version()}"}
    try:
        policy = config.policy.for_tenant(claimed.tenant_policy)
        answer = egress.post(claimed.url, body, headers, policy=policy, timeout=config.timeout_secs)
    except (egress.EgressRefused, egress.SendFailed) as exc:
        return None, exc.code, None
    except Exception as exc:  # anything else is a failed attempt too, so the schedule applies
        log.warning("Webhook delivery %s failed unexpectedly: %s", claimed.id, type(exc).__name__)
        return None, webhook_deliveries.INTERNAL_ERROR, None
    ok = 200 <= answer.status < 300
    return answer.status, None if ok else "http_status", answer.excerpt or None


# ``speech_webhook_deliveries_total{result}``: sent, failed and tried again later, out of attempts.
DELIVERED = "delivered"
RETRY = "retry"
FAILED = "failed"


def prime_metrics() -> None:
    """``speech_webhook_deliveries_total`` of every result at 0."""
    metrics.prime(metrics.WEBHOOK_DELIVERIES, [(DELIVERED,), (RETRY,), (FAILED,)])


def attempt(claimed: Claimed, config: DeliveryConfig) -> Outcome:
    with tracing.span("webhook.delivery", parent=claimed.trace_parent, kind="client") as span:
        status, error, excerpt = _send(claimed, config)
        ok = error is None
        retry_in = None if ok else config.retry_in(claimed.attempt)
        result = DELIVERED if ok else (FAILED if retry_in is None else RETRY)
        _describe(span, claimed, status, error, result)
    metrics.WEBHOOK_DELIVERIES.labels(result).inc()
    return Outcome(ok, status, error, excerpt, retry_in=retry_in)


def _describe(span: tracing.Span, claimed: Claimed, status: int | None, error: str | None, result: str) -> None:
    """The attempt on its span: ids, codes and numbers. Nothing of the receiver's URL (its host
    neither: the endpoint's id names it), the headers, the body or the answer."""
    span.set("webhook.delivery.id", str(claimed.id))
    span.set("webhook.endpoint.id", str(claimed.endpoint_id))
    span.set("webhook.event.type", claimed.event_type)
    span.set("webhook.attempt", claimed.attempt)
    span.set("tenant.id", str(claimed.tenant_id))
    span.set("http.response.status_code", status)
    span.set("outcome", result)
    if error is not None:
        span.refused(error)


def record(claimed: Claimed, outcome: Outcome, config: DeliveryConfig) -> bool:
    """Write the attempt's outcome; False when the lease was lost meanwhile."""
    tenant = TenantContext(claimed.tenant_id)
    with begin(tenant) as conn:
        if not webhook_deliveries.finish(conn, tenant, claimed.id, lease_token=claimed.lease_token, outcome=outcome):
            return False
        if outcome.error in _DEPLOYMENT_FAULTS:  # not the receiver's doing: its health is unchanged
            return True
        health = webhook_endpoints.record_health(
            conn, tenant, claimed.endpoint_id, ok=outcome.ok, disable_after_secs=config.disable_after_secs
        )
        if health.disabled:
            entry = audit.AuditEntry(
                audit.Action.WEBHOOK_ENDPOINT_AUTO_DISABLED,
                "system",
                tenant_id=claimed.tenant_id,
                target_kind="webhook_endpoint",
                target_id=str(claimed.endpoint_id),
                details={"failing_days": round(config.disable_after_secs / 86400, 1)},
            )
            audit.record(conn, entry)
    if outcome.ok:
        log.info(
            "Webhook delivery %s succeeded (attempt %d, status %s)", claimed.id, claimed.attempt, outcome.status_code
        )
    elif outcome.retry_in is None:
        _log_final_failure(claimed.id, claimed.attempt, outcome.error)
    else:
        log.info(
            "Webhook delivery %s attempt %d failed (%s, status %s); next in %.0fs",
            claimed.id,
            claimed.attempt,
            outcome.error,
            outcome.status_code,
            outcome.retry_in,
        )
    if health.disabled:
        days = config.disable_after_secs / 86400
        log.warning("Webhook endpoint %s turned off: only failures for %.1f days", claimed.endpoint_id, days)
    return True


def deliver(claimed: Claimed, config: DeliveryConfig) -> Outcome:
    outcome = attempt(claimed, config)
    record(claimed, outcome, config)
    return outcome


def _deliver_logged(claimed: Claimed, config: DeliveryConfig) -> Outcome | None:
    try:
        return deliver(claimed, config)
    except Exception as exc:  # the lease runs out and the next attempt follows
        log.warning("Webhook delivery %s could not be recorded: %s", claimed.id, type(exc).__name__)
        return None


def deliver_due(config: DeliveryConfig, batch: int = 50) -> list[Outcome]:
    """Claim due deliveries and run them one after the other (tests, one-off runs)."""
    return [deliver(c, config) for c in claim(config, batch)]


def prune(keep_secs: float, batch: int = 1000, max_batches: int = 20) -> int:
    """Delete deliveries and outbox events older than ``keep_secs`` (the housekeeper's
    retention sweep), in bounded batches."""
    # Compared with UUID v7 ids, whose time is the writing process's clock, not the
    # database's: this process's clock is the comparable one (and the margin is days).
    older_than = datetime.now(UTC) - timedelta(seconds=keep_secs)
    removed = 0
    for _ in range(max_batches):
        with begin() as conn:
            gone = webhook_deliveries.prune(conn, older_than, batch)
            gone_events = outbox.prune(conn, older_than, batch)
        removed += gone
        if gone < batch and gone_events < batch:
            break
    if removed:
        log.info("Removed %d webhook deliveries older than %.0f days", removed, keep_secs / 86400)
    return removed


# -- the loop -----------------------------------------------------------------------


class Dispatcher:
    """Run fan-out, claims and attempts in background threads until stopped."""

    def __init__(self, config: DeliveryConfig) -> None:
        self.config = config
        self._stop = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=config.concurrency, thread_name_prefix="webhook")
        self._in_flight: dict[Future[Outcome | None], uuid.UUID] = {}  # attempt -> its tenant
        self._thread = threading.Thread(target=self._run, name="webhooks", daemon=True)
        self.passes = 0

    def start(self) -> Dispatcher:
        self._thread.start()
        return self

    def stop(self, timeout: float = 30.0) -> None:
        """Stop claiming; attempts in flight finish (each is bounded by its timeout). One
        cut off here counts, keeps its lease and is attempted again when the lease runs out."""
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout)
        self._pool.shutdown(wait=True, cancel_futures=True)

    def run_once(self) -> bool:
        """One batch of events, then claims for the free slots; whether events are left, so
        that the next pass should follow at once."""
        more = fan_out_batch(_FAN_OUT_BATCH).more
        self._in_flight = {f: t for f, t in self._in_flight.items() if not f.done()}
        free = self.config.concurrency - len(self._in_flight)
        if free > 0:
            for claimed in claim(self.config, free, Counter(self._in_flight.values())):
                self._in_flight[self._pool.submit(_deliver_logged, claimed, self.config)] = claimed.tenant_id
        self.passes += 1
        return more

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if self.run_once():
                    continue
            except Exception as exc:
                log.warning("Webhook housekeeping failed: %s", type(exc).__name__)
            if self._in_flight:
                wait(list(self._in_flight), timeout=self.config.poll_secs, return_when=FIRST_COMPLETED)
            else:
                self._stop.wait(self.config.poll_secs)
