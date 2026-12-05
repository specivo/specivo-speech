"""The inference worker's stages from a job's plan, run by the stage runner with fake
adapters: voice activity and chunks, recognition in the planned language, alignment with
the planned aligner, diarization, assemble, and the transcript built from it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile

from specivo_speech.engines import pool as pool_mod
from specivo_speech.pipeline import planner
from specivo_speech.pipeline.assemble import assemble
from specivo_speech.pipeline.runner import Runner
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.registry import catalogue
from specivo_speech.stages.errors import PermanentStageError, StageFailed
from specivo_speech.stages.types import AdapterInfo, AudioRef, StageName, Turn, VadOptions
from specivo_speech.transcript import build
from specivo_speech.workers import inference
from tests.fake_host import FakeHost
from tests.helpers import TEST_MODELS
from tests.test_stage_runner import Journal, Stop
from tests.transcript_checks import assert_valid


class Diarizer:
    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake-diarizer", library="fake")

    def diarize(self, audio, options, *, ctx) -> list[Turn]:
        return [Turn(0, 900, "S1"), Turn(1_000, 1_500, "S2")]


class Host(FakeHost):
    def __init__(self, **kw: Any) -> None:
        super().__init__(expect_bytes=None, native_words=False, **kw)
        self._adapters["diarizer"] = Diarizer()


@pytest.fixture
def audio(tmp_path: Path) -> AudioRef:
    path = tmp_path / "a.flac"
    soundfile.write(str(path), np.zeros(1600 * 15, dtype="float32"), 16000, format="FLAC", subtype="PCM_16")
    return AudioRef(path=path, duration_ms=1_500)


def _plan(
    model: str = "whisper-small",
    language: str = "th",
    installed: tuple[str, ...] = TEST_MODELS,
    diarization: str = "off",
    **kw: Any,
) -> planner.Plan:
    available = planner.Available.of(catalogue.cached().require(i) for i in installed)
    wanted = planner.Request(language=language, pins={"recognition": model}, diarization=diarization, **kw)
    return planner.plan(wanted, available)


def plan(job_plan: planner.Plan, host: Any, audio: AudioRef) -> list:
    return inference.stages(job_plan, host, audio, VadOptions())


def _run(stages, audio: AudioRef, tmp_path: Path):
    runner = Runner(job_id="j", journal=Journal(), stop=Stop(), scratch_dir=tmp_path)
    return runner.run(stages, PipelineState(audio=audio, chunks=()))


def _statuses(result) -> dict[str, tuple[str, str | None]]:
    return {r.stage: (r.status, r.reason) for r in result.records}


def test_the_requested_language_reaches_the_chunks_and_the_aligner_runs(audio: AudioRef, tmp_path: Path) -> None:
    host = Host()
    result = _run(plan(_plan(), host, audio), audio, tmp_path)
    assert [c.language for c in result.state.chunks] == ["th"]
    assert _statuses(result) == {
        "vad": ("ok", None),
        "language_id": ("skipped", "not_needed"),
        "recognition": ("ok", None),
        "alignment": ("ok", None),
        "diarization": ("skipped", "not_requested"),
        "punctuation": ("ok", "in_recognition"),
    }
    (segment,) = assemble(result.state, punctuated=True)
    assert [w.w for w in segment.words or ()] == ["Good", "morning."]


def test_auto_detects_in_a_stage_of_its_own(audio: AudioRef) -> None:
    stages = plan(_plan(language="auto"), Host(), audio)
    (language_id,) = [s for s in stages if s.stage == StageName.LANGUAGE_ID]
    assert language_id.not_run is None and language_id.routes[0].model_id == "whisper-small"
    assert language_id.then is not None, "the decision routes each chunk to its language"


def test_a_plan_made_before_the_detection_stage_leaves_the_language_to_the_recogniser(
    audio: AudioRef, tmp_path: Path
) -> None:
    stored = _plan(language="auto").to_json()
    del stored["stages"]["language_id"]
    old = planner.Plan.from_json(stored)
    stages = plan(old, Host(), audio)
    (language_id,) = [s for s in stages if s.stage == StageName.LANGUAGE_ID]
    assert language_id.not_run is not None and language_id.not_run.reason == "in_recognition"
    result = _run(stages, audio, tmp_path)
    assert [c.language for c in result.state.chunks] == [None]


def test_the_planned_aligner_is_the_one_of_the_language(audio: AudioRef) -> None:
    host = Host()
    (stage,) = [s for s in plan(_plan(), host, audio) if s.stage == StageName.ALIGNMENT]
    assert host.aligner_models == {"th": "wav2vec2-large-xlsr-53-th"}
    assert stage.routes[0].model_id == "wav2vec2-large-xlsr-53-th"


def test_native_word_times_skip_the_aligner_and_off_skips_it_too(audio: AudioRef) -> None:
    (native,) = [s for s in plan(_plan("gigaam-v4-ctc", "ru"), FakeHost(), audio) if s.stage == StageName.ALIGNMENT]
    assert native.not_run is not None and (native.not_run.status, native.not_run.reason) == ("ok", "in_recognition")
    (off,) = [s for s in plan(_plan(word_timings="off"), Host(), audio) if s.stage == StageName.ALIGNMENT]
    assert off.not_run is not None and off.not_run.reason == "not_requested"
    (required,) = [s for s in plan(_plan(word_timings="required"), Host(), audio) if s.stage == StageName.ALIGNMENT]
    assert required.requirement == "required"


def test_diarization_turns_become_speakers_in_the_transcript(audio: AudioRef, tmp_path: Path) -> None:
    choice = _plan(diarization="preferred")
    stages = plan(choice, Host(), audio)
    (diarization,) = [s for s in stages if s.stage == StageName.DIARIZATION]
    assert diarization.requirement == "preferred"
    result = _run(stages, audio, tmp_path)
    segments = assemble(result.state, punctuated=True)
    assert [(s.text, s.speaker) for s in segments] == [("Good", "S1"), ("morning.", "S2")]
    run = build.Run(
        transcript_id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
        request={},
        word_timings="preferred",
        duration_ms=1_500,
    )
    output = build.Output(segments, result.state.chunks, result.state.recognized or (), result.records, result.warnings)
    document = build.build(run, output)
    assert_valid(document)
    assert [s["speaker"] for s in document["segments"]] == ["S1", "S2"]
    assert [s["id"] for s in document["speakers"]] == ["S1", "S2"]


def test_without_a_diarizer_the_stage_is_unavailable(audio: AudioRef) -> None:
    without = tuple(m for m in TEST_MODELS if m != "pyannote-community-1")
    job_plan = _plan(diarization="preferred", installed=without)
    (stage,) = [s for s in plan(job_plan, Host(), audio) if s.stage == StageName.DIARIZATION]
    assert stage.not_run is not None and stage.not_run.reason == "unavailable"
    with pytest.raises(planner.PlanRefused) as raised:
        _plan(diarization="required", installed=without)
    assert raised.value.code == "diarization_unavailable"


def test_without_an_aligner_for_the_language_alignment_is_unavailable(audio: AudioRef) -> None:
    without = tuple(m for m in TEST_MODELS if m != "wav2vec2-large-xlsr-53-th")
    (stage,) = [s for s in plan(_plan(installed=without), Host(), audio) if s.stage == StageName.ALIGNMENT]
    assert stage.not_run is not None and stage.not_run.reason == "unavailable"


def test_a_preferred_alignment_without_a_model_warns_with_its_own_code(audio: AudioRef, tmp_path: Path) -> None:
    host = Host()

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise PermanentStageError("alignment_unavailable", "no aligner for th")

    host._adapters["aligner"].align = unavailable
    result = _run(plan(_plan(), host, audio), audio, tmp_path)
    assert [w["code"] for w in result.warnings] == ["alignment_unavailable"]


def test_a_required_alignment_that_fails_fails_the_job(audio: AudioRef, tmp_path: Path) -> None:
    host = Host()

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("aligner broke")

    host._adapters["aligner"].align = broken
    with pytest.raises(StageFailed) as failed:
        _run(plan(_plan(word_timings="required"), host, audio), audio, tmp_path)
    assert failed.value.stage == "alignment"
    result = _run(plan(_plan(), host, audio), audio, tmp_path)
    assert result.warnings[0]["code"] == "alignment_failed"


# -- the stages through the real model pool ------------------------------------------


class _Loaded:
    """A fake adapter with load and unload, timed on the runner's records."""

    def __init__(self, inner: Any, events: list[str], name: str) -> None:
        self._inner, self._events, self._name = inner, events, name

    def load(self, entry: Any, device: str, compute_type: str) -> None:
        self._events.append(f"load {entry.id}")

    def unload(self) -> None:
        self._events.append(f"unload {self._name}")

    def __getattr__(self, item: str) -> Any:
        return getattr(self._inner, item)


