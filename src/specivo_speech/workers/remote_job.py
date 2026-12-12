"""Remote engines in an inference job (added in 0.4.0): the job's own adapters, the check
at dispatch, and what each dispatch leaves behind.

The model pool only knows which remote models this worker may run (``ModelPool.remote``).
``bind`` gives the job a view of the pool (``JobPool``) in which each remote model of its
plan is an adapter made for this job alone, with the job's credential opened. Before that
it checks the processing policy again, as it is now (``core.remote_policy``): the
deployment's ``REMOTE_ENGINES_ENABLED`` (this worker's), the tenant's vendor and region
lists, the key's permission as it was at submit (``request.remote.key_allowed``; the worker
cannot read keys) and the request's ``processing``. A refusal fails the job with
``policy_forbids_remote``; no credential, or one that does not open, with
``remote_unavailable``. Nothing has left the deployment by then.

Each dispatch writes, in its own transaction:

- before the first audio of a stage run leaves: an audit row ``remote.dispatched`` (the job,
  the vendor, the endpoint's host and region, the model, the credential's id and scope,
  the chunks and milliseconds; never audio, text or the secret);
- after each call that reached the vendor: a usage record of kind ``remote_call`` (vendor,
  billed milliseconds, bytes sent, cost, the vendor's request id).

The job's result carries the sums per vendor and model (``remote_usage``).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from specivo_speech.core.remote_policy import ANY, RemotePolicy
from specivo_speech.core.secrets import SecretUnavailable, secret_box
from specivo_speech.core.settings_base import ConfigurationError
from specivo_speech.core.tenant import TenantContext
from specivo_speech.engines import remote
from specivo_speech.engines.remote.contract import Credential, RemoteUsage, Secret, Transport, VendorInfo
from specivo_speech.pipeline.planner import Plan
from specivo_speech.registry.catalogue import ModelEntry
from specivo_speech.stages.errors import PermanentStageError
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import audit, tenants, usage, vendor_credentials
from specivo_speech.store.repos.usage import Usage
from specivo_speech.store.rows import JobRow, VendorCredentialRow
from specivo_speech.webhooks import vendor_credentials as credentials

log = logging.getLogger(__name__)


def remote_models(job_plan: Plan, pool: Any) -> list[ModelEntry]:
    """The plan's recognisers that are remote models of the catalogue."""
    catalogue = getattr(pool, "catalogue", None)
    if catalogue is None:
        return []
    entries = (catalogue.get(m) for m in dict.fromkeys(job_plan.recognizers()))
    return [e for e in entries if e is not None and e.location == "remote"]


def _key_allowed(job: JobRow) -> bool:
    grant = (job.request or {}).get("remote")
    return isinstance(grant, Mapping) and grant.get("key_allowed") is True


def _processing(job: JobRow) -> str:
    transcription = (job.request or {}).get("transcription") or {}
    return str(transcription.get("processing") or ANY)


@dataclass
class Dispatches:
    """The ``DispatchLog`` of one job: the audit row and the usage records, and the sums
    for the job's result."""

    job: JobRow
    credential: Credential
    totals: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def tenant(self) -> TenantContext:
        return TenantContext(self.job.tenant_id)

    def dispatching(self, info: VendorInfo, model_id: str, chunks: int, audio_ms: int) -> None:
        details = {
            "job_id": str(self.job.id),
            "vendor": info.vendor,
            "endpoint_host": info.endpoint_host,
            "region": info.region,
            "model": model_id,
            "credential_id": str(self.credential.id),
            "credential_scope": self.credential.scope,
            "chunks": chunks,
            "audio_ms": audio_ms,
        }
        entry = audit.AuditEntry(
            audit.Action.REMOTE_DISPATCHED,
            "system",
            tenant_id=self.job.tenant_id,
            target_kind="job",
            target_id=str(self.job.id),
            details={k: v for k, v in details.items() if v is not None},
        )
        with begin(self.tenant) as conn:
            audit.record(conn, entry)
        log.info("Job %s: sending %d chunks (%d ms) to vendor %s", self.job.id, chunks, audio_ms, info.vendor)

    def called(self, info: VendorInfo, model_id: str, used: RemoteUsage) -> None:
        record = Usage(
            kind=usage.REMOTE_CALL,
            key_id=self.job.key_id,
            job_id=self.job.id,
            model_id=model_id,
            audio_ms=used.billable_ms,
            location="remote",
            vendor=info.vendor,
            bytes_out=used.bytes_sent,
            cost_micros=used.cost_micros,
            currency=used.currency,
            cost_estimated=used.estimated,
            vendor_request_id=used.vendor_request_id,
        )
        with begin(self.tenant) as conn:
            usage.add(conn, self.tenant, record)
        self._add(info.vendor, model_id, used)

    def _add(self, vendor: str, model_id: str, used: RemoteUsage) -> None:
        with self._lock:
            total = self.totals.setdefault(
                (vendor, model_id),
                {"vendor": vendor, "model": model_id, "calls": 0, "audio_ms": 0, "cost_micros": None},
            )
            total["calls"] += 1
            total["audio_ms"] += used.billable_ms
            if used.cost_micros is not None:
                total["cost_micros"] = (total["cost_micros"] or 0) + used.cost_micros
                total["currency"] = used.currency
                total["cost_estimated"] = total.get("cost_estimated", False) or used.estimated

    def summary(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(t) for t in self.totals.values()]


