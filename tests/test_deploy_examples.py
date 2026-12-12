"""The compose examples in ``deploy/`` and the example monitoring stack fit together.

Every long-running service of a profile has an internal metrics network of its own that
no other speech service joins (a Docker network does not filter ports: one shared metrics
network would let the media worker, which decodes untrusted files, reach every other
service). The observability overlay of the profile joins exactly those networks, and its
target list names exactly those services on their probe port.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from specivo_speech.core.settings import HousekeeperSettings, RetentionSettings, Settings
from specivo_speech.core.settings_observability import ObservabilitySettings

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
OBSERVABILITY = DEPLOY / "observability"
PROBE_PORT = "9400"

# Profile -> (compose file, the default prefix of its metrics networks' names, the
# observability overlays that together cover it).
PROFILES = {
    "cpu-server": (DEPLOY / "cpu-server" / "compose.yml", "speech_metrics", ["cpu-server"]),
    "gpu-vm": (DEPLOY / "gpu-vm" / "compose.yml", "speech_metrics", ["gpu-vm"]),
    # Named after the compose project (make dev-up: specivo-speech-dev).
    "local": (
        DEPLOY / "local" / "compose.yml",
        "specivo-speech-dev_metrics",
        ["local", "local-realtime", "local-daemon"],
    ),
}
EXPECTED = {
    "cpu-server": {"speech-api", "speech-realtime", "speech-daemon", "speech-media", "speech-housekeeper"},
    "gpu-vm": {"api", "daemon", "media", "housekeeper"},
    "local": {"api", "realtime", "daemon", "media", "housekeeper"},
}
# The networks two speech services may share: those they shared before the metrics
# networks. Adding a metrics network must never connect two services.
MAY_SHARE = {
    "cpu-server": {
        ("speech-api", "speech-realtime"): {"db_net", "speech_net"},
        ("speech-api", "speech-housekeeper"): {"db_net"},
        ("speech-realtime", "speech-housekeeper"): {"db_net"},
        ("speech-daemon", "speech-media"): {"media_db_net"},
    },
    "gpu-vm": {("api", "housekeeper"): {"default", "db_net"}},
    "local": {
        ("api", "realtime"): {"default", "db_net"},
        ("api", "housekeeper"): {"default", "db_net"},
        ("realtime", "housekeeper"): {"default", "db_net"},
    },
}
HEALTHCHECKS = (
    "http://127.0.0.1:9400/healthz",
    "http://127.0.0.1:8000/healthz",
    "http://127.0.0.1:8000/readyz",
)
MEDIA = {"cpu-server": "speech-media", "gpu-vm": "media", "local": "media"}
# The one network the media worker already shared before the metrics networks: the
# database-only internal network of cpu-server, with the inference daemon.
MEDIA_MAY_SHARE = {"cpu-server": {"speech-daemon"}, "gpu-vm": set(), "local": set()}


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _default_of(value: str) -> str:
    """``${VAR:-default}_x`` -> ``default_x``."""
    match = re.fullmatch(r"\$\{[A-Z_]+:-([^}]+)\}(.*)", value)
    assert match, value
    return match.group(1) + match.group(2)


def _long_running(compose: dict) -> dict[str, dict]:
    """The speech processes: every service with a probe port (METRICS_PORT), except the
    one-off ones (migrate, and the models service of profile tools)."""
    return {
        name: service
        for name, service in compose["services"].items()
        if "METRICS_PORT" in (service.get("environment") or {})
        and "tools" not in service.get("profiles", [])
        and "migrate" not in str(service.get("command", ""))
    }


def _networks(service: dict) -> set[str]:
    return set(service.get("networks", ["default"]))


def _metrics_networks(path: Path, prefix: str) -> dict[str, str]:
    """Service -> the name (by default) of its metrics network."""
    compose = _load(path)
    networks = compose["networks"]
    result = {}
    for name, service in _long_running(compose).items():
        mine = [key for key in _networks(service) if key.startswith("metrics_")]
        assert len(mine) == 1, f"{name}: {mine}"
        network = networks[mine[0]]
        assert network["internal"] is True
        if "name" in network:
            result[name] = _default_of(network["name"])
        else:
            result[name] = f"{prefix.removesuffix('_metrics')}_{mine[0]}"
        assert result[name] == f"{prefix}_{mine[0].removeprefix('metrics_')}"
    return result


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_every_service_has_a_metrics_network_of_its_own(profile: str) -> None:
    path, _, _ = PROFILES[profile]
    compose = _load(path)
    services = _long_running(compose)
    assert set(services) == EXPECTED[profile]
    for name, service in services.items():
        assert service["environment"]["METRICS_PORT"] == PROBE_PORT, name
        assert service["environment"]["METRICS_HOST"] == "0.0.0.0", name
        assert all(PROBE_PORT not in str(port) for port in service.get("ports", [])), name
        assert set(service["healthcheck"]["test"]) & set(HEALTHCHECKS), name
        # A published port still needs a network with a way out.
        if service.get("ports"):
            assert "default" in _networks(service), name
    for (a, sa), (b, sb) in itertools.combinations(services.items(), 2):
        shared = {n for n in _networks(sa) & _networks(sb) if n.startswith("metrics")}
        assert not shared, f"{profile}: {a} and {b} share {shared}"
    # Nothing else of the deployment (migrate, models, the database) joins one.
    for name, service in compose["services"].items():
        if name not in services:
            assert not {n for n in _networks(service) if n.startswith("metrics")}, name


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_no_two_services_share_a_network_they_did_not_share_before(profile: str) -> None:
    path, _, _ = PROFILES[profile]
    services = _long_running(_load(path))
    for (a, sa), (b, sb) in itertools.combinations(sorted(services.items()), 2):
        allowed = MAY_SHARE[profile].get((a, b), MAY_SHARE[profile].get((b, a), set()))
        assert _networks(sa) & _networks(sb) <= allowed, f"{profile}: {a} and {b}"


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_the_media_worker_shares_no_network_with_another_speech_service(profile: str) -> None:
    path, _, _ = PROFILES[profile]
    services = _long_running(_load(path))
    media = _networks(services.pop(MEDIA[profile]))
    peers = {name for name, service in services.items() if media & _networks(service)}
    assert peers <= MEDIA_MAY_SHARE[profile]


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_the_overlays_join_exactly_the_profiles_metrics_networks(profile: str) -> None:
    path, prefix, overlays = PROFILES[profile]
    expected = _metrics_networks(path, prefix)
    joined: dict[str, str] = {}
    targets: set[str] = set()
    labels: set[str] = set()
    for overlay in overlays:
        compose = _load(OBSERVABILITY / "profiles" / f"{overlay}.yml")
        prometheus = compose["services"]["prometheus"]
        assert prometheus["volumes"] == [f"./targets/{overlay}.yml:/etc/prometheus/targets/{overlay}.yml:ro"]
        for key in prometheus["networks"]:
            network = compose["networks"][key]
            assert network["external"] is True
            joined[key] = _default_of(network["name"])
        for group in _load(OBSERVABILITY / "targets" / f"{overlay}.yml"):
            # `process` would clash with the label of speech_build_info.
            assert set(group["labels"]) == {"service"}
            targets.update(group["targets"])
            labels.add(group["labels"]["service"])
    assert sorted(joined.values()) == sorted(expected.values())
    assert targets == {f"{name}:{PROBE_PORT}" for name in expected}
    assert labels == set(expected)


def test_the_base_stack_joins_no_speech_network() -> None:
    compose = _load(OBSERVABILITY / "compose.yml")
    assert compose["services"]["prometheus"]["networks"] == ["default"]
    assert compose["services"]["grafana"]["networks"] == ["default"]
    assert list(compose["networks"]) == ["default"]
    # Every scraped service can reach Prometheus: its admin and lifecycle APIs stay off.
    assert not [
        arg
        for arg in compose["services"]["prometheus"]["command"]
        if "enable-admin-api" in arg or "enable-lifecycle" in arg
    ]
    scrape = _load(OBSERVABILITY / "prometheus.yml")["scrape_configs"]
    assert [job["file_sd_configs"] for job in scrape] == [[{"files": ["targets/*.yml"]}]]


def test_the_env_example_lists_the_role_passwords() -> None:
    lines = (DEPLOY.parent / ".env.example").read_text().splitlines()
    for role in ("API", "REALTIME", "WORKER", "MEDIA", "HOUSEKEEPER"):
        assert f"#SPEECH_DB_PASSWORD_{role}=" in lines


# --- the retention settings ---------------------------------------------------------------------

# The services that read RETENTION_*, with the settings class each one reads them through
# (migrate also runs the operator's commands: ``tenants set``, ``tenants usage``, ``retention``).
RETENTION_READERS: dict[str, type[RetentionSettings]] = {
    "api": Settings,
    "housekeeper": HousekeeperSettings,
    "migrate": RetentionSettings,
}


@pytest.mark.parametrize("reader", sorted(RETENTION_READERS))
@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_every_retention_setting_reaches_the_services_that_read_it(profile: str, reader: str) -> None:
    """A setting that a compose file does not pass is ignored in silence, and the housekeeper
    then deletes by its default. cpu-server hands over the whole .env; the others list each
    setting, with the default of the settings class (also for an empty value)."""
    services = _load(PROFILES[profile][0])["services"]
    service = services.get(reader) or services[f"speech-{reader}"]
    environment = service.get("environment") or {}
    for name in RetentionSettings.model_fields:
        field = RETENTION_READERS[reader].model_fields[name]
        assert field.alias, name
        if service.get("env_file") == ".env":
            assert field.alias not in environment, "it would win over .env"
        else:
            assert environment.get(field.alias) == f"${{{field.alias}:-{field.default}}}", field.alias


# --- the log and tracing settings -----------------------------------------------------------------

LOG_AND_TRACING = ("log_format", "log_level", "otel_enabled", "otel_service_name")
# The OpenTelemetry SDK's own variables: passed on as they are, or not at all (an empty value
# would be a setting to the SDK).
SDK_VARIABLES = {
    "OTEL_RESOURCE_ATTRIBUTES",
    "OTEL_TRACES_SAMPLER",
    "OTEL_TRACES_SAMPLER_ARG",
    *(f"OTEL_EXPORTER_OTLP_{name}" for name in ("ENDPOINT", "HEADERS", "TIMEOUT", "COMPRESSION", "CERTIFICATE")),
}


@pytest.mark.parametrize(
    "file", ["cpu-server/compose.yml", "local/compose.yml", "gpu-vm/compose.yml", "gpu-vm/compose.pool.yml"]
)
def test_the_log_and_tracing_settings_reach_every_service(file: str) -> None:
    """As for RETENTION_*: from the whole .env, or each with the settings class's default."""
    for service, spec in _load(DEPLOY / file)["services"].items():
        environment = spec.get("environment") or {}
        given = {name: value for name, value in environment.items() if name.startswith(("LOG_", "OTEL_"))}
        if spec.get("env_file") == ".env":
            assert given == {}, f"{service}: it would win over .env"
            continue
        expected: dict[str, str | None] = dict.fromkeys(SDK_VARIABLES)
        for name in LOG_AND_TRACING:
            field = ObservabilitySettings.model_fields[name]
            default = str(field.default).lower() if isinstance(field.default, bool) else field.default
            expected[str(field.alias)] = f"${{{field.alias}:-{default}}}"
        assert given == expected, service


