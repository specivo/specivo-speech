"""Database roles per process: each process connects with only the rights it needs.

The schema owner (the role that runs ``specivo-speech migrate``) owns every table and
runs the operator's commands (``keys``, ``tenants``, ``retention``, ``audit``, ``roles``).
The services connect as data roles (``DB_ROLE_PREFIX``, default ``speech_``):

- ``speech_api``: the HTTP API;
- ``speech_worker``: a batch daemon with the inference pool (or both pools);
- ``speech_media``: a batch daemon with the media pool only (``WORKER_POOLS=media``);
- ``speech_realtime``: the realtime recognize worker;
- ``speech_housekeeper``: the housekeeper.

``MATRIX`` lists every right of every role; anything not listed is not granted (no DDL,
TRUNCATE, REFERENCES or TRIGGER for any of them). The test suite's role guard
(``tests/role_guard.py``) checks every statement each process runs against it, and
``tests/test_db_roles.py`` that PostgreSQL refuses the rest.

``grant_statements`` turns the matrix into SQL: per role, revoke everything on the
schema's tables, sequences and functions, then grant what the matrix says, in one
transaction (``apply``). ``specivo-speech roles grant`` runs it (``--create`` creates the
missing roles), and ``migrate`` runs it again after every upgrade for the roles that
exist, so a new table gets its grants with the migration that adds it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from sqlalchemy import Connection, text

from specivo_speech.core.settings_security import check_prefix


@dataclass(frozen=True)
class Grant:
    """Rights on one table: SELECT (every column, or these), INSERT (every column, or
    these), UPDATE (every column, or these), DELETE."""

    select: bool | tuple[str, ...] = False
    insert: bool | tuple[str, ...] = False
    update: bool | tuple[str, ...] = False
    delete: bool = False

    def allows(self, privilege: str) -> bool:
        kind, _, column = privilege.partition("(")
        column = column.rstrip(")")
        if kind == "SELECT":
            # A statement's reads are checked per table (``tests/role_guard.py``); column
            # limits are proven against the database (``tests/test_db_roles.py``).
            if not column:
                return bool(self.select)
            return self.select is True or (isinstance(self.select, tuple) and column in self.select)
        if kind == "DELETE":
            return self.delete
        if kind == "LOCK":  # FOR UPDATE / FOR SHARE: UPDATE on at least one column
            return bool(self.update)
        rights = {"INSERT": self.insert, "UPDATE": self.update}.get(kind)
        if rights is None:
            return False
        return rights is True or (isinstance(rights, tuple) and column in rights)


def g(
    letters: str,
    *,
    select: tuple[str, ...] | None = None,
    insert: tuple[str, ...] | None = None,
    update: tuple[str, ...] | None = None,
) -> Grant:
    """``g("SIUD")``: the letters of the rights; ``select=``/``insert=``/``update=`` limit
    those to columns."""
    return Grant(
        select=select if select is not None else "S" in letters,
        insert=insert if insert is not None else "I" in letters,
        update=update if update is not None else "U" in letters,
        delete="D" in letters,
    )


EXPIRE_FUNCTION = "audit_log_expire"
CLEAR_FUNCTION = "audit_log_clear_addresses"
TOOL_KILLED_FUNCTION = "audit_media_tool_killed"
# The audit log: every column but those the database sets (id, at, db_role).
AUDIT_INSERT = (
    "tenant_id",
    "actor_kind",
    "actor_key_id",
    "action",
    "target_kind",
    "target_id",
    "ip",
    "request_id",
    "details",
)

ROLES = ("api", "worker", "media", "realtime", "housekeeper")

# Locking a row (FOR UPDATE) needs UPDATE on some column: this one, changed by nobody
# but the owner's commands and the housekeeper.
_LOCK_ONLY = ("updated_at",)
_READ = g("S")
_KEY_USE = g("S", update=("last_used_at",))
_AUDIT = g("", insert=AUDIT_INSERT)
# Vendor credentials (remote engines, 0.4.0) without their sealed secret: what the API reads
# (it writes a tenant's secret, never reads one back; only the worker opens one for a job).
_CREDENTIAL_META = ("id", "vendor", "label", "endpoint", "region", "created_at", "updated_at")
_CREDENTIAL_PUT = ("id", "created_at", "label", "endpoint", "region", "sealed_secret", "updated_at")
# What the worker reads of the submitting key, to check it again before audio leaves.
_KEY_REMOTE = ("id", "tenant_id", "remote_allowed", "revoked_at", "expires_at")
# What a worker may set of the events and usage records it writes. Not whether an event was
# dispatched, nor when the work was done (no backdating past a quota's day).
_EVENT_INSERT = ("id", "tenant_id", "type", "subject_id", "payload", "created_at", "endpoint_id")
_USAGE_INSERT = ("tenant_id", "key_id", "job_id", "kind", "model_id", "audio_ms", "compute_ms", "device")
# A call to a remote engine, which only the inference worker makes.
_REMOTE_USAGE_INSERT = (
    "location",
    "vendor",
    "bytes_out",
    "cost_micros",
    "currency",
    "cost_estimated",
    "vendor_request_id",
    "call_failed",
)
# A transcript an edit re-timed: its row, and with ``delete_source`` the old one's tombstone.
_TRANSCRIPT_INSERT = (
    "id",
    "created_at",
    "tenant_id",
    "job_id",
    "blob_key",
    "bytes",
    "sha256",
    "json_bytes",
    "format_version",
    "languages",
    "duration_ms",
    "segment_count",
    "expires_at",
)
# The media worker reads what finds the content and its state: not the checksum, which could
# confirm a guessed text.
_TRANSCRIPT_READ = ("id", "tenant_id", "job_id", "blob_key", "json_bytes", "deleted_at")
_TRANSCRIPT_TOMBSTONE = ("deleted_at", "deleted_by", "sha256")
_JOB_WORK = {
    "alembic_version": _READ,
    "deletion_receipts": g("SIU"),
    "files": g("SIU"),
    "job_events": g("SI"),
    "jobs": g("SU"),
    "outbox_events": g("", insert=_EVENT_INSERT),
    "tenants": g("S", update=_LOCK_ONLY),
    "transcripts": g("S", insert=_TRANSCRIPT_INSERT, update=_TRANSCRIPT_TOMBSTONE),
    "usage_records": g("S", insert=_USAGE_INSERT),
    "workers": g("SIUD"),
}

MATRIX: dict[str, dict[str, Grant]] = {
    # The HTTP API: tenants' requests. Never deletes a file row or a key; reads keys and
    # records their use only.
    "api": {
        "alembic_version": _READ,
        "api_keys": _KEY_USE,
        "audit_log": g("S", insert=AUDIT_INSERT),
        "deletion_receipts": g("SIU"),
        "files": g("SIU"),
        "idempotency_keys": g("SIUD"),
        "job_events": g("SI"),
        "jobs": g("SIUD"),
        "outbox_events": g("I"),
        "recognize_calls": _READ,
        "tenants": g("S", update=_LOCK_ONLY),
        "transcripts": g("SU"),
        "url_fetches": g("SIU"),
        "usage_records": _READ,
        "vendor_credentials": g("ID", select=("tenant_id", *_CREDENTIAL_META), update=_CREDENTIAL_PUT),
        "deployment_vendor_credentials": g("", select=_CREDENTIAL_META),
        "webhook_deliveries": g("SI"),
        "webhook_endpoints": g("SIUD"),
        "webhook_send_buckets": g("SI", update=("full_at",)),
        "workers": _READ,
    },
    # A batch daemon with the inference pool (and maybe the media pool): runs jobs, writes
    # transcripts. No keys, webhook endpoints or idempotency keys. For remote engines (0.4.0)
    # it reads vendor credentials and the remote permission of the job's key (those columns
    # only), and writes the audit row of each dispatch (insert only).
    "worker": {
        **_JOB_WORK,
        "api_keys": g("", select=_KEY_REMOTE),
        "vendor_credentials": _READ,
        "deployment_vendor_credentials": _READ,
        "audit_log": _AUDIT,
        "usage_records": g("S", insert=(*_USAGE_INSERT, *_REMOTE_USAGE_INSERT)),
    },
    # A daemon with the media pool only (it runs ffmpeg on clients' files): jobs, files, and since
    # 0.4.0 transcripts, which an edit carries onto its output. No keys, webhook endpoints or
    # costs of remote calls, and of the audit log only the function that records a killed tool.
    "media": {
        **_JOB_WORK,
        "transcripts": g("", select=_TRANSCRIPT_READ, insert=_TRANSCRIPT_INSERT, update=_TRANSCRIPT_TOMBSTONE),
    },
    # The realtime worker: checks keys, records usage, and audits throttled key lookups.
    "realtime": {
        "alembic_version": _READ,
        "api_keys": _KEY_USE,
        "audit_log": _AUDIT,
        "recognize_calls": g("SID"),
        "tenants": _READ,
        "usage_records": g("SI"),
    },
    # The housekeeper: retention (it alone deletes usage records, past their window), purges
    # (every tenant table but usage records), the blob sweep, webhook delivery, gauges, and the
    # audit log's expiry and the clearing of a purged tenant's addresses (through the functions).
    "housekeeper": {
        "alembic_version": _READ,
        "api_keys": g("SD"),
        "audit_log": _AUDIT,
        "deletion_receipts": g("SIUD"),
        "files": g("SUD"),
        "idempotency_keys": g("SD"),
        "job_events": g("SD"),
        "jobs": g("SUD"),
        "outbox_events": g("SIUD"),
        "recognize_calls": g("SD"),
        # The sweeps' run leases (``store.leases``): take, renew, release; never delete.
        "service_leases": g("SIU"),
        "tenants": g("SU"),
        "transcripts": g("SUD"),
        "url_fetches": g("SUD"),
        "usage_records": g("SD"),
        "vendor_credentials": g("SD"),
        "webhook_deliveries": g("SIUD"),
        "webhook_endpoints": g("SUD"),
        "webhook_send_buckets": g("SD"),
        "workers": g("SIUD"),
    },
}
# The owner's functions (``SECURITY DEFINER``) each role may run.
EXECUTE: dict[str, tuple[str, ...]] = {
    "worker": (TOOL_KILLED_FUNCTION,),
    "media": (TOOL_KILLED_FUNCTION,),
    "housekeeper": (EXPIRE_FUNCTION, CLEAR_FUNCTION),
}


def allows(role: str, table: str, privilege: str) -> bool:
    """Whether ``role`` may do ``privilege`` (``SELECT``, ``INSERT(col)``, ``UPDATE(col)``,
    ``DELETE``, ``LOCK``, ``EXECUTE``) on ``table`` (or function)."""
    if privilege == "EXECUTE":
        return table in EXECUTE.get(role, ())
    grant = MATRIX[role].get(table)
    return grant is not None and grant.allows(privilege)


def role_name(prefix: str, role: str) -> str:
    return f"{check_prefix(prefix)}{role}"


def role_names(prefix: str) -> dict[str, str]:
    return {role: role_name(prefix, role) for role in ROLES}


# -- SQL --------------------------------------------------------------------------------------------

_FUNCTION_SIGNATURES = {
    EXPIRE_FUNCTION: f"{EXPIRE_FUNCTION}(integer)",
    CLEAR_FUNCTION: f"{CLEAR_FUNCTION}(uuid)",
    TOOL_KILLED_FUNCTION: f"{TOOL_KILLED_FUNCTION}(uuid, uuid, text)",
}


def _columns(columns: tuple[str, ...], quote: Callable[[str], str]) -> str:
    return "(" + ", ".join(quote(c) for c in columns) + ")"


def _table_grants(grant: Grant) -> list[tuple[str, tuple[str, ...] | None]]:
    out: list[tuple[str, tuple[str, ...] | None]] = []
    for kind, rights in (("SELECT", grant.select), ("INSERT", grant.insert), ("UPDATE", grant.update)):
        if rights is True:
            out.append((kind, None))
        elif rights:
            out.append((kind, tuple(rights)))
    if grant.delete:
        out.append(("DELETE", None))
    return out


def grant_statements(role: str, name: str, quote: Callable[[str], str], schema: str = "public") -> list[str]:
    """The SQL that gives role ``name`` (one of ``ROLES``) exactly its rights in ``schema``:
    everything revoked first, then the matrix granted."""
    who, where = quote(name), quote(schema)
    sql = [
        f"REVOKE ALL ON ALL TABLES IN SCHEMA {where} FROM {who}",
        f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA {where} FROM {who}",
        f"REVOKE ALL ON ALL FUNCTIONS IN SCHEMA {where} FROM {who}",
        f"GRANT USAGE ON SCHEMA {where} TO {who}",
    ]
    for table, grant in sorted(MATRIX[role].items()):
        target = f"{where}.{quote(table)}"
        for kind, columns in _table_grants(grant):
            listed = "" if columns is None else " " + _columns(columns, quote)
            sql.append(f"GRANT {kind}{listed} ON {target} TO {who}")
    for function in EXECUTE.get(role, ()):
        sql.append(f"GRANT EXECUTE ON FUNCTION {where}.{_FUNCTION_SIGNATURES[function]} TO {who}")
    return sql


def database_statements(database: str, names: Iterable[str], quote: Callable[[str], str]) -> list[str]:
    """Only the roles (and the owner) may connect to the database or make temporary tables
    there; nobody but the owner creates in ``public``. Needs the database's owner."""
    db = quote(database)
    sql = [
        f"REVOKE CONNECT, TEMPORARY ON DATABASE {db} FROM PUBLIC",
        "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
    ]
    sql += [f"REVOKE EXECUTE ON FUNCTION public.{signature} FROM PUBLIC" for signature in _FUNCTION_SIGNATURES.values()]
    sql += [f"GRANT CONNECT ON DATABASE {db} TO {quote(name)}" for name in names]
    return sql


