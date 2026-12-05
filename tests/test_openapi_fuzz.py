"""Schemathesis against the running app: generated requests for every ``/v1`` operation,
answers checked against the document (status codes, headers, content types, bodies) and
never a 5xx."""

from __future__ import annotations

import pytest
import schemathesis
from hypothesis import HealthCheck, settings
from schemathesis.checks import not_a_server_error
from schemathesis.specs.openapi.checks import (
    content_type_conformance,
    response_headers_conformance,
    response_schema_conformance,
    status_code_conformance,
)

from specivo_speech.api.main import app
from specivo_speech.api.v1 import openapi
from specivo_speech.core.settings import get_settings
from tests import helpers
from tests.conftest import TEST_API_KEY, Tenant, get_test_settings, store_key

# The document the app serves at /v1/openapi.json (api.v1.docs serves ``openapi.build()``).
# Built here rather than fetched with ``from_asgi``: fetching would start the app's lifespan
# (settings check, migrations) while pytest collects, before the test database is ready.
# With ``app=app`` in the call below, requests still go to the app in-process, and the
# lifespan starts on the first call, once the fixtures have prepared the database.
# POST /v1/recognize and GET /v1/recognize/status are in the document but served by the
# realtime worker, not this app (tests/test_realtime*.py check their answers).
schema = (
    schemathesis.openapi.from_dict(openapi.build()).exclude(path="/v1/recognize").exclude(path="/v1/recognize/status")
)

CHECKS = [
    not_a_server_error,
    status_code_conformance,
    content_type_conformance,
    response_headers_conformance,
    response_schema_conformance,
]


@pytest.fixture
def keyed(north: Tenant, tmp_path):
    store_key(north, TEST_API_KEY, ["admin", "operator"])
    helpers.register_inference_worker()  # a live worker: submissions are planned, not 503 not_ready
    app.dependency_overrides[get_settings] = lambda: get_test_settings(tmp_path)
    yield
    app.dependency_overrides.clear()


@pytest.mark.contract
@schema.parametrize()
@settings(max_examples=30, deadline=None, derandomize=True, database=None, suppress_health_check=list(HealthCheck))
def test_every_operation_answers_as_documented(case, keyed) -> None:
    case.call_and_validate(app=app, headers={"Authorization": f"Bearer {TEST_API_KEY}"}, checks=CHECKS)
