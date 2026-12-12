"""The exact routes of each app, and a scoped key check on every route but the open ones.

A removed route that comes back, or a new route without a key check, fails here: add
the route to the expected set on purpose, with its key check.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import RouteContext, iter_route_contexts

from specivo_speech.api.auth import KEY_CHECKS
from specivo_speech.api.main import app as api_app
from specivo_speech.realtime.main import create_app

API_OPEN = {
    ("GET", "/robots.txt"),
    ("GET", "/healthz"),
    ("GET", "/readyz"),
    ("GET", "/v1/openapi.json"),
}
API_ROUTES = API_OPEN | {
    ("GET", "/metrics"),  # operator scope
    ("POST", "/v1/files"),
    ("GET", "/v1/files"),
    ("GET", "/v1/files/{file_id}"),
    ("DELETE", "/v1/files/{file_id}"),
    ("GET", "/v1/files/{file_id}/content"),
    ("POST", "/v1/transcriptions"),
    ("GET", "/v1/jobs"),
    ("GET", "/v1/jobs/{job_id}"),
    ("DELETE", "/v1/jobs/{job_id}"),
    ("POST", "/v1/jobs/{job_id}/cancel"),
    ("POST", "/v1/jobs/{job_id}/retry"),
    ("GET", "/v1/jobs/{job_id}/events"),
    ("GET", "/v1/jobs/{job_id}/transcript"),
    ("GET", "/v1/transcripts/{transcript_id}"),
    ("GET", "/v1/capabilities"),
    ("GET", "/v1/models"),
    ("GET", "/v1/admin/status"),
    # Added in 0.3.0.
    ("GET", "/v1/usage"),
    ("GET", "/v1/quotas"),
    ("GET", "/v1/admin/audit-log"),
    ("GET", "/v1/edits/{job_id}/time-map"),
    # Added in 0.2.0.
    ("POST", "/v1/webhook-endpoints"),
    ("GET", "/v1/webhook-endpoints"),
    ("GET", "/v1/webhook-endpoints/{endpoint_id}"),
    ("PATCH", "/v1/webhook-endpoints/{endpoint_id}"),
    ("DELETE", "/v1/webhook-endpoints/{endpoint_id}"),
    ("POST", "/v1/webhook-endpoints/{endpoint_id}/rotate-secret"),
    ("POST", "/v1/webhook-endpoints/{endpoint_id}/revoke-previous-secret"),
    ("POST", "/v1/webhook-endpoints/{endpoint_id}/test"),
    ("GET", "/v1/webhook-deliveries"),
    ("GET", "/v1/webhook-deliveries/{delivery_id}"),
    ("POST", "/v1/webhook-deliveries/{delivery_id}/redeliver"),
    ("POST", "/v1/conversions"),
    ("POST", "/v1/edits"),
    ("GET", "/v1/deletion-receipts/{receipt_id}"),
    ("DELETE", "/v1/transcripts/{transcript_id}"),
    # Added in 0.4.0.
    ("POST", "/v1/vendor-credentials"),
    ("GET", "/v1/vendor-credentials"),
    ("DELETE", "/v1/vendor-credentials/{credential_id}"),
}

REALTIME_OPEN = {
    ("GET", "/healthz"),
    ("GET", "/readyz"),
}
REALTIME_ROUTES = REALTIME_OPEN | {
    ("GET", "/metrics"),  # operator scope
    ("POST", "/v1/recognize"),
    ("GET", "/v1/recognize/status"),  # operator scope; added in 0.3.0
}


def _routes(app: FastAPI) -> dict[tuple[str, str], RouteContext]:
    """Every route with its full path, also those of included routers."""
    out: dict[tuple[str, str], RouteContext] = {}
    for route in iter_route_contexts(app.routes):
        assert route.methods and route.path, f"unexpected route without methods: {route}"
        for method in route.methods:
            out[(method, route.path)] = route
    return out


def _has_key_check(dependant: Dependant) -> bool:
    return any(d.call in KEY_CHECKS or _has_key_check(d) for d in dependant.dependencies)


def _check(app: FastAPI, expected: set[tuple[str, str]], open_routes: set[tuple[str, str]]) -> None:
    routes = _routes(app)
    assert set(routes) == expected
    unguarded = {key for key, route in routes.items() if not _has_key_check(route.dependant)}
    assert unguarded == open_routes


def test_api_routes_and_their_key_checks():
    _check(api_app, API_ROUTES, API_OPEN)


def test_realtime_routes_and_their_key_checks():
    _check(create_app(service=None), REALTIME_ROUTES, REALTIME_OPEN)


def test_every_v1_route_refuses_unknown_query_parameters():
    """A query model (``extra="forbid"``) or the ``no_query`` check, never neither."""
    from specivo_speech.api.v1.routers._contract import no_query

    routes = {**_routes(api_app), **_routes(create_app(service=None))}
    for (method, path), route in routes.items():
        if not path.startswith("/v1/") or path == "/v1/openapi.json":
            continue
        checked = any(d.call is no_query for d in route.dependant.dependencies)
        assert checked != bool(route.dependant.query_params), (method, path)