# Attributes of a created role: it can log in and nothing else (no inheritance of other
# roles' rights either).
ROLE_ATTRIBUTES = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT"


def create_statement(name: str, verifier: str, quote: Callable[[str], str]) -> str:
    """``CREATE ROLE`` with a SCRAM verifier made on the client (``verifier``): the plain
    password never reaches the server or its statement log."""
    return f"CREATE ROLE {quote(name)} WITH {ROLE_ATTRIBUTES} PASSWORD {_literal(verifier)}"


def password_statement(name: str, verifier: str, quote: Callable[[str], str]) -> str:
    return f"ALTER ROLE {quote(name)} WITH PASSWORD {_literal(verifier)}"


def _literal(verifier: str) -> str:
    if not re.fullmatch(r"SCRAM-SHA-256\$[0-9]+:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+", verifier):
        raise ValueError("not a SCRAM-SHA-256 verifier")
    return f"'{verifier}'"


def tables() -> list[str]:
    return sorted({table for grants in MATRIX.values() for table in grants})


# -- applying it ------------------------------------------------------------------------------------


@dataclass
class GrantReport:
    """What ``apply`` did: the roles granted, those created, those given a new password,
    the roles of the matrix that do not exist, and whether the database's own rights
    (connect, temporary tables) were narrowed (only the database's owner can)."""

    granted: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    passwords_set: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    database_restricted: bool = False
    # Role name -> the SCRAM verifier just set on the server (for PgBouncer's auth_file).
    verifiers: dict[str, str] = field(default_factory=dict)


