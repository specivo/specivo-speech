# The database

Every process except `models` keeps its state in one PostgreSQL database (version 19, the version
the examples and the tests use). It can be a server you already run or the bundled one of the
compose examples, reached directly or through PgBouncer. The service needs nothing from a
session: no session `SET`, no session advisory lock, no temporary table, no prepared statement.
So the same code runs on a direct connection and behind a pooler in session or transaction mode.

Only [the local profile](local-profile.md) uses SQLite instead, in one process and with a file it
manages itself. The server processes refuse a `sqlite:` URL.

## Topologies

| Topology | Compose files | `DATABASE_URL` of the services |
|---|---|---|
| Your own server | `compose.yml` (the default) | Yours, from `.env` |
| The bundled server | `compose.yml` + `compose.postgres.yml` | `postgresql://postgres:5432/<DATABASE_NAME>`, set by the overlay |
| PgBouncer in front of your own server | `compose.yml` + `compose.pgbouncer.yml` | `postgresql://pgbouncer:6432/<DATABASE_NAME>`, set by the overlay |
| PgBouncer in front of the bundled server | `compose.yml` + `compose.postgres.yml` + `compose.pgbouncer.yml` | The same |
| A remote GPU pool | `deploy/gpu-vm/compose.pool.yml` on the GPU machine | The always-on deployment's server or PgBouncer, over a private link |

Each of `deploy/local`, `deploy/cpu-server` and `deploy/gpu-vm` has the three files. Pick the
overlays with `COMPOSE_FILE` in the `.env` next to them (`docker compose` reads it there), or
with `-f` on the command line; `compose.pgbouncer.yml` always comes last:

```sh
COMPOSE_FILE=compose.yml                                          # your own PostgreSQL
COMPOSE_FILE=compose.yml:compose.postgres.yml                     # the bundled PostgreSQL
COMPOSE_FILE=compose.yml:compose.pgbouncer.yml                    # PgBouncer in front of your own
COMPOSE_FILE=compose.yml:compose.postgres.yml:compose.pgbouncer.yml   # PgBouncer in front of the bundled one
```

`make dev-up` uses `compose.yml` and `compose.postgres.yml` of `deploy/local`.

### Your own server

`compose.yml` holds the services and no database. `DATABASE_URL` in `.env` names your server,
and the services reach it over external Docker networks that you create and attach the
database (or its pooler) to:

| Network | Name (setting, default) | Who joins it |
|---|---|---|
| `db_net` | `SPEECH_DB_NETWORK`, `speech_db` | the API, the realtime worker, the housekeeper, `migrate` |
| `daemon_db` (`local`, `gpu-vm`) | `SPEECH_DAEMON_DB_NETWORK`, `speech_daemon_db` | the inference daemon |
| `media_db` (`local`, `gpu-vm`) | `SPEECH_MEDIA_DB_NETWORK`, `speech_media_db` | the media worker |
| `media_db_net` (`cpu-server`) | `MEDIA_DB_NETWORK`, `speech_media_db` | the inference daemon and the media worker |

```sh
docker network create --internal speech_media_db
docker network connect speech_media_db <postgres or pooler container>
```

The daemons' networks are internal: they hold the database and nothing else. A database that
is not a container on this host has no place on them; put PgBouncer in front of it
(`compose.pgbouncer.yml`): the daemons then reach PgBouncer on internal networks of their own,
and only PgBouncer needs a route to the server.

The schema owner is `DATABASE_USER` with `DATABASE_PASSWORD`; it needs CREATEROLE for
`roles grant --create`, or a DBA runs the output of `specivo-speech roles sql`
([Database roles](../security/database-roles.md)).

### The bundled server

`compose.postgres.yml` adds a `postgres` service (`SPECIVO_SPEECH_PG_IMAGE`, default
`postgres:19`). On its first start it creates the database `DATABASE_NAME` (default `speech`) and
its owner, the role `DATABASE_USER` (default `speech`) with `DATABASE_PASSWORD`. Every service gets `DATABASE_URL` pointing at it; the
one in `.env` is not used. The database's networks become internal networks of the project, so
nothing else on the host reaches the server. Its data is the named volume `postgres_data`, or
`$SPEECH_DATA_DIR/postgres` ([The data directory](data-directory.md)). The `local` example also
publishes it on `127.0.0.1:5454` (`DEV_POSTGRES_PORT`).