# --- the database overlays: every combination, rendered by `docker compose config` -------------

OWNER_PASSWORD = "owner-password-for-the-render"
OVERLAYS = {
    "external": [],
    "postgres": ["compose.postgres.yml"],
    "pgbouncer": ["compose.pgbouncer.yml"],
    "postgres+pgbouncer": ["compose.postgres.yml", "compose.pgbouncer.yml"],
}
MIGRATE = {"cpu-server": "speech-migrate", "gpu-vm": "migrate", "local": "migrate"}
# The networks between the database (or its pooler) and the daemon and the media worker.
DAEMON_DB = {"cpu-server": "media_db_net", "gpu-vm": "daemon_db", "local": "daemon_db"}
MEDIA_DB = {"cpu-server": "media_db_net", "gpu-vm": "media_db", "local": "media_db"}
DAEMON = {"cpu-server": "speech-daemon", "gpu-vm": "daemon", "local": "daemon"}
_compose = pytest.mark.skipif(
    shutil.which("docker") is None
    or subprocess.run(["docker", "compose", "version"], capture_output=True, check=False).returncode != 0,
    reason="needs docker compose",
)


def _render(profile: str, overlays: list[str], tmp_path: Path) -> dict:
    """The merged configuration, rendered without starting anything. The files are copied next
    to an empty .env (cpu-server reads one through env_file)."""
    for path in (DEPLOY / profile).glob("compose*.yml"):
        shutil.copy(path, tmp_path / path.name)
    (tmp_path / ".env").write_text("")
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "DATABASE_", "PGBOUNCER_", "SPEECH_"))},
        "IMAGE_TAG": "test",
        "DATABASE_URL": "postgresql://db.example.test:5432/speech",
        "DATABASE_PASSWORD": OWNER_PASSWORD,
        **{
            f"SPEECH_DB_PASSWORD_{r}": f"{r.lower()}-password"
            for r in ("API", "REALTIME", "WORKER", "MEDIA", "HOUSEKEEPER")
        },
        "PGBOUNCER_SERVER_TLS_SSLMODE": "disable" if "compose.postgres.yml" in overlays else "verify-full",
        "S3_BUCKET": "b",
        "S3_ACCESS_KEY_ID": "k",
        "S3_SECRET_ACCESS_KEY": "s",
    }
    files = [arg for name in ["compose.yml", *overlays] for arg in ("-f", name)]
    profiles = ["--profile", "realtime", "--profile", "daemon"]
    result = subprocess.run(
        ["docker", "compose", "-p", "render", *files, *profiles, "config", "--format", "json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _ini(content: str) -> dict[str, dict[str, str]]:
    """pgbouncer.ini's sections: ``{section: {key: value}}`` (comments skipped)."""
    sections: dict[str, dict[str, str]] = {}
    current: dict[str, str] = {}
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("["):
            current = sections.setdefault(line.strip("[]"), {})
            continue
        key, _, value = line.partition("=")
        current[key.strip()] = value.strip()
    return sections


def _members(compose: dict, network: str) -> set[str]:
    return {name for name, service in compose["services"].items() if network in (service.get("networks") or {})}


@_compose
@pytest.mark.parametrize("overlay", sorted(OVERLAYS))
@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_the_database_overlays(profile: str, overlay: str, tmp_path: Path) -> None:
    compose = _render(profile, OVERLAYS[overlay], tmp_path)
    services = compose["services"]
    networks = compose["networks"]
    migrate = MIGRATE[profile]
    bundled = "postgres" in overlay
    pooled = "pgbouncer" in overlay
    assert ("postgres" in services) is bundled
    assert ("pgbouncer" in services) is pooled
    speech = {name for name in services if name not in {"postgres", "pgbouncer", "models"}}
    for name in speech:
        env = services[name].get("environment") or {}
        url = env.get("DATABASE_URL", "")
        assert "@" not in url, name
        # Only migrate holds the owner's password (and the bundled server, which sets it).
        if name != migrate:
            assert OWNER_PASSWORD not in json.dumps(env), name
            assert not any(env.get(f"SPEECH_DB_PASSWORD_{r}") for r in ("API", "WORKER", "MEDIA", "HOUSEKEEPER")), name
        if name == migrate:
            assert "pgbouncer" not in url and env.get("DATABASE_POOLER", "none") == "none"
        elif pooled:
            assert url.startswith("postgresql://pgbouncer:6432/"), name
            assert env["DATABASE_POOLER"] == "transaction", name
        elif bundled:
            assert url.startswith("postgresql://postgres:5432/"), name
    if pooled:
        assert "--pgbouncer-userlist" in " ".join(services[migrate]["command"])
        pgbouncer = services["pgbouncer"]
        assert pgbouncer["user"] == "10005:10005" and pgbouncer["read_only"] is True
        assert not pgbouncer.get("environment")  # its own pgbouncer.ini, not the image's entry point
        assert pgbouncer["image"].startswith("edoburu/pgbouncer:v") and "@sha256:" in pgbouncer["image"]
        script = pgbouncer["entrypoint"][-1]
        ini = _ini(script.split("<<'EOF'\n", 1)[1].split("\nEOF\n", 1)[0])
        assert ini["databases"] == {"speech": "host=postgres port=5432 dbname=speech"}  # one database, no *
        settings = ini["pgbouncer"]
        assert "auth_user" not in settings and "auth_query" not in settings
        assert settings["admin_users"] == settings["stats_users"] == settings["unix_socket_dir"] == ""
        assert settings["auth_type"] == "scram-sha-256"
        assert settings["auth_file"] == "/data/pgbouncer/userlist.txt"
        assert settings["max_prepared_statements"] == "0"
        assert settings["server_tls_sslmode"] == ("disable" if bundled else "verify-full")
        assert settings["server_tls_ca_file"] == "/etc/ssl/certs/ca-certificates.crt"
        assert settings["client_tls_sslmode"] == "disable"
        assert "kill -HUP" in script  # reloads a rewritten auth_file
        assert pgbouncer["healthcheck"]["test"][-4:] == ["-U", "healthcheck", "-d", "speech"]
        assert pgbouncer["tmpfs"] == ["/etc/pgbouncer:size=1m,mode=0700,uid=10005,gid=10005"]
    # The daemon and the media worker reach only the database (or PgBouncer) on their own
    # internal network; with PgBouncer, that network holds no external database.
    for worker, network in ((MEDIA[profile], MEDIA_DB[profile]), (DAEMON[profile], DAEMON_DB[profile])):
        mine = set(services[worker]["networks"])
        assert mine == {network, f"metrics_{worker.removeprefix('speech-')}"}, worker
        members = _members(compose, network) - {MEDIA[profile], DAEMON[profile]}
        assert members <= {"postgres", "pgbouncer"}, (worker, members)
        assert (networks[network].get("internal") is True) is (bundled or pooled), network
        if pooled:
            assert "pgbouncer" in members
    # An external database is reached over external networks; an overlay makes them internal.
    db_net = networks["db_net"]
    assert (db_net.get("external") is True) is not bundled
    if not bundled:
        assert db_net["name"] == "speech_db"


@_compose
@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_the_bundled_database_gets_an_owner_that_is_no_superuser(profile: str, tmp_path: Path) -> None:
    compose = _render(profile, OVERLAYS["postgres"], tmp_path)
    postgres = compose["services"]["postgres"]
    env = postgres["environment"]
    assert env["POSTGRES_USER"] == "postgres" and env["SCHEMA_OWNER"] == "speech"
    assert env["SCHEMA_OWNER_PASSWORD"] == OWNER_PASSWORD
    migrate = compose["services"][MIGRATE[profile]]["environment"]
    assert migrate.get("DATABASE_USER", "speech") == "speech"  # cpu-server: from .env
    [config] = postgres["configs"]
    assert config["target"].startswith("/docker-entrypoint-initdb.d/") and config["target"].endswith(".sh")
    script = compose["configs"][config["source"]]["content"].replace("$$", "$")
    assert "CREATEROLE NOSUPERUSER" in script and "ALTER ROLE CURRENT_USER PASSWORD NULL" in script
    assert OWNER_PASSWORD not in script
    # A statement that fails is in neither the server's log nor psql's message.
    statements = script.split("<<'SQL'\n", 1)[1]
    assert statements.strip().startswith("SET log_min_error_statement = panic;")
    assert "--single-transaction" in script and "VERBOSITY=terse" in script
    assert "-h 127.0.0.1" in postgres["healthcheck"]["test"][-1]


def _has_read_only_root(service: dict) -> bool:
    return service.get("read_only") is True and any(str(t).startswith("/tmp:") for t in service.get("tmpfs", []))


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_the_services_have_a_read_only_root_and_a_scratch_volume_of_their_own(profile: str) -> None:
    """All but the GPU daemons (not tried with the NVIDIA runtime). Uploads and job inputs go to
    a volume on disk: each service has its own, so none reads another's."""
    compose = _load(PROFILES[profile][0])
    services = _long_running(compose)
    writable = {name for name, service in services.items() if not _has_read_only_root(service)}
    assert writable == ({"daemon"} if profile == "gpu-vm" else set())
    scratch: dict[str, str] = {}
    for name, service in services.items():
        mounts = [str(v) for v in service.get("volumes", []) if str(v).endswith(":/data/scratch")]
        if mounts:
            volume = mounts[0].split(":")[0]
            assert volume in compose["volumes"] and volume not in scratch.values(), name
            scratch[name] = volume
            env = service["environment"]
            assert "/data/scratch" in (env.get("TMPDIR"), env.get("SCRATCH_DIR")), name
    assert {name.removeprefix("speech-") for name in scratch} >= {"api", "media"}


def test_the_gpu_pool_verifies_the_databases_certificate_by_default() -> None:
    """The pool reaches a database on another host: TLS with verify-full unless .env says
    otherwise (libpq's PGSSLMODE; a parameter in DATABASE_URL wins)."""
    daemon = _load(DEPLOY / "gpu-vm" / "compose.pool.yml")["services"]["daemon"]
    env = daemon["environment"]
    assert env["PGSSLMODE"] == "${PGSSLMODE:-verify-full}"
    assert env["PGSSLROOTCERT"] == "${PGSSLROOTCERT:-system}"
    assert env["DATABASE_URL"].startswith("${DATABASE_URL:?")


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_no_compose_file_turns_tls_verification_off(profile: str) -> None:
    for path in (DEPLOY / profile).glob("compose*.yml"):
        # Client TLS to PgBouncer stays off by default: its clients are on the project's internal
        # networks (a remote client is the operator's opt-in, documented in the overlay).
        lines = [
            line
            for line in path.read_text().splitlines()
            if not line.lstrip().startswith("#") and "client_tls_sslmode" not in line
        ]
        settings = "\n".join(lines).lower()
        for weak in ("sslmode=disable", "sslmode:-disable", "sslmode=allow", "sslmode=prefer", "sslmode:-prefer"):
            assert weak not in settings, (path.name, weak)


@_compose
@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_pgbouncer_needs_an_explicit_tls_mode_to_the_server(profile: str, tmp_path: Path) -> None:
    for path in (DEPLOY / profile).glob("compose*.yml"):
        shutil.copy(path, tmp_path / path.name)
    (tmp_path / ".env").write_text("")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "DATABASE_", "PGBOUNCER_"))}
    env.update({"IMAGE_TAG": "test", "DATABASE_PASSWORD": "x", "S3_BUCKET": "b"})
    env.update({f"SPEECH_DB_PASSWORD_{r}": "x" for r in ("API", "REALTIME", "WORKER", "MEDIA", "HOUSEKEEPER")})
    result = subprocess.run(
        ["docker", "compose", "-f", "compose.yml", "-f", "compose.pgbouncer.yml", "config", "--quiet"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0 and "PGBOUNCER_SERVER_TLS_SSLMODE" in result.stderr
