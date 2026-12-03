"""Speaker sample selection and extraction.

Selects representative audio clips per detected speaker from the transcript,
then extracts them as MP3 files using ffmpeg.
"""

import logging
import subprocess
import uuid
from pathlib import Path

import psycopg2.extensions

log = logging.getLogger("daemon.samples")

# ---------------------------------------------------------------------------
# Sample selection algorithm
# ---------------------------------------------------------------------------

# Scoring weights
IDEAL_DURATION = 7.0  # preferred clip length in seconds
DURATION_PENALTY_SCALE = 3.0
NOSPEECH_PENALTY = 2.0
LOGPROB_BONUS = 0.5

MIN_SPACING = 30.0  # seconds between selected samples
MAX_SAMPLES = 5
MAX_CLIP_DURATION = 10.0
TRIM_START = 0.1  # trim from clip beginning
MERGE_GAP = 0.5  # max gap to merge consecutive segments
MIN_SEGMENT_DURATION = 1.0


def _score_run(duration: float, avg_no_speech: float, avg_logprob: float) -> float:
    """Score a candidate run.  Higher is better."""
    # Prefer runs close to IDEAL_DURATION
    dur_score = -abs(duration - IDEAL_DURATION) / DURATION_PENALTY_SCALE
    # Penalise high no-speech probability
    nsp_score = -avg_no_speech * NOSPEECH_PENALTY
    # Bonus for confident speech (logprob is negative; closer to 0 = better)
    lp_score = (avg_logprob + 1.0) * LOGPROB_BONUS  # shift so typical -0.3 → +0.35
    return dur_score + nsp_score + lp_score


def _merge_segments(segments: list[dict]) -> list[dict]:
    """Merge consecutive segments with gap < MERGE_GAP into runs."""
    if not segments:
        return []
    runs: list[dict] = []
    cur = {
        "start": segments[0]["start"],
        "end": segments[0]["end"],
        "no_speech_probs": [segments[0].get("no_speech_prob", 0.0)],
        "logprobs": [segments[0].get("avg_logprob", -0.5)],
    }
    for seg in segments[1:]:
        if seg["start"] - cur["end"] < MERGE_GAP:
            cur["end"] = seg["end"]
            cur["no_speech_probs"].append(seg.get("no_speech_prob", 0.0))
            cur["logprobs"].append(seg.get("avg_logprob", -0.5))
        else:
            runs.append(cur)
            cur = {
                "start": seg["start"],
                "end": seg["end"],
                "no_speech_probs": [seg.get("no_speech_prob", 0.0)],
                "logprobs": [seg.get("avg_logprob", -0.5)],
            }
    runs.append(cur)
    return runs


def _select_for_speaker(
    segments: list[dict],
    no_speech_threshold: float = 0.5,
) -> list[tuple[float, float]]:
    """Select up to MAX_SAMPLES non-overlapping time ranges for one speaker."""
    # Filter out low-quality / short segments
    filtered = [
        s
        for s in segments
        if (s["end"] - s["start"]) >= MIN_SEGMENT_DURATION and s.get("no_speech_prob", 0.0) <= no_speech_threshold
    ]
    if not filtered:
        return []

    # Sort by time
    filtered.sort(key=lambda s: s["start"])

    # Merge consecutive segments into runs
    runs = _merge_segments(filtered)

    # Score each run
    scored: list[tuple[float, dict]] = []
    for run in runs:
        dur = run["end"] - run["start"]
        avg_nsp = sum(run["no_speech_probs"]) / len(run["no_speech_probs"])
        avg_lp = sum(run["logprobs"]) / len(run["logprobs"])
        score = _score_run(dur, avg_nsp, avg_lp)
        scored.append((score, run))

    # Sort by score descending
    scored.sort(key=lambda x: x[0], reverse=True)

    # Greedy selection with minimum spacing
    selected: list[tuple[float, float]] = []
    for _score, run in scored:
        if len(selected) >= MAX_SAMPLES:
            break
        start = run["start"]
        end = run["end"]
        # Check spacing against already-selected
        too_close = any(abs(start - s) < MIN_SPACING and abs(end - e) < MIN_SPACING for s, e in selected)
        if too_close:
            continue
        # Trim: cap duration and remove leading silence
        start = start + TRIM_START
        if end - start > MAX_CLIP_DURATION:
            end = start + MAX_CLIP_DURATION
        if end <= start:
            continue
        selected.append((round(start, 3), round(end, 3)))

    return selected


