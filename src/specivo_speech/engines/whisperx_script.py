"""Transcribe local audio/video files to Markdown with whisperx + pyannote speaker diarization.

Universal media transcription: load audio -> transcribe -> align -> diarize -> output .md
Supports individual files, directory scanning, recursive mode, and speaker diarization.
Dual-language mode (--dual-lang) for mixed-language content: transcribes twice and merges
segments by script detection (e.g., Thai script vs Latin for th+en lessons).

Runs on Apple Silicon too: whisperx on CPU (int8), pyannote diarization on MPS.

The batch daemon imports its functions (engines.whisperx_engine, workers.daemon); it can
also be run on its own with ``python -m specivo_speech.engines.whisperx_script``.

PREREQUISITES:
    pip install whisperx soundfile psutil   # psutil optional
    # pyannote.audio + HuggingFace token for diarization
    # ffmpeg/ffprobe must be on PATH

USAGE:
    python -m specivo_speech.engines.whisperx_script recording.mp3 interview.m4a
    python -m specivo_speech.engines.whisperx_script -d /path/to/audio/ -R -l th
    python -m specivo_speech.engines.whisperx_script lecture.mp4 --no-diarize -q turbo
    python -m specivo_speech.engines.whisperx_script -d /path/to/meetings/ -l en -o /output/
    python -m specivo_speech.engines.whisperx_script lesson.mp3 --dual-lang th,en

INPUT MODES:
    File arguments:   whisperx_script recording.mp3 interview.m4a
    Directory scan:   whisperx_script -d /path/to/audio/
    Recursive scan:   whisperx_script -d /path/to/audio/ -R

OPTIONS:
    -d DIR          Scan directory for audio/video files
    -R              Recursive directory scan (requires -d)
    -o DIR          Output directory (default: same directory as source file)
    -l LANG         Language code: th, ru, en, auto (default: auto)
    --dual-lang L1,L2  Dual-language mode: transcribe with L1 and L2, merge by
                    script detection (e.g., --dual-lang th,en). Mutually exclusive
                    with -l. Loads two whisperx models; picks Thai-pass segments
                    when Thai script is detected, English-pass segments otherwise.
    -q QUALITY      Quality preset: best, turbo, medium, small, base (default: best)
    -m MODEL        Whisper model size to pass to whisperx (overrides -q)
    --no-diarize    Skip speaker diarization
    --align-model   Custom alignment model (default: auto-detect or airesearch for Thai)
    -t THREADS      CPU threads for transcription (default: 8)
    -s MIN_GB       Min free disk space in GB before stopping (default: 5)
    --log FILE      JSONL log file for structured events (default: transcribe.log)
    --no-log        Disable JSON logging
    -h              Show help

QUALITY PRESETS (-q):
    best   -> large-v3         highest quality, ~0.5x realtime on M4 Pro CPU
    turbo  -> large-v3-turbo   good quality/speed ratio
    medium -> medium           decent quality, faster
    small  -> small            lightweight
    base   -> base             fastest, lowest quality

SUPPORTED FORMATS:
    Audio: mp3, wav, flac, m4a, ogg, aac, wma, opus, webm
    Video: mp4, mkv, avi, mov

OUTPUT:
    For each file, creates <filename>.md with speaker-labeled transcript.
    Resumable: existing .md files are skipped automatically.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import warnings
from datetime import UTC, date, datetime
from pathlib import Path

# Suppress noisy warnings before importing torch/whisperx
warnings.filterwarnings("ignore")
os.environ["PYTHONWARNINGS"] = "ignore"
# Suppress Lightning/torchcodec upgrade spam
os.environ["TORCHAUDIO_NO_BACKEND_WARNING"] = "1"

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

AUDIO_EXTENSIONS = {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".wma", ".opus", ".webm"}
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov"}
ALL_EXTENSIONS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS

QUALITY_PRESETS: dict[str, str] = {
    "best": "large-v3",
    "turbo": "large-v3-turbo",
    "medium": "medium",
    "small": "small",
    "base": "base",
}

# Language -> wav2vec2 alignment model
ALIGNMENT_MODELS: dict[str, str] = {
    "th": "airesearch/wav2vec2-large-xlsr-53-th",
}

# ANSI colors
RED = "\033[0;31m"
GREEN = "\033[0;32m"
YELLOW = "\033[1;33m"
BLUE = "\033[0;34m"
NC = "\033[0m"


def _print(msg: str = "", **kwargs) -> None:
    """Print with flush=True for real-time output."""
    print(msg, flush=True, **kwargs)


# ---------------------------------------------------------------------------
# JSON logger
# ---------------------------------------------------------------------------


class JsonLogger:
    """Append-only JSONL logger for structured transcription events."""

    def __init__(self, path: Path | None):
        self._path = path
        self._fh = None
        if path:
            self._fh = open(path, "a", encoding="utf-8")

    def log(self, event: str, level: str = "info", **fields) -> None:
        if self._fh is None:
            return
        entry = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S"),
            "event": event,
            "level": level,
            **fields,
        }
        self._fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._fh.flush()

    def close(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None


# ---------------------------------------------------------------------------
# PID lockfile
# ---------------------------------------------------------------------------

_lockfile_path: Path | None = None


def _pid_running(pid: int) -> bool:
    """Check if a PID is still running."""
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_lockfile(workdir: Path) -> None:
    """Create PID lockfile; exit if another instance is running."""
    global _lockfile_path
    lockpath = workdir / "transcribe.pid"

    if lockpath.exists():
        try:
            existing_pid = int(lockpath.read_text().strip())
        except (ValueError, OSError):
            existing_pid = None
        if existing_pid and _pid_running(existing_pid):
            _print(f"{RED}ERROR: Another instance is already running (PID {existing_pid}). Lockfile: {lockpath}{NC}")
            sys.exit(1)
        else:
            _print(f"{YELLOW}WARNING: Stale lockfile found (PID {existing_pid}), removing.{NC}")
            lockpath.unlink(missing_ok=True)

    lockpath.write_text(str(os.getpid()))
    _lockfile_path = lockpath
    atexit.register(_remove_lockfile)

    def _signal_handler(signum, frame):
        _remove_lockfile()
        sys.exit(128 + signum)

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)


def _remove_lockfile() -> None:
    """Remove PID lockfile if it exists."""
    global _lockfile_path
    if _lockfile_path and _lockfile_path.exists():
        _lockfile_path.unlink(missing_ok=True)
        _lockfile_path = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def get_duration_seconds(filepath: Path) -> float:
    """Get media duration in seconds via ffprobe."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(filepath),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        val = result.stdout.strip()
        if val and val != "N/A":
            return float(val)
    except (subprocess.TimeoutExpired, ValueError):
        pass
    return 0.0