def _real_pool(events: list[str], budget_mb: int | None = None) -> Any:
    from specivo_speech.engines.pool import Budget, ModelPool

    fake = Host()
    inner = {
        "silero-vad": "vad",
        "faster-whisper": "recognizer",
        "gigaam": "recognizer",
        "wav2vec2-align": "aligner",
        "pyannote": "diarizer",
    }
    return ModelPool(
        device="cpu",
        compute_type="int8",
        catalogue=catalogue.cached(),
        models_dir=Path("/nonexistent"),
        budget=Budget(budget_mb),
        adapters={name: (lambda n=name, k=kind: _Loaded(fake._adapters[k], events, n)) for name, kind in inner.items()},
    )


def test_through_the_pool_models_stay_loaded_for_the_next_job(audio: AudioRef, tmp_path: Path) -> None:
    events: list[str] = []
    pool = _real_pool(events)
    for _ in range(2):
        result = _run(plan(_plan(language="en"), pool, audio), audio, tmp_path)
        assert _statuses(result)["alignment"] == ("ok", None)
    assert events == ["load silero-vad-v6", "load whisper-small", "load wav2vec2-base-960h-en"]
    assert dict(pool.stats.loads) == {"silero-vad-v6": 1, "whisper-small": 1, "wav2vec2-base-960h-en": 1}
    assert set(pool._job) == set(_plan(language="en").models()), "the pool knows the job's models"


