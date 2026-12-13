"""Settings of logs, metrics and tracing (part of ``core.settings``; every process has them).

- ``LOG_FORMAT`` (``text`` or ``json``) and ``LOG_LEVEL``: the process's log lines
  (``core.logs``). Each line carries ``request_id`` and ``job_id`` when there is one.
- ``METRICS_PORT`` and ``METRICS_HOST``: a small HTTP server of the process's own, apart from
  its API port, with ``/metrics`` (Prometheus text), ``/healthz`` and ``/readyz`` and no key
  (``core.probe_server``). 0 turns it off. The API and the realtime worker also serve
  ``GET /metrics`` on their own port to a key with the ``operator`` scope.
- ``METRICS_TENANT_LABEL``: the per-tenant metrics carry the tenant's id as a label. Off by
  default: a deployment with many tenants would make a series per tenant.
- ``OTEL_ENABLED`` and ``OTEL_SERVICE_NAME``: OpenTelemetry spans (``core.tracing``), only
  with the ``otel`` extra installed. The exporter reads its own ``OTEL_EXPORTER_OTLP_*``
  variables (endpoint, headers, timeout).
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator

from specivo_speech.core.settings_base import COMMON_CONFIG, SettingsBase

LogFormat = Literal["text", "json"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


class ObservabilitySettings(SettingsBase):
    """Logs, metrics and tracing of one process."""

    model_config = COMMON_CONFIG

    log_format: LogFormat = Field(default="text", alias="LOG_FORMAT")
    log_level: LogLevel = Field(default="INFO", alias="LOG_LEVEL")
    # The process's own metrics and probe server (no key): 0 is off. Give every process on
    # one host its own port.
    metrics_port: int = Field(default=0, ge=0, le=65535, alias="METRICS_PORT")
    # Where that server listens: the loopback by default; 0.0.0.0 in a container that a
    # Prometheus on another host scrapes.
    metrics_host: str = Field(default="127.0.0.1", min_length=1, alias="METRICS_HOST")
    # The per-tenant metrics carry the tenant's id (never its name) as the label `tenant`.
    metrics_tenant_label: bool = Field(default=False, alias="METRICS_TENANT_LABEL")
    # OpenTelemetry spans; needs the `otel` extra (a start without it is refused).
    otel_enabled: bool = Field(default=False, alias="OTEL_ENABLED")
    # The spans' service.name; empty: specivo-speech-<process> (core.pools.process_name for a worker).
    otel_service_name: str = Field(default="", alias="OTEL_SERVICE_NAME")

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value