def format_duration(seconds: float) -> str:
    """Format seconds as HH:MM:SS."""
    s = int(seconds)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def format_elapsed(seconds: float) -> str:
    """Format elapsed time as human-readable string."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60}s"
    return f"{s // 3600}h {(s % 3600) // 60}m"


def get_free_gb(path: Path) -> float:
    """Get free disk space in GB for the filesystem containing path."""
    usage = shutil.disk_usage(path)
    return usage.free / (1024**3)


def is_video_file(filepath: Path) -> bool:
    """Check if file is a video format requiring audio extraction."""
    return filepath.suffix.lower() in VIDEO_EXTENSIONS


def extract_audio_from_video(video_path: Path, output_wav: Path) -> bool:
    """Extract audio from video file to 16kHz mono WAV via ffmpeg."""
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-i",
                str(video_path),
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(output_wav),
                "-y",
                "-loglevel",
                "error",
            ],
            capture_output=True,
            text=True,
            timeout=600,
            check=True,
        )
        return True
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        _print(f"{RED}    Audio extraction failed: {e}{NC}")
        return False


def log_memory_usage() -> str:
    """Return current memory usage string, or empty if psutil unavailable."""
    try:
        import psutil

        proc = psutil.Process()
        mem = proc.memory_info()
        return f"RSS={mem.rss / (1024**2):.0f}MB"
    except ImportError:
        return ""


# ---------------------------------------------------------------------------
# Model loading (once at startup)
# ---------------------------------------------------------------------------


def load_whisperx_model(
    model_name: str,
    language: str | None,
    threads: int,
    device: str = "cpu",
    compute_type: str = "int8",
) -> object:
    """Load whisperx transcription model."""
    import whisperx

    lang = language if language != "auto" else None
    _print(f"{YELLOW}Loading whisperx model: {model_name} ({device}, {compute_type})...{NC}")
    t0 = time.monotonic()
    model = whisperx.load_model(
        model_name,
        device=device,
        language=lang,
        compute_type=compute_type,
        threads=threads,
    )
    elapsed = time.monotonic() - t0
    _print(f"{GREEN}Transcription model loaded in {format_elapsed(elapsed)}{NC}")
    return model


def load_align_model(
    language: str,
    custom_model: str | None = None,
    device: str = "cpu",
) -> tuple | None:
    """Load whisperx alignment model for a specific language.

    Returns (model, metadata) tuple or None if loading fails.
    """
    import whisperx

    model_name = custom_model
    if model_name is None:
        model_name = ALIGNMENT_MODELS.get(language)
    # For non-Thai languages with no explicit mapping, let whisperx use defaults

    _print(f"{YELLOW}Loading alignment model for '{language}'{f' ({model_name})' if model_name else ''}...{NC}")
    t0 = time.monotonic()
    try:
        kwargs = {"language_code": language, "device": device}
        if model_name:
            kwargs["model_name"] = model_name
        model_a, metadata = whisperx.load_align_model(**kwargs)
        elapsed = time.monotonic() - t0
        _print(f"{GREEN}Alignment model loaded in {format_elapsed(elapsed)}{NC}")
        return model_a, metadata
    except Exception as e:
        _print(f"{YELLOW}WARNING: Could not load alignment model for '{language}': {e}{NC}")
        _print(f"{YELLOW}Continuing without word-level alignment.{NC}")
        return None


def load_diarization_pipeline(hf_token: str | None = None, device: str | None = None) -> object | None:
    """Load pyannote diarization pipeline.

    Returns DiarizationPipeline or None if loading fails.
    Device auto-detection: cuda > mps > cpu (when device is None).
    """
    import torch
    from whisperx.diarize import DiarizationPipeline

    if device is not None:
        dev = torch.device(device)
    elif torch.cuda.is_available():
        dev = torch.device("cuda")
    elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        dev = torch.device("mps")
    else:
        dev = torch.device("cpu")
    device_name = dev.type

    # Resolve HuggingFace token
    token = hf_token
    if token is None:
        from specivo_speech.core.settings import load_engine_settings

        token = load_engine_settings().hf_token
    if token is None:
        # Try reading from huggingface-cli login token file
        hf_token_path = Path.home() / ".cache" / "huggingface" / "token"
        if hf_token_path.exists():
            token = hf_token_path.read_text().strip()

    if not token:
        _print(f"{YELLOW}WARNING: No HuggingFace token found. Diarization requires pyannote model access.{NC}")
        _print(f"{YELLOW}Set HF_TOKEN env var or run: huggingface-cli login{NC}")
        return None

    _print(f"{YELLOW}Loading diarization pipeline ({device_name})...{NC}")
    t0 = time.monotonic()
    try:
        pipeline = DiarizationPipeline(token=token, device=dev)
        elapsed = time.monotonic() - t0
        _print(f"{GREEN}Diarization pipeline loaded in {format_elapsed(elapsed)}{NC}")
        return pipeline
    except Exception as e:
        _print(f"{RED}WARNING: Could not load diarization pipeline: {e}{NC}")
        return None


# ---------------------------------------------------------------------------
# Core pipeline
# ---------------------------------------------------------------------------


def transcribe_file_raw(
    filepath: Path,
    whisper_model: object,
    align_data: tuple | None,
    diarize_pipeline: object | None,
    language: str,
    device: str = "cpu",
) -> dict:
    """Run transcription pipeline on a single file, returning raw whisperx data.

    Returns dict with keys:
        result: whisperx result dict (segments, words, etc.)
        detected_language: str
        model_name: str
        duration_secs: float
    """
    import soundfile as sf
    import whisperx
    from whisperx.diarize import assign_word_speakers

    stem = filepath.stem

    # --- Step 1: Load audio ---
    tmp_wav_path: Path | None = None
    try:
        if is_video_file(filepath):
            _print(f"{YELLOW}    [1/4] Extracting audio from video...{NC}")
            tmp_wav_path = Path(tempfile.mktemp(suffix=".wav", prefix=f"atx_{stem}_"))
            if not extract_audio_from_video(filepath, tmp_wav_path):
                raise RuntimeError("Audio extraction from video failed")
            audio_path = tmp_wav_path
        else:
            audio_path = filepath

        _print(f"{YELLOW}    [{'2' if is_video_file(filepath) else '1'}/4] Loading audio...{NC}")
        audio = whisperx.load_audio(str(audio_path), sr=16000)

        # Save a temp WAV for diarization (it needs a file path)
        if diarize_pipeline is not None and tmp_wav_path is None:
            tmp_wav_path = Path(tempfile.mktemp(suffix=".wav", prefix=f"atx_{stem}_"))
            sf.write(str(tmp_wav_path), audio, 16000)
        elif diarize_pipeline is not None and tmp_wav_path is not None:
            # Video case: tmp_wav_path already exists from extraction
            pass

        # --- Step 2: Transcribe ---
        step = 2
        _print(f"{YELLOW}    [{step}/4] Transcribing (lang={language})...{NC}")
        t0 = time.monotonic()
        result = whisper_model.transcribe(audio, batch_size=16)
        elapsed = time.monotonic() - t0
        _print(f"{GREEN}    Transcribed in {format_elapsed(elapsed)}{NC}")

        detected_language = result.get("language", language)
        if language == "auto" and detected_language:
            _print(f"    Detected language: {detected_language}")

        # --- Step 3: Align ---
        step = 3
        effective_lang = detected_language if detected_language else language
        if effective_lang and effective_lang != "auto":
            # Use pre-loaded align model if language matches, otherwise load on-demand
            if align_data is not None:
                _print(f"{YELLOW}    [{step}/4] Aligning transcript...{NC}")
                t0 = time.monotonic()
                try:
                    model_a, metadata = align_data
                    result = whisperx.align(
                        result["segments"],
                        model_a,
                        metadata,
                        audio,
                        device=device,
                        return_char_alignments=False,
                    )
                    elapsed = time.monotonic() - t0
                    _print(f"{GREEN}    Aligned in {format_elapsed(elapsed)}{NC}")
                except Exception as e:
                    _print(f"{YELLOW}    Alignment failed: {e} — continuing without alignment{NC}")
            else:
                # Try loading alignment model on-demand for detected language
                _print(f"{YELLOW}    [{step}/4] Loading alignment model for '{effective_lang}'...{NC}")
                try:
                    on_demand_align = load_align_model(effective_lang, device=device)
                    if on_demand_align:
                        model_a, metadata = on_demand_align
                        result = whisperx.align(
                            result["segments"],
                            model_a,
                            metadata,
                            audio,
                            device=device,
                            return_char_alignments=False,
                        )
                        _print(f"{GREEN}    Aligned{NC}")
                except Exception as e:
                    _print(f"{YELLOW}    Alignment skipped: {e}{NC}")
        else:
            _print(f"{YELLOW}    [{step}/4] Skipping alignment (language unknown){NC}")

        # --- Step 4: Diarize ---
        step = 4
        if diarize_pipeline is not None:
            wav_for_diarize = str(tmp_wav_path) if tmp_wav_path else str(audio_path)
            _print(f"{YELLOW}    [{step}/4] Diarizing speakers...{NC}")
            t0 = time.monotonic()
            try:
                diarize_segments = diarize_pipeline(wav_for_diarize)
                result = assign_word_speakers(diarize_segments, result)
                elapsed = time.monotonic() - t0
                _print(f"{GREEN}    Diarized in {format_elapsed(elapsed)}{NC}")
            except Exception as e:
                _print(f"{YELLOW}    Diarization failed: {e} — continuing without speakers{NC}")
        else:
            _print(f"{YELLOW}    [{step}/4] Diarization skipped{NC}")

        duration_secs = get_duration_seconds(filepath)
        return {
            "result": result,
            "detected_language": effective_lang if effective_lang != "auto" else "auto",
            "model_name": _get_model_name(whisper_model),
            "duration_secs": duration_secs,
        }

    finally:
        # Clean up temp WAV
        if tmp_wav_path and tmp_wav_path.exists():
            tmp_wav_path.unlink()


def transcribe_file(
    filepath: Path,
    whisper_model: object,
    align_data: tuple | None,
    diarize_pipeline: object | None,
    language: str,
    output_dir: Path | None,
    device: str = "cpu",
) -> Path:
    """Run full transcription pipeline on a single file.

    Returns path to the generated .md file.
    Raises Exception on failure.
    """
    raw = transcribe_file_raw(
        filepath=filepath,
        whisper_model=whisper_model,
        align_data=align_data,
        diarize_pipeline=diarize_pipeline,
        language=language,
        device=device,
    )

    stem = filepath.stem
    out_dir = output_dir if output_dir else filepath.parent
    md_path = out_dir / f"{stem}.md"

    md_content = generate_markdown(
        filename=filepath.name,
        source_path=filepath,
        duration=format_duration(raw["duration_secs"]),
        language=raw["detected_language"],
        segments=raw["result"].get("segments", []),
        has_speakers=diarize_pipeline is not None,
        model_name=raw["model_name"],
    )
    md_path.write_text(md_content, encoding="utf-8")
    _print(f"{GREEN}    Done -> {md_path.name}{NC}")
    return md_path


def transcribe_file_dual_raw(
    filepath: Path,
    model_name: str,
    align_data_lang1: tuple | None,
    align_data_lang2: tuple | None,
    diarize_pipeline: object | None,
    lang1: str,
    lang2: str,
    device: str = "cpu",
    compute_type: str = "float16",
    threads: int = 8,
) -> dict:
    """Run dual-language transcription pipeline, returning raw whisperx data.

    Returns dict with keys:
        result: merged whisperx result dict (segments, words, etc.)
        detected_language: str (e.g. "th")
        model_name: str
        duration_secs: float
        dual_lang: tuple[str, str]
    """
    import gc

    import soundfile as sf
    import torch
    import whisperx
    from whisperx.diarize import assign_word_speakers

    stem = filepath.stem

    tmp_wav_path: Path | None = None
    try:
        # --- Step 1: Load audio ---
        is_video = is_video_file(filepath)
        if is_video:
            _print(f"{YELLOW}    [1/6] Extracting audio from video...{NC}")
            tmp_wav_path = Path(tempfile.mktemp(suffix=".wav", prefix=f"atx_{stem}_"))
            if not extract_audio_from_video(filepath, tmp_wav_path):
                raise RuntimeError("Audio extraction from video failed")
            audio_path = tmp_wav_path
        else:
            audio_path = filepath

        _print(f"{YELLOW}    [{'2' if is_video else '1'}/6] Loading audio...{NC}")
        audio = whisperx.load_audio(str(audio_path), sr=16000)

        # Save a temp WAV for diarization (it needs a file path)
        if diarize_pipeline is not None and tmp_wav_path is None:
            tmp_wav_path = Path(tempfile.mktemp(suffix=".wav", prefix=f"atx_{stem}_"))
            sf.write(str(tmp_wav_path), audio, 16000)

        # --- Step 2: Transcribe pass 1 (lang1) ---
        _print(f"{YELLOW}    [2/6] Transcribing pass 1 (lang={lang1})...{NC}")
        t0 = time.monotonic()
        whisper_model = load_whisperx_model(model_name, lang1, threads, device=device, compute_type=compute_type)
        result_lang1 = whisper_model.transcribe(audio, batch_size=16)
        elapsed = time.monotonic() - t0
        _print(f"{GREEN}    Pass 1 transcribed in {format_elapsed(elapsed)}{NC}")

        # Free VRAM before loading second model
        del whisper_model
        gc.collect()
        if device == "cuda":
            torch.cuda.empty_cache()

        # --- Step 3: Transcribe pass 2 (lang2) ---
        _print(f"{YELLOW}    [3/6] Transcribing pass 2 (lang={lang2})...{NC}")
        t0 = time.monotonic()
        whisper_model = load_whisperx_model(model_name, lang2, threads, device=device, compute_type=compute_type)
        result_lang2 = whisper_model.transcribe(audio, batch_size=16)
        elapsed = time.monotonic() - t0
        _print(f"{GREEN}    Pass 2 transcribed in {format_elapsed(elapsed)}{NC}")

        # Free VRAM — alignment models are much smaller
        _saved_model_name = _get_model_name(whisper_model)
        del whisper_model
        gc.collect()
        if device == "cuda":
            torch.cuda.empty_cache()

        # --- Step 4: Align both passes ---
        _print(f"{YELLOW}    [4/6] Aligning transcripts...{NC}")
        t0 = time.monotonic()

        # Align pass 1
        if align_data_lang1 is not None:
            try:
                model_a1, metadata1 = align_data_lang1
                result_lang1 = whisperx.align(
                    result_lang1["segments"],
                    model_a1,
                    metadata1,
                    audio,
                    device=device,
                    return_char_alignments=False,
                )
            except Exception as e:
                _print(f"{YELLOW}    Alignment for {lang1} failed: {e}{NC}")

        # Align pass 2
        if align_data_lang2 is not None:
            try:
                model_a2, metadata2 = align_data_lang2
                result_lang2 = whisperx.align(
                    result_lang2["segments"],
                    model_a2,
                    metadata2,
                    audio,
                    device=device,
                    return_char_alignments=False,
                )
            except Exception as e:
                _print(f"{YELLOW}    Alignment for {lang2} failed: {e}{NC}")

        elapsed = time.monotonic() - t0
        _print(f"{GREEN}    Aligned in {format_elapsed(elapsed)}{NC}")

        # --- Step 5: Merge segments ---
        _print(f"{YELLOW}    [5/6] Merging dual-language segments...{NC}")
        segments_lang1 = result_lang1.get("segments", [])
        segments_lang2 = result_lang2.get("segments", [])
        merged_segments = merge_dual_lang_segments(segments_lang1, segments_lang2)
        _print(
            f"{GREEN}    Merged: {len(segments_lang1)} ({lang1}) + "
            f"{len(segments_lang2)} ({lang2}) -> {len(merged_segments)} segments{NC}"
        )

        # Build a result dict compatible with diarization
        merged_result = {"segments": merged_segments}

        # --- Step 6: Diarize ---
        if diarize_pipeline is not None:
            wav_for_diarize = str(tmp_wav_path) if tmp_wav_path else str(audio_path)
            _print(f"{YELLOW}    [6/6] Diarizing speakers...{NC}")
            t0 = time.monotonic()
            try:
                diarize_segments = diarize_pipeline(wav_for_diarize)
                merged_result = assign_word_speakers(diarize_segments, merged_result)
                elapsed = time.monotonic() - t0
                _print(f"{GREEN}    Diarized in {format_elapsed(elapsed)}{NC}")
            except Exception as e:
                _print(f"{YELLOW}    Diarization failed: {e} — continuing without speakers{NC}")
        else:
            _print(f"{YELLOW}    [6/6] Diarization skipped{NC}")

        duration_secs = get_duration_seconds(filepath)
        return {
            "result": merged_result,
            "detected_language": lang1,
            "model_name": _saved_model_name,
            "duration_secs": duration_secs,
            "dual_lang": (lang1, lang2),
        }

    finally:
        # Clean up temp WAV
        if tmp_wav_path and tmp_wav_path.exists():
            tmp_wav_path.unlink()


def transcribe_file_dual(
    filepath: Path,
    model_name: str,
    align_data_lang1: tuple | None,
    align_data_lang2: tuple | None,
    diarize_pipeline: object | None,
    lang1: str,
    lang2: str,
    output_dir: Path | None,
    device: str = "cpu",
    compute_type: str = "float16",
    threads: int = 8,
) -> Path:
    """Run dual-language transcription pipeline on a single file.

    Returns path to the generated .md file.
    Raises Exception on failure.
    """
    raw = transcribe_file_dual_raw(
        filepath=filepath,
        model_name=model_name,
        align_data_lang1=align_data_lang1,
        align_data_lang2=align_data_lang2,
        diarize_pipeline=diarize_pipeline,
        lang1=lang1,
        lang2=lang2,
        device=device,
        compute_type=compute_type,
        threads=threads,
    )

    stem = filepath.stem
    out_dir = output_dir if output_dir else filepath.parent
    md_path = out_dir / f"{stem}.md"

    dual_label = f"{lang1}+{lang2}"
    md_content = generate_markdown(
        filename=filepath.name,
        source_path=filepath,
        duration=format_duration(raw["duration_secs"]),
        language=dual_label,
        segments=raw["result"].get("segments", []),
        has_speakers=diarize_pipeline is not None,
        model_name=raw["model_name"],
        dual_lang=(lang1, lang2),
    )
    md_path.write_text(md_content, encoding="utf-8")
    _print(f"{GREEN}    Done -> {md_path.name}{NC}")
    return md_path


def _get_model_name(model: object) -> str:
    """Extract model name string for the footer."""
    # whisperx model doesn't expose name easily; fallback to generic
    return getattr(model, "model_name", "whisperx")


# ---------------------------------------------------------------------------
# Dual-language segment merging
# ---------------------------------------------------------------------------

_THAI_RE = re.compile(r"[\u0E00-\u0E7F]")


def _contains_thai(text: str) -> bool:
    """Return True if text contains any Thai Unicode characters."""
    return bool(_THAI_RE.search(text))


def _segments_overlap(seg_a: dict, seg_b: dict, min_overlap: float = 0.3) -> bool:
    """Check if two segments overlap by at least min_overlap seconds."""
    overlap_start = max(seg_a["start"], seg_b["start"])
    overlap_end = min(seg_a["end"], seg_b["end"])
    overlap = overlap_end - overlap_start
    return overlap >= min_overlap


def merge_dual_lang_segments(
    segments_lang1: list[dict],
    segments_lang2: list[dict],
) -> list[dict]:
    """Merge segments from two transcription passes by language detection.

    For each segment from lang1 (primary, e.g., Thai):
    - If it contains Thai characters, keep it (Thai was correctly transcribed)
    - Otherwise, find overlapping segment(s) from lang2 (e.g., English) and use those

    Returns a merged list of segments sorted by start time.
    """
    merged: list[dict] = []
    # Track which lang2 segments have been used
    used_lang2: set[int] = set()

    for seg1 in segments_lang1:
        text1 = seg1.get("text", "").strip()

        if _contains_thai(text1):
            # Thai text detected: keep the lang1 version
            merged.append(seg1)
        else:
            # No Thai text: find overlapping lang2 segments for clean English
            found_overlap = False
            for j, seg2 in enumerate(segments_lang2):
                if j in used_lang2:
                    continue
                if _segments_overlap(seg1, seg2):
                    text2 = seg2.get("text", "").strip()
                    if text2:
                        # Copy lang2 segment but preserve timing from overlap region
                        merged_seg = dict(seg2)
                        merged.append(merged_seg)
                        used_lang2.add(j)
                        found_overlap = True

            if not found_overlap:
                # No overlapping lang2 segment found: keep lang1 as fallback
                merged.append(seg1)

    # Sort by start time to produce a coherent timeline
    merged.sort(key=lambda s: s.get("start", 0.0))
    return merged


def generate_markdown(
    filename: str,
    source_path: Path,
    duration: str,
    language: str,
    segments: list[dict],
    has_speakers: bool,
    model_name: str,
    dual_lang: tuple[str, str] | None = None,
) -> str:
    """Generate Markdown transcript from whisperx segments."""
    stem = Path(filename).stem
    today = date.today().isoformat()

    lines: list[str] = []
    lines.append(f"# {stem}")
    lines.append("")
    lines.append(
        f"**Source:** {source_path}  |  **Duration:** {duration}  |  "
        f"**Transcribed:** {today}  |  **Language:** {language}"
    )
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## Transcript")
    lines.append("")

    if has_speakers:
        lines.extend(_format_segments_with_speakers(segments))
    else:
        lines.extend(_format_segments_plain(segments))

    lines.append("")
    lines.append("---")
    lines.append("")
    footer = f"*Transcribed with whisperx ({model_name})"
    if has_speakers:
        footer += " + pyannote speaker diarization"
    if dual_lang:
        footer += f" | dual-language mode: {dual_lang[0]}+{dual_lang[1]}"
    footer += "*"
    lines.append(footer)
    lines.append("")

    return "\n".join(lines)


def _format_segments_with_speakers(segments: list[dict]) -> list[str]:
    """Group consecutive segments by speaker and format with labels."""
    lines: list[str] = []
    current_speaker: str | None = None
    current_texts: list[str] = []

    for seg in segments:
        speaker = seg.get("speaker", "UNKNOWN")
        text = seg.get("text", "").strip()
        if not text:
            continue

        if speaker != current_speaker:
            # Flush previous speaker's text
            if current_texts:
                lines.append(f"[{current_speaker}]")
                lines.append(" ".join(current_texts))
                lines.append("")
            current_speaker = speaker
            current_texts = [text]
        else:
            current_texts.append(text)

    # Flush last speaker
    if current_texts:
        lines.append(f"[{current_speaker}]")
        lines.append(" ".join(current_texts))
        lines.append("")

    return lines


def _format_segments_plain(segments: list[dict]) -> list[str]:
    """Format segments as plain text paragraphs without speaker labels."""
    lines: list[str] = []
    paragraph: list[str] = []

    for seg in segments:
        text = seg.get("text", "").strip()
        if not text:
            if paragraph:
                lines.append(" ".join(paragraph))
                lines.append("")
                paragraph = []
            continue
        paragraph.append(text)

    if paragraph:
        lines.append(" ".join(paragraph))
        lines.append("")

    return lines


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------


def collect_files(
    file_args: list[str],
    scan_dir: str | None,
    recursive: bool,
) -> list[Path]:
    """Build sorted list of files to process."""
    files: list[Path] = []

    if scan_dir:
        d = Path(scan_dir).resolve()
        if not d.is_dir():
            _print(f"{RED}ERROR: Directory not found: {d}{NC}")
            sys.exit(1)
        pattern = "**/*" if recursive else "*"
        for p in sorted(d.glob(pattern)):
            if p.is_file() and p.suffix.lower() in ALL_EXTENSIONS:
                files.append(p)
    elif file_args:
        for f in file_args:
            p = Path(f).resolve()
            if not p.is_file():
                _print(f"{RED}ERROR: File not found: {p}{NC}")
                sys.exit(1)
            files.append(p)
    else:
        _print(f"{RED}ERROR: No input files. Provide file arguments or use -d DIR.{NC}")
        sys.exit(1)

    return files


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Transcribe audio/video files to Markdown with whisperx + pyannote diarization.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  %(prog)s recording.mp3 interview.m4a
  %(prog)s -d /path/to/audio/ -R -l th
  %(prog)s lecture.mp4 --no-diarize -q turbo
  %(prog)s -d /path/to/meetings/ -l en -o /output/
""",
    )
    parser.add_argument("files", nargs="*", help="Audio/video files to transcribe")
    parser.add_argument("-d", "--dir", dest="scan_dir", help="Scan directory for audio/video files")
    parser.add_argument("-R", "--recursive", action="store_true", help="Recursive directory scan (requires -d)")
    parser.add_argument("-o", "--output", dest="output_dir", help="Output directory (default: same as source)")
    lang_group = parser.add_mutually_exclusive_group()
    lang_group.add_argument("-l", "--lang", default="auto", help="Language code: th, ru, en, auto (default: auto)")
    lang_group.add_argument(
        "--dual-lang",
        dest="dual_lang",
        metavar="LANG1,LANG2",
        help="Dual-language mode: transcribe twice and merge (e.g., th,en)",
    )
    parser.add_argument(
        "-q", "--quality", default="best", choices=QUALITY_PRESETS.keys(), help="Quality preset (default: best)"
    )
    parser.add_argument("-m", "--model", dest="model_name", help="Whisper model name (overrides -q)")
    parser.add_argument("--no-diarize", action="store_true", help="Skip speaker diarization")
    parser.add_argument("--align-model", help="Custom alignment model name")
    parser.add_argument("-t", "--threads", type=int, default=8, help="CPU threads for transcription (default: 8)")
    parser.add_argument(
        "-s", "--min-space", type=float, default=5.0, help="Min free disk space in GB before stopping (default: 5)"
    )
    parser.add_argument(
        "--device", default="auto", choices=["auto", "cpu", "cuda", "mps"], help="Compute device (default: auto-detect)"
    )
    parser.add_argument(
        "--log", dest="log_file", default="transcribe.log", help="JSONL log file path (default: transcribe.log in CWD)"
    )
    parser.add_argument("--no-log", action="store_true", help="Disable JSON logging")
    parser.add_argument(
        "--batch-limit",
        type=int,
        default=0,
        metavar="N",
        help="Stop after N successful transcriptions (0=unlimited). "
        "Use with a wrapper script to restart the process and free VRAM.",
    )

    args = parser.parse_args()

    if args.recursive and not args.scan_dir:
        parser.error("-R requires -d DIR")

    if not args.files and not args.scan_dir:
        parser.error("Provide file arguments or use -d DIR")

    # Validate --dual-lang format
    if args.dual_lang:
        parts = args.dual_lang.split(",")
        if len(parts) != 2 or not all(p.strip() for p in parts):
            parser.error("--dual-lang requires exactly two language codes separated by comma (e.g., th,en)")
        args.dual_lang_pair = (parts[0].strip(), parts[1].strip())
    else:
        args.dual_lang_pair = None

    return args


