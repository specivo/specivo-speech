"""GigaAM's result mapping and its tensor path, without the package (a fake model)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pytest

from specivo_speech.engines import gigaam_asr as ga
from specivo_speech.registry import catalogue


def test_sentence_closed_after_max_duration() -> None:
    words = [ga._W(f"word{i}", i * 2.0, i * 2.0 + 1.0) for i in range(40)]
    segs = ga.words_to_sentences(words, None)
    assert len(segs) > 1
    assert all(s["end"] - s["start"] <= ga.MAX_SENTENCE_SECS for s in segs)
    assert segs[0]["text_raw"] is None
    assert sum(len(s["words"]) for s in segs) == 40


def test_closing_quote_after_full_stop_ends_sentence() -> None:
    words = [ga._W("«Yes.»", 0, 1), ga._W("No", 2, 3)]
    assert [s["text"] for s in ga.words_to_sentences(words, [])] == ["«Yes.»", "No"]


def test_empty_result_gives_no_segments() -> None:
    assert ga.words_to_sentences([], []) == []


@dataclass
class _Word:
    text: str
    start: float
    end: float


class _FakeModel:
    """Names each piece by its unpadded length; records the padded batch."""

    def __init__(self) -> None:
        self.shapes: list[tuple[int, ...]] = []

    def forward(self, wav, lens):
        self.shapes.append(tuple(wav.shape))
        return wav, lens

    def _decode(self, encoded, encoded_len, wav_lens, word_timestamps):
        items = [(f"p{int(n)}", [_Word(f"p{int(n)}.", 0.01, 0.02)]) for n in wav_lens]
        return {"e2e": items, "raw": items}


def test_the_tensor_path_pads_a_batch_and_keeps_its_order() -> None:
    pytest.importorskip("torch")
    model = _FakeModel()
    backend = ga._Model(model, "cpu")
    out = backend.recognize([np.ones(800, dtype="float32"), np.ones(160, dtype="float32")], True)
    assert model.shapes == [(2, 800)]
    assert [heads["e2e"][0] for heads in out] == ["p800", "p160"]
    assert out[1]["raw"][1][0].text == "p160."


def test_loading_leaves_the_process_torch_threads_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Threads are the process's setting (TORCH_NUM_THREADS at worker start): a GigaAM
    load never changes them, so it cannot cap the aligners and pyannote after it."""
    import sys
    import types

    torch = pytest.importorskip("torch")
    loaded: list[str] = []
    fake = types.SimpleNamespace(load_model=lambda name, device, download_root: loaded.append(name) or object())
    monkeypatch.setitem(sys.modules, "gigaam", fake)
    monkeypatch.setattr(ga, "checkpoint_dir", lambda model, settings: "/unused")
    monkeypatch.delenv("TORCH_NUM_THREADS", raising=False)
    before = torch.get_num_threads()
    odd = 3 if before != 3 else 5
    torch.set_num_threads(odd)
    try:
        ga._load_backend(catalogue.cached().require("gigaam-v4-ctc"), "cpu")
        assert loaded == ["v4_ctc"]
        assert torch.get_num_threads() == odd
    finally:
        torch.set_num_threads(before)
