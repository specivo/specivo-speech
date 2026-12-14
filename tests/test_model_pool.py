"""The model pool: fake models of declared sizes, loaded and unloaded within a budget.

Load counts, eviction order (models of the running job last, then GreedyDual credit:
recency weighted by load time), budget accounting per memory domain, the aligner cap,
warm models, idle unload, the budget's default, and the aligner of a job.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.engines import memory, pool
from specivo_speech.engines.pool import Budget, ModelDoesNotFit, ModelPool, PooledAligner
from specivo_speech.registry import catalogue
from specivo_speech.registry.catalogue import Catalogue, Device, ModelEntry, UnknownModel
from specivo_speech.stages.errors import PermanentStageError
from specivo_speech.stages.types import AudioRef, RecSegment

BASE = catalogue.cached()


def _sized(base: str, new_id: str, mb: int, decode_mb: int | None = None) -> ModelEntry:
    """A catalogue entry like ``base`` with id ``new_id`` that holds ``mb`` on any device
    once loaded and needs ``decode_mb`` more while it decodes."""
    devices = tuple(
        Device(device=d, compute_types=("int8",), memory_mb=mb, decode_mb=decode_mb) for d in ("cpu", "cuda")
    )
    return BASE.require(base).model_copy(update={"id": new_id, "devices": devices})


def _entries() -> Catalogue:
    items = [
        _sized("whisper-base", "rec-a", 1000),
        _sized("whisper-base", "rec-b", 1000),
        _sized("whisper-base", "dec-a", 1000, decode_mb=1500),
        _sized("whisper-base", "dec-b", 1000, decode_mb=800),
        _sized("gigaam-v4-ctc", "rec-c", 3000),
        _sized("wav2vec2-base-960h-en", "align-en", 500),
        _sized("wav2vec2-large-xlsr-53-russian", "align-ru", 500),
        _sized("wav2vec2-large-xlsr-53-th", "align-th", 500),
        _sized("pyannote-community-1", "diar", 800),
        _sized("silero-vad-v6", "vad", 50),
    ]
    return Catalogue({e.id: e for e in items})


@dataclass
class Clock:
    now: float = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class FakeModel:
    """An adapter whose load takes ``load_secs`` on the test clock."""

    clock: Clock
    load_secs: float = 1.0
    loaded: Any = None
    loads: int = 0
    unloads: int = 0

    def load(self, entry: Any, device: str, compute_type: str) -> None:
        self.clock.now += self.load_secs
        self.loaded, self.loads = (entry.id, device), self.loads + 1

    def unload(self) -> None:
        self.loaded, self.unloads = None, self.unloads + 1

    def info(self) -> Any:
        return "fake"

    def align(self, audio: Any, segments: Any, language: str, *, ctx: Any) -> list[RecSegment]:
        return [s for s in segments]


@dataclass
class Rig:
    clock: Clock = field(default_factory=Clock)
    trims: list[int] = field(default_factory=list)
    slow: dict[str, float] = field(default_factory=dict)  # adapter name -> load seconds

    def pool(self, host_mb: int | None = 4000, **kw: Any) -> ModelPool:
        names = ("silero-vad", "faster-whisper", "gigaam", "wav2vec2-align", "pyannote")
        return ModelPool(
            device=kw.pop("device", "cpu"),
            compute_type="int8",
            catalogue=_entries(),
            models_dir=Path("/nonexistent"),
            budget=kw.pop("budget", Budget(host_mb)),
            adapters={n: (lambda n=n: FakeModel(self.clock, self.slow.get(n, 1.0))) for n in names},
            clock=self.clock,
            **kw,
        )

    def tick(self, secs: float = 1.0) -> None:
        self.clock.now += secs


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Rig:
    made = Rig()
    monkeypatch.setattr(memory, "trim_process_memory", lambda: made.trims.append(1))
    # Every entry counts as installed here; tests of loadable() replace this.
    monkeypatch.setattr(
        "specivo_speech.registry.installed.loadable_ids", lambda cat, models_dir, devices: [e.id for e in cat]
    )
    return made


def _loads(p: ModelPool) -> dict[str, int]:
    return dict(p.stats.loads)


# -- load counts and the budget ----------------------------------------------------


def test_two_models_that_fit_alternate_without_reloading(rig: Rig) -> None:
    p = rig.pool(host_mb=2500)
    for _ in range(5):
        for model_id in ("rec-a", "rec-b"):
            p.expect([model_id])
            p.load("recognizer", model_id)
            rig.tick()
    assert _loads(p) == {"rec-a": 1, "rec-b": 1}
    assert not p.stats.evictions and rig.trims == []
    assert p.loaded_ids() == ["rec-a", "rec-b"] and p.used_mb() == 2000


def test_a_budget_that_fits_one_evicts_on_every_switch(rig: Rig) -> None:
    p = rig.pool(host_mb=1500)
    for _ in range(3):
        for model_id in ("rec-a", "rec-b"):
            p.expect([model_id])
            p.load("recognizer", model_id)
            assert p.used_mb() <= 1500
            rig.tick()
    assert _loads(p) == {"rec-a": 3, "rec-b": 3}
    assert sum(p.stats.evictions.values()) == 5 and len(rig.trims) == 5, "memory given back after each eviction"
    a = p.adapter("recognizer", "rec-a")
    assert a.unloads == 3 and a.loaded is None


def test_the_running_jobs_models_are_evicted_last(rig: Rig) -> None:
    p = rig.pool(host_mb=2400)
    p.load("recognizer", "rec-a")
    rig.tick()
    p.load("recognizer", "rec-b")  # more recent than rec-a
    rig.tick()
    p.expect(["rec-a", "align-en"])  # a job of rec-a: rec-b goes, though rec-a is older
    p.load("aligner", "align-en")
    assert p.loaded_ids() == ["rec-a", "align-en"]
    assert dict(p.stats.evictions) == {"rec-b": 1}


def test_eviction_weighs_recency_by_load_cost(rig: Rig) -> None:
    rig.slow = {"gigaam": 30.0, "faster-whisper": 0.5}
    p = rig.pool(host_mb=5000)
    p.load("recognizer", "rec-c")  # 3000 MB, 30 s to load
    rig.tick()
    p.load("recognizer", "rec-a")  # 1000 MB, 0.5 s, used later
    rig.tick()
    p.expect(["rec-b"])
    p.load("recognizer", "rec-b")  # fits: 5000
    rig.tick()
    p.expect(["diar"])
    p.load("diarizer", "diar")  # needs 800 more: the cheap one goes, not the older slow one
    assert dict(p.stats.evictions) == {"rec-a": 1}
    assert "rec-c" in p.loaded_ids()


def test_plain_lru_when_load_costs_are_equal(rig: Rig) -> None:
    p = rig.pool(host_mb=2000)
    p.load("recognizer", "rec-a")
    rig.tick()
    p.load("recognizer", "rec-b")
    rig.tick()
    p.load("recognizer", "rec-a")  # used again: rec-b is now the least recent
    rig.tick()
    p.load("diarizer", "diar")
    assert dict(p.stats.evictions) == {"rec-b": 1}


def test_a_model_that_cannot_fit_beside_the_warm_ones(rig: Rig) -> None:
    p = rig.pool(host_mb=3500, warm=("rec-a",))
    p.load_warm()
    with pytest.raises(ModelDoesNotFit, match="rec-c needs 3000 MB"):
        p.load("recognizer", "rec-c")
    assert p.loaded_ids() == ["rec-a"], "a warm model is never evicted"


def test_a_load_leaves_room_for_the_decode_working_memory_of_the_job(rig: Rig) -> None:
    p = rig.pool(host_mb=3000)
    p.load("recognizer", "rec-b")
    rig.tick()
    p.expect(["dec-a"])  # holds 1000 once loaded, needs 1500 more to decode
    p.load("recognizer", "dec-a")
    assert 1000 + 1000 + 1500 > 3000
    assert p.loaded_ids() == ["dec-a"] and dict(p.stats.evictions) == {"rec-b": 1}
    assert p.used_mb() == 1000, "only the loaded memory is counted as used"


def test_a_loaded_model_gets_its_decode_memory_back_before_it_is_used_again(rig: Rig) -> None:
    p = rig.pool(host_mb=3000)
    for job in (["dec-a"], ["rec-b", "align-en"]):  # the second fills what dec-a decoded in
        p.expect(job)
        for model_id in job:
            p.load("aligner" if model_id.startswith("align") else "recognizer", model_id)
            rig.tick()
    assert sorted(p.loaded_ids()) == ["align-en", "dec-a", "rec-b"]
    rig.trims.clear()

    p.expect(["dec-a"])
    p.load("recognizer", "dec-a")

    assert "dec-a" in p.loaded_ids() and p.used_mb() + 1500 <= 3000
    assert _loads(p)["dec-a"] == 1 and rig.trims == [1]


def test_using_a_loaded_model_keeps_the_jobs_recognizer_loaded(rig: Rig) -> None:
    p = rig.pool(host_mb=3000)
    for kind, model_id in (("recognizer", "dec-a"), ("vad", "vad"), ("recognizer", "rec-b")):
        p.expect([model_id])
        p.load(kind, model_id)  # type: ignore[arg-type]
        rig.tick()
    with p.using("recognizer", "rec-b"):  # a guest holds it, so only dec-a could go
        p.expect(["vad", "dec-a"])
        p.load("vad", "vad")  # decodes in no room of its own: the job's recogniser makes it later
        assert sorted(p.loaded_ids()) == ["dec-a", "rec-b", "vad"]


def test_a_loaded_model_is_used_even_when_nothing_can_make_room(rig: Rig) -> None:
    p = rig.pool(host_mb=3000)
    p.expect(["dec-a"])
    p.load("recognizer", "dec-a")
    p.budget = Budget(1200)  # less than it needs to decode, and nothing else is loaded
    p.load("recognizer", "dec-a")
    assert p.loaded_ids() == ["dec-a"]


def test_decode_memory_of_models_outside_the_job_is_not_reserved(rig: Rig) -> None:
    p = rig.pool(host_mb=3000)
    p.load("recognizer", "dec-a")  # outside the job below
    p.expect(["rec-a", "rec-b"])
    p.load("recognizer", "rec-a")
    p.load("recognizer", "rec-b")
    assert p.loaded_ids() == ["dec-a", "rec-a", "rec-b"] and not p.stats.evictions, "dec-a's 1500 MB is not reserved"


def test_the_job_reserves_its_largest_decode_memory_not_the_sum(rig: Rig) -> None:
    p = rig.pool(host_mb=3500)
    p.expect(["dec-a", "dec-b"])  # decode 1500 and 800: the stages run one after the other
    p.load("recognizer", "dec-a")
    p.load("recognizer", "dec-b")  # 1000 + 1000 + max(1500, 800) = 3500 fits
    assert p.loaded_ids() == ["dec-a", "dec-b"] and not p.stats.evictions


def test_a_whisper_models_decode_memory_follows_the_batch_size(rig: Rig) -> None:
    # dec-a: 1000 MB loaded, 1500 MB to decode a batch of 16; with a batch of 8 it is 750.
    full = rig.pool(host_mb=3200)
    full.load("recognizer", "rec-b")
    full.expect(["dec-a"])
    full.load("recognizer", "dec-a")
    assert full.loaded_ids() == ["dec-a"], "1000 + 1000 + 1500 > 3200: rec-b makes room"
    half = rig.pool(host_mb=3200, whisper_batch_size=8)
    half.load("recognizer", "rec-b")
    half.expect(["dec-a"])
    half.load("recognizer", "dec-a")
    assert half.loaded_ids() == ["dec-a", "rec-b"], "1000 + 1000 + 750 fits"
    assert pool.decode_mb(BASE.require("silero-vad-v6"), "cpu", whisper_batch_size=1) == 520, "only Whisper scales"
    assert pool.decode_mb(BASE.require("whisper-small"), "cpu", whisper_batch_size=1) == 525


def test_gigaams_decode_memory_grows_only_above_its_measured_batch(rig: Rig) -> None:
    from specivo_speech.engines import gigaam_asr

    assert pool.GIGAAM_DECODE_BATCH_SIZE == gigaam_asr.DEFAULT_BATCH_SIZE, "measured at the engine's default"
    gigaam = BASE.require("gigaam-v4-ctc")
    listed = gigaam.device("cpu")
    assert listed is not None and listed.decode_mb == 950
    # Up to the default the recording's length drives it: a batch of 1 needs as much as 4.
    assert [pool.decode_mb(gigaam, "cpu", gigaam_batch_size=b) for b in (1, 2, 4)] == [950, 950, 950]
    assert pool.decode_mb(gigaam, "cpu", gigaam_batch_size=8) == 1900
    assert pool.decode_mb(gigaam, "cpu", gigaam_batch_size=6) == 1425
    assert pool.decode_mb(gigaam, "cpu", whisper_batch_size=1) == 950, "Whisper's batch does not touch it"
    whisper = BASE.require("whisper-small")
    assert pool.decode_mb(whisper, "cpu", gigaam_batch_size=16) == 8400, "nor GigaAM's Whisper's"
    # The pool counts the worker's own GigaAM batch.
    big = rig.pool(host_mb=10_000, gigaam_batch_size=8)
    assert big._decode_of(gigaam, "cpu") == 1900
    assert rig.pool(host_mb=10_000)._decode_of(gigaam, "cpu") == 950


@pytest.mark.parametrize("order", [("dec-a", "rec-b"), ("rec-b", "dec-a")])
def test_warm_models_reserve_the_largest_decode_whatever_their_order(rig: Rig, order: tuple[str, str]) -> None:
    p = rig.pool(host_mb=3400, warm=order)  # 1000 + 1000 + 1500 = 3500
    with pytest.raises(ModelDoesNotFit):
        p.load_warm()
    fits = rig.pool(host_mb=3500, warm=order)
    fits.load_warm()
    assert sorted(fits.loaded_ids()) == ["dec-a", "rec-b"]


def test_a_pinned_models_decode_memory_limits_what_else_is_loadable(rig: Rig) -> None:
    p = rig.pool(host_mb=3600, warm=("dec-a",))  # 1000 held for good, 1500 reserved for its jobs
    p.load_warm()
    assert "rec-b" in p.loadable() and "align-en" in p.loadable()
    assert "rec-c" not in p.loadable(), "3000 + 1500 does not fit in the 2600 left beside dec-a"


def test_a_model_whose_decode_never_fits_is_not_loadable(rig: Rig) -> None:
    p = rig.pool(host_mb=2400)  # 1000 + 1500 > 2400
    assert "dec-a" not in p.loadable() and "dec-b" in p.loadable() and "rec-a" in p.loadable()
    with pytest.raises(ModelDoesNotFit, match="dec-a needs 1000 MB and 1500 MB to decode"):
        p.load("recognizer", "dec-a")
    assert p.loaded_ids() == []


def test_warm_models_are_pinned_and_must_fit(rig: Rig) -> None:
    p = rig.pool(host_mb=2100, warm=("rec-a", "vad"))
    p.load_warm()
    assert _loads(p) == {"rec-a": 1, "vad": 1}
    p.load("recognizer", "rec-b")
    p.load("diarizer", "diar")  # rec-b makes room; the warm ones stay
    assert p.loaded_ids() == ["rec-a", "diar", "vad"] and dict(p.stats.evictions) == {"rec-b": 1}
    with pytest.raises(ModelDoesNotFit):
        p.load("recognizer", "rec-c")
    assert p.loaded_ids() == ["rec-a", "diar", "vad"], "a model that can never fit unloads nothing"
    rig.tick(100)
    assert p.unload_idle(10) == ["diar"], "warm models stay through idle unload"
    with pytest.raises(ModelDoesNotFit, match="WARM_MODELS"):
        rig.pool(host_mb=3500, warm=("rec-a", "rec-c")).load_warm()


def test_the_log_names_the_warm_model_that_failed(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    p = rig.pool(host_mb=2100, warm=("rec-a",))

    def broken(slot: object) -> None:
        raise RuntimeError("a library's words")

    monkeypatch.setattr(p, "_ensure", broken)
    with pytest.raises(RuntimeError):
        p.load_warm()
    assert "Warm model rec-a could not be loaded" in caplog.text and "library" not in caplog.text


def test_a_warm_model_that_cannot_load_here_stops_the_start(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("specivo_speech.registry.installed.loadable_ids", lambda cat, models_dir, devices: ["vad"])
    p = rig.pool(host_mb=4000, warm=("vad", "rec-a"))
    with pytest.raises(ModelDoesNotFit, match="rec-a cannot load on this worker"):
        p.load_warm()


def test_no_budget_means_no_limit(rig: Rig) -> None:
    p = rig.pool(host_mb=None)
    for model_id in ("rec-a", "rec-b", "rec-c"):
        p.load("recognizer", model_id)
    assert len(p.loaded_ids()) == 3 and not p.stats.evictions
    assert "host 5000/- MB (3 models)" in str(p)


# -- aligners ----------------------------------------------------------------------


def test_aligners_kept_caps_the_languages_loaded(rig: Rig) -> None:
    p = rig.pool(host_mb=10_000, aligners_kept=2)
    for model_id in ("align-en", "align-ru", "align-en", "align-th"):
        p.load("aligner", model_id)
        rig.tick()
    assert p.loaded_ids() == ["align-en", "align-th"], "the least recent other aligner went"
    assert dict(p.stats.evictions) == {"align-ru": 1}


def test_alternating_languages_keep_both_aligners_warm(rig: Rig) -> None:
    p = rig.pool(host_mb=3000, aligners_kept=2)
    audio = AudioRef(path=Path("x.flac"), duration_ms=1000)
    ctx = _Ctx()
    for language in ("en", "ru") * 4:
        model_id = f"align-{language}"
        p.expect(["rec-a", model_id])
        p.load("recognizer", "rec-a")
        aligner = p.aligner({language: model_id})
        aligner.preload()
        aligner.align(audio, [RecSegment(0, 0, 500, "Good morning.", language=language)], language, ctx=ctx)
        rig.tick()
    assert _loads(p) == {"rec-a": 1, "align-en": 1, "align-ru": 1}


class _Context:
    def check(self) -> None:
        pass


def _Ctx() -> Any:  # noqa: N802 (reads as the context it makes)
    return _Context()


def test_the_job_aligner_preloads_one_language_and_loads_detected_ones_on_demand(rig: Rig) -> None:
    p = rig.pool(host_mb=10_000)
    single = p.aligner({"en": "align-en"})
    single.preload()
    assert p.loaded_ids() == ["align-en"], "a known language loads before the stage is timed"
    several = p.aligner({"en": "align-en", "ru": "align-ru"})
    several.preload()
    assert p.loaded_ids() == ["align-en"], "a detected language waits for its segments"
    audio = AudioRef(path=Path("x.flac"), duration_ms=1000)
    segment = RecSegment(0, 0, 500, "Good morning.", language="ru")
    assert several.align(audio, [segment], "ru-RU", ctx=_Ctx()) == [segment]
    assert p.loaded_ids() == ["align-en", "align-ru"]
    assert several.align(audio, [], "th", ctx=_Ctx()) == []
    with pytest.raises(PermanentStageError) as refused:
        several.align(audio, [segment], "th", ctx=_Ctx())
    assert refused.value.code == "alignment_unavailable"
    assert isinstance(several, PooledAligner) and several.info() == "fake"
    with pytest.raises(UnknownModel):
        p.aligner({"en": "rec-a"})


def test_a_failed_preload_fails_inside_the_alignment_stage(rig: Rig) -> None:
    """Preloading is outside the stage; its failure is retried inside ``align``, where a
    preferred alignment can be skipped, as for a detected language."""
    p = rig.pool(host_mb=10_000)
    adapter = p.adapter("aligner", "align-en")

    def broken(entry: Any, device: str, compute_type: str) -> None:
        raise PermanentStageError("alignment_unavailable", "no model files")

    adapter.load = broken
    aligner = p.aligner({"en": "align-en"})
    aligner.preload()  # logged, not raised
    audio = AudioRef(path=Path("x.flac"), duration_ms=1000)
    with pytest.raises(PermanentStageError):
        aligner.align(audio, [RecSegment(0, 0, 500, "Good morning.", language="en")], "en", ctx=_Ctx())
    assert p.loaded_ids() == []


# -- idle unload, domains ----------------------------------------------------------


def test_idle_unload_takes_only_models_unused_that_long(rig: Rig) -> None:
    p = rig.pool(host_mb=None)
    p.load("recognizer", "rec-a")
    rig.tick(50)
    p.load("recognizer", "rec-b")
    rig.tick(20)
    assert p.unload_idle(0) == []
    assert p.unload_idle(60) == ["rec-a"] and rig.trims == [1]
    assert dict(p.stats.idle_unloads) == {"rec-a": 1}
    rig.tick(100)
    assert p.unload_idle(60) == ["rec-b"] and p.loaded_ids() == []
    p.load("recognizer", "rec-a")
    assert _loads(p)["rec-a"] == 2, "the same adapter loads again"


def test_a_quick_reload_keeps_the_cost_of_the_slowest_load(rig: Rig) -> None:
    """A reload served from the page cache is quick; eviction still weighs the cold load."""
    rig.slow["faster-whisper"] = 5.0
    p = rig.pool(host_mb=1500)
    p.load("recognizer", "rec-a")
    p.load("recognizer", "rec-b")  # evicts rec-a
    p.adapter("recognizer", "rec-a").load_secs = 0.1
    p.load("recognizer", "rec-a")
    assert p._slots["rec-a"].cost() == 5.0


def test_a_failed_load_leaves_nothing_behind(rig: Rig) -> None:
    p = rig.pool(host_mb=4000)
    p.load("recognizer", "rec-a")
    adapter = p.adapter("recognizer", "rec-b")

    def broken(entry: Any, device: str, compute_type: str) -> None:
        raise RuntimeError("out of memory half way")

    adapter.load = broken
    with pytest.raises(RuntimeError):
        p.load("recognizer", "rec-b")
    assert p.loaded_ids() == ["rec-a"] and p.used_mb() == 1000
    assert adapter.unloads == 1 and rig.trims == [1], "the partial load is dropped and memory given back"
    del adapter.load
    p.load("recognizer", "rec-b")
    assert p.loaded_ids() == ["rec-a", "rec-b"], "the next load tries again"


def test_a_models_use_counts_until_its_job_ends(rig: Rig) -> None:
    p = rig.pool(host_mb=None)
    p.expect(["vad", "rec-a"])
    p.load("vad", "vad")
    rig.tick(100)
    p.load("recognizer", "rec-a")
    rig.tick(100)  # a long recognition
    p.job_done()
    assert rig.trims == [1], "the decode's freed memory goes back after each job"
    assert p.unload_idle(60) == [], "the job's models were in use until it ended"
    rig.tick(61)
    assert sorted(p.unload_idle(60)) == ["rec-a", "vad"]


def test_models_on_a_cuda_card_count_against_the_gpu_budget(rig: Rig) -> None:
    probed: list[str] = []

    def card(device: str) -> int:
        probed.append(device)
        return 2000

    p = rig.pool(host_mb=1000, device="cpu", diarize_device="cuda", gpu_probe=card)
    p.load("recognizer", "rec-a")  # host: 1000/1000
    p.load("diarizer", "diar")  # gpu: 800/1800
    assert probed == ["cuda"] and p.used_mb(pool.GPU) == 800 and p.used_mb(pool.HOST) == 1000
    assert not p.stats.evictions
    assert "gpu 800/1800 MB (1 model)" in str(p)


def _never_probed(device: str) -> int:
    raise AssertionError("a configured GPU budget is not probed")


def test_a_configured_gpu_budget_is_used_as_given(rig: Rig) -> None:
    p = rig.pool(device="cuda", budget=Budget(1000, 900), gpu_probe=_never_probed)
    with pytest.raises(ModelDoesNotFit, match="gpu budget is 900 MB"):
        p.load("recognizer", "rec-a")
    p.load("vad", "vad")
    assert p.used_mb(pool.GPU) == 50 and p.used_mb(pool.HOST) == 0


def test_unknown_models_and_wrong_kinds_are_refused(rig: Rig) -> None:
    p = rig.pool()
    with pytest.raises(UnknownModel):
        p.adapter("recognizer", "no-such-model")
    with pytest.raises(UnknownModel, match="is a vad"):
        p.adapter("recognizer", "vad")


def test_loadable_leaves_out_what_never_fits(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    by_device = {"cpu": ["rec-a", "rec-c", "diar"], "mps": ["diar", "rec-b"]}
    seen: list[Any] = []

    def loadable_ids(cat: Any, models_dir: Path, devices: Any) -> list[str]:
        seen.append(list(devices))
        return by_device[next(iter(devices))]

    monkeypatch.setattr("specivo_speech.registry.installed.loadable_ids", loadable_ids)
    p = rig.pool(host_mb=3500, warm=("rec-a",), diarize_device="mps")
    p.load_warm()
    seen.clear()  # load_warm asked too
    # rec-c (3000) does not fit beside the warm rec-a (1000); rec-b is on mps only; diar on mps
    assert sorted(p.loadable()) == ["diar", "rec-a"]
    assert seen == [["cpu"], ["mps"]]


# -- installed models left out for their size ---------------------------------------


def _whisper_in(tmp: Path, budget_mb: int, **kw: Any) -> ModelPool:
    """``whisper-base`` of the real catalogue, on the CPU."""
    return ModelPool(device="cpu", compute_type="int8", catalogue=BASE, models_dir=tmp, budget=Budget(budget_mb), **kw)


@pytest.fixture
def only_whisper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "specivo_speech.registry.installed.loadable_ids", lambda cat, models_dir, devices: ["whisper-base"]
    )


def test_a_model_too_large_for_the_budget_is_named_with_the_settings(only_whisper: None, tmp_path: Path) -> None:
    p = _whisper_in(tmp_path, 2937)
    (found,) = p.left_out()
    assert p.loadable() == []
    assert (found.model_id, found.device, found.room_mb, found.budget_mb) == ("whisper-base", "cpu", 2937, 2937)
    assert found.need_mb + found.decode_mb > 2937
    text = str(found)
    assert f"it needs {found.need_mb + found.decode_mb} MB on cpu" in text and "the budget is 2937 MB." in text
    assert "WORKER_MEMORY_BUDGET_MB, WHISPER_BATCH_SIZE (now 16)" in text

    smaller = _whisper_in(tmp_path, 2937, whisper_batch_size=4)
    assert smaller.left_out() == [] and smaller.loadable() == ["whisper-base"]


def test_a_model_that_does_not_fit_beside_the_warm_ones_says_so(rig: Rig) -> None:
    p = rig.pool(host_mb=3500, warm=("rec-a",))
    p.load_warm()
    assert [m.model_id for m in p.left_out()] == ["rec-c"]
    assert "the budget is 3500 MB, of which warm models hold 1000 MB" in str(p.left_out()[0])
    assert "WHISPER" not in str(p.left_out()[0]) and "GIGAAM" not in str(p.left_out()[0])  # its batch is the default

    assumed = rig.pool(host_mb=3500, warm=("rec-a",))
    assumed.assume_warm()
    assert assumed.left_out() == p.left_out() and assumed.loaded_ids() == []


def test_the_decode_memory_of_a_warm_model_is_named_as_its_own(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    turbo = "whisper-large-v3-turbo"
    monkeypatch.setattr(
        "specivo_speech.registry.installed.loadable_ids", lambda cat, models_dir, devices: ["silero-vad-v6", turbo]
    )
    p = _whisper_in(tmp_path, 10760, warm=(turbo,))
    p.assume_warm()
    (found,) = p.left_out()
    assert (found.model_id, found.decodes_for) == ("silero-vad-v6", turbo)
    assert f"{found.decode_mb} MB to keep free for the warm model {turbo} to decode" in str(found)
    assert found.settings == ("WORKER_MEMORY_BUDGET_MB", "WHISPER_BATCH_SIZE (now 16)", "WARM_MODELS")


def test_the_gpu_and_a_large_gigaam_batch_name_their_own_settings(rig: Rig) -> None:
    p = rig.pool(device="cuda", budget=Budget(None, 2000), gigaam_batch_size=8)
    (found,) = [m for m in p.left_out() if m.model_id == "rec-c"]
    assert found.settings == ("WORKER_GPU_MEMORY_BUDGET_MB", "GIGAAM_BATCH_SIZE (now 8)")


def test_a_left_out_model_is_logged_once(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    p = rig.pool(host_mb=2400)
    p.warn_left_out()
    p.warn_left_out()  # the next heartbeat
    warnings = [r.getMessage().split(" ")[0] for r in caplog.records if r.levelname == "WARNING"]
    assert sorted(warnings) == ["dec-a", "rec-c"]


def test_a_starting_worker_warns_of_what_it_leaves_out(
    only_whisper: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from contextlib import nullcontext

    from specivo_speech.core.settings import DaemonSettings
    from specivo_speech.queue.config import QueueConfig
    from specivo_speech.store.repos import workers
    from specivo_speech.workers import daemon_main

    rows: list[Any] = []
    monkeypatch.setattr("specivo_speech.store.engine.begin", lambda: nullcontext())
    monkeypatch.setattr(workers, "register", lambda conn, worker: rows.append(worker))
    settings = DaemonSettings(DEVICE="cpu", WORKER_MEMORY_BUDGET_MB="2937")
    daemon_main.register(QueueConfig(pools=("inference",)), settings, daemon_main._model_pool(settings))
    assert rows[0].installed == []
    assert [r.getMessage().split(" ")[0] for r in caplog.records if r.levelname == "WARNING"] == ["whisper-base"]


# -- the budget's default ----------------------------------------------------------


def test_budget_from_settings() -> None:
    assert Budget.from_settings(6000, 0) == Budget(6000, None, "WORKER_MEMORY_BUDGET_MB")
    container = Budget.from_settings(0, 7000, limit=lambda: memory.MemoryLimit(4096, "cgroup"))
    assert (container.host_mb, container.gpu_mb) == (3072, 7000)
    assert "container's limit (4096 MB)" in container.source
    machine = Budget.from_settings(0, 0, limit=lambda: memory.MemoryLimit(16384, "host"))
    assert machine.host_mb == 12288 and "machine's memory" in machine.source
    assert Budget.from_settings(0, 0, limit=lambda: None).host_mb is None


def test_budget_of_the_realtime_worker() -> None:
    """``REALTIME_MEMORY_BUDGET_MB`` 0 is no check on the host, never a derived share."""
    named = Budget.from_settings(2300, 0, limit=None, setting="REALTIME_MEMORY_BUDGET_MB")
    assert named == Budget(2300, None, "REALTIME_MEMORY_BUDGET_MB")
    assert Budget.from_settings(0, 7000, limit=None, setting="REALTIME_MEMORY_BUDGET_MB") == Budget(None, 7000)


def test_memory_limit_reads_the_containers_limit(tmp_path: Path) -> None:
    v2, v1 = tmp_path / "memory.max", tmp_path / "limit_in_bytes"
    assert memory.memory_limit((v2, v1), host_mb=16384) == memory.MemoryLimit(16384, "host"), "no files"
    v2.write_text("max\n")
    assert memory.memory_limit((v2, v1), host_mb=16384) == memory.MemoryLimit(16384, "host"), "no limit"
    v1.write_text(str(2**63 - 4096))
    v1_unlimited = memory.memory_limit((v2, v1), host_mb=16384)
    assert v1_unlimited is not None and v1_unlimited.source == "host", "v1's no-limit value"
    v2.write_text(str(4 * 1024**3))
    assert memory.memory_limit((v2, v1), host_mb=16384) == memory.MemoryLimit(4096, "cgroup")
    assert memory.memory_limit((v2,), host_mb=None) == memory.MemoryLimit(4096, "cgroup")
    assert memory.host_memory_mb() is None or memory.host_memory_mb() > 0  # ty: ignore[unsupported-operator]


def test_out_of_memory_is_recognised() -> None:
    assert memory.is_out_of_memory(RuntimeError("CUDA failed with error out of memory"))
    assert not memory.is_out_of_memory(RuntimeError("shape mismatch"))


def test_the_daemon_builds_the_pool_from_its_settings_and_stops_on_bad_warm_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from specivo_speech.core.settings import DaemonSettings
    from specivo_speech.workers import daemon_main

    monkeypatch.setenv("WORKER_MEMORY_BUDGET_MB", "5000")
    monkeypatch.setenv("WARM_MODELS", "whisper-base, silero-vad-v6,whisper-base")
    monkeypatch.setenv("ALIGNERS_KEPT", "1")
    monkeypatch.setenv("DEVICE", "cpu")
    built = daemon_main._model_pool(DaemonSettings())
    assert (built.budget.host_mb, tuple(built.warm), built.aligners_kept) == (
        5000,
        ("whisper-base", "silero-vad-v6"),
        1,
    )
    assert built.gigaam_batch_size == 4, "unset: the engine's default"
    monkeypatch.setenv("GIGAAM_BATCH_SIZE", "8")
    assert daemon_main._model_pool(DaemonSettings()).gigaam_batch_size == 8
    daemon_main._load_warm(None, ("whisper-base",))  # a media-only daemon has no pool

    class Broken:
        def load_warm(self) -> None:
            raise ModelDoesNotFit("too large")

    with pytest.raises(SystemExit) as stopped:
        daemon_main._load_warm(Broken(), ("whisper-base",))
    assert stopped.value.code == 2


def test_a_failed_warm_load_is_logged_with_its_stack(caplog: pytest.LogCaptureFixture) -> None:
    from specivo_speech.workers import daemon_main

    class Broken:
        def load_warm(self) -> None:
            raise RuntimeError("a library's words")

    with pytest.raises(SystemExit):
        daemon_main._load_warm(Broken(), ("whisper-base",))
    (record,) = [r for r in caplog.records if "WARM_MODELS" in r.message]
    assert record.exc_info is not None and "library" not in record.message


def test_the_cpu_server_examples_realtime_budget_holds_its_pinned_model() -> None:
    """The shipped example's realtime worker pins GigaAM (the default model): its budget holds
    the model and its decode memory, or the worker would never be ready."""
    import yaml

    from specivo_speech.core.settings import RealtimeSettings

    compose = Path(__file__).parents[1] / "deploy" / "cpu-server" / "compose.yml"
    env = yaml.safe_load(compose.read_text())["services"]["speech-realtime"]["environment"]
    budget = int(env["REALTIME_MEMORY_BUDGET_MB"])
    pinned = [BASE.require(m) for m in RealtimeSettings.model_construct().pinned_model_ids()]
    assert [e.id for e in pinned] == ["gigaam-v4-ctc"]
    need = sum(pool.need_mb(e, "cpu") for e in pinned) + max(pool.decode_mb(e, "cpu", 1) for e in pinned)
    assert need <= budget