Since 0.4.0 the schema owner is not a superuser: it may log in, create the process roles
(`CREATEROLE`) and do everything in its own database, and that is all `migrate` and `roles grant`
need. The cluster's superuser is `postgres`. It has no password, so nobody can log in as it over
the network; for maintenance, use the container:

```sh
docker compose exec postgres psql -U postgres
```

The first start does this in one transaction. When it fails (a `DATABASE_USER` PostgreSQL does not
allow, such as a name that starts with `pg_`), `docker compose logs postgres` shows the error
without the statement, which would hold the password. The data directory is not empty any more, so
a second start (`cpu-server` makes it by itself) skips the step and leaves a server without the
owner and with a password on `postgres`: correct `.env`, remove the new volume
(`docker compose down`, then `docker volume rm <project>_postgres_data`, or empty
`$SPEECH_DATA_DIR/postgres`) and start again.

This is done once, on an empty data directory. A data directory that exists is used as it is. If
it was created by an earlier version, `DATABASE_USER` is that cluster's superuser: everything keeps
working, and `doctor` warns (`schema_owner`). PostgreSQL does not let the superuser a cluster was
created with be demoted, so getting a plain owner means a new cluster: dump the database
(`pg_dump -Fc --no-owner --no-privileges`), start with an empty data directory, restore as the new
owner (`pg_restore --no-owner --no-privileges`), then run `migrate`, which creates the process
roles and grants their rights.

On your own server, create the owner the same way:

```sql
CREATE ROLE speech WITH LOGIN CREATEROLE PASSWORD '...';
CREATE DATABASE speech OWNER speech;
```

### PgBouncer

`compose.pgbouncer.yml` puts PgBouncer 1.26 (the `edoburu/pgbouncer` image, pinned by digest) in
front of either server:

- Every service but `migrate` connects to `postgresql://pgbouncer:6432/<DATABASE_NAME>` with
  `DATABASE_POOLER` set to `PGBOUNCER_POOL_MODE`. `migrate` keeps its direct route
  (`DATABASE_URL`, or `MIGRATION_DATABASE_URL` when set).
- `pgbouncer.ini` belongs to the overlay (written by its entry point into a small tmpfs at
  `/etc/pgbouncer`), not to the image's own entry point: one
  database, served under the name it has on the server, no wildcard entry, no `auth_user`, no
  admin or stats users, no Unix socket, `max_prepared_statements = 0`,
  `server_reset_query = DISCARD ALL`.
- PgBouncer runs as uid 10005 on a read-only root (only `/etc/pgbouncer` is a writable tmpfs),
  without capabilities.
