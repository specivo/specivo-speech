"""Tests for daemon worker DB logic.

Tests the worker's SQL queries, parameter resolution, file status transitions,
queue completion detection, and post-action logic. Transcription functions are
mocked since GPU is not available in test environment.
"""

from __future__ import annotations

import json
import os
import uuid

import psycopg2
import psycopg2.extras
import pytest

# Daemon code uses psycopg2 (sync), so these tests are synchronous.

DSN = (
    f"host={os.environ.get('POSTGRES_HOST', 'localhost')} "
    f"port={os.environ.get('POSTGRES_PORT', '5432')} "
    f"user={os.environ.get('POSTGRES_USER', 'transcribe')} "
    f"password={os.environ.get('POSTGRES_PASSWORD', 'devpassword')} "
    f"dbname={os.environ.get('POSTGRES_DB', 'transcribe')}"
)


@pytest.fixture
def conn():
    """Provide a psycopg2 connection with table truncation for isolation."""
    c = psycopg2.connect(DSN, cursor_factory=psycopg2.extras.RealDictCursor)
    with c.cursor() as cur:
        cur.execute("TRUNCATE logs, files, queues, settings RESTART IDENTITY CASCADE")
        cur.execute("""
            INSERT INTO settings (key, value) VALUES
                ('daemon_status', 'idle'),
                ('models_loaded', 'true'),
                ('current_file_id', ''),
                ('log_retention_days', '30'),
                ('shutdown_delay_secs', '60'),
                ('default_language', 'auto'),
                ('default_quality', 'best')
        """)
    c.commit()
    yield c
    c.close()


def _create_queue(
    conn, name="test-q", language=None, quality=None, dual_lang=None, no_diarize=None, priority=100, post_action="none"
):
    q_id = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO queues (id, name, language, quality, dual_lang, no_diarize, priority, post_action)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s::post_action)""",
            (q_id, name, language, quality, dual_lang, no_diarize, priority, post_action),
        )
    conn.commit()
    return q_id


def _create_file(
    conn,
    queue_id,
    original_name="test.mp3",
    language=None,
    quality=None,
    dual_lang=None,
    no_diarize=None,
    position=0,
    status="pending",
):
    f_id = str(uuid.uuid4())
    stored_path = f"/data/uploads/{f_id}.mp3"
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO files (id, queue_id, original_name, stored_path, file_size_bytes,
                                  language, quality, dual_lang, no_diarize, position, status)
               VALUES (%s, %s, %s, %s, 1000, %s, %s, %s, %s, %s, %s::file_status)""",
            (f_id, queue_id, original_name, stored_path, language, quality, dual_lang, no_diarize, position, status),
        )
    conn.commit()
    return f_id


# Import worker functions (they only need psycopg2, not GPU libs)
from specivo_speech.workers.daemon import (
    NEXT_FILE_SQL,
    _check_queue_complete,
    _get_setting,
    _log_event,
    _resolve_dual_lang,
    _resolve_language,
    _resolve_no_diarize,
    _resolve_quality,
    _set_file_status,
    _update_setting,
)


class TestParameterResolution:
    def test_language_file_overrides_queue(self, conn):
        assert _resolve_language(conn, "en", "th") == "en"

    def test_language_falls_back_to_queue(self, conn):
        assert _resolve_language(conn, None, "th") == "th"

    def test_language_falls_back_to_settings(self, conn):
        _update_setting(conn, "default_language", "en")
        assert _resolve_language(conn, None, None) == "en"

    def test_language_falls_back_to_auto(self, conn):
        assert _resolve_language(conn, None, None) == "auto"

    def test_quality_file_overrides_queue(self, conn):
        assert _resolve_quality(conn, "turbo", "best") == "turbo"

    def test_quality_falls_back_to_queue(self, conn):
        assert _resolve_quality(conn, None, "turbo") == "turbo"

    def test_quality_falls_back_to_settings(self, conn):
        assert _resolve_quality(conn, None, None) == "best"

    def test_no_diarize_file_overrides_queue(self):
        assert _resolve_no_diarize(True, False) is True

    def test_no_diarize_falls_back_to_queue(self):
        assert _resolve_no_diarize(None, True) is True

    def test_no_diarize_defaults_false(self):
        assert _resolve_no_diarize(None, None) is False

    def test_dual_lang_file_overrides_queue(self):
        assert _resolve_dual_lang("th,en", "th,ru") == "th,en"

    def test_dual_lang_falls_back_to_queue(self):
        assert _resolve_dual_lang(None, "th,en") == "th,en"

    def test_dual_lang_none_when_unset(self):
        assert _resolve_dual_lang(None, None) is None


