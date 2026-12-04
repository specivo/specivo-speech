"""GigaAM v4 engine adapter, with the gigaam package replaced by a fake."""

import sys
import types
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from specivo_speech.engines import gigaam_engine as ge
from specivo_speech.registry import model_registry as reg


@dataclass
class _Word:
    text: str
    start: float
    end: float


@dataclass
class _Result:
    text: str
    words: list = field(default_factory=list)


@dataclass
class _Segment:
    text: str
    start: float
    end: float
    words: list


@dataclass
class _Longform:
    segments: list


def _w(text, start, end):
    return _Word(text, start, end)


E2E = [
    _w("Good", 0.5, 0.9),
    _w("evening.", 1.0, 1.5),
    _w("Today", 2.0, 2.4),
    _w("the", 2.5, 2.55),
    _w("headlines!", 2.6, 3.2),
    _w("So", 4.0, 4.3),
]
RAW = [
    _w("good", 0.5, 0.9),
    _w("evening", 1.0, 1.4),
    _w("today", 2.0, 2.4),
    _w("the", 2.5, 2.55),
    _w("headlines", 2.6, 3.1),
    _w("so", 4.0, 4.3),
]


class _FakeModel:
    def __init__(self):
        self.calls = []

    def transcribe(self, path, word_timestamps=False):
        self.calls.append(("short", word_timestamps))
        return {"e2e": _Result("", E2E), "raw": _Result("", RAW)}

    def transcribe_longform(self, path, word_timestamps=False, fr_batch_size=16):
        self.calls.append(("long", word_timestamps, fr_batch_size))
        # words split across two VAD chunks; the first sentence spans the cut
        return {
            "e2e": _Longform([_Segment("", 0.0, 1.2, E2E[:1]), _Segment("", 1.2, 5.0, E2E[1:])]),
            "raw": _Longform([_Segment("", 0.0, 1.2, RAW[:1]), _Segment("", 1.2, 5.0, RAW[1:])]),
        }


@pytest.fixture
def engine(monkeypatch):
    pytest.importorskip("torch")
    fake = types.ModuleType("gigaam")
    loaded = {}

    def load_model(name, device="cpu"):
        loaded["name"], loaded["device"] = name, device
        loaded["model"] = _FakeModel()
        return loaded["model"]

    fake.load_model = load_model
    monkeypatch.setitem(sys.modules, "gigaam", fake)
    monkeypatch.setattr(ge, "_to_wav", lambda src, dst: Path(dst).write_bytes(b""))
    eng = ge.GigaAMEngine()
    eng.load(reg.get("gigaam-v4-ctc"), device="cpu", compute_type="int8", hf_token=None)
    return eng, loaded


def test_loads_v4_ctc_weights(engine):
    _, loaded = engine
    assert loaded["name"] == "v4_ctc"
    assert loaded["device"] == "cpu"


def test_short_audio_uses_transcribe(engine, monkeypatch):
    eng, loaded = engine
    monkeypatch.setattr(ge, "_wav_duration", lambda p: 5.0)
    raw = eng.transcribe(Path("/a.wav"), language="ru", diarize_method="none")

    assert loaded["model"].calls == [("short", True)]
    assert raw["detected_language"] == "ru"
    assert raw["model_name"] == "gigaam-v4_ctc"
    assert raw["duration_secs"] == 5.0
    segs = raw["result"]["segments"]
    assert [s["text"] for s in segs] == ["Good evening.", "Today the headlines!", "So"]
    assert [s["text_raw"] for s in segs] == ["good evening", "today the headlines", "so"]
    assert segs[0]["start"] == 0.5 and segs[0]["end"] == 1.5
    assert segs[1]["words"][0] == {"w": "Today", "start": 2.0, "end": 2.4, "conf": None}
    assert "speaker" not in segs[0]


