"""What the deployment can run now: the models of the live workers, the coverage table.

The catalogue (built-in plus ``MODELS_OVERLAY_DIR``) says what a model is; the workers
table says who has it. A worker registers the catalogue ids it can load (installed in
its ``MODELS_DIR``, adapter importable, device listed) at start and with every idle
heartbeat. ``snapshot`` joins the two for the live workers of the inference pool (seen
within ``LIVE_WORKER_SECS``). Any of them may claim a job, so a model is available only
when **every** one of them can load it (the intersection; a worker that lacks a model
others have is logged). The planner routes to exactly these models, and
``GET /v1/capabilities`` and ``GET /v1/models`` show them, so the answer matches what
runs. Every model is local today, so no tenant or key policy narrows the list yet.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import Connection

from specivo_speech.api.v1.schemas.service import (
    Capabilities,
    Features,
    LanguageCoverage,
    Limits,
    ModelDevice,
    ModelLicence,
    ModelList,
    ModelResource,
    PoolInfo,
)
from specivo_speech.core import pools as pool_names
from specivo_speech.core.settings import Settings
from specivo_speech.pipeline.planner import Available
from specivo_speech.registry import catalogue as cat
from specivo_speech.registry.catalogue import TIERS, ModelEntry
from specivo_speech.store import rows
from specivo_speech.store.repos import workers
from specivo_speech.transcript import v1 as transcript_v1

log = logging.getLogger("api.capabilities")

# A worker counts as live when it was heard from within this many seconds (an idle
# worker beats every JOB_HEARTBEAT_SECS, 30 by default).
LIVE_WORKER_SECS = 300.0


@dataclass(frozen=True)
class Snapshot:
    """The live inference workers' models, joined with the catalogue."""

    workers: int = 0
    pools: dict[str, int] = field(default_factory=dict)  # pool -> live workers
    model_pools: dict[str, list[str]] = field(default_factory=dict)  # model id -> pools
    available: Available = field(default_factory=lambda: Available({}))
    catalogue: cat.Catalogue = field(default_factory=cat.Catalogue)


def _pools_of(pool: str) -> list[str]:
    return [p for p in rows.pool_names(pool) if p != pool_names.MEDIA]


def _common(lists: list[list[str]]) -> set[str]:
    """The ids every worker has; a warning names the ones only some have."""
    if not lists:
        return set()
    common = set(lists[0]).intersection(*lists[1:])
    uneven = set().union(*lists) - common
    if uneven:
        log.warning(
            "Inference workers have different models installed; only the ones every worker has are routed to. "
            "Install these on every inference worker: %s",
            ", ".join(sorted(uneven)),
        )
    return common


def snapshot(conn: Connection, catalogue: cat.Catalogue) -> Snapshot:
    """What runs now (``conn``: any transaction; the workers table has no tenant)."""
    rows = [(_pools_of(pool), ids) for pool, ids in workers.installed_models(conn, LIVE_WORKER_SECS)]
    claimers = [ids for names, ids in rows if pool_names.INFERENCE in names]
    common = _common(claimers)
    pools: dict[str, int] = defaultdict(int)
    for names, _ids in rows:
        for name in names:
            pools[name] += 1
    entries = [e for e in catalogue if e.id in common]
    return Snapshot(
        workers=len(claimers),
        pools=dict(pools),
        model_pools={e.id: [pool_names.INFERENCE] for e in entries},
        available=Available.of(entries),
        catalogue=catalogue,
    )


def _resource(entry: ModelEntry, pools: Sequence[str]) -> ModelResource:
    return ModelResource(
        id=entry.id,
        label=entry.label,
        kind=entry.kind,
        adapter=entry.adapter,
        location=entry.location,
        tier=entry.tier,
        languages=list(entry.languages),
        capabilities=dict(entry.capabilities),
        pools=list(pools),
        devices=[ModelDevice.model_validate(d.model_dump()) for d in entry.devices],
        licence=ModelLicence.model_validate(entry.licence.model_dump()),
        gated=entry.gated,
        status=entry.status,
        size_bytes=entry.size(),
    )


def models(snap: Snapshot) -> ModelList:
    return ModelList(data=[_resource(e, snap.model_pools.get(e.id, [])) for e in snap.available.entries.values()])


def _coverage(available: Available) -> list[LanguageCoverage]:
    recognizers, aligners = available.of_kind("recognizer"), available.of_kind("aligner")
    codes = sorted({lang for e in recognizers for lang in e.languages})
    return [
        LanguageCoverage(
            code=code,
            recognizers=[e.id for e in recognizers if e.covers(code)],
            aligners=[e.id for e in aligners if e.covers(code)],
            language_id=any(e.covers(code) and e.detects_language for e in recognizers),
            punctuators=[e.id for e in available.of_kind("punctuator") if e.covers(code)],
        )
        for code in codes
    ]


def capabilities(snap: Snapshot, settings: Settings) -> Capabilities:
    available = snap.available
    recognizers = available.of_kind("recognizer")
    word_timings = bool(available.of_kind("aligner")) or any(e.native_word_timings for e in recognizers)
    return Capabilities(
        transcript_format_versions=[transcript_v1.VERSION],
        pools=[PoolInfo(name=name, available="now", workers=n) for name, n in sorted(snap.pools.items())],
        models=models(snap).data,
        languages=_coverage(available),
        tiers=[t for t in TIERS if any(e.tier == t for e in recognizers)],
        features=Features(
            diarization=bool(available.of_kind("diarizer")),
            word_timings=word_timings,
            url_fetch=False,
            remote_engines=False,
            streaming=False,
        ),
        limits=Limits(max_upload_bytes=settings.max_upload_bytes),
    )


def catalogue_of(settings: Settings) -> cat.Catalogue:
    return cat.cached(settings.models_overlay_dir)