def test_through_the_pool_the_aligner_loads_before_its_stage_is_timed(audio: AudioRef, tmp_path: Path) -> None:
    events: list[str] = []
    pool = _real_pool(events)
    stages = plan(_plan(language="en"), pool, audio)
    (alignment,) = [s for s in stages if s.stage == StageName.ALIGNMENT]
    assert alignment.routes[0].load is not None
    alignment.routes[0].load()
    assert events[-1] == "load wav2vec2-base-960h-en", "the route's untimed load loads the language's aligner"


def test_through_a_pool_that_fits_one_model_the_stages_take_turns(audio: AudioRef, tmp_path: Path) -> None:
    events: list[str] = []
    cat = catalogue.cached()
    # whisper-small and the vad loaded, with the room its decode needs, nothing more.
    budget = sum(pool_mod.need_mb(cat.require(m), "cpu") for m in ("whisper-small", "silero-vad-v6"))
    budget += pool_mod.decode_mb(cat.require("whisper-small"), "cpu")
    pool = _real_pool(events, budget_mb=budget)
    result = _run(plan(_plan(language="en"), pool, audio), audio, tmp_path)
    assert _statuses(result)["alignment"] == ("ok", None)
    assert events[:2] == ["load silero-vad-v6", "load whisper-small"]
    assert "unload faster-whisper" in events[2:-1] and events[-1] == "load wav2vec2-base-960h-en", (
        "the recogniser makes room for the aligner after recognition"
    )
    assert pool.used_mb() <= budget


WHISPER_WINDOW_MS = 30_000


def test_a_thai_large_plan_never_fills_a_whole_whisper_window(tmp_path: Path) -> None:
    """The Thai large model drops the end of speech that fills a whole 30 s window, so its
    catalogue entry asks for shorter chunks; the real pool and Whisper adapter (made, not
    loaded) apply it. Pauses that would join into full windows and one long stretch
    without a pause both give chunks shorter than the window."""
    from specivo_speech.engines.pool import ModelPool
    from specivo_speech.stages.types import Region

    pool = ModelPool(device="cpu", compute_type="int8", catalogue=catalogue.cached(), models_dir=tmp_path)
    window = pool.recognizer_capabilities("whisper-th-large-v3-combined").max_chunk_ms
    assert window is not None and window < WHISPER_WINDOW_MS
    assert pool.recognizer_capabilities("whisper-small").max_chunk_ms == WHISPER_WINDOW_MS, "others keep 30 s"

    duration_ms = 150_000
    path = tmp_path / "speech.flac"
    noise = np.random.default_rng(7).uniform(-0.3, 0.3, 16 * duration_ms).astype("float32")
    soundfile.write(str(path), noise, 16000, format="FLAC", subtype="PCM_16")
    audio = AudioRef(path=path, duration_ms=duration_ms)
    installed = ("whisper-th-large-v3-combined", "silero-vad-v6")
    (vad, *_) = plan(_plan("whisper-th-large-v3-combined", "th", installed=installed), pool, audio)
    assert vad.then is not None and vad.then.policy.max_chunk_ms == window

    # 9.6 s of speech and 0.4 s of pause, eight times (would join into 30 s windows),
    # then 65 s without a pause (forced cuts).
    regions = (*(Region(i * 10_000, i * 10_000 + 9_600) for i in range(8)), Region(82_000, 147_000))
    chunks = vad.then(PipelineState(audio=audio, chunks=(), regions=regions)).chunks
    assert chunks and max(c.end_ms - c.start_ms for c in chunks) <= window
    assert (chunks[0].start_ms, chunks[-1].end_ms) == (0, 147_000)


def test_a_catalogue_window_only_shortens_the_engines_window(tmp_path: Path) -> None:
    """An overlay ``max_chunk_ms`` longer than Whisper's window is ignored, and so is one on
    a recogniser that takes the whole file (no window)."""
    from importlib import resources

    from specivo_speech.engines.pool import ModelPool
    from specivo_speech.stages.types import RecognizerCapabilities

    shipped = resources.files("specivo_speech.registry") / "models"
    builtin = [(f.name, f.read_text()) for f in shipped.iterdir() if f.name.endswith(".yaml")]
    overlay = "models:\n  - id: whisper-small\n    capabilities: {max_chunk_ms: 40000}\n"
    cat = catalogue.build(builtin, [("overlay.yaml", overlay)])

    class WholeFile:
        def capabilities(self) -> RecognizerCapabilities:
            return RecognizerCapabilities(whole_file_only=True, max_chunk_ms=None)

    pool = ModelPool(device="cpu", compute_type="int8", catalogue=cat, models_dir=tmp_path)
    assert pool.recognizer_capabilities("whisper-small").max_chunk_ms == WHISPER_WINDOW_MS
    whole = ModelPool(
        device="cpu", compute_type="int8", catalogue=cat, models_dir=tmp_path, adapters={"faster-whisper": WholeFile}
    )
    assert whole.recognizer_capabilities("whisper-th-large-v3-combined").max_chunk_ms is None
