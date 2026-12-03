"""Temporary WAV files of the WhisperX pipeline: made safely and always removed."""

from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path

import pytest

from specivo_speech.engines import whisperx_script as script


@pytest.fixture
def temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``tempfile`` at a directory of this test only."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


@pytest.fixture
def fake_libs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand-ins for soundfile and whisperx: no audio is decoded, no model is run."""
    soundfile = types.ModuleType("soundfile")
    monkeypatch.setattr(soundfile, "write", lambda name, audio, rate: Path(name).write_bytes(b"RIFF"), raising=False)
    whisperx = types.ModuleType("whisperx")
    monkeypatch.setattr(whisperx, "load_audio", lambda name, sr: [0.0] * 16, raising=False)
    diarize = types.ModuleType("whisperx.diarize")
    monkeypatch.setattr(diarize, "assign_word_speakers", lambda segments, result: result, raising=False)
    monkeypatch.setitem(sys.modules, "soundfile", soundfile)
    monkeypatch.setitem(sys.modules, "whisperx", whisperx)
    monkeypatch.setitem(sys.modules, "whisperx.diarize", diarize)
    monkeypatch.setattr(script, "load_align_model", lambda language, device="cpu": None)
    monkeypatch.setattr(script, "get_duration_seconds", lambda filepath: 1.0)


class _Model:
    def transcribe(self, audio, batch_size: int) -> dict:
        return {"segments": [], "language": "en"}


def test_temp_wav_files_are_new_empty_and_distinct(temp_dir: Path) -> None:
    first, second = script._temp_wav("lecture"), script._temp_wav("lecture")
    assert first != second
    for made in (first, second):
        assert made.parent == temp_dir
        assert made.name.startswith("atx_lecture_") and made.suffix == ".wav"
        assert made.exists() and made.stat().st_size == 0


def test_extraction_file_is_removed_when_extraction_fails(
    temp_dir: Path, fake_libs: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets: list[Path] = []

    def failing_extract(video: Path, output: Path) -> bool:
        targets.append(output)
        return False

    monkeypatch.setattr(script, "extract_audio_from_video", failing_extract)
    with pytest.raises(RuntimeError, match="extraction"):
        script.transcribe_file_raw(Path("talk.mp4"), _Model(), None, None, "en")
    assert len(targets) == 1 and targets[0].parent == temp_dir
    assert list(temp_dir.iterdir()) == []


def test_diarization_file_exists_during_diarization_and_is_removed_after(temp_dir: Path, fake_libs: None) -> None:
    seen: list[tuple[str, bool]] = []

    def pipeline(name: str) -> list:
        seen.append((name, Path(name).exists()))
        return []

    raw = script.transcribe_file_raw(Path("talk.wav"), _Model(), None, pipeline, "en")
    assert raw["detected_language"] == "en"
    assert len(seen) == 1 and seen[0][1], "the pipeline got an existing file"
    assert Path(seen[0][0]).parent == temp_dir
    assert list(temp_dir.iterdir()) == []
