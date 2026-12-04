from specivo_speech.api.schemas import ModelInfo, ModelsListResponse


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