def existing_roles(conn: Connection, names: Iterable[str]) -> set[str]:
    rows = conn.execute(text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:names)"), {"names": list(names)})
    return {r[0] for r in rows}


def owns_database(conn: Connection) -> bool:
    """The connected role owns the current database (or is a superuser)."""
    return bool(
        conn.execute(
            text(
                "SELECT pg_has_role(current_user, d.datdba, 'USAGE') "
                "OR (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) "
                "FROM pg_database d WHERE d.datname = current_database()"
            )
        ).scalar_one()
    )


def scram_verifier(conn: Connection, name: str, password: str) -> str:
    """The SCRAM-SHA-256 verifier of ``password`` for role ``name``, made by libpq on this
    side of the connection (``PQencryptPasswordConn``)."""
    pgconn = conn.connection.dbapi_connection.pgconn  # ty: ignore[missing-attribute]
    return pgconn.encrypt_password(password.encode(), name.encode(), b"scram-sha-256").decode()


def _verifier_for(conn: Connection, name: str, password: str, known: str | None) -> str:
    if known is not None and scram_matches(known, password):
        return known
    return scram_verifier(conn, name, password)


_VERIFIER = re.compile(r"SCRAM-SHA-256\$([0-9]+):([A-Za-z0-9+/=]+)\$([A-Za-z0-9+/=]+):([A-Za-z0-9+/=]+)")