class TestFileStatusTransitions:
    def test_set_file_status_basic(self, conn):
        q_id = _create_queue(conn)
        f_id = _create_file(conn, q_id)

        _set_file_status(conn, f_id, "transcribing")

        with conn.cursor() as cur:
            cur.execute("SELECT status FROM files WHERE id = %s", (f_id,))
            assert cur.fetchone()["status"] == "transcribing"

    def test_set_file_status_with_now(self, conn):
        q_id = _create_queue(conn)
        f_id = _create_file(conn, q_id)

        _set_file_status(conn, f_id, "transcribing", started_at="NOW()")

        with conn.cursor() as cur:
            cur.execute("SELECT started_at FROM files WHERE id = %s", (f_id,))
            assert cur.fetchone()["started_at"] is not None

    def test_set_file_status_with_extra_fields(self, conn):
        q_id = _create_queue(conn)
        f_id = _create_file(conn, q_id)

        _set_file_status(
            conn,
            f_id,
            "completed",
            transcript_path="/data/transcripts/test.md",
            transcribe_secs=42.5,
            completed_at="NOW()",
        )

        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, transcript_path, transcribe_secs, completed_at FROM files WHERE id = %s",
                (f_id,),
            )
            row = cur.fetchone()
            assert row["status"] == "completed"
            assert row["transcript_path"] == "/data/transcripts/test.md"
            assert row["transcribe_secs"] == pytest.approx(42.5)
            assert row["completed_at"] is not None

    def test_set_file_status_failed_with_error(self, conn):
        q_id = _create_queue(conn)
        f_id = _create_file(conn, q_id)

        _set_file_status(
            conn,
            f_id,
            "failed",
            error_message="CUDA OOM",
            retry_count=1,
        )

        with conn.cursor() as cur:
            cur.execute("SELECT status, error_message, retry_count FROM files WHERE id = %s", (f_id,))
            row = cur.fetchone()
            assert row["status"] == "failed"
            assert row["error_message"] == "CUDA OOM"
            assert row["retry_count"] == 1

    def test_set_file_status_rejects_unknown_column(self, conn):
        q_id = _create_queue(conn)
        f_id = _create_file(conn, q_id)

        with pytest.raises(ValueError, match="Unknown file column"):
            _set_file_status(conn, f_id, "pending", bogus_col="nope")


class TestLogEvent:
    def test_log_event_basic(self, conn):
        q_id = _create_queue(conn)
        f_id = _create_file(conn, q_id)

        _log_event(conn, "file_start", file_id=f_id, queue_id=q_id, data={"filename": "test.mp3"})

        with conn.cursor() as cur:
            cur.execute("SELECT * FROM logs WHERE file_id = %s", (f_id,))
            row = cur.fetchone()
            assert row["event"] == "file_start"
            assert row["level"] == "info"
            data = row["data"] if isinstance(row["data"], dict) else json.loads(row["data"])
            assert data["filename"] == "test.mp3"

    def test_log_event_error_level(self, conn):
        _log_event(conn, "system_error", level="error", data={"msg": "boom"})

        with conn.cursor() as cur:
            cur.execute("SELECT * FROM logs WHERE event = 'system_error'")
            row = cur.fetchone()
            assert row["level"] == "error"


