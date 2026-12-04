"""GigaAM v4 engine (Russian). Import-guarded on the `gigaam` package (1.0.0).

``transcribe(..., word_timestamps=True)`` of a v4 model with two heads returns
``{"e2e": result, "raw": result}``: punctuated text and plain lower-case text,
each with words carrying start and end times. Audio up to about 30 s goes
through ``transcribe``; longer audio is split at pauses by the package's own
voice-activity model (``segment_audio_file``, an extra small download, no
pyannote) and the pieces are recognised in batches of similar length (see
``_longform_by_length``), with ``transcribe_longform`` as the fallback.

The engine maps the result to one segment per sentence of the punctuated
text: ``start``/``end`` from its first and last word, ``text`` punctuated,
``text_raw`` the plain words that fall inside the sentence, ``words`` nested.
No speaker separation.

The package loads audio files by starting ffmpeg (``gigaam.preprocess.load_audio``).
An inference worker never starts ffmpeg, so ``load`` replaces that loader, everywhere
the package uses it, with one that reads the prepared recognition audio (16 kHz mono)
with soundfile and refuses anything else.
"""

from __future__ import annotations

import bisect
import logging
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.core.settings import load_engine_settings
from specivo_speech.engines.base import Engine, _free_memory
from specivo_speech.registry.model_registry import ModelSpec

log = logging.getLogger("daemon.engines.gigaam")

SAMPLE_RATE = 16000
# transcribe() accepts up to 30 s (gigaam LONGFORM_THRESHOLD); stay below it.
SHORT_FORM_MAX_SECS = 25.0
# A sentence that never meets a full stop is closed after this long.
MAX_SENTENCE_SECS = 30.0
# CPU defaults, measured on an Apple M-series Mac with a 5-minute excerpt
# (2026-12-02): the package defaults (all cores, batch 16) took 60 s; 1-2 threads
# with batch 4 took 6-7 s. More threads made it slower (contention). Both are
# settings because another CPU may behave differently.
DEFAULT_THREADS = 2
DEFAULT_BATCH_SIZE = 4

_SENTENCE_END_RE = re.compile(r"[.!?…]+[»\"”’)\]]*$")


@dataclass
class _W:
    text: str
    start: float
    end: float


