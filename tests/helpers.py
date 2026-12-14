"""Store helpers for tests: play the worker's part without a model."""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Self

from sqlalchemy import Connection, func, insert, select

from specivo_speech.blob.base import BlobStore
from specivo_speech.blob.factory import open_store
from specivo_speech.core.ids import id_time, new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.pipeline.records import StageRecord
from specivo_speech.stages.types import RecSegment, Word
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import claiming, clock, jobs
from specivo_speech.store.repos._rows import identity
from specivo_speech.store.rows import JobRow
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.store.types import utcnow
from specivo_speech.transcript import build
from specivo_speech.workers.transcribe_job import _finish, _write_transcript

if TYPE_CHECKING:
    from tests.conftest import Tenant

WORKER = uuid.UUID("01900000-0000-7000-8000-000000000001")

FACTS = {
    "model": "whisper-large-v3",
    "language": "en",
    "diarize_method": "none",
    "duration_secs": 12.5,
    "transcribe_secs": 1.25,
    "device": "cpu",
}


def claim(
    worker_id: uuid.UUID = WORKER, lease_secs: float = 300, pools: tuple[str, ...] = ("inference", "media")
) -> JobRow:
    job = claim_or_none(worker_id, pools, lease_secs)
    assert job is not None, "nothing to claim"
    return job


def claim_or_none(
    worker_id: uuid.UUID = WORKER, pools: tuple[str, ...] = ("inference", "media"), lease_secs: float = 300
) -> JobRow | None:
    """What a worker's next claim takes. A job queued "now" a moment ago is claimable, but the
    clock of a database in a VM is set back by some milliseconds now and then: the job's
    ``run_after`` is then still ahead. A worker takes it at its next poll; here the claim waits
    for exactly that moment."""
    while True:
        with begin() as conn:
            job = claiming.claim_next(conn, pools, claiming.Claimant(worker_id, lease_secs))
            ahead = 0.0 if job is not None else _secs_until_claimable(conn, pools)
        if not 0 < ahead < CLOCK_STEP_SECS:
            return job
        time.sleep(ahead)


# The most a queued job's ``run_after`` is ahead because the database's clock was set back; the
# tests that make a job wait on purpose give it minutes.
CLOCK_STEP_SECS = 0.5


def _secs_until_claimable(conn: Connection, pools: Sequence[str]) -> float:
    """Until the first queued job of ``pools`` that is not claimable yet is (0: there is none)."""
    waiting = select(func.min(jobs_table.c.run_after)).where(
        jobs_table.c.status == "queued", jobs_table.c.pool.in_(pools), jobs_table.c.run_after > utcnow()
    )
    with guard.unguarded():
        first = conn.execute(waiting).scalar_one()
    return 0.0 if first is None else (first - clock.now(conn)).total_seconds()


def running_conversion(tenant: Tenant) -> uuid.UUID:
    """The id of a running media job of ``tenant`` (no file behind it); nothing else is queued."""
    job_id = new_id()
    with guard.unguarded(), begin() as conn:
        conn.execute(insert(jobs_table).values(**identity(job_id), tenant_id=tenant.id, type="conversion", request={}))
    assert claim(pools=("media",)).id == job_id
    return job_id


# The pipeline's output: one segment with aligned word times, and the stage records.
SEGMENTS: tuple[RecSegment, ...] = (
    RecSegment(
        chunk_index=0,
        start_ms=1000,
        end_ms=2500,
        text=" Good evening.",
        text_raw="good evening",
        language="en",
        words=(Word("Good", 1000, 1400, 0.91), Word("evening.", 1600, 2500, 0.87)),
        word_source="aligned",
    ),
)
RECORDS: tuple[StageRecord, ...] = (
    StageRecord("vad", "ok", model="silero-vad", library="faster-whisper 1.2.1", duration_ms=40),
    StageRecord("language_id", "skipped", reason="not_needed"),
    StageRecord("recognition", "ok", model="whisper-large-v3", library="faster-whisper 1.2.1", duration_ms=1250),
    StageRecord("alignment", "ok", model="wav2vec2-align", library="whisperx 3.8.5", duration_ms=90),
    StageRecord("diarization", "skipped", reason="not_requested"),
    StageRecord("punctuation", "ok", reason="in_recognition"),
)


