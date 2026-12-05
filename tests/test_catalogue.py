"""The model catalogue: the built-in YAML files, the deployment overlay, validation."""

from __future__ import annotations

import os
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
    assert thai.capability("max_chunk_ms") == 20_000, "shorter than Whisper's 30 s window"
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
        (TINY.replace("punctuation: true", "max_chunk_ms: 500"), "max_chunk_ms is whole milliseconds"),
        (TINY.replace("punctuation: true", "max_chunk_ms: 20s"), "max_chunk_ms is whole milliseconds"),
        (TINY.replace("punctuation: true", "max_chunk_ms: true"), "max_chunk_ms is whole milliseconds"),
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


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="owners and modes are POSIX")
def test_an_overlay_that_others_can_change_is_refused(tmp_path: Path) -> None:
    """Its entries choose the weights that are loaded (core.operator_only has the details)."""
    overlay = tmp_path / "overlay"
    overlay.mkdir()
    entry = overlay / "local.yaml"
    entry.write_text("models:\n  - id: whisper-small\n    tier: balanced\n")
    entry.chmod(0o664)
    refused = r"MODELS_OVERLAY_DIR .*local\.yaml can be written by its group.*chmod -R go-w"
    with pytest.raises(CatalogueError, match=refused):
        catalogue.load(overlay)
    entry.chmod(0o644)
    overlay.chmod(0o777)
    try:
        with pytest.raises(CatalogueError, match="can be written by its group and others"):
            catalogue.load(overlay)
    finally:
        overlay.chmod(0o755)
    assert catalogue.load(overlay).require("whisper-small").tier == "balanced"


def test_lookup_and_coverage() -> None:
    cat = _one(TINY)
    tiny = cat.require("tiny-en")
    assert tiny.covers("en") and tiny.covers("en-GB") and not tiny.covers("th")
    assert tiny.cost() == 100 and tiny.size() == 3 and not tiny.native_word_timings
    with pytest.raises(UnknownModel):
        cat.require("missing")
    assert [e.id for e in cat.subset(["tiny-en", "other"])] == ["tiny-en"]


# -- licence classes ----------------------------------------------------------------

NON_COMMERCIAL_SHIPPED = {
    "voxpopuli-base-10k-fr",
    "voxpopuli-base-10k-de",
    "voxpopuli-base-10k-es",
    "voxpopuli-base-10k-it",
    "wav2vec2-base-vi-vlsp2020",
}
UNKNOWN_SHIPPED = {
    "wav2vec2-xls-r-300m-ftspeech-da",
    "wav2vec2-large-xlsr-galician",
    "wav2vec2-xls-r-300m-hebrew",
    "wav2vec2-large-xlsr-hindi",
    "wav2vec2-xls-r-parlaspeech-hr",
}


@pytest.mark.parametrize(
    ("weights", "use"),
    [
        ("MIT", "commercial"),
        ("Apache-2.0", "commercial"),
        ("CC-BY-4.0", "commercial"),
        ("CC-BY-SA-4.0", "commercial"),
        ("CC0-1.0", "commercial"),
        ("BSD-3-Clause", "commercial"),
        ("CC-BY-NC-4.0", "non_commercial"),
        ("CC-BY-NC-SA-4.0", "non_commercial"),
        ("CC-BY-NC-ND-4.0", "non_commercial"),
        ("cc-by-nc-4.0", "non_commercial"),
        (None, "unknown"),
        ("other", "unknown"),
        ("LicenseRef-vendor", "unknown"),
        ("CC-BY-NCX", "unknown"),
        ("mit", "commercial"),
        (" Apache-2.0 ", "commercial"),
        ("", "unknown"),
        ("LicenseRef-ft-dk-terms", "unknown"),
    ],
)
def test_the_use_class_is_derived_from_the_licence_id(weights: str | None, use: str) -> None:
    assert catalogue.licence_use(weights) == use
    licence = catalogue.Licence.model_validate({"weights": weights})
    assert licence.use == use and licence.needs_opt_in == (use != "commercial")


def test_every_shipped_entry_has_its_class() -> None:
    cat = catalogue.load()
    by_use = {e.id: e.licence.use for e in cat}
    assert {i for i, u in by_use.items() if u == "non_commercial"} == NON_COMMERCIAL_SHIPPED
    assert {i for i, u in by_use.items() if u == "unknown"} == UNKNOWN_SHIPPED
    for entry in cat:
        if entry.licence.use == "commercial":
            assert entry.licence.weights in catalogue.COMMERCIAL_LICENCES, entry.id
        assert entry.licence.use == catalogue.licence_use(entry.licence.weights), (
            f"{entry.id}: a shipped entry states no class of its own; it follows the licence id"
        )


