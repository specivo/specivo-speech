"""The exact routes of each app, and a scoped key check on every route but health.

A removed router that comes back, or a new route without a key check, fails here: add
the route to the expected set on purpose, with its key check.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute

from specivo_speech.api.auth import KEY_CHECKS
from specivo_speech.api.main import app as api_app
from specivo_speech.realtime.main import create_app

API_ROUTES = {
    ("GET", "/robots.txt"),
    ("GET", "/api/v1/health"),
    ("GET", "/api/v1/queues"),
    ("POST", "/api/v1/queues"),
    ("GET", "/api/v1/queues/{queue_id}"),
    ("PATCH", "/api/v1/queues/{queue_id}"),
    ("DELETE", "/api/v1/queues/{queue_id}"),
    ("POST", "/api/v1/queues/{queue_id}/reorder"),
    ("POST", "/api/v1/queues/{queue_id}/chain"),
    ("POST", "/api/v1/files/upload"),
    ("GET", "/api/v1/files/{file_id}"),
    ("DELETE", "/api/v1/files/{file_id}"),
    ("POST", "/api/v1/files/{file_id}/retry"),
    ("GET", "/api/v1/files/{file_id}/transcript"),
    ("GET", "/api/v1/files/{file_id}/logs"),
    ("GET", "/api/v1/logs"),
    ("GET", "/api/v1/admin/status"),
    ("GET", "/api/v1/models"),
    ("GET", "/api/v1/settings"),
    ("PUT", "/api/v1/settings/{key}"),
}
API_OPEN = {("GET", "/robots.txt"), ("GET", "/api/v1/health")}

REALTIME_ROUTES = {
    ("GET", "/api/v1/recognize/health"),
    ("GET", "/api/v1/recognize/status"),
    ("POST", "/api/v1/recognize"),
}
REALTIME_OPEN = {("GET", "/api/v1/recognize/health")}


def _routes(app: FastAPI) -> dict[tuple[str, str], APIRoute]:
    out: dict[tuple[str, str], APIRoute] = {}
    for route in app.routes:
        assert isinstance(route, APIRoute), f"unexpected route type {type(route).__name__}: {route}"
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