def scram_matches(verifier: str, password: str) -> bool:
    """Whether ``verifier`` (SCRAM-SHA-256, RFC 7677) was made from ``password``. Compared
    on the raw UTF-8 bytes: a non-ASCII password that SASLprep changes reads as no match
    (a new verifier is then made, which is only less convenient)."""
    import base64
    import hashlib
    import hmac

    match = _VERIFIER.fullmatch(verifier)
    if match is None:
        return False
    iterations, salt, stored_key, server_key = match.groups()
    try:
        salted = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(iterations))
        stored = hashlib.sha256(hmac.digest(salted, b"Client Key", "sha256")).digest()
        server = hmac.digest(salted, b"Server Key", "sha256")
        return hmac.compare_digest(stored, base64.b64decode(stored_key)) and hmac.compare_digest(
            server, base64.b64decode(server_key)
        )
    except ValueError:
        return False


def userlist(verifiers: Mapping[str, str]) -> str:
    """PgBouncer's ``auth_file`` lines (``"role" "verifier"``), sorted by role."""
    for name, verifier in verifiers.items():
        if '"' in name or _VERIFIER.fullmatch(verifier) is None:
            raise ValueError(f"not a role and SCRAM verifier: {name}")
    return "".join(f'"{name}" "{verifiers[name]}"\n' for name in sorted(verifiers))