def test_the_shipped_files_set_no_class_by_hand() -> None:
    import yaml

    root = Path(catalogue.__file__).parent / "models"
    for path in root.glob("*.yaml"):
        for item in yaml.safe_load(path.read_text())["models"]:
            assert not {"use", "commercial_use"} & set(item.get("licence") or {}), f"{path.name}: {item['id']}"


def test_models_md_states_the_class_of_every_entry() -> None:
    text = (Path(__file__).parents[1] / "MODELS.md").read_text()
    assert "--accept-licence" in text
    words = {
        "commercial": "| commercial |",
        "non_commercial": "| non-commercial (opt-in) |",
        "unknown": "| unknown (opt-in) |",
    }
    for entry in catalogue.load():
        row = next((line for line in text.splitlines() if line.startswith(f"| `{entry.id}` |")), None)
        assert row is not None, f"{entry.id} has no row in MODELS.md"
        assert words[entry.licence.use] in row, f"{entry.id}: MODELS.md shows another class"
        if entry.kind == "aligner":
            language = row.split("|")[2].strip()
            assert [language] == list(entry.languages), f"{entry.id}: MODELS.md shows another language"


def test_a_shipped_model_with_an_unknown_licence_is_experimental() -> None:
    for entry in catalogue.load():
        if entry.licence.use == "unknown":
            assert entry.status == "experimental", f"{entry.id}: unknown licence, status {entry.status}"


def test_an_entry_or_overlay_sets_the_class_where_the_id_does_not_tell() -> None:
    licensed = TINY.replace("    devices:", "    licence: {weights: CC-BY-NC-4.0, use: commercial}\n    devices:", 1)
    assert _one(licensed).require("tiny-en").licence.use == "commercial", "a licence bought separately"
    cat = _one(TINY, "models:\n  - id: tiny-en\n    licence: {use: non_commercial}\n")
    assert (cat.require("tiny-en").licence.weights, cat.require("tiny-en").licence.use) == (None, "non_commercial")
    with pytest.raises(CatalogueError, match="licence.use"):
        _one(TINY, "models:\n  - id: tiny-en\n    licence: {use: maybe}\n")


def test_an_overlay_that_changes_the_licence_id_changes_the_class() -> None:
    mit = TINY.replace("    devices:", "    licence: {weights: MIT, attribution: Tiny (MIT)}\n    devices:", 1)
    assert _one(mit).require("tiny-en").licence.use == "commercial"
    relicensed = _one(mit, "models:\n  - id: tiny-en\n    licence: {weights: CC-BY-NC-4.0}\n").require("tiny-en")
    assert (relicensed.licence.use, relicensed.licence.attribution) == ("non_commercial", "Tiny (MIT)")
    unstated = _one(mit, "models:\n  - id: tiny-en\n    licence: {weights: null}\n").require("tiny-en")
    assert unstated.licence.use == "unknown"
    kept = _one(mit, "models:\n  - id: tiny-en\n    licence: {terms_url: https://example.test}\n").require("tiny-en")
    assert kept.licence.use == "commercial", "an overlay that leaves the id alone keeps the class"
    overridden = _one(mit, "models:\n  - id: tiny-en\n    licence: {weights: other, use: commercial}\n")
    assert overridden.require("tiny-en").licence.use == "commercial"


def test_a_model_shipped_in_a_package_cannot_need_an_opt_in() -> None:
    """No install could record the acceptance: the catalogue refuses it (here: an overlay)."""
    silero = Path(catalogue.__file__).parent / "models" / "silero.yaml"
    overlay = "models:\n  - id: silero-vad-v6\n    licence: {weights: CC-BY-NC-4.0}\n"
    with pytest.raises(CatalogueError, match="shipped inside a package cannot"):
        catalogue.build([("silero.yaml", silero.read_text())], [("overlay.yaml", overlay)])


