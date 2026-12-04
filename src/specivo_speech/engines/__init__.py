"""Stage adapters: one module per model family, each behind the protocols of ``stages``.

- ``silero``: voice activity (``silero-vad``);
- ``whisper``: recognition with Whisper (``faster-whisper``);
- ``gigaam_asr``: recognition with GigaAM (``gigaam``);
- ``align``: word times by forced alignment (``wav2vec2-align``);
- ``diarize``: speakers (``pyannote``);
- ``host``: the worker's adapters and their models.

An adapter imports its library inside ``load`` (never at module import), reads the
prepared audio only through ``recognition_audio``, and never touches the database,
downloads at job time on its own account, or logs text.
"""
