# Tenants, keys and scopes

A deployment serves one or more **tenants**. Everything a client creates (files, jobs,
transcripts) belongs to the tenant of the key that created it, and no key ever reaches another
tenant's data.

## Keys

- A key looks like `ssk_` followed by 43 random characters (32 random bytes). It is printed once
  by `specivo-speech keys create` and never shown again.
- The database keeps only the key's SHA-256 hash and its prefix (`ssk_` and the next 8
  characters), which `keys list` and the server logs use to name it.
- A key is sent only as `Authorization: Bearer ssk_...`. There is no default key, no key-less
  mode, and no header or parameter that selects a tenant: **the key decides**.
- A key belongs to exactly one tenant. It can expire (`--expires-in-days`) and be revoked
  (`keys revoke PREFIX`). Suspending the tenant (`tenants suspend NAME`) stops all of its keys at
  once; its queued jobs wait, unclaimed, until `tenants activate NAME`.

## Scopes

| Scope | Grants | Typical holder |
|---|---|---|
| `recognize` | `POST /v1/recognize` on the realtime worker | A voice input feature |
| `read` | Reading files, jobs, transcripts, capabilities and models | A dashboard |
| `batch` | Uploading, creating, cancelling, retrying and deleting; implies `read` | A backend that submits work |
| `webhooks` | Registering and changing webhook endpoints, reading their delivery log, redelivering (added in 0.2.0). Implies nothing else | A tenant's integration owner |
| `admin` | Everything of its own tenant: `recognize`, `read`, `batch` and `webhooks` | The tenant's administrator |
| `operator` | `GET /v1/admin/status`: every tenant's queue counts and the workers | The deployment's operator |

**`admin` is bound to its tenant.** The only deployment-wide view needs the separate `operator`
scope. It is granted only by `specivo-speech keys create --operator`; `--scopes operator` is
refused, and `admin` never implies it. A tenant's `admin` key gets 403 `insufficient_scope` on
`/v1/admin/status`. The status view shows counts, worker states and model ids, never host names,
paths, endpoints, tenant ids or content.

The checks run in this order, before any lookup:

```mermaid
flowchart LR
  R["Request"] --> K{"Key valid,<br/>not expired or revoked,<br/>tenant active?"}
  K -- no --> E401["401 unauthorized"]
  K -- yes --> N{"Client address<br/>allowed for the key?"}
  N -- no --> E403a["403 address_not_allowed"]
  N -- yes --> L{"Key carries<br/>rate limits?"}
  L -- yes --> E403b["403 forbidden<br/>(not supported yet)"]
  L -- no --> S{"Scope granted?"}
  S -- no --> E403c["403 insufficient_scope"]
  S -- yes --> T["Handler, with the key's tenant only"]
```

A key can be restricted to networks (`allowed_cidrs`) or to loopback (`local_only`). Both are
enforced by the API and the realtime worker. `allowed_cidrs` relies on the client address,
which behind a proxy comes from `X-Forwarded-For` when the proxy is trusted
(`FORWARDED_ALLOW_IPS`): the proxy must overwrite that header, not append to it. A `local_only`
key needs a loopback peer and no `X-Forwarded-For` or `Forwarded` header, so it never works
through a proxy. The `keys` command does not set these restrictions in this release.

An IPv4-mapped IPv6 client address (`::ffff:192.0.2.10`, what a dual-stack listener reports for
an IPv4 client) is matched as the IPv4 address it carries: it is inside `192.0.2.0/24`, and
`::ffff:127.0.0.1` counts as loopback for a `local_only` key. A stored network written in the
mapped form (`::ffff:192.0.2.0/120`) is read as the IPv4 network it maps (`192.0.2.0/24`). Any
other IPv6 network, `::/0` included, matches IPv6 clients only. Before 0.2.0 a mapped address
matched no IPv4 network, so such a client was refused.

Keys are not cached: every request looks its key up in the database, so a revoked or expired
key, or a key of a suspended tenant, is refused from the next request on, by the API and the
realtime worker alike. The lookup is one read outside a transaction. A key's last use
(`last_used` in `keys list`) is recorded only after the key passed every check above, so a
refused request never updates it, and at most once a minute per key, so a busy key costs no
write per request. That write is best effort: when it fails or takes over half a second (a
saturated database pool), it is given up, logged as `last use of key <prefix> not recorded`,
and the request goes on.

## Tenant isolation in the code

Isolation is not one check at the edge. Three layers each hold on their own, and each is
tested on its own:

1. **Marked repository functions.** Only the repositories in `store/repos/` touch the tables.
   Every public repository function is either `@tenant_scoped` (it takes the tenant context and
   filters every tenant table on `tenant_id`) or `@cross_tenant` (a deliberate exception:
   authentication's key lookup, the queue claim, the lease sweep, worker rows, tenant
   administration, the operator's counts). A test fails on an unmarked function.
2. **A statement guard** (`store/guard.py`), installed on every engine in the tests, checks
   every SQL statement: each tenant table in it, also the extra tables of an `UPDATE ... FROM`
   or `DELETE ... USING`, needs a top-level `tenant_id = <the context's tenant>` condition;
   inserts must carry the context's tenant; an update may never change `tenant_id`; raw SQL
   inside a repository fails. In production too, a transaction opened for one tenant refuses a
   tenant-scoped call for another, so one unit of work never mixes tenants.
3. **The database.** References between tenant tables are composite foreign keys
   `(tenant_id, x_id) → (tenant_id, id)`: a row of one tenant cannot point at another tenant's
   row.

On top of these:

- A matrix test calls every tenant-scoped read and write with tenant B on tenant A's ids
  (nothing found, nothing changed) and fails when a tenant-scoped function is missing from it.
- **Another tenant's id answers 404**, identical to an id that does not exist, on every route.
- **Blob keys** are built only from the tenant context (`t/<tenant_id>/...`) and contain only
  ids. The API and the workers use a view of the store that refuses keys outside their tenant;
  only the orphan sweep lists across tenants.
- **Caches** are per tenant: a cached transcript rendering is read only after the
  tenant-scoped lookup of the transcript. Identical audio from two tenants is processed twice.
- **Workers** serve all tenants and are trusted code. Each job has its own scratch directory,
  removed at the end. Models keep no state between jobs, and the realtime worker keeps nothing.

## Fair use between tenants

- Each tenant may ask for job priorities up to its `max_priority` (5 unless the operator raises
  it with `tenants set NAME --max-priority N`); above that, 422 `priority_not_allowed`.
- Uploads are limited per tenant (`MAX_CONCURRENT_UPLOADS_PER_TENANT`), and so are transcript
  renderings (`TRANSCRIPT_RENDERS_PER_TENANT`); above the limit the answer is 503 `busy` with
  `Retry-After`.

Quotas, rate limits and per-tenant limits on running jobs are not part of this release.

## Database rights

With `MIGRATE_ON_START=true` (the default) a process migrates the schema when it starts,
serialised by an advisory lock. With `MIGRATE_ON_START=false` it only checks that the schema is
current and needs no DDL rights. A deployment with several tenants should migrate as a separate
step (`specivo-speech migrate`) with the schema owner's role and run the services with
`MIGRATE_ON_START=false` and a role that has only SELECT, INSERT, UPDATE and DELETE.

## What's next

- [Tenants and keys](../operators/tenants-and-keys.md) in the operator guide: the commands.
- [Authentication](../integrators/authentication.md): the client's side.
