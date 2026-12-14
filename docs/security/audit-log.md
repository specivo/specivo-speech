# The audit log

Added in 0.3.0. One row per change an operator, a key or the service itself made, written in the
same transaction as the change: a change and its row commit together or not at all. Five actions
are written after the fact instead, in a transaction of their own: `schema.migrated` (once the
migration committed), `retention.run` (a summary of one run), and `auth.throttled`,
`auth.throttle_suppressed` and `media.tool_killed` (no change at all).

## What a row holds

| Field | Meaning |
|---|---|
| `id` | Increases with every row; the log's order. Set by the database |
| `at` | When, on the database's clock. Set by the database |
| `db_role` | The database role that wrote the row (`current_user`): which process did it. Set by the database |
| `actor_kind` | `key` (an API request), `cli` (an operator's `specivo-speech` command), `system` (the service itself: the housekeeper, the key check's throttle, the daemons) |
| `actor_key_id` | The API key of the request (`key` only) |
| `tenant_id` | The tenant the action concerns; empty for deployment-wide actions |
| `action` | What happened, below |
| `target_kind`, `target_id` | What it concerns: `tenant`, `key`, `webhook_endpoint`, `file`, `transcript`, `job` and its id. A key is named by its id throughout, with its public prefix in `details`; rows written before 0.4.0 may have the target kind `key_prefix` with the prefix as the id |
| `ip` | The client address as the API saw it (after a trusted proxy's forwarding header). Cleared in a tenant's rows when the tenant is purged |
| `request_id` | The request's id. A client may choose it (`X-Request-Id`): use it to find log lines, not as proof |
| `details` | Per action, an allow-list of keys: ids, counts, booleans, setting names |

A row never holds transcript text, file names, URLs, client references, metadata, secrets, or
tenant and key names (a purge scrubs a tenant's name; its audit rows must not keep it).
`store.repos.audit` refuses any other detail. Every row is also written to the log of the process
(logger `audit`), a copy outside the database.

## Actions

A client reading the log should accept actions it does not know: more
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
| `media.tool_killed` | a daemon with the media pool (added in 0.4.0) | `limit`: which limit the tool was killed for passing (`cpu`, `memory`, `output`, `timeout`). The target is the job, never the file or its name; at most 10 rows an hour for a tenant |
| `audit_log.read` | API | the filters, `limit`, `rows` |
| `audit_log.expired` | the expiry function | `rows`, `retention_days` |
| `audit_log.addresses_cleared` | the function that clears them (added in 0.4.0) | `rows`: how many rows of the tenant lost their `ip` |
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
- `specivo-speech audit list [--tenant NAME|ID] [--action A] [--since T] [--until T] [--limit N] [--json]`
  as the schema owner. `--tenant` shows one tenant's rows only (since 0.4.0 by name too; a purged
  tenant has no name, use its id), for example to answer that tenant's question about its keys.

## Who may write and delete

The process roles ([Database roles](database-roles.md)) may insert rows, and only the columns
the database does not set: they cannot choose `id`, `at` or `db_role`, and none of them may
update, delete or truncate. Only the API reads it.

Since 0.4.0 PostgreSQL itself refuses the actor kind `cli` from anyone but the schema owner (a
trigger on the table; a superuser passes too), so a process taken over cannot write a row that
looks like an operator's command. It still chooses `action` and the rest of a `key` or `system`
row itself; `db_role`, which it cannot choose, says which process wrote a row.

The media worker, which opens clients' files, may not insert at all. It runs one function of the
schema owner, `audit_media_tool_killed`, which writes a `media.tool_killed` row for a running job
of the tenant, with one of four fixed reasons and at most 10 times an hour for a tenant.

A row never changes, with one exception: when a tenant is purged, the housekeeper clears `ip` in
its rows through `audit_log_clear_addresses(tenant)`, another function of the schema owner. The
address of an operator who acted on the tenant over the API goes too; the key id and the time stay.

- **Enforced by the database:** the function can only empty `ip`, only in the rows of the one
  tenant named, and only while that tenant's status is `deleting` or `deleted`. It writes an
  `audit_log.addresses_cleared` row (tenant, count, the calling role) in the same transaction, and
  no process can skip, change or delete that row.
- **Only made evident:** that the tenant was really purged. The housekeeper's role may set a
  tenant's status itself, so whoever takes over the housekeeper can clear the addresses of any
  tenant, but not without leaving that row. A sign of this is an
  `audit_log.addresses_cleared` row for a tenant that has no `tenant.purge_requested` row of the
  kind `cli`, which only the schema owner can write.

Rows go only through `audit_log_expire(batch)`, a `SECURITY DEFINER` function of the schema
owner with a fixed `search_path`, which the housekeeper's role alone may run: it deletes rows
older than `audit_settings.retention_days` (365 by default; 0 keeps every row; never less than 30
days), at most `batch` (1 to 10 000) a call, and records an `audit_log.expired` row. The
housekeeper calls it near the end of every retention run. Only the schema owner reads or
changes the retention: `specivo-speech audit retention [DAYS]`.

The [local profile](../operators/local-profile.md) (SQLite) has none of this protection: one
process and one operating system user own the file, with no roles, triggers or functions. The
service does the same there itself (expiry after the retention, cleared addresses, the hourly cap),
but nothing stops whoever can open the file.

The schema owner (and a superuser) can still change the table; the log protects against the
processes, not against whoever holds the owner's password. Keep that password off the service
hosts, and ship the `audit` log lines to a store of their own when you need a copy the database
cannot change.

## What's next

- [Database roles](database-roles.md)
- [Tenants and keys](tenants-and-keys.md)
