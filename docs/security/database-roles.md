# Database roles

Added in 0.3.0. Each process connects to PostgreSQL as a role of its own, with only the rights it
needs. A media worker taken over through a hostile file can then read no API key, webhook endpoint
or vendor credential, and no process can change the schema or rewrite the audit log.

## The roles

The schema owner (the role that runs `specivo-speech migrate`) owns the tables and runs the
operator's commands (`keys`, `tenants`, `retention`, `audit`, `roles`). The services connect as:

| Role | Process | May |
|---|---|---|
| `speech_api` | the API | read keys and record their use (`last_used_at` only); read tenants and lock a tenant's row (admission, webhook endpoint creates); files, jobs, job events, transcripts (read, mark deleted), deletion receipts, idempotency keys, webhook endpoints and deliveries, the bucket of webhook sends (`webhook_send_buckets`, no delete), fetches by URL (`url_fetches`, no delete), vendor credentials (without the sealed secret; it may write a tenant's, not the deployment's), outbox events (insert); read usage records (`GET /v1/usage`, `GET /v1/quotas`) and workers; read and append the audit log |
| `speech_worker` | a daemon with the inference pool (or both pools) | jobs (read, update), files, job events, transcripts (read, insert, mark deleted), deletion receipts, usage records and outbox events (insert, only the columns it fills: not the time of a usage record, nor whether an event was sent), workers; read tenants and lock a tenant's row; append to the audit log; read vendor credentials and five columns of the keys (id, tenant, whether remote engines are allowed, revoked, expires), for [remote engines](../operators/remote-engines.md); run `audit_media_tool_killed` |
| `speech_media` | a daemon with the media pool only | the same as `speech_worker` (since 0.4.0 with transcripts, which an edit carries onto its output, but not their checksums) without API keys, vendor credentials, the columns of a remote call in usage records (vendor, cost), and inserts into the audit log |
| `speech_realtime` | the realtime worker | read keys and record their use; tenants read only; usage records; its calls in flight (`recognize_calls`); append to the audit log |
| `speech_housekeeper` | the housekeeper | expiry and purges (delete on the tenant tables; it is the only role that may delete usage records, and does so only past their window), fetches by URL, webhook delivery and the outbox (it inserts the `file.deleted`, `transcript.deleted`, `job.deleted` and `file.expiring` events it causes), the blob sweep, the sweeps' run leases (`service_leases`: take, renew, give back, never delete), the queue gauges, workers; append to the audit log; run `audit_log_expire` and `audit_log_clear_addresses` |

Grants go by table and column, not by row: a daemon serves every tenant, so its role can write a
job, a usage record or an event for any of them. What a taken-over media worker cannot do is read
keys, backdate usage, invent costs or mark an event as sent. It can add a transcript and mark any
transcript deleted, and it can change the rows its jobs change (jobs, files).

Since 0.4.0 a media worker reads and writes transcripts: an edit with `retime_transcript_id` makes the
transcript of its output. It reads a transcript's ids, size, place in the blob store and whether it
was deleted, not its checksum (which could confirm a guessed text). It may insert a transcript and
mark one deleted (with its checksum cleared), and change nothing else of an existing row: not its
expiry, not its place in the blob store. The
tools that open clients' files run in their own sandbox with a scrubbed environment
([The media sandbox](media-sandbox.md)); the rights are the worker process's.

The exact matrix, column by column, is `MATRIX` in `src/specivo_speech/store/roles.py`. None of
the roles has DDL, `TRUNCATE`, `REFERENCES` or `TRIGGER` rights; each is created `LOGIN
NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT`. The test suite checks
the matrix both ways: every statement each process runs in the tests is within its role's
rights, and PostgreSQL refuses each role what the matrix leaves out.

`DB_ROLE_PREFIX` (default `speech_`) names them; roles are cluster-wide, so two deployments on one
PostgreSQL server need different prefixes.

## Creating and granting

```
# As the schema owner (CREATEROLE needed for --create):
SPEECH_DB_PASSWORD_API=... SPEECH_DB_PASSWORD_WORKER=... SPEECH_DB_PASSWORD_MEDIA=... \
SPEECH_DB_PASSWORD_REALTIME=... SPEECH_DB_PASSWORD_HOUSEKEEPER=... \
  specivo-speech roles grant --create
specivo-speech roles list          # each role: ok, missing, or how its rights differ
specivo-speech roles grant --rotate  # new passwords (from the same variables)
specivo-speech roles sql           # the SQL for a DBA, without passwords
specivo-speech roles grant --create --pgbouncer-userlist FILE   # and write PgBouncer's auth_file
specivo-speech roles sql --pgbouncer-auth-query                 # SQL for PgBouncer's auth_query
```

The schema owner's commands connect over `MIGRATION_DATABASE_URL` (else `DATABASE_URL`), never
through a pooler's user list: the owner is never a PgBouncer user.

A password comes from the file `SPEECH_DB_PASSWORD_<ROLE>_FILE` names
([secrets from files](../operators/settings.md#secrets-from-files)) or from
`SPEECH_DB_PASSWORD_<ROLE>`. When both are set, the file wins. A role
being created without one gets a random password, printed once, but only when the command runs
on a terminal; an existing role's password is never replaced by one nobody asked for. The command turns a password
into a SCRAM-SHA-256 verifier itself: the server, its statement log and `pg_stat_statements`
never see the password.

`grant` revokes everything a role holds on the schema, then grants the matrix, in one
transaction. When the connected role owns the database it also revokes `CONNECT` and
`TEMPORARY` on it from `PUBLIC` and grants `CONNECT` to the roles. `specivo-speech migrate` grants
again after every upgrade to the roles that exist, so a new table gets its rights with the
migration that adds it.

## PgBouncer

PgBouncer in front of the database checks each role's password itself. `--pgbouncer-userlist
FILE` sets every role's password (each existing role needs its variable) and writes the same
SCRAM verifiers to `FILE`, PgBouncer's `auth_file`: mode `0600`, replaced atomically, with lines
of other users kept. PgBouncer logs in to the server with SCRAM pass-through, so it never holds a
password in clear. A verifier already in the file that matches the password is kept, so a
running PgBouncer is not disturbed. The alternative, `roles sql --pgbouncer-auth-query`, prints a
`SECURITY DEFINER` lookup function that returns the verifiers of this deployment's five roles
only, callable by a lookup role alone. Details on
[The database](../operators/database.md#pgbouncer-authentication).

## Running the services

Give each service its role in `DATABASE_USER` and its password in `DATABASE_PASSWORD` (or
`DATABASE_PASSWORD_FILE`), and set
`MIGRATE_ON_START=false`: a data role cannot migrate. The compose examples do this, with a
one-off `migrate` service that holds the owner's password. `specivo-speech doctor` checks that a
process connects as its own role (a daemon as the one its `WORKER_POOLS` need) with exactly its
rights.

## What's next

- [The audit log](audit-log.md)
- [The database](../operators/database.md)
- [Settings: Database](../operators/settings.md#database)
