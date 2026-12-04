"""Inference reads only the recognition audio the media worker wrote: FLAC, 16-bit PCM,
16 kHz, mono, checked from the header before any sample is decoded."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import soundfile

from specivo_speech.core.errors import UnsupportedInput
from specivo_speech.engines import gigaam_engine, recognition_audio
from specivo_speech.engines.whisperx_script import load_audio_16k


def _write(path: Path, rate: int = 16000, channels: int = 1, fmt: str = "FLAC", subtype: str = "PCM_16") -> Path:
    shape = (rate // 10, channels) if channels > 1 else (rate // 10,)
    soundfile.write(str(path), np.zeros(shape, dtype="float32"), rate, format=fmt, subtype=subtype)
    return path


def test_recognition_audio_passes(tmp_path: Path) -> None:
    good = _write(tmp_path / "good.flac")
    recognition_audio.require(good)
    assert len(load_audio_16k(good, recognition_only=True)) == 1600  # ty: ignore[invalid-argument-type]
    gigaam_engine._to_wav(good, tmp_path / "out.wav")


@pytest.mark.parametrize(
    ("name", "kwargs"),
    [
        ("pcm.wav", {"fmt": "WAV"}),  # 16 kHz mono, but not FLAC
        ("float.wav", {"fmt": "WAV", "subtype": "FLOAT"}),
        ("deep.flac", {"subtype": "PCM_24"}),
        ("narrow.flac", {"rate": 8000}),
        ("stereo.flac", {"channels": 2}),
        ("speech.ogg", {"fmt": "OGG", "subtype": "VORBIS"}),
    ],
)
def test_anything_else_is_refused_before_it_is_decoded(tmp_path: Path, name: str, kwargs: dict) -> None:
    other = _write(tmp_path / name, **kwargs)
    with pytest.raises(UnsupportedInput):
        recognition_audio.require(other)
    with pytest.raises(UnsupportedInput):
        load_audio_16k(other, recognition_only=True)
    with pytest.raises(UnsupportedInput):
        gigaam_engine._to_wav(other, tmp_path / "out.wav")
    assert not (tmp_path / "out.wav").exists()


def test_a_file_that_is_no_audio_is_refused(tmp_path: Path) -> None:
    junk = tmp_path / "junk.flac"
    junk.write_bytes(b"fLaC" + b"\0" * 100)
    with pytest.raises(UnsupportedInput, match="could not be read"):
        recognition_audio.require(junk)


def test_a_file_without_the_flac_magic_never_reaches_libsndfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wav = _write(tmp_path / "pcm.flac", fmt="WAV")  # 16 kHz mono PCM, named .flac

    def no_parser(*args, **kwargs):
        raise AssertionError("libsndfile must not parse it")

    monkeypatch.setattr(soundfile, "info", no_parser)
    with pytest.raises(UnsupportedInput):
        recognition_audio.require(wav)
