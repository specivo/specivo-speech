"""Worker loop: poll DB for pending files, process them, write results back."""

import json
import logging
import os
import threading
import time
from pathlib import Path

import psycopg2
import psycopg2.extensions
import psycopg2.extras

from specivo_speech.core.errors import PermanentFileError, SourceMissing
from specivo_speech.core.settings import load_daemon_settings, load_engine_settings
from specivo_speech.queue import claims
from specivo_speech.registry import model_registry as reg
from specivo_speech.store import db

log = logging.getLogger("daemon.worker")

# ---------------------------------------------------------------------------
# SQL constants
# ---------------------------------------------------------------------------

# Next pending file that belongs to an active queue whose chain dependency (if
# any) has already completed, and whose retry time (if any) has come. A completed
# queue counts as active: "completed" only means nothing was left to do, and a
# client may add files to it later (the API reopens it then; this catches a file
# that slipped in while the daemon was closing the queue). Paused queues wait. FOR UPDATE
# SKIP LOCKED plus the claim update in the same transaction (claims.claim_next)
# prevent double-processing when several daemons share one database.
NEXT_FILE_SQL = """
SELECT
    f.id,
    f.stored_path,
    f.original_name,
    f.queue_id,
    f.language    AS f_language,
    f.quality     AS f_quality,
    f.no_diarize  AS f_no_diarize,
    f.dual_lang   AS f_dual_lang,
    q.language    AS q_language,
    q.quality     AS q_quality,
    q.no_diarize  AS q_no_diarize,
    q.dual_lang   AS q_dual_lang,
    f.model          AS f_model,
    f.diarize_method AS f_diarize_method,
    q.model          AS q_model,
    q.diarize_method AS q_diarize_method,
    q.post_action AS q_post_action
FROM files f
JOIN queues q ON f.queue_id = q.id
WHERE f.status = 'pending'
  AND (f.next_attempt_at IS NULL OR f.next_attempt_at <= NOW())
  AND q.status IN ('active', 'completed')
  AND (
      q.chain_after_id IS NULL
      OR EXISTS (
          SELECT 1 FROM queues cq
          WHERE cq.id = q.chain_after_id
            AND cq.status = 'completed'
      )
  )
ORDER BY q.priority ASC, f.position ASC
LIMIT 1
FOR UPDATE OF f SKIP LOCKED
"""

QUEUE_COMPLETE_CHECK_SQL = """
SELECT COUNT(*) AS remaining
FROM files
WHERE queue_id = %s
  AND status NOT IN ('completed', 'failed')
"""

LOG_RETENTION_SQL = """
DELETE FROM logs
WHERE created_at < NOW() - (
    (SELECT value FROM settings WHERE key = 'log_retention_days')::int
    * INTERVAL '1 day'
)
"""


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


