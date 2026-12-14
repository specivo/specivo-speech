# Security model

Specivo Speech turns recordings of private speech into text. In most deployments those
recordings and transcripts are the most sensitive data on the server: meetings, calls, voice
messages. Second come the credentials that give access to them, and third the host itself,
which runs complex native decoders on files sent by strangers. This section describes what the
service does to protect each of them, as built in this release, and what it leaves to the
operator.

## Boundaries

```mermaid
flowchart LR
  subgraph untrusted["Untrusted input"]
    K["API key<br/>(one tenant)"]
    F["Uploaded media"]
    Q["Request fields"]
  end
  subgraph service["Service"]
    API["api<br/>key throttle, scopes,<br/>tenant filter, rate limits,<br/>quotas, upload limits"]
    MW["media worker<br/>ffmpeg under Landlock<br/>and seccomp, limits"]
    IW["inference worker<br/>header check, no ffmpeg,<br/>offline models"]
    HK["housekeeper<br/>expiry, purges,<br/>webhook delivery,<br/>fetch by URL"]
  end
  subgraph operator["Operator-owned"]
    MD[("Models directory<br/>and overlay")]
    DB[("PostgreSQL")]
    BS[("Blob store")]
  end
  K --> API
  Q --> API
  F --> API --> BS
  BS --> MW --> BS
  BS --> IW
  MD -->|"read only, pinned sha256"| IW
  API --> DB
  MW --> DB
  IW --> DB
  HK --> DB
  HK --> BS
  HK -->|"egress-checked, signed"| WR["Webhook receivers<br/>(chosen by tenants)"]
  HK -->|"egress-checked, allow-listed"| FS["File servers<br/>(fetch by URL, off by default)"]
```

Since 0.3.0 each of these processes connects to PostgreSQL as a role of its own
([Database roles](database-roles.md)), and the realtime worker (not drawn) checks keys and
limits as the API does.

