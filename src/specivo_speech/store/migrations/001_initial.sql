-- Migration 001: the initial schema.
-- Applied by the migration runner (specivo-speech migrate) in one transaction.

-- ============================================================
-- Enums
-- ============================================================

CREATE TYPE queue_status AS ENUM ('active', 'paused', 'completed', 'archived');
CREATE TYPE file_status AS ENUM (
    'pending', 'converting', 'transcribing', 'aligning', 'diarizing', 'completed', 'failed'
);
CREATE TYPE log_level AS ENUM ('info', 'warning', 'error');


-- ============================================================
-- Queues and files
-- ============================================================

CREATE TABLE queues (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name            TEXT UNIQUE NOT NULL,
    status          queue_status NOT NULL DEFAULT 'active',
    priority        INT NOT NULL DEFAULT 100,
    chain_after_id  UUID REFERENCES queues(id) ON DELETE SET NULL,
    language        TEXT,
    quality         TEXT,
    no_diarize      BOOLEAN,
    -- Model id and diarization method; NULL falls back to the settings.
    model           TEXT,
    diarize_method  TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at    TIMESTAMPTZ
);

CREATE INDEX idx_queues_status ON queues(status);
CREATE INDEX idx_queues_priority ON queues(priority);

CREATE TABLE files (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    queue_id            UUID NOT NULL REFERENCES queues(id) ON DELETE CASCADE,
    original_name       TEXT NOT NULL,
    stored_path         TEXT NOT NULL,
    file_size_bytes     BIGINT NOT NULL DEFAULT 0,
    language            TEXT,
    quality             TEXT,
    no_diarize          BOOLEAN,
    -- Model id and diarization method; NULL falls back to the queue, then the settings.
    model               TEXT,
    diarize_method      TEXT,
    status              file_status NOT NULL DEFAULT 'pending',
    position            INT NOT NULL DEFAULT 0,
    error_message       TEXT,
    retry_count         INT NOT NULL DEFAULT 0,
    transcript_path     TEXT,
    duration_secs       DOUBLE PRECISION,
    transcribe_secs     DOUBLE PRECISION,
    recording_datetime  TIMESTAMPTZ,
    -- A daemon that takes a file records itself in claimed_by (host:pid:token) and
    -- keeps heartbeat_at fresh while it works. A file in a working status whose
    -- heartbeat has gone stale belonged to a daemon that died; the recovery sweep
    -- returns it to the queue. next_attempt_at holds a pending file back until that
    -- time (retry with backoff).
    claimed_by          TEXT,
    heartbeat_at        TIMESTAMPTZ,
    next_attempt_at     TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at          TIMESTAMPTZ,
    completed_at        TIMESTAMPTZ
);

CREATE INDEX idx_files_queue_id ON files(queue_id);
CREATE INDEX idx_files_status ON files(status);
CREATE INDEX idx_files_queue_position ON files(queue_id, position);


-- ============================================================
-- Logs and settings
-- ============================================================

CREATE TABLE logs (
    id          BIGSERIAL PRIMARY KEY,
    file_id     UUID REFERENCES files(id) ON DELETE SET NULL,
    queue_id    UUID REFERENCES queues(id) ON DELETE SET NULL,
    event       TEXT NOT NULL,
    level       log_level NOT NULL DEFAULT 'info',
    data        JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_logs_file_id ON logs(file_id);
CREATE INDEX idx_logs_queue_id ON logs(queue_id);
CREATE INDEX idx_logs_created_at ON logs(created_at);
CREATE INDEX idx_logs_event ON logs(event);

-- Key-value store
CREATE TABLE settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);


-- ============================================================
-- API clients and keys
-- ============================================================

-- A client has a name and a set of scopes; it may hold several keys at once, which is
-- how keys are rotated (add a new key, move the caller over, revoke the old one). Only
-- a SHA-256 hash of each key is stored; the key itself is shown once at creation.
CREATE TABLE api_clients (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT NOT NULL UNIQUE,
    scopes      TEXT[] NOT NULL,
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT api_clients_scopes_known
        CHECK (scopes <@ ARRAY['recognize', 'batch', 'read', 'admin']::TEXT[])
);

CREATE TABLE api_keys (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    client_id     UUID NOT NULL REFERENCES api_clients(id) ON DELETE CASCADE,
    prefix        TEXT NOT NULL UNIQUE,   -- first characters of the key, for listing
    key_hash      TEXT NOT NULL UNIQUE,   -- hex SHA-256 of the whole key
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at  TIMESTAMPTZ,
    revoked_at    TIMESTAMPTZ
);

CREATE INDEX idx_api_keys_client_id ON api_keys(client_id);


-- ============================================================
-- Seed data
-- ============================================================

INSERT INTO settings (key, value) VALUES
    ('daemon_status', 'stopped'),
    ('models_loaded', 'false'),
    ('current_file_id', ''),
    ('log_retention_days', '30'),
    ('default_language', 'auto'),
    ('default_quality', 'best'),
    ('delete_source_after_complete', 'true'),
    ('after_processed', 'keep_locally'),
    ('whisper_model', 'large-v3'),
    ('whisper_models_dir', ''),
    ('device', 'cuda'),
    ('compute_type', 'float16'),
    ('default_model', 'whisper-large-v3'),
    ('enabled_models', '');
