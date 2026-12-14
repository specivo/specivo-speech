# Realtime recognition inside

The realtime worker (`specivo-speech realtime`) answers `POST /v1/recognize`: short audio,
recognised while the client waits. It is a process of its own so a short request never waits
behind a long file or a model swap. It never touches the job queue and writes no audio or text
anywhere: the body is decoded in memory, recognised and dropped. This page shows what one request
goes through and how the worker shares a model between tenants. The client side is
[Realtime recognition](../integrators/realtime.md).

## One request

```mermaid
flowchart TD
  K["Key check, rate limits<br/>(as in the API)"] --> RD{"every pinned model loaded?"}
  RD -->|"no"| NR["503 not_ready"]
  RD -->|"yes"| Q{"tenant's recognize seconds<br/>of the UTC day used up?"}
  Q -->|"yes"| QE["429 quota_exceeded"]
  Q -->|"no"| RT["route to a pinned model<br/>(409 or 422 when none fits)"]
  RT --> B["read the body: at most 16 at once,<br/>else 503 busy"]
  B --> DC["decode in memory with ffmpeg in the sandbox:<br/>at most 2 at once, else 503 busy"]
  DC --> L{"longer than RECOGNIZE_MAX_SECONDS?"}
  L -->|"yes"| TL["413 too_large"]
  L -->|"no"| S{"silence?"}
  S -->|"yes"| A["answer with empty text"]
  S -->|"no"| G["the model's gate (below)"]
  G -->|"refused or displaced"| BZ["503 busy, Retry-After: 1"]
  G -->|"taken"| I["recognise, window by window,<br/>before the deadline (else 504)"]
  I --> A
  A --> U["usage record, after the answer"]
```

- The deadline is `RECOGNIZE_DEADLINE_SECONDS` (8 s) from the start of the request, or
  `RECOGNIZE_LONG_DEADLINE_SECONDS` (20 s) for audio longer than one window.
- For a tenant with a `recognize_seconds_per_day` quota, the call's audio is reserved after the length
  check, in one short transaction: an advisory lock of the transaction lets the tenant's
  reservations run one after the other (also through a transaction pooler; on SQLite the single
  writer does), the day's usage and every call in flight in all realtime processes are summed once,
  and a row of `recognize_calls` is added when the call fits. The wait for the lock is at most 2
  seconds and half of the call's time left, then `503 busy`. The usage record replaces the row in one
  transaction; a call that fails or is cancelled deletes it; a row left by a killed process expires
  60 seconds after the call's deadline and the housekeeper's sweep deletes it ([Quotas and
  limits](../operators/quotas.md#recognize-calls-in-flight)).
- The decode and body slots are fixed at 2 and 16 per worker.

## The gate of a pinned model

Each pinned model has a **gate**: one recognition at a time, and a waiting room of
`RECOGNIZE_MAX_WAITING` (2) requests that may wait at most `RECOGNIZE_WAIT_SECONDS` (2 s), never
past their deadline. Since 0.3.0 the room is shared fairly between tenants, and the model passes
to tenants in turn.

**Admission to the room.** A free gate with nobody waiting is taken at once. Otherwise the request
waits while the room has space. In a full room, a request of tenant T takes the place of the
newest waiting request of the tenant V with the largest **share**, when
share(V) ≥ share(T) + 2. A tenant's share is its waiting requests, plus one when its request is
recognising. The displaced request answers `503 busy` with `Retry-After: 1`, as a refused
newcomer does. So one tenant alone may fill the whole room, but it cannot keep another tenant out
of it; equal shares never displace each other. A tenant is the key's tenant: all keys of a tenant
count as one share.

**Hand-off.** When a recognition ends, the gate passes straight to the waiting tenant served
longest ago, and within a tenant to its oldest request. Turns are remembered only for the tenant
holding the gate and the tenants in the room; a tenant that comes back ranks as served at the
latest turn forgotten, so it never jumps ahead of a tenant that kept waiting. Because the gate is
handed over directly, no new request and no keep-warm round can slip in between.

```mermaid
sequenceDiagram
    participant A as Tenant A (3 requests)
    participant B as Tenant B
    participant G as Gate (room of 2)
    A->>G: request a1
    G-->>A: a1 takes the free gate
    A->>G: request a2
    Note over G: room: a2
    A->>G: request a3
    Note over G: room: a2, a3 (full)
    B->>G: request b1
    Note over G: share(A) = 3, share(B) = 0: A's newest waiter gives way
    G-->>A: a3: 503 busy, Retry-After 1
    Note over G: room: a2, b1
    G-->>B: a1 ends: B was served longest ago, b1 gets the gate
    G-->>A: b1 ends: a2 gets the gate
```

**One gate for every model.** With `REALTIME_SHARED_GATE=true` (default `false`) every pinned
model shares one gate: one recognition runs at a time on the worker, and `RECOGNIZE_MAX_WAITING`
is one room for all models (not the sum), with shares and turns counted over all of them. It is
meant for a CPU host where two models recognising at once would both miss their deadline.

**Keep-warm.** After `RECOGNIZE_KEEPWARM_SECS` (60 s) without a request, a short throw-away
recognition keeps a model resident. It takes the gate only when the gate is free and nobody
waits; a request that arrives during a keep-warm round waits for that one short inference.

## Status

`GET /v1/recognize/status` (added in 0.3.0, `operator` scope) is served by the realtime worker:
`ready`, `shared_gate`, `max_waiting`, and per pinned model `ready`, `waiting`, `busy`,
`idle_secs` and `load_error`, plus the decode and body slots in use. Behind a proxy each call
reaches one worker and shows that worker's numbers. The realtime workers are not registered in
the `workers` table, so `GET /v1/admin/status` of the API does not list them. The probes
(`/healthz`, `/readyz`) and the metrics (`speech_recognize_*`) are on
[Monitoring](../operators/monitoring.md).

## What's next

- [Realtime recognition](../integrators/realtime.md): the request and its answers.
- [Settings: Realtime worker](../operators/settings.md#realtime-worker).
