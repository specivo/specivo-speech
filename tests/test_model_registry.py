import pytest

from specivo_speech.registry import model_registry as reg


def test_default_model_present_and_multilingual():
    spec = reg.get(reg.DEFAULT_MODEL_ID)
    assert spec is not None
    assert spec.engine == "whisperx"
    assert spec.languages == ("multi",)
    assert "pyannote" in spec.diarization


def test_gigaam_is_russian_and_diarization_is_its_own_stage():
    spec = reg.get("gigaam-v4-ctc")
    assert spec is not None
    assert spec.engine == "gigaam"
    assert spec.languages == ("ru",)
    assert spec.diarization == ("pyannote", "none")


def test_quality_alias_maps_presets():
    assert reg.quality_to_model_id("best") == "whisper-large-v3"
    assert reg.quality_to_model_id("medium") == "whisper-medium"
    assert reg.quality_to_model_id(None) is None
    assert reg.quality_to_model_id("bogus") is None


def test_resolve_language_multilingual_accepts_any():
    spec = reg.get("whisper-large-v3")
    assert reg.resolve_language(spec, "en") == "en"
    assert reg.resolve_language(spec, None) == "auto"
    assert reg.resolve_language(spec, "auto") == "auto"


def test_resolve_language_constrained_model():
    spec = reg.get("gigaam-v4-ctc")
    assert reg.resolve_language(spec, None) == "ru"
    assert reg.resolve_language(spec, "auto") == "ru"
    assert reg.resolve_language(spec, "ru") == "ru"
    with pytest.raises(reg.ComboError):
        reg.resolve_language(spec, "th")


def test_validate_combo_rejects_bad_pairs():
    with pytest.raises(reg.ComboError):
        reg.validate_combo("does-not-exist", None, None)
    with pytest.raises(reg.ComboError):
        reg.validate_combo("gigaam-v4-ctc", "th", None)
    with pytest.raises(reg.ComboError):
        reg.validate_combo("gigaam-v4-ctc", None, "bogus")
    # good combos return the spec
    assert reg.validate_combo("whisper-large-v3", "en", "pyannote").id == "whisper-large-v3"
    assert reg.validate_combo("gigaam-v4-ctc", "ru", "none").id == "gigaam-v4-ctc"


def test_enabled_models_filters_and_gates_availability(monkeypatch):
    # empty/None => all available registered models
    all_ids = {s.id for s in reg.enabled_models(None)}
    assert "whisper-large-v3" in all_ids
    # explicit subset
    subset = reg.enabled_models(["whisper-large-v3"])
    assert [s.id for s in subset] == ["whisper-large-v3"]


def test_whisper_model_name_prefers_weights():
    assert reg.whisper_model_name(reg.get("whisper-large-v3")) == "large-v3"
    assert reg.whisper_model_name(reg.get("whisper-th-large-v3")) == "biodatlab/whisper-th-large-v3-combined"


def test_model_ids_carry_a_version():
    # Decision 2026-12-02: no version-less aliases such as "gigaam-ru".
    assert reg.get("gigaam-ru") is None
    for spec in reg.all_models():
        if spec.engine == "gigaam":
            assert spec.id.startswith("gigaam-v")


def test_gigaam_v4_capabilities():
    caps = reg.get("gigaam-v4-ctc").capabilities()
    assert set(caps) == set(reg.CAPABILITY_FLAGS)
    assert caps["word_timestamps"] and caps["punctuation"] and caps["raw_text"]
    assert caps["cpu_feasible"] and caps["recognize"] and caps["longform"]
    assert caps["streaming"] is False  # no streaming endpoint yet


def test_whisper_large_is_not_cpu_feasible():
    assert reg.get("whisper-large-v3").capabilities()["cpu_feasible"] is False
    assert reg.get("whisper-small").capabilities()["cpu_feasible"] is True
