"""What the deployment can run now: the models of the live workers, the coverage table.

The catalogue (built-in plus ``MODELS_OVERLAY_DIR``) says what a model is; the workers
table says who has it. A worker registers the catalogue ids it can load (installed in
its ``MODELS_DIR``, adapter importable, device listed) at start and with every idle
heartbeat. ``snapshot`` joins the two for the live workers of the inference pool (seen
within ``LIVE_WORKER_SECS``). Any of them may claim a job, so a model is available only
when **every** one of them can load it (the intersection; a worker that lacks a model
others have is logged). The planner routes to exactly these models, and
``GET /v1/capabilities`` and ``GET /v1/models`` show them, so the answer matches what
runs. Remote models (added in 0.4.0) are narrowed per key by the processing policy
(``services.remote``) before they are planned or shown.

``conversion_presets`` (added in 0.3.0) comes from the encoders the live workers of the
``media`` pool found in their ffmpeg at start (``workers.encoders``): a preset is
``unavailable`` when one of them lacks its encoder, ``unknown`` while none has checked
(``core.conversions.availability``). Conversions and edits are refused on the same answer.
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
    PresetInfo,
)
from specivo_speech.core import conversions
from specivo_speech.core import pools as pool_names
from specivo_speech.core.settings import Settings
from specivo_speech.pipeline.planner import Available
from specivo_speech.registry import catalogue as cat
from specivo_speech.registry import coverage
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
    # Each conversion preset's availability on the live media workers (added in 0.3.0).
    presets: dict[conversions.Preset, conversions.Availability] = field(
        default_factory=lambda: conversions.availability([])
    )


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
        presets=preset_availability(conn),
    )


def preset_availability(conn: Connection) -> dict[conversions.Preset, conversions.Availability]:
    """Each preset's availability from the encoders the live media workers recorded at
    their start (``workers.encoders``; see ``core.conversions.availability``)."""
    return conversions.availability(workers.media_encoders(conn, LIVE_WORKER_SECS))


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
    return [
        LanguageCoverage(
            code=row.code,
            recognizers=list(row.recognizers),
            aligners=list(row.aligners),
            language_id=row.language_id,
            punctuators=list(row.punctuators),
            word_unit=row.word_unit,
        )
        for row in coverage.table(available.entries.values())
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
            language_detection=any(e.detects_language for e in recognizers),
            word_timings=word_timings,
            url_fetch=False,
            remote_engines=any(e.location == "remote" for e in recognizers),
            streaming=False,
        ),
        limits=Limits(max_upload_bytes=settings.max_upload_bytes),
        conversion_presets=[PresetInfo(name=str(p), status=str(a)) for p, a in snap.presets.items()],
    )


def catalogue_of(settings: Settings) -> cat.Catalogue:
    return cat.cached(settings.models_overlay_dir)
