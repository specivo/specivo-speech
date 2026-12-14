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


def _render(
    profile: str,
    overlays: list[str],
    tmp_path: Path,
    *,
    values_extra: dict[str, str] | None = None,
    shell: dict[str, str] | None = None,
) -> dict:
    """The merged configuration, rendered without starting anything. The files are copied next
    to a .env (cpu-server reads one through env_file). ``values_extra`` adds or replaces .env
    lines; ``shell`` sets variables exported in the caller's shell (compose interpolates them
    before the .env)."""
    for path in (DEPLOY / profile).glob("compose*.yml"):
        shutil.copy(path, tmp_path / path.name)
    # The containers read the database settings from .env (env_file); the compose files read them
    # for interpolation from the same file.
    values = {
        "DATABASE_URL": "postgresql://db.example.test:5432/speech",
        "DATABASE_PASSWORD": OWNER_PASSWORD,
        **{
            f"SPEECH_DB_PASSWORD_{r}": f"{r.lower()}-password"
            for r in ("API", "REALTIME", "WORKER", "MEDIA", "HOUSEKEEPER")
        },
        "IMAGE_TAG": "test",
        "S3_BUCKET": "b",
        "S3_ACCESS_KEY_ID": "k",
        "S3_SECRET_ACCESS_KEY": "s",
    }
    values.update(values_extra or {})
    (tmp_path / ".env").write_text("".join(f"{name}={value}\n" for name, value in values.items()))
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "DATABASE_", "PGBOUNCER_", "SPEECH_"))},
        "PGBOUNCER_SERVER_TLS_SSLMODE": "disable" if "compose.postgres.yml" in overlays else "verify-full",
        **(shell or {}),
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
@pytest.mark.parametrize("owner", [None, "acme"])
@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_the_bundled_database_gets_an_owner_that_is_no_superuser(
    profile: str, owner: str | None, tmp_path: Path
) -> None:
    # The render's .env has no DATABASE_USER (the default owner name) or one of its own.
    extra = {"DATABASE_USER": owner} if owner else None
    compose = _render(profile, OVERLAYS["postgres"], tmp_path, values_extra=extra)
    postgres = compose["services"]["postgres"]
    env = postgres["environment"]
    name = owner or "speech"
    assert env["POSTGRES_USER"] == "postgres" and env["SCHEMA_OWNER"] == name
    assert env["SCHEMA_OWNER_PASSWORD"] == OWNER_PASSWORD
    # The migrate service connects as the owner the server creates: the rendered name must be
    # there (no default in the test, so a service that lost the variable fails here).
    migrate = compose["services"][MIGRATE[profile]]["environment"]
    assert migrate["DATABASE_USER"] == env["SCHEMA_OWNER"]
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


@_compose
def test_cpu_server_migrate_takes_the_owner_password_exported_in_the_shell(tmp_path: Path) -> None:
    # docs/operators/hardening.md: the owner's password is exported for the speech-migrate run only.
    compose = _render("cpu-server", [], tmp_path, shell={"DATABASE_PASSWORD": "exported-owner-pw"})
    assert compose["services"]["speech-migrate"]["environment"]["DATABASE_PASSWORD"] == "exported-owner-pw"


@_compose
def test_cpu_server_migrate_takes_the_owner_password_from_env_alone(tmp_path: Path) -> None:
    compose = _render("cpu-server", [], tmp_path)
    assert compose["services"]["speech-migrate"]["environment"]["DATABASE_PASSWORD"] == OWNER_PASSWORD


@_compose
def test_an_empty_owner_password_next_to_its_file_leaves_the_file_to_win(tmp_path: Path) -> None:
    # An exported empty DATABASE_PASSWORD is "not set": the migrate service keeps the _FILE setting.
    compose = _render(
        "cpu-server",
        [],
        tmp_path,
        values_extra={"DATABASE_PASSWORD": "", "DATABASE_PASSWORD_FILE": "/run/secrets/owner_pw"},
        shell={"DATABASE_PASSWORD": ""},
    )
    migrate = compose["services"]["speech-migrate"]["environment"]
    assert migrate["DATABASE_PASSWORD"] == ""
    assert migrate["DATABASE_PASSWORD_FILE"] == "/run/secrets/owner_pw"


@_compose
def test_cpu_server_role_prefix_is_the_same_on_migrate_as_on_every_role(tmp_path: Path) -> None:
    # roles grant names the roles with DB_ROLE_PREFIX; the services connect with the same prefix.
    for source in ({"shell": {"DB_ROLE_PREFIX": "acme_"}}, {"values_extra": {"DB_ROLE_PREFIX": "acme_"}}):
        compose = _render("cpu-server", [], tmp_path, **source)
        services = compose["services"]
        assert services["speech-migrate"]["environment"]["DB_ROLE_PREFIX"] == "acme_"
        assert services["speech-api"]["environment"]["DATABASE_USER"] == "acme_api"


