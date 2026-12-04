"""The model catalogue: the built-in YAML files, the deployment overlay, validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from specivo_speech.registry import catalogue
from specivo_speech.registry.catalogue import CatalogueError, UnknownModel


def _one(text: str, overlay: str | None = None) -> catalogue.Catalogue:
    return catalogue.build([("base.yaml", text)], [("overlay.yaml", overlay)] if overlay else [])


TINY = """
models:
  - id: tiny-en
    label: Tiny
    kind: recognizer
    adapter: faster-whisper
    languages: [en]
    tier: fast
    capabilities: {word_timings: none, punctuation: true}
    devices:
      - {device: cpu, compute_types: [int8], memory_mb: 100}
    artifacts:
      - source: huggingface
        repo: example/tiny
        revision: 0123456789abcdef0123456789abcdef01234567
        files:
          - {path: model.bin, size: 3, sha256: "%s"}
""" % ("a" * 64)


def test_the_built_in_catalogue_loads_and_covers_every_adapter() -> None:
    cat = catalogue.load()
    adapters = {e.adapter for e in cat}
    assert adapters == {"faster-whisper", "gigaam", "wav2vec2-align", "pyannote", "silero-vad"}
    assert {e.kind for e in cat} == {"recognizer", "aligner", "diarizer", "vad"}
    for entry in cat:
        assert entry.artifacts, f"{entry.id} has no pinned artifact"
        if entry.kind in ("recognizer", "aligner"):
            assert all(isinstance(lang, str) for lang in entry.languages), entry.id


def test_the_shipped_entries_the_owner_asked_for() -> None:
    cat = catalogue.load()
    thai = cat.require("whisper-th-large-v3-combined")
    assert (thai.languages, thai.tier, thai.detects_language) == (("th",), "accurate", False)
    (artifact,) = thai.artifacts
    assert artifact.repo == "biodatlab/whisper-th-large-v3-combined" and artifact.convert is not None
    assert artifact.convert.quantization == {"cpu": "int8", "cuda": "float16", "mps": "int8"}
    aligner = cat.require("wav2vec2-large-xlsr-53-th")
    assert (aligner.kind, aligner.languages, aligner.licence.weights) == ("aligner", ("th",), "CC-BY-SA-4.0")
    assert cat.require("whisper-large-v3-turbo").tier == "balanced"
    assert "whisper-turbo" not in cat, "ids carry the model's version; no aliases"
    assert cat.require("pyannote-community-1").gated


def test_norway_is_a_language_not_false() -> None:
    """YAML 1.1 reads a bare ``no`` as false; the shipped files quote language codes."""
    assert "no" in catalogue.load().require("whisper-small").languages


def test_an_overlay_changes_fields_and_adds_models() -> None:
    overlay = """
models:
  - id: tiny-en
    tier: balanced
    capabilities: {language_detection: false}
  - id: tiny-th-finetune
    label: Tiny Thai fine-tune
    kind: recognizer
    adapter: faster-whisper
    languages: [th]
    devices:
      - {device: cpu, compute_types: [int8], memory_mb: 120}
"""
    cat = _one(TINY, overlay)
    tiny = cat.require("tiny-en")
    assert tiny.tier == "balanced"
    assert tiny.capabilities == {"word_timings": "none", "punctuation": True, "language_detection": False}
    assert cat.require("tiny-th-finetune").covers("th")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("models: [{id: x}]", "model 'x'"),
        ("other: 1\nmodels: []", "unknown top-level keys"),
        ("models: {}", "a 'models' list"),
        (": : :", "not valid YAML"),
        (TINY.replace("languages: [en]", "languages: ['*']"), "'*' is not allowed"),
        (TINY.replace("punctuation: true", "speakers: true"), "capabilities a recognizer does not have"),
        (TINY.replace("0123456789abcdef0123456789abcdef01234567", "main"), "40-digit commit revision"),
        (TINY.replace("path: model.bin", "path: ../model.bin"), "relative path"),
        (TINY + TINY.replace("models:\n", ""), "listed twice"),
    ],
)
def test_invalid_files_are_refused_with_the_file_and_field(text: str, message: str) -> None:
    with pytest.raises(CatalogueError, match="base.yaml") as raised:
        _one(text)
    assert message in str(raised.value)


def test_an_overlay_directory_is_read_and_must_exist(tmp_path: Path) -> None:
    (tmp_path / "local.yaml").write_text("models:\n  - id: whisper-small\n    tier: balanced\n")
    (tmp_path / "notes.txt").write_text("ignored")
    assert catalogue.load(tmp_path).require("whisper-small").tier == "balanced"
    with pytest.raises(CatalogueError, match="not a directory"):
        catalogue.load(tmp_path / "missing")


def test_lookup_and_coverage() -> None:
    cat = _one(TINY)
    tiny = cat.require("tiny-en")
    assert tiny.covers("en") and tiny.covers("en-GB") and not tiny.covers("th")
    assert tiny.cost() == 100 and tiny.size() == 3 and not tiny.native_word_timings
    with pytest.raises(UnknownModel):
        cat.require("missing")
    assert [e.id for e in cat.subset(["tiny-en", "other"])] == ["tiny-en"]
