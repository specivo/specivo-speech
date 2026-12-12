-- The schema of revision 0011_remote_engines as SQLite DDL: where a new SQLite database
-- starts (store/sqlite.py). Frozen like an applied revision: never edit it. A schema change
-- is a new Alembic revision, which runs on SQLite too.
-- Each statement ends with ";" at the end of a line.

CREATE TABLE audit_log (
	id INTEGER NOT NULL,
	at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	db_role TEXT DEFAULT ('local') NOT NULL,
	tenant_id CHAR(32),
	actor_kind TEXT NOT NULL,
	actor_key_id CHAR(32),
	action TEXT NOT NULL,
	target_kind TEXT,
	target_id TEXT,
	ip TEXT,
	request_id TEXT,
	details JSON DEFAULT '{}' NOT NULL,
	CONSTRAINT pk_audit_log PRIMARY KEY (id),
	CONSTRAINT ck_audit_log_actor_kind CHECK (actor_kind IN ('key', 'cli', 'system')),
	CONSTRAINT ck_audit_log_lengths CHECK (length(coalesce(target_kind, '')) <= 40 AND length(coalesce(target_id, '')) <= 100 AND length(coalesce(ip, '')) <= 64 AND length(coalesce(request_id, '')) <= 128)
);

CREATE INDEX ix_audit_log_tenant_id_id ON audit_log (tenant_id, id);

CREATE INDEX ix_audit_log_at ON audit_log (at);

CREATE TABLE audit_settings (
	id SMALLINT NOT NULL,
	retention_days INTEGER DEFAULT 365 NOT NULL,
	CONSTRAINT pk_audit_settings PRIMARY KEY (id),
	CONSTRAINT ck_audit_settings_one_row CHECK (id = 1),
	CONSTRAINT ck_audit_settings_retention_days CHECK (retention_days = 0 OR retention_days BETWEEN 30 AND 36500)
);

CREATE TABLE deployment_vendor_credentials (
	id CHAR(32) NOT NULL,
	vendor TEXT NOT NULL,
	label TEXT,
	endpoint TEXT NOT NULL,
	region TEXT,
	sealed_secret TEXT NOT NULL,
	created_at VARCHAR(26) NOT NULL,
	updated_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	CONSTRAINT pk_deployment_vendor_credentials PRIMARY KEY (id),
	CONSTRAINT ck_deployment_vendor_credentials_vendor_length CHECK (length(vendor) BETWEEN 1 AND 40),
	CONSTRAINT ck_deployment_vendor_credentials_label_length CHECK (label IS NULL OR length(label) <= 100),
	CONSTRAINT ck_deployment_vendor_credentials_endpoint_length CHECK (length(endpoint) BETWEEN 1 AND 2048),
	CONSTRAINT ck_deployment_vendor_credentials_region_length CHECK (region IS NULL OR length(region) BETWEEN 1 AND 40),
	CONSTRAINT uq_deployment_vendor_credentials_vendor UNIQUE (vendor)
);

CREATE TABLE tenants (
	id CHAR(32) NOT NULL,
	name TEXT NOT NULL,
	status TEXT DEFAULT 'active' NOT NULL,
	policy JSON DEFAULT '{}' NOT NULL,
	quotas JSON DEFAULT '{}' NOT NULL,
	retention JSON DEFAULT '{}' NOT NULL,
	default_language TEXT,
	created_at VARCHAR(26) NOT NULL,
	updated_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	purge_settled BOOLEAN DEFAULT false NOT NULL,
	CONSTRAINT pk_tenants PRIMARY KEY (id),
	CONSTRAINT ck_tenants_name_length CHECK (length(name) BETWEEN 1 AND 100),
	CONSTRAINT ck_tenants_status CHECK (status IN ('active', 'suspended', 'deleting', 'deleted'))
);

CREATE UNIQUE INDEX uq_tenants_name ON tenants (name) WHERE status <> 'deleted';

CREATE TABLE workers (
	id CHAR(32) NOT NULL,
	kind TEXT NOT NULL,
	pool TEXT,
	host TEXT NOT NULL,
	version TEXT NOT NULL,
	devices JSON DEFAULT '[]' NOT NULL,
	models JSON DEFAULT '[]' NOT NULL,
	installed JSON DEFAULT '[]' NOT NULL,
	state TEXT NOT NULL,
	current_job_id CHAR(32),
	started_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	heartbeat_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	encoders JSON,
	CONSTRAINT pk_workers PRIMARY KEY (id),
	CONSTRAINT ck_workers_kind CHECK (kind IN ('inference', 'media', 'housekeeper', 'realtime', 'local')),
	CONSTRAINT ck_workers_state CHECK (state IN ('starting', 'loading', 'idle', 'busy', 'draining', 'stopped', 'error'))
);