def test_long_audio_uses_longform_and_joins_chunks(engine, monkeypatch):
    """Fallback: a package without the internals of the length-sorted path."""
    eng, loaded = engine
    monkeypatch.setitem(sys.modules, "gigaam.utils", None)  # import fails
    monkeypatch.setitem(sys.modules, "gigaam.vad_utils", None)
    monkeypatch.setattr(ge, "_wav_duration", lambda p: 3600.0)
    raw = eng.transcribe(Path("/a.mp3"), language="ru", diarize_method="none")

    assert loaded["model"].calls == [("long", True, ge.DEFAULT_BATCH_SIZE)]
    segs = raw["result"]["segments"]
    # the sentence cut by the VAD chunk border is one segment again
    assert segs[0]["text"] == "Good evening."
    assert len(segs) == 3


def test_unload_drops_model(engine):
    eng, _ = engine
    eng.unload()
    assert eng._model is None


def test_sentence_closed_after_max_duration():
    words = [ge._W(f"word{i}", i * 2.0, i * 2.0 + 1.0) for i in range(40)]
    segs = ge.words_to_sentences(words, None)
    assert len(segs) > 1
    assert all(s["end"] - s["start"] <= ge.MAX_SENTENCE_SECS for s in segs)
    assert segs[0]["text_raw"] is None
    assert sum(len(s["words"]) for s in segs) == 40


def test_closing_quote_after_full_stop_ends_sentence():
    words = [ge._W("«Yes.»", 0, 1), ge._W("No", 2, 3)]
    assert [s["text"] for s in ge.words_to_sentences(words, [])] == ["«Yes.»", "No"]


def test_empty_result_gives_no_segments():
    assert ge.words_to_sentences([], []) == []


def test_unreadable_audio_is_reported_as_permanent(tmp_path):
    from specivo_speech.core.errors import PermanentFileError, UnsupportedInput

    bad = tmp_path / "not-audio.flac"
    bad.write_text("nope")
    with pytest.raises(UnsupportedInput, match="could not be read") as info:
        ge._to_wav(bad, tmp_path / "out.wav")
    assert isinstance(info.value, PermanentFileError)  # no automatic retry


def test_recognition_audio_becomes_a_wav_without_ffmpeg(tmp_path, monkeypatch):
    import subprocess

    import numpy as np
    import soundfile

    def no_process(*a, **k):
        raise AssertionError("no process may start")

    monkeypatch.setattr(subprocess, "Popen", no_process)
    src = tmp_path / "audio.flac"
    soundfile.write(str(src), (np.sin(np.arange(16000) / 5) * 8000).astype("int16"), 16000, format="FLAC")
    ge._to_wav(src, tmp_path / "out.wav")
    info = soundfile.info(str(tmp_path / "out.wav"))
    assert (info.samplerate, info.channels, info.frames, info.subtype) == (16000, 1, 16000, "PCM_16")


def test_audio_that_is_not_recognition_audio_is_refused(tmp_path):
    import numpy as np
    import soundfile

    from specivo_speech.core.errors import UnsupportedInput

    src = tmp_path / "stereo.flac"
    soundfile.write(str(src), np.zeros((800, 2), dtype="int16"), 8000, format="FLAC")
    with pytest.raises(UnsupportedInput, match="16 kHz mono"):
        ge._to_wav(src, tmp_path / "out.wav")


# --- long form batched by length ----------------------------------------------