class GigaAMEngine(Engine):
    def __init__(self) -> None:
        self._model = None
        self._model_name = ""
        self._device = "cpu"
        self._batch_size = DEFAULT_BATCH_SIZE

    def load(
        self, spec: ModelSpec, device: str, compute_type: str, hf_token: str | None, diarize_device: str | None = None
    ) -> None:
        import gigaam  # import-guarded: only reached when the package exists
        import torch

        engine_settings = load_engine_settings()
        # TORCH_NUM_THREADS=0 (or less) leaves torch's own default.
        threads = (
            engine_settings.torch_num_threads if engine_settings.torch_num_threads is not None else DEFAULT_THREADS
        )
        if threads > 0:
            torch.set_num_threads(threads)
        self._batch_size = (
            engine_settings.gigaam_batch_size if engine_settings.gigaam_batch_size is not None else DEFAULT_BATCH_SIZE
        )
        self._device = "cuda" if device == "cuda" and torch.cuda.is_available() else "cpu"
        self._model_name = spec.weights or "v4_ctc"
        _install_loader()
        log.info("Loading GigaAM %s on %s (threads=%d)", self._model_name, self._device, torch.get_num_threads())
        self._model = gigaam.load_model(self._model_name, device=self._device)

    def unload(self) -> None:
        self._model = None
        _free_memory()

    def _loaded_model(self):
        """The loaded model; a call before ``load()`` (or after ``unload()``) is a bug."""
        if self._model is None:
            raise RuntimeError("GigaAM model is not loaded: call load() first")
        return self._model

    def transcribe(self, filepath: Path, language: str, diarize_method: str) -> dict:
        with tempfile.TemporaryDirectory(prefix="gigaam-") as tmp:
            wav = Path(tmp) / "audio.wav"
            _to_wav(filepath, wav)
            duration = _wav_duration(wav)
            model = self._loaded_model()
            if duration <= SHORT_FORM_MAX_SECS:
                result = model.transcribe(str(wav), word_timestamps=True)
                heads = _short_heads(result)
            else:
                heads = self._longform_by_length(str(wav))
                if heads is None:
                    result = model.transcribe_longform(str(wav), word_timestamps=True, fr_batch_size=self._batch_size)
                    heads = _longform_heads(result)

        segments = words_to_sentences(heads.get("e2e") or heads.get(""), heads.get("raw"))
        return {
            "result": {"segments": segments},
            "detected_language": "ru",
            "model_name": f"gigaam-{self._model_name}",
            "duration_secs": duration,
        }

    def _longform_by_length(self, wav_path: str) -> dict[str, list[_W]] | None:
        """Long-form recognition with the pieces batched by length.

        Same steps as the package's ``transcribe_longform`` (VAD segmentation with its
        defaults, forward, decode, word times shifted by each piece's start), but the
        batches are formed from pieces sorted by length instead of in time order.
        A batch is padded to its longest piece, so time order wastes much of the work
        when short and long pieces alternate, as in a lecture with pauses: measured on a
        20-minute excerpt (2026-12-02, CPU, 2 threads, batch 4), 1780 s of padded audio
        for 1041 s of speech, 126 s of inference; sorted 1068 s and 98 s, with the same
        text in all 206 pieces. Whole engine against ``transcribe_longform`` on the same
        lecture (1.5 CPUs): 12.4 and 11.9 min per audio hour before, 5.8 and 6.5 after,
        identical segments and words. Returns None when the package lacks the internals
        used here, so the caller falls back to ``transcribe_longform``.
        """
        try:
            from gigaam.utils import AudioDataset
            from gigaam.vad_utils import segment_audio_file
        except ImportError:
            return None
        import torch
        from torch.utils.data import DataLoader

        model = self._loaded_model()
        vad_device = torch.device(getattr(model, "_device", self._device))
        segments, bounds = segment_audio_file(wav_path, SAMPLE_RATE, device=vad_device)
        if not segments:
            return {}
        order = sorted(range(len(segments)), key=lambda i: segments[i].shape[-1])
        loader = DataLoader(
            AudioDataset([segments[i] for i in order], tokenizer=None),
            batch_size=self._batch_size,
            shuffle=False,
            collate_fn=AudioDataset.collate,
        )
        pieces: dict[str, list[list[_W] | None]] = {}
        done = 0
        with torch.inference_mode():
            for wav_pad, wav_lens in loader:
                wav_pad = wav_pad.to(device=self._device, dtype=torch.float32)
                wav_lens = wav_lens.to(self._device)
                encoded, encoded_len = model.forward(wav_pad, wav_lens)
                decoded = model._decode(encoded, encoded_len, wav_lens, True)
                heads = decoded if isinstance(decoded, dict) else {"": decoded}
                for name, items in heads.items():
                    slot = pieces.setdefault(name, [None] * len(segments))
                    for k, (_text, words) in enumerate(items):
                        seg = order[done + k]
                        start = bounds[seg][0]
                        slot[seg] = [
                            _W(w.text, round(float(w.start) + start, 3), round(float(w.end) + start, 3))
                            for w in words or []
                        ]
                done += wav_pad.shape[0]
        return {name: [w for piece in slot for w in (piece or [])] for name, slot in pieces.items()}

    def recognize_pcm(self, pcm, word_timestamps: bool = False) -> dict[str, tuple[str, list[_W]]]:
        """Recognise up to 30 s of 16 kHz mono float32 samples held in memory.

        Used by the realtime worker, which must not write audio to disk. It runs the
        same steps as the package's ``transcribe(path)`` (prepare tensor, forward,
        decode) on an array instead of a file. Returns ``{head: (text, words)}`` with
        heads ``e2e`` and ``raw`` for v4 (``""`` for a single-head model).
        """
        import torch

        model = self._loaded_model()
        wav = torch.as_tensor(pcm, dtype=torch.float32).to(self._device).unsqueeze(0)
        length = torch.full([1], wav.shape[-1], device=self._device)
        with torch.inference_mode():
            encoded, encoded_len = model.forward(wav, length)
            decoded = model._decode(encoded, encoded_len, length, word_timestamps)
        heads = decoded if isinstance(decoded, dict) else {"": decoded}
        out: dict[str, tuple[str, list[_W]]] = {}
        for name, items in heads.items():
            text, words = items[0]
            out[name] = (text, [_W(w.text, float(w.start), float(w.end)) for w in (words or [])])
        return out


# ---------------------------------------------------------------------------
# Result mapping (pure; tested without the model)
# ---------------------------------------------------------------------------


def _words_of(result) -> list[_W]:
    return [_W(w.text, float(w.start), float(w.end)) for w in (result.words or [])]


def _short_heads(result) -> dict[str, list[_W]]:
    if isinstance(result, dict):
        return {name: _words_of(r) for name, r in result.items()}
    return {"": _words_of(result)}


