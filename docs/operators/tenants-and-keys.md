# Tenants and keys

Clients authenticate with API keys, and every key belongs to a tenant. Tenants and keys are
managed only with the `specivo-speech` command, run [as the schema owner](#where-to-run-the-commands).
There is no key in `.env` and no default key.

## Where to run the commands

`tenants`, `keys`, `remote`, `audit` and `roles` need the schema owner's database role:
`--create-tenant` inserts a tenant, and every change writes an audit row with the actor `cli`, which
PostgreSQL accepts from the owner only. In the compose examples each process connects as a role of its
own with fewer rights, and only the one-off service that migrates the database is the owner. Run the
commands in that service, not in the API's container:

| Profile | Command |
|---|---|
| `local`, `gpu-vm` | `docker compose run --rm --no-deps migrate specivo-speech keys ...` |
| `cpu-server` | `docker compose run --rm --no-deps speech-migrate specivo-speech keys ...` |

In another container the command ends with exit code 1 and one line that starts with
`specivo-speech keys: permission denied for table api_keys`. The examples below leave the
`docker compose` part out.

`docker compose run` reads standard input, also with `-T`. In a script that is itself read from
standard input (`ssh HOST 'bash -s' < script.sh`) it swallows the rest of the script: end the command
with `< /dev/null`.

## Tenants

```sh
specivo-speech tenants create acme --default-language en
specivo-speech tenants list
specivo-speech tenants set acme --max-priority 7      # or: default (5)
specivo-speech tenants suspend acme
specivo-speech tenants activate acme
specivo-speech tenants set acme --transcript-days 180   # added in 0.2.0
specivo-speech tenants purge acme --yes                 # added in 0.2.0
specivo-speech tenants set acme --quota max_queued_jobs=200 --quota audio_hours_per_day=24   # added in 0.3.0
specivo-speech tenants quotas acme                      # added in 0.3.0
specivo-speech tenants usage acme --from 2026-11-01 --group-by day,kind   # added in 0.3.0
specivo-speech tenants set acme --egress-allow 10.20.0.0/24   # added in 0.3.0
specivo-speech tenants set acme --url-fetch-prefixes https://media.example.com/in/acme/   # added in 0.4.0
```

- `--default-language` is used when a job names no language.
- `--max-priority` is the highest job priority (0 to 9) the tenant may ask for; above it a
  request gets `422 priority_not_allowed`.
- `suspend` stops every key of the tenant at once (`401`) and parks its queued jobs until
  `activate` returns them, in their earlier order
  ([The queue](../architecture/queue.md#suspended-tenants)). Jobs already running run on. The
  tenant's webhooks wait too: queued deliveries and new events are kept for the whole
  suspension, without an age limit, and all go out after `activate`
  ([Webhook delivery](../architecture/queue.md#webhooks-of-a-suspended-tenant)).
  [`speech_webhook_suspended`](monitoring.md#metrics) shows how many; sending them can raise the
  `SpeechWebhooksBacklog` alert.
- `--source-hours`, `--output-days`, `--transcript-days` and `--job-days` (added in 0.2.0) give
  the tenant its own retention periods, up to the deployment's caps; `default` goes back to the
  deployment's value. `--max-priority` and these flags may be given alone or together
  ([Retention and deletion](retention.md)).
- `purge` (added in 0.2.0) deletes the tenant and everything it stored. Its keys stop at once;
  the housekeeper deletes the data on its next sweep and leaves one receipt with the counts.
  Only `usage_records` are kept, until their window ends (`RETENTION_USAGE_MONTHS`). It cannot be undone; `--yes` is required.
- `--quota name=value` (added in 0.3.0, repeatable) sets one of the tenant's own quotas:
  `max_priority`, `requests_per_minute`, `max_queued_jobs`, `max_queued_audio_hours`,
  `max_running_jobs`, `audio_hours_per_day`, `audio_hours_per_month`,
  `recognize_seconds_per_day` or `storage_gb`. `0` means no limit, `default` removes the
  tenant's own value so the deployment's default applies. A tenant's own value wins, also when
  it is higher than the default ([Quotas and limits](quotas.md)).
- `tenants quotas` prints the tenant's own quotas, its egress allowance and its fetch prefixes; an unset quota has
  the deployment's default.
- `tenants usage` sums the tenant's usage records: `--from` (default: the start of this UTC
  month) and `--to` (exclusive, default: now) take an ISO date or time in UTC, `--group-by` a
  comma list of `day`, `month`, `kind` and `model` (default `kind`). A period that starts before the
  window of `RETENTION_USAGE_MONTHS` gets a note on stderr: its older records may already be deleted
  ([Usage records](retention.md#usage-records)).
- `--egress-allow` (added in 0.3.0) narrows the private networks the tenant's webhooks may call:
  a comma list of CIDRs inside `EGRESS_ALLOW_CIDRS`, `none` for public addresses only, or
  `default` to follow `EGRESS_TENANT_DEFAULT` ([Outbound requests](../security/egress.md)).
- `--url-fetch-prefixes` (added in 0.4.0) lists the URL prefixes the tenant may create files from: a
  comma list, each inside `URL_FETCH_PREFIXES`, `none`, or `default` to follow
  `URL_FETCH_TENANT_DEFAULT` ([Fetch by URL](fetch-by-url.md)).

## Keys

```sh
specivo-speech keys create --tenant acme --name uploader --scopes batch
specivo-speech keys create --tenant acme --name dashboard --scopes read --expires-in-days 90
specivo-speech keys create --tenant acme --create-tenant --name app --scopes batch,recognize
specivo-speech keys list --tenant acme
specivo-speech keys revoke ssk_AbCdEfGh --tenant acme
specivo-speech keys create --tenant acme --name batch-job --scopes batch --requests-per-minute 60   # added in 0.3.0
specivo-speech keys limit ssk_AbCdEfGh --requests-per-minute none                                   # added in 0.3.0
```

- The key is printed once; the database keeps only its hash. Store it in the client's secret
  store right away.
- `--name` is a label, unique within the tenant.
- `--scopes` is a comma list of `recognize`, `read`, `batch`, `webhooks` (added in 0.2.0: webhook endpoints and their delivery log) and `admin`. `batch` implies `read`;
  `admin` grants everything of the tenant. Give each client the narrowest set.
- `keys list` shows names, prefixes, scopes and dates, never the keys.
- `keys revoke` takes the key's prefix (`ssk_` and the next 8 characters); with `--tenant` it
  refuses a key of another tenant.
- `--requests-per-minute N` (added in 0.3.0) gives a key its own rate limit; `keys limit PREFIX
  --requests-per-minute N|none` changes or removes it. Before 0.3.0 a key that carried a limit
  was refused with `403 forbidden`; now the limit is enforced, and the answers carry the
  `RateLimit` headers ([Rate limits and quotas](../integrators/limits.md)).
- Expiry and "last used" are judged on the database's clock (since 0.3.0): `--expires-in-days`
  counts from the database's now, and `keys list` shows `expired` once that time has passed
  there.

## The operator's key

`GET /v1/admin/status` shows every tenant's open jobs per pool and the workers. It needs the
`operator` scope, which only `--operator` grants:

```sh
specivo-speech keys create --tenant ops --create-tenant --name status --operator
```

`--scopes operator` is refused, and `admin` never implies it. Keep the operator's key in a
tenant of its own and away from client systems. Since 0.3.0 the same key reads the
[audit log](../security/audit-log.md) (`GET /v1/admin/audit-log`), the realtime worker's status
(`GET /v1/recognize/status`) and `GET /metrics` on the service ports
([Monitoring](monitoring.md)).

Every change made with `tenants` and `keys` writes a row to the audit log, with the actor `cli`.

What scopes allow, and how tenants are kept apart in the code, is on
[Tenants, keys and scopes](../security/tenants-and-keys.md).

## What's next

- [Authentication](../integrators/authentication.md): the client's side.
- [Running the service](index.md)