def merge_userlist(existing: str, verifiers: Mapping[str, str], ours: Iterable[str]) -> str:
    """``existing`` auth_file content with this deployment's roles (``ours``) replaced by
    ``verifiers``: every other line (another service's users, comments) is kept as it is."""
    owned = set(ours) | set(verifiers)
    kept = []
    for line in existing.splitlines():
        match = _USERLIST_LINE.fullmatch(line)
        if match is None or match.group(1) not in owned:
            kept.append(line + "\n")
    return "".join(kept) + userlist(verifiers)


_USERLIST_LINE = re.compile(r'\s*"([^"]+)"\s+"([^"]*)".*')


def parse_userlist(content: str) -> dict[str, str]:
    """The ``"role" "secret"`` lines of an auth_file (others are skipped)."""
    found: dict[str, str] = {}
    for line in content.splitlines():
        match = re.fullmatch(r'\s*"([^"]+)"\s+"([^"]*)"\s*', line)
        if match is not None:
            found[match.group(1)] = match.group(2)
    return found


# The role PgBouncer's ``auth_query`` runs as (``roles sql --pgbouncer-auth-query``).
PGBOUNCER_ROLE = "pgbouncer"
PGBOUNCER_SCHEMA = "pgbouncer"
PGBOUNCER_FUNCTION = "user_lookup"


def pgbouncer_auth_query_statements(prefix: str, quote: Callable[[str], str]) -> list[str]:
    """SQL for a superuser: a ``SECURITY DEFINER`` lookup function that returns the SCRAM
    verifier of the service's own login roles only (the exact names of ``role_names``, never
    the lookup role or a superuser), callable by the lookup role alone. A new schema of its
    own: ``CREATE SCHEMA`` fails rather than take over one that exists."""
    who = quote(role_name(prefix, PGBOUNCER_ROLE))
    schema = quote(PGBOUNCER_SCHEMA)
    function = f"{schema}.{quote(PGBOUNCER_FUNCTION)}(text)"
    # check_prefix: role names are [a-z0-9_] only, safe in a literal.
    names = ", ".join(f"'{name}'" for name in role_names(prefix).values())
    return [
        f"CREATE ROLE {who} WITH {ROLE_ATTRIBUTES}",
        f"CREATE SCHEMA {schema}",
        f"REVOKE ALL ON SCHEMA {schema} FROM PUBLIC",
        f"CREATE FUNCTION {schema}.{quote(PGBOUNCER_FUNCTION)}"
        "(p_user text, OUT usename name, OUT passwd text) "
        "RETURNS record LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$ "
        "SELECT rolname, rolpassword FROM pg_catalog.pg_authid WHERE rolname = p_user AND rolcanlogin "
        f"AND (rolvaliduntil IS NULL OR rolvaliduntil > now()) AND rolname = ANY (ARRAY[{names}]::name[]) "
        "AND NOT rolsuper $$",
        f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC",
        f"GRANT USAGE ON SCHEMA {schema} TO {who}",
        f"GRANT EXECUTE ON FUNCTION {function} TO {who}",
    ]


