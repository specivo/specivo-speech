"""The one format an inference worker reads: the recognition audio the media worker wrote.

FLAC, 16-bit PCM, 16 kHz, mono (``media.presets.RECOGNITION``). ``require`` reads the
file's header with libsndfile (``soundfile.info``) and refuses anything else before
any sample is decoded, so a file that is not what the media worker checked (another
container, another sample format) never reaches a decoder of the inference worker.
"""

from __future__ import annotations

from pathlib import Path

from specivo_speech.core.errors import UnsupportedInput

FORMAT = "FLAC"
SUBTYPE = "PCM_16"
SAMPLE_RATE = 16000
CHANNELS = 1


def require(path: Path | str) -> None:
    """``UnsupportedInput`` unless ``path`` is FLAC, 16-bit PCM, 16 kHz, mono."""
    import soundfile

    try:
        info = soundfile.info(str(path))
    except (soundfile.LibsndfileError, RuntimeError, OSError) as exc:
        raise UnsupportedInput("the recognition audio could not be read") from exc
    if (info.format, info.subtype, info.samplerate, info.channels) != (FORMAT, SUBTYPE, SAMPLE_RATE, CHANNELS):
        raise UnsupportedInput("the input is not 16 kHz mono recognition audio (FLAC, 16-bit PCM)")