CREATE TABLE api_keys (
	id CHAR(32) NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	name TEXT NOT NULL,
	prefix TEXT NOT NULL,
	key_hash TEXT NOT NULL,
	scopes JSON NOT NULL,
	local_only BOOLEAN DEFAULT false NOT NULL,
	allowed_cidrs JSON,
	rate_limits JSON,
	expires_at VARCHAR(26),
	created_at VARCHAR(26) NOT NULL,
	last_used_at VARCHAR(26),
	revoked_at VARCHAR(26),
	remote_allowed BOOLEAN DEFAULT false NOT NULL,
	CONSTRAINT pk_api_keys PRIMARY KEY (id),
	CONSTRAINT uq_api_keys_key_hash UNIQUE (key_hash),
	CONSTRAINT uq_api_keys_prefix UNIQUE (prefix),
	CONSTRAINT uq_api_keys_tenant_id_id UNIQUE (tenant_id, id),
	CONSTRAINT uq_api_keys_tenant_id_name UNIQUE (tenant_id, name),
	CONSTRAINT ck_api_keys_key_hash_length CHECK (length(key_hash) = 64),
	CONSTRAINT ck_api_keys_name_length CHECK (length(name) BETWEEN 1 AND 100),
	CONSTRAINT fk_api_keys_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE TABLE deletion_receipts (
	id CHAR(32) NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	cause TEXT NOT NULL,
	key_id CHAR(32),
	job_id CHAR(32),
	file_ids JSON NOT NULL,
	blobs INTEGER DEFAULT 0 NOT NULL,
	blobs_removed INTEGER DEFAULT 0 NOT NULL,
	created_at VARCHAR(26) NOT NULL,
	completed_at VARCHAR(26),
	transcript_ids JSON DEFAULT '[]' NOT NULL,
	job_ids JSON DEFAULT '[]' NOT NULL,
	counts JSON,
	CONSTRAINT pk_deletion_receipts PRIMARY KEY (id),
	CONSTRAINT uq_deletion_receipts_tenant_id_id UNIQUE (tenant_id, id),
	CONSTRAINT ck_deletion_receipts_cause CHECK (cause IN ('api', 'delete_source', 'retention', 'job_delete', 'expiry', 'purge')),
	CONSTRAINT ck_deletion_receipts_blobs CHECK (blobs >= 0 AND blobs_removed >= 0 AND blobs_removed <= blobs),
	CONSTRAINT fk_deletion_receipts_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE TABLE files (
	id CHAR(32) NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	status TEXT DEFAULT 'pending' NOT NULL,
	role TEXT DEFAULT 'source' NOT NULL,
	blob_key TEXT,
	bytes INTEGER,
	sha256 TEXT,
	media JSON,
	derived_from_id CHAR(32),
	filename TEXT,
	client_ref TEXT,
	metadata JSON,
	expires_at VARCHAR(26),
	deleted_at VARCHAR(26),
	created_at VARCHAR(26) NOT NULL,
	updated_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	keep_after_use_secs INTEGER,
	expiry_notice_for VARCHAR(26),
	CONSTRAINT pk_files PRIMARY KEY (id),
	CONSTRAINT uq_files_tenant_id_id UNIQUE (tenant_id, id),
	CONSTRAINT fk_files_tenant_id_derived_from_id_files FOREIGN KEY(tenant_id, derived_from_id) REFERENCES files (tenant_id, id) ON DELETE RESTRICT,
	CONSTRAINT ck_files_status CHECK (status IN ('pending', 'ready', 'failed', 'deleted')),
	CONSTRAINT ck_files_role CHECK (role IN ('source', 'recognition', 'converted', 'edited')),
	CONSTRAINT ck_files_ready_has_blob CHECK (status <> 'ready' OR blob_key IS NOT NULL),
	CONSTRAINT ck_files_deleted_at CHECK ((status = 'deleted') = (deleted_at IS NOT NULL)),
	CONSTRAINT ck_files_client_ref_length CHECK (client_ref IS NULL OR length(client_ref) <= 200),
	CONSTRAINT fk_files_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE INDEX ix_files_expires_at ON files (expires_at) WHERE status <> 'deleted' AND expires_at IS NOT NULL;

CREATE INDEX ix_files_tenant_id_client_ref_id ON files (tenant_id, client_ref, id) WHERE client_ref IS NOT NULL;

CREATE UNIQUE INDEX uq_files_recognition_copy ON files (tenant_id, derived_from_id) WHERE role = 'recognition' AND status <> 'deleted';

CREATE INDEX ix_files_tenant_id_derived_from_id ON files (tenant_id, derived_from_id) WHERE derived_from_id IS NOT NULL;

CREATE INDEX ix_files_deleted_at ON files (deleted_at) WHERE status = 'deleted';

CREATE TABLE idempotency_keys (
	tenant_id CHAR(32) NOT NULL,
	operation TEXT NOT NULL,
	"key" TEXT NOT NULL,
	request_hash TEXT NOT NULL,
	state TEXT NOT NULL,
	lock_token CHAR(32),
	locked_until VARCHAR(26),
	resource_type TEXT,
	resource_id CHAR(32),
	response_status SMALLINT,
	created_at VARCHAR(26) NOT NULL,
	expires_at VARCHAR(26) NOT NULL,
	CONSTRAINT pk_idempotency_keys PRIMARY KEY (tenant_id, operation, "key"),
	CONSTRAINT ck_idempotency_keys_state CHECK (state IN ('in_progress', 'completed')),
	CONSTRAINT ck_idempotency_keys_operation_length CHECK (length(operation) BETWEEN 1 AND 64),
	CONSTRAINT ck_idempotency_keys_key_length CHECK (length(key) BETWEEN 1 AND 200),
	CONSTRAINT ck_idempotency_keys_lock_while_in_progress CHECK (state <> 'in_progress' OR (lock_token IS NOT NULL AND locked_until IS NOT NULL)),
	CONSTRAINT ck_idempotency_keys_resource_when_completed CHECK (state <> 'completed' OR (resource_id IS NOT NULL AND resource_type IS NOT NULL AND response_status IS NOT NULL)),
	CONSTRAINT fk_idempotency_keys_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE INDEX ix_idempotency_keys_expires_at ON idempotency_keys (expires_at);

CREATE TABLE outbox_events (
	id CHAR(32) NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	type TEXT NOT NULL,
	subject_id CHAR(32),
	payload JSON NOT NULL,
	created_at VARCHAR(26) NOT NULL,
	dispatched_at VARCHAR(26),
	endpoint_id CHAR(32),
	CONSTRAINT pk_outbox_events PRIMARY KEY (id),
	CONSTRAINT uq_outbox_events_tenant_id_id UNIQUE (tenant_id, id),
	CONSTRAINT fk_outbox_events_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE INDEX ix_outbox_events_undispatched ON outbox_events (id) WHERE dispatched_at IS NULL;

CREATE TABLE usage_records (
	id INTEGER NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	key_id CHAR(32),
	job_id CHAR(32),
	at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	kind TEXT NOT NULL,
	model_id TEXT,
	location TEXT DEFAULT 'local' NOT NULL,
	vendor TEXT,
	audio_ms INTEGER DEFAULT 0 NOT NULL,
	compute_ms INTEGER DEFAULT 0 NOT NULL,
	device TEXT,
	bytes_in INTEGER,
	bytes_out INTEGER,
	cost_micros INTEGER,
	currency TEXT,
	cost_estimated BOOLEAN DEFAULT false NOT NULL,
	vendor_request_id TEXT,
	call_failed BOOLEAN DEFAULT false NOT NULL,
	CONSTRAINT pk_usage_records PRIMARY KEY (id),
	CONSTRAINT ck_usage_records_location CHECK (location IN ('local', 'remote')),
	CONSTRAINT ck_usage_records_vendor_request_id_length CHECK (vendor_request_id IS NULL OR length(vendor_request_id) <= 128),
	CONSTRAINT ck_usage_records_currency CHECK (currency IS NULL OR length(currency) = 3),
	CONSTRAINT fk_usage_records_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE INDEX ix_usage_records_tenant_id_at ON usage_records (tenant_id, at);

CREATE TABLE vendor_credentials (
	id CHAR(32) NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	vendor TEXT NOT NULL,
	label TEXT,
	endpoint TEXT NOT NULL,
	region TEXT,
	sealed_secret TEXT NOT NULL,
	created_at VARCHAR(26) NOT NULL,
	updated_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	CONSTRAINT pk_vendor_credentials PRIMARY KEY (id),
	CONSTRAINT ck_vendor_credentials_vendor_length CHECK (length(vendor) BETWEEN 1 AND 40),
	CONSTRAINT ck_vendor_credentials_label_length CHECK (label IS NULL OR length(label) <= 100),
	CONSTRAINT ck_vendor_credentials_endpoint_length CHECK (length(endpoint) BETWEEN 1 AND 2048),
	CONSTRAINT ck_vendor_credentials_region_length CHECK (region IS NULL OR length(region) BETWEEN 1 AND 40),
	CONSTRAINT uq_vendor_credentials_tenant_id_id UNIQUE (tenant_id, id),
	CONSTRAINT uq_vendor_credentials_tenant_id_vendor UNIQUE (tenant_id, vendor),
	CONSTRAINT fk_vendor_credentials_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE TABLE webhook_endpoints (
	id CHAR(32) NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	url TEXT NOT NULL,
	description TEXT,
	events JSON NOT NULL,
	enabled BOOLEAN DEFAULT true NOT NULL,
	disabled_reason TEXT,
	secret TEXT NOT NULL,
	previous_secret TEXT,
	previous_secret_expires_at VARCHAR(26),
	failing_since VARCHAR(26),
	created_at VARCHAR(26) NOT NULL,
	updated_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	is_default BOOLEAN DEFAULT false NOT NULL,
	CONSTRAINT pk_webhook_endpoints PRIMARY KEY (id),
	CONSTRAINT uq_webhook_endpoints_tenant_id_id UNIQUE (tenant_id, id),
	CONSTRAINT ck_webhook_endpoints_url_length CHECK (length(url) BETWEEN 1 AND 2048),
	CONSTRAINT ck_webhook_endpoints_description_length CHECK (description IS NULL OR length(description) <= 200),
	CONSTRAINT ck_webhook_endpoints_disabled_reason CHECK (disabled_reason IS NULL OR disabled_reason IN ('api', 'failing')),
	CONSTRAINT ck_webhook_endpoints_enabled_reason CHECK (enabled = (disabled_reason IS NULL)),
	CONSTRAINT ck_webhook_endpoints_previous_secret CHECK ((previous_secret IS NULL) = (previous_secret_expires_at IS NULL)),
	CONSTRAINT fk_webhook_endpoints_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX uq_webhook_endpoints_default ON webhook_endpoints (tenant_id) WHERE is_default;

CREATE TABLE jobs (
	id CHAR(32) NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	key_id CHAR(32),
	type TEXT NOT NULL,
	status TEXT DEFAULT 'queued' NOT NULL,
	stage TEXT,
	pool TEXT DEFAULT 'media' NOT NULL,
	priority SMALLINT DEFAULT 5 NOT NULL,
	request JSON NOT NULL,
	"plan" JSON,
	stages JSON,
	primary_model_id TEXT,
	input_file_id CHAR(32),
	progress REAL,
	attempts INTEGER DEFAULT 0 NOT NULL,
	max_attempts INTEGER DEFAULT 3 NOT NULL,
	run_after VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	claimed_by CHAR(32),
	lease_expires_at VARCHAR(26),
	handbacks INTEGER DEFAULT 0 NOT NULL,
	lease_losses INTEGER DEFAULT 0 NOT NULL,
	handovers INTEGER DEFAULT 0 NOT NULL,
	cancel_requested BOOLEAN DEFAULT false NOT NULL,
	result JSON,
	error JSON,
	warnings JSON,
	client_ref TEXT,
	metadata JSON,
	created_at VARCHAR(26) NOT NULL,
	updated_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	started_at VARCHAR(26),
	finished_at VARCHAR(26),
	retain_secs INTEGER,
	expires_at VARCHAR(26),
	audio_ms INTEGER,
	trace_parent TEXT,
	webhook_endpoint_id CHAR(32),
	CONSTRAINT pk_jobs PRIMARY KEY (id),
	CONSTRAINT uq_jobs_tenant_id_id UNIQUE (tenant_id, id),
	CONSTRAINT fk_jobs_tenant_id_key_id_api_keys FOREIGN KEY(tenant_id, key_id) REFERENCES api_keys (tenant_id, id),
	CONSTRAINT fk_jobs_tenant_id_input_file_id_files FOREIGN KEY(tenant_id, input_file_id) REFERENCES files (tenant_id, id) ON DELETE RESTRICT,
	CONSTRAINT ck_jobs_type CHECK (type IN ('transcription', 'conversion', 'edit')),
	CONSTRAINT ck_jobs_status CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
	CONSTRAINT ck_jobs_priority CHECK (priority BETWEEN 0 AND 9),
	CONSTRAINT ck_jobs_claimed_while_running CHECK ((status = 'running') = (claimed_by IS NOT NULL)),
	CONSTRAINT ck_jobs_lease_while_running CHECK ((status = 'running') = (lease_expires_at IS NOT NULL)),
	CONSTRAINT ck_jobs_finished_at CHECK ((status IN ('succeeded', 'failed', 'cancelled')) = (finished_at IS NOT NULL)),
	CONSTRAINT ck_jobs_attempts CHECK (attempts >= 0 AND max_attempts >= 1 AND attempts <= max_attempts),
	CONSTRAINT ck_jobs_client_ref_length CHECK (client_ref IS NULL OR length(client_ref) <= 200),
	CONSTRAINT ck_jobs_pool_length CHECK (length(pool) BETWEEN 1 AND 40),
	CONSTRAINT ck_jobs_counters CHECK (handbacks >= 0 AND lease_losses >= 0 AND handovers >= 0),
	CONSTRAINT ck_jobs_expires_at CHECK (expires_at IS NULL OR finished_at IS NOT NULL),
	CONSTRAINT fk_jobs_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE INDEX ix_jobs_tenant_id_input_file_id ON jobs (tenant_id, input_file_id) WHERE input_file_id IS NOT NULL;

CREATE INDEX ix_jobs_tenant_id_id_open ON jobs (tenant_id, id) WHERE status IN ('queued', 'running');

CREATE INDEX ix_jobs_claim ON jobs (pool, priority DESC, run_after, id) WHERE status = 'queued';

CREATE INDEX ix_jobs_tenant_id_client_ref_id ON jobs (tenant_id, client_ref, id) WHERE client_ref IS NOT NULL;

CREATE INDEX ix_jobs_running ON jobs (tenant_id) WHERE status = 'running';

CREATE INDEX ix_jobs_expires_at ON jobs (expires_at) WHERE expires_at IS NOT NULL;

CREATE TABLE url_fetches (
	id CHAR(32) NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	sealed_url TEXT,
	host TEXT NOT NULL,
	status TEXT DEFAULT 'pending' NOT NULL,
	attempts INTEGER DEFAULT 0 NOT NULL,
	next_attempt_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	lease_token CHAR(32),
	lease_expires_at VARCHAR(26),
	last_error TEXT,
	last_status_code SMALLINT,
	finished_at VARCHAR(26),
	created_at VARCHAR(26) NOT NULL,
	updated_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	CONSTRAINT pk_url_fetches PRIMARY KEY (id),
	CONSTRAINT uq_url_fetches_tenant_id_id UNIQUE (tenant_id, id),
	CONSTRAINT fk_url_fetches_tenant_id_id_files FOREIGN KEY(tenant_id, id) REFERENCES files (tenant_id, id) ON DELETE CASCADE,
	CONSTRAINT ck_url_fetches_status CHECK (status IN ('pending', 'succeeded', 'failed')),
	CONSTRAINT ck_url_fetches_attempts CHECK (attempts >= 0),
	CONSTRAINT ck_url_fetches_finished_at CHECK ((status = 'pending') = (finished_at IS NULL)),
	CONSTRAINT ck_url_fetches_sealed_url_cleared CHECK (status = 'pending' OR sealed_url IS NULL),
	CONSTRAINT ck_url_fetches_lease CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
	CONSTRAINT ck_url_fetches_host_length CHECK (length(host) BETWEEN 1 AND 255),
	CONSTRAINT ck_url_fetches_last_error_length CHECK (last_error IS NULL OR length(last_error) <= 64)
);

CREATE INDEX ix_url_fetches_due ON url_fetches (next_attempt_at) WHERE status = 'pending';

CREATE TABLE webhook_deliveries (
	id CHAR(32) NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	endpoint_id CHAR(32) NOT NULL,
	event_id CHAR(32) NOT NULL,
	event_type TEXT NOT NULL,
	subject_id CHAR(32),
	body TEXT NOT NULL,
	status TEXT DEFAULT 'pending' NOT NULL,
	attempts INTEGER DEFAULT 0 NOT NULL,
	next_attempt_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	lease_token CHAR(32),
	lease_expires_at VARCHAR(26),
	last_attempt_at VARCHAR(26),
	last_status_code SMALLINT,
	last_error TEXT,
	last_response TEXT,
	delivered_at VARCHAR(26),
	redelivery_of CHAR(32),
	created_at VARCHAR(26) NOT NULL,
	updated_at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	CONSTRAINT pk_webhook_deliveries PRIMARY KEY (id),
	CONSTRAINT uq_webhook_deliveries_tenant_id_id UNIQUE (tenant_id, id),
	CONSTRAINT fk_webhook_deliveries_tenant_id_endpoint_id_webhook_endpoints FOREIGN KEY(tenant_id, endpoint_id) REFERENCES webhook_endpoints (tenant_id, id) ON DELETE CASCADE,
	CONSTRAINT ck_webhook_deliveries_status CHECK (status IN ('pending', 'succeeded', 'failed')),
	CONSTRAINT ck_webhook_deliveries_attempts CHECK (attempts >= 0),
	CONSTRAINT ck_webhook_deliveries_delivered_at CHECK ((status = 'succeeded') = (delivered_at IS NOT NULL)),
	CONSTRAINT ck_webhook_deliveries_lease CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL)),
	CONSTRAINT ck_webhook_deliveries_last_response_length CHECK (last_response IS NULL OR length(last_response) <= 200),
	CONSTRAINT ck_webhook_deliveries_event_type_length CHECK (length(event_type) BETWEEN 1 AND 64)
);

CREATE UNIQUE INDEX uq_webhook_deliveries_event ON webhook_deliveries (tenant_id, endpoint_id, event_id) WHERE redelivery_of IS NULL;

CREATE INDEX ix_webhook_deliveries_due ON webhook_deliveries (next_attempt_at) WHERE status = 'pending';

CREATE INDEX ix_webhook_deliveries_tenant_id_endpoint_id_id ON webhook_deliveries (tenant_id, endpoint_id, id);

CREATE INDEX ix_webhook_deliveries_tenant_id_subject_id_id ON webhook_deliveries (tenant_id, subject_id, id) WHERE subject_id IS NOT NULL;

CREATE TABLE job_events (
	id INTEGER NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	job_id CHAR(32) NOT NULL,
	at VARCHAR(26) DEFAULT ((strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')) NOT NULL,
	kind TEXT NOT NULL,
	data JSON,
	CONSTRAINT pk_job_events PRIMARY KEY (id),
	CONSTRAINT fk_job_events_tenant_id_job_id_jobs FOREIGN KEY(tenant_id, job_id) REFERENCES jobs (tenant_id, id) ON DELETE CASCADE,
	CONSTRAINT ck_job_events_kind_length CHECK (length(kind) BETWEEN 1 AND 64)
);

CREATE INDEX ix_job_events_tenant_id_job_id_id ON job_events (tenant_id, job_id, id);

CREATE TABLE transcripts (
	id CHAR(32) NOT NULL,
	tenant_id CHAR(32) NOT NULL,
	job_id CHAR(32) NOT NULL,
	blob_key TEXT NOT NULL,
	bytes INTEGER NOT NULL,
	sha256 TEXT NOT NULL,
	json_bytes INTEGER NOT NULL,
	format_version SMALLINT NOT NULL,
	languages JSON,
	duration_ms INTEGER,
	segment_count INTEGER,
	complete BOOLEAN DEFAULT true NOT NULL,
	expires_at VARCHAR(26),
	created_at VARCHAR(26) NOT NULL,
	deleted_at VARCHAR(26),
	deleted_by TEXT,
	CONSTRAINT pk_transcripts PRIMARY KEY (id),
	CONSTRAINT uq_transcripts_tenant_id_id UNIQUE (tenant_id, id),
	CONSTRAINT ck_transcripts_deleted_by CHECK (deleted_by IS NULL OR deleted_by IN ('expiry', 'api')),
	CONSTRAINT ck_transcripts_deleted_at CHECK ((deleted_at IS NULL) = (deleted_by IS NULL)),
	CONSTRAINT fk_transcripts_tenant_id_job_id_jobs FOREIGN KEY(tenant_id, job_id) REFERENCES jobs (tenant_id, id) ON DELETE CASCADE,
	CONSTRAINT fk_transcripts_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
);

CREATE INDEX ix_transcripts_tenant_id_job_id ON transcripts (tenant_id, job_id);

CREATE INDEX ix_transcripts_expires_at ON transcripts (expires_at) WHERE deleted_at IS NULL AND expires_at IS NOT NULL;

INSERT INTO audit_settings (id, retention_days) VALUES (1, 365);