def select_speaker_samples(
    transcript: dict,
) -> dict[str, list[tuple[float, float]]]:
    """Analyse transcript JSON and pick sample time ranges per speaker.

    Returns ``{"SPEAKER_00": [(start, end), ...], ...}``.
    """
    segments = transcript.get("segments", [])
    if not segments:
        return {}

    # Group segments by speaker
    by_speaker: dict[str, list[dict]] = {}
    for seg in segments:
        spk = seg.get("speaker")
        if not spk:
            continue
        by_speaker.setdefault(spk, []).append(seg)

    if not by_speaker:
        return {}

    result: dict[str, list[tuple[float, float]]] = {}
    for speaker, segs in sorted(by_speaker.items()):
        picks = _select_for_speaker(segs, no_speech_threshold=0.5)
        # Relax threshold if too few candidates
        if len(picks) < 3:
            picks = _select_for_speaker(segs, no_speech_threshold=0.7)
        if picks:
            result[speaker] = picks

    return result


# ---------------------------------------------------------------------------
# Audio extraction
# ---------------------------------------------------------------------------


def _extract_mp3(
    source_path: Path,
    output_path: Path,
    start: float,
    end: float,
) -> int:
    """Extract a segment as MP3 using ffmpeg.  Returns file size in bytes."""
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(source_path),
        "-ss",
        f"{start:.3f}",
        "-to",
        f"{end:.3f}",
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        "64k",
        "-ac",
        "1",
        str(output_path),
    ]
    subprocess.run(cmd, capture_output=True, check=True, timeout=30)
    return output_path.stat().st_size


def extract_speaker_samples(
    conn: psycopg2.extensions.connection,
    source_path: Path,
    samples_dir: Path,
    file_id: str,
    sample_ranges: dict[str, list[tuple[float, float]]],
) -> list[dict]:
    """Cut MP3 samples from source, insert DB rows, return metadata list."""
    file_samples_dir = samples_dir / file_id
    file_samples_dir.mkdir(parents=True, exist_ok=True)

    created: list[dict] = []

    for speaker_label, ranges in sorted(sample_ranges.items()):
        for idx, (start, end) in enumerate(ranges):
            filename = f"{speaker_label}_{idx}.mp3"
            output_path = file_samples_dir / filename
            stored = str(output_path)

            try:
                file_size = _extract_mp3(source_path, output_path, start, end)
            except Exception as exc:
                log.warning(
                    "Failed to extract sample %s/%s_%d: %s",
                    file_id,
                    speaker_label,
                    idx,
                    exc,
                )
                continue

            duration = round(end - start, 3)
            sample_id = str(uuid.uuid4())

            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO speaker_samples
                        (id, file_id, speaker_label, sample_index,
                         stored_path, start_sec, end_sec, duration_sec, file_size_bytes)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (sample_id, file_id, speaker_label, idx, stored, start, end, duration, file_size),
                )
            conn.commit()

            created.append(
                {
                    "id": sample_id,
                    "speaker_label": speaker_label,
                    "sample_index": idx,
                    "stored_path": stored,
                    "start_sec": start,
                    "end_sec": end,
                    "duration_sec": duration,
                    "file_size_bytes": file_size,
                }
            )

    log.info(
        "Extracted %d speaker samples for file %s",
        len(created),
        file_id,
    )
    return created
