"""The compose examples in ``deploy/`` and the example monitoring stack fit together.

Every long-running service of a profile has an internal metrics network of its own that
no other speech service joins (a Docker network does not filter ports: one shared metrics
network would let the media worker, which decodes untrusted files, reach every other
service). The observability overlay of the profile joins exactly those networks, and its
target list names exactly those services on their probe port.
"""

from __future__ import annotations

import itertools
import re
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
    "gpu-vm": {("api", "housekeeper"): {"default"}},
    "local": {
        ("api", "realtime"): {"default"},
        ("api", "housekeeper"): {"default"},
        ("realtime", "housekeeper"): {"default"},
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
