# Tenants and keys

Clients authenticate with API keys, and every key belongs to a tenant. Tenants and keys are
managed only with the `specivo-speech` command, run where it can reach the database (in compose:
`docker compose exec api specivo-speech ...`). There is no key in `.env` and no default key.

## Tenants

```sh
specivo-speech tenants create acme --default-language en
specivo-speech tenants list
specivo-speech tenants set acme --max-priority 7      # or: default (5)
specivo-speech tenants suspend acme
specivo-speech tenants activate acme
specivo-speech tenants set acme --transcript-days 180   # added in 0.2.0
specivo-speech tenants purge acme --yes                 # added in 0.2.0
```

- `--default-language` is used when a job names no language.
- `--max-priority` is the highest job priority (0 to 9) the tenant may ask for; above it a
  request gets `422 priority_not_allowed`.
- `suspend` stops every key of the tenant at once (`401`), and its queued jobs wait unclaimed
  until `activate`.
- `--source-hours`, `--output-days`, `--transcript-days` and `--job-days` (added in 0.2.0) give
  the tenant its own retention periods, up to the deployment's caps; `default` goes back to the
  deployment's value. `--max-priority` and these flags may be given alone or together
  ([Retention and deletion](retention.md)).
- `purge` (added in 0.2.0) deletes the tenant and everything it stored. Its keys stop at once;
  the housekeeper deletes the data on its next sweep and leaves one receipt with the counts.
  Only `usage_records` are kept. It cannot be undone; `--yes` is required.

## Keys

```sh
specivo-speech keys create --tenant acme --name uploader --scopes batch
specivo-speech keys create --tenant acme --name dashboard --scopes read --expires-in-days 90
specivo-speech keys create --tenant acme --create-tenant --name app --scopes batch,recognize
specivo-speech keys list --tenant acme
specivo-speech keys revoke ssk_AbCdEfGh --tenant acme
```

- The key is printed once; the database keeps only its hash. Store it in the client's secret
  store right away.
- `--name` is a label, unique within the tenant.
- `--scopes` is a comma list of `recognize`, `read`, `batch`, `webhooks` (added in 0.2.0: webhook endpoints and their delivery log) and `admin`. `batch` implies `read`;
  `admin` grants everything of the tenant. Give each client the narrowest set.
- `keys list` shows names, prefixes, scopes and dates, never the keys.
- `keys revoke` takes the key's prefix (`ssk_` and the next 8 characters); with `--tenant` it
  refuses a key of another tenant.

## The operator's key

`GET /v1/admin/status` shows every tenant's open jobs per pool and the workers. It needs the
`operator` scope, which only `--operator` grants:

```sh
specivo-speech keys create --tenant ops --create-tenant --name status --operator
```

`--scopes operator` is refused, and `admin` never implies it. Keep the operator's key in a
tenant of its own and away from client systems.

What scopes allow, and how tenants are kept apart in the code, is on
[Tenants, keys and scopes](../security/tenants-and-keys.md).

## What's next

- [Authentication](../integrators/authentication.md): the client's side.
- [Running the service](index.md)