def _set_password(conn: Connection, name: str, verifier: str, present: set[str], report: GrantReport) -> None:
    """Give an existing role its new verifier, or create the role with it."""
    quote = conn.dialect.identifier_preparer.quote
    if name in present:
        conn.exec_driver_sql(password_statement(name, verifier, quote))
        report.passwords_set.append(name)
    else:
        conn.exec_driver_sql(create_statement(name, verifier, quote))
        present.add(name)
        report.created.append(name)
    report.verifiers[name] = verifier


def apply(
    conn: Connection,
    prefix: str,
    *,
    passwords: Mapping[str, str] | None = None,
    create: bool = False,
    reuse: Mapping[str, str] | None = None,
) -> GrantReport:
    """Grant the matrix to every role that exists (in the caller's transaction, as the
    schema owner). ``passwords`` (role -> password): ``create`` makes the missing roles
    that have one; a role that exists gets its new password (rotation). ``reuse`` (role
    name -> verifier, e.g. from PgBouncer's auth_file): a verifier of the same password is
    set again instead of a new one, so a running PgBouncer that holds it keeps working. The
    database's PUBLIC rights are narrowed when the connected role owns the database."""
    passwords = passwords or {}
    reuse = reuse or {}
    quote = conn.dialect.identifier_preparer.quote
    names = role_names(prefix)
    report = GrantReport()
    present = existing_roles(conn, names.values())
    for role, name in names.items():
        password = passwords.get(role)
        if password and (name in present or create):
            _set_password(conn, name, _verifier_for(conn, name, password, reuse.get(name)), present, report)
        if name not in present:
            report.missing.append(name)
            continue
        for statement in grant_statements(role, name, quote):
            conn.exec_driver_sql(statement)
        report.granted.append(name)
    if report.granted and owns_database(conn):
        database = conn.execute(text("SELECT current_database()")).scalar_one()
        for statement in database_statements(database, report.granted, quote):
            conn.exec_driver_sql(statement)
        report.database_restricted = True
    return report


@dataclass(frozen=True)
class Drift:
    """How a role's rights differ from the matrix: rights it lacks, rights it has beyond,
    and ``escalation``: attributes or role memberships (``SET ROLE`` works even without
    INHERIT) that give it more than any table grant could."""

    lacking: list[str]
    extra: list[str]
    escalation: list[str] = field(default_factory=list)


_ATTRIBUTES = ("rolsuper", "rolcreatedb", "rolcreaterole", "rolreplication", "rolbypassrls")


def _escalation(conn: Connection, name: str) -> list[str]:
    row = conn.execute(
        text(f"SELECT {', '.join(_ATTRIBUTES)} FROM pg_roles WHERE rolname = :who"), {"who": name}
    ).one_or_none()
    found = [f"attribute {attr[3:].upper()}" for attr, held in zip(_ATTRIBUTES, row or (), strict=False) if held]
    members = conn.execute(
        text(
            "SELECT g.rolname FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid "
            "JOIN pg_roles r ON r.oid = m.member WHERE r.rolname = :who ORDER BY 1"
        ),
        {"who": name},
    )
    return found + [f"member of {group}" for (group,) in members]


def _standing_extra(conn: Connection, name: str, schema: str) -> list[str]:
    """Rights beyond the tables: CREATE on the schema (objects the owner's sessions could
    pick up), CREATE or TEMPORARY on the database."""
    row = conn.execute(
        text(
            "SELECT has_schema_privilege(:who, :schema, 'CREATE'), "
            "has_database_privilege(:who, current_database(), 'CREATE'), "
            "has_database_privilege(:who, current_database(), 'TEMPORARY')"
        ),
        {"who": name, "schema": schema},
    ).one()
    labels = (f"CREATE on schema {schema}", "CREATE on the database", "TEMPORARY on the database")
    return [label for label, held in zip(labels, row, strict=True) if held]


