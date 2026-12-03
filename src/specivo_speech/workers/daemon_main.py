"""Daemon entry point: load models, start worker loop, handle signals."""

import json
import logging
import signal
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import psycopg2
import psycopg2.extras

from specivo_speech.core.settings import load_daemon_settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("daemon")

# ---------------------------------------------------------------------------
# Shutdown flag shared with the worker loop
# ---------------------------------------------------------------------------

shutdown_flag = threading.Event()


def _handle_signal(signum: int, _frame) -> None:
    sig_name = signal.Signals(signum).name
    log.info("Received %s — requesting graceful shutdown", sig_name)
    shutdown_flag.set()


@contextmanager
def _shutdown_on_signals() -> Generator[None]:
    """SIGTERM and SIGINT request a graceful shutdown while the daemon runs.

    Installed by ``main()``, not at import, so importing this module (tests, the
    command's help) leaves the process's handlers alone; the previous handlers come
    back when the daemon stops.
    """
    previous = {sig: signal.signal(sig, _handle_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------


def _connect_params() -> dict[str, Any]:
    return load_daemon_settings().psycopg_params()


def get_db_connection() -> psycopg2.extensions.connection:
    """Open a new psycopg2 connection using environment variables."""
    conn = psycopg2.connect(
        **_connect_params(),
        cursor_factory=psycopg2.extras.RealDictCursor,
    )
    # Autocommit: no statement may leave a transaction open while the daemon loads a
    # model or transcribes (see specivo_speech.store.db).
    conn.autocommit = True
    return conn


def update_setting(conn: psycopg2.extensions.connection, key: str, value: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE settings SET value = %s, updated_at = NOW() WHERE key = %s",
            (value, key),
        )
    conn.commit()


def log_event(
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


# ---------------------------------------------------------------------------
# Postgres readiness wait
# ---------------------------------------------------------------------------


def wait_for_postgres(max_wait_secs: int = 60) -> psycopg2.extensions.connection:
    """Block until Postgres is reachable, then return an open connection."""
    deadline = time.monotonic() + max_wait_secs
    delay = 1.0
    attempt = 0
    while True:
        attempt += 1
        try:
            conn = get_db_connection()
            log.info("Connected to PostgreSQL (attempt %d)", attempt)
            return conn
        except psycopg2.OperationalError as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"PostgreSQL not ready after {max_wait_secs}s — last error: {exc}") from exc
            log.info(
                "Waiting for PostgreSQL (attempt %d, %.0fs remaining)…",
                attempt,
                remaining,
            )
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 10.0)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    """Run the daemon until SIGTERM or SIGINT."""
    with _shutdown_on_signals():
        _run()


def _run() -> None:
    log.info("Daemon starting")

    # --- Environment ---
    settings = load_daemon_settings()
    settings.require_database_password()
    device = settings.device
    compute_type = settings.compute_type
    hf_token = settings.hf_token_value()
    diarize_device = settings.diarize_device

    uploads_dir = settings.uploads_dir
    transcripts_dir = settings.transcripts_dir

    # --- Wait for Postgres ---
    log.info("Waiting for PostgreSQL…")
    conn = wait_for_postgres(max_wait_secs=60)

    # --- Schema migrations (advisory-locked; the API may run them too) ---
    from specivo_speech.store.migrate import migrate_on_start_enabled, run_migrations

    if migrate_on_start_enabled():
        applied = run_migrations(_connect_params())
        if applied:
            log.info("Applied migrations: %s", ", ".join(applied))

    # --- Build the model manager and preload the default model ---
    from specivo_speech.engines.model_manager import ModelManager
    from specivo_speech.registry import model_registry as reg

    default_model = settings.default_model or reg.DEFAULT_MODEL_ID
    manager = ModelManager(
        device=device,
        compute_type=compute_type,
        hf_token=hf_token,
        diarize_device=diarize_device,
    )

    update_setting(conn, "models_loaded", "false")
    if settings.preload_model:
        update_setting(conn, "daemon_status", "loading_models")
        log.info(
            "Loading default model (device=%s, compute_type=%s, model=%s)",
            device,
            compute_type,
            default_model,
        )
        try:
            manager.ensure(default_model)
        except Exception as exc:
            log.exception("Fatal error loading default model: %s", exc)
            update_setting(conn, "daemon_status", "error")
            conn.close()
            sys.exit(1)
        update_setting(conn, "models_loaded", "true")
        log.info("Models loaded — entering worker loop")
    else:
        # PRELOAD_MODEL=false: the first file loads its model. A bad model id or
        # missing weights then show up as a failed (retried) file, not a dead daemon.
        log.info("PRELOAD_MODEL=false — the model loads with the first file")
    update_setting(conn, "daemon_status", "idle")

    # Close the setup connection; the worker loop manages its own connections.
    conn.close()

    # --- Worker loop ---
    from pathlib import Path

    from specivo_speech.workers.daemon import run_worker_loop

    try:
        run_worker_loop(
            conn_factory=get_db_connection,
            manager=manager,
            device=device,
            compute_type=compute_type,
            transcripts_dir=Path(transcripts_dir),
            uploads_dir=Path(uploads_dir),
            shutdown_flag=shutdown_flag,
            idle_unload_secs=settings.model_idle_unload_secs,
        )
    finally:
        log.info("Worker loop exited — marking daemon stopped")
        try:
            conn2 = get_db_connection()
            update_setting(conn2, "daemon_status", "stopped")
            update_setting(conn2, "models_loaded", "false")
            update_setting(conn2, "current_file_id", "")
            conn2.close()
        except Exception as exc:
            log.warning("Could not update settings on shutdown: %s", exc)

    log.info("Daemon stopped")


if __name__ == "__main__":
    main()
