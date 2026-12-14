"""The settings of the single-user local profile (``specivo-speech local``), added in 0.4.0.

The whole service runs in one process from one data directory. ``apply`` turns that directory
into the variables the settings classes read, before any of them is read:

- ``.env`` is the one in the data directory, never the working directory's: a folder the
  service happens to be started in must not change where recordings go;
- what the profile decides is set whatever the environment or ``.env`` says: the SQLite file,
  the local blob store, the directories, the secret key, and what it has no use for (webhooks,
  fetch by URL, the metrics port, the idle exit, other inference pools);
- what it only has another default for (``DEVICE=cpu``, ``COMPUTE_TYPE=int8``,
  ``WHISPER_BATCH_SIZE=1``, ``MODELS_DIR``, small connection pools) stays as set when the
  environment or ``.env`` sets it.

Everything else (quotas, retention, limits, remote engines, ...) is read as by every process.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

from specivo_speech.core import settings_base, settings_database
from specivo_speech.core.pools import INFERENCE
from specivo_speech.core.settings import RealtimeSettings, default_models_dir, load_daemon_settings

# Below the data directory.
DATABASE, BLOBS, SCRATCH, MODELS, ENV_FILE = "speech.db", "blobs", "scratch", "models", ".env"

_FORCED = {
    "DATABASE_POOLER": "none",
    "BLOB_STORE": "local",
    "MIGRATE_ON_START": "false",  # the process migrates once, before it starts anything
    "WEBHOOKS_ENABLED": "false",
    "WEBHOOK_DELIVERY_ENABLED": "false",
    "URL_FETCH_ENABLED": "false",
    "METRICS_PORT": "0",
    "IDLE_EXIT_AFTER_SECS": "0",
    "INFERENCE_POOLS": INFERENCE,  # the pool of the process's one inference worker
}
_DEFAULTS = {
    "DEVICE": "cpu",
    "COMPUTE_TYPE": "int8",
    # A recognize call waits for the batch in progress, within its deadline of 8 s; and at 16,
    # the server's, whisper-small does not fit the memory budget of a computer with 8 GB.
    "WHISPER_BATCH_SIZE": "1",
    # One pool for the loops of both workers and the housekeeper.
    "WORKER_DB_POOL_SIZE": "4",
    "WORKER_DB_POOL_MAX_OVERFLOW": "12",
}


def default_data_dir() -> Path:
    """The directory above the native models directory (``default_models_dir``), so the models
    a user installs are found without a setting."""
    return default_models_dir().parent


def apply(data_dir: Path, secret_key: str) -> None:
    """Make this process read its settings for ``data_dir`` (absolute)."""
    settings_database.accept_sqlite()
    settings_base.read_env_file(data_dir / ENV_FILE)
    url = f"sqlite:///{quote(str(data_dir / DATABASE))}"
    paths = {"BLOB_LOCAL_DIR": str(data_dir / BLOBS), "SCRATCH_DIR": str(data_dir / SCRATCH)}
    os.environ.update(
        {
            **_FORCED,
            **paths,
            "DATABASE_URL": url,
            "MIGRATION_DATABASE_URL": url,
            "SPEECH_SECRET_KEY": secret_key,
        }
    )
    daemon = load_daemon_settings()
    for name, value in {**_DEFAULTS, "MODELS_DIR": str(data_dir / MODELS)}.items():
        if name.lower() not in daemon.model_fields_set:  # neither the environment nor .env sets it
            os.environ[name] = value
    _warm_recognize_models(daemon.warm_model_ids())


def _warm_recognize_models(warm: tuple[str, ...]) -> None:
    """``REALTIME_MODELS`` is loaded at start here too, by the one model pool: as warm models."""
    recognize = RealtimeSettings()
    if recognize.names_models:
        os.environ["WARM_MODELS"] = ",".join(dict.fromkeys((*warm, *recognize.pinned_model_ids())))