def add_recognition_copy(
    store: BlobStore, tenant: TenantContext, file_id: uuid.UUID, content: bytes = b"spoken words"
) -> uuid.UUID:
    """A ``recognition`` copy of the file, as the media worker would leave it (with a
    probe of 1.5 s), so a job of the file goes straight to recognition."""
    from specivo_speech.blob import keys as blob_keys
    from specivo_speech.store.repos import files

    copy_id = new_id()
    key = blob_keys.file_content(tenant, copy_id)
    stored = store.for_tenant(tenant).put_bytes(key, content)
    with begin(tenant) as conn:
        files.create_derived(
            conn,
            tenant,
            files.NewDerivedFile(
                id=copy_id,
                derived_from_id=file_id,
                role="recognition",
                blob_key=key,
                size=stored.size,
                sha256=stored.sha256,
                media={
                    "container": "flac",
                    "duration_ms": 1500,
                    "stream_count": 1,
                    "has_video": False,
                    "audio_streams": [],
                },
            ),
        )
    return copy_id


def document(job: JobRow, segments: Sequence[RecSegment] | None = None, **run: Any) -> dict[str, Any]:
    """The version 1 transcript the worker would write for ``segments``."""
    transcript_id = run.pop("transcript_id", None) or new_id()
    given: dict[str, Any] = {
        "transcript_id": transcript_id,
        "job_id": job.id,
        "file_id": job.input_file_id or new_id(),
        "created_at": id_time(transcript_id),  # as the worker sets it
        "request": (job.request or {}).get("transcription") or {},
        "word_timings": "preferred",
        "duration_ms": 12500,
        "devices": {"recognition": "cpu", "alignment": "cpu"},
        "client_ref": job.client_ref,
        "metadata": job.metadata,
        **run,
    }
    output = build.Output(segments=SEGMENTS if segments is None else segments, records=RECORDS)
    return build.build(build.Run(**given), output)


def succeed(
    job: JobRow, store: BlobStore, segments: Sequence[RecSegment] | None = None, worker_id: uuid.UUID = WORKER
) -> uuid.UUID:
    """Finish a claimed job as the worker does; returns the transcript's id."""
    transcript = _write_transcript(job, store.for_tenant(TenantContext(job.tenant_id)), document(job, segments))
    with begin(TenantContext(job.tenant_id)) as conn:
        _finish(conn, job, worker_id, transcript, FACTS)
    return transcript.id


def fail(job: JobRow, worker_id: uuid.UUID = WORKER, retryable: bool = False) -> jobs.FailureOutcome | None:
    tenant = TenantContext(job.tenant_id)
    failure = jobs.Failure(error={"code": "Boom", "message": "boom"}, retryable=retryable, backoff=lambda _: 0)
    with begin(tenant) as conn:
        return jobs.record_failure(conn, tenant, job.id, worker_id=worker_id, failure=failure)


def store_of(settings: Any) -> BlobStore:
    """The blob store of these settings (the API's)."""
    return open_store(settings)


def other_id() -> uuid.UUID:
    return new_id()


def pin_id_clock(monkeypatch: Any, at: datetime) -> None:
    """Make ``new_id()`` read ``at`` as the time, also when ``at`` is earlier than the
    ids made before (the module's monotonic state is reset and restored by
    ``monkeypatch``). The database's ``now()`` stays the real time, so a row whose
    ``created_at`` came from the database clock no longer matches its id. One pinned
    millisecond holds about 2048 ids before the counter borrows the next one."""
    from types import SimpleNamespace

    from specivo_speech.core import ids

    ns = (at - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1) * 1_000
    monkeypatch.setattr(ids, "time", SimpleNamespace(time_ns=lambda: ns))
    monkeypatch.setattr(ids, "_last_ms", 0)