def _longform_heads(result) -> dict[str, list[_W]]:
    def flatten(lf) -> list[_W]:
        out: list[_W] = []
        for seg in lf.segments:
            out.extend(_W(w.text, float(w.start), float(w.end)) for w in (seg.words or []))
        return out

    if isinstance(result, dict):
        return {name: flatten(r) for name, r in result.items()}
    return {"": flatten(result)}


def words_to_sentences(words: list[_W] | None, raw_words: list[_W] | None = None) -> list[dict]:
    """Group punctuated words into sentence segments, attaching plain words by time.

    A sentence ends at a word ending in ``.``, ``!``, ``?`` or ``…`` (closing quotes
    allowed), or when it would grow beyond MAX_SENTENCE_SECS. Each plain word goes to
    the sentence whose time span contains its midpoint (or the nearest one before it).
    """
    if not words:
        return []
    groups: list[list[_W]] = []
    current: list[_W] = []
    for w in words:
        if current and w.end - current[0].start > MAX_SENTENCE_SECS:
            groups.append(current)
            current = []
        current.append(w)
        if _SENTENCE_END_RE.search(w.text):
            groups.append(current)
            current = []
    if current:
        groups.append(current)

    raw_by_group: list[list[str]] = [[] for _ in groups]
    if raw_words:
        starts = [g[0].start for g in groups]
        for rw in raw_words:
            mid = (rw.start + rw.end) / 2
            idx = max(0, bisect.bisect_right(starts, mid) - 1)
            raw_by_group[idx].append(rw.text)

    segments = []
    for g, raw in zip(groups, raw_by_group, strict=False):
        segments.append(
            {
                "start": round(g[0].start, 3),
                "end": round(g[-1].end, 3),
                "text": " ".join(w.text for w in g).strip(),
                "text_raw": " ".join(raw).strip() if raw_words is not None else None,
                "words": [{"w": w.text, "start": round(w.start, 3), "end": round(w.end, 3), "conf": None} for w in g],
            }
        )
    return segments


# ---------------------------------------------------------------------------
# Audio helpers
# ---------------------------------------------------------------------------


# Frames per block while the recognition audio is copied into a WAV.
_BLOCK_FRAMES = 1 << 20


def _to_wav(src: Path, dst: Path) -> None:
    """Copy the recognition audio (16 kHz mono, prepared by the media worker) into a
    16-bit WAV for the package. No ffmpeg: an inference worker never starts one."""
    import soundfile

    from specivo_speech.core.errors import UnsupportedInput
    from specivo_speech.engines import recognition_audio

    recognition_audio.require(src)  # FLAC, 16-bit PCM, 16 kHz, mono, before any decoding
    try:
        with soundfile.SoundFile(str(src)) as audio:
            if audio.samplerate != SAMPLE_RATE or audio.channels != 1:
                raise UnsupportedInput("the input is not 16 kHz mono recognition audio")
            with soundfile.SoundFile(str(dst), "w", SAMPLE_RATE, 1, subtype="PCM_16", format="WAV") as out:
                for block in audio.blocks(blocksize=_BLOCK_FRAMES, dtype="int16"):
                    out.write(block)
    except soundfile.LibsndfileError as exc:
        raise UnsupportedInput("the recognition audio could not be read") from exc


_LOADER_USERS = ("gigaam", "gigaam.preprocess", "gigaam.model", "gigaam.vad_utils", "gigaam.utils")


def load_recognition_audio(audio_path: str, sample_rate: int = SAMPLE_RATE):
    """The package's ``load_audio`` without ffmpeg: a float32 tensor of 16 kHz mono
    audio read with soundfile (the WAV ``_to_wav`` wrote from checked recognition
    audio); ``UnsupportedInput`` for anything else, from the header, before decoding."""
    import soundfile
    import torch

    from specivo_speech.core.errors import UnsupportedInput

    try:
        info = soundfile.info(str(audio_path))
        if info.samplerate != sample_rate or info.channels != 1:
            raise UnsupportedInput("the input is not 16 kHz mono recognition audio")
        data, _rate = soundfile.read(str(audio_path), dtype="float32", always_2d=True)
    except (soundfile.LibsndfileError, RuntimeError) as exc:
        raise UnsupportedInput("the recognition audio could not be read") from exc
    return torch.from_numpy(data[:, 0].copy())


def _install_loader() -> None:
    """Point every module of the package that loads audio at ``load_recognition_audio``."""
    import importlib

    for name in _LOADER_USERS:
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue  # not in this version of the package
        if hasattr(module, "load_audio"):
            setattr(module, "load_audio", load_recognition_audio)  # noqa: B010


def _wav_duration(path: Path) -> float:
    import soundfile

    info = soundfile.info(str(path))
    return info.frames / float(info.samplerate)
