"""What the worker runs: the job's stored settings against the model's abilities."""

from __future__ import annotations

from specivo_speech.registry import model_registry as reg
from specivo_speech.workers.transcribe_job import Settings, plan_for


def _settings(**given: str) -> Settings:
    values = {
        "model_id": "whisper-large-v3",
        "language": "auto",
        "word_timings": "preferred",
        "diarization": "preferred",
        "source_retention": "keep",
    }
    return Settings(**{**values, **given})


def _spec(model_id: str) -> reg.ModelSpec:
    spec = reg.get(model_id)
    assert spec is not None
    return spec


def test_a_model_that_can_diarize_runs_pyannote_when_wanted() -> None:
    assert plan_for(_settings(), _spec("whisper-large-v3")).diarize_method == "pyannote"
    assert plan_for(_settings(diarization="off"), _spec("whisper-large-v3")).diarize_method == "none"


def test_a_preferred_feature_the_worker_lacks_is_a_warning_not_a_failure() -> None:
    gigaam = _spec("gigaam-v4-ctc")
    assert plan_for(_settings(model_id="gigaam-v4-ctc", language="ru"), gigaam).diarize_method == "pyannote"
    plan = plan_for(_settings(model_id="gigaam-v4-ctc", language="ru"), gigaam, can_diarize=False)
    assert plan.diarize_method == "none"
    assert [w["code"] for w in plan.warnings] == ["diarization_unavailable"]


def test_the_models_own_language_runs() -> None:
    assert plan_for(_settings(language="auto"), _spec("whisper-th-large-v3")).language == "th"
    assert plan_for(_settings(language="en"), _spec("whisper-small")).language == "en"
