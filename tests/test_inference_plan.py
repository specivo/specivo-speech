"""The inference worker's plan on stage adapters, run by the stage runner with fake
adapters: voice activity and chunks, recognition in the requested language, alignment,
diarization, assemble, and the transcript built from it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile

from specivo_speech.pipeline.assemble import assemble
from specivo_speech.pipeline.legacy import engine_raw
from specivo_speech.pipeline.runner import Runner
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.registry import model_registry as reg
from specivo_speech.stages.errors import PermanentStageError, StageFailed
from specivo_speech.stages.types import AdapterInfo, AudioRef, StageName, Turn
from specivo_speech.transcript.assemble import Run
from specivo_speech.transcript.assemble import assemble as transcript
from specivo_speech.workers.inference import Choice, plan
from tests.fake_host import FakeHost
from tests.test_stage_runner import Journal, Stop


class Diarizer:
    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake-diarizer", library="fake")

    def diarize(self, audio, options, *, ctx) -> list[Turn]:
        return [Turn(0, 900, "S1"), Turn(1_000, 1_500, "S2")]


class Host(FakeHost):
    def __init__(self, **kw: Any) -> None:
        super().__init__(expect_bytes=None, native_words=False, **kw)
        self._adapters["diarizer"] = Diarizer()

    def can_diarize(self) -> bool:
        return True


@pytest.fixture
def audio(tmp_path: Path) -> AudioRef:
    path = tmp_path / "a.flac"
    soundfile.write(str(path), np.zeros(1600 * 15, dtype="float32"), 16000, format="FLAC", subtype="PCM_16")
    return AudioRef(path=path, duration_ms=1_500)


def _choice(model: str = "whisper-small", language: str = "th", **kw: Any) -> Choice:
    defaults: dict[str, Any] = {
        "word_timings": "preferred",
        "word_timings_supported": True,
        "diarization": "off",
        "diarize": False,
    }
    return Choice(spec=reg.get(model), language=language, **{**defaults, **kw})  # ty: ignore[invalid-argument-type]


def _run(stages, audio: AudioRef, tmp_path: Path):
    runner = Runner(job_id="j", journal=Journal(), stop=Stop(), scratch_dir=tmp_path)
    return runner.run(stages, PipelineState(audio=audio, chunks=()))


def _statuses(result) -> dict[str, tuple[str, str | None]]:
    return {r.stage: (r.status, r.reason) for r in result.records}


def test_the_requested_language_reaches_the_chunks_and_the_aligner_runs(audio: AudioRef, tmp_path: Path) -> None:
    host = Host()
    result = _run(plan(_choice(), host, audio), audio, tmp_path)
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


def test_auto_leaves_the_language_to_the_recogniser(audio: AudioRef, tmp_path: Path) -> None:
    stages = plan(_choice(language="auto"), Host(), audio)
    (language_id,) = [s for s in stages if s.stage == StageName.LANGUAGE_ID]
    assert language_id.not_run is not None and language_id.not_run.reason == "in_recognition"
    result = _run(stages, audio, tmp_path)
    assert [c.language for c in result.state.chunks] == [None]


def test_native_word_times_skip_the_aligner_and_off_skips_it_too(audio: AudioRef) -> None:
    (native,) = [s for s in plan(_choice(), FakeHost(), audio) if s.stage == StageName.ALIGNMENT]
    assert native.not_run is not None and (native.not_run.status, native.not_run.reason) == ("ok", "in_recognition")
    (off,) = [s for s in plan(_choice(word_timings="off"), Host(), audio) if s.stage == StageName.ALIGNMENT]
    assert off.not_run is not None and off.not_run.reason == "not_requested"
    (required,) = [s for s in plan(_choice(word_timings="required"), Host(), audio) if s.stage == StageName.ALIGNMENT]
    assert required.requirement == "required"


def test_diarization_turns_become_speakers_in_the_transcript(audio: AudioRef, tmp_path: Path) -> None:
    choice = _choice(diarization="preferred", diarize=True)
    stages = plan(choice, Host(), audio)
    (diarization,) = [s for s in stages if s.stage == StageName.DIARIZATION]
    assert diarization.requirement == "preferred"
    result = _run(stages, audio, tmp_path)
    segments = assemble(result.state, punctuated=True)
    assert [(s.text, s.speaker) for s in segments] == [("Good", "S1"), ("morning.", "S2")]
    run = Run(
        transcript_id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
        request={},
        model_id="whisper-small",
        engine="whisperx",
        device="cpu",
        duration_ms=1_500,
        transcribe_ms=10,
        word_timings="preferred",
        word_timings_supported=True,
        diarization="preferred",
        diarize_method="pyannote",
    )
    document = transcript(engine_raw(result.state, segments), run)
    assert [s["speaker"] for s in document["segments"]] == ["S1", "S2"]
    assert [s["id"] for s in document["speakers"]] == ["S1", "S2"]


def test_without_a_diarizer_the_stage_is_unavailable(audio: AudioRef) -> None:
    (stage,) = [s for s in plan(_choice(diarization="preferred"), Host(), audio) if s.stage == StageName.DIARIZATION]
    assert stage.not_run is not None and stage.not_run.reason == "unavailable"
    with pytest.raises(PermanentStageError) as raised:
        plan(_choice(diarization="required"), Host(), audio)
    assert raised.value.code == "diarization_unavailable"


def test_a_preferred_alignment_without_a_model_warns_with_its_own_code(audio: AudioRef, tmp_path: Path) -> None:
    host = Host()

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise PermanentStageError("alignment_unavailable", "no aligner for th")

    host._adapters["aligner"].align = unavailable
    result = _run(plan(_choice(), host, audio), audio, tmp_path)
    assert [w["code"] for w in result.warnings] == ["alignment_unavailable"]


def test_a_required_alignment_that_fails_fails_the_job(audio: AudioRef, tmp_path: Path) -> None:
    host = Host()

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("aligner broke")

    host._adapters["aligner"].align = broken
    with pytest.raises(StageFailed) as failed:
        _run(plan(_choice(word_timings="required"), host, audio), audio, tmp_path)
    assert failed.value.stage == "alignment"
    result = _run(plan(_choice(), host, audio), audio, tmp_path)
    assert result.warnings[0]["code"] == "alignment_failed"