def _interpolated(directory: str, *, pool: bool) -> set[str]:
    """The names the compose files of a profile interpolate (``${NAME``), comments left out. The
    pool is its own file; the profile's base file and its overlays are the rest."""
    names: set[str] = set()
    for path in (DEPLOY / directory).glob("compose*.yml"):
        if (path.name == "compose.pool.yml") != pool:
            continue
        for line in path.read_text().splitlines():
            code = re.sub(r"(^|\s)#.*$", "", line)
            names |= set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*)", code))
    return names


def _documented(profile: str) -> set[str]:
    text = (DEPLOY.parent / "docs" / "operators" / "deployment-profiles.md").read_text()
    match = re.search(rf"<!-- interpolated: {re.escape(profile)} -->\n(.*?)\n\s*<!-- /interpolated -->", text, re.S)
    assert match, f"no interpolated list for {profile}"
    return set(re.findall(r"`([A-Z][A-Z0-9_]*)`", match.group(1)))


def test_every_published_port_is_on_the_loopback_address_by_default() -> None:
    published = {
        f"{path.parent.name}/{name}": str(port)
        for path in sorted(DEPLOY.glob("*/compose.yml"))
        for name, service in (_load(path).get("services") or {}).items()
        for port in service.get("ports") or []
    }
    assert "gpu-vm/api" in published
    exposed = {
        name: port for name, port in published.items() if not re.match(r"(127\.0\.0\.1|\$\{\w+:-127\.0\.0\.1\}):", port)
    }
    assert exposed == {}


@_compose
@pytest.mark.parametrize(
    ("values", "host_ip", "port"),
    [({}, "127.0.0.1", "8000"), ({"HTTP_BIND": "0.0.0.0", "HTTP_PORT": "8443"}, "0.0.0.0", "8443")],
)
def test_the_gpu_machines_api_port(values: dict[str, str], host_ip: str, port: str, tmp_path: Path) -> None:
    (published,) = _render("gpu-vm", [], tmp_path, values_extra=values)["services"]["api"]["ports"]
    assert (published["host_ip"], published["published"], published["target"]) == (host_ip, port, 8000)


@pytest.mark.parametrize("profile", ["local", "cpu-server", "gpu-vm", "gpu-vm-pool"])
def test_the_interpolated_names_are_documented(profile: str) -> None:
    """The deployment guide lists exactly the names each profile interpolates; every other
    setting counts only from .env."""
    directory, pool = ("gpu-vm", True) if profile == "gpu-vm-pool" else (profile, False)
    assert _documented(profile) == _interpolated(directory, pool=pool)


# --- every setting of .env.example, through env_file ----------------------------------------------

ENV_EXAMPLE = DEPLOY.parent / ".env.example"
SRC = DEPLOY.parent / "src" / "specivo_speech"
# The compose files of the profiles (the base file of each; the pool is its own file).
SENTINEL_FILES = {
    "cpu-server": DEPLOY / "cpu-server" / "compose.yml",
    "local": DEPLOY / "local" / "compose.yml",
    "gpu-vm": DEPLOY / "gpu-vm" / "compose.yml",
    "gpu-vm-pool": DEPLOY / "gpu-vm" / "compose.pool.yml",
}
# Read by no container: compose's own (the file to use, images, bind-mount paths, networks, the
# PgBouncer and bundled-PostgreSQL overlays). A name here must not be read by the app.
COMPOSE_ONLY = {
    "COMPOSE_FILE": "the compose CLI's list of files (the -f options given win)",
    "IMAGE_TAG": "the image tag of the services (interpolation)",
    "SPECIVO_SPEECH_IMAGE": "the image of the services (interpolation)",
    "SPEECH_DATA_DIR": "the host directory of the bind mounts (interpolation)",
    "MODELS_HOST_DIR": "the host directory of the models mount (interpolation)",
    "SPEECH_DB_NETWORK": "the name of the database network (compose)",
    "SPEECH_DAEMON_DB_NETWORK": "the name of the daemon's database network (compose)",
    "SPEECH_MEDIA_DB_NETWORK": "the name of the media worker's database network (compose)",
    "MEDIA_DB_NETWORK": "the name of the media worker's database network (cpu-server)",
    "SPEECH_METRICS_NETWORKS": "the prefix of the metrics networks' names (compose)",
    "HTTP_BIND": "the host address of the API's published port (gpu-vm)",
    "HTTP_PORT": "the host port of the API's published port (gpu-vm)",
    "DAEMON_WORKER_POOLS": "the pools of the inference daemon, its WORKER_POOLS (interpolation)",
    "DATABASE_NAME": "the database name of the bundled PostgreSQL and PgBouncer overlays",
    "PGBOUNCER_POOL_MODE": "the PgBouncer overlay (compose)",
    "PGBOUNCER_DB_HOST": "the PgBouncer overlay (compose)",
    "PGBOUNCER_DB_PORT": "the PgBouncer overlay (compose)",
    "PGBOUNCER_POOL_SIZE": "the PgBouncer overlay (compose)",
    "PGBOUNCER_MAX_CLIENT_CONN": "the PgBouncer overlay (compose)",
    "PGBOUNCER_SERVER_TLS_SSLMODE": "the PgBouncer overlay (compose)",
    "PGBOUNCER_SERVER_TLS_CA_FILE": "the PgBouncer overlay: a host file (compose)",
    "PGBOUNCER_CLIENT_TLS_SSLMODE": "the PgBouncer overlay (compose)",
    "PGBOUNCER_CLIENT_TLS_CERT_FILE": "the PgBouncer overlay: a host file (compose)",
    "PGBOUNCER_CLIENT_TLS_KEY_FILE": "the PgBouncer overlay: a host file (compose)",
}
# Read by a library, not by a setting of the app.
LIBRARY_READ = {"HF_ENDPOINT"}
# The database role prefix: the same in every profile, so the sentinel is replaced by it.
# So are the address and port of a published port: compose refuses a word there.
PLAIN = {"DB_ROLE_PREFIX": "speech_", "HTTP_BIND": "127.0.0.1", "HTTP_PORT": "8000"}