def _log_event(
    conn: psycopg2.extensions.connection,
    event: str,
    level: str = "info",
    file_id: str | None = None,
    queue_id: str | None = None,
    data: dict | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO logs (file_id, queue_id, event, level, data)
            VALUES (%s, %s, %s, %s::log_level, %s)
            """,
            (
                file_id,
                queue_id,
                event,
                level,
                json.dumps(data) if data else None,
            ),
        )
    conn.commit()


def _set_file_status(
    conn: psycopg2.extensions.connection,
    file_id: str,
    status: str,
    **extra_fields,
) -> None:
    """Update files.status and any additional columns in a single query.

    Timestamp columns (started_at, completed_at) accept either a datetime
    object or the sentinel string "NOW()" which is injected as a SQL literal.
    """
    # Columns where we allow the "NOW()" sentinel (inserted as SQL literal,
    # not as a parameterised value, to avoid type mismatch).
    TIMESTAMP_COLS = {"started_at", "completed_at"}

    sets = ["status = %s::file_status", "updated_at = NOW()"]
    values: list = [status]

    allowed = {
        "error_message",
        "retry_count",
        "transcript_path",
        "duration_secs",
        "transcribe_secs",
        "started_at",
        "completed_at",
    }
    for col, val in extra_fields.items():
        if col not in allowed:
            raise ValueError(f"Unknown file column: {col!r}")
        if col in TIMESTAMP_COLS and val == "NOW()":
            sets.append(f"{col} = NOW()")
            # no value appended — this is a SQL literal
        else:
            sets.append(f"{col} = %s")
            values.append(val)

    if status == "completed":
        # Errors and claims of earlier attempts are history (kept in the logs table),
        # not the state of a finished file.
        sets += ["error_message = NULL", "next_attempt_at = NULL", "claimed_by = NULL", "heartbeat_at = NULL"]

    values.append(file_id)
    sql = f"UPDATE files SET {', '.join(sets)} WHERE id = %s"
    with conn.cursor() as cur:
        cur.execute(sql, values)
    conn.commit()


def _update_setting(conn: psycopg2.extensions.connection, key: str, value: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE settings SET value = %s, updated_at = NOW() WHERE key = %s",
            (value, key),
        )
    conn.commit()


def _get_setting(conn: psycopg2.extensions.connection, key: str) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT value FROM settings WHERE key = %s", (key,))
        row = cur.fetchone()
    return row["value"] if row else None


# ---------------------------------------------------------------------------
# Parameter resolution helpers
# ---------------------------------------------------------------------------


def _resolve_language(
    conn: psycopg2.extensions.connection,
    f_language: str | None,
    q_language: str | None,
) -> str:
    """Return effective language: file → queue → settings.default_language → 'auto'."""
    if f_language:
        return f_language
    if q_language:
        return q_language
    return _get_setting(conn, "default_language") or "auto"


def _resolve_quality(
    conn: psycopg2.extensions.connection,
    f_quality: str | None,
    q_quality: str | None,
) -> str:
    """Return effective quality: file → queue → settings.default_quality → 'best'."""
    if f_quality:
        return f_quality
    if q_quality:
        return q_quality
    return _get_setting(conn, "default_quality") or "best"


def _resolve_no_diarize(
    f_no_diarize: bool | None,
    q_no_diarize: bool | None,
) -> bool:
    """Return effective no_diarize: file → queue → False."""
    if f_no_diarize is not None:
        return f_no_diarize
    if q_no_diarize is not None:
        return q_no_diarize
    return False


def _resolve_dual_lang(
    f_dual_lang: str | None,
    q_dual_lang: str | None,
) -> str | None:
    """Return effective dual_lang spec (e.g. 'th,en') or None for single-lang mode."""
    return f_dual_lang or q_dual_lang or None


def _resolve_model_ids(
    f_model: str | None,
    q_model: str | None,
    f_quality: str | None,
    q_quality: str | None,
    default_model: str | None,
) -> str:
    """Effective model id: file model → queue model → quality alias → default.

    Pure helper (no DB) so it is directly unit-testable.
    """
    if f_model:
        return f_model
    if q_model:
        return q_model
    alias = reg.quality_to_model_id(f_quality) or reg.quality_to_model_id(q_quality)
    if alias:
        return alias
    return default_model or reg.DEFAULT_MODEL_ID


def _resolve_model(
    conn: psycopg2.extensions.connection,
    f_model: str | None,
    q_model: str | None,
    f_quality: str | None,
    q_quality: str | None,
) -> str:
    """Resolve the effective model id, reading the settings default from the DB."""
    default_model = _get_setting(conn, "default_model") or reg.DEFAULT_MODEL_ID
    return _resolve_model_ids(f_model, q_model, f_quality, q_quality, default_model)


def _resolve_diarize_method(
    f_dm: str | None,
    q_dm: str | None,
    no_diarize: bool,
    spec: reg.ModelSpec,
) -> str:
    """Effective diarization method: explicit (file→queue) → derived from
    no_diarize → 'pyannote'; coerced to 'none' if the model can't do it."""
    method = f_dm or q_dm
    if method is None:
        method = "none" if no_diarize else "pyannote"
    if method not in spec.diarization:
        method = "none"
    return method


# ---------------------------------------------------------------------------
# Queue completion and post-actions
# ---------------------------------------------------------------------------


def _check_queue_complete(
    conn: psycopg2.extensions.connection,
    queue_id: str,
) -> bool:
    """Return True if no files in the queue remain in a non-terminal state."""
    with conn.cursor() as cur:
        cur.execute(QUEUE_COMPLETE_CHECK_SQL, (queue_id,))
        row = cur.fetchone()
    return (row["remaining"] == 0) if row else False


def _mark_queue_completed(
    conn: psycopg2.extensions.connection,
    queue_id: str,
    post_action: str,
) -> bool:
    """Mark the queue completed unless a file is still to do. Returns True when marked.

    The check and the update are one statement, so a file added since the caller's
    check keeps the queue open.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE queues
            SET status = 'completed'::queue_status, completed_at = NOW(), updated_at = NOW()
            WHERE id = %s AND status = 'active'
              AND NOT EXISTS (SELECT 1 FROM files
                              WHERE queue_id = %s AND status NOT IN ('completed', 'failed'))
            """,
            (queue_id, queue_id),
        )
        marked = cur.rowcount == 1
    conn.commit()
    if not marked:
        return False
    _log_event(conn, "queue_complete", queue_id=queue_id, data={"post_action": post_action})
    log.info("Queue %s marked completed (post_action=%s)", queue_id, post_action)
    return True


def machine_control_enabled() -> bool:
    """MACHINE_CONTROL_ENABLED (default true): may this daemon power off its host?

    Right on a rented GPU VM that should stop costing money when its queue is done;
    wrong on a shared server, where the CPU profile turns it off. Read on every use so
    a test (or an operator restarting with a new environment) sees the current value.
    """
    return load_daemon_settings().machine_control_enabled


