# The audit log

Added in 0.3.0. One row per change an operator, a key or the service itself made, written in the
same transaction as the change: a change and its row commit together or not at all. Four actions
are written after the fact instead, in a transaction of their own: `schema.migrated` (once the
migration committed), `retention.run` (a summary of one run), and `auth.throttled` and
`auth.throttle_suppressed` (no change at all).

## What a row holds

| Field | Meaning |
|---|---|
| `id` | Increases with every row; the log's order. Set by the database |
| `at` | When, on the database's clock. Set by the database |
| `db_role` | The database role that wrote the row (`current_user`): which process did it. Set by the database |
| `actor_kind` | `key` (an API request), `cli` (an operator's `specivo-speech` command), `system` (the housekeeper, the key check's throttle) |
| `actor_key_id` | The API key of the request (`key` only) |
| `tenant_id` | The tenant the action concerns; empty for deployment-wide actions |
| `action` | What happened, below |
| `target_kind`, `target_id` | What it concerns: `tenant`, `key`, `key_prefix`, `webhook_endpoint`, `file`, `transcript`, `job` and its id |
| `ip` | The client address as the API saw it (after a trusted proxy's forwarding header) |
| `request_id` | The request's id. A client may choose it (`X-Request-Id`): use it to find log lines, not as proof |
| `details` | Per action, an allow-list of keys: ids, counts, booleans, setting names |

A row never holds transcript text, file names, URLs, client references, metadata, secrets, or
tenant and key names (a purge scrubs a tenant's name; its audit rows must not keep it).
`store.repos.audit` refuses any other detail. Every row is also written to the log of the process
(logger `audit`), a copy outside the database.

## Actions

There are 26 actions. A client reading the log should accept actions it does not know: more
may be added.

| Action | Written by | Details |
|---|---|---|
| `tenant.created`, `tenant.suspended`, `tenant.activated` | `specivo-speech tenants` (`tenant.created` also by `keys create --create-tenant`) | `default_language` |
| `tenant.settings_changed` | `tenants set` | `quotas`, `retention` (names and values), `egress_allow_cidrs` (a list of networks, or `"default"`) |
| `tenant.purge_requested` | `tenants purge` | |
| `tenant.purged` | housekeeper | `receipt_id`, `counts`, `blobs`; a second row when a later sweep removed what the first left behind |
| `key.created`, `key.revoked`, `key.limit_changed` | `specivo-speech keys` | `prefix`, `scopes`, `operator`, `expires_in_days`, `requests_per_minute` |
| `webhook_endpoint.created`, `.updated` | API | `events`, `fields` (the names of the fields that changed, never their values), `enabled`, `default` |
| `webhook_endpoint.deleted` | API | |
| `webhook_endpoint.secret_rotated` | API | `previous_revoked` (the rotation also revoked the old secret) |
| `webhook_endpoint.previous_secret_revoked` | API (`POST .../revoke-previous-secret`; nothing is written when there was no previous secret) | |
| `webhook_endpoint.auto_disabled` | housekeeper | `failing_days` |
| `file.deleted`, `job.deleted` | API | `receipt_id`, `files` |
| `transcript.deleted` | API | `receipt_id` |
| `auth.throttled` | API, realtime worker | `wait_secs`; at most one row per client address (IPv6: per /64) a minute, and 30 rows a minute per process |
| `auth.throttle_suppressed` | API, realtime worker | `rows`: how many `auth.throttled` rows the cap held back in the last minute |
| `audit_log.read` | API | the filters, `limit`, `rows` |
| `audit_log.expired` | the expiry function | `rows`, `retention_days` |
| `audit_log.retention_changed` | `specivo-speech audit retention` | `retention_days` |
| `retention.run` | housekeeper | what one retention run deleted; only a run that deleted something or failed |
| `schema.migrated` | `specivo-speech migrate` | `from_revision`, `to_revision` |
| `roles.granted` | `specivo-speech roles grant` | `roles`, `created`, `passwords_set` (role names) |

Deletions by expiry are not audited row by row: their deletion receipts are their record, and
the run's `retention.run` row counts them.

## Reading it

- `GET /v1/admin/audit-log` with an `operator` key: newest first, filters `tenant_id`, `action`,
  `since`, `until`, paging with `limit` and `cursor`. Every read adds an `audit_log.read` row. A
  tenant's `admin` key gets 403.
- `specivo-speech audit list [--tenant ID] [--action A] [--since T] [--until T] [--limit N] [--json]`
  as the schema owner.

## Who may write and delete

The process roles ([Database roles](database-roles.md)) may insert rows, and only the columns
the database does not set: they cannot choose `id`, `at` or `db_role`, and none of them may
update, delete or truncate. Only the API reads it.

A process role chooses `actor_kind`, `action` and the rest itself: a process taken over could
write a row that looks like an operator's command. `db_role` it cannot choose; read a row's
origin from it (operator commands run as the schema owner).

Rows go only through `audit_log_expire(batch)`, a `SECURITY DEFINER` function of the schema
owner with a fixed `search_path`, which the housekeeper's role alone may run: it deletes rows
older than `audit_settings.retention_days` (365 by default; 0 keeps every row; never less than 30
days), at most `batch` (1 to 10 000) a call, and records an `audit_log.expired` row. The
housekeeper calls it as the last step of every retention run. Only the schema owner reads or
changes the retention: `specivo-speech audit retention [DAYS]`.

The schema owner (and a superuser) can still change the table; the log protects against the
processes, not against whoever holds the owner's password. Keep that password off the service
hosts, and ship the `audit` log lines to a store of their own when you need a copy the database
cannot change.

## What's next

- [Database roles](database-roles.md)
- [Tenants and keys](tenants-and-keys.md)
