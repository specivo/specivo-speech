"""Remote engines in an inference job (added in 0.4.0): the job's own adapters, the checks
before and while audio leaves, and what each dispatch leaves behind.

The model pool only knows which remote models this worker may run (``ModelPool.remote``).
``bind`` gives the job a view of the pool (``JobPool``) in which each remote model of its
plan is a ``RemoteRoute``: opened on first use only, so a job whose chunks never reach a
remote model is not failed by a vendor withdrawn meanwhile. Opening checks the processing
policy as it is now (``check_now``): the deployment's ``REMOTE_ENGINES_ENABLED`` (this
worker's), the tenant (still active) and its vendor and region lists, the key (its permission frozen at submit,
``request.remote.key_allowed``, and its row now: not revoked or expired, ``remote_allowed``
still on), the request's ``processing``, then the credential and the region of its endpoint,
from the operator's catalogue. A refusal fails the job with ``policy_forbids_remote`` naming the
level, in the API's order; a credential that does not open, with ``remote_unavailable``.

Which credential is the submit's choice, recorded in the job's request (``core.remote_policy``,
``recorded_credential``): the tenant's own or the deployment's, and where it sends. The job
never uses the other one, nor another endpoint: that would be another account, another bill or
another place for the audio. When the recorded one is gone (deleted, own credentials no longer
allowed) or sends elsewhere, the job fails with ``remote_unavailable``. A new secret for the
same endpoint (a rotated key) serves the jobs that have not opened the old one yet.

The same check runs again before each stage run sends (``Dispatches.dispatching``, every
attempt) and every few chunks or seconds of a long run (``Dispatches.recheck``); a change
(a policy withdrawn, the key revoked, the credential replaced or deleted) stops the run
with ``policy_forbids_remote`` before the next chunk leaves.

Each dispatch writes, in its own transaction:

- before the first audio of a stage run leaves: an audit row ``remote.dispatched`` (the job,
  the file, the vendor, the endpoint's host and region, the model, the credential's id and
  scope, the chunks and milliseconds; never audio, text or the secret);
- after each call that sent audio, also one that failed after sending: a usage record of
  kind ``remote_call`` (vendor, billed or sent milliseconds, bytes sent, cost, the vendor's
  request id, ``call_failed``).

The job's result carries the sums per vendor and model over every attempt of the job, read
from those records (``remote_usage``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Connection

from specivo_speech.core import remote_policy
from specivo_speech.core.remote_policy import ANY, RemotePolicy, Target
from specivo_speech.core.secrets import SecretUnavailable
from specivo_speech.core.settings_base import ConfigurationError
from specivo_speech.core.tenant import TenantContext
from specivo_speech.engines import remote
from specivo_speech.engines.remote.contract import Credential, RemoteUsage, Secret, Transport, VendorInfo
from specivo_speech.net import vendor_credentials as credentials
from specivo_speech.pipeline.planner import Plan
from specivo_speech.registry.catalogue import ModelEntry
from specivo_speech.stages.errors import PermanentStageError
from specivo_speech.stages.protocols import StageContext
from specivo_speech.stages.types import AdapterInfo, AudioRef, Chunk, RecognizedChunk, RecognizeOptions
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import audit, keys, tenants, usage, vendor_credentials
from specivo_speech.store.repos.usage import Usage
from specivo_speech.store.rows import JobRow, VendorCredentialRow

log = logging.getLogger(__name__)


def remote_models(job_plan: Plan, pool: Any) -> list[ModelEntry]:
    """The plan's recognisers that are remote models of the catalogue."""
    catalogue = getattr(pool, "catalogue", None)
    if catalogue is None:
        return []
    entries = (catalogue.get(m) for m in dict.fromkeys(job_plan.recognizers()))
    return [e for e in entries if e is not None and e.location == "remote"]


def _processing(job: JobRow) -> str:
    transcription = (job.request or {}).get("transcription") or {}
    return str(transcription.get("processing") or ANY)


def _forbids(level: str) -> PermanentStageError:
    return PermanentStageError("policy_forbids_remote", level)


@dataclass(frozen=True)
class Checked:
    """The outcome of a check: the credential to use (sealed) and where it sends."""

    row: VendorCredentialRow
    target: Target


