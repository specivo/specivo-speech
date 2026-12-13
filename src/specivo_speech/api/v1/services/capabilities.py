"""What the deployment can run now: the models of the live workers, the coverage table.

The catalogue (built-in plus ``MODELS_OVERLAY_DIR``) says what a model is; the workers
table says who has it. A worker registers the catalogue ids it can load (installed in
its ``MODELS_DIR``, adapter importable, device listed) at start and with every idle
heartbeat. ``snapshot`` joins the two for each inference pool of ``INFERENCE_POOLS``, from
its live workers (seen within ``LIVE_WORKER_SECS``). Any worker of a pool may claim its
jobs, so a model is available there only when **every** one of them can load it (the
intersection; a worker that lacks a model others have is logged). A pool without a live
worker is away and not shown, except one marked ``on_demand`` (added in 0.4.0): it has the
models its last worker had, and its jobs wait. The planner routes to exactly these models, pool by
pool, and ``GET /v1/capabilities`` and ``GET /v1/models`` show them, so the answer matches
what runs. Remote models (added in 0.4.0) are narrowed per key by the processing policy
(``services.remote``) before they are planned or shown.

``conversion_presets`` (added in 0.3.0) comes from what the live workers of the ``media``
pool found in their ffmpeg at start, encoders and muxers (``media.encoders``): a preset is
``unavailable`` when one of them lacks its encoder, ``unknown`` while none has checked
(``core.conversions.availability``); ``conversion_formats`` (added in 0.4.0) says the same of the
custom formats, ``unavailable`` also while a live worker of an older release does not know them.
Conversions and edits are refused on the same answer.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cached_property

from sqlalchemy import Connection

from specivo_speech.api.v1.schemas.output_formats import FormatInfo, FormatRate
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
from specivo_speech.core import conversions, output_formats
from specivo_speech.core.pools import MEDIA, ON_DEMAND
from specivo_speech.core.settings import Settings
from specivo_speech.pipeline.planner import Available
from specivo_speech.pipeline.pool_choice import PoolModels, joined
from specivo_speech.registry import catalogue as cat
from specivo_speech.registry import coverage
from specivo_speech.registry.catalogue import TIERS, ModelEntry
from specivo_speech.store import rows
from specivo_speech.store.repos import workers
from specivo_speech.store.repos.workers import LIVE_WORKER_SECS
from specivo_speech.transcript import v1 as transcript_v1

log = logging.getLogger("api.capabilities")


@dataclass(frozen=True)
class Snapshot:
    """The inference workers' models by pool, joined with the catalogue."""

    live: dict[str, int] = field(default_factory=dict)  # pool -> live workers (any pool but media)
    # The pools a job can be planned for now, in order of preference.
    pools: tuple[PoolModels, ...] = ()
    # The configured pools without a live worker that are not started on demand, with the models
    # of their last worker: never planned for, never shown (``pool_choice.PoolAway``).
    away: tuple[PoolModels, ...] = ()
    catalogue: cat.Catalogue = field(default_factory=cat.Catalogue)
    # Each conversion preset's availability on the live media workers (added in 0.3.0).
    presets: dict[conversions.Preset, conversions.Availability] = field(
        default_factory=lambda: conversions.availability([])
    )
    # Each custom format's, by codec and container (added in 0.4.0).
    formats: dict[conversions.FormatKey, conversions.Availability] = field(
        default_factory=lambda: conversions.format_availability([])
    )

    @cached_property
    def available(self) -> Available:
        """The models of every pool together, in the catalogue's order."""
        found = joined(self.pools).entries
        return Available.of(e for e in self.catalogue if e.id in found)

    def pools_with(self, model_id: str) -> list[str]:
        return [pool.name for pool in self.pools if model_id in pool.available.entries]


def _pools_of(pool: str) -> list[str]:
    return [p for p in rows.pool_names(pool) if p != MEDIA]


