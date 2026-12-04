"""Today's engines behind the Recognizer protocol give today's transcript, byte for byte."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.core.ids import id_time
from specivo_speech.engines.whole import WholeEngineRecognizer, recognized
from specivo_speech.pipeline.legacy import engine_raw
from specivo_speech.pipeline.records import IN_RECOGNITION, NOT_NEEDED, NOT_REQUESTED, UNAVAILABLE
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.registry import model_registry as reg
from specivo_speech.stages import codec
from specivo_speech.stages.types import AudioRef, Chunk, DiarizeOptions, RecognizeOptions, StageName
from specivo_speech.transcript.assemble import Run, assemble
from specivo_speech.workers.inference import Choice, whole_engine_plan

WHISPERX_RAW: dict[str, Any] = {
    "result": {
        "segments": [
            {
                "start": 2.513,
                "end": 4.2,
                "text": "  Second   line ",
                "speaker": "SPEAKER_01",
                "words": [
                    {"word": "Second", "start": 2.513, "end": 2.9, "score": 0.83456, "speaker": "SPEAKER_01"},
                    {"word": "line", "start": 3.0, "end": 4.2, "score": 1.7},
                    {"word": "42"},  # whisperx leaves numbers unaligned
                ],
            },
            {
                "start": 0.0,
                "end": 2.4995,
                "text": " Good morning.",
                "speaker": "SPEAKER_00",
                "words": [
                    {"word": "Good", "start": 0.0, "end": 0.31, "score": 0.5},
                    {"word": "morning.", "start": 0.4, "end": 2.4995, "score": -0.1},
                ],
            },
            {"start": 4.5, "end": 4.4, "text": "Unaligned.", "words": []},
            {"start": 5.0, "end": 6.0, "text": "", "speaker": ""},
            "not a segment",
        ]
    },
    "detected_language": "en",
    "model_name": "large-v3",
    "duration_secs": 6.0,
}

GIGAAM_RAW: dict[str, Any] = {
    "result": {
        "segments": [
            {
                "start": 0.12,
                "end": 1.876,
                "text": "Hello there.",
                "text_raw": "hello there",
                "words": [{"w": "Hello", "start": 0.12, "end": 0.6}, {"w": "there.", "start": 0.7, "end": 1.876}],
            }
        ]
    },
    "detected_language": "ru",
    "model_name": "gigaam-v4_ctc",
    "duration_secs": 1.9,
}


# Segments that start together: the same second, and the same millisecond after rounding.
SAME_START_RAW: dict[str, Any] = {
    "result": {
        "segments": [
            {"start": 1.0, "end": 2.0, "text": " First at one.", "speaker": "SPEAKER_01"},
            {"start": 1.0, "end": 1.5, "text": " Second at one.", "speaker": "SPEAKER_00"},
            {"start": 3.0004, "end": 4.0, "text": " Later by a fraction."},
            {"start": 3.0001, "end": 3.5, "text": " Earlier by a fraction."},
        ]
    },
    "detected_language": "en",
    "model_name": "large-v3",
    "duration_secs": 6.0,
}


def _run(engine: str, diarize_method: str = "pyannote", **given: Any) -> Run:
    transcript_id = uuid.UUID("01900000-0000-7000-8000-000000000001")
    values: dict[str, Any] = {
        "transcript_id": transcript_id,
        "job_id": uuid.UUID("01900000-0000-7000-8000-000000000002"),
        "file_id": uuid.UUID("01900000-0000-7000-8000-000000000003"),
        "created_at": id_time(transcript_id),
        "request": {"language": "auto"},
        "model_id": "whisper-large-v3" if engine == "whisperx" else "gigaam-v4-ctc",
        "engine": engine,
        "device": "cpu",
        "duration_ms": 6000,
        "transcribe_ms": 1250,
        "word_timings": "preferred",
        "word_timings_supported": True,
        "diarization": "preferred",
        "diarize_method": diarize_method,
        **given,
    }
    return Run(**values)


def _through_the_stages(raw: dict[str, Any]) -> dict[str, Any]:
    """The raw result as the recogniser yields it, through its checkpoint, back to the
    shape assemble reads."""
    chunk = recognized(raw, 0)
    restored = codec.load(StageName.RECOGNITION, codec.dump(StageName.RECOGNITION, (chunk,)))
    state = PipelineState(audio=AudioRef(Path("a.flac"), 6000), chunks=(Chunk(0, 0, 6000),))
    return engine_raw(state.with_output(StageName.RECOGNITION, restored))


def _bytes(document: dict[str, Any]) -> bytes:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize(
    ("raw", "run"),
    [
        (WHISPERX_RAW, _run("whisperx")),
        (WHISPERX_RAW, _run("whisperx", diarize_method="none")),
        (WHISPERX_RAW, _run("whisperx", word_timings="off")),
        (GIGAAM_RAW, _run("gigaam", diarize_method="none")),
        (SAME_START_RAW, _run("whisperx")),
        (SAME_START_RAW, _run("whisperx", diarize_method="none")),
        ({"result": {"segments": []}, "detected_language": "th"}, _run("whisperx")),
        ({"result": {"segments": []}, "detected_language": "auto"}, _run("whisperx")),
        ({"detected_language": None}, _run("whisperx")),
    ],
)
def test_the_transcript_is_byte_for_byte_todays(raw: dict[str, Any], run: Run) -> None:
    assert _bytes(assemble(_through_the_stages(raw), run)) == _bytes(assemble(raw, run))


def test_milliseconds_survive_the_trip_through_seconds() -> None:
    for value in (0, 1, 999, 1001, 12_345, 3_599_999, 86_399_999):
        assert round(value / 1000 * 1000) == value


class Host:
    def __init__(self, raw: dict[str, Any]) -> None:
        self.raw = raw
        self.ensured: list[str] = []
        self.calls: list[tuple[str, Path, str, str]] = []

    def ensure(self, model_id: str) -> reg.ModelSpec:
        self.ensured.append(model_id)
        spec = reg.get(model_id)
        assert spec is not None
        return spec

    def transcribe(self, model_id: str, filepath: Any, language: str, diarize_method: str) -> dict:
        self.calls.append((model_id, filepath, language, diarize_method))
        return self.raw


class Ctx:
    job_id, deadline, scratch_dir = "job-1", None, Path(".")

    def __init__(self) -> None:
        self.reported: list[float] = []

    def report(self, progress: float) -> None:
        self.reported.append(progress)

    def cancelled(self) -> bool:
        return False

    def check(self) -> None:
        return None


def _spec(model_id: str) -> reg.ModelSpec:
    spec = reg.get(model_id)
    assert spec is not None
    return spec


def test_the_whole_engine_gets_the_file_the_language_and_the_diarization() -> None:
    host = Host(WHISPERX_RAW)
    recognizer = WholeEngineRecognizer(host, _spec("whisper-large-v3"))
    audio = AudioRef(Path("a.flac"), 6000)
    ctx = Ctx()
    out = list(recognizer.recognize(audio, [Chunk(0, 0, 6000, "th")], RecognizeOptions(speakers=None), ctx=ctx))
    assert host.calls == [("whisper-large-v3", Path("a.flac"), "th", "none")] and host.ensured == []
    assert ctx.reported == [1.0] and out[0].language == "en" and out[0].chunk_index == 0
    list(recognizer.recognize(audio, [Chunk(0, 0, 6000)], RecognizeOptions(speakers=DiarizeOptions()), ctx=ctx))
    assert host.calls[-1][2:] == ("auto", "pyannote")
    recognizer.load()
    assert host.ensured == ["whisper-large-v3"]
    with pytest.raises(ValueError):
        list(recognizer.recognize(audio, [Chunk(0, 0, 10), Chunk(1, 10, 20)], RecognizeOptions(), ctx=ctx))


def test_the_engines_say_what_they_do_inside_recognition() -> None:
    host = Host(GIGAAM_RAW)
    gigaam = WholeEngineRecognizer(host, _spec("gigaam-v4-ctc")).capabilities()
    whisper = WholeEngineRecognizer(host, _spec("whisper-large-v3")).capabilities()
    assert (gigaam.separates_speakers, gigaam.detects_language, gigaam.languages) == (False, False, ("ru",))
    assert (whisper.separates_speakers, whisper.detects_language, whisper.whole_file_only) == (True, True, True)
    chunk = next(
        WholeEngineRecognizer(host, _spec("gigaam-v4-ctc")).recognize(
            AudioRef(Path("a.flac"), 1900), [Chunk(0, 0, 1900, "ru")], RecognizeOptions(), ctx=Ctx()
        )
    )
    assert chunk.segments[0].word_source == "native" and chunk.segments[0].text_raw == "hello there"


def _choice(model_id: str, **given: Any) -> Choice:
    values: dict[str, Any] = {
        "spec": _spec(model_id),
        "language": "auto",
        "word_timings": "preferred",
        "word_timings_supported": True,
        "diarization": "preferred",
        "diarize": True,
        **given,
    }
    return Choice(**values)


def _plan(choice: Choice) -> dict[str, tuple[str | None, str | None]]:
    recognizer = WholeEngineRecognizer(Host({}), choice.spec)
    return {
        str(p.stage): (p.not_run.status, p.not_run.reason) if p.not_run else ("run", None)
        for p in whole_engine_plan(choice, recognizer)
    }


def test_the_plan_for_a_whole_engine() -> None:
    assert _plan(_choice("whisper-large-v3")) == {
        "vad": ("ok", IN_RECOGNITION),
        "language_id": ("ok", IN_RECOGNITION),
        "recognition": ("run", None),
        "alignment": ("ok", IN_RECOGNITION),
        "diarization": ("ok", IN_RECOGNITION),
        "punctuation": ("ok", IN_RECOGNITION),
    }
    plan = _plan(_choice("whisper-small", language="th", word_timings="off", diarization="off", diarize=False))
    assert plan["language_id"] == ("skipped", NOT_NEEDED)
    assert plan["alignment"] == plan["diarization"] == ("skipped", NOT_REQUESTED)
    plan = _plan(_choice("gigaam-v4-ctc", language="ru", diarize=False))
    assert plan["diarization"] == ("skipped", UNAVAILABLE)


def test_the_recognition_stage_of_the_plan_carries_language_and_speakers() -> None:
    choice = _choice("whisper-large-v3", language="th")
    recognizer = WholeEngineRecognizer(Host({}), choice.spec)
    (stage,) = [p for p in whole_engine_plan(choice, recognizer) if p.stage == StageName.RECOGNITION]
    (route,) = stage.routes
    assert (route.model_id, route.language, route.load is not None) == ("whisper-large-v3", "th", True)
    assert stage.options.speakers is not None and stage.requirement == "required"
    assert stage.key() == whole_engine_plan(choice, recognizer)[2].key()  # stable between attempts