class CredentialGone(PermanentStageError):
    """The credential the job was submitted to use is not there any more."""

    def __init__(self, why: str) -> None:
        super().__init__("remote_unavailable", f"credential {why}")


def _credential_row(conn: Connection, job: JobRow, vendor: str, policy: RemotePolicy) -> VendorCredentialRow:
    """The credential recorded at submit, as it is now: the same scope and endpoint (its
    secret, and so its id, may be a newer one). ``CredentialGone`` otherwise."""
    recorded = remote_policy.recorded_credential(job.request, vendor)
    if recorded is None:
        raise CredentialGone("not recorded at submit")
    if recorded.scope == "tenant" and not policy.own_credentials:
        raise CredentialGone("of the tenant no longer allowed")
    tenant = TenantContext(job.tenant_id)
    row = vendor_credentials.of_scope(conn, tenant, vendor, recorded.scope, sealed=True)
    if row is None:
        raise CredentialGone(f"of the {recorded.scope} removed")
    if row.endpoint != recorded.endpoint:
        raise CredentialGone(f"of the {recorded.scope} now for another endpoint")
    return row


def check_now(job: JobRow, entry: ModelEntry, settings: Any) -> Checked:
    """Whether the job may send audio to ``entry``'s vendor now (``PermanentStageError``
    ``policy_forbids_remote`` naming the level otherwise): the levels in the API's order,
    then the credential recorded at submit (``CredentialGone``, ``remote_unavailable``), then
    its endpoint's region."""
    tenant, vendor = TenantContext(job.tenant_id), entry.vendor or ""
    with begin(tenant) as conn:
        own = tenants.get_own(conn, tenant)
        if own is None or own.status != "active":  # suspended (or gone) since the submit
            raise _forbids(remote_policy.TENANT)
        key_now = remote_policy.key_granted(job.request) and keys.remote_still_allowed(conn, tenant, job.key_id)
        policy = RemotePolicy.of(
            enabled=settings.remote_engines_enabled,
            tenant_policy=own.policy,
            key_allowed=key_now,
            processing=_processing(job),
        )
        level = policy.vendor_refusal(vendor)
        if level is not None:
            raise _forbids(level)
        row = _credential_row(conn, job, vendor, policy)
    target = remote_policy.target_of(row.scope, row.endpoint, row.region, remote_policy.endpoints_of(entry.options))
    if target is None:
        raise _forbids(remote_policy.CREDENTIAL)
    level = policy.refusal(vendor, target.region)
    if level is not None:
        raise _forbids(level)
    return Checked(row, target)


@dataclass
class Dispatches:
    """The ``DispatchLog`` of one remote model in one job: the checks, the audit row and the
    usage records."""

    job: JobRow
    entry: ModelEntry
    credential: Credential
    load_settings: Callable[[], Any]

    @property
    def tenant(self) -> TenantContext:
        return TenantContext(self.job.tenant_id)

    def recheck(self) -> None:
        """The policy as it is now, and the same credential still in force: for a run that
        opened it, one that is gone or replaced, also by a new secret, is withdrawn."""
        try:
            settings = self.load_settings()
        except ConfigurationError:
            raise PermanentStageError("remote_unavailable", "invalid remote engine settings") from None
        try:
            same = check_now(self.job, self.entry, settings).row.id == self.credential.id
        except CredentialGone:
            same = False
        if not same:
            raise _forbids(remote_policy.CREDENTIAL)

    def dispatching(self, info: VendorInfo, model_id: str, chunks: int, audio_ms: int) -> None:
        self.recheck()
        details = {
            "job_id": str(self.job.id),
            "file_id": str(self.job.input_file_id) if self.job.input_file_id else None,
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
            cost_micros=None if used.failed else used.cost_micros,
            currency=None if used.failed else used.currency,
            cost_estimated=used.estimated and not used.failed,
            vendor_request_id=used.vendor_request_id,
            call_failed=used.failed,
        )
        with begin(self.tenant) as conn:
            usage.add(conn, self.tenant, record)
        record.count_processed(self.tenant)