def _common(pool: str, lists: list[list[str]]) -> set[str]:
    """The ids every worker of ``pool`` has; a warning names the ones only some have."""
    if not lists:
        return set()
    common = set(lists[0]).intersection(*lists[1:])
    uneven = set().union(*lists) - common
    if uneven:
        log.warning(
            "Inference workers of the pool %s have different models installed; only the ones every worker has are "
            "routed to. Install these on every inference worker of the pool: %s",
            pool,
            ", ".join(sorted(uneven)),
        )
    return common


def snapshot(conn: Connection, settings: Settings) -> Snapshot:
    """What runs now (``conn``: any transaction; the workers table has no tenant)."""
    catalogue = catalogue_of(settings)
    installed: dict[str, list[list[str]]] = defaultdict(list)  # pool -> what each live worker has
    for pools, ids in workers.installed_models(conn, LIVE_WORKER_SECS):
        for name in _pools_of(pools):
            installed[name].append(ids)
    found: list[PoolModels] = []
    away: list[PoolModels] = []
    for pool in settings.planned_pools():
        live = installed.get(pool.name, [])
        ids = _common(pool.name, live) if live else workers.last_installed(conn, pool.name)
        if ids is not None:  # else it never had a worker: nothing is known of it
            models_of = PoolModels(pool.name, Available.of(e for e in catalogue if e.id in ids), workers=len(live))
            (found if live or pool.on_demand else away).append(models_of)
    media = workers.media_encoders(conn, LIVE_WORKER_SECS)
    return Snapshot(
        live={name: len(lists) for name, lists in installed.items()},
        pools=tuple(found),
        away=tuple(away),
        catalogue=catalogue,
        presets=conversions.availability(media),
        formats=conversions.format_availability(media),
    )


def writable(conn: Connection, chosen: conversions.Options) -> conversions.Availability:
    """Whether the live media workers can write one preset, in the container a request names, or
    one custom format (``core.conversions``)."""
    return conversions.writable(workers.media_encoders(conn, LIVE_WORKER_SECS), chosen)


def split_edits(conn: Connection) -> conversions.Availability:
    """Whether the live media workers run an edit with one output per channel."""
    return conversions.split_edits(workers.media_encoders(conn, LIVE_WORKER_SECS))


def _formats(found: dict[conversions.FormatKey, conversions.Availability]) -> list[FormatInfo]:
    return [
        FormatInfo(
            codec=str(codec),
            container=str(container),
            sample_rates=[
                FormatRate(sample_rate=rate, bitrates_kbps=list(allowed.bitrates_kbps))
                for rate, allowed in output_formats.CODECS[codec].rates.items()
            ],
            default_sample_rate=output_formats.CODECS[codec].default_rate,
            default_kbps_per_channel=output_formats.CODECS[codec].kbps_per_channel,
            status=str(status),
        )
        for (codec, container), status in found.items()
    ]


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
    return ModelList(data=[_resource(e, snap.pools_with(e.id)) for e in snap.available.entries.values()])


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


def _pool_infos(snap: Snapshot) -> list[PoolInfo]:
    """The pools with a live worker, and those on demand whose last worker's models are known."""
    waiting = {pool.name: 0 for pool in snap.pools if not pool.workers}
    return [
        PoolInfo(name=name, available="now" if count else ON_DEMAND, workers=count)
        for name, count in sorted({**snap.live, **waiting}.items())
    ]


def capabilities(snap: Snapshot, settings: Settings) -> Capabilities:
    available = snap.available
    recognizers = available.of_kind("recognizer")
    word_timings = bool(available.of_kind("aligner")) or any(e.native_word_timings for e in recognizers)
    return Capabilities(
        transcript_format_versions=[transcript_v1.VERSION],
        pools=_pool_infos(snap),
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
        conversion_formats=_formats(snap.formats),
    )


def catalogue_of(settings: Settings) -> cat.Catalogue:
    return cat.cached(settings.models_overlay_dir)