def _shutdown_host(delay_secs: int) -> None:
    """Schedule a power-off of the host through shutdown(8), in whole minutes."""
    delay_min = max(1, delay_secs // 60)
    os.system(f"shutdown -h +{delay_min}")


def _execute_post_action(
    conn: psycopg2.extensions.connection,
    queue_id: str,
    post_action: str,
) -> bool:
    """Run the queue's post-action. Returns True when a host shutdown was scheduled."""
    if post_action == "none":
        return False

    if post_action in ("shutdown", "shutdown_delete") and not machine_control_enabled():
        log.warning("Post-action %s of queue %s ignored: MACHINE_CONTROL_ENABLED is false", post_action, queue_id)
        _log_event(
            conn,
            "post_action_ignored",
            level="warning",
            queue_id=queue_id,
            data={"action": post_action, "reason": "machine control disabled"},
        )
        return False

    shutdown_delay = int(_get_setting(conn, "shutdown_delay_secs") or "60")
    _log_event(
        conn,
        "post_action",
        queue_id=queue_id,
        data={"action": post_action, "delay_secs": shutdown_delay},
    )

    if post_action in ("shutdown", "shutdown_delete"):
        _update_setting(conn, "daemon_status", "shutting_down")
        log.info("Post-action: %s — scheduling shutdown in %ds", post_action, shutdown_delay)
        _shutdown_host(shutdown_delay)
        return True
    return False


def _complete_queue_if_done(
    conn: psycopg2.extensions.connection,
    queue_id: str,
    post_action: str | None = None,
) -> bool:
    """Mark the queue completed when no file is left to do; run its post-action.

    A file waiting for a retry is ``pending``, so it keeps its queue open. Returns
    True when the post-action scheduled a host shutdown.
    """
    if not _check_queue_complete(conn, queue_id):
        return False
    if post_action is None:
        with conn.cursor() as cur:
            cur.execute("SELECT post_action::text AS post_action FROM queues WHERE id = %s", (queue_id,))
            row = cur.fetchone()
        conn.commit()
        if row is None:
            return False
        post_action = row["post_action"]
    if not _mark_queue_completed(conn, queue_id, post_action):
        return False
    return _execute_post_action(conn, queue_id, post_action)


# ---------------------------------------------------------------------------
# Segment ingestion
# ---------------------------------------------------------------------------


def _ingest_segments(
    conn: psycopg2.extensions.connection,
    file_id: str,
    transcript: dict,
) -> int:
    """Insert transcript segments into the segments table. Returns count."""
    segments = transcript.get("segments", [])
    if not segments:
        return 0

    meta = transcript.get("meta", {})
    detected_language = meta.get("detected_language")

    rows = []
    for seg in segments:
        position = seg.get("id", 0)
        text = seg.get("text", "").strip()
        rows.append(
            (
                file_id,
                position,
                seg.get("start", 0.0),
                seg.get("end", 0.0),
                text,
                seg.get("word_count", len(text.split()) if text else 0),
                seg.get("language", detected_language),
                seg.get("speaker"),
                seg.get("avg_logprob"),
                seg.get("no_speech_prob"),
                seg.get("compression_ratio"),
                seg.get("text_raw"),
                psycopg2.extras.Json(seg["words"]) if seg.get("words") else None,
            )
        )

    # execute_values sends one INSERT per 100 rows: keep them in one transaction.
    with db.transaction(conn), conn.cursor() as cur:
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO segments
                (file_id, position, start_sec, end_sec, text, word_count,
                 language, speaker, avg_logprob, no_speech_prob, compression_ratio,
                 text_raw, words)
            VALUES %s
            ON CONFLICT (file_id, position) DO UPDATE SET
                start_sec = EXCLUDED.start_sec,
                end_sec = EXCLUDED.end_sec,
                text = EXCLUDED.text,
                word_count = EXCLUDED.word_count,
                speaker = EXCLUDED.speaker,
                text_raw = EXCLUDED.text_raw,
                words = EXCLUDED.words,
                updated_at = NOW()
            """,
            rows,
            template="(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        )
    return len(rows)


# ---------------------------------------------------------------------------
# File cleanup
# ---------------------------------------------------------------------------


def _cleanup_uploaded_file(
    conn: psycopg2.extensions.connection,
    filepath: Path,
    file_id: str,
) -> None:
    """Delete the uploaded media file if delete_source_after_complete setting is true."""
    delete_source = (_get_setting(conn, "delete_source_after_complete") or "true").lower() == "true"
    if not delete_source:
        return
    try:
        if filepath.exists():
            filepath.unlink()
            log.info("Deleted uploaded file: %s (file_id=%s)", filepath.name, file_id)
    except OSError as exc:
        log.warning("Could not delete uploaded file %s: %s", filepath, exc)


# ---------------------------------------------------------------------------
# Single-file processing
# ---------------------------------------------------------------------------


def _get_queue_name(
    conn: psycopg2.extensions.connection,
    queue_id: str,
) -> str | None:
    """Look up queue name by ID."""
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM queues WHERE id = %s", (queue_id,))
        row = cur.fetchone()
    return row["name"] if row else None


def _get_recording_datetime(
    conn: psycopg2.extensions.connection,
    file_id: str,
) -> str | None:
    """Get recording_datetime from files table."""
    with conn.cursor() as cur:
        cur.execute("SELECT recording_datetime FROM files WHERE id = %s", (file_id,))
        row = cur.fetchone()
    if row and row["recording_datetime"]:
        return row["recording_datetime"].isoformat()
    return None


def _source_path(stored_path: str, uploads_dir: Path) -> Path:
    """Absolute path of the uploaded file; SourceMissing when it is gone (no retry helps)."""
    filepath = Path(stored_path)
    if not filepath.is_absolute():
        filepath = uploads_dir / stored_path
    if not filepath.exists():
        raise SourceMissing(f"source file is missing: {filepath.name}")
    return filepath


def _process_single(
    conn: psycopg2.extensions.connection,
    file_row: dict,
    manager,
    transcripts_dir: Path,
    uploads_dir: Path,
) -> None:
    """Process one file in single-language mode using the ModelManager."""
    from specivo_speech.media.probe import duration_seconds as get_duration_seconds
    from specivo_speech.transcript.builder import build_transcript_json

    file_id = str(file_row["id"])
    queue_id = str(file_row["queue_id"])
    stored_path = file_row["stored_path"]

    filepath = _source_path(stored_path, uploads_dir)

    # Resolve model (loads/swaps as needed), then language + diarization
    # constrained by the resolved model's capabilities.
    model_id = _resolve_model(
        conn,
        file_row["f_model"],
        file_row["q_model"],
        file_row["f_quality"],
        file_row["q_quality"],
    )
    spec = manager.ensure(model_id)
    _set_models_loaded(conn, manager)

    requested_lang = _resolve_language(conn, file_row["f_language"], file_row["q_language"])
    language = reg.resolve_language(spec, requested_lang)

    no_diarize = _resolve_no_diarize(file_row["f_no_diarize"], file_row["q_no_diarize"])
    diarize_method = _resolve_diarize_method(
        file_row["f_diarize_method"],
        file_row["q_diarize_method"],
        no_diarize,
        spec,
    )

    # Get duration (started_at was set when the file was claimed)
    duration = get_duration_seconds(filepath)
    _set_file_status(conn, file_id, "converting", duration_secs=duration)
    _log_event(
        conn,
        "file_start",
        file_id=file_id,
        queue_id=queue_id,
        data={
            "filename": file_row["original_name"],
            "model": model_id,
            "language": language,
            "diarize_method": diarize_method,
            "duration_secs": duration,
        },
    )

    _set_file_status(conn, file_id, "transcribing")
    _log_event(
        conn,
        "transcribe_start",
        file_id=file_id,
        queue_id=queue_id,
        data={"model": model_id, "language": language, "diarize_method": diarize_method},
    )

    t0 = time.monotonic()
    raw = manager.transcribe(model_id, filepath, language, diarize_method)
    transcribe_secs = time.monotonic() - t0

    _log_event(
        conn,
        "transcribe_done",
        file_id=file_id,
        queue_id=queue_id,
        data={"transcribe_secs": round(transcribe_secs, 1)},
    )

    # Build JSON transcript
    queue_name = _get_queue_name(conn, queue_id)
    recording_dt = _get_recording_datetime(conn, file_id)

    transcript = build_transcript_json(
        raw=raw,
        file_id=file_id,
        original_name=file_row["original_name"],
        queue_name=queue_name,
        language=language,
        dual_lang=None,
        no_diarize=(diarize_method == "none"),
        device=manager._device,
        transcribe_secs=transcribe_secs,
        recording_datetime=recording_dt,
        compute_type=manager._compute_type,
        model_id=model_id,
        diarize_method=diarize_method,
    )

    # Write JSON to transcripts dir
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    dest_path = transcripts_dir / f"{file_id}.json"
    dest_path.write_text(json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8")

    # Ingest segments into database
    try:
        seg_count = _ingest_segments(conn, file_id, transcript)
        log.info("Ingested %d segments for file %s", seg_count, file_id)
    except Exception as exc:
        log.warning("Segment ingestion failed for %s: %s", file_id, exc)

    _set_file_status(
        conn,
        file_id,
        "completed",
        transcript_path=str(dest_path),
        transcribe_secs=transcribe_secs,
        completed_at="NOW()",
    )
    _log_event(
        conn,
        "file_complete",
        file_id=file_id,
        queue_id=queue_id,
        data={
            "transcript_path": str(dest_path),
            "transcribe_secs": round(transcribe_secs, 1),
        },
    )

    # Extract speaker samples (before source file is deleted)
    if diarize_method != "none":
        extract_enabled = (_get_setting(conn, "extract_speaker_samples") or "true").lower() == "true"
        if extract_enabled:
            try:
                from specivo_speech.workers.samples import extract_speaker_samples, select_speaker_samples

                samples_dir = Path(load_daemon_settings().samples_dir)
                sample_ranges = select_speaker_samples(transcript)
                if sample_ranges:
                    extract_speaker_samples(conn, filepath, samples_dir, file_id, sample_ranges)
            except Exception as exc:
                log.warning("Speaker sample extraction failed for %s: %s", file_id, exc)

    # Delete uploaded media file to free disk space
    _cleanup_uploaded_file(conn, filepath, file_id)

    log.info(
        "File %s completed in %.1fs (model=%s language=%s)",
        file_row["original_name"],
        transcribe_secs,
        model_id,
        language,
    )


def _process_dual(
    conn: psycopg2.extensions.connection,
    file_row: dict,
    dual_lang_spec: str,
    manager,
    transcripts_dir: Path,
    uploads_dir: Path,
) -> None:
    """Process one file in dual-language mode (whisperx-only)."""
    from specivo_speech.engines.whisperx_script import get_duration_seconds, transcribe_file_dual_raw
    from specivo_speech.transcript.builder import build_transcript_json

    file_id = str(file_row["id"])
    queue_id = str(file_row["queue_id"])
    stored_path = file_row["stored_path"]

    filepath = _source_path(stored_path, uploads_dir)

    # Parse dual_lang spec, e.g. "th,en"
    parts = [p.strip() for p in dual_lang_spec.split(",") if p.strip()]
    if len(parts) != 2:
        raise PermanentFileError(f"dual_lang must be 'L1,L2', got: {dual_lang_spec!r}")
    lang1, lang2 = parts

    # Dual-language mode is whisperx-only: resolve + load the model, then borrow
    # its alignment models and diarization pipeline for the two-pass path.
    model_id = _resolve_model(
        conn,
        file_row["f_model"],
        file_row["q_model"],
        file_row["f_quality"],
        file_row["q_quality"],
    )
    spec = manager.ensure(model_id)
    _set_models_loaded(conn, manager)
    if spec.engine != "whisperx":
        raise PermanentFileError(f"dual-language mode requires a whisperx model, got '{model_id}'")
    engine = manager.current_engine()  # WhisperXEngine

    no_diarize = _resolve_no_diarize(file_row["f_no_diarize"], file_row["q_no_diarize"])
    effective_pipeline = None if no_diarize else engine.diarize_pipeline

    align_data_lang1 = engine.align_models.get(lang1)
    align_data_lang2 = engine.align_models.get(lang2)

    threads = load_engine_settings().whisper_threads

    # Get duration (started_at was set when the file was claimed)
    duration = get_duration_seconds(filepath)
    _set_file_status(conn, file_id, "converting", duration_secs=duration)
    _log_event(
        conn,
        "file_start",
        file_id=file_id,
        queue_id=queue_id,
        data={
            "filename": file_row["original_name"],
            "model": model_id,
            "dual_lang": dual_lang_spec,
            "duration_secs": duration,
        },
    )

    _set_file_status(conn, file_id, "transcribing")
    _log_event(
        conn,
        "transcribe_start",
        file_id=file_id,
        queue_id=queue_id,
        data={"model": model_id, "dual_lang": dual_lang_spec, "no_diarize": no_diarize},
    )

    t0 = time.monotonic()
    raw = transcribe_file_dual_raw(
        filepath=filepath,
        model_name=reg.whisper_model_name(spec),
        align_data_lang1=align_data_lang1,
        align_data_lang2=align_data_lang2,
        diarize_pipeline=effective_pipeline,
        lang1=lang1,
        lang2=lang2,
        device=manager._device,
        compute_type=manager._compute_type,
        threads=threads,
    )
    transcribe_secs = time.monotonic() - t0

    _log_event(
        conn,
        "transcribe_done",
        file_id=file_id,
        queue_id=queue_id,
        data={"transcribe_secs": round(transcribe_secs, 1)},
    )

    # Build JSON transcript
    queue_name = _get_queue_name(conn, queue_id)
    recording_dt = _get_recording_datetime(conn, file_id)

    transcript = build_transcript_json(
        raw=raw,
        file_id=file_id,
        original_name=file_row["original_name"],
        queue_name=queue_name,
        language=lang1,
        dual_lang=dual_lang_spec,
        no_diarize=no_diarize,
        device=manager._device,
        transcribe_secs=transcribe_secs,
        recording_datetime=recording_dt,
        compute_type=manager._compute_type,
        model_id=model_id,
        diarize_method=("none" if no_diarize else "pyannote"),
    )

    # Write JSON to transcripts dir
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    dest_path = transcripts_dir / f"{file_id}.json"
    dest_path.write_text(json.dumps(transcript, ensure_ascii=False, indent=2), encoding="utf-8")

    # Ingest segments into database
    try:
        seg_count = _ingest_segments(conn, file_id, transcript)
        log.info("Ingested %d segments for file %s", seg_count, file_id)
    except Exception as exc:
        log.warning("Segment ingestion failed for %s: %s", file_id, exc)

    _set_file_status(
        conn,
        file_id,
        "completed",
        transcript_path=str(dest_path),
        transcribe_secs=transcribe_secs,
        completed_at="NOW()",
    )
    _log_event(
        conn,
        "file_complete",
        file_id=file_id,
        queue_id=queue_id,
        data={
            "transcript_path": str(dest_path),
            "transcribe_secs": round(transcribe_secs, 1),
        },
    )

    # Extract speaker samples (before source file is deleted)
    if not no_diarize:
        extract_enabled = (_get_setting(conn, "extract_speaker_samples") or "true").lower() == "true"
        if extract_enabled:
            try:
                from specivo_speech.workers.samples import extract_speaker_samples, select_speaker_samples

                samples_dir = Path(load_daemon_settings().samples_dir)
                sample_ranges = select_speaker_samples(transcript)
                if sample_ranges:
                    extract_speaker_samples(conn, filepath, samples_dir, file_id, sample_ranges)
            except Exception as exc:
                log.warning("Speaker sample extraction failed for %s: %s", file_id, exc)

    # Delete uploaded media file to free disk space
    _cleanup_uploaded_file(conn, filepath, file_id)

    log.info(
        "File %s (dual %s) completed in %.1fs",
        file_row["original_name"],
        dual_lang_spec,
        transcribe_secs,
    )


# ---------------------------------------------------------------------------
# Log cleanup
# ---------------------------------------------------------------------------

_last_log_cleanup: float = 0.0
_LOG_CLEANUP_INTERVAL = 3600.0  # run once per hour


def _maybe_cleanup_logs(conn: psycopg2.extensions.connection) -> None:
    global _last_log_cleanup
    now = time.monotonic()
    if now - _last_log_cleanup < _LOG_CLEANUP_INTERVAL:
        return
    _last_log_cleanup = now
    try:
        with conn.cursor() as cur:
            cur.execute(LOG_RETENTION_SQL)
            deleted = cur.rowcount
        conn.commit()
        if deleted:
            log.info("Log cleanup: removed %d old log rows", deleted)
    except db.CONNECTION_ERRORS:
        raise
    except Exception as exc:
        conn.rollback()
        log.warning("Log cleanup failed: %s", exc)


# ---------------------------------------------------------------------------
# Main worker loop
# ---------------------------------------------------------------------------


def _handle_remote_shutdown(conn, shutdown_flag: threading.Event) -> bool:
    """Act on ``daemon_status = shutdown_requested`` (set by POST /admin/shutdown).

    Returns True when the loop should stop. With machine control off the request is
    ignored, logged, and the status is put back, even if an older API wrote it.
    """
    if _get_setting(conn, "daemon_status") != "shutdown_requested":
        return False
    if not machine_control_enabled():
        log.warning("Remote shutdown request ignored: MACHINE_CONTROL_ENABLED is false")
        _update_setting(conn, "daemon_status", "idle")
        _log_event(
            conn, "shutdown_ignored", level="warning", data={"source": "api", "reason": "machine control disabled"}
        )
        return False
    log.info("Remote shutdown requested — finishing up")
    _update_setting(conn, "daemon_status", "shutting_down")
    _log_event(conn, "shutdown_requested", data={"source": "api"})
    _shutdown_host(int(_get_setting(conn, "shutdown_delay_secs") or "60"))
    shutdown_flag.set()
    return True


def _recover_files(conn, rows: list[dict], reason: str) -> None:
    """Log recovered files and close queues whose last file has now failed for good."""
    for row in rows:
        file_id, queue_id = str(row["id"]), str(row["queue_id"])
        level = "warning" if row["status"] == "pending" else "error"
        log.warning(
            "Recovered file %s (%s): now %s, attempt %d failed", file_id, reason, row["status"], row["retry_count"]
        )
        _log_event(
            conn,
            "file_recovered",
            level=level,
            file_id=file_id,
            queue_id=queue_id,
            data={
                "reason": reason,
                "status": row["status"],
                "retry_count": row["retry_count"],
                "previous_claimant": row.get("previous_claimant"),
            },
        )
    for queue_id in {str(r["queue_id"]) for r in rows if r["status"] == "failed"}:
        try:
            _complete_queue_if_done(conn, queue_id)
        except Exception as exc:
            log.warning("Could not check queue completion for %s: %s", queue_id, exc)


def recover_at_start(conn, claimant: str, config: claims.RecoveryConfig) -> None:
    """Return files an earlier daemon left in a working status to the queue."""
    try:
        rows = claims.recover_own_host(conn, claimant, config.max_retries)
    except db.CONNECTION_ERRORS:
        raise  # the loop reconnects and tries again
    except Exception as exc:
        log.warning("Recovery of this host's earlier claims failed: %s", exc)
        rows = []
    if rows:
        _recover_files(conn, rows, "restart")
    _sweep(conn, config)


def _sweep(conn, config: claims.RecoveryConfig) -> None:
    try:
        rows = claims.recover_stale(conn, config.stale_secs, config.max_retries)
    except db.CONNECTION_ERRORS:
        raise  # the loop reconnects
    except Exception as exc:
        log.warning("Stale-claim sweep failed: %s", exc)
        return
    if rows:
        _recover_files(conn, rows, "stale heartbeat")


def _record_attempt_failure(conn, file_id: str, queue_id: str, exc: Exception, config: claims.RecoveryConfig) -> None:
    error = f"{type(exc).__name__}: {exc}"[:2000]
    retryable = claims.is_retryable(exc)
    try:
        outcome = claims.record_failure(conn, file_id, error, retryable, config)
        data = {"error": error, "retryable": retryable, **outcome}
        if outcome["status"] == "pending":
            log.warning(
                "File %s will be retried in %ds (attempt %d failed)",
                file_id,
                outcome["delay_secs"],
                outcome["retry_count"],
            )
            _log_event(conn, "file_retry_scheduled", level="warning", file_id=file_id, queue_id=queue_id, data=data)
        else:
            _log_event(conn, "file_error", level="error", file_id=file_id, queue_id=queue_id, data=data)
    except Exception as inner_exc:
        if db.is_lost(conn, inner_exc):
            # The loop reconnects and records it then; the file must not stay claimed.
            raise _UnrecordedFailure(file_id, queue_id, exc) from inner_exc
        log.error("Could not record failure for file %s: %s", file_id, inner_exc)


class _UnrecordedFailure(Exception):
    """A file's failure could not be written because the connection was lost."""

    def __init__(self, file_id: str, queue_id: str, error: Exception) -> None:
        super().__init__(f"failure of file {file_id} not recorded")
        self.file_id, self.queue_id, self.error = file_id, queue_id, error


def _set_models_loaded(conn, manager) -> None:
    _update_setting(conn, "models_loaded", "true" if manager.current_id() else "false")


def _maybe_unload_idle(conn, manager, idle_unload_secs: float, last_work: float) -> None:
    """Release the resident model after ``idle_unload_secs`` without work (0 = never).

    The next file loads it again (ModelManager.ensure). Unloaded-while-idle is a normal
    state: ``models_loaded`` reads false, ``daemon_status`` stays ``idle``.
    """
    if idle_unload_secs <= 0 or manager.current_id() is None:
        return
    idle_for = time.monotonic() - last_work
    if idle_for < idle_unload_secs:
        return
    model_id = manager.current_id()
    manager.release()
    log.info("Model %s unloaded after %.0fs without work", model_id, idle_for)
    try:
        _set_models_loaded(conn, manager)
        _log_event(conn, "model_unloaded", data={"model": model_id, "idle_secs": int(idle_for)})
    except Exception as exc:
        log.warning("Could not record model unload: %s", exc)


def run_worker_loop(
    conn_factory,
    manager,
    device: str,
    compute_type: str,
    transcripts_dir: Path,
    uploads_dir: Path,
    shutdown_flag: threading.Event,
    recovery: claims.RecoveryConfig | None = None,
    idle_unload_secs: float = 0,
    claimant: str | None = None,
    idle_sleep: float = 5.0,
    reconnect_delay: float = 2.0,
) -> None:
    """Poll the database for pending work and process files one at a time.

    Parameters
    ----------
    conn_factory:
        Zero-argument callable that returns a fresh psycopg2 connection.
    manager:
        A ModelManager that resolves + swaps transcription engines on demand.
    device:
        'cuda' or 'cpu'.  Retained for logging; the manager owns the real device.
    compute_type:
        'float16', 'int8', etc.  Retained for logging.
    transcripts_dir:
        Directory where finished .json files are stored as {file_id}.json.
    uploads_dir:
        Root directory for uploaded files.  Used to resolve relative paths.
    shutdown_flag:
        threading.Event that is set when a SIGTERM/SIGINT is received.
    recovery:
        Heartbeat, stale-claim and retry settings (default: from the environment).
    idle_unload_secs:
        Release the model after this long without work; 0 keeps it loaded.
    claimant:
        This process's claim identity (default: a new ``host:pid:token``).
    idle_sleep:
        Seconds between polls when there is nothing to do.
    reconnect_delay:
        First wait before reconnecting after a lost connection (doubles, up to 30 s).
    """
    recovery = recovery or claims.RecoveryConfig.from_env()
    claimant = claimant or claims.new_claimant()
    log.info("Worker loop started (claimant %s)", claimant)

    conn = None
    started = False  # start-up recovery done
    pending_failure: _UnrecordedFailure | None = None
    delay = reconnect_delay
    last_sweep = time.monotonic()
    last_work = time.monotonic()

    while not shutdown_flag.is_set():
        try:
            # --- (Re)connect: every daemon connection runs in autocommit (specivo_speech.store.db) ---
            if db.is_lost(conn):
                db.close_quietly(conn)
                conn = db.connect(conn_factory)
                delay = reconnect_delay
            if not started:
                recover_at_start(conn, claimant, recovery)
                last_sweep = time.monotonic()
                started = True
            if pending_failure is not None:
                p = pending_failure
                _record_attempt_failure(conn, p.file_id, p.queue_id, p.error, recovery)
                pending_failure = None

            if time.monotonic() - last_sweep >= recovery.sweep_every_secs:
                _sweep(conn, recovery)
                last_sweep = time.monotonic()

            if _poll_and_process(
                conn,
                conn_factory,
                manager,
                transcripts_dir,
                uploads_dir,
                shutdown_flag,
                recovery,
                claimant,
                idle_unload_secs,
                idle_sleep,
                last_work,
            ):
                last_work = time.monotonic()
        except _UnrecordedFailure as lost:
            log.warning(
                "Connection lost while recording the failure of file %s; reconnecting to record it", lost.file_id
            )
            pending_failure = lost
            db.close_quietly(conn)
            conn = None
        except db.CONNECTION_ERRORS as exc:
            log.warning(
                "Database connection lost (%s: %s) — reconnecting in %.0fs",
                type(exc).__name__,
                str(exc).strip()[:200],
                delay,
            )
            db.close_quietly(conn)
            conn = None
            shutdown_flag.wait(timeout=delay)
            delay = min(delay * 2, 30.0)
        except Exception as exc:
            log.exception("Worker loop error: %s", exc)
            shutdown_flag.wait(timeout=idle_sleep)

    log.info("Shutdown flag set — exiting worker loop")
    db.close_quietly(conn)


def _poll_and_process(
    conn,
    conn_factory,
    manager,
    transcripts_dir: Path,
    uploads_dir: Path,
    shutdown_flag: threading.Event,
    recovery: claims.RecoveryConfig,
    claimant: str,
    idle_unload_secs: float,
    idle_sleep: float,
    last_work: float,
) -> bool:
    """One round of the loop. Returns True when a file was processed.

    Connection errors propagate to the loop, which reconnects.
    """
    try:
        if _handle_remote_shutdown(conn, shutdown_flag):
            return False
    except db.CONNECTION_ERRORS:
        raise
    except Exception as exc:
        log.warning("Could not check shutdown setting: %s", exc)

    _maybe_cleanup_logs(conn)

    file_row = claims.claim_next(conn, NEXT_FILE_SQL, claimant)
    if file_row is None:
        _maybe_unload_idle(conn, manager, idle_unload_secs, last_work)
        shutdown_flag.wait(timeout=idle_sleep)
        return False

    file_id = str(file_row["id"])
    queue_id = str(file_row["queue_id"])
    post_action = file_row.get("q_post_action", "none")
    if file_row.get("queue_reopened"):
        log.info("Queue %s reopened: file %s was added after it completed", queue_id, file_id)
        _log_event(conn, "queue_reopened", queue_id=queue_id, file_id=file_id, data={"source": "daemon"})

    with claims.Heartbeat(conn_factory, file_id, claimant, recovery.heartbeat_secs):
        _process_claimed(conn, file_row, manager, transcripts_dir, uploads_dir, recovery)

    # --- Reset daemon idle state ---
    try:
        _update_setting(conn, "daemon_status", "idle")
        _update_setting(conn, "current_file_id", "")
        _set_models_loaded(conn, manager)
    except db.CONNECTION_ERRORS:
        raise
    except Exception as exc:
        log.warning("Could not reset daemon state: %s", exc)

    # --- Check queue completion ---
    try:
        if _complete_queue_if_done(conn, queue_id, post_action):
            # The OS will stop the process; leave the loop before its SIGTERM.
            shutdown_flag.set()
    except db.CONNECTION_ERRORS:
        raise
    except Exception as exc:
        log.warning("Could not check/mark queue completion for %s: %s", queue_id, exc)
    return True


def _process_claimed(
    conn, file_row: dict, manager, transcripts_dir: Path, uploads_dir: Path, recovery: claims.RecoveryConfig
) -> None:
    """Process one claimed file; on error schedule a retry or mark it failed."""
    file_id = str(file_row["id"])
    queue_id = str(file_row["queue_id"])
    try:
        _update_setting(conn, "daemon_status", "processing")
        _update_setting(conn, "current_file_id", file_id)
        log.info("Processing file: %s  (id=%s queue=%s)", file_row["original_name"], file_id, queue_id)

        dual_lang_spec = _resolve_dual_lang(file_row["f_dual_lang"], file_row["q_dual_lang"])
        if dual_lang_spec:
            _process_dual(
                conn=conn,
                file_row=file_row,
                dual_lang_spec=dual_lang_spec,
                manager=manager,
                transcripts_dir=transcripts_dir,
                uploads_dir=uploads_dir,
            )
        else:
            _process_single(
                conn=conn, file_row=file_row, manager=manager, transcripts_dir=transcripts_dir, uploads_dir=uploads_dir
            )
    except Exception as exc:
        log.exception("Error processing file %s: %s", file_id, exc)
        _record_attempt_failure(conn, file_id, queue_id, exc, recovery)