class TestNextFileSQL:
    def test_picks_pending_from_active_queue(self, conn):
        q_id = _create_queue(conn, "q1")
        f_id = _create_file(conn, q_id, "a.mp3")

        with conn.cursor() as cur:
            cur.execute(NEXT_FILE_SQL)
            row = cur.fetchone()
        conn.commit()

        assert row is not None
        assert str(row["id"]) == f_id

    def test_skips_paused_queue(self, conn):
        q_id = _create_queue(conn, "paused-q")
        _create_file(conn, q_id)
        with conn.cursor() as cur:
            cur.execute("UPDATE queues SET status = 'paused' WHERE id = %s", (q_id,))
        conn.commit()

        with conn.cursor() as cur:
            cur.execute(NEXT_FILE_SQL)
            assert cur.fetchone() is None
        conn.commit()

    def test_respects_priority_order(self, conn):
        q_low = _create_queue(conn, "low-priority", priority=100)
        q_high = _create_queue(conn, "high-priority", priority=10)
        _create_file(conn, q_low, "low.mp3")
        f_high = _create_file(conn, q_high, "high.mp3")

        with conn.cursor() as cur:
            cur.execute(NEXT_FILE_SQL)
            row = cur.fetchone()
        conn.commit()

        assert str(row["id"]) == f_high

    def test_respects_position_within_queue(self, conn):
        q_id = _create_queue(conn, "ordered-q")
        f1 = _create_file(conn, q_id, "first.mp3", position=0)
        _create_file(conn, q_id, "second.mp3", position=1)

        with conn.cursor() as cur:
            cur.execute(NEXT_FILE_SQL)
            row = cur.fetchone()
        conn.commit()

        assert str(row["id"]) == f1

    def test_skips_completed_files(self, conn):
        q_id = _create_queue(conn, "q1")
        _create_file(conn, q_id, "done.mp3", position=0, status="completed")
        f_pending = _create_file(conn, q_id, "todo.mp3", position=1)

        with conn.cursor() as cur:
            cur.execute(NEXT_FILE_SQL)
            row = cur.fetchone()
        conn.commit()

        assert str(row["id"]) == f_pending

    def test_chain_blocks_until_predecessor_complete(self, conn):
        q1 = _create_queue(conn, "first-q")
        q2 = _create_queue(conn, "second-q")
        with conn.cursor() as cur:
            cur.execute("UPDATE queues SET chain_after_id = %s WHERE id = %s", (q1, q2))
        conn.commit()

        _create_file(conn, q1, "q1-file.mp3")
        _create_file(conn, q2, "q2-file.mp3")

        # q2's file should not be picked while q1 is active
        with conn.cursor() as cur:
            cur.execute(NEXT_FILE_SQL)
            row = cur.fetchone()
        conn.commit()
        assert str(row["queue_id"]) == q1

        # Mark q1 completed
        with conn.cursor() as cur:
            cur.execute("UPDATE files SET status = 'completed' WHERE queue_id = %s", (q1,))
            cur.execute("UPDATE queues SET status = 'completed' WHERE id = %s", (q1,))
        conn.commit()

        # Now q2's file should be picked
        with conn.cursor() as cur:
            cur.execute(NEXT_FILE_SQL)
            row = cur.fetchone()
        conn.commit()
        assert str(row["queue_id"]) == q2

    def test_returns_none_when_no_work(self, conn):
        with conn.cursor() as cur:
            cur.execute(NEXT_FILE_SQL)
            assert cur.fetchone() is None
        conn.commit()

    def test_returns_queue_defaults(self, conn):
        q_id = _create_queue(conn, "defaults-q", language="th", quality="turbo", dual_lang="th,en", no_diarize=True)
        _create_file(conn, q_id, "test.mp3")

        with conn.cursor() as cur:
            cur.execute(NEXT_FILE_SQL)
            row = cur.fetchone()
        conn.commit()

        assert row["q_language"] == "th"
        assert row["q_quality"] == "turbo"
        assert row["q_dual_lang"] == "th,en"
        assert row["q_no_diarize"] is True


class TestQueueCompletion:
    def test_queue_not_complete_with_pending(self, conn):
        q_id = _create_queue(conn)
        _create_file(conn, q_id, status="completed")
        _create_file(conn, q_id, status="pending")

        assert _check_queue_complete(conn, q_id) is False

    def test_queue_complete_all_terminal(self, conn):
        q_id = _create_queue(conn)
        _create_file(conn, q_id, "a.mp3", position=0, status="completed")
        _create_file(conn, q_id, "b.mp3", position=1, status="failed")

        assert _check_queue_complete(conn, q_id) is True

    def test_queue_complete_empty(self, conn):
        q_id = _create_queue(conn)
        assert _check_queue_complete(conn, q_id) is True


class TestSettingsHelpers:
    def test_update_and_get_setting(self, conn):
        _update_setting(conn, "daemon_status", "processing")
        assert _get_setting(conn, "daemon_status") == "processing"

    def test_get_missing_setting(self, conn):
        assert _get_setting(conn, "nonexistent") is None


class TestIngestSegmentsV2:
    def test_words_and_text_raw_are_stored_per_segment(self, conn):
        from specivo_speech.workers.daemon import _ingest_segments

        q_id = _create_queue(conn)
        f_id = _create_file(conn, q_id)
        words = [
            {"w": "Good", "start": 1.0, "end": 1.4, "conf": None},
            {"w": "evening.", "start": 1.6, "end": 2.5, "conf": None},
        ]
        transcript = {
            "v": 2,
            "meta": {"detected_language": "en"},
            "segments": [
                {
                    "id": 0,
                    "start": 1.0,
                    "end": 2.5,
                    "text": "Good evening.",
                    "text_raw": "good evening",
                    "speaker": None,
                    "words": words,
                    "word_count": 2,
                },
                {
                    "id": 1,
                    "start": 3.0,
                    "end": 4.0,
                    "text": "hi",
                    "text_raw": None,
                    "speaker": None,
                    "words": None,
                    "word_count": 1,
                },
            ],
        }

        assert _ingest_segments(conn, f_id, transcript) == 2

        with conn.cursor() as cur:
            cur.execute("SELECT position, text_raw, words FROM segments WHERE file_id = %s ORDER BY position", (f_id,))
            rows = cur.fetchall()
        assert rows[0]["text_raw"] == "good evening"
        assert rows[0]["words"] == words
        assert rows[1]["text_raw"] is None and rows[1]["words"] is None