def test_memory_is_what_the_loaded_model_holds_and_decode_is_on_top_of_it() -> None:
    cat = catalogue.load()
    for entry in cat:
        cpu = entry.device("cpu")
        assert cpu is not None and cpu.decode_mb is not None, f"{entry.id}: no decode_mb for the CPU"
        assert cpu.decode_mb >= 0 and cpu.memory_mb >= 1
    # An entry without the field (an overlay's, or a catalogue of 0.1.0) states none.
    device = catalogue.build([("base.yaml", TINY)]).require("tiny-en").device("cpu")
    assert device is not None and device.decode_mb is None
    cpu = "{device: cpu, compute_types: [int8], memory_mb: 100, decode_mb: 250}"
    overlay = f"models:\n  - id: tiny-en\n    devices:\n      - {cpu}\n"
    corrected = catalogue.build([("base.yaml", TINY)], [("overlay.yaml", overlay)]).require("tiny-en").device("cpu")
    assert corrected is not None and corrected.decode_mb == 250


def test_figures_applied_by_class_name_the_model_that_was_measured() -> None:
    cat = catalogue.load()
    th = cat.require("whisper-th-large-v3-combined").device("cpu")
    assert th is not None and (th.measured, th.measured_as) == (False, "whisper-large-v3")
    for entry in cat:
        for device in entry.devices:
            if device.measured_as is None:
                continue
            source = cat.require(device.measured_as).device(device.device)
            assert source is not None and source.measured, f"{entry.id}: {device.measured_as} was not measured"
            # Same class: the figures are the measured model's.
            assert (device.memory_mb, device.decode_mb) == (source.memory_mb, source.decode_mb), entry.id
    by_class = {e.id for e in cat.of_kind("aligner") if (d := e.device("cpu")) and d.measured_as}
    measured = {e.id for e in cat.of_kind("aligner") if (d := e.device("cpu")) and d.measured}
    assert measured == {"wav2vec2-base-960h-en", "wav2vec2-large-xlsr-53-russian", "nb-wav2vec2-1b-bokmaal-v2"}
    assert len(by_class) + len(measured) == len(cat.of_kind("aligner"))


SOURCE = TINY.replace("tiny-en", "tiny-src").replace("memory_mb: 100}", "memory_mb: 100, measured: true}")
COPY = TINY.replace("models:\n", "").replace("memory_mb: 100}", "memory_mb: 100, measured_as: tiny-src}")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (SOURCE.replace("measured: true", "measured: true, measured_as: tiny-src"), "not both"),
        (TINY.replace("memory_mb: 100}", "memory_mb: 100, measured_as: Not An Id}"), "measured_as"),
        (TINY.replace("memory_mb: 100}", "memory_mb: 100, measured_as: nowhere}"), "names 'nowhere'"),
        (TINY.replace("memory_mb: 100}", "memory_mb: 100, measured_as: tiny-en}"), "names 'tiny-en'"),
        (SOURCE.replace("measured: true", "measured: false") + COPY, "not another model measured on cpu"),
        (SOURCE.replace("device: cpu", "device: cuda") + COPY, "not another model measured on cpu"),
    ],
)
def test_measured_as_names_another_model_measured_on_the_device(text: str, message: str) -> None:
    with pytest.raises(CatalogueError) as raised:
        _one(text)
    assert message in str(raised.value)


def test_measured_as_resolves_after_the_overlay() -> None:
    cat = _one(SOURCE + COPY)
    device = cat.require("tiny-en").device("cpu")
    assert device is not None and (device.measured, device.measured_as) == (False, "tiny-src")
    # An overlay that restates the source's figures in its own words (no `measured`) leaves the
    # copies as estimates: the catalogue still loads.
    overlay = "models:\n  - id: tiny-src\n    devices:\n      - {device: cpu, compute_types: [int8], memory_mb: 120}\n"
    copied = _one(SOURCE + COPY, overlay).require("tiny-en").device("cpu")
    assert copied is not None and (copied.measured, copied.measured_as, copied.memory_mb) == (False, None, 100)
    # A measured_as the overlay itself writes must hold.
    own = (
        "models:\n  - id: tiny-en\n    devices:\n"
        "      - {device: cpu, compute_types: [int8], memory_mb: 90, measured_as: tiny-src}\n"
    )
    with pytest.raises(CatalogueError, match="'tiny-src', which is not another model measured"):
        _one(SOURCE + COPY, overlay + own.replace("models:\n", ""))
    kept = _one(SOURCE + COPY, own).require("tiny-en").device("cpu")
    assert kept is not None and kept.measured_as == "tiny-src"
