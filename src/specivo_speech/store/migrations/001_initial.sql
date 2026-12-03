-- Migration 001: the initial schema.
-- Applied by the migration runner (specivo-speech migrate) in one transaction.

-- ============================================================
-- Enums
-- ============================================================

CREATE TYPE queue_status AS ENUM ('active', 'paused', 'completed', 'archived');
CREATE TYPE post_action AS ENUM ('none', 'shutdown', 'shutdown_delete');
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
    post_action     post_action NOT NULL DEFAULT 'none',
    chain_after_id  UUID REFERENCES queues(id) ON DELETE SET NULL,
    language        TEXT,
    quality         TEXT,
    no_diarize      BOOLEAN,
    dual_lang       TEXT,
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
    dual_lang           TEXT,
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
    summary             TEXT,
    title               TEXT,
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
-- Persons and speaker samples
-- ============================================================

-- Address book for speaker identity mapping
CREATE TABLE persons (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name         TEXT UNIQUE NOT NULL,
    external_id  VARCHAR(512),
    notes        TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_persons_external_id ON persons(external_id) WHERE external_id IS NOT NULL;

-- Audio clips extracted during diarization
CREATE TABLE speaker_samples (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    file_id          UUID NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    speaker_label    TEXT NOT NULL,
    sample_index     INT NOT NULL,
    stored_path      TEXT NOT NULL,
    start_sec        DOUBLE PRECISION NOT NULL,
    end_sec          DOUBLE PRECISION NOT NULL,
    duration_sec     DOUBLE PRECISION NOT NULL,
    file_size_bytes  INT NOT NULL DEFAULT 0,
    person_id        UUID REFERENCES persons(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (file_id, speaker_label, sample_index)
);


-- ============================================================
-- Segments: transcript segments as rows
-- ============================================================

CREATE TABLE segments (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    file_id            UUID NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    position           INT NOT NULL,
    start_sec          DOUBLE PRECISION NOT NULL,
    end_sec            DOUBLE PRECISION NOT NULL,
    text               TEXT NOT NULL,
    word_count         INT NOT NULL DEFAULT 0,
    language           TEXT,
    speaker            TEXT,
    person_id          UUID REFERENCES persons(id) ON DELETE SET NULL,
    avg_logprob        DOUBLE PRECISION,
    no_speech_prob     DOUBLE PRECISION,
    compression_ratio  DOUBLE PRECISION,
    human_text         TEXT,
    notes              TEXT,
    reviewed           BOOLEAN NOT NULL DEFAULT FALSE,
    reviewed_at        TIMESTAMPTZ,
    -- JSON array of {"w", "start", "end", "conf"}; NULL when the engine produced no
    -- word timings.
    words              JSONB,
    -- The plain lower-case text when the engine produces one (GigaAM); NULL otherwise.
    text_raw           TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (file_id, position)
);

CREATE INDEX idx_segments_file_id ON segments(file_id);
CREATE INDEX idx_segments_file_position ON segments(file_id, position);
CREATE INDEX idx_segments_speaker ON segments(speaker) WHERE speaker IS NOT NULL;
CREATE INDEX idx_segments_person_id ON segments(person_id) WHERE person_id IS NOT NULL;
CREATE INDEX idx_segments_reviewed ON segments(reviewed) WHERE reviewed = FALSE;
CREATE INDEX idx_segments_language ON segments(language) WHERE language IS NOT NULL;
CREATE INDEX idx_segments_text_fts ON segments USING gin (to_tsvector('simple', text));


-- ============================================================
-- Tags, annotations and collections
-- ============================================================

-- Domain-agnostic tag vocabulary
CREATE TABLE tag_definitions (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    namespace    TEXT NOT NULL,
    key          TEXT NOT NULL,
    label        TEXT NOT NULL,
    description  TEXT,
    color        TEXT,
    sort_order   INT NOT NULL DEFAULT 0,
    is_active    BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (namespace, key)
);

CREATE INDEX idx_tag_definitions_namespace ON tag_definitions(namespace);
CREATE INDEX idx_tag_definitions_active ON tag_definitions(is_active) WHERE is_active = TRUE;

-- File-level tags and metadata
CREATE TABLE file_annotations (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    file_id     UUID NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    tag_id      UUID REFERENCES tag_definitions(id) ON DELETE SET NULL,
    tag_value   TEXT,
    key         TEXT,
    value       TEXT,
    attributes  JSONB,
    source      TEXT NOT NULL DEFAULT 'human',
    confidence  DOUBLE PRECISION,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX idx_file_annotations_unique
    ON file_annotations (
        file_id,
        COALESCE(tag_id, '00000000-0000-0000-0000-000000000000'),
        COALESCE(key, ''),
        COALESCE(tag_value, '')
    );
CREATE INDEX idx_file_annotations_file_id ON file_annotations(file_id);
CREATE INDEX idx_file_annotations_tag_id ON file_annotations(tag_id) WHERE tag_id IS NOT NULL;
CREATE INDEX idx_file_annotations_key ON file_annotations(key) WHERE key IS NOT NULL;
CREATE INDEX idx_file_annotations_source ON file_annotations(source);
CREATE INDEX idx_file_annotations_attributes ON file_annotations USING gin (attributes)
    WHERE attributes IS NOT NULL;

-- Segment-level tags
CREATE TABLE segment_annotations (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    segment_id  UUID NOT NULL REFERENCES segments(id) ON DELETE CASCADE,
    file_id     UUID NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    tag_id      UUID REFERENCES tag_definitions(id) ON DELETE SET NULL,
    tag_value   TEXT,
    key         TEXT,
    value       TEXT,
    attributes  JSONB,
    char_start  INT,
    char_end    INT,
    source      TEXT NOT NULL DEFAULT 'human',
    confidence  DOUBLE PRECISION,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_segment_annotations_segment_id ON segment_annotations(segment_id);
CREATE INDEX idx_segment_annotations_file_id ON segment_annotations(file_id);
CREATE INDEX idx_segment_annotations_tag_id ON segment_annotations(tag_id) WHERE tag_id IS NOT NULL;
CREATE INDEX idx_segment_annotations_key ON segment_annotations(key) WHERE key IS NOT NULL;
CREATE INDEX idx_segment_annotations_source ON segment_annotations(source);
CREATE INDEX idx_segment_annotations_attributes ON segment_annotations USING gin (attributes)
    WHERE attributes IS NOT NULL;

-- Groups of files
CREATE TABLE collections (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name         TEXT UNIQUE NOT NULL,
    description  TEXT,
    attributes   JSONB,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE collection_files (
    collection_id  UUID NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    file_id        UUID NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    position       INT NOT NULL DEFAULT 0,
    added_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (collection_id, file_id)
);

CREATE INDEX idx_collection_files_file_id ON collection_files(file_id);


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
    ('shutdown_delay_secs', '60'),
    ('default_language', 'auto'),
    ('default_quality', 'best'),
    ('delete_source_after_complete', 'true'),
    ('extract_speaker_samples', 'true'),
    ('after_processed', 'keep_locally'),
    ('whisper_model', 'large-v3'),
    ('whisper_models_dir', ''),
    ('device', 'cuda'),
    ('compute_type', 'float16'),
    ('default_model', 'whisper-large-v3'),
    ('enabled_models', '');

INSERT INTO tag_definitions (namespace, key, label, description) VALUES
    -- Domain-agnostic
    ('domain',  'language-learning', 'Language Learning', 'Content about learning a language'),
    ('domain',  'work-meeting',      'Work Meeting',      'Professional meeting recording'),
    ('domain',  'lecture',           'Lecture',           'Educational lecture or presentation'),
    ('status',  'needs-review',      'Needs Review',      'Transcript not yet verified'),
    ('status',  'reviewed',          'Reviewed',          'Transcript verified by human'),
    ('status',  'enriched',          'Enriched',          'Metadata enrichment complete'),
    ('quality', 'high-quality',      'High Quality',      'Clean audio, accurate transcript'),
    ('quality', 'low-quality',       'Low Quality',       'Noisy audio or poor transcript'),
    -- Language learning
    ('skill', 'vocabulary',    'Vocabulary',    'New words or phrases'),
    ('skill', 'grammar',       'Grammar',       'Grammar point or pattern'),
    ('skill', 'pronunciation', 'Pronunciation', 'Pronunciation or tone practice'),
    ('level', 'beginner',      'Beginner',      'Beginner level content'),
    ('level', 'intermediate',  'Intermediate',  'Intermediate level content'),
    ('level', 'advanced',      'Advanced',      'Advanced level content'),
    ('topic', 'greeting',      'Greeting',      'Greetings and introductions'),
    ('topic', 'food',          'Food',          'Food and restaurant vocabulary'),
    ('topic', 'travel',        'Travel',        'Travel and transportation'),
    -- Work meetings
    ('meeting', 'action-item',   'Action Item',   'Agreed task or follow-up'),
    ('meeting', 'decision',      'Decision',      'Decision that was made'),
    ('meeting', 'blocker',       'Blocker',       'Blocking issue raised'),
    ('meeting', 'status-update', 'Status Update', 'Progress report on a task'),
    ('meeting', 'question',      'Question',      'Open question to be answered');
