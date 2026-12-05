#!/usr/bin/env python3
"""Measure one catalogue model's memory the way the model pool counts it.

Run it once per model (and per device) when adding a catalogue entry, and copy the
result into the entry's ``memory_mb`` and ``decode_mb`` (see docs/development/measuring-model-memory.md).

It loads the model through the real pool and adapter, then decodes real audio, and
prints a JSON report with three figures, all in MB of resident memory (RSS) of this
process:

- ``baseline_mb``: after importing the libraries the adapter uses, before any model;
- ``after_load_mb``: the growth from the baseline once the model is loaded (the
  catalogue's ``memory_mb`` is this plus a margin);
- per input, ``peak_mb`` and ``decode_mb``: the highest RSS seen while decoding and its
  growth over the loaded model (the catalogue's ``decode_mb`` is the largest of these
  plus a margin).

Examples (the models must be installed in MODELS_DIR; ``--seconds`` repeats or cuts the
audio with ffmpeg, in the order given: shortest first, as memory the allocator keeps
after a long input would show in a later short one)::

    MODELS_DIR=/models python scripts/measure_model_memory.py whisper-small \\
        --audio speech.flac --language en --seconds 30 300
    MODELS_DIR=/models python scripts/measure_model_memory.py wav2vec2-base-960h-en \\
        --audio speech.flac --text-file speech.txt --language en --seconds 30 300

Wrap it in ``test-lock`` where the machine is shared: a large model is a heavy run.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import psutil

from specivo_speech.core.settings import load_engine_settings
from specivo_speech.engines import memory
from specivo_speech.engines.pool import Budget, ModelPool
from specivo_speech.engines.threads import apply_torch_threads
from specivo_speech.pipeline.chunking import ChunkPolicy, plan_chunks
from specivo_speech.registry import catalogue
from specivo_speech.stages.types import (
    AudioRef,
    DiarizeOptions,
    RecognizeOptions,
    RecSegment,
    VadOptions,
)

# The libraries each adapter imports when it loads: the baseline process imports them
# too, so the figures are the model's, not the libraries'.
LIBRARIES = {
    "faster-whisper": ["faster_whisper", "ctranslate2"],
    "gigaam": ["torch", "gigaam"],
    "wav2vec2-align": ["torch", "torchaudio", "whisperx"],
    "pyannote": ["torch", "pyannote.audio"],
    "silero-vad": ["faster_whisper", "onnxruntime"],
}
SAMPLE_INTERVAL_SECS = 0.02
MB = 1024 * 1024


class RssSampler:
    """Polls this process's RSS from a thread; ``peak_mb`` is the highest seen."""

    def __init__(self) -> None:
        self._proc = psutil.Process()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.peak = 0

    def _run(self) -> None:
        while not self._stop.is_set():
            self.peak = max(self.peak, self._proc.memory_info().rss)
            time.sleep(SAMPLE_INTERVAL_SECS)

    def __enter__(self) -> RssSampler:
        self.peak = self._proc.memory_info().rss
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()
        self.peak = max(self.peak, self._proc.memory_info().rss)

    @property
    def peak_mb(self) -> float:
        return self.peak / MB


def rss_mb() -> float:
    return psutil.Process().memory_info().rss / MB


class Ctx:
    """A ``StageContext`` for a run outside a job."""

    job_id = "measure"
    deadline = None

    def __init__(self, scratch: Path) -> None:
        self.scratch_dir = scratch

    def report(self, progress: float) -> None:
        pass

    def cancelled(self) -> bool:
        return False

    def check(self) -> None:
        pass


def prepare_audio(source: Path, seconds: int, target: Path) -> AudioRef:
    """16 kHz mono FLAC of exactly ``seconds`` (the source looped when it is shorter)."""
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-stream_loop", "-1", "-i", str(source), "-t", str(seconds)]
        + ["-ac", "1", "-ar", "16000", "-c:a", "flac", str(target)],
        check=True,
    )
    return AudioRef(path=target, duration_ms=seconds * 1000)