ROLES = {"migrate", "api", "realtime", "daemon", "media", "housekeeper", "models"}
ROLE_PASSWORD = {
    "api": "SPEECH_DB_PASSWORD_API",
    "realtime": "SPEECH_DB_PASSWORD_REALTIME",
    "daemon": "SPEECH_DB_PASSWORD_WORKER",
    "media": "SPEECH_DB_PASSWORD_MEDIA",
    "housekeeper": "SPEECH_DB_PASSWORD_HOUSEKEEPER",
}
ROLE_USER = {"api": "api", "realtime": "realtime", "daemon": "worker", "media": "media", "housekeeper": "housekeeper"}
ALL_ROLE_PASSWORDS = tuple(sorted(ROLE_PASSWORD.values()))
WEBHOOK = ("SPEECH_SECRET_KEY", "SPEECH_PREVIOUS_SECRET_KEYS")
S3 = ("S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY")
# The secrets each role holds as its own values (any other it must not hold: blank in its container).
# The owner's password is migrate's own; every other role gets only its own password, as its
# DATABASE_PASSWORD (checked below). The webhook key: the API (webhooks, vendor credentials, URL
# fetches) and the housekeeper (delivery, fetches); the inference daemon gets it from the
# remote-engines overlay only. The blob store's keys: every role that reads or writes blobs.
AWS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
OTEL_HEADERS = (
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    "OTEL_EXPORTER_OTLP_METRICS_HEADERS",
    "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
)
# The secrets each role holds as its own values (any other it must not hold: blank in its container).
# The AWS_* variables of the S3 client follow the S3 keys. The owner's password is migrate's own;
# every other role gets only its own password, as its DATABASE_PASSWORD (checked below). The
# webhook key: the API and the housekeeper; the inference daemon gets it from the remote-engines
# overlay only. The telemetry headers: every role that traces (migrate and models never do).
RAW_HOLDS: dict[str, set[str]] = {
    "migrate": {"DATABASE_PASSWORD", *ALL_ROLE_PASSWORDS},
    "api": {*WEBHOOK, *S3, *AWS, *OTEL_HEADERS},
    "realtime": set(OTEL_HEADERS),
    "daemon": {*S3, *AWS, *OTEL_HEADERS},
    "media": {*S3, *AWS, *OTEL_HEADERS},
    "housekeeper": {*WEBHOOK, *S3, *AWS, *OTEL_HEADERS},
    "models": {"HF_TOKEN"},
}
SECRETS = {"DATABASE_PASSWORD", *ALL_ROLE_PASSWORDS, *WEBHOOK, *S3, *AWS, *OTEL_HEADERS, "HF_TOKEN"}
FILE_SECRETS = {"DATABASE_PASSWORD", *ALL_ROLE_PASSWORDS, *WEBHOOK, *S3, "HF_TOKEN"}
# A *_FILE setting follows its secret: a container gets it from the .env only when the role
# holds that secret (RAW_HOLDS). A secret's file is the secret's name with _FILE, for every
# secret above. S3_CA_BUNDLE is not a secret: it follows the S3 keys.
FILE_OF = {name: f"{name}_FILE" for name in FILE_SECRETS}  # secret -> its _FILE setting
FOLLOWS = {"S3_CA_BUNDLE": "S3_SECRET_ACCESS_KEY"}
FILES = set(FILE_OF.values()) | set(FOLLOWS)
# The values the compose files set for a container itself, not the .env's value: keyed by
# (role, name), then by value, with the profiles whose compose file gives that value. Each name
# needs its reason in REASONS. The cpu-server sizes are the ones its mem_limit and cpus are set for:
# a copy of .env.example (its own values) would not fit them, so the sizes are fixed in the file.
OVERRIDES: dict[tuple[str, str], dict[str, frozenset[str]]] = {
    ("api", "BLOB_LOCAL_DIR"): {
        "/data/blobs": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("api", "ENVIRONMENT"): {
        "development": frozenset({"local"}),
    },
    ("api", "METRICS_HOST"): {
        "0.0.0.0": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("api", "METRICS_PORT"): {
        "9400": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("api", "MIGRATE_ON_START"): {
        "false": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("api", "REMOTE_ENGINES_ENABLED"): {
        "false": frozenset({"gpu-vm", "local"}),
    },
    ("daemon", "BLOB_LOCAL_DIR"): {
        "/data/blobs": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("daemon", "BLOB_STORE"): {
        "s3": frozenset({"gpu-vm-pool"}),
    },
    ("daemon", "COMPUTE_TYPE"): {
        "int8": frozenset({"cpu-server", "local"}),
    },
    ("daemon", "DEVICE"): {
        "cpu": frozenset({"cpu-server", "local"}),
    },
    ("daemon", "ENVIRONMENT"): {
        "development": frozenset({"local"}),
    },
    ("daemon", "IDLE_EXIT_AFTER_SECS"): {
        "0": frozenset({"cpu-server"}),
    },
    ("daemon", "METRICS_HOST"): {
        "0.0.0.0": frozenset({"cpu-server", "gpu-vm", "gpu-vm-pool", "local"}),
    },
    ("daemon", "METRICS_PORT"): {
        "9400": frozenset({"cpu-server", "gpu-vm", "gpu-vm-pool", "local"}),
    },
    ("daemon", "MIGRATE_ON_START"): {
        "false": frozenset({"cpu-server", "gpu-vm", "gpu-vm-pool", "local"}),
    },
    ("daemon", "MODELS_DIR"): {
        "/models": frozenset({"cpu-server", "gpu-vm", "gpu-vm-pool", "local"}),
    },
    ("daemon", "MODELS_READ_ONLY"): {
        "true": frozenset({"cpu-server", "gpu-vm", "gpu-vm-pool", "local"}),
    },
    ("daemon", "REMOTE_ENGINES_ENABLED"): {
        "false": frozenset({"gpu-vm", "gpu-vm-pool", "local"}),
    },
    ("daemon", "SCRATCH_DIR"): {
        "": frozenset({"gpu-vm", "gpu-vm-pool"}),
        "/data/scratch": frozenset({"cpu-server", "local"}),
    },
    ("daemon", "TORCH_NUM_THREADS"): {
        "2": frozenset({"cpu-server"}),
    },
    ("daemon", "WHISPER_BATCH_SIZE"): {
        "4": frozenset({"cpu-server", "local"}),
    },
    ("daemon", "WHISPER_THREADS"): {
        "2": frozenset({"cpu-server"}),
    },
    ("daemon", "WORKER_MEMORY_BUDGET_MB"): {
        "8600": frozenset({"cpu-server"}),
    },
    ("daemon", "WORKER_POOLS"): {
        # The compose files' own name for it (DAEMON_WORKER_POOLS, default inference).
        "sentinel-daemon_worker_pools": frozenset({"cpu-server", "gpu-vm", "gpu-vm-pool", "local"}),
    },
    ("housekeeper", "BLOB_LOCAL_DIR"): {
        "/data/blobs": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("housekeeper", "ENVIRONMENT"): {
        "development": frozenset({"local"}),
    },
    ("housekeeper", "METRICS_HOST"): {
        "0.0.0.0": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("housekeeper", "METRICS_PORT"): {
        "9400": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("housekeeper", "MIGRATE_ON_START"): {
        "false": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("media", "BLOB_LOCAL_DIR"): {
        "/data/blobs": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("media", "ENVIRONMENT"): {
        "development": frozenset({"local"}),
    },
    ("media", "IDLE_EXIT_AFTER_SECS"): {
        "0": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("media", "MEDIA_THREADS"): {
        "1": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("media", "METRICS_HOST"): {
        "0.0.0.0": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("media", "METRICS_PORT"): {
        "9400": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("media", "MIGRATE_ON_START"): {
        "false": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("media", "SCRATCH_DIR"): {
        "/data/scratch": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("media", "WORKER_POOLS"): {
        "media": frozenset({"cpu-server", "gpu-vm", "local"}),
    },
    ("migrate", "ENVIRONMENT"): {
        "development": frozenset({"local"}),
    },
    ("migrate", "METRICS_HOST"): {
        "0.0.0.0": frozenset({"gpu-vm", "local"}),
    },
    ("migrate", "METRICS_PORT"): {
        "9400": frozenset({"gpu-vm", "local"}),
    },
    ("migrate", "MIGRATE_ON_START"): {
        "false": frozenset({"gpu-vm", "local"}),
    },
    ("models", "DEVICE"): {
        "cpu": frozenset({"cpu-server", "local"}),
    },
    ("models", "MODELS_DIR"): {
        "/models": frozenset({"cpu-server", "gpu-vm", "gpu-vm-pool", "local"}),
    },
    ("realtime", "DEVICE"): {
        "cpu": frozenset({"cpu-server", "local"}),
    },
    ("realtime", "ENVIRONMENT"): {
        "development": frozenset({"local"}),
    },
    ("realtime", "METRICS_HOST"): {
        "0.0.0.0": frozenset({"cpu-server", "local"}),
    },
    ("realtime", "METRICS_PORT"): {
        "9400": frozenset({"cpu-server", "local"}),
    },
    ("realtime", "MIGRATE_ON_START"): {
        "false": frozenset({"cpu-server", "local"}),
    },
    ("realtime", "MODELS_DIR"): {
        "/models": frozenset({"cpu-server", "local"}),
    },
    ("realtime", "MODELS_READ_ONLY"): {
        "true": frozenset({"cpu-server", "local"}),
    },
    ("realtime", "REALTIME_HOST"): {
        "0.0.0.0": frozenset({"cpu-server", "local"}),
    },
    ("realtime", "REALTIME_MEMORY_BUDGET_MB"): {
        "2400": frozenset({"cpu-server"}),
    },
    ("realtime", "REALTIME_PORT"): {
        "8000": frozenset({"cpu-server", "local"}),
    },
    ("realtime", "TORCH_NUM_THREADS"): {
        "2": frozenset({"cpu-server"}),
    },
    ("realtime", "WHISPER_THREADS"): {
        "2": frozenset({"cpu-server"}),
    },
}

REASONS: dict[str, str] = {
    "IDLE_EXIT_AFTER_SECS": (
        "a media worker has no inference to end and no restart policy in some profiles; a "
        "restarting daemon would start again at once: only a daemon that stops for good takes the idle exit"
    ),
    "REMOTE_ENGINES_ENABLED": (
        "remote engines need a key that holds the webhook secret and a way out, which these profiles "
        "do not have: pinned off (the cpu-server stack with its remote-engines overlay turns them on)"
    ),
    "WHISPER_THREADS": (
        "the CPU threads of the cpu-server's cpus limit: a copy of .env.example's value would not fit the limit"
    ),
    "TORCH_NUM_THREADS": "the torch threads of the cpu-server's cpus limit: fixed with the limit",
    "REALTIME_MEMORY_BUDGET_MB": "the memory budget of the realtime worker under its mem_limit: fixed with the limit",
    "WHISPER_BATCH_SIZE": (
        "the batch of the daemon's Whisper on a CPU: more needs much memory and gives no speed; on the "
        "cpu-server it is fixed with the mem_limit"
    ),
    "WORKER_MEMORY_BUDGET_MB": "the budget of the daemon under its mem_limit: fixed with the limit",
    "METRICS_PORT": "the probe port of every process: on its internal metrics network only",
    "METRICS_HOST": "the probe port listens on every interface of its container",
    "MIGRATE_ON_START": "the schema is migrated by the migrate service, never by a process",
    "BLOB_LOCAL_DIR": "the blob volume inside the container (BLOB_STORE=local); the host path is compose's",
    "SCRATCH_DIR": "the scratch volume inside the container",
    "DEVICE": "the engines of this container: CPU in the CPU profiles and the local stack (GPU profiles keep .env's)",
    "COMPUTE_TYPE": "int8 for the CPU daemon",
    "WORKER_POOLS": "the pool the service serves (media, or the inference daemon's DAEMON_WORKER_POOLS)",
    "MODELS_DIR": "the models directory inside the container: /models, mounted there",
    "MODELS_READ_ONLY": "the workers only read the models directory",
    "REALTIME_HOST": "the realtime worker listens on every interface of its container (compose publishes the port)",
    "REALTIME_PORT": "the container's port 8000, which compose publishes",
    "MEDIA_THREADS": "one thread for the media tools in the container (its CPU quota)",
    "ENVIRONMENT": "the local stack: its development passwords are accepted only there",
    "BLOB_STORE": "the pool shares its blobs through S3: a local directory is not shared between hosts",
}


def _env_example_names() -> list[str]:
    """Every setting of .env.example, commented-out ones too."""
    names: list[str] = []
    for line in ENV_EXAMPLE.read_text().splitlines():
        match = re.match(r"^#?\s*([A-Z][A-Z0-9_]*)=", line)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return names


def _app_names() -> set[str]:
    """Every environment name the app reads: an upper-case name in quotes in its source (the
    aliases of the settings, and the names read in other ways, such as the tenant quotas)."""
    names: set[str] = set()
    for path in SRC.rglob("*.py"):
        names.update(re.findall(r'["\']([A-Z][A-Z0-9_]{2,})["\']', path.read_text()))
    return names


def _sentinel(name: str) -> str:
    """A value that no other setting has (a path where the name says one: compose mounts it)."""
    if name.endswith("_DIR") or name == "S3_CA_BUNDLE":
        return f"/sentinel/{name.lower()}"
    return f"sentinel-{name.lower()}"


def _render_with_sentinels(source: Path, tmp_path: Path, extra: tuple[str, ...] = ()) -> dict:
    """The compose files of ``source`` with a .env in which every name of .env.example has its
    sentinel, rendered by ``docker compose config`` with every profile on."""
    for path in source.parent.glob("compose*.yml"):
        shutil.copy(path, tmp_path / path.name)
    # IMAGE_TAG and SPECIVO_SPEECH_IMAGE are set by the operator, not listed in .env.example.
    # The *_FILE settings are written too, though .env.example does not list each one: the rule
    # for them is checked below, so each must be in the .env.
    names = [*_env_example_names(), *sorted(FILES), *sorted(SECRETS), "IMAGE_TAG", "SPECIVO_SPEECH_IMAGE"]
    values = {name: _sentinel(name) for name in names}
    values.update(PLAIN)
    (tmp_path / ".env").write_text("".join(f"{name}={value}\n" for name, value in values.items()))
    # Compose takes a value from the shell before the .env: the sentinels must be the only ones.
    env = {k: v for k, v in os.environ.items() if k not in values and not k.startswith("COMPOSE_")}
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            "sentinels",
            "-f",
            source.name,
            *[item for name in extra for item in ("-f", name)],
            "--profile",
            "realtime",
            "--profile",
            "daemon",
            "--profile",
            "tools",
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _role(service: str) -> str:
    return service.removeprefix("speech-")


@_compose
@pytest.mark.parametrize("profile", sorted(SENTINEL_FILES))
def test_every_setting_of_the_env_example_reaches_the_containers_that_need_it(profile: str, tmp_path: Path) -> None:
    """The .env next to a compose file reaches every container through env_file. Each name of
    .env.example is given a sentinel: every container must see it, unless the file blanks it (a
    secret the service does not hold, a *_FILE) or sets it for the container itself (OVERRIDES,
    each with a reason). The secrets: each container holds exactly what RAW_HOLDS says."""
    names = _env_example_names()
    app = _app_names() | LIBRARY_READ
    unknown = [n for n in names if n not in app and n not in COMPOSE_ONLY and not n.startswith("OTEL_")]
    assert not unknown, f"classify these names (app setting or COMPOSE_ONLY): {unknown}"
    assert not set(COMPOSE_ONLY) & app, "a COMPOSE_ONLY name is read by the app"
    assert all(reason for reason in REASONS.values())
    services = _render_with_sentinels(SENTINEL_FILES[profile], tmp_path)["services"]
    assert services, profile
    for service, spec in services.items():
        role = _role(service)
        env = spec.get("environment") or {}
        assert role in ROLES, service
        for name in sorted(SECRETS - {"DATABASE_PASSWORD"}):
            if name in RAW_HOLDS[role]:
                assert env.get(name) == _sentinel(name), f"{role} must hold {name}"
            else:
                assert not env.get(name), f"{role} must not hold {name}"
        if role == "migrate":
            owner = _sentinel("DATABASE_PASSWORD")
        else:
            owner = _sentinel(ROLE_PASSWORD[role]) if role in ROLE_PASSWORD else ""
        assert env.get("DATABASE_PASSWORD", "") == owner, f"{role}: its own database password only"
        if role in ROLE_USER:
            assert env.get("DATABASE_USER") == f"speech_{ROLE_USER[role]}", role
        elif role == "migrate":
            assert env.get("DATABASE_USER") == _sentinel("DATABASE_USER"), "the schema owner"
        for secret, file in FILE_OF.items():
            expected = _sentinel(file) if secret in RAW_HOLDS[role] else ""
            assert env.get(file, "") == expected, f"{role}: {file} follows {secret}"
        for name, secret in FOLLOWS.items():
            expected = _sentinel(name) if secret in RAW_HOLDS[role] else ""
            assert env.get(name, "") == expected, f"{role}: {name} follows {secret}"
        for name in names:
            if name in SECRETS | FILES | set(COMPOSE_ONLY) | set(PLAIN) | {"DATABASE_USER"}:
                continue
            value = next((v for v, where in OVERRIDES.get((role, name), {}).items() if profile in where), None)
            if value is not None:
                assert env.get(name) == value, (role, name)
                assert name in REASONS, f"{name}: an override needs its reason"
            else:
                assert env.get(name) == _sentinel(name), f"{role} does not get {name} from .env"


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


def _override_example_of_the_settings_guide() -> str:
    """The compose.override.yml block of docs/operators/settings.md (the one the guide offers)."""
    text = (DEPLOY.parent / "docs" / "operators" / "settings.md").read_text()
    blocks = [block for block in re.findall(r"```yaml\n(.*?)```", text, re.S) if "compose.override.yml" in block]
    assert len(blocks) == 1, "the settings guide has one compose.override.yml example"
    return blocks[0]


@_compose
def test_the_override_example_of_the_settings_guide_renders(tmp_path: Path) -> None:
    """The example is copied as it is into compose.override.yml next to the local profile, with
    the secret files it names. Its file settings reach the services it lists, and the base file
    does not blank them (an environment entry of the override wins over the base)."""
    (tmp_path / "compose.override.yml").write_text(_override_example_of_the_settings_guide())
    (tmp_path / "secrets").mkdir()
    for name in ("api-db-password", "secret-key"):
        (tmp_path / "secrets" / name).write_text("example\n")
    services = _render_with_sentinels(DEPLOY / "local" / "compose.yml", tmp_path, ("compose.override.yml",))["services"]
    assert services["api"]["environment"]["DATABASE_PASSWORD_FILE"] == "/run/secrets/api_db_password"
    assert services["api"]["environment"]["SPEECH_SECRET_KEY_FILE"] == "/run/secrets/secret_key"
    assert services["housekeeper"]["environment"]["SPEECH_SECRET_KEY_FILE"] == "/run/secrets/secret_key"
    assert services["migrate"]["environment"]["SPEECH_DB_PASSWORD_API_FILE"] == "/run/secrets/api_db_password"
    assert services["api"]["secrets"] and services["migrate"]["secrets"]


def _active_env_example() -> dict[str, str]:
    """The uncommented lines of .env.example: the values a copied .env starts with."""
    values = {}
    for line in ENV_EXAMPLE.read_text().splitlines():
        match = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if match:
            values[match.group(1)] = match.group(2)
    return values


def test_a_compose_default_is_not_replaced_by_an_active_env_example_value() -> None:
    """A compose default ${NAME:-value} applies when .env leaves NAME empty. An active line of
    .env.example with another, non-empty value would replace that default in every copy of the
    file: such a size or limit is written into the compose file instead. An empty default
    (${NAME:-}) passes the .env value on, which is the intent for the database settings."""
    active = _active_env_example()
    found = []
    for path in sorted(DEPLOY.glob("*/compose*.yml")):
        for name, default in re.findall(r"\$\{([A-Z][A-Z0-9_]*):-([^}$]*)\}", path.read_text()):
            value = active.get(name, "")
            if default and value and value != default:
                found.append(
                    f"{path.parent.name}/{path.name}: {name} defaults to {default!r}, .env.example has {value!r}"
                )
    assert not found, found


@_compose
def test_the_cpu_server_sizes_do_not_follow_a_copied_env_example(tmp_path: Path) -> None:
    """A copy of .env.example as it is (its active lines) and the passwords a stack needs: the
    sizes of cpu-server are the ones its memory and CPU limits were set for, and the idle exit
    stays off where a container restarts."""
    values = {
        **_active_env_example(),
        "IMAGE_TAG": "test",
        "DATABASE_PASSWORD": "owner-password",
        **{
            f"SPEECH_DB_PASSWORD_{role}": f"{role.lower()}-password"
            for role in ("API", "REALTIME", "WORKER", "MEDIA", "HOUSEKEEPER")
        },
    }
    for path in DEPLOY.joinpath("cpu-server").glob("compose*.yml"):
        shutil.copy(path, tmp_path / path.name)
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    env = {k: v for k, v in os.environ.items() if k not in values and not k.startswith("COMPOSE_")}
    result = subprocess.run(
        ["docker", "compose", "-p", "sizes", "-f", "compose.yml", "config", "--format", "json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    expected = {
        "speech-realtime": {"WHISPER_THREADS": "2", "TORCH_NUM_THREADS": "2", "REALTIME_MEMORY_BUDGET_MB": "2400"},
        "speech-daemon": {
            "WHISPER_THREADS": "2",
            "TORCH_NUM_THREADS": "2",
            "WHISPER_BATCH_SIZE": "4",
            "WORKER_MEMORY_BUDGET_MB": "8600",
            "IDLE_EXIT_AFTER_SECS": "0",
            "WORKER_POOLS": "inference",
        },
        "speech-media": {"IDLE_EXIT_AFTER_SECS": "0", "WORKER_POOLS": "media"},
    }
    for service, wanted in expected.items():
        environment = services[service]["environment"]
        for name, value in wanted.items():
            assert environment.get(name) == value, (service, name, environment.get(name))


@_compose
def test_the_remote_engines_overlay_gives_the_daemon_the_webhook_key(tmp_path: Path) -> None:
    """The inference daemon opens remote engines' vendor credentials with the webhook key, and only
    the remote-engines overlay hands it over: rendered with it, the daemon holds the key, and the
    overlay turns the feature on (the base file keeps it off)."""
    services = _render_with_sentinels(DEPLOY / "cpu-server" / "compose.yml", tmp_path, ("compose.remote-engines.yml",))[
        "services"
    ]
    daemon = services["speech-daemon"]["environment"]
    assert daemon["SPEECH_SECRET_KEY"] == _sentinel("SPEECH_SECRET_KEY")
    assert daemon["REMOTE_ENGINES_ENABLED"] == "true"
    (tmp_path / "plain").mkdir()
    plain = _render_with_sentinels(DEPLOY / "cpu-server" / "compose.yml", tmp_path / "plain")["services"]
    assert not plain["speech-daemon"]["environment"].get("SPEECH_SECRET_KEY")


_PREFIX_SOURCES = {
    "local": DEPLOY / "local" / "compose.yml",
    "gpu-vm": DEPLOY / "gpu-vm" / "compose.yml",
    "gpu-vm-pool": DEPLOY / "gpu-vm" / "compose.pool.yml",
}


# The services that connect as a role of their own, per profile (models does not use the database).
EXPECTED_DB_SERVICES = {"local": 6, "gpu-vm": 5, "gpu-vm-pool": 1}


@_compose
@pytest.mark.parametrize("profile", sorted(_PREFIX_SOURCES))
def test_a_role_prefix_in_env_reaches_every_database_service(profile: str, tmp_path: Path) -> None:
    """A copy of .env.example with a role prefix of its own: every service that uses the database
    gets the prefix, the pooler mode and the URL (a prefix that only some services see breaks
    every login), and every role's name carries it. The .env values are the ones given here."""
    source = _PREFIX_SOURCES[profile]
    for path in source.parent.glob("compose*.yml"):
        shutil.copy(path, tmp_path / path.name)
    values = {
        **_active_env_example(),
        "IMAGE_TAG": "test",
        "DATABASE_PASSWORD": "owner-password",
        "DB_ROLE_PREFIX": "acme_",
        "S3_BUCKET": "bucket",
        "S3_ACCESS_KEY_ID": "key-id",
        "S3_SECRET_ACCESS_KEY": "key-secret",
        **{
            f"SPEECH_DB_PASSWORD_{role}": f"{role.lower()}-password"
            for role in ("API", "REALTIME", "WORKER", "MEDIA", "HOUSEKEEPER")
        },
    }
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    env = {k: v for k, v in os.environ.items() if k not in values and not k.startswith("COMPOSE_")}
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            "prefix",
            "-f",
            source.name,
            "--profile",
            "realtime",
            "--profile",
            "daemon",
            "--profile",
            "tools",
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    checked = 0
    for service, spec in json.loads(result.stdout)["services"].items():
        environment = spec.get("environment") or {}
        role = _role(service)
        if role != "migrate" and role not in ROLE_USER:  # models: no database
            continue
        checked += 1
        assert environment.get("DB_ROLE_PREFIX") == "acme_", service
        assert environment.get("DATABASE_POOLER") == values["DATABASE_POOLER"], service
        if role in ROLE_USER:
            assert environment.get("DATABASE_USER") == f"acme_{ROLE_USER[role]}", service
    assert checked == EXPECTED_DB_SERVICES[profile], (profile, checked)
