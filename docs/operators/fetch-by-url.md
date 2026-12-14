# Fetch by URL

Added in 0.4.0, off by default. With it on, a client can give `POST /v1/files` a URL instead of a
file, and the housekeeper downloads it ([what clients see](../integrators/fetch-by-url.md)). You
decide which addresses may be fetched, for the deployment and for each tenant. The network side is
on [Outbound requests](../security/egress.md#fetches-by-url).

## Turn it on

1. Set these for the API **and** the housekeeper, with the same values. In the compose examples one
   `.env` reaches both.

    ```sh
    URL_FETCH_ENABLED=true
    URL_FETCH_PREFIXES=https://media.example.com/in/
    SPEECH_SECRET_KEY=...          # the key webhooks use too; see Settings
    ```

2. Allow it for the tenants that need it:

    ```sh
    specivo-speech tenants set team-a --url-fetch-prefixes https://media.example.com/in/team-a/
    ```

3. Restart the API and the housekeeper, and let the housekeeper reach the hosts on port 443 (or the
   port in the prefix). In the compose examples it already has a way out.

Without `SPEECH_SECRET_KEY` the API answers `503 url_fetch_unavailable`, and the housekeeper logs a
warning and fetches nothing. Every setting is in [Settings](settings.md#fetch-by-url).

## The two allow-lists

A URL is fetched only when it lies under a prefix of the deployment **and** under a prefix of the
tenant:

```mermaid
flowchart TD
  U["URL of the request,<br/>and of every redirect"] --> D{"under a prefix of<br/>URL_FETCH_PREFIXES?"}
  D -->|"no"| X["refused: url_not_allowed"]
  D -->|"yes"| T{"under a prefix<br/>of the tenant?"}
  T -->|"no"| X
  T -->|"yes"| A{"every address of<br/>the host allowed?"}
  A -->|"no"| Y["failed: address_not_allowed"]
  A -->|"yes"| G["fetched"]
```

The lists are checked at the create and again before every attempt, so a change also holds for
fetches that wait. The API resolves no host names: the addresses are checked by the housekeeper
alone.

**A prefix** is `https://host[:port]/path/` and ends in `/`. A URL matches when scheme, host and
port are the same and its path starts with the prefix's path. A prefix has no user name, query or
fragment and is at most 1024 characters of ASCII. List the narrowest path you can: on a storage
service shared with others, a prefix without the bucket's path opens every bucket there.

A URL whose path holds `.` or `..` segments, `;`, `%25`, a backslash, or an encoded slash or
backslash matches no prefix, because servers read these in different ways. The query is not
restricted.

**A tenant's list** is set with `--url-fetch-prefixes`:

| Value | The tenant may fetch from |
|---|---|
| One or more prefixes, comma-separated | These. Each must lie inside a deployment prefix, else the command refuses it |
| `none` | Nothing |
| `default` | What `URL_FETCH_TENANT_DEFAULT` says: `none` (the default) is nothing, `inherit` is every deployment prefix |

With `inherit`, every tenant can fetch everything under the deployment's prefixes, so use it only
when all tenants may read the same sources. `specivo-speech tenants quotas NAME` shows a tenant's
list. A change is written to the audit log (`tenant.settings_changed`) with the number of prefixes,
not the prefixes.

## Sources on a private network

A host with a private address is refused, even when its prefix is listed. Name its network as well:

```sh
URL_FETCH_PREFIXES=https://files.internal.example/recordings/
URL_FETCH_ALLOW_CIDRS=10.20.0.0/24
```

This list is for fetches only: `EGRESS_ALLOW_CIDRS` and a tenant's `--egress-allow` are for webhooks
and change nothing here. Cloud metadata addresses are refused always. For a test server on the same
machine, `URL_FETCH_ALLOW_HTTP_LOOPBACK=true` with `URL_FETCH_ALLOW_CIDRS=127.0.0.0/8` accepts
`http://` prefixes with a loopback host. Use that in development only.

## Attempts, time and size

- **Attempts.** A fetch has `URL_FETCH_MAX_ATTEMPTS` (3). Timeouts, failed connections, names that
  do not resolve, `429` and `5xx` answers and internal errors are tried again after 1, 5, 15 and then
  30 minutes; any other failure is final. An attempt counts when it starts. One that a stop of the
  housekeeper cuts off counts too, and the next begins when its lease (`URL_FETCH_TIMEOUT_SECS` plus
  60 s) has run out.
- **Time.** One attempt may take `URL_FETCH_TIMEOUT_SECS` (30 minutes), and each step of it
  `URL_FETCH_READ_TIMEOUT_SECS` (30 s without a byte). There is no resuming: an attempt starts from
  the first byte.
- **Size.** At most `URL_FETCH_MAX_BYTES` (2 GiB), and never past the tenant's `storage_gb` quota.
  The quota is checked at the create, before and during the download and when the file is stored. It
  is not reserved: two fetches at once can each find room that only one of them gets.
- **Load.** A housekeeper runs `URL_FETCH_CONCURRENCY` (2) fetches at once.
- **Leftovers.** The retention sweep ends a fetch that is older than `URL_FETCH_MAX_AGE_SECS` (one
  day) with `expired`, also when fetching was turned off meanwhile.

## The URL is a secret

A URL may carry a token. It is stored sealed with a key derived from `SPEECH_SECRET_KEY`
(AES-256-GCM, bound to the tenant and the file) and erased when the fetch ends, the file is deleted
or the sweep closes it. No answer, log line or audit row holds it; an answer shows the host only. When
you rotate the key, keep the old one in `SPEECH_PREVIOUS_SECRET_KEYS` until the waiting fetches are
done, else they fail with `secret_unavailable`.

## Watch it

- `speech_url_fetches_total{result="fetched|retry|failed"}` on the housekeeper's probe port
  ([Monitoring](monitoring.md#metrics)).
- `url_fetches_expired` in the `retention.run` row of the audit log: fetches the sweep had to end. A
  growing number usually means that no housekeeper is fetching.

The [local profile](local-profile.md) does not fetch URLs.

## What's next

- [Outbound requests](../security/egress.md)
- [Tenants and keys](tenants-and-keys.md)
- [Settings](settings.md#fetch-by-url)