def main() -> None:
    """Main entry point."""
    args = parse_args()

    # Acquire PID lockfile (single-instance guard)
    acquire_lockfile(Path.cwd())

    # Initialize JSON logger
    log_path = None if args.no_log else Path(args.log_file)
    jlog = JsonLogger(log_path)

    # Resolve model name
    model_name = args.model_name if args.model_name else QUALITY_PRESETS[args.quality]

    # Resolve device
    device = args.device
    if device == "auto":
        import torch

        if torch.cuda.is_available():
            device = "cuda"
        elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            device = "mps"
        else:
            device = "cpu"

    # Device-specific settings
    if device == "cuda":
        transcribe_device = "cuda"
        compute_type = "float16"
    elif device == "mps":
        transcribe_device = "cpu"  # whisperx transcription unstable on MPS
        compute_type = "int8"
    else:
        transcribe_device = "cpu"
        compute_type = "int8"

    # Alignment runs on same device as transcription
    align_device = transcribe_device
    # Diarization works on cuda and mps natively
    diarize_device = device if device in ("cuda", "mps") else "cpu"

    # Validate output directory
    output_dir: Path | None = None
    if args.output_dir:
        output_dir = Path(args.output_dir).resolve()
        if not output_dir.is_dir():
            _print(f"{RED}ERROR: Output directory does not exist: {output_dir}{NC}")
            sys.exit(1)

    # Collect files
    files = collect_files(args.files, args.scan_dir, args.recursive)
    if not files:
        _print(f"{YELLOW}No audio/video files found.{NC}")
        sys.exit(0)

    total = len(files)
    dual_lang_pair = args.dual_lang_pair  # None or (lang1, lang2)
    language = args.lang  # used in single-lang mode

    # Print header
    lang_display = f"{dual_lang_pair[0]}+{dual_lang_pair[1]} (dual)" if dual_lang_pair else language
    _print(f"{BLUE}=== Audio/Video Transcription Pipeline ==={NC}")
    _print(f"Files:        {total}")
    _print(f"Model:        {model_name}")
    _print(f"Language:     {lang_display}")
    _print(f"Threads:      {args.threads}")
    _print(f"Device:       {device} (transcribe={transcribe_device}, diarize={diarize_device})")
    _print(f"Diarization:  {'off' if args.no_diarize else 'on'}")
    _print(f"Output:       {output_dir or 'same as source'}")
    _print(f"Min space:    {args.min_space}GB")
    mem = log_memory_usage()
    if mem:
        _print(f"Memory:       {mem}")
    _print()

    jlog.log(
        "session_start",
        total_files=total,
        model=model_name,
        language=lang_display,
        device=device,
        diarization=not args.no_diarize,
    )

    # --- Load models once ---
    _print(f"{BLUE}--- Loading models ---{NC}")
    t_models_start = time.monotonic()

    # Dual-lang mode: only pre-load alignment models (small); whisperx model loaded per-pass
    align_data_lang1: tuple | None = None
    align_data_lang2: tuple | None = None

    if dual_lang_pair:
        lang1, lang2 = dual_lang_pair
        _print(f"{BLUE}Dual-language mode: pre-loading alignment models for {lang1} and {lang2}{NC}")
        _print(f"{BLUE}(Whisperx model will be loaded per-pass to conserve VRAM){NC}")

        align_data_lang1 = load_align_model(lang1, custom_model=args.align_model, device=align_device)
        align_data_lang2 = load_align_model(lang2, device=align_device)

    # Single-lang mode: load one whisperx model + one alignment model
    whisper_model = None
    align_data: tuple | None = None

    if not dual_lang_pair:
        whisper_model = load_whisperx_model(
            model_name,
            language,
            args.threads,
            device=transcribe_device,
            compute_type=compute_type,
        )
        if language != "auto":
            align_data = load_align_model(language, custom_model=args.align_model, device=align_device)

    # Load diarization pipeline (shared by both modes)
    diarize_pipeline = None
    if not args.no_diarize:
        diarize_pipeline = load_diarization_pipeline(device=diarize_device)
        if diarize_pipeline is None:
            _print(f"{YELLOW}Continuing without diarization.{NC}")

    t_models = time.monotonic() - t_models_start
    _print(f"{GREEN}All models loaded in {format_elapsed(t_models)}{NC}")
    _print()

    jlog.log("models_loaded", elapsed_s=round(t_models, 1), model_name=model_name)

    # --- Process files ---
    success = 0
    failed = 0
    skipped = 0
    total_audio_secs = 0.0
    processed_audio_secs = 0.0
    t_pipeline_start = time.monotonic()

    for idx, filepath in enumerate(files, 1):
        out_dir = output_dir if output_dir else filepath.parent

        # Check disk space
        free_gb = get_free_gb(out_dir)
        if free_gb < args.min_space:
            _print(f"{RED}!!! LOW DISK SPACE: {free_gb:.1f}GB free (min: {args.min_space}GB). Stopping.{NC}")
            _print("Clear space and re-run.")
            jlog.log("low_disk", level="error", free_gb=round(free_gb, 1), min_gb=args.min_space)
            break

        # Duration for progress info
        duration_secs = get_duration_seconds(filepath)
        total_audio_secs += duration_secs
        dur_str = format_duration(duration_secs)

        _print(f"{BLUE}--- [{idx}/{total}] {filepath.name} --- {dur_str} --- free: {free_gb:.1f}GB ---{NC}")

        # Check if output exists (resumable)
        md_path = out_dir / f"{filepath.stem}.md"
        if md_path.exists():
            _print(f"{GREEN}    SKIP (output exists){NC}")
            skipped += 1
            jlog.log("file_skip", file=filepath.name, index=idx, total=total)
            _print()
            continue

        jlog.log(
            "file_start",
            file=filepath.name,
            index=idx,
            total=total,
            duration_s=round(duration_secs, 1),
            free_gb=round(free_gb, 1),
        )

        # ETA estimation
        if success > 0:
            elapsed_so_far = time.monotonic() - t_pipeline_start
            avg_per_file = elapsed_so_far / success
            remaining = (total - idx) * avg_per_file
            _print(f"    ETA: ~{format_elapsed(remaining)} remaining")

        # Process file
        t_file_start = time.monotonic()
        try:
            if dual_lang_pair:
                transcribe_file_dual(
                    filepath=filepath,
                    model_name=model_name,
                    align_data_lang1=align_data_lang1,
                    align_data_lang2=align_data_lang2,
                    diarize_pipeline=diarize_pipeline,
                    lang1=dual_lang_pair[0],
                    lang2=dual_lang_pair[1],
                    output_dir=output_dir,
                    device=transcribe_device,
                    compute_type=compute_type,
                    threads=args.threads,
                )
            else:
                transcribe_file(
                    filepath=filepath,
                    whisper_model=whisper_model,
                    align_data=align_data,
                    diarize_pipeline=diarize_pipeline,
                    language=language,
                    output_dir=output_dir,
                    device=align_device,
                )
            file_elapsed = time.monotonic() - t_file_start
            _print(f"{GREEN}    Total: {format_elapsed(file_elapsed)}{NC}")
            success += 1
            processed_audio_secs += duration_secs
            jlog.log(
                "file_complete",
                file=filepath.name,
                index=idx,
                total=total,
                elapsed_s=round(file_elapsed, 1),
                output=f"{filepath.stem}.md",
            )
        except Exception as e:
            file_elapsed = time.monotonic() - t_file_start
            _print(f"{RED}    FAILED ({format_elapsed(file_elapsed)}): {e}{NC}")
            failed += 1
            jlog.log("file_error", level="error", file=filepath.name, index=idx, total=total, error=str(e))

        # Emit SUMMARY after every file
        pipeline_elapsed = time.monotonic() - t_pipeline_start
        remaining_count = total - success - failed - skipped
        speed_x = round(processed_audio_secs / pipeline_elapsed, 1) if pipeline_elapsed > 0 else 0
        eta_s = round(remaining_count * (pipeline_elapsed / max(success, 1))) if success > 0 else 0
        cur_free = get_free_gb(out_dir)
        jlog.log(
            "SUMMARY",
            success=success,
            failed=failed,
            skipped=skipped,
            remaining=remaining_count,
            total=total,
            elapsed_s=round(pipeline_elapsed, 1),
            audio_s=round(processed_audio_secs, 1),
            speed_x=speed_x,
            eta_s=eta_s,
            free_gb=round(cur_free, 1),
        )

        mem = log_memory_usage()
        if mem:
            _print(f"    {mem}")
        _print()

        # Batch limit: exit after N successes so wrapper can restart and free VRAM
        if args.batch_limit > 0 and success >= args.batch_limit:
            _print(f"{YELLOW}Batch limit reached ({args.batch_limit} successes). Exiting for restart.{NC}")
            jlog.log("batch_limit", limit=args.batch_limit, success=success)
            break

    # --- Summary ---
    total_elapsed = time.monotonic() - t_pipeline_start
    _print(f"{BLUE}=== Pipeline Complete ==={NC}")
    _print(f"Success: {success} | Failed: {failed} | Skipped: {skipped}")
    _print(f"Total audio: {format_duration(total_audio_secs)}")
    _print(f"Total time:  {format_elapsed(total_elapsed)} (models: {format_elapsed(t_models)})")
    speed_x = 0.0
    if total_audio_secs > 0 and total_elapsed > 0:
        speed_x = total_audio_secs / total_elapsed
        _print(f"Speed:       {speed_x:.1f}x realtime")
    _print(f"Free space:  {get_free_gb(Path.cwd()):.1f}GB")

    jlog.log(
        "session_end",
        success=success,
        failed=failed,
        skipped=skipped,
        total_audio_s=round(total_audio_secs, 1),
        total_elapsed_s=round(total_elapsed, 1),
        speed_x=round(speed_x, 1),
    )
    jlog.close()


if __name__ == "__main__":
    main()
