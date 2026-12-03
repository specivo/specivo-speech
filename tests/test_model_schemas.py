from specivo_speech.api.models import ModelInfo, ModelsListResponse, QueueCreate


def test_queue_create_accepts_new_fields():
    qc = QueueCreate(name="q", model="gigaam-v4-ctc", diarize_method="none")
    assert qc.model == "gigaam-v4-ctc"
    assert qc.diarize_method == "none"


def test_queue_create_defaults_new_fields_none():
    qc = QueueCreate(name="q")
    assert qc.model is None
    assert qc.diarize_method is None


def test_models_list_response_shape():
    mi = ModelInfo(
        id="whisper-large-v3",
        label="X",
        engine="whisperx",
        languages=["multi"],
        default_language=None,
        diarization_methods=["pyannote", "none"],
        available=True,
    )
    resp = ModelsListResponse(models=[mi], diarization_methods=["pyannote", "none"], default_model="whisper-large-v3")
    assert resp.models[0].id == "whisper-large-v3"
    assert resp.default_model == "whisper-large-v3"
