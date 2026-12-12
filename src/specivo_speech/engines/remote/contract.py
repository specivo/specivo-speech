"""The contract of a remote engine: a recogniser that calls a vendor's API.

A remote recogniser is a ``stages.protocols.Recognizer`` with two more methods:

- ``describe() -> VendorInfo``: the vendor key, the endpoint's host and its region (the
  operator's, from the catalogue's endpoint list; written to the audit row of each dispatch
  and to the transcript's stage record), the regions the catalogue lists for the model and
  a note on the vendor's retention;
- ``limits() -> RemoteLimits``: the longest audio and the largest upload one call takes,
  and the formats sent; the recogniser's ``max_chunk_ms`` (which the chunk planner keeps
  every chunk inside) is already short enough for both.

It is made per job (``workers.remote_job``), never kept in the model pool: it holds the
job's credential (``Credential``, its secret wrapped in ``Secret``, which never shows in a
``repr``, log or error) and the job's ``DispatchLog``. Before the first byte of audio of a
stage run leaves, it calls ``DispatchLog.dispatching`` (the worker checks the policy again
and writes the audit row); during a long run, ``DispatchLog.recheck`` every few chunks or
seconds (a policy withdrawn meanwhile stops it); after each call that sent audio, also one
that failed after sending, ``DispatchLog.called`` with the call's ``RemoteUsage`` (the
worker writes a usage record). It never touches the database itself.

What is sent: the prepared audio only (mono 16 kHz FLAC), cut to the chunk, and the
chunk's language when known. Never the original upload, its name or tags, the client's
reference or metadata, or any tenant, key, job or file id.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from specivo_speech.net.egress import EgressPolicy
from specivo_speech.stages.protocols import Recognizer


class Secret:
    """A credential's secret: ``reveal()`` gives it; ``repr`` and ``str`` never do."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret('**********')"

    __str__ = __repr__

    def __reduce__(self) -> tuple:  # never pickled with its value
        raise TypeError("a Secret is not pickled")


@dataclass(frozen=True, slots=True)
class Credential:
    """A vendor credential opened for one job. ``scope``: ``tenant`` (the tenant's own) or
    ``deployment``. ``endpoint`` is the base URL the adapter appends its path to."""

    id: uuid.UUID
    scope: Literal["tenant", "deployment"]
    vendor: str
    endpoint: str
    region: str | None
    secret: Secret = field(repr=False)


@dataclass(frozen=True, slots=True)
class VendorInfo:
    vendor: str
    endpoint_host: str
    region: str | None = None
    regions: tuple[str, ...] = ()
    retention_note: str | None = None


@dataclass(frozen=True, slots=True)
class RemoteLimits:
    max_file_ms: int | None
    max_bytes: int | None
    formats: tuple[str, ...] = ("flac",)


@dataclass(frozen=True, slots=True)
class RemoteUsage:
    """One call. ``cost_micros``: millionths of ``currency``; the vendor's figure, else an
    estimate from the catalogue's price (``estimated``), else None. ``failed``: the call
    failed after its audio went out (``billable_ms`` is the audio sent; no cost)."""

    billable_ms: int
    cost_micros: int | None = None
    currency: str | None = None
    estimated: bool = False
    vendor_request_id: str | None = None
    bytes_sent: int = 0
    failed: bool = False


@dataclass(frozen=True, slots=True)
class Transport:
    """How a remote adapter may reach its vendor: the egress allowance of its credential
    and the call limits (``REMOTE_*`` settings)."""

    policy: EgressPolicy
    connect_timeout_secs: float = 10.0
    request_base_secs: float = 60.0
    request_max_secs: float = 1800.0
    max_response_bytes: int = 8 * 1024 * 1024

    def timeout_for(self, audio_ms: int) -> float:
        """One call: the base plus half the audio's duration, at most the maximum."""
        return min(self.request_base_secs + audio_ms / 2000, self.request_max_secs)


class DispatchLog(Protocol):
    """What the worker records of a remote stage (the adapter calls it)."""

    def dispatching(self, info: VendorInfo, model_id: str, chunks: int, audio_ms: int) -> None:
        """Before any audio of this stage run leaves: the policy's check and the audit row.
        Raises a ``PermanentStageError`` to stop it."""
        ...

    def recheck(self) -> None:
        """During a long stage run: the policy's check again (raises to stop sending)."""
        ...

    def called(self, info: VendorInfo, model_id: str, used: RemoteUsage) -> None:
        """After each call that sent audio (also one that failed after): the usage record."""
        ...


class RemoteRecognizer(Recognizer, Protocol):
    def describe(self) -> VendorInfo: ...

    def limits(self) -> RemoteLimits: ...


def chunks_ms(chunks: Sequence[object]) -> int:
    """The audio milliseconds of ``chunks`` (``stages.types.Chunk``)."""
    return sum(max(0, getattr(c, "end_ms", 0) - getattr(c, "start_ms", 0)) for c in chunks)