_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


def _table_columns(conn: Connection, schema: str) -> dict[str, list[str]]:
    rows = conn.execute(
        text(
            "SELECT c.relname, a.attname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
            "WHERE n.nspname = :schema AND c.relkind = 'r'"
        ),
        {"schema": schema},
    )
    columns: dict[str, list[str]] = {}
    for table, column in rows:
        columns.setdefault(table, []).append(column)
    return columns


def _named(privilege: str, table: str, columns: set[str]) -> list[str]:
    return [f"{privilege}({c}) on {table}" if c else f"{privilege} on {table}" for c in columns]


def _function_drift(conn: Connection, role: str, name: str, schema: str) -> Drift:
    lacking, extra = [], []
    for function, signature in _FUNCTION_SIGNATURES.items():
        can = conn.execute(
            text("SELECT has_function_privilege(:who, :fn, 'EXECUTE')"),
            {"who": name, "fn": f"{schema}.{signature}"},
        ).scalar_one_or_none()
        wanted = function in EXECUTE.get(role, ())
        if can and not wanted:
            extra.append(f"EXECUTE on {function}")
        elif wanted and not can:
            lacking.append(f"EXECUTE on {function}")
    return Drift(lacking, extra)


def drift(conn: Connection, role: str, name: str, schema: str = "public") -> Drift:
    """Compare what ``name`` may do on the schema's tables (``has_table_privilege``,
    ``has_column_privilege``) and functions with ``MATRIX[role]`` and ``EXECUTE``."""
    functions = _function_drift(conn, role, name, schema)
    lacking, extra = list(functions.lacking), list(functions.extra) + _standing_extra(conn, name, schema)
    for table, cols in sorted(_table_columns(conn, schema).items()):
        grant = MATRIX[role].get(table, Grant())
        held = _held(conn, name, f"{schema}.{table}", cols)
        for privilege in _PRIVILEGES:
            wanted = _wanted(grant, privilege, cols)
            lacking += _named(privilege, table, wanted - held[privilege])
            extra += _named(privilege, table, held[privilege] - wanted)
    return Drift(sorted(lacking), sorted(extra), _escalation(conn, name))


def _wanted(grant: Grant, privilege: str, cols: list[str]) -> set[str]:
    """The rights the matrix gives: ``""`` for the whole table, else column names."""
    rights = {"SELECT": grant.select, "INSERT": grant.insert, "UPDATE": grant.update, "DELETE": grant.delete}
    value = rights.get(privilege, False)
    if value is True:
        return {""} if privilege in ("SELECT", "DELETE") else set(cols)
    if isinstance(value, tuple):
        return set(value)
    return set()


def _table_held(conn: Connection, name: str, table: str, privilege: str) -> bool:
    return bool(
        conn.execute(
            text("SELECT has_table_privilege(:who, :t, :p)"), {"who": name, "t": table, "p": privilege}
        ).scalar_one()
    )


def _columns_held(conn: Connection, name: str, table: str, cols: list[str], privilege: str) -> set[str]:
    found = conn.execute(
        text("SELECT c FROM unnest(CAST(:cols AS text[])) c WHERE has_column_privilege(:who, :t, c, :p)"),
        {"cols": cols, "who": name, "t": table, "p": privilege},
    )
    return {r[0] for r in found}


def _held(conn: Connection, name: str, table: str, cols: list[str]) -> dict[str, set[str]]:
    """``""`` for a right on the whole table, else the columns it is held on (SELECT,
    INSERT, UPDATE may be granted per column)."""
    held: dict[str, set[str]] = {}
    for privilege in _PRIVILEGES:
        if privilege in ("INSERT", "UPDATE"):
            held[privilege] = _columns_held(conn, name, table, cols, privilege)
        elif _table_held(conn, name, table, privilege):
            held[privilege] = {""}
        elif privilege == "SELECT":
            held[privilege] = _columns_held(conn, name, table, cols, privilege)
        else:
            held[privilege] = set()
    return held