@pytest.fixture
def longform_internals(monkeypatch):
    """Fake gigaam.vad_utils / gigaam.utils and a model whose decode names each piece
    by its length, so the mapping back to time order can be checked."""
    torch = pytest.importorskip("torch")
    # pieces in time order: lengths (samples) and start times (s)
    lengths = [800, 160, 1600, 320, 1120, 480]
    starts = [0.0, 2.0, 3.0, 6.0, 7.0, 10.0]
    segments = [torch.ones(n) for n in lengths]
    bounds = [(s, s + n / 16000) for s, n in zip(starts, lengths, strict=False)]

    vad = types.ModuleType("gigaam.vad_utils")
    vad.segment_audio_file = lambda path, sr, device=None: (segments, bounds)

    class AudioDataset:
        def __init__(self, data, tokenizer=None):
            self.data = list(data)

        def __len__(self):
            return len(self.data)

        def __getitem__(self, i):
            return self.data[i]

        @staticmethod
        def collate(wavs):
            lens = torch.tensor([len(w) for w in wavs])
            batch = torch.zeros(len(wavs), int(lens.max()))
            for i, w in enumerate(wavs):
                batch[i, : len(w)] = w
            return batch, lens

    utils = types.ModuleType("gigaam.utils")
    utils.AudioDataset = AudioDataset
    monkeypatch.setitem(sys.modules, "gigaam.vad_utils", vad)
    monkeypatch.setitem(sys.modules, "gigaam.utils", utils)
    batches = []

    def forward(wav_pad, wav_lens):
        batches.append([int(n) for n in wav_lens])
        return wav_pad, wav_lens

    def decode(encoded, encoded_len, wav_lens, word_timestamps):
        items = [(f"p{int(n)}", [_w(f"p{int(n)}", 0.01, 0.02)]) for n in wav_lens]
        return {"e2e": items, "raw": items}

    return lengths, starts, batches, forward, decode


def test_long_form_batches_by_length_and_keeps_time_order(engine, longform_internals):
    eng, loaded = engine
    lengths, starts, batches, forward, decode = longform_internals
    loaded["model"].forward = forward
    loaded["model"]._decode = decode
    eng._batch_size = 4

    heads = eng._longform_by_length("/a.wav")

    assert batches == [[160, 320, 480, 800], [1120, 1600]]  # similar lengths together
    words = heads["e2e"]
    assert [w.text for w in words] == [f"p{n}" for n in lengths]  # back in time order
    assert [w.start for w in words] == [round(s + 0.01, 3) for s in starts]
    assert heads["raw"] == heads["e2e"]
    assert loaded["model"].calls == []  # transcribe_longform not used


def test_long_audio_goes_through_the_length_sorted_path(engine, longform_internals, monkeypatch):
    eng, loaded = engine
    _, _, _, forward, decode = longform_internals
    loaded["model"].forward = forward
    loaded["model"]._decode = decode
    monkeypatch.setattr(ge, "_wav_duration", lambda p: 3600.0)

    raw = eng.transcribe(Path("/a.mp3"), language="ru", diarize_method="none")

    assert loaded["model"].calls == []
    assert raw["result"]["segments"]


def test_the_package_loads_audio_without_ffmpeg(monkeypatch, tmp_path):
    """Every module of the real package that loads audio gets the soundfile loader: an
    inference worker never starts ffmpeg."""
    pytest.importorskip("torch")
    gigaam = pytest.importorskip("gigaam")
    import importlib

    import numpy as np
    import soundfile

    from specivo_speech.core.errors import UnsupportedInput

    for name in ge._LOADER_USERS:
        module = importlib.import_module(name)
        if hasattr(module, "load_audio"):
            monkeypatch.setattr(module, "load_audio", module.load_audio)  # restored afterwards
    ge._install_loader()
    for name in ("gigaam.model", "gigaam.vad_utils", "gigaam.utils", "gigaam.preprocess"):
        assert importlib.import_module(name).load_audio is ge.load_recognition_audio, name
    assert gigaam.load_audio is ge.load_recognition_audio

    good, bad = tmp_path / "good.flac", tmp_path / "bad.flac"
    soundfile.write(good, np.zeros(1600, dtype=np.float32), 16000)
    soundfile.write(bad, np.zeros(4410, dtype=np.float32), 44100)
    assert tuple(ge.load_recognition_audio(str(good)).shape) == (1600,)
    with pytest.raises(UnsupportedInput):
        ge.load_recognition_audio(str(bad))
    (tmp_path / "junk.flac").write_bytes(b"not audio")
    with pytest.raises(UnsupportedInput):
        ge.load_recognition_audio(str(tmp_path / "junk.flac"))