| Threat | What the service does | Page |
|---|---|---|
| A tenant reads another tenant's data | A key belongs to one tenant; every query filters on it, checked by a statement guard in the tests; composite foreign keys; blob keys under the tenant's prefix | [Tenants, keys and scopes](tenants-and-keys.md) |
| A key leaks or is guessed | Random 256-bit keys, stored as SHA-256 hashes, shown once; scopes; per-key networks; expiry; revocation; tenant suspension; since 0.3.0 a throttle on failed key lookups per client address, before the database is asked, with throttled addresses in the audit log | [Tenants, keys and scopes](tenants-and-keys.md) |
| A hostile media file exploits a decoder | ffmpeg and ffprobe run only through one function, with whitelists, resource limits, a Landlock sandbox and a seccomp filter per run, in a worker that holds no model and reaches only the database | [The media sandbox](media-sandbox.md) |
| A tampered model runs code in a worker | Pinned revisions and sha256 for every file, install by one command, read-only workers that never download, a models directory and overlay only the operator can change | [Models and the overlay](models.md) |
| A compromised dependency or base image | Locked dependencies with hashes, pinned base images and actions checked on every change, a Trivy gate on every release, signed SBOMs with build provenance; every dependency's licence checked | [Supply chain](supply-chain.md) |
| A taken-over process reads or changes data beyond its job | Each process connects as a database role with only its rights; changes are recorded in an append-only audit log | [Database roles](database-roles.md), [The audit log](audit-log.md) |
| Floods of uploads, slow uploads, huge transcripts | Size limits before the body is read, concurrency limits per process and tenant, a minimum upload rate, bounded transcript rendering | [Using the API](../integrators/index.md) |
| One tenant crowds out the others | Since 0.3.0: requests per minute per key and tenant, admission limits at submit (queued jobs and audio, daily and monthly audio, storage, realtime seconds), priority ageing, a running limit per tenant and pool, tenant turns in the media pool, a fair waiting room in the realtime worker | [Quotas and limits](../operators/quotas.md), [The queue](../architecture/queue.md#claim), [Realtime recognition inside](../architecture/realtime.md) |
| A webhook URL aimed at the deployment's own network (SSRF) | `https` only, every resolved address checked and connected to directly (no second lookup), private and metadata addresses refused, no redirects, bounded time and answer size | [Outbound requests](egress.md) |
| A file URL aimed at the deployment's own network, or at another tenant's files | Fetch by URL is off by default; the URL must lie under a prefix of the deployment and one of the tenant, also after a redirect; the same address checks as for webhooks; the URL stored sealed and erased after the fetch | [Outbound requests](egress.md#fetches-by-url) |
| Audio sent to a vendor nobody allowed, or to an endpoint a tenant chose | Remote engines off by default; four levels (deployment, tenant, key, request) each only narrowing, checked at submit and again while the job runs; endpoints and regions are the operator's catalogue data; a tenant's own credentials only when the operator allows them; secrets sealed with their own derived key and unreadable by the API's role | [Remote engines](../operators/remote-engines.md), [Outbound requests](egress.md#remote-engines) |
| Forged or replayed webhook calls | Standard Webhooks signatures (HMAC-SHA256 over id, timestamp and body), per-endpoint secrets shown once and stored sealed with a key derived from `SPEECH_SECRET_KEY` (AES-256-GCM), so a database dump alone does not reveal them | [Webhooks](../integrators/webhooks.md#verify-the-signature), [Outbound requests](egress.md#signed-and-content-free) |
| Recordings and transcripts kept longer than needed | Every upload, output, transcript and job record expires by default; caps per deployment; the housekeeper deletes on time; deleted files keep no name or metadata | [Retention and deletion](retention-and-deletion.md) |
| A deletion that cannot be shown, or a tenant that leaves data behind | A receipt for every deletion, with ids and counts, never content; `tenants purge` stops the keys at once and removes every row and blob of the tenant | [Retention and deletion](retention-and-deletion.md) |
| Content in logs, metrics, traces and error messages | Logs, metrics and spans carry ids, sizes, codes and timings, never audio, text, file names or client metadata; failed jobs show a fixed message per error code | Below |
| The service controls its host | No endpoint shuts down or changes the host; containers run without capabilities | Below |

## Rules that hold everywhere

- **No web UI and no browser access.** The service has no HTML pages and serves no
  third-party script. There is no CORS middleware: a browser on another origin gets no access,
  and a deployment that needs it adds it at its reverse proxy. API keys are for servers.
- **Keys only in the `Authorization` header.** There is no default key and no key-less mode.
  Keys are made only with `specivo-speech keys`.
- **The API never runs a model or ffmpeg.** Probing a file is a step of its job in a media
  worker.
- **Nothing private in logs.** Logs, job errors and API errors carry ids, tenant ids, key
  prefixes, model ids, sizes, durations, status codes and error codes. They never carry audio,
  transcript text, client file names, `client_ref` or `metadata` values, or key material. A
  failed job records `{code, message, retryable}` with a fixed message per code. Since 0.3.0
  the server log of a failed job holds its stack and the type of each exception in the chain,
  but not their messages: an engine error could quote the transcript. Every other line about
  an error is the same: its type and a code (an SQLSTATE, an S3 error code, an operating system
  error name), and a message only where the service wrote it itself. The access log of the API
  is off unless `--access-log` is given, and drops query strings.
- **Nothing private in metrics or traces** (added in 0.3.0). Metric labels hold bounded values
  (routes as templates, codes, pools, model ids); no job, file, key or request id. The tenant
  label is off unless `METRICS_TENANT_LABEL=true`, and then holds the tenant's id, never its
  name. Spans carry ids, codes, numbers and durations; an error is recorded by its type, never
  its message. The probe port (`METRICS_PORT`, off by default) has no key check: keep it on a
  private network. On the service ports `GET /metrics` needs the `operator` scope. See
  [Monitoring](../operators/monitoring.md).
- **Every API answer** carries `X-Content-Type-Options: nosniff`, `X-Robots-Tag` and
  `X-Request-Id`; `/v1` answers carry `Cache-Control: no-store`. The realtime worker answers `/v1/recognize` with the same headers.
- **No host control.** No process of the service needs rights over its host. The compose
  examples run every container as a non-root user with no capabilities and
  `no-new-privileges`.
- **Settings and secrets.** Every setting is read in one module. Secrets (`DATABASE_PASSWORD`,
  `HF_TOKEN`, the S3 keys, `SPEECH_SECRET_KEY`) are never shown by a settings `repr()`.
  `DATABASE_URL` may not hold credentials, and no settings `repr()` shows it either. Every
  secret can come from a file ([Secrets from files](../operators/settings.md#secrets-from-files)),
  and one that others can read is refused. A model hub token is used
  only by `models install` and never enters an image.

## What the operator must provide

The service does not do these itself; a deployment needs them:

- **TLS** in front of the API and the realtime worker, and on the links to PostgreSQL (and
  PgBouncer's link to it) and object storage when they are not on the same private network,
  with `sslmode=verify-full` ([The database](../operators/database.md#tls)). `doctor` fails a
  connection to a remote database host without TLS.
- **Encryption at rest** for the blob store (server-side encryption of the object store, or an
  encrypted volume) and the database.
- **A reverse proxy that overwrites `X-Forwarded-For`** when keys are restricted to networks,
  and its own body size and timeout limits.
- **Networks:** no published ports for the workers or the database; the media worker on a
  network that holds only the database (and the S3 endpoint when used); no socket (the Docker
  socket, the PostgreSQL socket directory) mounted into the media or realtime containers.
- **A Linux kernel with Landlock ABI 4 or later** (Linux 6.7), ABI 6 or later (Linux 6.12) for
  the full media sandbox.
- **`SPEECH_SECRET_KEY`** as a secret on the API and the housekeeper, kept like the database
  password and never in an image.
- **Retention periods** that suit the data (`RETENTION_*`), a running housekeeper, an
  unversioned S3 bucket (or one that expires noncurrent versions), and backups that expire too
  ([Retention and deletion](retention-and-deletion.md#what-deletion-cannot-reach)).
- **Ownership of the models directory and the overlay** by the service's account or root, with
  no group or other write.
- **Separate database roles** (since 0.3.0 in every compose example): migrate as a separate step
  with the schema owner's role, a schema owner that is not a superuser, and each service with
  its own process role and `MIGRATE_ON_START=false`
  ([Database roles](database-roles.md)). `specivo-speech doctor` checks this and the rest of a
  container's hardening ([The doctor command](../operators/doctor.md)).
- **The real client address**: list the reverse proxy in `FORWARDED_ALLOW_IPS`, or every client
  shares the proxy's address in the failed-key throttle.
- **A private network for the probe port** (`METRICS_PORT`) and the monitoring stack.

## Not defended against

An operator with access to the database and the storage (they own the data); recovery of
deleted data from storage media.

## What is not built yet

Not part of the current release: an audit log of data reads (the log records operator and
security actions, and reads of the log itself; deletions have their receipts, see
[Retention and deletion](retention-and-deletion.md)), a tenant's own view of its audit rows,
row-level security, rate limits shared across API replicas (by design each process keeps its own
buckets, see [Quotas and limits](../operators/quotas.md#request-rate-limits)), a fallback or
circuit breaker for remote engines, and a quota of remote audio.
The outbound requests on a client's behalf are webhooks (added in 0.2.0) and fetches by URL
(added in 0.4.0), both sent only by the housekeeper, and, only when the operator turns
[remote engines](../operators/remote-engines.md) on (added in 0.4.0, off by default), the
inference daemon's calls to the vendors the operator lists, with the prepared audio of the
jobs whose tenant, key and request all allow it. See [Outbound requests](egress.md). Job events carry the job resource (ids, statuses, error codes, `client_ref` and
`metadata`); the deletion and expiry events added in 0.3.0 carry ids, times and causes only.
Never transcript text or audio.

## What's next

- [Tenants, keys and scopes](tenants-and-keys.md)
- [The media sandbox](media-sandbox.md)
- [Models and the overlay](models.md)
- [Outbound requests](egress.md)
- [Retention and deletion](retention-and-deletion.md)
- [Supply chain](supply-chain.md)
- [Database roles](database-roles.md)
- [The audit log](audit-log.md)