- `migrate` writes PgBouncer's `auth_file` into the volume `pgbouncer_auth` at every `up`
  ([Authentication](#pgbouncer-authentication)). PgBouncer starts after it, and reloads the
  file by itself whenever it is replaced (its start script checks every 5 s and sends it
  SIGHUP).
- The inference daemon and the media worker reach PgBouncer on internal networks of their own
  (`daemon_db` and `media_db`; `media_db_net` in `cpu-server`), never on the database's
  network.

| Setting (`.env`) | Default | Meaning |
|---|---|---|
| `DATABASE_NAME` | `speech` | The database's name on the server; PgBouncer serves this one database under the same name |
| `PGBOUNCER_POOL_MODE` | `transaction` | `transaction` or `session`; the services' `DATABASE_POOLER` follows it |
| `PGBOUNCER_DB_HOST`, `PGBOUNCER_DB_PORT` | `postgres`, `5432` | The server: the bundled one by default; your own must be reachable from `db_net` |
| `PGBOUNCER_POOL_SIZE` | `10` | Server connections per role (`default_pool_size`) |
| `PGBOUNCER_MAX_CLIENT_CONN` | `500` | Client connections in all |
| `PGBOUNCER_SERVER_TLS_SSLMODE` | none: required | TLS to the server. `verify-full` for a server on another host; `disable` only for the bundled one, on the project's internal network |
| `PGBOUNCER_SERVER_TLS_CA_FILE` | `/etc/ssl/certs/ca-certificates.crt` | The authorities `verify-full` checks against; mount a private authority's file yourself |
| `PGBOUNCER_CLIENT_TLS_SSLMODE` | `disable` | TLS from the clients: `disable` while they are on the project's internal networks, `require` when they come from another host |
| `PGBOUNCER_CLIENT_TLS_KEY_FILE`, `PGBOUNCER_CLIENT_TLS_CERT_FILE` | empty | The key and certificate PgBouncer presents with client TLS. Mount them yourself, the key readable by uid 10005 only |

### A remote GPU pool

`deploy/gpu-vm/compose.pool.yml` runs only an inference daemon on a GPU machine that joins an
always-on deployment ([The GPU machine](gpu-machine.md)). It requires `DATABASE_URL`: the
always-on deployment's PostgreSQL, or its PgBouncer, over a private link (VPN, private network or
a tunnel), never the public internet without TLS. It connects as `speech_worker` with
`SPEECH_DB_PASSWORD_WORKER` and never holds the schema owner's password. TLS is on by default:
the file sets `PGSSLMODE=verify-full` and `PGSSLROOTCERT=system` (the system's authorities),
which apply where the URL sets nothing.

Through the always-on side's PgBouncer: set `PGBOUNCER_CLIENT_TLS_SSLMODE=require` there with a
key and certificate, publish port 6432 on a private address only, and give the pool
`DATABASE_URL=postgresql://<always-on host>:<port>/<DATABASE_NAME>` and `DATABASE_POOLER` set to
the pool mode.

## Settings

The connection settings are read by every process and command except `models`.

| Setting | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | unset | Required. `postgresql://HOST[:PORT]/DATABASE[?libpq parameters]` (`postgres://` and `postgresql+psycopg://` too) |
| `DATABASE_USER` | unset | The role to connect as. Unset: libpq's default (`PGUSER`, else the account's name) |
| `DATABASE_PASSWORD` | empty | Required, unless `DATABASE_PASSWORD_FILE` is set. Unset, empty or a development password (`devpassword`, `dev-<role>-password`) stops the process unless `ENVIRONMENT=development` |
| `DATABASE_PASSWORD_FILE` | unset | A file that holds the password. Wins over `DATABASE_PASSWORD` ([Secrets from files](settings.md#secrets-from-files)) |
| `MIGRATION_DATABASE_URL` | unset: `DATABASE_URL` | Where schema changes and grants run: `migrate`, `MIGRATE_ON_START`, `roles`, and the grants after a migration. Same rules as `DATABASE_URL` |
| `DATABASE_POOLER` | `none` | What sits in front of PostgreSQL: `none`, `session` or `transaction` |
| `QUEUE_LISTEN` | unset | The daemons LISTEN for new jobs. Unset: on, unless `DATABASE_POOLER=transaction`. `true` with `transaction` stops the daemon at start |
| `QUEUE_POLL_SECS` | `5` | The daemons poll for new jobs this often, also while they LISTEN |
| `API_DB_POOL_SIZE`, `_MAX_OVERFLOW`, `_TIMEOUT_SECS` | `10`, `20`, `10` | The API's pool |
| `REALTIME_DB_POOL_SIZE`, `_MAX_OVERFLOW`, `_TIMEOUT_SECS` | `2`, `4`, `3` | The realtime worker's pool |
| `WORKER_DB_POOL_SIZE`, `_MAX_OVERFLOW`, `_TIMEOUT_SECS` | `2`, `4`, `10` | The pool of each daemon, the housekeeper and the commands |
| `PGSSLMODE`, `PGSSLROOTCERT`, `PGSSLKEY` | unset | libpq's own TLS defaults, used where the URL does not set the parameter |
| `DB_ROLE_PREFIX` | `speech_` | The names of the process roles |
| `SPEECH_DB_PASSWORD_<ROLE>`, `..._FILE` | unset | Read by `roles grant` only: the password each process role gets. The file wins over the variable |

The compose examples also read `DATABASE_NAME`, `SPECIVO_SPEECH_PG_IMAGE`, the network names and
the `PGBOUNCER_*` settings above.

### The URL

- **No credentials.** A user or password in the URL is refused, and so are the query keys
  `user`, `password`, `sslpassword`, `passfile` and `service`. A URL that ends up in a log line
  gives nothing away; the role goes in `DATABASE_USER`, the password in `DATABASE_PASSWORD` or
  `DATABASE_PASSWORD_FILE`.
- **libpq's parameters pass through unchanged**: `sslmode`, `sslrootcert`, `sslcert`, `sslkey`,
  `target_session_attrs`, `connect_timeout`, `options` and the rest. A key must be a libpq name,
  lower-case letters and `_` only; anything else is refused rather than guessed at. When a key is
  repeated, the last one wins, as in libpq.
- **`host=` and `hostaddr=` in the query are where libpq connects.** They win over the host after
  `//`, and `doctor` judges TLS by them.
- One database after the host, no fragment.

```sh
DATABASE_URL=postgresql://db.example.test:5432/speech?sslmode=verify-full&sslrootcert=system
DATABASE_URL=postgresql://db.example.test/speech?sslmode=verify-full&sslrootcert=/run/secrets/db-ca.pem
DATABASE_URL=postgresql:///speech?host=/run/postgresql                                 # a Unix socket
DATABASE_URL=postgresql:///speech?host=db1.example.test,db2.example.test&target_session_attrs=read-write
```

The services add their own connection parameters: `application_name=specivo-speech`, a 10 s
connect timeout, TCP keepalives (after 30 s idle, every 10 s, 3 misses) and a 30 s TCP user
timeout. They set no statement timeout.

### The password file

`DATABASE_PASSWORD_FILE` is read again for every new connection, so a sidecar can replace it with
a fresh password or token and no restart is needed. The file must not be readable by others,
nor writable by anyone but its owner (mode `0400`, or `0440` for a group); otherwise the process
refuses it. A trailing line break is dropped.

## Poolers

Set `DATABASE_POOLER` to what sits between the services and PostgreSQL. `doctor` checks it
against what the connection shows (`db_pooler`).

### Transaction mode

A client gets a server connection for one transaction only, so:

- **No LISTEN.** A notification would reach whichever server connection ran the LISTEN. The
  daemons poll for new jobs every `QUEUE_POLL_SECS` instead, so a new job may wait up to that
  long before a daemon claims it. `QUEUE_LISTEN=true` is refused.
- **Migrations take a direct route.** Set `MIGRATION_DATABASE_URL` to the server itself.
  `compose.pgbouncer.yml` keeps `migrate` direct by itself; with `MIGRATE_ON_START=true` behind a
  transaction pooler and no `MIGRATION_DATABASE_URL`, `doctor` warns.
- **No `options=` in the URL.** PgBouncer refuses startup parameters it does not know, unless
  `ignore_startup_parameters` or `track_extra_parameters` lists them.
- **Per-role settings with `ALTER ROLE ... SET`.** The server applies them when PgBouncer opens a
  server connection for that role:

    ```sql
    ALTER ROLE speech_api SET idle_in_transaction_session_timeout = '60s';
    ```

    The same for `speech_worker`, `speech_media`, `speech_realtime` and `speech_housekeeper`.

The services prepare no statements, so PgBouncer needs no prepared-statement support
(`max_prepared_statements = 0` in the overlay).

### Session mode

Each client connection holds a server connection for as long as it is open. LISTEN works, and
`QUEUE_LISTEN` stays on. But every connection of a process's pool, and each daemon's listener,
occupies a server connection while it is open, so the pooler's pool for a role
(`PGBOUNCER_POOL_SIZE`) must hold the size plus overflow of every process of that role. A client
beyond it waits in PgBouncer's queue.

## TLS

Use TLS to any database that is not on this machine or on the project's internal network, and
verify the server's name: `sslmode=verify-full`.

- **In the URL**: `sslmode=verify-full` with `sslrootcert=` the path of the authority's file in
  the container, or `sslrootcert=system` for the system's authorities. A client certificate:
  `sslcert=` and `sslkey=` (the key readable by its owner only).
- **libpq's environment**: `PGSSLMODE`, `PGSSLROOTCERT` and `PGSSLKEY` apply where the URL does not
  set the parameter; the URL wins. libpq's own default is `sslmode=prefer`, which neither
  requires TLS nor checks the server. `compose.pool.yml` sets `PGSSLMODE=verify-full` and
  `PGSSLROOTCERT=system`.
- **Only on a private link that is already encrypted** (a VPN, an encrypted tunnel) may
  `sslmode=disable` be the choice.
- **PgBouncer's link to the server**: `PGBOUNCER_SERVER_TLS_SSLMODE` has no default:
  `verify-full` for a server on another host (against `PGBOUNCER_SERVER_TLS_CA_FILE`), `disable`
  only for the bundled server.
- **The clients' link to PgBouncer**: `PGBOUNCER_CLIENT_TLS_SSLMODE=require` with a key and
  certificate when clients come from another host; the clients then use `sslmode=verify-full`.

What `doctor` checks:

| Check | Looks at | Fails when | Warns when |
|---|---|---|---|
| `db_tls` | The link to `DATABASE_URL`'s hosts; behind a pooler, the link to the pooler | TLS is not in use to a remote host; the client key cannot be read | `sslmode=disable` to a remote host; `verify-ca`; `prefer`, `require` or `allow`; a client key readable by others than its owner |
| `db_server_tls` | Behind a pooler: the pooler's link to PostgreSQL (`pg_stat_ssl` of the server process) | | No TLS to a server reached on an address other than loopback |
| `db_migration_tls` | The link to `MIGRATION_DATABASE_URL`, when set | as `db_tls` | as `db_tls` |

A Unix socket, a loopback address, `localhost` and the bundled service names `postgres` and
`pgbouncer` count as local: TLS is not required there.

## PgBouncer authentication

PgBouncer checks each role's password itself and then logs in to the server as that role. The
service's roles have SCRAM-SHA-256 verifiers, made on the client side: neither the server's
statement log nor PgBouncer ever sees a password in clear. The schema owner is never a PgBouncer
user: `roles` and `migrate` run over `MIGRATION_DATABASE_URL` (else `DATABASE_URL`), directly.

### A userlist (`auth_file`)

```sh
specivo-speech roles grant --create --pgbouncer-userlist /data/pgbouncer/userlist.txt
```

This is what `compose.pgbouncer.yml`'s `migrate` runs at every `up`. It grants the roles as
`roles grant` does, sets every role's password, and writes the same SCRAM verifiers to the file
(`"speech_api" "SCRAM-SHA-256$..."` lines). PgBouncer reads it with `auth_type = scram-sha-256`
and logs in to the server with SCRAM pass-through.

- **Passwords**: each existing role needs `SPEECH_DB_PASSWORD_<ROLE>` (or `..._FILE`). A role
  being created gets a random password only when the command runs on a terminal, printed once;
  in a container, set all five.
- **The file is merged**: only this deployment's roles are replaced. Lines of other users and
  comments stay as they are, so one `auth_file` can serve other databases too.
- **Written safely**: mode `0600`, replaced atomically.
- **No needless rotation**: a verifier already in the file that matches the password is set
  again unchanged, so a running PgBouncer keeps working.
- After a change, PgBouncer must reload the file (`RELOAD` on its console, or SIGHUP). The
  compose overlay does this by itself.

### `auth_query`

For a PgBouncer of your own that looks the verifiers up in the database instead:

```sh
specivo-speech roles sql --pgbouncer-auth-query
```

It prints SQL for a superuser to run once in the service's database (`pg_authid` needs one): a
login role `speech_pgbouncer` with no other attributes, a new schema `pgbouncer` (a plain
`CREATE SCHEMA`, which fails rather than take over one that exists), and a `SECURITY DEFINER`
function `pgbouncer.user_lookup` that returns the verifier of the service's five roles only, by
their exact names (never a superuser, a role that cannot log in or an expired one), callable by
`speech_pgbouncer` alone. Give that role a password with `\password speech_pgbouncer` and set,
as the output says:

```ini
auth_user = speech_pgbouncer
auth_query = SELECT usename, passwd FROM pgbouncer.user_lookup($1)
```

`auth_file` then holds one line, for the lookup role: `"speech_pgbouncer" "<its SCRAM verifier>"`.
The output ends with `GRANT CONNECT ON DATABASE <database>`: put in the database's name before
you run it.

## Connection budget

Each process keeps a pool: its size stays open, up to the overflow more under load. A daemon
that LISTENs holds one more connection, its listener. With the defaults:

| Process | Connections |
|---|---|
| API | 10 + 20 |
| Realtime worker | 2 + 4 |
| Each inference daemon, media worker and housekeeper | 2 + 4 |
| Each daemon (inference or media) with LISTEN on | 1 more |

One of each, LISTEN on, comes to 56 at most. On a direct connection the sum over every process
must stay below the server's `max_connections`, minus its reserved connections and what other
clients use. A role's `CONNECTION LIMIT` caps its processes together.

Behind PgBouncer the clients count against `PGBOUNCER_MAX_CLIENT_CONN` (500). In transaction mode
the server sees at most `PGBOUNCER_POOL_SIZE` connections per role (10, so at most 50 for the five
roles), whatever the clients hold. In session mode each client connection holds a server one,
so size `PGBOUNCER_POOL_SIZE` for the largest role's peak ([Session mode](#session-mode)).

A request of the API or the realtime worker that finds no free connection within its wait is
answered `503 busy` with `Retry-After`; in the daemons, the housekeeper and the commands the
operation fails. `doctor` compares each process's peak with the server's free connections and the
role's limit (`db_connections`).

## Run leases

The housekeeper's retention sweep and blob sweep run in one housekeeper of the deployment at a
time. Each run first takes a lease, a row of `service_leases` (`retention_sweep`, `blob_sweep`):

- **Taking** is one statement on the database's clock: the lease is taken when it is free,
  expired or already this housekeeper's. Nothing is held between statements, no session, no
  open transaction, so a lease holds the same way directly and through a pooler in either mode.
- **Its lifetime** is the run's own time limit (`HOUSEKEEPER_SWEEP_MAX_SECS`,
  `BLOB_SWEEP_MAX_SECS`) plus 60 s. The runs stop at their limit between items, so a lease is
  never renewed.
- **Giving it back** marks it expired at once: `expires_at` is set to `acquired_at`.
- **A housekeeper that dies** keeps its lease until it expires; then another one takes it. A run
  that outlasts its lease may overlap a second one: the sweeps are idempotent, so the lease only
  saves the repeated work.

`doctor --process housekeeper` lists who holds each lease and until when (`service_leases`). It
warns about a lease that ran out without being given back: its last run crashed or overran its
time.

## What doctor checks

Run `specivo-speech doctor --process <name>` in each container ([The doctor command](doctor.md)).
The database checks:

| Check | What it checks |
|---|---|
| `db_url` | `DATABASE_URL` (and `MIGRATION_DATABASE_URL`) is set, PostgreSQL, without credentials; warns on `options=` behind a pooler |
| `db_tls`, `db_server_tls`, `db_migration_tls` | [TLS](#tls) |
| `db_pooler` | `DATABASE_POOLER` against a probe: two clients in short transactions see each other's server processes only behind a transaction pooler. Warns when the URL's port differs from the server's and `DATABASE_POOLER=none` (a pooler, or only a port mapping) |
| `queue_listen` | Daemons: a notification arrives on the listener, or the worker polls |
| `db_connections` | The process's peak connections against the server's free ones and the role's limit |
| `db_migration_path` | `MIGRATION_DATABASE_URL` is direct (fails behind a transaction pooler) and, with `MIGRATE_ON_START=true`, the schema owner's |
| `service_leases` | Housekeeper: the [run leases](#run-leases) |
| `db_role_timeouts` | `idle_in_transaction_session_timeout` is set for the role |

## Testing through PgBouncer

`make test-pgbouncer` runs the tests marked `pgbouncer` through PgBouncer in front of the test
database, in transaction mode (`PGBOUNCER_MODE=session` for session mode).

## What's next

- [Database roles](../security/database-roles.md)
- [Settings](settings.md#database)
- [Deployment profiles](deployment-profiles.md)
- [The doctor command](doctor.md)
- [Production checklist](production.md)