def move_to_pool(tenant: Any, job_id: uuid.UUID, pool: str) -> None:
    """Put a queued job into another pool (a state the workers reach in a race)."""
    from sqlalchemy import update

    from specivo_speech.store import guard
    from specivo_speech.store.tables import jobs as jobs_table

    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs_table).where(jobs_table.c.id == job_id).values(pool=pool))


def set_run_after(job_id: uuid.UUID, secs_ago: float) -> None:
    """Make a job claimable since ``secs_ago`` seconds (negative: not before that long
    from now), read from the database's clock, the one the claim compares against. The
    app's clock may differ from it (a database in a VM, in another container or on
    another host), so a test should not build a ``run_after`` or a lease from ``datetime.now``."""
    from sqlalchemy import update

    from specivo_speech.store import guard
    from specivo_speech.store.tables import jobs as jobs_table
    from specivo_speech.store.types import utc_after

    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs_table).where(jobs_table.c.id == job_id).values(run_after=utc_after(-secs_ago)))


def db_now() -> datetime:
    """The database's current time."""
    from sqlalchemy import select

    from specivo_speech.store.types import utcnow

    with begin() as conn:
        return conn.execute(select(utcnow())).scalar_one()


def make_due(tenant: Any, job_id: uuid.UUID) -> None:
    """A queued job waiting for its backoff may be claimed now."""
    from sqlalchemy import update

    from specivo_speech.store import guard
    from specivo_speech.store.tables import jobs as jobs_table
    from specivo_speech.store.types import utcnow

    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs_table).where(jobs_table.c.id == job_id).values(run_after=utcnow()))


# The models a test deployment has installed (one live inference worker reports them).
TEST_MODELS = (
    "whisper-small",
    "whisper-large-v3",
    "whisper-th-large-v3-combined",
    "gigaam-v4-ctc",
    "silero-vad-v6",
    "wav2vec2-base-960h-en",
    "wav2vec2-large-xlsr-53-th",
    "pyannote-community-1",
)


def plan_of(request: dict[str, Any], installed: Sequence[str] = TEST_MODELS) -> dict[str, Any]:
    """The plan the API would store for a job's ``request`` (``{"transcription": ...}``)
    on a deployment with ``installed``."""
    from specivo_speech.pipeline import planner
    from specivo_speech.registry import catalogue

    given = request["transcription"]
    cat = catalogue.cached()
    wanted = planner.Request(
        language=given.get("language") or "auto",
        tier=given.get("tier") or "balanced",
        pins=dict(given.get("models") or {}),
        word_timings=given.get("word_timings") or "preferred",
        diarization=(given.get("diarization") or {}).get("mode") or "preferred",
        candidates=tuple(given.get("language_candidates") or ()),
        code_switching=given.get("code_switching") or "off",
    )
    return planner.plan(wanted, planner.Available.of(cat.require(i) for i in installed)).to_json()


def register_inference_worker(
    installed: Sequence[str] = TEST_MODELS, pool: str = "inference", state: str = "idle"
) -> uuid.UUID:
    """A live inference worker row that has ``installed`` (what the planner routes to)."""
    from specivo_speech.store.repos import workers

    worker_id = new_id()
    with begin() as conn:
        workers.register(
            conn,
            workers.NewWorker(
                id=worker_id,
                kind="inference",
                host="node-1",
                version="0.1.0",
                pool=pool,
                state=state,
                installed=list(installed),
            ),
        )
    return worker_id


def skew_app_clock(monkeypatch: Any, module: Any, offset: timedelta) -> None:
    """Make ``datetime.now`` in ``module`` run ``offset`` off the database's clock, as a
    process on another host or in a VM may. Code that compares a stored time with "now"
    must not notice: it reads "now" from the database. Only the name ``datetime`` of the
    module is replaced (``from datetime import datetime``); a module that no longer reads
    the process's clock is left as it is."""
    real = datetime

    class _Skewed(real):
        @classmethod
        def now(cls, tz: Any = None) -> Self:
            return cls.fromtimestamp(real.now(UTC).timestamp() + offset.total_seconds(), tz)

    monkeypatch.setattr(module, "datetime", _Skewed, raising=False)