def segments_for(audio: AudioRef, text: str, language: str) -> list[RecSegment]:
    """Segments of about 20 s each, the transcript's words spread over them (the text
    repeats when the audio is longer): what a recogniser would hand to an aligner."""
    words = text.split()
    step_ms = 20_000
    per = max(len(words) * step_ms // max(audio.duration_ms, 1), 1)
    out: list[RecSegment] = []
    for i, start in enumerate(range(0, audio.duration_ms, step_ms)):
        picked = [words[(i * per + j) % len(words)] for j in range(per)]
        out.append(
            RecSegment(
                chunk_index=i,
                start_ms=start,
                end_ms=min(start + step_ms, audio.duration_ms),
                text=" ".join(picked),
                language=language,
            )
        )
    return out


def decode(pool: ModelPool, audio: AudioRef, args: argparse.Namespace, ctx: Ctx) -> Any:
    """One realistic pass of the model over ``audio``, through its adapter."""
    model_id = args.model
    entry = pool.catalogue.require(model_id)
    kind = entry.kind
    adapter = pool.adapter(kind, model_id)  # type: ignore[arg-type]
    if kind == "vad":
        return adapter.detect(audio, VadOptions(), ctx=ctx)
    if kind == "diarizer":
        return adapter.diarize(audio, DiarizeOptions(), ctx=ctx)
    if kind == "aligner":
        text = Path(args.text_file).read_text(encoding="utf-8")
        return adapter.align(audio, segments_for(audio, text, args.language), args.language, ctx=ctx)
    # A recogniser gets what the pipeline gives it: chunks cut at the voice activity
    # pauses, no longer than the model's window.
    pool.load("vad", args.vad)
    regions = pool.adapter("vad", args.vad).detect(audio, VadOptions(), ctx=ctx)
    max_ms = int(entry.capability("max_chunk_ms", 30000))
    from specivo_speech.engines import recognition_audio

    def read_span(start: int, end: int) -> Any:
        return recognition_audio.read_pcm(audio.path, start, end)

    policy = ChunkPolicy(max_chunk_ms=max_ms, language=args.language)
    chunks = plan_chunks(regions, audio.duration_ms, policy, read_span)
    return [item for item in adapter.recognize(audio, chunks, RecognizeOptions(), ctx=ctx)]


def measure(args: argparse.Namespace) -> dict[str, Any]:
    cat = catalogue.load(None)
    entry = cat.require(args.model)
    if entry.kind == "aligner" and not args.text_file:
        raise SystemExit("an aligner needs --text-file (the audio's transcript)")
    for module in LIBRARIES.get(entry.adapter, []):
        importlib.import_module(module)
    apply_torch_threads(load_engine_settings().torch_num_threads)  # as the daemon does, before any load
    baseline = rss_mb()
    pool = ModelPool(
        device=args.device,
        compute_type=args.compute_type,
        catalogue=cat,
        models_dir=Path(os.environ["MODELS_DIR"]),
        budget=Budget(),
    )
    started = time.monotonic()
    pool.load(entry.kind, args.model)  # type: ignore[arg-type]
    load_secs = time.monotonic() - started
    with tempfile.TemporaryDirectory() as warm_dir:
        if args.warm_up:
            # A model that memory-maps its weights (safetensors in torch) holds few resident
            # pages until it first runs: touch them, as the first job would.
            warm = prepare_audio(Path(args.audio), args.warm_up, Path(warm_dir) / "warm.flac")
            decode(pool, warm, args, Ctx(Path(warm_dir)))
    memory.trim_process_memory()  # a collection, and malloc_trim on Linux
    after_load = rss_mb()
    engine = load_engine_settings()
    report: dict[str, Any] = {
        "model": args.model,
        "kind": entry.kind,
        "device": args.device,
        "compute_type": args.compute_type,
        "platform": sys.platform,
        "whisper_batch_size": engine.whisper_batch_size,
        "gigaam_batch_size": engine.gigaam_batch_size,
        "torch_num_threads": engine.torch_num_threads,
        "baseline_mb": round(baseline),
        "after_load_mb": round(after_load - baseline),
        "load_secs": round(load_secs, 1),
        "inputs": [],
    }
    with tempfile.TemporaryDirectory() as scratch:
        ctx = Ctx(Path(scratch))
        for seconds in args.seconds:
            audio = prepare_audio(Path(args.audio), seconds, Path(scratch) / f"in{seconds}.flac")
            started = time.monotonic()
            with RssSampler() as sampler:
                decode(pool, audio, args, ctx)
            report["inputs"].append(
                {
                    "audio_secs": seconds,
                    "peak_mb": round(sampler.peak_mb - baseline),
                    "decode_mb": round(sampler.peak_mb - after_load),
                    "secs": round(time.monotonic() - started, 1),
                }
            )
    report["rss_after_decode_mb"] = round(rss_mb() - baseline)
    return report


def parse(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("model", help="catalogue id")
    p.add_argument("--audio", required=True, help="speech to decode (looped or cut to each --seconds)")
    p.add_argument("--seconds", type=int, nargs="+", default=[30, 300], help="input lengths, shortest first")
    p.add_argument("--language", default="en")
    p.add_argument("--text-file", help="the audio's transcript (an aligner is given it as segments)")
    p.add_argument(
        "--warm-up",
        type=int,
        default=0,
        metavar="SECS",
        help="decode this many seconds before measuring the loaded model: for a model that memory-maps its "
        "weights (aligners, pyannote), whose pages become resident when it first runs; not for a recogniser "
        "(it would load the voice activity model into the figure)",
    )
    p.add_argument("--device", default="cpu")
    p.add_argument("--compute-type", default="int8")
    p.add_argument("--vad", default="silero-vad-v6", help="the voice activity model a recogniser's chunks come from")
    return p.parse_args(argv)


def main() -> None:
    # Libraries print to stdout while they import and load; the report goes to the real one.
    report_out, sys.stdout = sys.stdout, sys.stderr
    print(json.dumps(measure(parse()), indent=2), file=report_out)


if __name__ == "__main__":
    main()
