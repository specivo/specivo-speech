"""The one format an inference worker reads: the recognition audio the media worker wrote.

FLAC, 16-bit PCM, 16 kHz, mono (``media.presets.RECOGNITION``). ``require`` checks
the ``fLaC`` magic bytes, then reads the file's header with libsndfile
(``soundfile.info``) and refuses anything else before any sample is decoded, so a
file that is not what the media worker checked (another container, another sample
format) never reaches a decoder of the inference worker. ``read_pcm`` is how every
adapter reads it.
"""

from __future__ import annotations

from pathlib import Path

from specivo_speech.core.errors import UnsupportedInput

FORMAT = "FLAC"
SUBTYPE = "PCM_16"
SAMPLE_RATE = 16000
CHANNELS = 1
_MAGIC = b"fLaC"


def require(path: Path | str) -> None:
    """``UnsupportedInput`` unless ``path`` is FLAC, 16-bit PCM, 16 kHz, mono."""
    import soundfile

    try:
        with open(path, "rb") as head:
            magic = head.read(len(_MAGIC))
    except OSError as exc:
        raise UnsupportedInput("the recognition audio could not be read") from exc
    if magic != _MAGIC:  # not FLAC: no parser of libsndfile sees it
        raise UnsupportedInput("the recognition audio could not be read (not FLAC)")
    try:
        info = soundfile.info(str(path))
    except (soundfile.LibsndfileError, RuntimeError, OSError) as exc:
        raise UnsupportedInput("the recognition audio could not be read") from exc
    if (info.format, info.subtype, info.samplerate, info.channels) != (FORMAT, SUBTYPE, SAMPLE_RATE, CHANNELS):
        raise UnsupportedInput("the input is not 16 kHz mono recognition audio (FLAC, 16-bit PCM)")


def duration_ms(path: Path | str) -> int:
    """The recognition audio's duration from its header (no sample decoded);
    ``UnsupportedInput`` when it is not recognition audio."""
    import soundfile

    require(path)
    info = soundfile.info(str(path))
    return round(info.frames * 1000 / info.samplerate)


def read_pcm(path: Path | str, start_ms: int = 0, end_ms: int | None = None):
    """Float32 samples (a NumPy array) of the recognition audio, the whole file or
    ``[start_ms, end_ms)``; checked by ``require`` first, so only recognition audio is
    ever decoded."""
    import soundfile

    require(path)
    start = start_ms * SAMPLE_RATE // 1000
    stop = None if end_ms is None else max(start, end_ms * SAMPLE_RATE // 1000)
    try:
        data, _rate = soundfile.read(str(path), start=start, stop=stop, dtype="float32", always_2d=False)
    except (soundfile.LibsndfileError, RuntimeError) as exc:
        raise UnsupportedInput("the recognition audio could not be read") from exc
    return data