def _credential(row: VendorCredentialRow, settings: Any) -> Credential:
    current, previous = settings.secret_keys()
    box = secret_box(current, previous)
    if box is None:
        raise PermanentStageError("remote_unavailable", "no secret key")
    try:
        secret = credentials.unseal(box, row.sealed_secret, row.tenant_id, row.id)
    except SecretUnavailable:
        raise PermanentStageError("remote_unavailable", "credential does not open") from None
    scope = "tenant" if row.tenant_id is not None else "deployment"
    return Credential(row.id, scope, row.vendor, row.endpoint, row.region, Secret(secret))


def transport_of(settings: Any, scope: str) -> Transport:
    return Transport(
        policy=credentials.endpoint_policy(settings, "tenant" if scope == "tenant" else "deployment"),
        connect_timeout_secs=settings.remote_connect_timeout_secs,
        request_base_secs=settings.remote_request_base_secs,
        request_max_secs=settings.remote_request_max_secs,
        max_response_bytes=settings.remote_max_response_bytes,
    )


def _checked_row(job: JobRow, entry: ModelEntry, pool: Any, settings: Any) -> VendorCredentialRow:
    """The credential the job uses for ``entry``'s vendor, after the policy's check."""
    if entry.id not in getattr(pool, "remote", ()):
        raise PermanentStageError("remote_unavailable", "not a remote model of this worker")
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        own = tenants.get_own(conn, tenant)
        row = vendor_credentials.effective(conn, tenant, entry.vendor or "")
    policy = RemotePolicy.of(
        enabled=settings.remote_engines_enabled,
        tenant_policy=own.policy if own is not None else None,
        key_allowed=_key_allowed(job),
        processing=_processing(job),
    )
    level = policy.refusal(entry.vendor, row.region if row is not None else None)
    if level is not None:
        raise PermanentStageError("policy_forbids_remote", level)
    if row is None:
        raise PermanentStageError("remote_unavailable", "no credential")
    return row


@dataclass
class JobPool:
    """The pool as one job sees it: its remote models are adapters of its own; every
    other call goes to the worker's pool."""

    pool: Any
    adapters: dict[str, Any]
    logs: list[Dispatches]

    def __getattr__(self, name: str) -> Any:
        return getattr(self.pool, name)

    def expect(self, model_ids: Iterable[str]) -> None:
        self.pool.expect([m for m in model_ids if m not in self.adapters])

    def adapter(self, kind: Any, model_id: str | None = None) -> Any:
        if model_id in self.adapters:
            return self.adapters[model_id]
        return self.pool.adapter(kind, model_id)

    def recognizer_capabilities(self, model_id: str) -> Any:
        if model_id in self.adapters:
            return self.adapters[model_id].capabilities()
        return self.pool.recognizer_capabilities(model_id)

    def load(self, kind: Any, model_id: str | None = None) -> None:
        if model_id not in self.adapters:
            self.pool.load(kind, model_id)

    def remote_usage(self) -> list[dict[str, Any]]:
        return [total for each in self.logs for total in each.summary()]


def bind(job: JobRow, job_plan: Plan, pool: Any, load_settings: Callable[[], Any]) -> Any:
    """``pool`` itself when the plan runs no remote model; else the job's ``JobPool``
    (``PermanentStageError`` when the policy or the credentials do not allow it now).
    ``load_settings``: the ``RemoteEngineSettings``, read only for a remote job."""
    entries = remote_models(job_plan, pool)
    if not entries:
        return pool
    try:
        settings = load_settings()
    except ConfigurationError:
        raise PermanentStageError("remote_unavailable", "invalid remote engine settings") from None
    adapters: dict[str, Any] = {}
    logs: list[Dispatches] = []
    for entry in entries:
        made = remote.ADAPTERS.get(entry.adapter)
        if made is None:
            raise PermanentStageError("remote_unavailable", "no adapter")
        credential = _credential(_checked_row(job, entry, pool, settings), settings)
        dispatch = Dispatches(job, credential)
        adapters[entry.id] = made.make(entry, credential, transport_of(settings, credential.scope), dispatch)
        logs.append(dispatch)
    return JobPool(pool, adapters, logs)
