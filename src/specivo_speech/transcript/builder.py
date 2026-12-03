"""Build structured JSON transcripts from raw engine output.

Converts raw engine results (WhisperX, GigaAM) into one JSON schema that
preserves timestamps, confidence scores, word timings and quality metrics.

Format version 2 (current): every segment carries its own ``words`` list
(``{"w", "start", "end", "conf"}``) for files of any length, plus ``text_raw``
and ``speaker``, which are ``null`` when the engine cannot fill them. There is
no top-level ``words`` list. ``to_v1()`` derives the old version 1 shape for
clients that still need it; ``without_words()`` drops word lists.

Also provides json_to_markdown() for generating markdown views on demand.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

SCHEMA_VERSION = 2

# Thai Unicode range for script detection
_THAI_RE = re.compile(r"[\u0E00-\u0E7F]")

# Regex for extracting datetime from filenames like 20260801040304.m4a
_FILENAME_DT_RE = re.compile(r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})")


def parse_recording_datetime(filename: str) -> datetime | None:
    """Extract recording datetime from filename.

    Supports patterns:
        20260801040304.m4a  -> 2026-08-01T04:03:04
        recording_20260801040304_xyz.mp3 -> 2026-08-01T04:03:04

    Returns None if no datetime pattern found.
    """
    m = _FILENAME_DT_RE.search(filename)
    if not m:
        return None
    try:
        return datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
        )
    except ValueError:
        return None


def compute_quality_scores(segments: list[dict]) -> dict[str, float | None]:
    """Derive quality metrics from raw whisperx segments.

    Returns dict with: mean_logprob, mean_no_speech_prob,
    mean_compression_ratio, low_confidence_ratio, high_nospeech_ratio,
    words_per_minute, thai_script_ratio.
    """
    if not segments:
        return {
            "mean_logprob": None,
            "mean_no_speech_prob": None,
            "mean_compression_ratio": None,
            "low_confidence_ratio": None,
            "high_nospeech_ratio": None,
            "words_per_minute": None,
            "thai_script_ratio": None,
        }

    logprobs = [s["avg_logprob"] for s in segments if "avg_logprob" in s]
    no_speech = [s["no_speech_prob"] for s in segments if "no_speech_prob" in s]
    compression = [s["compression_ratio"] for s in segments if "compression_ratio" in s]

    # Collect all words across segments for confidence analysis
    all_words: list[dict] = []
    for seg in segments:
        all_words.extend(seg.get("words", []))

    low_conf = sum(1 for w in all_words if w.get("score", 1.0) < 0.5)
    low_confidence_ratio = low_conf / len(all_words) if all_words else None

    # High no-speech ratio: % of segments with no_speech_prob > 0.6
    high_nospeech = sum(1 for s in no_speech if s > 0.6)
    high_nospeech_ratio = high_nospeech / len(no_speech) if no_speech else None

    # Words per minute from total duration span
    total_text = " ".join(s.get("text", "") for s in segments)
    word_count = len(total_text.split())
    if segments:
        first_start = min(s.get("start", 0) for s in segments)
        last_end = max(s.get("end", 0) for s in segments)
        duration_min = (last_end - first_start) / 60.0
        wpm = word_count / duration_min if duration_min > 0 else None
    else:
        wpm = None

    # Thai script ratio
    thai_chars = len(_THAI_RE.findall(total_text))
    # Count all non-whitespace chars
    non_ws = len(re.sub(r"\s", "", total_text))
    thai_ratio = thai_chars / non_ws if non_ws > 0 else None

    return {
        "mean_logprob": round(sum(logprobs) / len(logprobs), 4) if logprobs else None,
        "mean_no_speech_prob": round(sum(no_speech) / len(no_speech), 4) if no_speech else None,
        "mean_compression_ratio": round(sum(compression) / len(compression), 4) if compression else None,
        "low_confidence_ratio": round(low_confidence_ratio, 4) if low_confidence_ratio is not None else None,
        "high_nospeech_ratio": round(high_nospeech_ratio, 4) if high_nospeech_ratio is not None else None,
        "words_per_minute": round(wpm, 1) if wpm is not None else None,
        "thai_script_ratio": round(thai_ratio, 4) if thai_ratio is not None else None,
    }


def compute_speaker_stats(segments: list[dict]) -> dict[str, Any]:
    """Derive per-speaker statistics from segments.

    Returns dict with:
        count: int
        speakers: {SPEAKER_XX: {duration_secs, word_count, turn_count}}
    """
    speakers: dict[str, dict] = {}
    prev_speaker: str | None = None

    for seg in segments:
        speaker = seg.get("speaker")
        if not speaker:
            continue

        if speaker not in speakers:
            speakers[speaker] = {
                "duration_secs": 0.0,
                "word_count": 0,
                "turn_count": 0,
            }

        start = seg.get("start", 0.0)
        end = seg.get("end", 0.0)
        speakers[speaker]["duration_secs"] += end - start

        text = seg.get("text", "")
        speakers[speaker]["word_count"] += len(text.split())

        if speaker != prev_speaker:
            speakers[speaker]["turn_count"] += 1
        prev_speaker = speaker

    # Round durations
    for stats in speakers.values():
        stats["duration_secs"] = round(stats["duration_secs"], 1)

    return {
        "count": len(speakers),
        "speakers": speakers,
    }


def build_transcript_json(
    raw: dict,
    file_id: str,
    original_name: str,
    queue_name: str | None,
    language: str,
    dual_lang: tuple[str, str] | str | None,
    no_diarize: bool,
    device: str,
    transcribe_secs: float,
    recording_datetime: datetime | str | None = None,
    compute_type: str | None = None,
    model_id: str | None = None,
    diarize_method: str | None = None,
) -> dict:
    """Assemble full transcript JSON from raw whisperx output.

    Parameters
    ----------
    raw : dict
        Output from transcribe_file_raw() or transcribe_file_dual_raw().
        Keys: result, detected_language, model_name, duration_secs.
    file_id : str
        UUID of the file in the database.
    original_name : str
        Original filename.
    queue_name : str | None
        Name of the processing queue.
    language : str
        Requested language code.
    dual_lang : tuple or str or None
        Dual language spec (e.g. ("th", "en") or "th,en") or None.
    no_diarize : bool
        Whether diarization was disabled.
    device : str
        Processing device ("cuda" or "cpu").
    transcribe_secs : float
        Wall-clock seconds for transcription.
    recording_datetime : datetime | str | None
        Recording datetime from upload or filename parsing.
    compute_type : str | None
        Compute type used for whisperx (e.g. "float16", "int8").
    model_id : str | None
        Registry id of the model that produced this transcript.
    diarize_method : str | None
        Diarization method applied ("pyannote" or "none").
    """
    result = raw["result"]
    segments = result.get("segments", [])

    duration_secs = raw["duration_secs"]
    detected_language = raw["detected_language"]
    model_name = raw["model_name"]

    # Normalize dual_lang
    if isinstance(dual_lang, str) and "," in dual_lang:
        dual_lang_tuple: tuple[str, str] | None = tuple(dual_lang.split(",", 1))  # type: ignore[assignment]
    elif isinstance(dual_lang, (list, tuple)):
        dual_lang_tuple = tuple(dual_lang)  # type: ignore[assignment]
    else:
        dual_lang_tuple = None

    # Languages requested
    if dual_lang_tuple:
        languages_requested = list(dual_lang_tuple)
    else:
        languages_requested = [language]

    # Recording datetime
    rec_dt: str | None = None
    if isinstance(recording_datetime, datetime):
        rec_dt = recording_datetime.isoformat()
    elif isinstance(recording_datetime, str) and recording_datetime:
        rec_dt = recording_datetime
    else:
        parsed = parse_recording_datetime(original_name)
        if parsed:
            rec_dt = parsed.isoformat()

    # Build structured segments
    structured_segments = []
    has_alignment = False
    has_diarization = False
    for i, seg in enumerate(segments):
        text = seg.get("text", "").strip()
        text_raw = seg.get("text_raw")
        seg_words = seg.get("words") or []
        structured_seg: dict[str, Any] = {
            "id": i,
            "start": seg.get("start", 0.0),
            "end": seg.get("end", 0.0),
            "text": text,
            "text_raw": text_raw.strip() if isinstance(text_raw, str) else None,
            "speaker": seg.get("speaker") or None,
            "words": [normalize_word(w) for w in seg_words] if seg_words else None,
            "word_count": len(text.split()) if text else 0,
        }
        if seg.get("speaker"):
            has_diarization = True
        structured_seg["language"] = detected_language
        if "avg_logprob" in seg:
            structured_seg["avg_logprob"] = seg["avg_logprob"]
        if "no_speech_prob" in seg:
            structured_seg["no_speech_prob"] = seg["no_speech_prob"]
        if "compression_ratio" in seg:
            structured_seg["compression_ratio"] = seg["compression_ratio"]
        if "temperature" in seg:
            structured_seg["temperature"] = seg["temperature"]
        # Word timings present (WhisperX alignment ran, or the engine has them natively)
        if seg_words:
            has_alignment = True
        structured_segments.append(structured_seg)

    has_punctuation = any(_PUNCT_RE.search(s["text"]) for s in structured_segments)

    # Quality scores
    quality_scores = compute_quality_scores(segments)

    # Speaker stats
    speaker_stats = compute_speaker_stats(segments)

    # Dual lang format for JSON
    dual_lang_str: str | None = None
    if dual_lang_tuple:
        dual_lang_str = f"{dual_lang_tuple[0]},{dual_lang_tuple[1]}"

    # Top-level counts
    total_word_count = sum(s["word_count"] for s in structured_segments)

    return {
        "v": SCHEMA_VERSION,
        "meta": {
            "file_id": file_id,
            "original_name": original_name,
            "queue_name": queue_name,
            "content_source": queue_name,
            "duration_secs": round(duration_secs, 1),
            "transcribe_secs": round(transcribe_secs, 1),
            "recording_datetime": rec_dt,
            "transcribed_at": datetime.now(UTC).isoformat(),
            "model_name": model_name,
            "model_id": model_id,
            "diarize_method": diarize_method,
            "device": device,
            "compute_type": compute_type,
            "detected_language": detected_language,
            "languages_requested": languages_requested,
            "dual_lang": dual_lang_str,
            "no_diarize": no_diarize,
            "aligned": has_alignment,
            "word_timestamps": has_alignment,
            "punctuation": has_punctuation,
            "diarized": has_diarization and not no_diarize,
            "segment_count": len(structured_segments),
            "word_count": total_word_count,
            "quality_scores": quality_scores,
            "speaker_stats": speaker_stats,
        },
        "segments": structured_segments,
    }


# Sentence or clause punctuation in a segment's text (used for meta.punctuation)
_PUNCT_RE = re.compile(r"[.,!?…;:]")


def normalize_word(w: dict) -> dict[str, Any]:
    """Map an engine's word dict to the v2 shape ``{"w", "start", "end", "conf"}``.

    Accepts WhisperX words (``word``, ``score``) and already-normalised words
    (``w``, ``conf``). Times that the engine could not align stay ``None``.
    """
    text = w.get("w", w.get("word", ""))
    conf = w.get("conf", w.get("score"))
    return {
        "w": text.strip() if isinstance(text, str) else "",
        "start": w.get("start"),
        "end": w.get("end"),
        "conf": round(conf, 4) if isinstance(conf, (int, float)) else None,
    }


def without_words(transcript: dict) -> dict:
    """Return a copy of a v2 transcript with the per-segment word lists removed."""
    if transcript.get("v", 1) < 2:
        out = dict(transcript)
        out.pop("words", None)
        return out
    return {
        **transcript,
        "segments": [{k: v for k, v in seg.items() if k != "words"} for seg in transcript.get("segments", [])],
    }


def to_v1(transcript: dict) -> dict:
    """Derive the version 1 shape from a v2 transcript (v1 input is returned as is).

    Version 1 has no per-segment words or text_raw and one top-level ``words`` list
    whose entries carry ``word``, ``start``, ``end``, optional ``score`` and
    ``speaker``, and the ``segment_id`` they belong to. Unlike the old writer this
    keeps words for files of any length.
    """
    if transcript.get("v", 1) < 2:
        return transcript
    segments_v1 = []
    words_v1: list[dict] = []
    for seg in transcript.get("segments", []):
        seg_v1 = {k: v for k, v in seg.items() if k not in ("words", "text_raw")}
        if seg_v1.get("speaker") is None:
            seg_v1.pop("speaker", None)
        segments_v1.append(seg_v1)
        for w in seg.get("words") or []:
            entry: dict[str, Any] = {"word": w.get("w", ""), "start": w.get("start"), "end": w.get("end")}
            if seg.get("speaker"):
                entry["speaker"] = seg["speaker"]
            if w.get("conf") is not None:
                entry["score"] = w["conf"]
            entry["segment_id"] = seg.get("id")
            words_v1.append(entry)
    meta = {k: v for k, v in transcript.get("meta", {}).items() if k not in ("word_timestamps", "punctuation")}
    return {"v": 1, "meta": meta, "segments": segments_v1, "words": words_v1 or None}


def json_to_markdown(transcript_json: dict) -> str:
    """Generate markdown transcript from the JSON schema.

    Produces the same format as the original generate_markdown():
    header with metadata, speaker-grouped or plain text segments, footer.
    """
    meta = transcript_json.get("meta", {})
    segments = transcript_json.get("segments", [])

    original_name = meta.get("original_name", "transcript")
    stem = original_name.rsplit(".", 1)[0] if "." in original_name else original_name
    duration_secs = meta.get("duration_secs", 0)
    duration_str = _format_duration(duration_secs)

    # Language label
    dual_lang = meta.get("dual_lang")
    if dual_lang:
        parts = dual_lang.split(",")
        language = f"{parts[0]}+{parts[1]}" if len(parts) == 2 else dual_lang
    else:
        language = meta.get("detected_language", "auto")

    transcribed_at = meta.get("transcribed_at", "")
    if transcribed_at:
        try:
            dt = datetime.fromisoformat(transcribed_at)
            transcribed_date = dt.strftime("%Y-%m-%d")
        except (ValueError, TypeError):
            transcribed_date = transcribed_at[:10] if len(transcribed_at) >= 10 else transcribed_at
    else:
        transcribed_date = date.today().isoformat()

    model_name = meta.get("model_name", "whisperx")
    has_speakers = meta.get("speaker_stats", {}).get("count", 0) > 0
    no_diarize = meta.get("no_diarize", False)

    lines: list[str] = []
    lines.append(f"# {stem}")
    lines.append("")
    lines.append(
        f"**Source:** {original_name}  |  **Duration:** {duration_str}  |  "
        f"**Transcribed:** {transcribed_date}  |  **Language:** {language}"
    )
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## Transcript")
    lines.append("")

    if has_speakers and not no_diarize:
        lines.extend(_md_segments_with_speakers(segments))
    else:
        lines.extend(_md_segments_plain(segments))

    lines.append("")
    lines.append("---")
    lines.append("")
    footer = f"*Transcribed with {_engine_label(meta)} ({model_name})"
    if has_speakers and not no_diarize:
        footer += " + pyannote speaker diarization"
    if dual_lang:
        parts = dual_lang.split(",")
        if len(parts) == 2:
            footer += f" | dual-language mode: {parts[0]}+{parts[1]}"
    footer += "*"
    lines.append(footer)
    lines.append("")

    return "\n".join(lines)


def _engine_label(meta: dict) -> str:
    model_id = meta.get("model_id") or ""
    return "GigaAM" if model_id.startswith("gigaam") else "whisperx"


def _format_duration(seconds: float) -> str:
    """Format seconds as HH:MM:SS."""
    s = int(seconds)
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def _md_segments_with_speakers(segments: list[dict]) -> list[str]:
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
            if current_texts:
                lines.append(f"[{current_speaker}]")
                lines.append(" ".join(current_texts))
                lines.append("")
            current_speaker = speaker
            current_texts = [text]
        else:
            current_texts.append(text)

    if current_texts:
        lines.append(f"[{current_speaker}]")
        lines.append(" ".join(current_texts))
        lines.append("")

    return lines


def _md_segments_plain(segments: list[dict]) -> list[str]:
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
