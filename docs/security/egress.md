# Outbound requests

Added in 0.2.0. The requests the service makes on a client's behalf are
[webhook](../integrators/webhooks.md) deliveries (a tenant chooses a URL and the housekeeper POSTs to
it), [fetches by URL](#fetches-by-url) (since 0.4.0, also by the housekeeper) and, only when the operator turns them
on, the inference daemon's calls to [remote engines](#remote-engines) (since 0.4.0). A URL chosen by a client is an invitation to server-side request forgery (SSRF): aiming the
housekeeper at the database, the cloud's metadata service or an admin page on the private network.
These rules keep a webhook on the public internet unless the operator says otherwise.

## The rules

The rules of webhooks; [fetches by URL](#fetches-by-url) and [remote engines](#remote-engines) build
on them. They are checked when an endpoint is registered or its URL changed (a refusal is `422` on
`url`), and again before every attempt, because DNS answers and settings change.

- **`https` only.** Plain `http` only with `WEBHOOK_ALLOW_HTTP_LOOPBACK=true`, and only when
  every address of the host is loopback (a receiver on the same machine, for development).
- **Every resolved address must be public.** The host is resolved once, within the attempt's
  deadline, and every address it resolves to is checked. Refused: loopback, private ranges
  (`10/8`, `172.16/12`, `192.168/16`, `fc00::/7`), link-local, carrier-grade NAT
  (`100.64/10`), multicast, reserved, documentation, unspecified and IPv6 site-local (`fec0::/10`) addresses, and the same
  hidden inside IPv6 (IPv4-mapped, IPv4-compatible, 6to4, Teredo, NAT64), which are judged by
  the IPv4 address they carry.
- **Connect to the checked address.** The connection goes to one of the addresses just checked,
  never through a second lookup, so a name that resolves to a public address for the check and
  to a private one a moment later (DNS rebinding) cannot redirect it. TLS still verifies the
  certificate against the host name.
- **Metadata addresses are always refused**, whatever the settings: `169.254.169.254`,
  `169.254.170.2`, `169.254.170.23`, `100.100.100.200`, `fd00:ec2::254`.
- **No redirects.** A `3xx` answer is a failed attempt; the `Location` is not followed.
- **No credentials.** URLs with a user name or password are refused. Requests carry no
  cookies, no proxy settings from the environment, and nothing but the signed body and its
  headers.
- **Bounded.** One deadline (`WEBHOOK_TIMEOUT_SECS`, 10 s) covers the lookup, the connection,
  TLS, sending and the answer's status and headers; a watchdog closes the socket at the
  deadline, so a receiver that answers a byte at a time cannot hold a thread. At most 4 KiB of
  the answer is read, and only its first 200 characters are kept in the delivery log. Nothing
  is decompressed.
- **Bounded fan-out.** At most `WEBHOOK_MAX_ENDPOINTS_PER_TENANT` endpoints per tenant,
  `WEBHOOK_MAX_IN_FLIGHT_PER_ENDPOINT` requests in flight to one endpoint, and half of a
  housekeeper's `WEBHOOK_CONCURRENCY` for one tenant, so one tenant's slow or hanging receivers
  cannot hold every other tenant's deliveries. Host lookups run in a pool of their own, with
  the attempt's deadline.
- **Bounded test sends.** `POST .../test` and `POST .../redeliver` each make a request to the tenant's
  own endpoint. One tenant gets `WEBHOOK_SENDS_PER_MINUTE` (10) of them together, over all API
  processes. Give the `webhooks` scope only to the keys that need it.

Errors never name the addresses the host resolved to. At registration, a host that does not
resolve and one that resolves to a refused address get the same answer, so a client cannot use
registration to learn which internal names exist.

## Allowing private networks

A receiver on your own network (an internal service of the tenant, a gateway) needs its network
listed:

```sh
EGRESS_ALLOW_CIDRS=10.20.0.0/16,fd12:3456::/48
```

List the narrowest networks you can (single hosts as `/32`), and give the setting to the API and
to the housekeeper. Metadata addresses stay refused even inside a listed network.

**A listed network is open to every tenant's endpoints**, on any port, and a tenant sees the
status code and the first 200 characters of each answer in its delivery log, and whether a
connection failed or timed out. That is enough to probe services in the network. In a
multi-tenant deployment, list only receivers every tenant may reach, never a network with
databases or admin pages, or give each tenant its own allowance.

### Per tenant

Added in 0.3.0. An operator can narrow the private networks of one tenant:

```sh
specivo-speech tenants set north --egress-allow 10.20.0.0/24   # only this network
specivo-speech tenants set south --egress-allow none           # public addresses only
specivo-speech tenants set north --egress-allow default        # back to the deployment's rule
```

- A tenant's list can only narrow `EGRESS_ALLOW_CIDRS`: it is intersected with the deployment's
  networks at every check, and the command refuses a network outside `EGRESS_ALLOW_CIDRS` (as the
  command's own environment sets it). `specivo-speech tenants quotas NAME` shows it as
  `egress_allow_cidrs`.
- A tenant without its own list follows `EGRESS_TENANT_DEFAULT`: `inherit` (the default, the
  0.2.0 behaviour) gives it all of `EGRESS_ALLOW_CIDRS`; `none` gives it no private network. A
  multi-tenant deployment should set `none` and give each tenant that needs one its own list.
- A malformed stored value allows no private network.
- The allowance is checked when an endpoint is registered or its URL changes, and again before
  every delivery, so narrowing it takes effect at the next attempt.
- Each change is written to the [audit log](audit-log.md) as `tenant.settings_changed`, with
  `egress_allow_cidrs` in its details (the list, or `"default"`).

## Where the requests come from

Since 0.2.0, deliveries are sent only by the housekeeper (`specivo-speech housekeeper`), never
by the API, the inference daemon or the media worker. The housekeeper loads no model and
decodes no audio, so the one process that reaches out holds the least. The compose examples give only
the housekeeper a way out (the `default` network); the inference daemon and the media worker sit
on internal networks with PostgreSQL only (with S3, also a network that reaches the store). The
one exception is the inference daemon with remote engines on (below): it then needs a way out
to the vendors, and only to them.
Firewall rules for the housekeeper should allow outbound `443` (and whatever ports your
receivers and fetch prefixes use), and nothing on the private networks it does not need.
`WEBHOOK_DELIVERY_ENABLED=false` on the housekeeper turns delivery off for the deployment.

## Signed and content-free

A webhook body carries the event and the job as `GET /v1/jobs/{id}` renders it: ids, statuses,
error codes, `client_ref` and `metadata`. The events about deletions and expiry
(`job.deleted`, `file.deleted`, `file.expiring` and, since 0.4.0, `transcript.deleted`) carry only
ids, a cause, times and a receipt id. It never carries transcript text, audio or links to
them. Each request is signed with the endpoint's own secret
([Verify the signature](../integrators/webhooks.md#verify-the-signature)); the secrets are
stored encrypted with a key derived from `SPEECH_SECRET_KEY` (AES-256-GCM, bound to their tenant
and endpoint), returned only once, and never logged. A database dump alone does not reveal them.

The delivery log keeps the status code, an error code and the first 200 characters of the
answer, never the request headers or signatures. Server logs carry delivery, endpoint and
tenant ids, never URLs, bodies or secrets.

## Fetches by URL

Added in 0.4.0, off by default (`URL_FETCH_ENABLED`). A client names a URL on `POST /v1/files` and
the housekeeper downloads it ([Fetch by URL](../operators/fetch-by-url.md)). Here the answer is kept
and the client can read it, so the rules are stricter than for a webhook:

- **Two allow-lists.** A URL must lie under a prefix the operator lists for the deployment and under
  one of the tenant. Both lists are empty by default. The URL is checked when it is submitted,
  before every attempt and after every redirect.
- **The same address checks.** `https` only, the host resolved once, every address checked, the
  connection made to a checked address, metadata addresses always refused. Private networks are
  opened by `URL_FETCH_ALLOW_CIDRS` alone: what `EGRESS_ALLOW_CIDRS` and `--egress-allow` open for
  webhooks stays closed to fetches. The API does not resolve the host, so its answers say nothing
  about internal names.
- **At most 3 redirects**, each checked like the first URL and never to another scheme.
- **Nothing of the deployment is sent.** No cookies, credentials or proxy settings: only the URL and
  a `User-Agent` with the service's name and version.
- **Bounded.** Time per attempt and per step, size and attempts have limits, and the tenant's
  storage quota holds while the body arrives. A compressed body is refused, so nothing is unpacked.
- **The URL is kept secret**, since it may hold a token: sealed with a key derived from
  `SPEECH_SECRET_KEY`, erased when the fetch ends, and never in an answer, a log line or the audit
  log.

The stored file is as untrusted as an upload: only the media worker's
[sandbox](media-sandbox.md) opens it.

## Remote engines

Added in 0.4.0, off by default (`REMOTE_ENGINES_ENABLED`). With it on, the inference daemon
calls the vendor of a remote model with a job's prepared audio, through the same checks as a
webhook (resolved once, every address checked, connected to the checked address, metadata
addresses refused, no redirects, one deadline, a bounded answer). The endpoints are the
operator's: listed per model in the catalogue (`options.endpoints`) or set on the deployment's
credential. A tenant's own credential, when the operator allows those at all, may only pick a
listed endpoint and reaches public addresses only, over `https`; the deployment's may also
reach `REMOTE_ENGINES_ALLOW_CIDRS`. Give the inference daemons a network with a way out to
TCP 443 of the vendors only (`deploy/cpu-server/compose.remote-engines.yml` is an optional
overlay with such a network, `speech-remote0`, to narrow in the host's firewall). See
[Remote engines](../operators/remote-engines.md).

## What's next

- [Webhooks](../integrators/webhooks.md)
- [Fetch by URL](../operators/fetch-by-url.md)
- [Remote engines](../operators/remote-engines.md)
- [Settings](../operators/settings.md#webhooks)