def _credential(checked: Checked, settings: Any) -> Credential:
    row = checked.row
    box = credentials.box(settings)
    if box is None or row.sealed_secret is None:
        raise PermanentStageError("remote_unavailable", "no secret key")
    try:
        secret = credentials.unseal(box, row.sealed_secret, row.tenant_id, row.vendor, row.endpoint)
    except SecretUnavailable:
        raise PermanentStageError("remote_unavailable", "credential does not open") from None
    scope = "tenant" if row.tenant_id is not None else "deployment"
    return Credential(row.id, scope, row.vendor, checked.target.endpoint, checked.target.region, Secret(secret))


def transport_of(settings: Any, scope: str) -> Transport:
    return Transport(
        policy=credentials.endpoint_policy(settings, "tenant" if scope == "tenant" else "deployment"),
        connect_timeout_secs=settings.remote_connect_timeout_secs,
        request_base_secs=settings.remote_request_base_secs,
        request_max_secs=settings.remote_request_max_secs,
        max_response_bytes=settings.remote_max_response_bytes,
    )


@dataclass
class RemoteRoute:
    """A remote model of the job's plan, opened (checked, its credential opened, its adapter
    made) when it is first asked to recognise. Its capabilities come from the catalogue."""

    job: JobRow
    entry: ModelEntry
    pool: Any
    load_settings: Callable[[], Any]
    _adapter: Any = field(default=None, repr=False)

    @property
    def kind(self) -> remote.RemoteAdapter:
        made = remote.ADAPTERS.get(self.entry.adapter)
        if made is None:
            raise PermanentStageError("remote_unavailable", "no adapter")
        return made

    def open(self) -> Any:
        if self._adapter is not None:
            return self._adapter
        if self.entry.id not in getattr(self.pool, "remote", ()):
            raise PermanentStageError("remote_unavailable", "not a remote model of this worker")
        made = self.kind
        try:
            settings = self.load_settings()
        except ConfigurationError:
            raise PermanentStageError("remote_unavailable", "invalid remote engine settings") from None
        checked = check_now(self.job, self.entry, settings)
        credential = _credential(checked, settings)
        dispatch = Dispatches(self.job, self.entry, credential, self.load_settings)
        self._adapter = made.make(self.entry, credential, transport_of(settings, credential.scope), dispatch)
        return self._adapter

    # -- the recogniser, opened on first use ---------------------------------------

    def info(self) -> AdapterInfo:
        if self._adapter is not None:
            return self._adapter.info()
        extra = (("vendor", self.entry.vendor),) if self.entry.vendor else ()
        return AdapterInfo(name=self.entry.adapter, library="http", location="remote", extra=extra)

    def capabilities(self) -> Any:
        return self.kind.capabilities(self.entry)

    def describe(self) -> VendorInfo:
        return self.open().describe()

    def limits(self) -> Any:
        return self.open().limits()

    def load(self, model: ModelEntry | None, device: str, compute_type: str) -> None:
        """Nothing to load: the model runs at the vendor."""

    def unload(self) -> None:
        """Nothing loaded."""

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: StageContext
    ) -> Iterator[RecognizedChunk]:
        if not chunks:
            return iter(())
        return self.open().recognize(audio, chunks, options, ctx=ctx)


@dataclass
class JobPool:
    """The pool as one job sees it: its remote models are routes of its own; every other
    call goes to the worker's pool."""

    pool: Any
    job: JobRow
    adapters: dict[str, RemoteRoute]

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
        """What the job sent to remote engines over all its attempts (its usage records)."""
        tenant = TenantContext(self.job.tenant_id)
        with begin(tenant) as conn:
            return usage.remote_calls(conn, tenant, self.job.id)


def bind(job: JobRow, job_plan: Plan, pool: Any, load_settings: Callable[[], Any]) -> Any:
    """``pool`` itself when the plan runs no remote model; else the job's ``JobPool``, its
    remote models opened on first use. ``load_settings``: the ``RemoteCallSettings``, read
    only when a remote model is used."""
    entries = remote_models(job_plan, pool)
    if not entries:
        return pool
    return JobPool(pool, job, {e.id: RemoteRoute(job, e, pool, load_settings) for e in entries})
